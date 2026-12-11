"""OpenAI Responses API calls for photo assessment and the desk agent."""

from __future__ import annotations

import base64
from copy import deepcopy
import json
import os
import re
import shutil
import tempfile
import subprocess
from pathlib import Path
from io import BytesIO

from openai import APIError, APITimeoutError, OpenAI
from PIL import Image

from recovery.schemas import DEFECT_TYPES, normalize_defect
from recovery.release import LEGACY_RULES, RULES
from recovery.review import ReviewConflict, last_inspection, ticket_review


class AgentUnavailable(RuntimeError):
    pass


class PhotoTimeout(AgentUnavailable):
    """Only an interrupted read-only photo request is safe to retry automatically."""


PHOTO_TIMEOUT_SECONDS = 50


_DEFECT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "summary": {"type": "string"},
        "checks": {
            "type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "properties": {k: {"type": "string"} for k in ("unknown", "request", "decision", "existing_check_id")},
                "required": ["unknown", "request", "decision", "existing_check_id"],
            }
        },
        "defects": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "type": {"type": "string", "enum": DEFECT_TYPES},
                    "location": {"type": "string"},
                    "confidence": {"type": "number"},
                    "photo_label": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["type", "location", "confidence", "photo_label", "note"],
            },
        },
    },
    "required": ["summary", "checks", "defects"],
}


_RELEASE_SCHEMA = deepcopy(_DEFECT_SCHEMA)
_release_check = _RELEASE_SCHEMA["properties"]["checks"]["items"]
_release_check["properties"].update(pass_when={"type": "string"},
                                    requirement={"type": "string", "enum": ["other", *RULES]})
_release_check["required"].extend(["pass_when", "requirement"])


_release_check["properties"]["photo_labels"] = {"type": "array", "items": {"type": "string"}}
_release_check["required"].append("photo_labels")


_PHOTO_REVIEW_SCHEMA = deepcopy(_RELEASE_SCHEMA)
_PHOTO_REVIEW_SCHEMA["properties"]["photo_quality"] = {
    "type": "object", "additionalProperties": False, "required": ["status", "summary", "retakes"],
    "properties": {
        "status": {"type": "string", "enum": ["sufficient", "limited", "unassessable"]},
        "summary": {"type": "string"},
        "retakes": {"type": "array", "items": {"type": "object", "additionalProperties": False,
            "properties": {"photo_label": {"type": "string"}, "action": {"type": "string"}},
            "required": ["photo_label", "action"]}},
    },
}
_review_defect = _PHOTO_REVIEW_SCHEMA["properties"]["defects"]["items"]
_review_defect["properties"]["observation_group"] = {"type": "string"}
_review_defect["required"].append("observation_group")
_PHOTO_REVIEW_SCHEMA["required"].append("photo_quality")
_review_check = _PHOTO_REVIEW_SCHEMA["properties"]["checks"]["items"]
_review_check["properties"]["finding_indices"] = {"type": "array", "items": {"type": "integer"}}
_review_check["required"].append("finding_indices")


def model_name() -> str:
    if codex_mode():
        from recovery.codex import MODEL
        return MODEL
    return os.getenv("OPENAI_MODEL", "").strip()


def codex_mode():
    return os.getenv("RECOVERY_MODEL_BACKEND", "").strip().lower() == "codex"


def offline_mode():
    return (os.getenv("RECOVERY_OFFLINE") == "1" or
            os.getenv("RECOVERY_MODEL_BACKEND", "").strip().lower() not in ("codex", "api"))


def api_key() -> str | None:
    if offline_mode() or codex_mode():
        return None
    value = (os.getenv("OPENAI_API_KEY") or "").strip()
    return value or None


def photo_model_available():
    if offline_mode():
        return False
    if codex_mode():
        return bool(shutil.which("codex"))
    return bool(api_key() and model_name())


EVIDENCE_GUIDANCE = (
    "Separate visible observations from intake claims. For each decision-changing unknown, "
    "name the specific part or location, the next check or photo a qualified employee needs, "
    "what the evidence must show and which disposition must wait. For a concealed interface "
    "request a view of the mating surfaces once safely accessible. For possible contamination "
    "cover extent, approved remediation and verification before releasing any part. "
    "For an ordinary resale candidate request only relevant floor checks. "
    "Use the smallest set of actionable checks. An intact appearance cannot verify stability. "
    "Never claim that a suggested check has been completed."
)


