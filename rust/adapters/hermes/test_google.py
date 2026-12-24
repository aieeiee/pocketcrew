from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import json
from pathlib import Path

import crew_hermes_google as adapter


class GoogleUsage(unittest.TestCase):
    def setUp(self):
        self.account = dict(logged_in=True, source="google_ai_ultra", account_email="test@example.test", sub="opaque")
        self.now = datetime.now(timezone.utc)
        self.window = SimpleNamespace(label="Monthly allowance", used_percent=87.5, reset_at=self.now + timedelta(days=12), scope="account")
        self.sample = SimpleNamespace(provider="google-ai-ultra", source="google", available=True, fetched_at=self.now, windows=[self.window])

    def collect(self):
        return adapter.collect(lambda: self.account, lambda: self.sample)

    def test_conversion(self):
        data = self.collect()
        self.assertEqual(data["provider"], "google")
        self.assertEqual(data["windows"], [dict(pool="Google AI Ultra", name="monthly", remaining=0.125, reset=int(self.window.reset_at.timestamp()))])

    def test_no_reset_inference(self):
        self.window.reset_at = None
        self.assertIsNone(self.collect()["windows"][0]["reset"])

    def test_identity_change(self):
        for field in ["sub", "account_email"]:
            changed = dict(self.account, **{field: "other@example.test"})
            statuses = iter([self.account, changed])
            with self.assertRaises(ValueError):
                adapter.collect(lambda: next(statuses), lambda: self.sample)

    def test_unknown_quota(self):
        for amount in [None, float("nan"), False, -1, 101]:
            self.window.used_percent = amount
            with self.assertRaises(ValueError):
                self.collect()

    def test_wrong_source(self):
        self.sample.provider = "agy"
        with self.assertRaises(ValueError):
            self.collect()

    def test_expired(self):
        self.sample.fetched_at -= timedelta(hours=3)
        with self.assertRaises(ValueError):
            self.collect()

    def test_unavailable(self):
        self.sample.available = False
        with self.assertRaises(ValueError):
            self.collect()

    def test_logged_out(self):
        self.account["logged_in"] = False
        with self.assertRaises(ValueError):
            self.collect()

    def test_no_pii(self):
        clean = json.dumps(adapter.sanitized(self.collect()))
        self.assertNotIn("@", clean)
        self.assertNotIn(self.account["sub"], clean)
        self.assertNotIn("subject", clean)

    def test_local_pipe(self):
        args = SimpleNamespace(lead="f"*32, slots=Path(__file__).resolve(), monitor=Path(__file__).resolve())
        with patch.object(adapter.subprocess, "run") as call:
            adapter.submit(self.collect(), args)
            self.assertNotIn("@", str(call.call_args.args))
            self.assertEqual(json.loads(call.call_args.kwargs["input"])["subject"], "test@example.test")


if __name__ == "__main__":
    unittest.main()
