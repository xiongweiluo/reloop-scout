"""Exercise registration, employee paging and departmental receipt against a disposable shared SQLite desk."""
import json
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from statistics import median, quantiles
from tempfile import TemporaryDirectory
from time import monotonic

from recovery.catalog import Catalog
from recovery.review import evaluate_snapshot, ticket_review
from recovery.tickets import TicketStore

ROOT = Path(__file__).resolve().parents[1]


def simulate_store(args):
    database, site = args
    catalog = Catalog.load(ROOT)
    store = TicketStore(database, ROOT)

    def employee(number):
        actor = f"site-{site}-staff-{number}"
        registered = set()
        latencies = []
        for i in range(20):
            start = monotonic()
            article = "004.735.46"
            item = store.receive([article], registered_by=actor, confirmed=True)[0]
            case = item["case_id"]
            registered.add(case)
            store.save_progress(case, actor, {}, {"step": 2})
            rows, _ = store.staff_page(actor, catalog.products_by_id, scope="all", query=case)
            assert [r[0]["case_id"] for r in rows] == [case]
            if i % 5 == 0:
                snapshot = dict(case_id=case, article_id=article, channel=item["channel"], intake_id=item["intake_id"],
                                component_id=item["component_id"], seller_claims=[], defects=[],
                                identity_confirmed=True, checklist_confirmed=True, missing_qty={}, damaged_qty={},
                                sale_price=None, buyback_credit=None, functional_notes="", condition_summary="Intake", photos={})
                evaluation = evaluate_snapshot(snapshot, catalog, {})
                review = ticket_review(snapshot, catalog, evaluation, "hold_for_inspection")
                ticket = store.write_review(review, approve=True, actor=actor)
                receiver = f"inspection-{site}"
                store.receive_order(ticket["ticket_id"], receiver, ticket["revision"])
                assert store.get(ticket["ticket_id"])["received_by"] == receiver
            latencies.append((monotonic() - start) * 1000)
        seen = set()
        for page in (0, 1):
            rows, total = store.staff_page(actor, catalog.products_by_id, scope="all", page=page)
            assert total == len(registered)
            seen.update(row[0]["case_id"] for row in rows)
        assert seen == registered
        return latencies

    with ThreadPoolExecutor(max_workers=8) as pool:
        return [t for batch in pool.map(employee, range(8)) for t in batch]


if __name__ == "__main__":
    with TemporaryDirectory() as temp:
        db = Path(temp) / "load.db"
        store = TicketStore(db, ROOT)
        start = monotonic()
        with ProcessPoolExecutor(max_workers=4) as pool:
            times = [t for batch in pool.map(simulate_store, [(db, s) for s in range(4)]) for t in batch]
        orders, total, _ = store.ticket_page(1, page_size=len(times))
        assert len(times) == 640 and len(store.intake_components()) == 640
        assert total == len(orders) == 128 and all(order["received_by"] for order in orders)
        print(json.dumps(dict(simulated_sites=4, staff=32, registrations=len(times), received_orders=total,
                              seconds=round(monotonic()-start, 2), cycle_p50_ms=round(median(times), 1),
                              cycle_p95_ms=round(quantiles(times, n=100)[94], 1))))