def release_instructions():
    return (
        "Before proposing any release, work backward from that specific disposition. Separate every "
        "independent prerequisite into its own check with a concrete observable pass_when. "
        "For panel finish damage verify identity and fittings, the underlying panel, and stability. "
        "For reported seat movement inspect both connections, bolt engagement and specified washers "
        "against the manual before a qualified functional check. For shelving verify every shelf, "
        "foot contact, frame distortion and sharp edges. Apply only relevant checks. "
        "Use the matching requirement identifier or other. A selected passing observation alone never "
        "clears the whole item. State the immediate disposition, what remains on hold if evidence is "
        "missing, failed or inconclusive, and the eligible next route after ALL applicable checks pass "
        "and a named employee records the findings. Apply the same logic to partial release and "
        "parts reservations. Give the smallest decisive next step requested on the card. "
        "Keep historical claims separate from verified condition and approved work. "
        "Return at least one decision-relevant check. "
    )


DECISION_GUIDANCE = (
    "Answer the actual intake question first. In request specify the stage, responsible employee, "
    "object and observation to record; in pass_when specify the decisive result; in decision give "
    "the route if it passes and what the employee does if it fails or remains uncertain. State "
    "the shared hold once. Use short phrases, one check per independent decision, and omit "
    "generic resale checks unrelated to the question. Never infer that a pass has occurred. "
    "For surface trials distinguish removable residue, absorbed marks and existing finish loss "
    "on the original item. Record before and after drying; compare feasibility and cost if the mark "
    "persists. Assess subsequent alterations such as cuts and plumbing separately. For a group, "
    "inventory each offered unit, front, loose fitting and removable accessory by identity, dimensions "
    "and scope before work; identify included appliances separately. After qualified removal, "
    "record hidden damage and reconcile the actual counted inventory and routes. Include only "
    "relevant stages. Aim for a few short sentences per check; do not repeat the full workflow."
)


def photo_evidence_instructions(existing_checks=(), *, release=False, actionable=False):
    return (
        "Use summary for visible observations only and defects for visible marks with a photo label "
        "and confidence from 0 to 1. Keep diagnoses and unconfirmed damage out of defects. "
        + EVIDENCE_GUIDANCE
        + (" " + release_instructions() if release else "")
        + (" " + DECISION_GUIDANCE if actionable else "")
        + " When new evidence narrows an existing check, return its existing_check_id and describe "
          "the remaining question. For a new check set existing_check_id to an empty string. "
          "Only a named employee can clear a check. Previous checks and staff findings: "
        + json.dumps(list(existing_checks))
    )


def _ownership_schema(schema, owners):
    schema = deepcopy(schema)
    values = {"type": "array", "items": {"type": "string", "enum": list(owners)}}
    schema["properties"]["proposed_owners"] = dict(type="object", additionalProperties=False,
        properties={k: values for k in ("photos", "defects", "checks")}, required=["photos", "defects", "checks"])
    schema["required"].append("proposed_owners")
    return schema


def photo_report_format(labels, *, release=False, historical=False, owners=(), staff_review=False):
    schema = deepcopy(_PHOTO_REVIEW_SCHEMA if staff_review else (_RELEASE_SCHEMA if release else _DEFECT_SCHEMA))
    if historical:
        schema["properties"]["defects"]["items"]["properties"]["type"]["enum"] = [
            kind for kind in DEFECT_TYPES if kind not in ("mould", "structural_failure")]
        if release:
            check = schema["properties"]["checks"]["items"]
            del check["properties"]["photo_labels"]
            check["required"].remove("photo_labels")
            schema["properties"]["checks"]["items"]["properties"]["requirement"]["enum"] = ["other", *LEGACY_RULES]
    if owners:
        schema = _ownership_schema(schema, owners)
    return ("\nPhoto labels in order: " + json.dumps(labels)
            + "\nReturn only an English JSON object matching this schema: " + json.dumps(schema))


