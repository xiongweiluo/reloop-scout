import unittest

from streamlit.testing.v1 import AppTest

from recovery.work_order_ui import selection_reason


class WorkOrderSummaryTests(unittest.TestCase):
    def test_manual_choice_is_distinguished_from_a_recommendation(self):
        selected = dict(id="recycle", title="Material recycling", reason="Material recycling is available.",
                        eligible=True, net=-2)
        resale = dict(id="sell_without_repair", title="Sell without repair", eligible=True, net=6)
        evaluation = dict(routes=[selected, resale], recommended_route_id=resale["id"], currency="CHF")
        self.assertIn("Sell without repair has a higher expected return (CHF 6.00)", selection_reason(selected, evaluation))
        evaluation["recommended_route_id"] = None
        resale["net"] = None
        self.assertIn("cannot all be compared", selection_reason(selected, evaluation))

    def test_matching_observations_share_one_detail_button_and_keep_both_sources(self):
        app = AppTest.from_string("""
from recovery.work_order_ui import order_findings
entries = [dict(type="scratch", location="Top center", note="Thin scratches.", source="vision",
                confidence=score, photo_label=label)
           for score, label in [(0.93, "Item photo"), (0.98, "Album photo 2")]]
order_findings(entries, {}, None, "review")
""").run()
        self.assertEqual([b.label for b in app.button], ["View details"])
        self.assertNotIn("confidence", " ".join(m.value for m in app.markdown).lower())
        app.button[0].click().run()
        self.assertFalse(list(app.exception))
        dialog = app.get("dialog")[0]
        text = " ".join(m.value for m in dialog.get("markdown"))
        for expected in ("Item photo", "93%", "Album photo 2", "98%"):
            self.assertIn(expected, text)
