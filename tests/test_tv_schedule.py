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

    def _mock_rest(self, power):
        from unittest.mock import Mock
        result = Mock()
        result.json.return_value = {"device": {"PowerState": power}}
        result.raise_for_status.return_value = None
        return result

    def test_power_on_without_waiting_for_art(self):
        with patch.object(art_engine.requests, "get", return_value=self._mock_rest("on")), \
                patch.object(art_engine, "tv_call") as call:
            self.assertEqual(art_engine.read_tv_state()[0], "on")
            call.assert_not_called()

    def test_power_off(self):
        with patch.object(art_engine.requests, "get", return_value=self._mock_rest("standby")), \
                patch.object(art_engine, "tv_call", return_value="off"):
            self.assertEqual(art_engine.read_tv_state()[0], "off")

    def test_art_mode_standby_ambiguous(self):
        with patch.object(art_engine.requests, "get", return_value=self._mock_rest("standby")), \
                patch.object(art_engine, "tv_call", return_value="on"):
            self.assertEqual(art_engine.read_tv_state()[0], "ambiguous")

    def test_rest_unavailable_but_art_active(self):
        with patch.object(art_engine.requests, "get", side_effect=TimeoutError()), \
                patch.object(art_engine, "tv_call", return_value="on"):
            self.assertEqual(art_engine.read_tv_state()[0], "ambiguous")

    def test_both_statuses_fail_without_waking_tv(self):
        with patch.object(art_engine.requests, "get", side_effect=TimeoutError()), \
                patch.object(art_engine, "tv_call", side_effect=TimeoutError()):
            self.assertEqual(art_engine.read_tv_state()[0], "unknown")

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