def assess_photos(photos: list[dict], product: dict, parts: list[dict], intake: str = "", existing_checks=(), *, component_context=None, independent=False) -> dict:
    if offline_mode():
        raise AgentUnavailable("Offline mode is active. Use the staff inspection checklist.")
    guidance = (os.getenv("RECOVERY_PHOTO_GUIDANCE") or "release").strip()
    if guidance not in ("release", "staged"):
        raise AgentUnavailable("Set RECOVERY_PHOTO_GUIDANCE to release or staged.")
    hidden = [part["name"] for part in parts if not part.get("visible_in_photo")]
    prompt = (
        f"Article from label: {product['article_id']} {product['name']}. "
        + ("" if independent else f"Intake reported by staff or owner: {intake or 'None supplied'}. ")
        + "First inspect each uploaded view for focus, lighting, framing and coverage. In photo_quality, give brief "
        "feedback: cite the exact label of any unclear image, what cannot be seen and how to retake it. Suggest a "
        "missing view only when useful. Set status unassessable when no furniture condition can be judged, "
        "limited for partial useful evidence, otherwise sufficient. Give one summary under 18 words and at most "
        "two specific retake actions under 15 words each. Use an empty photo_label only for a missing view. "
        "Use the same observation_group ID for different views of the same physical mark. Give distinct marks "
        "different IDs even on the same part. Be conservative when correspondence is uncertain. Do not treat poor visibility as a defect. "
        "For every check use photo_labels to cite only its specific source views. Use [] for a physical-only check. "
        "In finding_indices list the zero-based indices in defects that specifically prompted this check. "
        "Use [] if the check is needed independently, even if all visible marks are dismissed. "
        "Label each visible mark with its exact photo label. Numbered close-ups may show separate marks. "
        "An absent overview is optional. Request extra evidence only when it changes a decision. "
        f"Hidden catalogue fittings: {', '.join(hidden)}. "
        + photo_evidence_instructions(() if independent else existing_checks, release=True, actionable=(guidance == "staged"))
    )
    prompt += (" The article has already been selected. Do not repeat product identification or estimate "
               "missing/damaged fitting quantities. Write a short part or region in location and a single brief "
               "visible observation in note. Reuse the wording across photographs of the same mark. "
               "Use a short task title in unknown and one direct inspection instruction in request. "
               "Staff count fittings separately. Focus on visible damage "
               "and specific hands-on checks for this item. Only mention a fitting when its installation "
               "affects a condition that needs physical verification.")
    if independent:
        prompt += (
            " Inspect the photos independently. Start with signs that could change the recovery action: "
            "loose joints, material loss, lifted or missing finish, cracks, distortion, and damaged mounting points. "
            "At each damaged-looking edge or corner, inspect the boundary of the finish, surface texture, "
            "contour, and any exposed layer. A different color alone could be a stain. When an irregular boundary "
            "or the missing finish is visible, name possible coating loss or chipping explicitly in the note. "
            "If color or an uneven edge makes material loss plausible but the photo cannot settle it, state both "
            "possibilities in one finding and ask staff to verify whether the finish is continuous and whether the "
            "underlying material is sound. Do not stop at describing colors when the finish itself may be affected. "
            "Only record damage when a visible feature distinguishes it from normal finish, a label, edge banding, "
            "surface reflections, applied film or packaging. An obscured surface belongs in photo_quality or a "
            "targeted physical check. A label or cover is not itself a defect on the underlying furniture. "
            "Compare the surrounding landmarks before reporting a second mark. Multiple symptoms of a single "
            "damaged area should share an observation_group; different locations remain separate. "
            "A dark line alone does not establish a crack. If a seam, shadow or finish boundary is also plausible, "
            "describe the visible line once, name the uncertainty and request a hands-on check for a split. "
            "Before returning, compare each suspected mark across the views and cross-check every distinct location. "
            "Keep clearly visible separate scuffs. Put safety and possible material loss before cosmetic marks. "
            "Use uncertainty language as needed. Never claim a visible mark confirms depth or stability. "
        )
    owners = []
    if component_context:
        from recovery.ownership import CURRENT, SHARED, BACKGROUND, UNKNOWN
        owners = [CURRENT, SHARED, BACKGROUND, UNKNOWN, *component_context["siblings"]]
        prompt += (" Physical intake: " + json.dumps(component_context) +
                   ". Propose an owner for every photo, defect and check in the corresponding array order. "
                   "Use shared view only for photographs. Use unresolved where ownership is uncertain. "
                   "Identify the specific part and location. Exclude background packaging and unrelated stock "
                   "from the clearance criteria of the received component. Staff confirm all suggestions.")
    def parse_reply(text):
        result = _read_report(text, photos, existing_checks, release=True, linked=True)
        if not result.get("photo_quality"):
            raise AgentUnavailable("The review is missing its photo quality feedback. Retry the photo review.")
        if owners:
            raw = json.loads(text.strip().removeprefix("```json").removesuffix("```").strip())
            hints = raw.get("proposed_owners", {})
            lengths = dict(photos=len(photos), defects=len(result["defects"]), checks=len(result["checks"]))
            if not isinstance(hints, dict) or any(not isinstance(hints.get(k), list) or len(hints[k]) != n or
                   any(v not in owners or (k != "photos" and v == SHARED) for v in hints[k]) for k, n in lengths.items()):
                raise AgentUnavailable("Incomplete component suggestions. Retry or use the staff checklist.")
            result["proposed_owners"] = {**hints, "photos": dict(zip((p["label"] for p in photos), hints["photos"]))}
        quality = result.get("photo_quality")
        if isinstance(quality, dict) and quality["status"] == "unassessable":
            result["defects"] = []
            for check in result["checks"]:
                check["finding_indices"] = []
            if owners:
                result["proposed_owners"]["defects"] = []
        return {**result, "guidance": guidance}

    schema = _ownership_schema(_PHOTO_REVIEW_SCHEMA, owners) if owners else _PHOTO_REVIEW_SCHEMA
    labels = [photo["label"] for photo in photos]
    return parse_reply(_ask_with_photos(
        photos, prompt, photo_report_format(labels, release=True, owners=owners, staff_review=True),
        "defect_report", schema,
    ))


