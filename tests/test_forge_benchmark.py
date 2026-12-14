# SPDX-License-Identifier: GPL-3.0-or-later
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import forge_benchmark as fb  # noqa: E402

HERE = os.path.dirname(__file__)


def fixture():
    with open(os.path.join(HERE, "fixture_metrics.txt"), encoding="utf-8") as f:
        return f.read()


def snap(t, valid, freq=600e6, chip=80.0, pcb=50.0, w=84.0, chips=4, state="running", flags=None):
    return {"t": t, "freq_hz": freq, "set_mv": 1150, "meas_mv": 1150, "hashrate_hs": 4.9e12,
            "valid": valid, "invalid": 0, "chips": chips, "chips_expected": 4,
            "chip_temps": [chip - 20, chip - 10, chip, chip - 25], "chip_max": chip, "pcb_max": pcb,
            "psu_temp": 60.0, "power_in_w": w, "fan_rpm": 2300, "psu_flags": flags or {},
            "state": state, "uart_desync": 0}


def limits(**kw):
    d = dict(max_error=2.0, max_chip_temp=105.0, max_pcb_temp=70.0, max_psu_temp=85.0, thermal_margin=2.0)
    d.update(kw)
    return types.SimpleNamespace(**d)


class ParseTests(unittest.TestCase):
    def test_parses_real_scrape(self):
        m = fb.parse_metrics(fixture())
        s = fb.snapshot(m)
        self.assertEqual(s["chips"], 4)
        self.assertEqual(s["chips_expected"], 4)
        self.assertEqual(s["freq_hz"], 600e6)
        self.assertEqual(s["set_mv"], 1150)
        self.assertEqual(s["state"], "running")
        self.assertAlmostEqual(s["chip_max"], 102.25)
        self.assertEqual(len(s["chip_temps"]), 4)
        self.assertAlmostEqual(s["power_in_w"], 84.25)
        self.assertGreater(s["valid"], 4e7)
        self.assertEqual(s["psu_flags"], {})

    def test_labels_and_timestamps(self):
        m = fb.parse_metrics('a{x="1",y="b"} 2.5 1700000000000\nb 3\n# HELP c\nbad line here\n')
        self.assertEqual(fb.metric(m, "a", x=1, y="b"), 2.5)
        self.assertEqual(fb.metric_ts(m, "a", x=1), 1700000000000)
        self.assertEqual(fb.metric(m, "b"), 3.0)
        self.assertIsNone(fb.metric(m, "c"))


class SummaryTests(unittest.TestCase):
    def test_perfect_work_is_zero_error(self):
        exp = 600e6 * 2040 * 4
        per_s = exp / 2 ** 32
        s = fb.summarize([snap(0, 0), snap(300, per_s * 300)], 2040)
        self.assertAlmostEqual(s["errorPct"], 0.0, places=2)
        self.assertAlmostEqual(s["validHashrateGHs"], exp / 1e9, places=0)

    def test_shortfall_is_error(self):
        exp = 600e6 * 2040 * 4
        per_s = exp * 0.97 / 2 ** 32
        s = fb.summarize([snap(0, 0), snap(300, per_s * 300)], 2040)
        self.assertAlmostEqual(s["errorPct"], 3.0, places=2)
        self.assertGreater(s["jPerTH"], 0)

    def test_counter_reset_raises(self):
        with self.assertRaises(ValueError):
            fb.summarize([snap(0, 1000), snap(10, 10)], 2040)

    def test_slope_and_per_chip(self):
        rows = [snap(i * 10, i * 1e5, chip=80 + i) for i in range(10)]
        s = fb.summarize(rows, 2040)
        self.assertGreater(s["chipSlopeCPerMin"], 0)
        self.assertEqual(len(s["chipMeanPerChipC"]), 4)


