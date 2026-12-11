"""Regressions for the desk handoff and background review changes."""
from concurrent.futures import ThreadPoolExecutor
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from openai import APITimeoutError
from PIL import Image

from recovery import llm
from recovery.catalog import Catalog
from recovery.evidence import add_assessment, release_gaps
from recovery.llm import assess_photos, guide_photos
from recovery.photo_jobs import photo_fingerprint, start_photo_job
from recovery.photo_match import photo_candidates
from recovery.photo_review_ui import finding_groups
from recovery.review import approved_decision, decision_comparison, evaluate_snapshot, order_state, ticket_review
from recovery.tickets import TicketStore

ROOT = Path(__file__).resolve().parents[1]


class DeskRevisionTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "orders.db"
        self.store = TicketStore(self.path, ROOT)
        self.catalog = Catalog.load(ROOT)

    def test_api_timeout_is_handled_by_the_worker_only(self):
        photos = [{"label": "Front", "bytes": b"image"}]
        with (patch.object(llm, "offline_mode", return_value=False),
              patch.object(llm, "codex_mode", return_value=False),
              patch.object(llm, "_jpeg_data_url", return_value="data:image/jpeg;base64,AA=="),
              patch.object(llm, "_client") as client):
            options = client.return_value.with_options
            create = options.return_value.responses.create
            create.side_effect = APITimeoutError(request=Mock(headers={}))
            with self.assertRaises(llm.PhotoTimeout):
                llm._ask_with_photos(photos, "inspect", "", "review", {})
            options.assert_called_once_with(timeout=50, max_retries=0)
            create.assert_called_once()

    def test_review_timeout_retries_saved_photo_once(self):
        for case, last, status in (("ok", {"summary": "OK"}, "ready"),
                                   ("slow", llm.PhotoTimeout(), "failed"),
                                   ("invalid", None, "failed")):
            first = ValueError("Invalid input") if case == "invalid" else llm.PhotoTimeout()
            with self.subTest(case=case), patch.object(llm, "assess_photos", side_effect=[first, last]) as run:
                with ThreadPoolExecutor(max_workers=1) as pool, patch("recovery.photo_jobs.review_workers", return_value=pool):
                    start_photo_job(self.store, case, "review", "fp", {}, [{"label": "Front", "bytes": b"front"}],
                                    {"article_id": "202.758.14"})
                job = self.store.photo_job(case, "review")
                self.assertEqual(job["status"], status)
                if case == "invalid":
                    run.assert_called_once()
                    self.assertNotIn("retry_at", job["metadata"])
                    continue
                self.assertEqual(run.call_count, 2)
                self.assertEqual(run.call_args_list[0], run.call_args_list[1])
                self.assertIn("retry_at", job["metadata"])
                self.assertEqual(self.store.archived_photo(run.call_args.args[0][0]["digest"]), b"front")
                if case == "slow":
                    self.assertIn("Both attempts timed out", job["error"])
                    self.assertIsNotNone(self.store.claim_photo_job(case, "review", "fp", {}, retry=True))
                else:
                    self.assertEqual(job["result"], last)

    def test_retry_requires_current_job_and_only_one_claim(self):
        claim = self.store.claim_photo_job
        old = claim("door", "review", "old", {})
        current = claim("door", "review", "new", {})
        retry = self.store.retry_photo_timeout
        self.assertFalse(retry("door", "review", old))
        self.assertTrue(retry("door", "review", current))
        self.assertFalse(retry("door", "review", current))

    def test_photo_revision_reopens_only_the_current_job(self):
        photos = [{"label": "Album photo 1", "digest": "a"}]
        fingerprint = photo_fingerprint("802.055.02", photos, 0)
        with ThreadPoolExecutor(max_workers=2) as workers:
            jobs = list(workers.map(lambda _: self.store.claim_photo_job("door", "review", fingerprint, {}), range(2)))
        old_job = next(job for job in jobs if job)
        self.assertEqual(sum(job is not None for job in jobs), 1)
        reopened = TicketStore(self.path, ROOT)
        self.assertEqual(reopened.photo_job("door", "review", fingerprint)["status"], "running")
        new_fingerprint = photo_fingerprint("802.055.02", photos, 1)
        new_job = reopened.claim_photo_job("door", "review", new_fingerprint, {})
        self.store.finish_photo_job("door", "review", old_job, result={"summary": "Old"})
        self.assertIsNone(reopened.photo_job("door", "review", fingerprint))
        self.assertEqual(reopened.photo_job("door", "review", new_fingerprint)["job_id"], new_job)
        reopened.finish_photo_job("door", "review", new_job, error="A network error")
        retry = reopened.claim_photo_job("door", "review", new_fingerprint, {}, retry=True)
        self.assertTrue(reopened.begin_photo_inference("door", "review", retry))
        self.assertFalse(reopened.begin_photo_inference("door", "review", retry))
        reopened.finish_photo_job("door", "review", retry, result={"summary": "Current"})
        timing = reopened.photo_job("door", "review")["metadata"]
        self.assertEqual(timing["attempt"], 2)
        self.assertLessEqual(timing["queued_at"], timing["started_at"])
        self.assertLessEqual(timing["started_at"], timing["finished_at"])
        self.assertEqual(self.store.photo_job("door", "review", new_fingerprint)["result"], {"summary": "Current"})
        self.assertIsNone(self.store.claim_photo_job("door", "review", new_fingerprint, {}, retry=True))

    def test_queued_photos_survive_long_wait_and_worker_restart(self):
        from recovery.photo_jobs import resume_queued_jobs, start_photo_job

        raw = b"stored image"
        photo = dict(label="Drawer", bytes=raw)
        product = dict(name="Drawer", article_id="example")
        with patch("recovery.photo_jobs._schedule"), patch("recovery.tickets.time", return_value=100):
            start_photo_job(self.store, "case", "review", "first", {"labels": ["Drawer"]},
                            [photo], product, parts=[], independent=True)
        restored = TicketStore(self.path, ROOT)
        with patch("recovery.tickets.time", return_value=1000):
            job = restored.photo_job("case", "review")
            self.assertEqual(job["status"], "running")
            self.assertIsNone(restored.claim_photo_job("case", "review", "first", {}, retry=True))
            with patch("recovery.llm.assess_photos", return_value={"summary": "Done"}) as infer:
                with ThreadPoolExecutor(max_workers=2) as pool, patch("recovery.photo_jobs.review_workers", return_value=pool):
                    resume_queued_jobs(restored)
                    resume_queued_jobs(restored)
            infer.assert_called_once()
            self.assertEqual(infer.call_args.args[0][0]["bytes"], raw)
            done = restored.photo_job("case", "review")
            self.assertEqual(done["metadata"]["started_at"] - done["metadata"]["queued_at"], 900)
            self.assertNotIn("request", done["metadata"])
            self.assertEqual(done["result"], {"summary": "Done"})
            self.assertEqual(restored.queued_photo_jobs(), [])

    def test_expired_inference_cannot_replace_a_retry(self):
        with patch("recovery.tickets.time", return_value=100):
            old = self.store.claim_photo_job("case", "review", "fp", {})
            self.assertTrue(self.store.begin_photo_inference("case", "review", old))
        with patch("recovery.tickets.time", return_value=341):
            self.store.finish_photo_job("case", "review", old, result={"late": True})
            self.assertEqual(self.store.photo_job("case", "review")["status"], "failed")
            new = self.store.claim_photo_job("case", "review", "fp", {}, retry=True)
            self.assertNotEqual(old, new)
            self.store.finish_photo_job("case", "review", old, result={"late": True})
            self.assertIsNone(self.store.photo_job("case", "review")["result"])

    def test_staff_pages_search_and_paginate_only_the_signed_in_account(self):
        for _ in range(12):
            self.store.receive(["202.758.14"], registered_by="staff-A", confirmed=True)
        self.store.receive(["202.758.14"], registered_by="staff-B", confirmed=True)
        pages = [self.store.staff_page("staff-A", self.catalog.products_by_id, scope="open", query="kallax", page=i)
                 for i in range(2)]
        self.assertEqual([(len(rows), total) for rows, total in pages], [(10, 12), (2, 12)])
        ids = {item["case_id"] for rows, _ in pages for item, _, _ in rows}
        self.assertEqual(len(ids), 12)
        self.assertTrue(all(item["registered_by"] == "staff-A" for rows, _ in pages for item, _, _ in rows))
        self.assertEqual(self.store.staff_page("staff-A", self.catalog.products_by_id, scope="waiting")[1], 0)

    def test_advice_never_counts_as_a_release_check(self):
        product = self.catalog.product("802.055.02")
        suggestion = dict(unknown="Edge finish", request="Check for coating loss.", decision="Record the appearance.",
                          pass_when="Check the depth.", requirement="other", photo_labels=["Photo 3"])
        args = dict(article=product["article_id"], intake="", photos={"Photo 3": "a"}, at="now")
        advisory = add_assessment(None, report={"defects": [], "checks": [], "advisory_checks": [suggestion]}, **args)
        self.assertEqual(advisory["assessments"][-1]["advisory_checks"], [suggestion])
        required = add_assessment(None, report={"defects": [], "checks": [suggestion]}, **args)
        self.assertEqual(len(release_gaps(product, required)), len(release_gaps(product, advisory)) + 1)

    def test_vision_prompt_has_product_and_photos_but_keeps_intake_independent(self):
        product = self.catalog.product("802.055.02")
        photos = [{"label": "Photo 3", "bytes": b"image placeholder"}]
        output = '{"summary":"Inspect the corner.", "photo_quality":"Retake Photo 3 in focus.", "defects":[], "checks":[]}'
        with patch("recovery.llm.offline_mode", return_value=False), patch("recovery.llm._ask_with_photos", return_value=output) as model:
            result = assess_photos(photos, product, [], "This is only a stain.", independent=True)
            self.assertEqual(result["photo_quality"], "Retake Photo 3 in focus.")
        _, prompt, *_ = model.call_args.args
        self.assertIn(product["article_id"], prompt)
        self.assertIn("missing finish", prompt)
        self.assertNotIn("This is only a stain.", prompt)
        with patch("recovery.llm._ask_with_photos", return_value='{"suggestion":"Take one clear photo of the corner."}') as model:
            self.assertIn("corner", guide_photos(photos, product)["suggestion"])
        self.assertIn("at most one", model.call_args.args[1])

    def test_gray_photo_has_no_candidate_and_grouping_retains_source_rows(self):
        buffer = io.BytesIO()
        Image.new("RGB", (90, 90), (112, 112, 112)).save(buffer, format="PNG")
        candidates, message = photo_candidates(buffer.getvalue(), self.catalog)
        self.assertEqual(candidates, [])
        self.assertIn("too little detail", message)
        first = dict(type="chip", location="Corner", note="White finish missing.", observation_group="one")
        second = dict(first, note="Exposed material", photo_label="Photo 2")
        third = dict(first, observation_group="two")
        self.assertEqual(finding_groups([first, second, third]), [[0, 1], [2]])

    def test_approved_comparison_is_stored_and_paginated_summary_has_hold_status(self):
        case = self.catalog.case("REC-001")
        product = self.catalog.product(case["article_id"])
        snapshot = dict(case_id=case["case_id"], article_id=product["article_id"], channel="internal_recovery",
                        identity_confirmed=True, checklist_confirmed=True, missing_qty={}, damaged_qty={},
                        sale_price=22, buyback_credit=0, functional_notes="", condition_summary="Fixture",
                        defects=[], photos={})
        evaluation = evaluate_snapshot(snapshot, self.catalog, {})
        review = ticket_review(snapshot, self.catalog, evaluation, "hold_for_inspection")
        ticket = self.store.write_review(review, approve=True, actor="A. Staff",
                                         expected_comparison=decision_comparison(evaluation), selection_note="Inspection handoff.")
        basis = approved_decision(self.store.get(ticket["ticket_id"]))
        self.assertEqual(basis["routes"], decision_comparison(evaluation)["routes"])
        self.assertEqual(basis["selection_note"], "Inspection handoff.")
        rows, total, page = self.store.ticket_page(99, query=ticket["ticket_id"].lower())
        self.assertEqual((total, page), (1, 0))
        self.assertNotIn("history", rows[0])
        self.assertEqual(order_state(rows[0]), "Sent for inspection · awaiting result")