def guide_photos(photos, product):
    """Offer one practical coverage suggestion while staff add evidence."""
    schema = {
        "type": "object",
        "properties": {"suggestion": {"type": "string"}},
        "required": ["suggestion"],
        "additionalProperties": False,
    }
    prompt = (
        f"The employee matched article {product['article_id']} {product['name']}. "
        "First check focus, lighting and framing for each view. Name the unclear image by its exact label if it needs a retake. "
        "In one short plain-English sentence, suggest at most one "
        "specific next photo if it would materially help assess this item. Say which area and why. "
        "If the images are useful enough to continue, say so. An overall view or a close-up is optional. "
        "Never require a fixed number of photos. A label photo can support identification, and it may not "
        "show the item's condition. Do not give a condition verdict or assume unseen damage."
    )
    labels = json.dumps([p["label"] for p in photos])
    reply = _ask_with_photos(photos, prompt, f" Photos in order: {labels}. Return JSON matching {json.dumps(schema)}.",
                             "photo_suggestion", schema)
    try:
        data = json.loads(reply.strip().removeprefix("```json").removesuffix("```").strip())
        suggestion = data["suggestion"].strip()
    except (ValueError, KeyError, AttributeError, TypeError) as exc:
        raise AgentUnavailable("Photo guidance did not return a readable suggestion.") from exc
    if not suggestion:
        raise AgentUnavailable("Photo guidance did not return a suggestion.")
    return {"suggestion": suggestion}