class LimitTests(unittest.TestCase):
    def test_breaches(self):
        lim = limits()
        self.assertIsNone(fb.limit_breach(snap(0, 0), lim))
        self.assertIn("chip", fb.limit_breach(snap(0, 0, chip=106), lim))
        self.assertIn("board", fb.limit_breach(snap(0, 0, pcb=71), lim))
        self.assertIn("state", fb.limit_breach(snap(0, 0, state="stopped"), lim))
        self.assertIn("PSU flag", fb.limit_breach(snap(0, 0, flags={"overvoltage": 1}), lim))
        self.assertIn("chips", fb.limit_breach(snap(0, 0, chips=3), lim))

    def test_verdicts(self):
        lim = limits()
        base = {"errorPct": 1.0, "chipMaxMeanC": 90.0, "pcbMaxC": 50.0}
        self.assertEqual(fb.verdict(dict(base), lim), "pass")
        self.assertEqual(fb.verdict(dict(base, errorPct=2.5), lim), "error")
        self.assertEqual(fb.verdict(dict(base, chipMaxMeanC=104.0), lim), "thermal")
        self.assertEqual(fb.verdict(dict(base, aborted="x"), lim), "aborted")

    def test_rank(self):
        rows = [
            {"verdict": "pass", "validHashrateGHs": 5000, "jPerTH": 17},
            {"verdict": "pass", "validHashrateGHs": 4800, "jPerTH": 15},
            {"verdict": "error", "validHashrateGHs": 6000, "jPerTH": 14},
        ]
        self.assertEqual(fb.rank(rows, "hashrate")[0]["validHashrateGHs"], 5000)
        self.assertEqual(fb.rank(rows, "efficiency")[0]["jPerTH"], 15)
        self.assertEqual(len(fb.rank(rows, "hashrate")), 2)

    def test_rank_error_headroom(self):
        # a real efficiency sweep: 1100 mV is cheapest but only just under 2%
        rows = [
            {"verdict": "pass", "voltageMv": 1150, "validHashrateGHs": 4889, "jPerTH": 16.58, "errorPct": 0.14},
            {"verdict": "pass", "voltageMv": 1120, "validHashrateGHs": 4854, "jPerTH": 15.84, "errorPct": 0.86},
            {"verdict": "pass", "voltageMv": 1110, "validHashrateGHs": 4837, "jPerTH": 15.73, "errorPct": 1.21},
            {"verdict": "pass", "voltageMv": 1100, "validHashrateGHs": 4800, "jPerTH": 15.53, "errorPct": 1.95},
            {"verdict": "error", "voltageMv": 1090, "validHashrateGHs": 4726, "jPerTH": 15.47, "errorPct": 3.47},
        ]
        order = [r["voltageMv"] for r in fb.rank(rows, "efficiency", 2.0, 0.75)]
        self.assertEqual(order, [1110, 1120, 1150, 1100])
        self.assertEqual(fb.rank(rows, "efficiency")[0]["voltageMv"], 1100)

    def test_prefer_default_follows_mode(self):
        a = fb.build_parser().parse_args(["1.2.3.4", "--mode", "efficiency"])
        self.assertIsNone(a.prefer)


class PlanTests(unittest.TestCase):
    def args(self, **kw):
        d = dict(max_voltage=1200, max_frequency=800, min_voltage=1000, voltage_step=10, frequency_step=25)
        d.update(kw)
        return types.SimpleNamespace(**d)

    def test_grid_respects_bounds(self):
        b = {"vmin": 0, "vmax": 1180, "fmin": 250, "fmax": 650}
        p = fb.plan("grid", 1160, 600, self.args(), b)
        self.assertEqual(p[0], (1160, 600))
        self.assertTrue(all(v <= 1180 and f <= 650 for v, f in p))
        self.assertIn((1180, 650), p)

    def test_efficiency_walks_down(self):
        b = {"vmin": 0, "vmax": 1200, "fmin": 250, "fmax": 1000}
        p = fb.plan("efficiency", 1150, 600, self.args(min_voltage=1100), b)
        self.assertEqual(p, [(1150, 600), (1140, 600), (1130, 600), (1120, 600), (1110, 600), (1100, 600)])


if __name__ == "__main__":
    unittest.main()


def args_ns(**kw):
    a = fb.build_parser().parse_args(["192.0.2.1"])
    for k, v in kw.items():
        setattr(a, k, v)
    return a


BOUNDS = {"vmin": 1000, "vmax": 1200, "fmin": 250, "fmax": 1000}


