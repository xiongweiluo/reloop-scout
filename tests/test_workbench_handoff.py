import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from recovery.catalog import Catalog
from recovery.condition_page import _restore_review_entries
from recovery.evidence import inspection_conclusions
from recovery.photo_match import photo_candidates
from recovery.tickets import TicketStore
from recovery.working_copy import WorkingCopyConflict


ROOT = Path(__file__).resolve().parents[1]


class WorkbenchHandoffTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.store = TicketStore(folder / "test.db", ROOT)
        self.item = self.store.receive(["202.758.14"], confirmed=True, registered_by="tester")[0]["case_id"]

    def test_parallel_counts_and_same_field_resolution(self):
        row = {"Number": "101339", "Expected": 8, "Missing": 0, "Damaged": 0}
        base = {"counts": [row], "confirmed": True}
        def save(before, after, **kwargs):
            return self.store.save_progress(self.item, "tester", before, after, **kwargs)
        save({}, base)
        a = {**base, "counts": [dict(row, Missing=1)]}
        b = {**base, "counts": [dict(row, Damaged=1)], "notes": "Top edge"}
        save(base, a)
        merged = save(base, b)
        self.assertEqual(merged["counts"], [dict(row, Missing=1, Damaged=1)])
        self.assertFalse(merged["confirmed"])
        local = {**base, "counts": [dict(row, Missing=2)]}
        with self.assertRaises(WorkingCopyConflict) as conflict:
            save(base, local)
        key = ("fittings", "101339", "Missing")
        self.assertEqual(conflict.exception.fields[key], (2, 1))
        updated = save(merged, {**merged, "notes": "Newer note"})
        with self.assertRaises(WorkingCopyConflict):
            save(base, local, resolution=(merged, {key: "mine"}))
        resolved = save(base, local, resolution=(updated, {key: "mine"}))
        self.assertEqual(resolved["counts"], [dict(row, Missing=2, Damaged=1)])
        self.assertEqual(resolved["notes"], "Newer note")

    def test_simultaneous_supplements_and_stale_removal(self):
        old = {"Album photo 1": "first"}
        self.store.update_intake_photos(self.item, {}, old)
        merged, renamed = self.store.update_intake_photos(self.item, {}, {"Album photo 1": "second"})
        self.assertEqual(merged[renamed["Album photo 1"]], "second")
        self.assertEqual(merged["Album photo 1"], "first")
        self.store.update_intake_photos(self.item, old, {"Album photo 1": "replacement"})
        current, _ = self.store.update_intake_photos(self.item, old, {})
        self.assertEqual(set(current.values()), {"second", "replacement"})

    def test_retake_keeps_staff_work_only_for_identical_visual_evidence(self):
        mark = {"type": "chip", "location": "corner", "note": "Chipped corner", "photo_label": "Front"}
        old = {"key": "old", "report": {"defects": [mark]}, "photo_digests": {"Front": "one"},
               "decisions": {"finding_old_0": "Edit"}, "edits": {"finding_old_0": ["chip", "edge", "small"]},
               "staff_notes": [{"photo_label": "Front", "location": "edge", "supporting_photos": {"Front": "one"}}]}
        for digest in ("one", "replacement"):
            new = {"key": "new", "report": deepcopy(old["report"]), "photo_digests": {"Front": digest, "Side": "extra"}}
            _restore_review_entries(new, old)
            self.assertEqual("finding_new_0" in new.get("decisions", {}), digest == "one")
            note = new["staff_notes"][0]
            self.assertEqual(note["photo_label"], "Front" if digest == "one" else "")
            self.assertEqual(note["supporting_photos"]["Front"], "one")

    def test_photo_observation_does_not_clear_physical_check(self):
        inspection = {"article_id": "202.758.14", "identity_confirmed": True, "defects": [
            {"source": "vision", "type": "crack", "location": "Corner", "note": "Possible crack"}]}
        summary = inspection_conclusions(inspection, Catalog.load(ROOT).product("202.758.14"))
        self.assertTrue(summary["pending"])
        self.assertEqual(summary["confirmed"], ["Article 202.758.14 matched by staff."])

    def test_offline_detail_photo_abstains_but_reference_is_recognised(self):
        catalog = Catalog.load(ROOT)
        with patch("recovery.photo_match.photo_model_available", return_value=False):
            from io import BytesIO
            from PIL import Image

            with Image.open(ROOT / "data/catalogue/202.758.14.jpg") as reference:
                detail = BytesIO()
                reference.crop((75, 75, 195, 195)).save(detail, "JPEG")
            self.assertEqual(photo_candidates(detail.getvalue(), catalog)[0], [])
            full = (ROOT / "data/catalogue/202.758.14.jpg").read_bytes()
            self.assertEqual(photo_candidates(full, catalog)[0], ["202.758.14"])