def _ask_with_photos(photos, prompt, cli_format, name, schema):
    if not photos:
        raise AgentUnavailable("Attach a photo before requesting an assessment.")
    if offline_mode():
        raise AgentUnavailable("Offline mode disables model execution.")
    if codex_mode():
        from recovery.codex import CodexTimeout, infer
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            paths = []
            for index, photo in enumerate(photos):
                path = directory / f"photo-{index}.jpg"
                path.write_bytes(base64.b64decode(_jpeg_data_url(photo["bytes"]).split(",", 1)[1]))
                paths.append(path)
            try:
                reply, _ = infer(prompt + cli_format, paths, directory, timeout=PHOTO_TIMEOUT_SECONDS)
            except (CodexTimeout, TimeoutError, subprocess.TimeoutExpired) as exc:
                raise PhotoTimeout("The photo request timed out.") from exc
            except (RuntimeError, OSError) as exc:
                raise AgentUnavailable(str(exc)) from exc
        return reply
    content = [{"type": "input_text", "text": prompt}]
    for photo in photos:
        content.append({"type": "input_text", "text": f"Photo label: {photo['label']}"})
        content.append({"type": "input_image", "image_url": _jpeg_data_url(photo["bytes"]), "detail": "auto"})
    try:
        # The background worker owns the single retry and checks the job is still current.
        client = _client().with_options(timeout=PHOTO_TIMEOUT_SECONDS, max_retries=0)
        response = client.responses.create(
            model=model_name(),
            instructions="You assess furniture photos for a store employee. Return only the requested structured response.",
            input=[{"role": "user", "content": content}],
            text={"format": {"type": "json_schema", "name": name, "strict": True, "schema": schema}},
        )
    except APITimeoutError as exc:
        raise PhotoTimeout("The photo request timed out.") from exc
    except APIError as exc:
        raise AgentUnavailable("The photo service could not complete the review. Check the connection and model access.") from exc
    return response.output_text


def _read_report(text, photos, existing_checks=(), *, release=False, linked=False):
    try:
        report = json.loads(text.strip().removeprefix("```json").removesuffix("```").strip())
        if not isinstance(report["summary"], str) or not report["summary"].strip():
            raise ValueError("Missing visual summary")
        if not isinstance(report["checks"], list) or not isinstance(report["defects"], list):
            raise ValueError("Missing evidence fields")
        original_defects = report["defects"]
        report = _observed_only(report, photos)
        retained = {id(defect): i for i, defect in enumerate(report["defects"])}
        checks = []
        known_ids = {c["id"] for c in existing_checks}
        for item in report["checks"]:
            check = {k: item[k].strip() for k in ("unknown", "request", "decision")}
            if not all(check.values()):
                raise ValueError("Incomplete evidence check")
            if release:
                check["pass_when"] = item["pass_when"].strip()
                check["requirement"] = item.get("requirement", "other")
                if not check["pass_when"] or check["requirement"] not in ("other", *RULES):
                    raise ValueError("Invalid release condition")
            if linked and "photo_labels" not in item:
                raise ValueError("Supply the source views or an empty list for a physical-only check.")
            if "photo_labels" in item:
                refs = item["photo_labels"]
                if not isinstance(refs, list) or any(ref not in [p["label"] for p in photos] for ref in refs):
                    raise ValueError("Invalid check photo reference")
                check["photo_labels"] = list(dict.fromkeys(refs))
            if "finding_indices" in item:
                links = item["finding_indices"]
                if not isinstance(links, list) or any(type(i) is not int or not 0 <= i < len(original_defects) for i in links):
                    raise ValueError("Invalid photo finding reference")
                check["finding_indices"] = list(dict.fromkeys(retained[id(original_defects[i])] for i in links
                                                             if id(original_defects[i]) in retained))
            prior = item.get("existing_check_id", "")
            if prior:
                if prior not in known_ids:
                    raise ValueError("Unknown existing check")
                check["existing_check_id"] = prior
            checks.append(check)
        labels = {p["label"] for p in photos}
        defects = []
        for defect in report["defects"]:
            if (defect["type"] not in DEFECT_TYPES or defect["photo_label"] not in labels
                    or not 0 <= float(defect["confidence"]) <= 1 or not defect["location"].strip()):
                raise ValueError("Invalid visual observation")
            defects.append(normalize_defect(defect, source="vision"))
        result = {"summary": report["summary"].strip(), "checks": checks, "defects": defects}
        if "photo_quality" in report:
            quality = report["photo_quality"]
            if isinstance(quality, str):
                result["photo_quality"] = quality.strip()
            else:
                if quality["status"] not in ("sufficient", "limited", "unassessable") or not quality["summary"].strip():
                    raise ValueError("Invalid photo quality")
                if any(t["photo_label"] not in labels | {""} or not t["action"].strip() for t in quality["retakes"]):
                    raise ValueError("Invalid retake suggestion")
                result["photo_quality"] = quality
        if release:
            result["release_version"] = 2
        return result
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise AgentUnavailable("The photo assessment was incomplete. Retry before replacing the saved evidence.") from exc