class SafetyTests(unittest.TestCase):
    def test_nan_and_missing_temps_are_not_a_silent_pass(self):
        m = fb.parse_metrics(
            'chips_expected 4\nchips_discovered{hashboard="0"} 4\nminer_state{state="running"} 1\n'
            'chip_temperature_celsius{chip_addr="0"} NaN\nchip_temperature_celsius{chip_addr="1"} 120\n')
        s = fb.snapshot(m)
        self.assertEqual(s["chip_max"], 120)
        self.assertTrue(fb.temps_missing(s))          # 1 of 4 temps
        self.assertTrue(fb.temps_missing(fb.snapshot({})))

    def test_guard_tolerates_then_trips_on_missing_temps(self):
        bad = dict(snap(0, 0), chip_temps=[], chip_max=None)
        dev = types.SimpleNamespace(snap=lambda: bad)
        g = fb.Guard(dev, limits(), max_misses=3)
        self.assertEqual(g.check(), (None, None))
        self.assertEqual(g.check(), (None, None))
        self.assertIn("missing", g.check()[1])

    def test_guard_breach_beats_missing_temp(self):
        s = dict(snap(0, 0, chip=120.0, flags={"overvoltage": 1}), chip_temps=[120.0])
        g = fb.Guard(types.SimpleNamespace(snap=lambda: s), limits())
        _, why = g.check()
        self.assertTrue(fb.is_fatal(why))

    def test_guard_starting_is_a_miss_but_heat_still_trips(self):
        g = fb.Guard(types.SimpleNamespace(snap=lambda: snap(0, 0, state="starting")), limits())
        self.assertEqual(g.check(), (None, None))
        hot = fb.Guard(types.SimpleNamespace(snap=lambda: snap(0, 0, chip=110.0, state="starting")), limits())
        self.assertIn("chip", hot.check()[1])

    def test_unreliable_is_not_thermal(self):
        lim = limits()
        for why in ("metrics unreachable (x), 3 samples in a row",
                    "chip temperatures missing from the metrics, 3 samples in a row",
                    "measurement discarded: device clock jumped"):
            self.assertEqual(fb.verdict({"aborted": why}, lim), "unreliable")
        self.assertEqual(fb.verdict({"aborted": "chip 106.0 C over 105.0 C"}, lim), "aborted")

    def test_guard_trips_on_dead_network(self):
        def boom():
            raise OSError("down")
        g = fb.Guard(types.SimpleNamespace(snap=boom), limits(), max_misses=2)
        g.check()
        self.assertIn("unreachable", g.check()[1])

    def test_fatal_reasons(self):
        lim = limits()
        self.assertTrue(fb.is_fatal(fb.limit_breach(snap(0, 0, flags={"overvoltage": 1}), lim)))
        self.assertTrue(fb.is_fatal(fb.limit_breach(snap(0, 0, chips=3), lim)))
        self.assertTrue(fb.is_fatal(fb.limit_breach(snap(0, 0, state="stopped"), lim)))
        self.assertFalse(fb.is_fatal(fb.limit_breach(snap(0, 0, chip=106), lim)))

    def test_start_outside_bounds_is_refused(self):
        a = args_ns(mode="efficiency")
        self.assertIsNotNone(fb.check_start(1300, 600, a, BOUNDS))
        self.assertIsNotNone(fb.check_start(1150, 900, a, BOUNDS))   # over --max-frequency 800
        self.assertIsNotNone(fb.check_start(900, 600, args_ns(mode="grid"), BOUNDS))
        self.assertIsNotNone(fb.check_start(0, 0, args_ns(mode="grid"), BOUNDS))
        self.assertIsNone(fb.check_start(1150, 600, a, BOUNDS))

    def test_bad_steps_rejected(self):
        self.assertIsNotNone(fb.validate_args(args_ns(voltage_step=0)))
        self.assertIsNotNone(fb.validate_args(args_ns(interval=0)))
        self.assertIsNone(fb.validate_args(args_ns()))

    def test_device_clock_jump_discards_window(self):
        a = dict(snap(1000.0, 0), mono=50.0)
        b = dict(snap(1270.0, 300 * 1100), mono=350.0)   # device says 270 s, local says 300 s
        with self.assertRaises(ValueError):
            fb.summarize([a, b], 2040)

    def test_impossible_negative_error_is_invalid(self):
        row = {"errorPct": -2.2, "errorNoisePct": 0.17, "chipMaxMeanC": 80, "pcbMaxC": 50}
        self.assertEqual(fb.verdict(row, limits()), "invalid")
        self.assertEqual(fb.verdict(dict(row, errorPct=-0.3), limits()), "pass")

    def test_describe_handles_missing_error(self):
        r = {"voltageMv": 1150, "frequencyMhz": 0, "validHashrateGHs": 0.0, "errorPct": None,
             "errorNoisePct": None, "jPerTH": None, "chipMaxC": None, "pcbMaxC": None, "verdict": "error"}
        self.assertIn("n/a", fb.describe(r))

    def test_results_filename_is_sanitised(self):
        self.assertNotIn(":", fb.results_base("192.0.2.1:8080"))


