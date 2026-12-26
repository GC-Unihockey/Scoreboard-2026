#!/usr/bin/env python3
"""python3 -m unittest -v test_auto_stream    (start and stop times from the settings)"""
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import auto_stream as a

TZ = ZoneInfo("Europe/Zurich")
ROW = "U18A;A vs B;{};09.01.2027;{}:00;rtmps://srv/app;K{}\n"


class Tests(unittest.TestCase):
    def plans(self, **settings):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "plan.csv"
            f.write_text("Liga;Short_Title;Game_ID;Date;Game_Start;Stream_Server;Stream_Key\n"
                         + ROW.format(1, "11:00", 1) + ROW.format(2, "14:00", 2), encoding="utf-8")
            plans, _ = a.load_game_plans(str(f), ";", TZ)
        return a.apply_times(plans, {"stream_lead_min": 0, "record_lead_min": 5, "duration_min": 180, **settings})

    def times(self, p):
        return [t.strftime("%H:%M") for t in (p.record_start_time, p.start_time, p.stop_time)]

    def test_times(self):
        self.assertEqual(self.times(self.plans()[0]), ["10:55", "11:00", "14:00"])
        self.assertEqual(self.times(self.plans(duration_min=97, stream_lead_min=10)[0]), ["10:55", "10:50", "12:27"])

    def test_same_game_after_a_change(self):
        self.assertEqual([p.plan_id for p in self.plans()], [p.plan_id for p in self.plans(duration_min=210, stream_lead_min=15)])

    def test_loop_wakes_up_for_the_stop(self):
        ps = self.plans(duration_min=97)
        self.assertAlmostEqual(a.loop_pause(ps, ps[0].stop_time - timedelta(seconds=4), 30), 4)
        self.assertEqual(a.loop_pause(ps, datetime(2027, 1, 9, 11, 30, tzinfo=TZ), 30), 30)


if __name__ == "__main__":
    unittest.main()
