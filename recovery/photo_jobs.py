"""Run image inference in workers and restore current results from the item database."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from time import time

import streamlit as st

from recovery import llm


@st.cache_resource(show_spinner=False)
def review_workers(kind):
    # Keep background capture tips from occupying every review worker.
    return ThreadPoolExecutor(max_workers=1 if kind == "guidance" else 3, thread_name_prefix=f"photo-{kind}")


def photo_fingerprint(article_id, photos, revision=None):
    inputs = [article_id, sorted((p["label"], p["digest"]) for p in photos), revision]
    return hashlib.sha256(json.dumps(inputs, ensure_ascii=False).encode("utf-8")).hexdigest()


def start_photo_job(store, case_id, kind, fingerprint, metadata, photos, product, *, retry=False, **options):
    request = dict(photos=[(p["label"], store.archive_photo(p["bytes"])) for p in photos],
                   product=product, options=options)
    job_id = store.claim_photo_job(case_id, kind, fingerprint, dict(metadata, request=request), retry=retry)
    if job_id:
        _schedule(store, case_id, kind, job_id)


def resume_queued_jobs(store):
    for case_id, kind, job_id in store.queued_photo_jobs():
        _schedule(store, case_id, kind, job_id)


def _schedule(store, case_id, kind, job_id):
    def perform():
        if not store.begin_photo_inference(case_id, kind, job_id):
            return
        try:
            job = store.photo_job(case_id, kind)
            if not job or job["job_id"] != job_id:
                return
            request = job["metadata"]["request"]
            photos = []
            for label, digest in request["photos"]:
                raw = store.archived_photo(digest)
                if raw is None or hashlib.sha256(raw).hexdigest() != digest:
                    raise ValueError(f"Restore or replace {label} before retrying.")
                photos.append(dict(label=label, bytes=raw, digest=digest))
            run = llm.guide_photos if kind == "guidance" else llm.assess_photos
            try:
                result = run(photos, request["product"], **request["options"])
            except llm.PhotoTimeout:
                if kind != "review" or not store.retry_photo_timeout(case_id, kind, job_id):
                    raise
                try:
                    result = run(photos, request["product"], **request["options"])
                except llm.PhotoTimeout as exc:
                    raise llm.AgentUnavailable(
                        "Both attempts timed out. Your photos are saved. Retry or continue with the staff checklist."
                    ) from exc
            store.finish_photo_job(case_id, kind, job_id, result=result)
        except Exception as exc:
            store.finish_photo_job(case_id, kind, job_id, error=str(exc) or type(exc).__name__)

    try:
        review_workers(kind).submit(perform)
    except RuntimeError as exc:
        store.finish_photo_job(case_id, kind, job_id, error=str(exc))


@st.fragment(run_every=1)
def review_status(store, case_id, kind, fingerprint):
    job = store.photo_job(case_id, kind, fingerprint)
    if not job or job["status"] != "running":
        st.rerun()
    if not job["metadata"].get("started_at"):
        st.caption("Photo review queued." if kind == "review" else "Photo guidance queued.")
    elif kind == "review":
        elapsed = max(0, int(time() - job["metadata"]["started_at"]))
        phase = "First attempt timed out. Retrying once" if job["metadata"].get("retry_at") else "Reviewing photos"
        st.status(f"{phase} · {elapsed}s elapsed. You can check fittings while you wait.", state="running")
    else:
        st.caption("Checking whether another photo would help. You can continue.")
