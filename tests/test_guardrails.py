import json
import tempfile
import unittest
from pathlib import Path

import update_listings as ul


class TestGuardrails(unittest.TestCase):
    def setUp(self):
        self.now = "2026-12-30T13:00:00Z"
        sample_path = Path(__file__).parent / "sample_response.json"
        self.sample_data = json.loads(sample_path.read_text(encoding="utf-8"))

    def test_url_safety(self):
        self.assertTrue(ul.is_safe_https_url("https://www.google.com/search?q=test"))
        self.assertFalse(ul.is_safe_https_url("http://example.com"))
        self.assertFalse(ul.is_safe_https_url("javascript:alert(1)"))
        self.assertFalse(ul.is_safe_https_url("data:text/html,<h1>hi</h1>"))

    def test_bed_bath_acreage_and_missing_acreage_rules(self):
        store, new_items, updated_items = ul.merge_listings({"listings": {}}, self.sample_data, self.now)
        ids = set(store["listings"].keys())

        # rc-37122-001: 3bd/2.5ba, 1.5 acres -> kept (verified)
        self.assertIn("rc-37122-001", ids)
        self.assertEqual(store["listings"]["rc-37122-001"]["acreageStatus"], "verified")
        self.assertEqual(store["listings"]["rc-37122-001"]["acres"], 1.5)

        # rc-37122-002: 4bd/2ba, lotSize null -> kept (unverified)
        self.assertIn("rc-37122-002", ids)
        self.assertEqual(store["listings"]["rc-37122-002"]["acreageStatus"], "unverified")
        self.assertIsNone(store["listings"]["rc-37122-002"]["acres"])

        # rc-37122-003: lotSize 10,000 sqft (< 1 acre) -> rejected
        self.assertNotIn("rc-37122-003", ids)

        # rc-37122-004: 2bd (< 3) -> rejected
        self.assertNotIn("rc-37122-004", ids)

        self.assertEqual(len(new_items), 2)
        self.assertEqual(len(updated_items), 0)

    def test_deduplication_and_price_change_detection(self):
        initial_store, _, _ = ul.merge_listings({"listings": {}}, self.sample_data, "2026-12-29T12:00:00Z")

        # Re-ingest same data: no new or updated items, createdAt preserved
        second_store, new_items, updated_items = ul.merge_listings(initial_store, self.sample_data, self.now)
        self.assertEqual(len(new_items), 0)
        self.assertEqual(len(updated_items), 0)
        self.assertEqual(second_store["listings"]["rc-37122-001"]["createdAt"], "2026-12-29T12:00:00Z")

        # Price drop on rc-37122-001
        modified = [dict(x) for x in self.sample_data]
        modified[0]["price"] = 2500
        third_store, new_items, updated_items = ul.merge_listings(second_store, modified, self.now)
        self.assertEqual(len(new_items), 0)
        self.assertEqual(len(updated_items), 1)
        self.assertEqual(third_store["listings"]["rc-37122-001"]["previousPrice"], 2650)
        self.assertEqual(third_store["listings"]["rc-37122-001"]["changeType"], "updated")

    def test_atomic_write(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            target = Path(tmpdir) / "listings.json"
            payload = {"metadata": {"zipCode": "37122"}, "listings": {}}
            ul.atomic_write_json(target, payload)
            self.assertTrue(target.exists())
            loaded = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(loaded, payload)


if __name__ == "__main__":
    unittest.main()
