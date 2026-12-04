import unittest
from datetime import datetime, timedelta, timezone

import ccu


class MeterFormattingTests(unittest.TestCase):
    def setUp(self):
        self.reset = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        self.data = {
            "five_hour": {"utilization": 50.0, "resets_at": self.reset},
            "seven_day": {"utilization": 20.0, "utilization_precise": 19.6, "resets_at": self.reset},
            "seven_day_opus": None,
            "seven_day_sonnet": None,
            "extra_usage": {"is_enabled": False},
            "seven_day_breakdown": {
                "rows": [
                    {"key": "claude_code", "display_name": "Claude Code", "percent_of_limit": 19},
                    {"key": "chat", "display_name": "Chats", "percent_of_limit": 0},
                ]
            },
        }

    def test_skips_null_meters(self):
        meters = ccu.parse_meters(self.data)
        self.assertEqual(set(meters), {"five_hour", "seven_day"})
        self.assertEqual(meters["seven_day"]["pct"], 19.6)

    def test_bar_shows_five_hour(self):
        meters = ccu.parse_meters(self.data)
        self.assertEqual(ccu.render_text(meters, ccu.DEFAULT_FORMAT), "CC 50%")
        self.assertEqual(ccu.render_text(meters, "{week_pct}% {opus_pct}"), "20% -")
        self.assertEqual(ccu._class_for(meters), "medium")

    def test_tooltip(self):
        meters = ccu.parse_meters(self.data)
        tooltip = ccu.render_tooltip(self.data, meters, plan="pro")
        self.assertTrue(tooltip.startswith("Claude Pro"))
        self.assertIn("5 hours", tooltip)
        self.assertIn("Weekly", tooltip)
        self.assertIn("Claude Code 19%", tooltip)
        self.assertNotIn("Chats", tooltip)
        self.assertNotIn("Opus", tooltip)

    def test_model_meter_shown_when_present(self):
        self.data["seven_day_opus"] = {"utilization": 90, "resets_at": self.reset}
        meters = ccu.parse_meters(self.data)
        self.assertIn("Opus", ccu.render_tooltip(self.data, meters))
        self.assertEqual(ccu._class_for(meters), "high")

    def test_missing_meter_data_is_reported(self):
        with self.assertRaises(ccu.ApiError):
            ccu.parse_meters({"five_hour": None, "seven_day": None})

    def test_error_classification(self):
        self.assertTrue(ccu.is_auth_error("x", 401))
        self.assertFalse(ccu.is_auth_error("x", 429))
        self.assertFalse(ccu.is_auth_error("x", 503))
        self.assertTrue(ccu.is_auth_error("session expired", None))
        self.assertEqual(ccu.waybar_error("x", status=429)["text"], "CC Rate Ltd")
        self.assertEqual(ccu.waybar_error("x", status=401)["text"], "CC Auth Err")


if __name__ == "__main__":
    unittest.main()