_OVERVIEW_LABELS = ("Front", "Back", "Left side", "Right side")
_PHOTO_ABSENCE = (
    "not provided",
    "not uploaded",
    "not included",
    "no photo",
    "no view",
    "missing photo",
    "missing view",
    "not taken",
    "cannot assess",
    "unable to assess",
    "can't assess",
    "not shown",
    "without a photo",
    "no image",
)


def _observed_only(report: dict, photos: list[dict]) -> dict:
    """Drop comments about overview angles that were never uploaded."""
    present = {str(photo.get("label") or "").strip().lower() for photo in photos}
    absent = [label for label in _OVERVIEW_LABELS if label.lower() not in present]
    if not absent:
        return report
    defects = []
    for item in report.get("defects") or []:
        label = str(item.get("photo_label") or "").strip()
        note = f"{item.get('location') or ''} {item.get('note') or ''}"
        if label.lower() in {name.lower() for name in absent}:
            continue
        if _names_view(note, absent) and _says_photo_missing(note):
            continue
        defects.append(item)
    follow = [
        str(item)
        for item in report.get("follow_up_photos") or []
        if not _names_view(str(item), absent)
    ]
    sentences = re.split(r"(?<=[.!?])\s+", str(report.get("summary") or "").strip())
    kept = [sentence for sentence in sentences if sentence and not (_names_view(sentence, absent) and _says_photo_missing(sentence))]
    summary = " ".join(kept).strip()
    if not summary:
        summary = "No visible defects reported." if not defects else "Marks recorded from the provided photos."
    return {**report, "summary": summary, "follow_up_photos": follow, "defects": defects}


def _names_view(text: str, labels: list[str]) -> bool:
    lowered = text.lower()
    return any(re.search(rf"\b{re.escape(label.lower())}\b", lowered) for label in labels)


def _says_photo_missing(text: str) -> bool:
    lowered = text.lower()
    return any(phrase in lowered for phrase in _PHOTO_ABSENCE)