class FakeDev:
    def __init__(self, fail_times=0, auth_fail_once=False):
        self.fail_times, self.auth_fail_once = fail_times, auth_fail_once
        self.applied, self.logins = None, 0

    def set_tuning(self, t):
        if self.auth_fail_once:
            self.auth_fail_once = False
            raise fb.AuthError("session expired")
        if self.fail_times:
            self.fail_times -= 1
            raise OSError("network down")
        self.applied = t

    def login(self, u, p):
        self.logins += 1

    def wait_applied(self, mv, mhz):
        if self.applied is None or getattr(self, "stopped", False):
            raise RuntimeError("not applied")

    def get_json(self, path):
        return {"miner": {"tuning": self.applied}}


ORIG = {"Fixed": {"frequency_khz": 600000, "voltage_mv": 1150}}


class RestoreTests(unittest.TestCase):
    def setUp(self):
        self._log = fb.log
        fb.log = lambda msg: None

    def tearDown(self):
        fb.log = self._log

    def make(self, dev, deadline=60):
        r = fb.Restorer(dev, ORIG, "u", "p", deadline=deadline)
        r.sleep = lambda s: None
        return r

    def test_retries_through_network_blip(self):
        dev = FakeDev(fail_times=3)
        r = self.make(dev)
        self.assertTrue(r("test"))
        self.assertEqual(dev.applied, ORIG)

    def test_logs_in_again_on_expired_session(self):
        dev = FakeDev(auth_fail_once=True)
        r = self.make(dev)
        self.assertTrue(r("test"))
        self.assertEqual(dev.logins, 1)

    def test_gives_up_once_and_says_so(self):
        dev = FakeDev(fail_times=10 ** 6)
        r = self.make(dev, deadline=0)
        self.assertFalse(r("test"))
        self.assertTrue(r.gave_up)
        self.assertFalse(r("again"))   # does not loop a second time in finally

    def test_stopped_miner_restore_reports_config_not_failure(self):
        dev = FakeDev()
        dev.stopped = True
        r = self.make(dev)
        self.assertTrue(r("fault"))
        self.assertTrue(r.unconfirmed)
        self.assertFalse(r.gave_up)


class GridTests(unittest.TestCase):
    def walk(self, verdicts, full=False, vs=(1100, 1110, 1120), fs=(600, 625, 650, 675, 700)):
        """verdicts(mv, mhz) -> verdict; returns the settings actually measured."""
        g, seen = fb.GridState(max(fs), full=full), []
        for mv in vs:
            for f in fs:
                if g.skip(mv, f):
                    if g.exhausted():
                        return seen
                    continue
                seen.append((mv, f))
                if g.record(mv, f, verdicts(mv, f)):
                    return seen
        return seen

    def test_new_voltage_starts_at_previous_failure(self):
        # passes up to 600 + (mv-1100)*2.5 MHz
        v = lambda mv, f: "pass" if f <= 600 + (mv - 1100) * 2.5 else "error"
        seen = self.walk(v)
        self.assertEqual(seen, [(1100, 600), (1100, 625), (1110, 625), (1110, 650),
                                (1120, 650), (1120, 675)])
        self.assertGreater(len(self.walk(v, full=True)), len(seen))

    def test_thermal_caps_higher_voltages(self):
        v = lambda mv, f: "thermal" if f >= 650 else "pass"
        self.assertEqual(self.walk(v), [(1100, 600), (1100, 625), (1100, 650)])

    def test_thermal_at_first_frequency_stops(self):
        v = lambda mv, f: "thermal"
        self.assertEqual(self.walk(v), [(1100, 600)])

    def test_passing_to_the_top_ends_the_sweep(self):
        self.assertEqual(len(self.walk(lambda mv, f: "pass")), 5)


class RampTests(unittest.TestCase):
    def ramp_dev(self, readings):
        it = iter(readings)
        last = [None]

        def snap():
            try:
                last[0] = next(it)
            except StopIteration:
                pass
            f, v = last[0]
            return dict(snap_base(), freq_hz=f * 1e6, set_mv=v)
        d = fb.Forge("192.0.2.1")
        d.snap = snap
        return d

    def test_waits_through_a_slow_ramp(self):
        steps = [(850 - 10 * i, 1170 - 2 * i) for i in range(30)] + [(625, 1110)]
        d = self.ramp_dev(steps)
        self.assertEqual(d.wait_applied(1110, 625, stall=5, poll=0)["set_mv"], 1110)

    def test_gives_up_when_stuck(self):
        d = self.ramp_dev([(612.5, 1120)])
        with self.assertRaises(RuntimeError):
            d.wait_applied(1110, 625, stall=0.05, poll=0.01)


def snap_base():
    return snap(0, 0)
