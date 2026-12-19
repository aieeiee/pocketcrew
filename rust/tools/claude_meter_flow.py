import json
import sys
import unittest
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import claude_meter as meter


class Checks(unittest.TestCase):
    now = datetime(2030, 12, 28, tzinfo=timezone.utc).timestamp()
    screen = ("Current week (all models) \u2588 98% used Resets Jan 2, 9am (UTC)"
              "Currentweek(Fable)37%usedResetsJan2at9am(UTC)")

    def test_windows(self):
        rows = meter.parse(self.screen, self.now)
        self.assertEqual([r["remaining"] for r in rows], [.02, .63])
        self.assertEqual(rows[0]["reset"], datetime(2031, 1, 2, 9, tzinfo=timezone.utc).timestamp())

    def test_clock(self):
        for half, hour in [("am", 0), ("pm", 12)]:
            text = self.screen.replace("9am", "12:34"+half)
            self.assertEqual(meter.parse(text, self.now)[0]["reset"],
                             datetime(2031, 1, 2, hour, 34, tzinfo=timezone.utc).timestamp())

    def test_bad_screen(self):
        for sample in ("", self.screen.replace("98%", "101%"), self.screen.replace("Jan", "Mar"),
                       self.screen + self.screen.replace("98%", "99%"), self.screen+" rate limited",
                       self.screen.replace("used", "left"), self.screen.replace("all models", "other")):
            with self.assertRaises(ValueError):
                meter.parse(sample, self.now)

    def test_safety_prompt(self):
        ok = meter.compact("\x1b[33mClaude Code\x1b[0m \u276f auto mode on")
        self.assertTrue(meter.ready(ok))
        for prompt in ("Trust", "enter to confirm", "Sign in"):
            self.assertFalse(meter.ready(meter.compact(ok+prompt)))

    def test_profile_boundary(self):
        for name in ("../.claude", "other", ".claude-../a"):
            with self.assertRaises(ValueError):
                meter.client(name)

    def test_usage_menu_with_unrelated_command(self):
        prompt = "ClaudeCode\u276fautomodeon"
        menu = "/usageShowsessioncost,planusage/team-onboardingHelp"
        self.assertTrue(meter.ready(prompt + menu.replace("/team-onboarding", "")))
        self.assertFalse(meter.ready(prompt + menu.replace("/team-onboarding", "") + "Trustthisfolder"))

    def test_changed_user(self):
        with patch.object(meter, "client", return_value=("fake", {})), \
             patch.object(meter, "account", side_effect=[("first",), ("second",)]), \
             patch.object(meter, "terminal", return_value=nullcontext((None, None))), \
             patch.object(meter, "screen", return_value=[]):
            with self.assertRaises(ValueError):
                meter.measure(".claude")

    def test_privacy(self):
        fake = {"loggedIn": True, "email": "demo@example.org", "authMethod": "claude.ai"}
        with patch.object(meter.subprocess, "run") as run:
            run.return_value.stdout = json.dumps(fake)
            result = meter.account("fake", {})
            self.assertEqual(len(result[0]), 64)
            self.assertNotIn("demo", repr(result))


if __name__ == "__main__":
    unittest.main()