def ask_agent(messages: list[dict], snapshot: dict, catalog, store, *, evaluation=None) -> tuple[str, list[str]]:
    from recovery.codex import CliResponses
    client = CliResponses() if codex_mode() else _client()
    tools_used: list[str] = []
    items: list = [{"role": message["role"], "content": message["content"]} for message in messages]
    instructions = _instructions(snapshot, store.open_for_case(snapshot["case_id"]))
    results = {}
    draft_id = None

    def next_step():
        from recovery.evidence import release_gaps
        if draft_id:
            return f"Draft {draft_id} saved. Open Hand off to review it."
        if not snapshot["identity_confirmed"]:
            return "Match the physical item to its catalogue article first."
        latest = store.open_for_case(snapshot["case_id"])
        gaps = release_gaps(catalog.product(snapshot["article_id"]), snapshot.get("photo_evidence"))
        if gaps:
            return "Keep the item on hold. Next physical checks: " + " ".join(g["request"] for g in gaps)
        if latest and latest["route_id"] == "hold_for_inspection" and latest["status"] in ("approved", "in_progress", "inspection"):
            return "Record the overall inspection outcome in Team work orders before selecting a recovery action."
        if not snapshot["checklist_confirmed"]:
            return "Confirm the physical fitting count before comparing recovery actions."
        current = evaluation or store.evaluate(snapshot, catalog, last_inspection(latest))
        route = next((r for r in current["routes"] if r["id"] == current["recommended_route_id"]), None)
        return (f"Suggested action: {route['title']}. " if route else "") + current["recommendation_note"] + " Review the options in Choose action."

    try:
        for _ in range(5):
            response = client.responses.create(
                model=model_name(),
                instructions=instructions,
                input=items,
                tools=_TOOLS,
            )
            calls = [item for item in response.output if getattr(item, "type", None) == "function_call"]
            items.extend(response.output)
            if not calls:
                text = (response.output_text or "").strip()
                return text or next_step(), tools_used
            new_call = False
            for call in calls:
                key = (call.name, json.dumps(json.loads(call.arguments or "{}"), sort_keys=True))
                if key not in results:
                    results[key] = _dispatch(call.name, call.arguments, snapshot, catalog, store, evaluation=evaluation)
                    tools_used.append(call.name)
                    new_call = True
                payload = results[key]
                if call.name == "create_ticket" and payload.get("ok"):
                    draft_id = payload["ticket_id"]
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": call.call_id,
                        "output": json.dumps(payload),
                    }
                )
            if not new_call:
                break
    except (APIError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        if not results:
            raise AgentUnavailable(str(exc)) from exc
    return next_step(), tools_used


def _client() -> OpenAI:
    key = api_key()
    if not key:
        raise AgentUnavailable("Add OPENAI_API_KEY to .env, then restart the app.")
    if not model_name():
        raise AgentUnavailable("Set OPENAI_MODEL in .env, then restart the app.")
    return OpenAI(api_key=key)


def _instructions(snapshot: dict, order=None) -> str:
    from recovery.ownership import assignments, local_checks
    packet = snapshot.get("photo_evidence")
    public = {
        "case_id": snapshot["case_id"],
        "channel": snapshot["channel"],
        "component_id": snapshot.get("component_id", snapshot["case_id"]),
        "intake_id": snapshot.get("intake_id", snapshot["case_id"]),
        "unverified_seller_statements": snapshot.get("seller_claims", []),
        "article_id": snapshot["article_id"],
        "identity_confirmed": snapshot["identity_confirmed"],
        "checklist_confirmed": snapshot["checklist_confirmed"],
        "defects": snapshot["defects"],
        "functional_notes": snapshot["functional_notes"],
        "photo_evidence": {
            "observed": packet["assessments"][-1]["summary"],
            "confirmed_component_scope": packet["ownership"]["note"] if assignments(packet) else None,
            "reported": packet["assessments"][-1]["intake"],
            "checks": [{k: c[k] for k in ("unknown", "request", "decision", "status", "findings", "pass_when", "catalogue_condition", "photo_sources") if k in c}
                       for c in local_checks(packet)],
        } if packet else None,
        "missing_qty": snapshot["missing_qty"],
        "damaged_qty": snapshot["damaged_qty"],
        "sale_price_override": snapshot["sale_price"],
        "buyback_credit": snapshot.get("buyback_credit"),
        "valuation": snapshot.get("valuation"),
    }
    if order:
        inspection = last_inspection(order)
        public["work_order"] = {
            "id": order["ticket_id"], "revision": order["revision"], "status": order["status"],
            "action": None if order["status"] == "reassessment" else order["route_title"],
            "latest_staff_inspection": {k: inspection[k] for k in ("outcome", "inspector", "note", "at")}
            if inspection else None,
        }
    return (
        "You are the recovery desk agent. You help a trained employee with one item that is already in stock. "
        "Answer concisely in English. Cover each decision-changing check when explaining missing evidence. "
        "Never identify the product from a photo. The article number is already on the case. "
        "Use each tool result already in this exchange. Once you have the decision and the next check, answer directly. "
        "Prices, eligibility, stock, and labour come from tools. Never invent a price, a part number, or a stock figure. "
        "Photos cannot prove that a hidden fitting is present or missing. Say so when the checklist marks a part as hidden. "
        "Explain outstanding photo checks with the specific evidence requested and the decision it affects. "
        "Use the current work order and the latest signed inspection over superseded findings and earlier chat. "
        "An outstanding inspection order stays on hold until staff record an overall pass, even when individual checks are clear. "
        "After a pass, distinguish the visible defect from the inspector’s findings and use the current eligible actions. "
        "During reassessment the old hold action is historical. An action approved for work still needs to be carried out. "
        "Only employees verify checks. For a recommendation, call evaluate_recovery_options and use three short "
        "bullets: the eligible action, the evidence behind it, and the next staff check or approval. "
        "Distinguish insufficient evidence from a confirmed defect. Quote figures only when they help the decision. "
        "Create a draft ticket only when the employee explicitly asks to save one. You cannot approve a ticket or release an item for sale. "
        "These money figures are prototype assumptions, not live store records. Say that when you quote an amount.\n\n"
        f"Current inspection:\n{json.dumps(public)}"
    )


def _dispatch(name: str, arguments: str, snapshot: dict, catalog, store, *, evaluation=None) -> dict:
    try:
        payload = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return {"ok": False, "error": "The tool arguments were not valid JSON."}
    try:
        if name == "get_case":
            case_id = payload.get("case_id") or snapshot["case_id"]
            current = store.component(case_id) if case_id == snapshot["case_id"] else None
            case = current or catalog.case(case_id)
            return {"ok": True, "case": case}
        if name == "get_product":
            article_id = payload.get("article_id") or snapshot["article_id"]
            return {"ok": True, "product": catalog.product(article_id)}
        if name == "get_manual_parts":
            article_id = payload.get("article_id") or snapshot["article_id"]
            parts = catalog.parts_for(article_id)
            return {"ok": True, "list_status": "listed" if parts else "unknown", "parts": parts}
        if name == "check_spare_stock":
            return {"ok": True, "stock": _stock_view(catalog, store, payload.get("part_id") or "")}
        if name == "get_resources":
            assumptions = catalog.assumptions
            return {
                "ok": True,
                "currency": assumptions.get("currency"),
                "labour_rate_per_hour": assumptions.get("labour_rate_per_hour"),
                "repair_capacity_free": store.repair_capacity_free(catalog),
                "note": assumptions.get("note"),
            }
        if name == "evaluate_recovery_options":
            if evaluation is None:
                result = last_inspection(store.open_for_case(snapshot["case_id"]))
                evaluation = store.evaluate(snapshot, catalog, result)
            return {"ok": True, "evaluation": evaluation}
        if name == "create_ticket":
            return _create_draft(snapshot, catalog, store, payload.get("route_id") or "")
    except KeyError as exc:
        return {"ok": False, "error": f"Unknown id: {exc}"}
    return {"ok": False, "error": f"Unknown tool: {name}"}


def _stock_view(catalog, store, part_id: str) -> list[dict]:
    reserved = store.unavailable_qty()
    rows = []
    for row in catalog.stock_rows:
        if part_id and row["part_id"] != part_id:
            continue
        available = int(row["available_qty"]) - int(reserved.get(row["part_id"]) or 0)
        rows.append(
            {
                "part_id": row["part_id"],
                "available_qty": max(0, available),
                "unit_cost": row["unit_cost"],
                "currency": catalog.assumptions.get("currency"),
            }
        )
    return rows


def _create_draft(snapshot: dict, catalog, store, route_id: str) -> dict:
    try:
        evaluation = store.evaluate(snapshot, catalog)
        review = ticket_review(snapshot, catalog, evaluation, route_id)
        ticket = store.write_review(review)
    except ReviewConflict as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "ticket_id": ticket["ticket_id"], "revision": ticket["revision"], "status": "draft"}


