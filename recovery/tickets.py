"""SQLite tickets. Approval is a staff action; the agent cannot approve."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
import sqlite3
from time import time
from uuid import uuid4
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from recovery.working_copy import merge_progress
from recovery.handoff import ORIGINS, has_seller, item_origin, team_for
from recovery.catalog import Catalog
from recovery.disclosure import disclosure_ready, disclosure_required
from recovery.ownership import CURRENT, assignments, delivery_fingerprint, local_checks, local_defects, local_photos, validate_owners
from recovery.evidence import add_assessment, approval_photos, outstanding, release_gaps
from recovery.schemas import TICKET_STATUSES, normalize_defect
from recovery.release import FITTING_REQUIREMENTS, OPTIONAL_REQUIREMENTS, minimum_requirements
from recovery.review import (
    ReviewConflict, can_edit_condition, decision_comparison, evaluate_snapshot, handoff_blocker,
    last_inspection, physical_inspection, reopened_draft, ticket_review, valuation_matches,
)
from recovery.valuation import counted_issues, fitting_issues
from recovery.intake_valuation import confirm_offer, issued_receipt


STATUSES = TICKET_STATUSES
LEGACY_DEPARTMENTS = {"hold_for_inspection": "Inspection", "clean_and_repair": "Repair bench",
               "sell_without_repair": "As-Is sales", "recover_parts": "Parts recovery", "recycle": "Material recycling"}


DEPARTMENTS = {route: team_for(route) for route in LEGACY_DEPARTMENTS}


def _initial_fittings(component):
    rows = component.get("progress", {}).get("counts")
    reported = {r["part_id"]: r["qty"] for r in component.get("reported_missing", [])}
    return counted_issues(rows) if rows else fitting_issues(reported, {})


def changed_item_photos(component, reviewed):
    if component is None or "intake_photos" not in component:
        return []
    current = component["intake_photos"]
    return sorted(label for label in current.keys() | reviewed.keys() if current.get(label) != reviewed.get(label))


class TicketStore:
    schema_version = 4

    def __init__(self, path: Path, catalog_root: Path | None = None, *, staff_teams=None):
        self.staff_teams = staff_teams
        self.catalog_root = catalog_root
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._session() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tickets (
                    ticket_id TEXT PRIMARY KEY,
                    case_id TEXT NOT NULL,
                    article_id TEXT NOT NULL,
                    manual_id TEXT NOT NULL,
                    route_id TEXT NOT NULL,
                    route_title TEXT NOT NULL,
                    condition_summary TEXT NOT NULL,
                    defects_json TEXT NOT NULL,
                    parts_json TEXT NOT NULL,
                    actions_json TEXT NOT NULL,
                    labour_minutes REAL,
                    estimated_revenue REAL,
                    estimated_cost REAL,
                    net_recovery REAL,
                    currency TEXT NOT NULL,
                    assumptions_note TEXT NOT NULL,
                    status TEXT NOT NULL,
                    assignee TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    history_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS unresolved_holds (
                    case_id TEXT PRIMARY KEY, defects_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS intake_components (
                    case_id TEXT PRIMARY KEY, intake_id TEXT NOT NULL, component_id TEXT NOT NULL,
                    article_id TEXT NOT NULL, case_json TEXT NOT NULL, UNIQUE(intake_id, component_id)
                );
                CREATE INDEX IF NOT EXISTS intake_staff_recent ON intake_components(
                    json_extract(case_json,'$.registered_by'),
                    coalesce(json_extract(case_json,'$.updated_at'), json_extract(case_json,'$.registered_at')) DESC);
                CREATE INDEX IF NOT EXISTS tickets_case_recent ON tickets(case_id, updated_at DESC);
                CREATE TABLE IF NOT EXISTS photo_tags (
                    case_id TEXT NOT NULL, label TEXT NOT NULL, digest TEXT NOT NULL, tag TEXT NOT NULL,
                    PRIMARY KEY (case_id, label, digest)
                );
                CREATE TABLE IF NOT EXISTS photo_evidence (
                    case_id TEXT PRIMARY KEY, packet_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS photo_jobs (
                    case_id TEXT NOT NULL, kind TEXT NOT NULL, fingerprint TEXT NOT NULL, job_id TEXT NOT NULL,
                    status TEXT NOT NULL, metadata_json TEXT NOT NULL, result_json TEXT, error TEXT, deadline REAL NOT NULL,
                    PRIMARY KEY (case_id, kind)
                );
                CREATE INDEX IF NOT EXISTS tickets_queue ON tickets(created_at DESC, ticket_id DESC);
                CREATE INDEX IF NOT EXISTS tickets_queue_status ON tickets(status, created_at DESC, ticket_id DESC);
                CREATE INDEX IF NOT EXISTS tickets_queue_id_nocase ON tickets(ticket_id COLLATE NOCASE);
                CREATE INDEX IF NOT EXISTS tickets_queue_case_nocase ON tickets(case_id COLLATE NOCASE);
                CREATE INDEX IF NOT EXISTS tickets_queue_staff_nocase ON tickets(assignee COLLATE NOCASE);
                CREATE TABLE IF NOT EXISTS reservations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ticket_id TEXT NOT NULL,
                    part_id TEXT NOT NULL,
                    qty INTEGER NOT NULL
                );
                """
            )

            conn.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(tickets)")}
            if "revision" not in columns:
                conn.execute("ALTER TABLE tickets ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
            if "review_json" not in columns:
                conn.execute("ALTER TABLE tickets ADD COLUMN review_json TEXT")

            for field in ("received_by", "received_at"):
                if field not in columns:
                    conn.execute(f"ALTER TABLE tickets ADD COLUMN {field} TEXT")
            if "department" not in columns:
                conn.execute("ALTER TABLE tickets ADD COLUMN department TEXT")
                conn.executemany("UPDATE tickets SET department=? WHERE route_id=?",
                                 [(team, route) for route, team in DEPARTMENTS.items()])
            # Preserve named assignees on older orders. Only translate the old routing labels.
            if conn.execute("PRAGMA user_version").fetchone()[0] < 4:
                for route, old in LEGACY_DEPARTMENTS.items():
                    team = team_for(route)
                    conn.execute("UPDATE tickets SET department=? WHERE route_id=? AND (department=? OR department IS NULL)",
                                 (team, route, old))
                    conn.execute("UPDATE tickets SET assignee=? WHERE route_id=? AND assignee=?", (team, route, old))
                conn.execute("PRAGMA user_version=4")
            columns = {r["name"] for r in conn.execute("PRAGMA table_info(reservations)")}
            if "state" not in columns:
                conn.execute("ALTER TABLE reservations ADD COLUMN state TEXT NOT NULL DEFAULT 'reserved'")
                # Keep legacy closed allocations unavailable until verified against the physical count.
                conn.execute("UPDATE reservations SET state='legacy_unreconciled' WHERE ticket_id IN "
                             "(SELECT ticket_id FROM tickets WHERE status='closed')")

    def component(self, case_id):
        with self._session() as conn:
            row = conn.execute("SELECT case_json FROM intake_components WHERE case_id=?", (case_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def intake_components(self):
        with self._session() as conn:
            return [json.loads(r[0]) for r in conn.execute("SELECT case_json FROM intake_components ORDER BY rowid")]

    def receive(self, articles, seller_claim="", intake_id=None, seller_source="", *, confirmed=False, match_photo=None, registered_by=None, origin="internal_recovery"):
        """Create one physical instance per component, even when two labels have the same SKU."""
        catalog = Catalog.load(self.catalog_root)
        if not articles or any(a not in catalog.products_by_id for a in articles):
            raise ReviewConflict("Select a catalogue article for each incoming component.")
        if match_photo is not None and not confirmed:
            raise ReviewConflict("Confirm the catalogue match before attaching the identification photo.")
        if confirmed and len(articles) != 1:
            raise ReviewConflict("Confirm each physical item separately.")
        if origin not in ORIGINS:
            raise ReviewConflict("Choose the item source.")
        photos = {"Item photo": self.archive_photo(match_photo)} if match_photo is not None else {}
        receipt = intake_id or "IN-" + uuid4().hex[:12]
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute("SELECT case_json FROM intake_components WHERE intake_id=? ORDER BY rowid",
                                    (receipt,)).fetchall()
            if previous:
                rows = [json.loads(r[0]) for r in previous]
                if ([r["article_id"] for r in rows] != list(articles)
                        or (confirmed and (not rows[0].get("identity_confirmed")
                                           or rows[0].get("intake_photos", {}).get("Item photo") != photos.get("Item photo")))
                        or rows[0].get("origin", origin) != origin
                        or rows[0].get("registered_by") != registered_by
                        or rows[0].get("seller_source", "") != seller_source.strip()
                        or rows[0]["seller_claims"] != ([seller_claim.strip()] if seller_claim.strip() else [])):
                    raise ReviewConflict("This intake identifier is already in use.")
                return rows
            if any(c.get("intake_id", c["case_id"]) == receipt for c in catalog.cases):
                raise ReviewConflict("This intake identifier is already in use.")
            rows = []
            for i, article in enumerate(articles, 1):
                key = f"C{i:02}"
                case = dict(case_id=f"{receipt}-{key}", intake_id=receipt, component_id=key,
                            article_id=article, channel="internal_recovery", origin=origin, intake="New physical intake.",
                            seller_claims=[seller_claim.strip()] if seller_claim.strip() else [])
                if registered_by:
                    case.update(registered_by=registered_by, registered_at=_now())
                if confirmed:
                    case.update(identity_confirmed=True, intake_photos=photos)
                if seller_source.strip():
                    case["seller_source"] = seller_source.strip()
                conn.execute("INSERT INTO intake_components VALUES (?,?,?,?,?)",
                             (case["case_id"], receipt, key, article, json.dumps(case)))
                rows.append(case)
            return rows

    def confirm_origin(self, case_id, origin, employee):
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT case_json FROM intake_components WHERE case_id=?", (case_id,)).fetchone()
            case = json.loads(row[0]) if row else {}
            if not employee or not case or case.get("registered_by") not in (None, employee) or origin not in ORIGINS:
                raise ReviewConflict("The registering employee must confirm the source.")
            if item_origin(case) not in (None, origin):
                raise ReviewConflict("The item source was already confirmed.")
            case["origin"] = origin
            conn.execute("UPDATE intake_components SET case_json=? WHERE case_id=?", (json.dumps(case), case_id))

    def reconcile_fittings(self, case_id, article, rows, expected_revision):
        """Reopen an affected check while preserving the earlier staff findings and receipts."""
        issues = counted_issues(rows)
        with self._session() as conn:
            packet = self._edit_evidence(conn, case_id, expected_revision, article)
            if not packet or packet.get("fitting_issues", {}) == issues:
                return False
            if packet["assessments"][-1]["article"] != article:
                raise ReviewConflict("Review the correct article before confirming its fittings.")
            packet["fitting_issues"] = issues
            packet["revision"] += 1
            recheck = False
            for check in local_checks(packet):
                if check.get("requirement") in FITTING_REQUIREMENTS and check["status"] == "verified":
                    check["status"] = "pending"
                    recheck = True
            _save_evidence(conn, case_id, packet)
            return recheck

    @staticmethod
    def _require_current_count(snapshot, packet, case):
        if not packet:
            return
        issues = fitting_issues(snapshot.get("missing_qty", {}), snapshot.get("damaged_qty", {}))
        saved_rows = (case or {}).get("progress", {}).get("counts")
        if issues != packet.get("fitting_issues", {}) or (saved_rows and counted_issues(saved_rows) != issues):
            raise ReviewConflict("Fitting counts changed. Reconfirm the count and review the physical checks.")

    def _check_valuation_evidence(self, conn, case, snapshot, valuation, product):
        packet = _photo_evidence(conn, case["case_id"])
        self._require_current_count(snapshot, packet, case)
        order = self._condition_order(conn, case["case_id"])
        if order and order["status"] in ("approved", "inspection", "in_progress"):
            raise ReviewConflict("This work order has already been handed off.")
        pending_hold = conn.execute("SELECT 1 FROM unresolved_holds WHERE case_id=?", (case["case_id"],)).fetchone()
        if (not snapshot["identity_confirmed"] or pending_hold
                or release_gaps(product, packet) or changed_item_photos(case, snapshot["photos"])
                or packet["assessments"][-1]["photos"] != snapshot["photos"]
                or not valuation_matches(dict(snapshot, photo_evidence=packet), valuation)):
            raise ReviewConflict("The condition changed. Review the latest checks and photos.")

    def confirm_valuation(self, snapshot, valuation, previous):
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            case_id = snapshot["case_id"]
            case = self._validate_component(conn, case_id, snapshot["article_id"])
            if not case or not valuation.get("confirmed_by") or item_origin(case) not in ORIGINS:
                raise ReviewConflict("Confirm the staff account and intake source before grading.")
            catalog = Catalog.load(self.catalog_root)
            self._check_valuation_evidence(conn, case, snapshot, valuation, catalog.product(case["article_id"]))
            if case.get("confirmed_valuation") != previous:
                raise ReviewConflict("Another employee revised this valuation. Review the saved offer.")
            valuation = confirm_offer(case, valuation, catalog)
            case["confirmed_valuation"] = valuation
            conn.execute("UPDATE intake_components SET case_json=? WHERE case_id=?", (json.dumps(case), case_id))
            return valuation

    def record_refund(self, snapshot, valuation, employee):
        """Record a single issued amount under the same lock as the evidence check."""
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            case_id = snapshot["case_id"]
            case = self._validate_component(conn, case_id, snapshot["article_id"])
            if not has_seller(case) or not employee or case.get("registered_by") not in (None, employee):
                raise ReviewConflict("Only the registering employee may record this customer payment.")
            saved = case.get("confirmed_valuation")
            receipt = case.get("refund_receipt")
            if receipt:
                return receipt
            product = Catalog.load(self.catalog_root).product(case["article_id"])
            self._check_valuation_evidence(conn, case, snapshot, valuation, product)
            if saved != valuation or not valuation.get("offer"):
                raise ReviewConflict("The offer changed. Review it before recording payment.")
            receipt = dict(at=_now(), by=employee, amount=valuation["offer"], grade=valuation["grade"])
            case["refund_receipt"] = receipt
            saved["refund_issued"] = receipt
            conn.execute("UPDATE intake_components SET case_json=? WHERE case_id=?", (json.dumps(case), case_id))
            return receipt

    def save_progress(self, case_id, employee, previous, progress, *, resolution=None):
        """Update the working copy without overwriting a concurrent photo or progress edit."""
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT case_json FROM intake_components WHERE case_id=?", (case_id,)).fetchone()
            case = json.loads(row[0]) if row else {}
            if not employee or case.get("registered_by") != employee:
                raise ReviewConflict("This registration belongs to another employee.")
            current = case.get("progress", {})
            if current == progress:
                return current
            if current != previous:
                choices = resolution[1] if resolution and resolution[0] == current else None
                progress = merge_progress(previous, progress, current, choices)
            receipt = issued_receipt(case)
            if receipt:
                case["refund_receipt"] = receipt
                if progress.get("valuation"):
                    progress = dict(progress, valuation=dict(progress["valuation"], refund_issued=receipt))
            case.update(progress=progress, updated_at=_now())
            conn.execute("UPDATE intake_components SET case_json=? WHERE case_id=?", (json.dumps(case), case_id))
            return progress

    def photo_tags(self, case_id):
        with self._session() as conn:
            rows = conn.execute("SELECT label, digest, tag FROM photo_tags WHERE case_id=?", (case_id,))
            return {(label, digest): tag for label, digest, tag in rows}

    def photo_tag(self, case_id, label, digest):
        with self._session() as conn:
            row = conn.execute("SELECT tag FROM photo_tags WHERE case_id=? AND label=? AND digest=?",
                               (case_id, label, digest)).fetchone()
            return row[0] if row else None

    def set_photo_tag(self, case_id, label, digest, tag):
        with self._session() as conn:
            if tag is None:
                conn.execute("DELETE FROM photo_tags WHERE case_id=? AND label=? AND digest=?", (case_id, label, digest))
            else:
                conn.execute("INSERT INTO photo_tags VALUES (?,?,?,?) ON CONFLICT(case_id,label,digest) "
                             "DO UPDATE SET tag=excluded.tag", (case_id, label, digest, tag))

    def update_intake_photos(self, case_id, before, after):
        """Merge changes to this physical item without replacing untouched photos."""
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT case_json FROM intake_components WHERE case_id=?", (case_id,)).fetchone()
            if not row:
                raise ReviewConflict("This received item is unavailable.")
            ticket = self._condition_order(conn, case_id)
            if not can_edit_condition(ticket):
                raise ReviewConflict("This work order has left evidence collection.")
            case = json.loads(row[0])
            photos = dict(case.get("intake_photos", before))
            renamed = {}
            for label in sorted(before.keys() | after.keys()):
                if before.get(label) == after.get(label):
                    continue
                if photos.get(label) not in (before.get(label), after.get(label)):
                    # Two phones can both allocate “Album photo 1”. Keep independent
                    # uploads under distinct labels, leaving existing references intact.
                    if label in after:
                        number = 2
                        while f"{label} ({number})" in photos or f"{label} ({number})" in after:
                            number += 1
                        renamed[label] = f"{label} ({number})"
                        photos[renamed[label]] = after[label]
                        continue
                    # A stale removal must not delete a newer image under that label.
                    continue
                if label in after:
                    photos[label] = after[label]
                else:
                    photos.pop(label, None)
            case["intake_photos"] = photos
            conn.execute("UPDATE intake_components SET case_json=? WHERE case_id=?", (json.dumps(case), case_id))
            return photos, renamed

    def archive_photo(self, data):
        digest = hashlib.sha256(data).hexdigest()
        path = self.path.parent / "evidence-photos" / digest
        path.parent.mkdir(exist_ok=True)
        if not path.exists():
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
                file.write(data)
            Path(file.name).replace(path)
        return digest

    def archived_photo(self, digest):
        if not re.fullmatch(r"[0-9a-f]{64}", digest):
            return None
        path = self.path.parent / "evidence-photos" / digest
        return path.read_bytes() if path.is_file() else None

    def photo_evidence(self, case_id):
        with self._session() as conn:
            return _photo_evidence(conn, case_id)

    def save_photo_assessment(self, case_id, article, intake, photos, report, expected_revision, *, staff_notes=(), employee=""):
        with self._session() as conn:
            packet = self._edit_evidence(conn, case_id, expected_revision, article=article)
            component = self._validate_component(conn, case_id, article) or {}
            catalog = Catalog.load(self.catalog_root)
            product = catalog.products_by_id.get(article)
            if product is None:
                raise ReviewConflict("Confirm the article against the current catalogue before saving evidence.")
            try:
                requirements = minimum_requirements(product)
            except ValueError as exc:
                raise ReviewConflict(str(exc)) from exc
            if report.get("release_version") == 2:
                if any(not c.get("pass_when", "").strip() for c in report["checks"]):
                    raise ReviewConflict("Record an observable acceptance condition for each requested check.")
                report = {**report, "release_profile": product.get("release_profile")}
            elif packet and packet["assessments"][-1].get("release_version") == 2:
                raise ReviewConflict("Use the current release-condition assessment for this case.")
            previous = packet["assessments"][-1] if packet else {}
            new_defects = []
            for raw in report["defects"]:
                label = raw.get("photo_label")
                if label not in photos:
                    raise ReviewConflict("A visual observation must reference a supplied component photo.")
                ref = dict(case_id=case_id, article_id=article, label=label, sha256=photos[label],
                           assessment=len((packet or {}).get("assessments", [])) + 1)
                new_defects.append({**normalize_defect(raw, "vision"), "evidence_ref": ref})
            for note in staff_notes:
                label = note.get("photo_label", "")
                if label and label not in photos:
                    raise ReviewConflict("Select a photo from this assessment or choose In person.")
                if not all(value.strip() for value in (employee, note.get("location", ""), note.get("note", ""))):
                    raise ReviewConflict("A staff observation needs a location, note and observer.")
                ref = dict(case_id=case_id, article_id=article, label=label, sha256=photos.get(label),
                           assessment=len((packet or {}).get("assessments", [])) + 1, employee=employee.strip())
                new_defects.append({**normalize_defect(note, "staff_report"), "evidence_ref": ref})
            for old in previous.get("defects", []):
                if (report.get("origin") in ("staff_checklist", "staff_observation") or old.get("source") == "staff_report"
                        or old["type"] in catalog.assumptions["safety_defect_types"]):
                    # A new image set cannot silently clear an earlier safety observation.
                    ref = dict(case_id=case_id, article_id=article, label=old["photo_label"],
                               sha256=previous["photos"].get(old["photo_label"]), assessment=len(packet["assessments"]))
                    if not any((d["type"], d["location"]) == (old["type"], old["location"]) for d in new_defects):
                        new_defects.append({**old, "evidence_ref": old.get("evidence_ref", ref)})
            report = {**report, "defects": new_defects}
            report = {**report, "review_ownership": _multi_item_intake(conn, component, catalog), "case_id": case_id, "component_id": component.get("component_id", case_id),
                      "intake_id": component.get("intake_id", case_id), "seller_claims": component.get("seller_claims", []),
                      "seller_source": component.get("seller_source", ""), "origin": report.get("origin", "vision")}
            packet = add_assessment(packet, article=article, intake=intake, photos=photos,
                                    report=report, at=_now(), requirements=requirements)
            if not previous:
                packet["fitting_issues"] = _initial_fittings(component)
            _save_evidence(conn, case_id, packet)
            return packet

    def add_component_defect(self, case_id, article, photos, defect, employee, expected_revision):
        """Persist a staff observation on the received component, including a physical-only finding."""
        if not employee.strip() or not defect.get("location", "").strip():
            raise ReviewConflict("Record the observer and the defect location.")
        with self._session() as conn:
            packet = self._edit_evidence(conn, case_id, expected_revision, article)
            component = self._validate_component(conn, case_id, article)
            last = packet["assessments"][-1] if packet else {}
            if not component:
                raise ReviewConflict("Select a received component.")
            if packet and last["photos"] != photos:
                raise ReviewConflict("Assess the changed photos before adding an observation.")
            label = defect.get("photo_label", "")
            if label and label not in photos:
                raise ReviewConflict("Choose an archived photo from this component.")
            record = normalize_defect(defect, "staff_report")
            record["evidence_ref"] = dict(case_id=case_id, article_id=article, label=label,
                sha256=photos.get(label), assessment=len((packet or {}).get("assessments", [])) + 1,
                employee=employee.strip())
            catalog = Catalog.load(self.catalog_root)
            report = dict(case_id=case_id, component_id=component.get("component_id", case_id), intake_id=component.get("intake_id", case_id),
                seller_claims=component.get("seller_claims", []), seller_source=component.get("seller_source", ""),
                origin="staff_observation", review_ownership=_multi_item_intake(conn, component, catalog), summary="Staff observation added.",
                release_version=2, defects=[*last.get("defects", []), record], checks=[])
            packet = add_assessment(packet, article=article, intake=last.get("intake", component.get("intake", "")),
                photos=photos, report=report, at=_now(), requirements=minimum_requirements(catalog.product(article)))
            if not last:
                packet["fitting_issues"] = _initial_fittings(component)
            _save_evidence(conn, case_id, packet)
            return packet

    def confirm_ownership(self, case_id, owners, employee, note, expected_revision):
        """Confirm a complete assessment and deliver sibling evidence in one transaction."""
        if not employee.strip():
            raise ReviewConflict("Enter the employee confirming evidence ownership.")
        with self._session() as conn:
            packet = self._edit_evidence(conn, case_id, expected_revision)
            if not packet:
                raise ReviewConflict("Open an assessment before assigning evidence.")
            source = packet["assessments"][-1]
            catalog = Catalog.load(self.catalog_root)
            components = catalog.cases + [json.loads(r[0]) for r in conn.execute(
                "SELECT case_json FROM intake_components WHERE intake_id=?", (source["intake_id"],))]
            siblings = {c["case_id"]: c for c in components if c.get("intake_id") == source["intake_id"]
                        and c["case_id"] != case_id}
            try:
                validate_owners(packet, owners, siblings, note)
            except ValueError as exc:
                raise ReviewConflict(str(exc)) from exc
            previous = assignments(packet)
            for key, target in previous.items():
                if target in siblings and owners[key] != target:
                    raise ReviewConflict("This evidence was delivered. Correct its ownership on the receiving component.")
            deliveries = packet.setdefault("deliveries", {})
            for target in sorted(set(owners.values()) & siblings.keys()):
                keys = {k for k, v in owners.items() if v == target and previous.get(k) != target}
                fingerprints = {k: delivery_fingerprint(packet, k) for k in keys}
                delivered = set(deliveries.get(target, []))
                fresh = {k for k, digest in fingerprints.items() if digest not in delivered}
                if fresh:
                    self._deliver_evidence(conn, catalog, siblings[target], source, packet, fresh)
                    deliveries[target] = sorted(delivered | set(fingerprints.values()))
            for check in packet["checks"]:
                key = "check:" + check["id"]
                if previous and previous[key] != owners[key]:
                    check["status"] = "pending"
            event = dict(assessment=len(packet["assessments"]), assignments=dict(owners),
                         employee=employee.strip(), note=note.strip(), at=_now())
            packet["ownership"] = event
            for check in local_checks(packet):
                findings = check.get("findings", [])
                if findings and any(label not in local_photos(packet) for label in findings[-1].get("photos", {})):
                    check["status"] = "pending"
            packet.setdefault("ownership_history", []).append(event)
            packet["revision"] += 1
            _save_evidence(conn, case_id, packet)
            return packet

    def _deliver_evidence(self, conn, catalog, component, source, packet, keys):
        target = component["case_id"]
        article = component["article_id"]
        existing = _photo_evidence(conn, target)
        self._edit_evidence(conn, target, (existing or {}).get("revision", 0), article)
        last = existing["assessments"][-1] if existing else {}
        photos = dict(component.get("intake_photos", last.get("photos", {})))
        defects = list(last.get("defects", []))

        def attach(label, digest):
            if label in photos and photos[label] != digest:
                label = f"{label} [{digest}]"
            photos[label] = digest
            return label

        for label, digest in source["photos"].items():
            if "photo:" + label in keys:
                attach(label, digest)
        for i, item in enumerate(source["defects"]):
            if f"defect:{i}" in keys:
                ref = item["evidence_ref"]
                defect = {**item, "photo_label": attach(item["photo_label"], ref["sha256"]) if ref.get("sha256") else ""}
                if defect not in defects:
                    defects.append(defect)
        checks = []
        for check in packet["checks"]:
            if "check:" + check["id"] in keys:
                checks.append({**{k: check[k] for k in ("unknown", "request", "decision", "requirement", "pass_when") if k in check},
                               "photo_labels": [attach(p["label"], p["sha256"]) for p in check.get("photo_sources", [])]})
        if "intake_photos" in component:
            conn.execute("UPDATE intake_components SET case_json=json_set(case_json,'$.intake_photos',json(?)) WHERE case_id=?",
                         (json.dumps(photos), target))
        report = dict(origin="staff_assignment", summary="Evidence assigned from " + source["case_id"],
                      transferred_from=source["case_id"], transferred_assessment=len(packet["assessments"]),
                      transferred_entries=sorted(keys), case_id=target, intake_id=component["intake_id"],
                      component_id=component["component_id"], seller_claims=component.get("seller_claims", []),
                      seller_source=component.get("seller_source", ""), review_ownership=True,
                      defects=defects, checks=checks)
        updated = add_assessment(existing, article=article, intake=last.get("intake", component.get("intake", "")),
                                 photos=photos, report=report, at=_now(),
                                 requirements=minimum_requirements(catalog.product(article)))
        _save_evidence(conn, target, updated)

    def _validate_component(self, conn, case_id, article):
        row = conn.execute("SELECT case_json FROM intake_components WHERE case_id=?", (case_id,)).fetchone()
        case = json.loads(row[0]) if row else next((c for c in Catalog.load(self.catalog_root).cases
                                                     if c["case_id"] == case_id), None)
        if case and case["article_id"] != article:
            raise ReviewConflict("The selected article belongs to a different physical component.")
        return case

    def start_staff_checks(self, case_id, article, photos, expected_revision, intake=""):
        return self.save_photo_assessment(case_id, article, intake, photos, {
            "release_version": 2, "summary": "Staff inspection checklist opened.",
            "origin": "staff_checklist", "defects": [], "checks": [],
        }, expected_revision)

    def add_manual_note(self, case_id, note, photos, employee, expected_revision):
        if not employee or not (note.strip() or photos):
            raise ReviewConflict("Add an observation or an inspection photo.")
        with self._session() as conn:
            packet = self._edit_evidence(conn, case_id, expected_revision)
            if not packet:
                raise ReviewConflict("Open the condition checklist before adding a handover note.")
            packet.setdefault("manual_notes", []).append({
                "at": _now(), "employee": employee, "note": note.strip(), "photos": photos,
            })
            packet["revision"] += 1
            _save_evidence(conn, case_id, packet)
            return packet["revision"]

    def record_check(self, case_id, check_id, outcome, employee, finding, expected_revision, photo_labels=(), *,
                     actor="", functional_issue=False, attachments=None):
        if outcome not in ("verified", "failed", "unable_to_verify", "not_applicable") or not employee.strip() or not finding.strip():
            raise ReviewConflict("Choose a check result and describe what you checked.")
        with self._session() as conn:
            packet = self._edit_evidence(conn, case_id, expected_revision)
            check = next((c for c in (packet or {}).get("checks", []) if c["id"] == check_id), None)
            if check is None or check not in local_checks(packet):
                raise ReviewConflict("This check is no longer available.")
            if outcome == "not_applicable" and (not check.get("catalogue_condition") or check.get("requirement") not in OPTIONAL_REQUIREMENTS):
                raise ReviewConflict("This physical check is mandatory for the component.")
            source = packet["assessments"][-1]
            if any(label not in local_photos(packet) for label in photo_labels):
                raise ReviewConflict("Select source images from the current component.")
            if functional_issue and outcome != "failed":
                raise ReviewConflict("Record a functional issue as Issue found.")
            attachments = attachments or {}
            for digest in attachments.values():
                raw = self.archived_photo(digest)
                if raw is None or hashlib.sha256(raw).hexdigest() != digest:
                    raise ReviewConflict("The supporting photo could not be verified.")
            check["findings"].append({"at": _now(), "employee": employee.strip(), "finding": finding.strip(),
                                      "outcome": outcome, "assessment": len(packet["assessments"]),
                                      "case_id": case_id, "article_id": source["article"], "source": "staff_inspection",
                                      "photos": {**{k: source["photos"][k] for k in photo_labels}, **attachments},
                                      "pass_when": check.get("pass_when"), "catalogue_condition": check.get("catalogue_condition")})
            if functional_issue:
                check["findings"][-1]["functional_issue"] = True
            if actor:
                check["findings"][-1]["recorded_by"] = actor
            check["status"] = outcome
            packet["revision"] += 1
            _save_evidence(conn, case_id, packet)
            return packet

    def _edit_evidence(self, conn, case_id, expected_revision, article=None):
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        packet = _photo_evidence(conn, case_id)
        if (packet or {}).get("revision", 0) != expected_revision:
            raise ReviewConflict("Photo evidence changed. Review the latest checks and retry.")
        ticket = self._condition_order(conn, case_id)
        if not can_edit_condition(ticket):
            raise ReviewConflict("This ticket has left evidence collection.")
        if ticket and ticket["route_id"] == "hold_for_inspection" and article and article != ticket["article_id"]:
            raise ReviewConflict("Reopen the original article before assessing this hold.")
        return packet

    def _condition_order(self, conn, case_id):
        row = conn.execute("SELECT * FROM tickets WHERE case_id=? ORDER BY "
                           "(status NOT IN ('closed','cancelled')) DESC, rowid DESC LIMIT 1", (case_id,)).fetchone()
        return self._row(row) if row else None

    def unresolved_hold(self, case_id):
        with self._session() as conn:
            row = conn.execute("SELECT defects_json FROM unresolved_holds WHERE case_id=?", (case_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def reserved_qty(self) -> dict[str, int]:
        with self._session() as conn:
            return _stock_totals(conn, active_only=True)

    def repair_capacity_free(self, catalog):
        with self._session() as conn:
            return max(0, int(catalog.assumptions["repair_capacity_free"]) - _active_repairs(conn))

    def evaluate(self, snapshot, catalog, inspection_result=None):
        with self._session() as conn:
            conn.execute("BEGIN")
            return evaluate_snapshot(snapshot, catalog, _stock_totals(conn), inspection_result,
                                     active_repairs=_active_repairs(conn))

    def unavailable_qty(self):
        with self._session() as conn:
            return _stock_totals(conn)

    def reconcile_legacy_stock(self, ticket_id, allocation_id, state, employee, finding, expected_revision, *, actor=""):
        if state not in ("consumed", "released") or not employee.strip() or not finding.strip():
            raise ReviewConflict("Record the stock reconciliation outcome, reviewer and physical count.")
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tickets WHERE ticket_id=?", (ticket_id,)).fetchone()
            if not row or row["revision"] != expected_revision:
                raise ReviewConflict("Review the current work order before reconciling stock.")
            self._require_receiving_team(row["route_id"], actor)
            entries = conn.execute("SELECT id, part_id, qty FROM reservations WHERE ticket_id=? AND id=? AND state='legacy_unreconciled'",
                                   (ticket_id, allocation_id)).fetchall()
            if not entries:
                raise ReviewConflict("No historical allocation remains to reconcile.")
            conn.execute("UPDATE reservations SET state=? WHERE ticket_id=? AND id=? AND state='legacy_unreconciled'", (state, ticket_id, allocation_id))
            event = dict(at=_now(), status=row["status"], revision=expected_revision+1,
                         employee=employee.strip(), note=finding.strip(), inventory=[dict(r, state=state) for r in entries])
            history = json.loads(row["history_json"]) + [event]
            conn.execute("UPDATE tickets SET revision=?, history_json=?, updated_at=? WHERE ticket_id=?",
                         (event["revision"], json.dumps(history), event["at"], ticket_id))

    def allocations(self, ticket_id):
        with self._session() as conn:
            return [dict(row) for row in conn.execute("SELECT id, part_id, qty, state FROM reservations WHERE ticket_id=? ORDER BY id", (ticket_id,))]

    def workspace_components(self, case_id, *, include_unassigned=False):
        with self._session() as conn:
            if case_id:
                rows = conn.execute("SELECT case_json FROM intake_components WHERE intake_id=("
                                    "SELECT intake_id FROM intake_components WHERE case_id=?) ORDER BY rowid", (case_id,))
            elif include_unassigned:
                rows = conn.execute("SELECT case_json FROM intake_components WHERE json_extract(case_json,'$.registered_by') IS NULL")
            else:
                return []
            return [json.loads(row[0]) for row in rows]

    def staff_page(self, employee, products, *, scope, query="", page=0, size=10):
        if not products:
            return [], 0
        query = query.strip().casefold()
        supported = tuple(products)
        conditions = ["json_extract(i.case_json,'$.registered_by')=?", "i.article_id IN (" + ",".join("?" for _ in supported) + ")"]
        params = [employee, *supported]
        waiting = "(t.route_id='hold_for_inspection' AND t.status IN ('approved','inspection','in_progress'))"
        ready = "(t.status IS NULL OR t.status IN ('draft','reassessment'))"
        if scope != "all":
            conditions.append({"waiting": waiting, "ready": ready, "open": f"({waiting} OR {ready})"}[scope])
        if query:
            matching = [article for article, product in products.items()
                        if query in (product['name'] + ' ' + article).casefold() or query == article.replace('.', '')]
            conditions.append("(instr(lower(i.case_id),?)>0 OR i.article_id IN ("
                              + ",".join("?" for _ in matching) + "))")
            case_query = "-".join(part.strip() for part in query.split("·"))
            params.extend([case_query, *matching])
        source = (" FROM intake_components i LEFT JOIN tickets t ON t.ticket_id=(SELECT ticket_id FROM tickets "
                  "WHERE case_id=i.case_id ORDER BY (status IN ('closed','cancelled')), updated_at DESC,rowid DESC LIMIT 1)"
                  " WHERE " + " AND ".join(conditions))
        with self._session() as conn:
            conn.execute("BEGIN")
            total = conn.execute("SELECT count(*)" + source, params).fetchone()[0]
            if size is None:
                size = max(1, total)
            page = min(page, max(0, (total - 1) // size))
            rows = conn.execute("SELECT i.case_json,t.ticket_id,t.route_id,t.route_title,t.status,"
                                "json_extract(t.history_json,'$[#-1].outcome') AS inspection_outcome, "
                                "(SELECT packet_json FROM photo_evidence WHERE case_id=i.case_id) AS evidence" + source +
                                " ORDER BY coalesce(json_extract(i.case_json,'$.updated_at'),"
                                "json_extract(i.case_json,'$.registered_at')) DESC, i.rowid DESC LIMIT ? OFFSET ?",
                                (*params, size, page * size))
            result = []
            for row in rows:
                result.append((json.loads(row["case_json"]), dict(row) if row["ticket_id"] else None,
                               json.loads(row["evidence"]) if row["evidence"] else None))
            return result, total

    def photo_job(self, case_id, kind, fingerprint=None):
        with self._session() as conn:
            row = conn.execute("SELECT * FROM photo_jobs WHERE case_id=? AND kind=?", (case_id, kind)).fetchone()
        if row is not None and fingerprint is not None and row["fingerprint"] != fingerprint:
            return None
        if row is None:
            return None
        job = dict(row)
        job["metadata"] = json.loads(job.pop("metadata_json"))
        result = job.pop("result_json")
        job["result"] = json.loads(result) if result else None
        if job["status"] == "running" and 0 < job["deadline"] <= time():
            job.update(status="failed", error="The request ended before a result was saved.")
        return job

    def claim_photo_job(self, case_id, kind, fingerprint, metadata, *, retry=False):
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute("SELECT fingerprint, status, metadata_json FROM photo_jobs WHERE case_id=? AND kind=?",
                               (case_id, kind)).fetchone()
            if job and job["fingerprint"] == fingerprint:
                if not retry or job["status"] == "ready":
                    return None
                active = conn.execute("SELECT 1 FROM photo_jobs WHERE case_id=? AND kind=? AND status='running' AND (deadline=0 OR deadline>?)",
                                      (case_id, kind, time())).fetchone()
                if active:
                    return None
            attempts = 1
            if job and job["fingerprint"] == fingerprint:
                attempts += json.loads(job["metadata_json"]).get("attempt", 1)
            metadata = {**metadata, "attempt": attempts, "queued_at": time()}
            job_id = uuid4().hex
            conn.execute(
                "INSERT INTO photo_jobs VALUES (?, ?, ?, ?, 'running', ?, NULL, NULL, ?) "
                "ON CONFLICT(case_id, kind) DO UPDATE SET fingerprint=excluded.fingerprint, "
                "job_id=excluded.job_id, status='running', metadata_json=excluded.metadata_json, "
                "result_json=NULL, error=NULL, deadline=excluded.deadline",
                (case_id, kind, fingerprint, job_id, json.dumps(metadata), 0 if "request" in metadata else time() + 240),
            )
        return job_id

    def queued_photo_jobs(self):
        with self._session() as conn:
            rows = conn.execute("SELECT case_id,kind,job_id FROM photo_jobs WHERE status='running' AND deadline=0 "
                                "ORDER BY json_extract(metadata_json,'$.queued_at'),rowid")
            return [tuple(row) for row in rows]

    def begin_photo_inference(self, case_id, kind, job_id):
        now = time()
        with self._session() as conn:
            changed = conn.execute("UPDATE photo_jobs SET metadata_json=json_set(metadata_json,'$.started_at',?), "
                                   "deadline=? WHERE case_id=? AND kind=? AND job_id=? AND status='running' "
                                   "AND (deadline=0 OR deadline>?) AND json_extract(metadata_json,'$.started_at') IS NULL",
                                   (now, now + 240, case_id, kind, job_id, now))
            return changed.rowcount == 1

    def retry_photo_timeout(self, case_id, kind, job_id):
        """Claim a single retry only while this worker still owns the current photo set."""
        now = time()
        with self._session() as conn:
            changed = conn.execute(
                "UPDATE photo_jobs SET metadata_json=json_set(metadata_json,'$.retry_at',?) "
                "WHERE case_id=? AND kind=? AND job_id=? AND status='running' AND deadline>? "
                "AND json_extract(metadata_json,'$.retry_at') IS NULL",
                (now, case_id, kind, job_id, now))
            return changed.rowcount == 1

    def finish_photo_job(self, case_id, kind, job_id, *, result=None, error=None):
        status = "failed" if error else "ready"
        encoded = json.dumps(result) if result is not None else None
        with self._session() as conn:
            conn.execute("UPDATE photo_jobs SET status=?, result_json=?, error=?, metadata_json=json_set(json_remove(metadata_json,'$.request'),'$.finished_at',?) "
                         "WHERE case_id=? AND kind=? AND job_id=? AND status='running' AND (deadline=0 OR deadline>?)",
                         (status, encoded, error, time(), case_id, kind, job_id, time()))

    def ticket_page(self, page, page_size=50, *, status="", query="", team=""):
        clauses, filters = [], []
        if team:
            route_ids = [route for route in DEPARTMENTS if team_for(route) == team]
            placeholders = ",".join("?" for _ in route_ids)
            clauses.append(f"status != 'reassessment' AND route_id IN ({placeholders})")
            filters.extend(route_ids)
        if status:
            clauses.append("status=?")
            filters.append(status)
        if query:
            clauses.append("(ticket_id=? COLLATE NOCASE OR case_id=? COLLATE NOCASE OR assignee=? COLLATE NOCASE OR received_by=? COLLATE NOCASE OR department=? COLLATE NOCASE)")
            filters.extend([query] * 5)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._session() as conn:
            conn.execute("BEGIN")
            total = conn.execute("SELECT COUNT(*) FROM tickets" + where, filters).fetchone()[0]
            page = min(max(0, page), max(0, (total - 1) // page_size))
            rows = conn.execute(
                "SELECT ticket_id, case_id, route_id, route_title, status, assignee, department, received_by, currency, net_recovery, "
                "round(estimated_revenue - estimated_cost, 2) AS expected_return, "
                "json_extract(history_json, '$[#-1].outcome') AS inspection_outcome, "
                "coalesce(json_extract(history_json, '$[#-1].reopened'), 0) AS reopened "
                "FROM tickets" + where + " ORDER BY created_at DESC, ticket_id DESC LIMIT ? OFFSET ?",
                (*filters, page_size, page * page_size),
            )
            return [dict(row) for row in rows], total, page

    def list_tickets(self) -> list[dict]:
        with self._session() as conn:
            rows = conn.execute("SELECT * FROM tickets ORDER BY created_at DESC").fetchall()
        return [self._row(row) for row in rows]

    def get(self, ticket_id: str) -> dict | None:
        with self._session() as conn:
            row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
        return None if row is None else self._row(row)

    def latest_for_case(self, case_id: str) -> dict | None:
        with self._session() as conn:
            row = conn.execute(
                "SELECT * FROM tickets WHERE case_id=? ORDER BY updated_at DESC, rowid DESC LIMIT 1",
                (case_id,),
            ).fetchone()
        return None if row is None else self._row(row)

    def open_for_case(self, case_id: str) -> dict | None:
        with self._session() as conn:
            row = conn.execute(
                """
                SELECT * FROM tickets
                WHERE case_id = ? AND status NOT IN ('closed','cancelled')
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (case_id,),
            ).fetchone()
        return None if row is None else self._row(row)

    def write_review(
        self, review: dict, *, ticket_id: str | None = None,
        expected_revision: int = 0, approve: bool = False, actor: str = "",
        expected_comparison: dict | None = None, selection_note: str = "", expected_progress: dict | None = None,
    ) -> dict:
        """Save the displayed review, or approve exactly that review and reserve its stock."""
        inspection = review["inspection"]
        case_id = inspection["case_id"]
        with self._session() as conn:
            # Serialize the availability check, version check and writes across desk sessions.
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM tickets WHERE case_id = ? AND status NOT IN ('closed','cancelled') "
                "ORDER BY created_at DESC LIMIT 1", (case_id,),
            ).fetchone()
            current = self._row(row) if row else None
            if (current and current["ticket_id"] != ticket_id) or (ticket_id and not current):
                raise ReviewConflict("The open ticket changed. Reopen the ticket step.")
            revision = current["revision"] if current else 0
            if revision != expected_revision:
                raise ReviewConflict("A newer draft was saved. Review the latest revision.")
            if current and current["status"] not in ("draft", "reassessment"):
                if approve and current["status"] == "approved" and current["review"] == review:
                    return current
                raise ReviewConflict("This ticket has already left the draft stage.")

            awaiting_route = current is not None and current["status"] == "reassessment"
            reopened = reopened_draft(current)
            needs_new_review = reopened is not None and not reopened[1]
            if approve and needs_new_review:
                raise ReviewConflict("Count the fittings for this repair and save a new draft before approval.")
            if approve and current and (awaiting_route or current["review"] != review):
                raise ReviewConflict("Save and review a new draft revision before approval.")
            packet = _photo_evidence(conn, case_id)
            if inspection.get("photo_evidence") != packet:
                raise ReviewConflict("Photo evidence changed. Review the current checks before saving or approving.")
            if packet:
                source = packet["assessments"][-1]
                if (inspection["article_id"] != source["article"] or
                        inspection.get("photos") != source["photos"]):
                    raise ReviewConflict("Assess the current article and photos before saving or approving.")
                reviewed_defects = [normalize_defect(d) for d in inspection["defects"]]
                if any(normalize_defect(d) not in reviewed_defects for d in local_defects(packet)):
                    raise ReviewConflict("Include the recorded visual observations in the review.")
                excluded = [d for d in source["defects"] if d not in local_defects(packet)]
                if any(normalize_defect(d) in reviewed_defects for d in excluded):
                    raise ReviewConflict("Remove defects assigned outside this component from the review.")
                if outstanding(packet) and review["route"]["id"] != "hold_for_inspection":
                    raise ReviewConflict("Outstanding photo checks require an inspection hold.")
            prior_hold = conn.execute("SELECT defects_json FROM unresolved_holds WHERE case_id=?", (case_id,)).fetchone()
            if prior_hold:
                if review["route"]["id"] != "hold_for_inspection":
                    raise ReviewConflict("The cancelled inspection still requires a passing physical inspection.")
                if any(d not in [normalize_defect(v) for v in inspection["defects"]] for d in json.loads(prior_hold[0])):
                    raise ReviewConflict("Restore the defects from the cancelled hold to the inspection record.")
            result = last_inspection(current)
            component = self._validate_component(conn, case_id, inspection["article_id"])
            if review["route"]["id"] != "hold_for_inspection" and component and component.get("intake_id"):
                self._require_current_count(inspection, packet, component)
            if expected_progress is not None and component and component.get("progress", {}) != expected_progress:
                raise ReviewConflict("Another window updated the assessment. Review the merged entries before sending.")
            changed = changed_item_photos(component, inspection.get("photos", {}))
            if changed:
                raise ReviewConflict("Item photos changed. Review the latest photos: " + ", ".join(changed))
            if component and component.get("intake_id"):
                for key in ("intake_id", "component_id", "seller_claims", "seller_source"):
                    if inspection.get(key) != component.get(key):
                        raise ReviewConflict("Review the component identity and its intake sources.")
            if inspection.get("origin") and component and inspection["origin"] != item_origin(component):
                raise ReviewConflict("The item source changed. Review the current intake.")
            if approve or result:
                if (approve and component and component.get("intake_id") and packet
                        and review["route"]["id"] != "hold_for_inspection"):
                    # Findings and retained defects may cite an earlier assessment.
                    for digest in approval_photos(packet):
                        raw = self.archived_photo(digest)
                        if raw is None or hashlib.sha256(raw).hexdigest() != digest:
                            raise ReviewConflict("Restore the recorded component photographs before approval.")
                if approve and (blocker := handoff_blocker(component or inspection, inspection, review["route"]["id"])):
                    raise ReviewConflict(blocker)
                if approve and component and component.get("registered_by") and inspection.get("valuation"):
                    if component.get("confirmed_valuation", component.get("progress", {}).get("valuation")) != inspection["valuation"]:
                        raise ReviewConflict("Review the latest confirmed grade and offer before hand-off.")
                if result and physical_inspection(inspection) != physical_inspection(result["evidence"]):
                    raise ReviewConflict("Use the recorded inspection evidence for this reassessment.")
                catalog = Catalog.load(self.catalog_root)
                if inspection["article_id"] not in catalog.products_by_id:
                    raise ReviewConflict("The article is no longer in the catalogue.")
                evaluation = evaluate_snapshot(inspection, catalog, _stock_totals(conn), result,
                                               active_repairs=_active_repairs(conn))
                latest = ticket_review(inspection, catalog, evaluation, review["route"]["id"])
                if "buyer_disclosure" in review and disclosure_required(latest):
                    latest["buyer_disclosure"] = review["buyer_disclosure"]
                if approve and not disclosure_ready(review):
                    raise ReviewConflict("Confirm a buyer disclosure for every recorded As-Is defect or fitting issue.")
                if latest != review:
                    raise ReviewConflict("The estimate or route changed. Review the current figures.")
            if current and current["review"] == review and not approve and not (awaiting_route or needs_new_review):
                return current

            now = _now()
            if not current or awaiting_route or needs_new_review or current["review"] != review:
                revision += 1
            status = "approved" if approve else "draft"
            history = current["history"] if current else []
            history.append({"at": now, "status": status, "revision": revision,
                            "note": "Staff approved" if approve else "Draft saved"})
            if actor:
                history[-1]["employee"] = actor
            if approve:
                comparison = decision_comparison(evaluation)
                if expected_comparison is not None and expected_comparison != comparison:
                    raise ReviewConflict("Available actions changed. Review the current comparison before approving.")
                history[-1]["decision_basis"] = {
                    **comparison, "selected_route_id": review["route"]["id"],
                    "selection_note": selection_note.strip(), "revision": revision,
                }
            if packet:
                history[-1]["photo_evidence"] = packet
            if "buyer_disclosure" in review:
                history[-1]["buyer_disclosure"] = review["buyer_disclosure"]
            route = review["route"]
            ticket_id = current["ticket_id"] if current else _next_id(conn)
            fields = {
                "department": DEPARTMENTS[route["id"]], "assignee": DEPARTMENTS[route["id"]], "received_at": None, "received_by": None,
                "article_id": inspection["article_id"], "manual_id": review["manual_id"],
                "route_id": route["id"], "route_title": route["title"],
                "condition_summary": inspection["condition_summary"],
                "defects_json": json.dumps([normalize_defect(d) for d in inspection["defects"]]),
                "parts_json": json.dumps(route["parts_to_reserve"]),
                "actions_json": json.dumps(route["actions"]),
                "labour_minutes": route["minutes"], "estimated_revenue": route["revenue"],
                "estimated_cost": route["cost"], "net_recovery": route["net"],
                "currency": review["currency"], "assumptions_note": review["assumptions_note"],
                "status": status, "updated_at": now, "history_json": json.dumps(history),
                "review_json": json.dumps(review), "revision": revision,
            }
            if current:
                assignments = ", ".join(f"{name} = :{name}" for name in fields)
                conn.execute(f"UPDATE tickets SET {assignments} WHERE ticket_id = :ticket_id",
                             {**fields, "ticket_id": ticket_id})
            else:
                fields.update(ticket_id=ticket_id, case_id=case_id, created_at=now)
                columns = ", ".join(fields)
                parameters = ", ".join(f":{name}" for name in fields)
                conn.execute(f"INSERT INTO tickets ({columns}) VALUES ({parameters})", fields)
            if approve:
                conn.executemany(
                    "INSERT INTO reservations (ticket_id, part_id, qty) VALUES (?, ?, ?)",
                    [(ticket_id, part["part_id"], part["qty"]) for part in route["parts_to_reserve"]],
                )
            saved = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            return self._row(saved)

    def can_process_order(self, route, employee):
        return self.staff_teams is None or team_for(route) in self.staff_teams.get(employee, ())

    def _require_receiving_team(self, route, employee):
        if not self.can_process_order(route, employee):
            raise ReviewConflict(f"An employee assigned to {team_for(route)} must record this action.")

    def receive_order(self, ticket_id, employee, revision):
        if not employee or not employee.strip():
            raise ReviewConflict("Sign in to receive a work order.")
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tickets WHERE ticket_id=?", (ticket_id,)).fetchone()
            if not row or row["status"] not in ("approved", "in_progress", "inspection"):
                raise ReviewConflict("This order is no longer awaiting handoff.")
            self._require_receiving_team(row["route_id"], employee)
            if row["received_by"] == employee:
                return
            if row["received_by"] or row["revision"] != revision:
                raise ReviewConflict("The handoff changed. Review the latest work order.")
            now = _now()
            history = json.loads(row["history_json"])
            history.append(dict(at=now, status=row["status"], revision=revision + 1, employee=employee,
                                note=f"Received for {row['department']}"))
            conn.execute("UPDATE tickets SET received_by=?, received_at=?, updated_at=?, revision=revision+1, "
                         "history_json=? WHERE ticket_id=?", (employee, now, now, json.dumps(history), ticket_id))

    def record_inspection(self, ticket_id: str, *, expected_revision: int, outcome: str,
                          inspector: str, findings: str, verified_snapshot: dict | None = None,
                          expected_evidence_revision: int | None = None, actor: str = "") -> dict:
        """Record a staff decision on a held item without approving a recovery route."""
        if outcome not in ("passed", "failed") or not inspector.strip() or not findings.strip():
            raise ReviewConflict("Select an outcome and enter the inspector's name and findings.")
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            if row is None:
                raise ReviewConflict("This ticket is no longer available.")
            ticket = self._row(row)
            self._require_receiving_team(ticket["route_id"], actor)
            if ticket["revision"] != expected_revision:
                raise ReviewConflict("The ticket changed. Review the latest inspection before submitting.")
            if (ticket["route_id"] != "hold_for_inspection"
                    or ticket["status"] not in ("approved", "in_progress", "inspection")):
                raise ReviewConflict("Only an active inspection hold can receive a result.")
            now = _now()
            revision = expected_revision + 1
            status = "reassessment" if outcome == "passed" else "inspection"
            event = {"at": now, "status": status, "revision": revision, "outcome": outcome,
                     "inspector": inspector.strip(), "note": findings.strip()}
            if actor:
                event["employee"] = actor
            packet = _photo_evidence(conn, ticket["case_id"])
            if expected_evidence_revision is not None and expected_evidence_revision != (packet or {}).get("revision", 0):
                raise ReviewConflict("Photo evidence changed. Review the latest findings before recording the inspection.")
            if packet:
                event["photo_evidence"] = packet
                if outcome == "passed" and outstanding(packet):
                    raise ReviewConflict("Record a verified finding for each outstanding photo check before passing.")
            if outcome == "passed":
                # Older approved tickets have no review snapshot. Staff must recount those items.
                evidence = ticket["review"]["inspection"] if ticket["review"] else verified_snapshot
                recorded_defects = [normalize_defect(d) for d in (evidence or {}).get("defects", [])]
                if (not evidence or evidence["case_id"] != ticket["case_id"]
                        or evidence["article_id"] != ticket["article_id"]
                        or not evidence["identity_confirmed"] or not evidence["checklist_confirmed"]
                        or any(normalize_defect(d) not in recorded_defects for d in ticket["defects"])):
                    raise ReviewConflict("Confirm the original article, recorded defects and parts checklist first.")
                if packet:
                    source = packet["assessments"][-1]
                    if source["article"] != ticket["article_id"]:
                        raise ReviewConflict("Assess the original article before passing this inspection.")
                    evidence = {**evidence, "photo_evidence": packet, "photos": source["photos"]}
                    old_visual = ((ticket["review"] or {}).get("inspection", {}).get("photo_evidence") or {}).get("assessments", [])
                    retained = [d for d in evidence["defects"] if not old_visual or d not in old_visual[-1]["defects"]]
                    evidence["defects"] = retained + [d for d in local_defects(packet) if d not in retained]
                catalog = Catalog.load(self.catalog_root)
                if evidence["article_id"] not in catalog.products_by_id:
                    raise ReviewConflict("Restore this article to the catalogue before reassessment.")
                if release_gaps(catalog.product(evidence["article_id"]), packet):
                    raise ReviewConflict("Record all mandatory component checks before passing.")
                changed = changed_item_photos(self._validate_component(conn, ticket["case_id"], ticket["article_id"]),
                                              evidence.get("photos", {}))
                if changed:
                    raise ReviewConflict("Review the latest photos before passing this inspection: " + ", ".join(changed))
                safety_types = set(catalog.assumptions["safety_defect_types"])
                event["cleared_safety_types"] = sorted({
                    str(defect["type"]).lower() for defect in evidence["defects"]
                } & safety_types)
                evidence = {k: v for k, v in evidence.items() if k != "pending_inspection"}
                if not valuation_matches(evidence, evidence.get("valuation")):
                    evidence.pop("valuation", None)
                event["evidence"] = evidence
                conn.execute("DELETE FROM unresolved_holds WHERE case_id=?", (ticket["case_id"],))
            if not ticket.get("received_by"):
                ticket.update(received_by=actor or inspector.strip(), received_at=now)
                conn.execute("UPDATE tickets SET received_by=?, received_at=? WHERE ticket_id=?",
                             (ticket["received_by"], now, ticket_id))
            ticket["history"].append(event)
            conn.execute(
                "UPDATE tickets SET status = ?, revision = ?, updated_at = ?, history_json = ? WHERE ticket_id = ?",
                (status, revision, now, json.dumps(ticket["history"]), ticket_id),
            )
            ticket.update(status=status, revision=revision, updated_at=now)
            return ticket

    def update_status(self, ticket_id: str, status: str, note: str = "", *, expected_revision=None, actor="", stock_ledger_ref="",
                      final_check=False) -> dict:
        if status not in STATUSES:
            raise ValueError(status)
        with self._session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            if row is None:
                raise KeyError(ticket_id)
            current = self._row(row)
            old = current["status"]
            self._require_receiving_team(current["route_id"], actor)
            if old == status:
                return current
            if expected_revision is not None and current["revision"] != expected_revision:
                raise ReviewConflict("The ticket changed. Review its current state.")
            if status not in self.next_statuses(current):
                raise ReviewConflict("This transition requires a new review or an inspection result.")
            if status == "draft":
                active = conn.execute("SELECT 1 FROM tickets WHERE case_id=? AND ticket_id!=? "
                                      "AND status NOT IN ('closed','cancelled')", (current["case_id"], ticket_id)).fetchone()
                if active:
                    raise ReviewConflict("Another work order is active for this component.")
            now = _now()
            revision = current["revision"] + 1
            event = {"at": now, "status": status, "revision": revision, "note": note or f"Status set to {status}"}
            if actor:
                event["employee"] = actor
            if status == "closed" and current["route_id"] == "clean_and_repair":
                if final_check is not True or not actor.strip():
                    raise ReviewConflict("A staff member must confirm the final repair check before closing this order.")
                event["final_check"] = {"passed": True, "employee": actor.strip(), "at": now}
            if status == "closed" and current["route_id"] == "recover_parts":
                if not stock_ledger_ref.strip():
                    raise ReviewConflict("Enter the store ledger reference for the recovered fittings.")
                event["stock_ledger_ref"] = stock_ledger_ref.strip()
            if status == "cancelled" and current["route_id"] == "hold_for_inspection" and not (
                    last_inspection(current) and last_inspection(current)["outcome"] == "passed"):
                conn.execute("INSERT OR REPLACE INTO unresolved_holds VALUES (?,?)",
                             (current["case_id"], json.dumps(current["defects"])))
            if status == "draft":
                event["reopened"] = True
            if status in ("closed", "cancelled"):
                movement = "consumed" if status == "closed" else "released"
                rows = conn.execute("SELECT part_id, qty FROM reservations WHERE ticket_id=? AND state='reserved'",
                                    (ticket_id,)).fetchall()
                conn.execute("UPDATE reservations SET state=? WHERE ticket_id=? AND state='reserved'", (movement, ticket_id))
                event["inventory"] = [dict(row, state=movement) for row in rows]
            if actor and status in ("in_progress", "closed") and not current.get("received_by"):
                current.update(received_by=actor, received_at=now)
                conn.execute("UPDATE tickets SET received_by=?, received_at=? WHERE ticket_id=?", (actor, now, ticket_id))
            history = [*current["history"], event]
            conn.execute("UPDATE tickets SET status=?, revision=?, updated_at=?, history_json=? WHERE ticket_id=?",
                         (status, revision, now, json.dumps(history), ticket_id))
            current.update(status=status, revision=revision, updated_at=now, history=history)
            return current

    @staticmethod
    def next_statuses(ticket):
        status = ticket["status"]
        if status in ("closed", "cancelled"):
            return ["draft"]
        if status in ("draft", "reassessment"):
            return ["cancelled"]
        if ticket["route_id"] == "hold_for_inspection":
            return (["inspection"] if status != "inspection" else []) + ["cancelled"]
        return (["in_progress"] if status == "approved" else []) + ["closed", "cancelled"]

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _session(self):
        conn = self._connect()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _row(row: sqlite3.Row) -> dict:
        item = dict(row)
        item["defects"] = json.loads(item.pop("defects_json"))
        item["parts"] = json.loads(item.pop("parts_json"))
        item["actions"] = json.loads(item.pop("actions_json"))
        item["history"] = json.loads(item.pop("history_json"))
        review = item.pop("review_json")
        item["review"] = json.loads(review) if review else None
        return item


def _multi_item_intake(conn, component, catalog):
    receipt = component.get("intake_id")
    if not receipt:
        return False
    if any(c.get("intake_id") == receipt and c["case_id"] != component["case_id"] for c in catalog.cases):
        return True
    return conn.execute("SELECT 1 FROM intake_components WHERE intake_id=? AND case_id<>? LIMIT 1",
                        (receipt, component["case_id"])).fetchone() is not None


def _photo_evidence(conn, case_id):
    row = conn.execute("SELECT packet_json FROM photo_evidence WHERE case_id=?", (case_id,)).fetchone()
    if not row:
        return None
    packet = json.loads(row[0])
    source = packet["assessments"][-1]
    # Older desk intakes requested assignment even when there was only one physical item.
    if source.get("review_ownership"):
        ids = conn.execute("SELECT case_id FROM intake_components WHERE intake_id=? LIMIT 2",
                           (source.get("intake_id"),)).fetchall()
        if len(ids) == 1 and ids[0][0] == case_id:
            source["review_ownership"] = False
    return packet


def _save_evidence(conn, case_id, packet):
    conn.execute("INSERT INTO photo_evidence VALUES (?,?) ON CONFLICT(case_id) DO UPDATE "
                 "SET packet_json=excluded.packet_json", (case_id, json.dumps(packet)))


def _active_repairs(conn):
    return conn.execute("SELECT COUNT(*) FROM tickets WHERE route_id='clean_and_repair' "
                        "AND status IN ('approved','in_progress','inspection')").fetchone()[0]


def _stock_totals(conn, active_only=False):
    states = ("reserved",) if active_only else ("reserved", "consumed", "legacy_unreconciled")
    params = ",".join("?" for _ in states)
    rows = conn.execute(f"SELECT part_id, SUM(qty) AS qty FROM reservations WHERE state IN ({params}) GROUP BY part_id", states)
    return {row["part_id"]: row["qty"] for row in rows}


def _next_id(conn: sqlite3.Connection) -> str:
    rows = conn.execute("SELECT ticket_id FROM tickets").fetchall()
    highest = 0
    for row in rows:
        piece = str(row["ticket_id"]).split("-")[-1]
        if piece.isdigit():
            highest = max(highest, int(piece))
    return f"RT-{highest + 1:03d}"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()
