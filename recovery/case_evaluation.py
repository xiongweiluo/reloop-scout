"""Participant-only case cards, blind Agent responses and immutable submissions."""

from __future__ import annotations

import base64
from contextlib import closing, contextmanager
import json
import math
import os
from pathlib import Path
import sqlite3
from uuid import UUID

from openai import APIError

from recovery.gallery import REGRESSION_IDS, complete, load_photos
from recovery.llm import AgentUnavailable, _client, codex_mode, model_name, offline_mode


CARD_DIR = Path(__file__).resolve().parents[1] / "data"


def load_cards(deck="original") -> dict[str, dict]:
    if deck == "all":
        return {**load_cards(), **load_cards("gallery")}
    filename = {"original": "cards.json", "gallery": "gallery.json"}[deck]
    cards = json.loads((CARD_DIR / "practice" / filename).read_text(encoding="utf-8"))
    catalogue = (CARD_DIR / "catalogue").resolve()
    for card in cards:
        paths = [s["path"] for s in card["photos"]] if "photos" in card else [card["photo"]]
        for path in paths:
            image = (CARD_DIR / path).resolve()
            if Path(path).is_absolute() or image.parent != catalogue or image.suffix != ".jpg":
                raise ValueError("Sample cards require a local catalogue illustration.")
    return {card["id"]: card for card in cards}


def agent_answer(card: dict, metrics: dict | None = None) -> tuple[str, str]:
    if offline_mode():
        raise AgentUnavailable("Offline mode disables model execution.")
    if codex_mode():
        from experiments.vision import run_card
        receipt = run_card(card, "regression" if card["id"] in REGRESSION_IDS else "practice")
        if metrics is not None:
            metrics.update({k: receipt[k] for k in ("backend", "usage", "cost_usd", "cost_basis", "photo_status",
                           "photos", "card_sha256", "deck_version", "model") if k in receipt})
        if receipt["status"] != "submitted":
            raise AgentUnavailable(receipt["error"])
        return receipt["answer"], receipt["model"]
    prompt = "\n\n".join(card[field] for field in ("title", "intake", "photo_caption", "question"))
    content = [{"type": "input_text", "text": prompt}]
    if "photos" in card:
        audit = metrics if metrics is not None else {}
        images = load_photos(card, CARD_DIR, audit)
        if not complete(card, audit):
            raise AgentUnavailable("The participant photo set is incomplete.")
        for spec, raw in zip(card["photos"], images):
            content.extend([{"type": "input_text", "text": spec["label"]},
                            {"type": "input_image", "image_url": "data:image/jpeg;base64," + base64.b64encode(raw).decode()}])
    else:
        content.append({"type": "input_image", "image_url": _card_image(card)})
    model = model_name()
    try:
        response = _client().responses.create(
            model=model, store=False,
            instructions="Answer the desk question in English using only the supplied intake and photo. "
                         "Distinguish observations from reported facts and identify what needs verification.",
            input=[{"role": "user", "content": content}],
        )
    except APIError as exc:
        raise AgentUnavailable("The model could not process the card and photo. Check the model, image access and API settings.") from exc
    answer = (response.output_text or "").strip()
    if not answer:
        raise AgentUnavailable("The model returned an empty answer.")
    version = response.model or model
    if metrics is not None:
        usage = response.usage
        metrics.update(model=version, backend="OpenAI Responses", usage=None, cost_usd=None,
                       cost_basis="Model-specific API rates unavailable")
        if usage is not None:
            cached = getattr(getattr(usage, "input_tokens_details", None), "cached_tokens", 0) or 0
            metrics["usage"] = dict(input_tokens=usage.input_tokens, cached_input_tokens=cached,
                                    output_tokens=usage.output_tokens)
            names = ("INPUT", "CACHED", "OUTPUT")
            rates = [os.getenv("RECOVERY_USD_PER_M_" + n) for n in names]
            if os.getenv("RECOVERY_PRICE_MODEL") == version and all(rates):
                try:
                    prices = [float(rate) for rate in rates]
                except ValueError:
                    prices = []
                if prices and all(math.isfinite(price) and price >= 0 for price in prices):
                    counts = (usage.input_tokens - cached, cached, usage.output_tokens)
                    estimate = sum(count * price for count, price in zip(counts, prices))
                    metrics.update(cost_usd=estimate / 1_000_000,
                                   cost_basis="Configured USD per million tokens", rates=prices)
    return answer, version


def _card_image(card):
    data = (CARD_DIR / card["photo"]).read_bytes()
    return "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")


@contextmanager
def evaluation_db(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("""
            CREATE TABLE IF NOT EXISTS submissions (
                id TEXT PRIMARY KEY, case_id TEXT NOT NULL,
                actor TEXT NOT NULL CHECK (actor IN ('Employee', 'Agent')),
                answer TEXT NOT NULL, model TEXT NOT NULL,
                submitted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        yield conn


def log_photo_access(path, receipt, case_id, actor, audit):
    # Preserve changed or failed deliveries, while making UI rerenders idempotent.
    with evaluation_db(path) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS photo_deliveries (
            receipt TEXT, case_id TEXT, actor TEXT, audit TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(receipt, audit))""")
        conn.execute("INSERT OR IGNORE INTO photo_deliveries(receipt,case_id,actor,audit) VALUES(?,?,?,?)",
                     (receipt, case_id, actor, json.dumps(audit, sort_keys=True)))


def submit(path: Path, attempt: str, case_id: str, actor: str, answer: str, model: str = "", metrics: dict | None = None):
    UUID(attempt)
    answer = answer.strip()
    if case_id not in load_cards("all") or not answer or actor not in ("Employee", "Agent"):
        raise ValueError("Choose a case and submit a non-empty answer.")
    if (actor == "Agent") != bool(model.strip()):
        raise ValueError("Agent submissions require a model identifier.")
    values = (attempt, case_id, actor, answer, model)
    with evaluation_db(path) as conn:
        conn.execute("""INSERT INTO submissions (id, case_id, actor, answer, model) VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(id) DO NOTHING""", values)
        row = conn.execute("SELECT id, case_id, actor, answer, model FROM submissions WHERE id=?", (attempt,)).fetchone()
        if tuple(row) != values:
            raise ValueError("This submission is already locked.")
        if metrics is not None:
            conn.execute("""CREATE TABLE IF NOT EXISTS submission_metrics
                            (receipt TEXT PRIMARY KEY, details TEXT NOT NULL)""")
            conn.execute("INSERT OR IGNORE INTO submission_metrics VALUES(?,?)", (attempt,json.dumps(metrics)))