def _jpeg_data_url(raw: bytes) -> str:
    image = Image.open(BytesIO(raw)).convert("RGB")
    image.thumbnail((1280, 1280))
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=85)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def _tool(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {
        "type": "function",
        "name": name,
        "description": description,
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "properties": properties,
            "required": required,
        },
    }


_TOOLS = [
    _tool("get_case", "Read one recovery case.", {"case_id": {"type": "string"}}, ["case_id"]),
    _tool("get_product", "Read one catalogue article.", {"article_id": {"type": "string"}}, ["article_id"]),
    _tool("get_manual_parts", "Read the manual parts list for one article.", {"article_id": {"type": "string"}}, ["article_id"]),
    _tool(
        "check_spare_stock",
        "Read spare-part availability and unit cost. Pass an empty part_id to list every part.",
        {"part_id": {"type": "string"}},
        ["part_id"],
    ),
    _tool("get_resources", "Read labour rate, free repair capacity, and the assumption note.", {}, []),
    _tool(
        "evaluate_recovery_options",
        "Calculate eligibility, cost, revenue, and net recovery for the open inspection. Use this before quoting money.",
        {},
        [],
    ),
    _tool(
        "create_ticket",
        "Explain outstanding photo checks with the specific evidence requested and the decision it affects. "
        "Only employees verify checks. "
        "Create a draft ticket only. You cannot approve it. Use only after the employee asks to save a ticket.",
        {"route_id": {"type": "string"}},
        ["route_id"],
    ),
]
