"""Power-window and Samsung status regression tests (no actual TV calls)."""
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo
from unittest.mock import patch

import art_engine

TZ = ZoneInfo("Europe/Zurich")


class ScheduleTests(unittest.TestCase):
    def test_night_boundaries(self):
        for hour, expected in ((22, False), (23, True), (0, True),
                               (6, True), (7, False), (12, False)):
            with self.subTest(hour=hour):
                moment = datetime(2026, 12, 4, hour, 0, tzinfo=TZ)
                self.assertEqual(art_engine.night_now(moment), expected)

    def test_power_on(self):
        with patch.object(art_engine, "tv_call", return_value={"rest": "on", "art": "off"}):
            self.assertEqual(art_engine.read_tv_state()[0], "on")

    def test_power_off(self):
        with patch.object(art_engine, "tv_call", return_value={"rest": "standby", "art": "off"}):
            self.assertEqual(art_engine.read_tv_state()[0], "off")

    def test_art_mode_standby_ambiguous(self):
        with patch.object(art_engine, "tv_call", return_value={"rest": "standby", "art": "on"}):
            self.assertEqual(art_engine.read_tv_state()[0], "ambiguous")

    def test_night_does_not_toggle_ambiguous(self):
        with patch.object(art_engine, "read_tv_state", return_value=("ambiguous", {})), \
                patch.object(art_engine, "tv_call") as call:
            art_engine.nighttime_guard()
            call.assert_not_called()

    def test_night_off_only_when_confirmed_on(self):
        with patch.object(art_engine, "read_tv_state", return_value=("on", {})), \
                patch.object(art_engine, "tv_call") as call:
            art_engine.nighttime_guard()
            call.assert_called_once_with("power_off", timeout=12)

    def test_manual_cycle_refuses_night(self):
        with patch.object(art_engine, "night_now", return_value=True), \
                patch.object(art_engine, "choose_photo") as choose:
            self.assertFalse(art_engine.run_cycle())
            choose.assert_not_called()


if __name__ == "__main__":
    unittest.main()
