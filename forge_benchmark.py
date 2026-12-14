#!/usr/bin/env python3
# ForgeAxe Hashrate Benchmark
# Copyright (C) 2026 SerpentX
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""Frequency/voltage benchmark for miners running Braiins Forge Firmware.

Measurements come from the unauthenticated Prometheus endpoint on port 8081.
Only applying a setting needs the web login (FORGE_USER / FORGE_PASSWORD, or
an interactive prompt). Settings apply live on Forge, without a reboot.

Error rate is measured from work, not from a firmware counter: the valid
nonce counter is diff-1, so valid hashrate = delta(valid nonces) * 2^32 / dt,
and the shortfall against the theoretical rate of the chips
(frequency * cores per chip * chips) is the error rate.
"""

import argparse
import csv
import getpass
import http.client
import http.cookiejar
import json
import math
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

VERSION = "0.3.1"
NET_ERRORS = (OSError, http.client.HTTPException)
DIFF1_HASHES = 2 ** 32
CORES_PER_CHIP = {"BM1370": 2040, "BM1368": 1276, "BM1366": 894, "BM1397": 672}

_LINE = re.compile(r'^([A-Za-z_:][A-Za-z0-9_:]*)(?:\{((?:[^"}]|"(?:[^"\\]|\\.)*")*)\})?\s+(\S+)(?:\s+(\d+))?$')
_LABEL = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)="((?:[^"\\]|\\.)*)"')


# --------------------------------------------------------------------------- metrics

def parse_metrics(text):
    """Parse Prometheus text into {name: [(labels_dict, value, ts_ms_or_None)]}."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _LINE.match(line)
        if not m:
            continue
        name, labels, value, ts = m.groups()
        try:
            v = float(value)
        except ValueError:
            continue
        lab = dict(_LABEL.findall(labels or ""))
        out.setdefault(name, []).append((lab, v, int(ts) if ts else None))
    return out


def metric(m, name, default=None, **labels):
    for lab, v, _ in m.get(name, []):
        if all(lab.get(k) == str(val) for k, val in labels.items()):
            return v
    return default


def metric_ts(m, name, **labels):
    for lab, _, ts in m.get(name, []):
        if all(lab.get(k) == str(val) for k, val in labels.items()):
            return ts
    return None


def _finite(vals):
    return [v for v in vals if math.isfinite(v)]


def snapshot(m, wall=None, mono=None):
    """Reduce one metrics scrape to the fields the benchmark uses.
    Non-finite readings (NaN/inf from a dead sensor) are dropped, so a bad
    sensor shows up as a missing temperature rather than a silent pass."""
    chips = _finite([v for _, v, _ in m.get("chip_temperature_celsius", [])])
    pcbs = _finite([v for _, v, _ in m.get("pcb_temperature_celsius", [])])
    valid = sum(v for lab, v, _ in m.get("hashboard_shares", []) if lab.get("type") == "valid")
    invalid = sum(v for lab, v, _ in m.get("hashboard_shares", []) if lab.get("type") not in (None, "valid"))
    ts = metric_ts(m, "hashboard_shares", hashboard="0", type="valid")
    flags = {lab.get("flag"): v for lab, v, _ in m.get("psu_status", [])}
    state = next((lab.get("state") for lab, v, _ in m.get("miner_state", []) if v == 1), None)
    return {
        "t": (ts / 1000.0) if ts else (wall if wall is not None else time.time()),
        "mono": mono,
        "freq_hz": sum(v for _, v, _ in m.get("frequency_hertz", [])) / max(1, len(m.get("frequency_hertz", []))),
        "set_mv": round(metric(m, "psu_set_voltage_volts", 0.0) * 1000),
        "meas_mv": round(metric(m, "psu_voltage_volts", 0.0, type="psu") * 1000),
        "hashrate_hs": sum(v for _, v, _ in m.get("hashrate_hps", [])),
        "valid": valid,
        "invalid": invalid,
        "chips": int(sum(v for _, v, _ in m.get("chips_discovered", []))),
        "chips_expected": int(metric(m, "chips_expected", 0)),
        "chip_temps": chips,
        "chip_max": max(chips) if chips else None,
        "pcb_max": max(pcbs) if pcbs else None,
        "psu_temp": metric(m, "psu_temperature_celsius"),
        "power_in_w": metric(m, "psu_power_watts", type="input"),
        "fan_rpm": max((v for _, v, _ in m.get("fan_rpm", [])), default=None),
        "psu_flags": {k: v for k, v in flags.items() if v},
        "state": state,
        "uart_desync": metric(m, "uart_desync_bytes", 0, hashboard="0"),
    }


def expected_hs(freq_hz, chips, cores_per_chip):
    return freq_hz * cores_per_chip * chips


def summarize(samples, cores_per_chip):
    """Turn a window of snapshots into one result row."""
    if len(samples) < 2:
        raise ValueError("need at least two samples")
    a, b = samples[0], samples[-1]
    dt = b["t"] - a["t"]
    if dt <= 0:
        raise ValueError("non-increasing timestamps")
    if a.get("mono") is not None and b.get("mono") is not None:
        dmono = b["mono"] - a["mono"]
        if abs(dt - dmono) > max(2.0, 0.01 * dmono):
            raise ValueError("device clock jumped during the window (%.1f s device vs %.1f s local)"
                             % (dt, dmono))
    dvalid = b["valid"] - a["valid"]
    if dvalid < 0:
        raise ValueError("valid counter went backwards (board restarted?)")
    valid_hs = dvalid * DIFF1_HASHES / dt
    exp = expected_hs(b["freq_hz"], b["chips"] or b["chips_expected"], cores_per_chip)
    err = (1.0 - valid_hs / exp) * 100.0 if exp else None
    # Poisson noise on the nonce count, as a 1-sigma error-rate band.
    noise = (100.0 / (dvalid ** 0.5)) if dvalid > 0 else None
    power = [s["power_in_w"] for s in samples if s["power_in_w"] is not None]
    chip_max = [s["chip_max"] for s in samples if s["chip_max"] is not None]
    pcb = [s["pcb_max"] for s in samples if s["pcb_max"] is not None]
    psu = [s["psu_temp"] for s in samples if s["psu_temp"] is not None]
    w = sum(power) / len(power) if power else None
    paired = [(s["t"], s["chip_max"]) for s in samples if s["chip_max"] is not None]
    half = paired[len(paired) // 2:]
    slope = None
    if len(half) >= 2:
        span = half[-1][0] - half[0][0]
        if span > 0:
            slope = (half[-1][1] - half[0][1]) / span * 60.0
    per_chip = []
    if samples[-1]["chip_temps"]:
        n = len(samples[-1]["chip_temps"])
        cols = [s["chip_temps"] for s in samples if len(s["chip_temps"]) == n]
        per_chip = [round(sum(c[i] for c in cols) / len(cols), 1) for i in range(n)]
    return {
        "seconds": round(dt, 1),
        "validHashrateGHs": round(valid_hs / 1e9, 2),
        "expectedHashrateGHs": round(exp / 1e9, 2) if exp else None,
        "reportedHashrateGHs": round(sum(s["hashrate_hs"] for s in samples) / len(samples) / 1e9, 2),
        "errorPct": round(err, 3) if err is not None else None,
        "errorNoisePct": round(noise, 3) if noise is not None else None,
        "invalidNonces": b["invalid"] - a["invalid"],
        "powerW": round(w, 2) if w is not None else None,
        "jPerTH": round(w / (valid_hs / 1e12), 2) if w and valid_hs > 0 else None,
        "chipMaxC": round(max(chip_max), 2) if chip_max else None,
        "chipMaxMeanC": round(sum(chip_max) / len(chip_max), 2) if chip_max else None,
        "chipMeanPerChipC": per_chip,
        "chipSlopeCPerMin": round(slope, 3) if slope is not None else None,
        "pcbMaxC": round(max(pcb), 2) if pcb else None,
        "psuTempMaxC": round(max(psu), 2) if psu else None,
        "uartDesyncBytes": b["uart_desync"] - a["uart_desync"],
    }


# --------------------------------------------------------------------------- device

class AuthError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Forge:
    def __init__(self, host, metrics_port=8081, timeout=10):
        self.base = "http://" + host
        self.metrics_url = "http://%s:%d/metrics" % (host, metrics_port)
        self.timeout = timeout
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar), _NoRedirect)
        self.logged_in = False

    def scrape(self):
        with urllib.request.urlopen(self.metrics_url, timeout=self.timeout) as r:
            return parse_metrics(r.read().decode("utf-8", "replace"))

    def snap(self):
        return snapshot(self.scrape(), wall=time.time(), mono=time.monotonic())

    def _req(self, method, path, body=None, headers=None):
        req = urllib.request.Request(self.base + path, data=body, method=method, headers=headers or {})
        try:
            r = self.opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            r = e
        return r

    def login(self, user, password):
        self._creds = (user, password)
        body = urllib.parse.urlencode({"username": user, "password": password}).encode()
        r = self._req("POST", "/login", body, {"Content-Type": "application/x-www-form-urlencoded"})
        loc = r.headers.get("Location", "") if r.headers else ""
        if "err" in loc:
            raise AuthError("login rejected (wrong username or password)")
        check = self._req("GET", "/api/config")
        if check.getcode() != 200:
            raise AuthError("login did not produce a session (HTTP %s)" % check.getcode())
        self.logged_in = True

    def get_json(self, path):
        r = self._req("GET", path, headers={"Cache-Control": "no-store"})
        if r.getcode() == 401:
            raise AuthError("session expired")
        if r.getcode() != 200:
            raise RuntimeError("GET %s -> HTTP %s" % (path, r.getcode()))
        return json.loads(r.read().decode())

    def _csrf(self):
        r = self._req("HEAD", "/", headers={"Cache-Control": "no-store"})
        tok = r.headers.get("X-CSRF-Token", "") if r.headers else ""
        if not tok:
            raise AuthError("no CSRF token (session expired?)")
        return tok

    def post_config(self, partial):
        try:
            self._post_config(partial)
        except AuthError:
            if not getattr(self, "_creds", None):
                raise
            self.login(*self._creds)
            self._post_config(partial)

    def _post_config(self, partial):
        r = self._req("POST", "/api/config", json.dumps(partial).encode(),
                      {"Content-Type": "application/json", "X-CSRF-Token": self._csrf()})
        if r.getcode() == 401:
            raise AuthError("session expired")
        if r.getcode() != 200:
            raise RuntimeError("POST /api/config -> HTTP %s: %s" % (r.getcode(), r.read()[:200]))

    def set_tuning(self, tuning):
        self.post_config({"miner": {"tuning": tuning}})

    def set_fixed(self, mv, mhz):
        self.set_tuning({"Fixed": {"frequency_khz": int(mhz * 1000), "voltage_mv": int(mv)}})

    def wait_applied(self, mv, mhz, stall=45, limit=600, poll=1.5):
        """Wait until the miner runs the target setting. Forge ramps frequency
        and voltage gradually (a few MHz per second), so a big jump can take a
        minute or more: keep waiting while the readings are still moving, and
        give up only when they stop changing for `stall` seconds."""
        start = time.time()
        moved_at, last, prev = start, None, None
        while time.time() - start < limit:
            try:
                last = self.snap()
                if abs(last["freq_hz"] - mhz * 1e6) < 1e3 and abs(last["set_mv"] - mv) <= 1:
                    return last
                cur = (last["freq_hz"], last["set_mv"])
                if cur != prev:
                    moved_at, prev = time.time(), cur
            except NET_ERRORS:
                pass
            if time.time() - moved_at > stall:
                break
            time.sleep(poll)
        raise RuntimeError("device did not reach %d mV / %d MHz (stuck at %s mV / %s MHz)"
                           % (mv, mhz, last and last["set_mv"], last and last["freq_hz"] / 1e6))


# --------------------------------------------------------------------------- limits

FATAL_PREFIXES = ("miner state", "PSU flag", "only ")


UNRELIABLE_PREFIXES = ("metrics unreachable", "chip temperatures missing", "miner state missing",
                       "miner is starting", "measurement discarded")


def is_unreliable(reason):
    """The measurement could not be trusted; says nothing about the setting itself."""
    return bool(reason) and reason.startswith(UNRELIABLE_PREFIXES)


def is_fatal(reason):
    """Faults that are not about heat: stop the whole run, do not try a higher voltage."""
    return bool(reason) and reason.startswith(FATAL_PREFIXES)


def temps_missing(s):
    want = s["chips_expected"] or s["chips"]
    return s["chip_max"] is None or (want and len(s["chip_temps"]) < want)


def limit_breach(s, lim):
    """Return a reason string if a snapshot breaks a hard limit, else None.
    Missing temperatures are handled by the caller (see Guard)."""
    if s["state"] is not None and s["state"] != "running":
        return "miner state is %s" % s["state"]
    if s["psu_flags"]:
        return "PSU flag set: %s" % ",".join(sorted(s["psu_flags"]))
    if s["chips_expected"] and s["chips"] < s["chips_expected"]:
        return "only %d of %d chips present" % (s["chips"], s["chips_expected"])
    if s["chip_max"] is not None and s["chip_max"] > lim.max_chip_temp:
        return "chip %.1f C over %.1f C" % (s["chip_max"], lim.max_chip_temp)
    if s["pcb_max"] is not None and s["pcb_max"] > lim.max_pcb_temp:
        return "board %.1f C over %.1f C" % (s["pcb_max"], lim.max_pcb_temp)
    if s["psu_temp"] is not None and s["psu_temp"] > lim.max_psu_temp:
        return "PSU %.1f C over %.1f C" % (s["psu_temp"], lim.max_psu_temp)
    return None


def verdict(row, lim):
    """Classify a measured row: pass / error / invalid / thermal / aborted / unreliable."""
    if row.get("aborted"):
        return "unreliable" if is_unreliable(row["aborted"]) else "aborted"
    if row["errorPct"] is None or row["errorPct"] > lim.max_error:
        return "error"
    noise = row.get("errorNoisePct") or 0.0
    if row["errorPct"] < -(3 * noise + 0.5):
        return "invalid"  # more valid work than the chips can do: clock or counter glitch
    if row["chipMaxMeanC"] is not None and row["chipMaxMeanC"] > lim.max_chip_temp - lim.thermal_margin:
        return "thermal"
    if row["pcbMaxC"] is not None and row["pcbMaxC"] > lim.max_pcb_temp - lim.thermal_margin:
        return "thermal"
    return "pass"


def rank(rows, prefer, max_error=None, headroom=1.0):
    """Best passer first. Passers whose error is within headroom * max_error come
    ahead of ones that only just scraped under the ceiling, so the pick is not a
    setting sitting on the edge of the error cliff."""
    passers = [r for r in rows if r["verdict"] == "pass"]
    if prefer == "hashrate":
        key = lambda r: (-r["validHashrateGHs"], r["jPerTH"] or 1e9)
    else:
        key = lambda r: (r["jPerTH"] or 1e9, -r["validHashrateGHs"])
    if max_error is None:
        return sorted(passers, key=key)
    cap = max_error * headroom
    return sorted(passers, key=lambda r: (r["errorPct"] > cap,) + key(r))


def plan(mode, v0, f0, args, bounds):
    """Ordered list of (mv, mhz) the sweep may visit (it can stop early)."""
    vmin, vmax = bounds["vmin"], min(bounds["vmax"], args.max_voltage)
    fmin, fmax = bounds["fmin"], min(bounds["fmax"], args.max_frequency)
    if mode == "efficiency":
        out, v = [], v0
        while v >= max(vmin, args.min_voltage):
            out.append((v, f0))
            v -= args.voltage_step
        return out
    out = []
    v = v0
    while v <= vmax:
        f = f0
        while f <= fmax:
            if f >= fmin:
                out.append((v, f))
            f += args.frequency_step
        v += args.voltage_step
    return out


class GridState:
    """Decides which grid settings are worth measuring.

    Errors fall as voltage rises, so a frequency that passed at one voltage
    will pass at the next. Each new voltage therefore starts at the frequency
    that failed one voltage lower, instead of re-measuring everything from f0.
    A thermal stop caps frequency for all higher voltages. full=True measures
    every frequency at every voltage (the old behaviour)."""

    def __init__(self, fmax, full=False):
        self.fmax, self.full = fmax, full
        self.f_cap = self.floor = self.cur_v = self.done_v = None
        self.fail_at = self.top_pass = self.first_at_v = None

    def _new_voltage(self, mv):
        if self.cur_v is not None and not self.full:
            if self.fail_at is not None:
                self.floor = self.fail_at
            elif self.f_cap is not None:
                self.floor = self.f_cap        # heat-capped: more voltage below the cap only costs power
            elif self.top_pass is not None and self.top_pass >= self.fmax:
                self.floor = self.fmax + 1     # passed all the way up: nothing left to find
        self.cur_v, self.fail_at, self.top_pass, self.first_at_v = mv, None, None, None

    def skip(self, mv, mhz):
        if mv != self.cur_v:
            self._new_voltage(mv)
        if self.done_v == mv:
            return True
        if self.f_cap is not None and mhz >= self.f_cap:
            return True
        return self.floor is not None and mhz < self.floor

    def record(self, mv, mhz, verdict):
        """Returns True if this was a thermal stop at the first frequency of its voltage."""
        first = self.first_at_v is None
        if first:
            self.first_at_v = mhz
        if verdict == "pass":
            self.top_pass = mhz
        elif verdict in ("error", "invalid"):
            self.fail_at, self.done_v = mhz, mv
        elif verdict in ("thermal", "aborted"):
            self.f_cap = mhz if self.f_cap is None else min(self.f_cap, mhz)
            self.done_v = mv
            return first
        return False

    def exhausted(self):
        if self.floor is None:
            return False
        return self.floor > self.fmax or (self.f_cap is not None and self.floor >= self.f_cap)


# --------------------------------------------------------------------------- run

def log(msg):
    print("[%s] %s" % (datetime.now().strftime("%H:%M:%S"), msg), flush=True)


class Guard:
    """Takes snapshots and checks limits, tolerating a few transient misses
    (a failed scrape, a sample without chip temperatures) before giving up.
    check() returns (snapshot_or_None, reason_or_None)."""

    def __init__(self, dev, lim, max_misses=3):
        self.dev, self.lim, self.max_misses, self.misses = dev, lim, max_misses, 0

    def check(self):
        try:
            s = self.dev.snap()
        except NET_ERRORS as e:
            return self._miss("metrics unreachable (%s)" % e)
        # a real breach wins over a missing reading; "starting" is judged on the rest
        probe = dict(s, state="running") if s["state"] == "starting" else s
        why = limit_breach(probe, self.lim)
        if why:
            return s, why
        if s["state"] is None:
            return self._miss("miner state missing from the metrics")
        if s["state"] == "starting":
            return self._miss("miner is starting")
        if temps_missing(s):
            return self._miss("chip temperatures missing from the metrics")
        self.misses = 0
        return s, None

    def _miss(self, why):
        self.misses += 1
        if self.misses >= self.max_misses:
            return None, "%s, %d samples in a row" % (why, self.misses)
        return None, None


def safe_summarize(samples, cores):
    try:
        return summarize(samples, cores)
    except ValueError as e:
        return {"aborted": "measurement discarded: %s" % e}


def measure(dev, mv, mhz, args, lim, cores):
    """Apply one setting, warm up, then sample. Returns a result row."""
    row = {"voltageMv": mv, "frequencyMhz": mhz}
    log("Applying %d mV / %d MHz" % (mv, mhz))
    dev.set_fixed(mv, mhz)
    dev.wait_applied(mv, mhz)
    guard = Guard(dev, lim)
    end_warm = time.time() + args.warmup
    while time.time() < end_warm:
        _, why = guard.check()
        if why:
            row.update(aborted=why, phase="warmup")
            log("  stopped during warm-up: %s" % why)
            return row
        time.sleep(args.interval)
    samples = []
    while not samples:
        s, why = guard.check()
        if why:
            row.update(aborted=why, phase="sample")
            log("  stopped before sampling: %s" % why)
            return row
        if s:
            samples.append(s)
        else:
            time.sleep(args.interval)
    end = time.time() + args.benchmark_time
    while time.time() < end:
        time.sleep(args.interval)
        s, why = guard.check()
        if why:
            row.update(aborted=why, phase="sample")
            log("  stopped while sampling: %s" % why)
            if len(samples) >= 3:
                part = safe_summarize(samples, cores)
                part.pop("aborted", None)
                row.update(part)
            return row
        if s is None:
            continue
        samples.append(s)
        if args.verbose:
            log("  %5.1f%% chip %s  board %s  %.0f W  %.0f GH/s"
                % (100 * (1 - (end - time.time()) / args.benchmark_time), s["chip_max"], s["pcb_max"],
                   s["power_in_w"] or 0, s["hashrate_hs"] / 1e9))
    row.update(safe_summarize(samples, cores))
    return row


def _f(v, fmt, none="n/a"):
    return none if v is None else fmt % v


def describe(r):
    if r.get("aborted") and r.get("validHashrateGHs") is None:
        return "%4d mV %4d MHz  ABORTED (%s)" % (r["voltageMv"], r["frequencyMhz"], r["aborted"])
    return ("%4d mV %4d MHz  %8.1f GH/s valid  err %s (+/-%s)  %s J/TH  chip max %s C  board %s C  [%s]"
            % (r["voltageMv"], r["frequencyMhz"], r["validHashrateGHs"],
               _f(r.get("errorPct"), "%6.2f%%"), _f(r.get("errorNoisePct"), "%.2f"),
               _f(r.get("jPerTH"), "%6.2f"), _f(r.get("chipMaxC"), "%5.1f"),
               _f(r.get("pcbMaxC"), "%5.1f"), r.get("verdict", "?")))


def soak(dev, row, args, lim, cores):
    log("Soak: holding %d mV / %d MHz for %d min" % (row["voltageMv"], row["frequencyMhz"], args.soak))
    guard = Guard(dev, lim)
    samples = []
    end = time.time() + args.soak * 60
    while time.time() < end:
        s, why = guard.check()
        if why:
            return False, why
        if s:
            samples.append(s)
        time.sleep(args.interval)
    try:
        r = summarize(samples, cores)
    except ValueError as e:
        return False, "soak measurement discarded: %s" % e
    log("  soak: %.1f GH/s valid, err %s, chip max %s C"
        % (r["validHashrateGHs"], _f(r["errorPct"], "%.2f%%"), _f(r["chipMaxC"], "%.1f")))
    if r["errorPct"] is None or r["errorPct"] > lim.max_error:
        return False, "error %s over %.2f%%" % (_f(r["errorPct"], "%.2f%%"), lim.max_error)
    if r["chipMaxMeanC"] is None or r["chipMaxMeanC"] > lim.max_chip_temp - lim.thermal_margin:
        return False, "chip %s C inside the %.1f C margin" % (_f(r["chipMaxMeanC"], "%.1f"), lim.thermal_margin)
    return True, None


def apply_original_wait(dev, original):
    """Best effort: let the ramp back to the original setting finish."""
    fixed = original.get("Fixed") if isinstance(original, dict) else None
    if fixed and "voltage_mv" in fixed and "frequency_khz" in fixed:
        try:
            dev.wait_applied(fixed["voltage_mv"], fixed["frequency_khz"] / 1000.0)
        except RuntimeError as e:
            log("  original setting not reached yet (%s)" % e)


def cool_down(dev, lim, baseline=None, timeout=300, interval=5):
    """After a thermal abort, wait on the safe setting until the chips are back
    near where they started, so the next setting does not abort on residual heat."""
    target = lim.max_chip_temp - lim.thermal_margin - 5
    if baseline is not None:
        target = min(lim.max_chip_temp - lim.thermal_margin - 1, max(target, baseline + 3))
    end = time.time() + timeout
    while time.time() < end:
        try:
            s = dev.snap()
            if is_fatal(limit_breach(s, lim)):
                return False
            if s["chip_max"] is not None and s["chip_max"] < target:
                return True
        except NET_ERRORS:
            pass
        time.sleep(interval)
    return False


def credentials(args):
    user = args.user or os.environ.get("FORGE_USER")
    pw = os.environ.get("FORGE_PASSWORD")
    if not user:
        if not sys.stdin.isatty():
            raise AuthError("set FORGE_USER and FORGE_PASSWORD, or run interactively")
        user = input("Forge username: ").strip()
    if pw is None:
        if not sys.stdin.isatty():
            raise AuthError("set FORGE_PASSWORD, or run interactively")
        pw = getpass.getpass("Forge password: ")
    return user, pw


def results_base(host):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", host)
    return "forge_benchmark_results_%s_%s" % (safe, datetime.now().strftime("%Y-%m-%d_%H%M%S"))


def save(rows, meta, base):
    """Written after every setting, so a hard kill loses at most one row."""
    with open(base + ".json", "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "results": rows}, f, indent=2)
    cols = ["voltageMv", "frequencyMhz", "verdict", "validHashrateGHs", "expectedHashrateGHs",
            "reportedHashrateGHs", "errorPct", "errorNoisePct", "powerW", "jPerTH", "chipMaxC",
            "chipMaxMeanC", "chipSlopeCPerMin", "pcbMaxC", "psuTempMaxC", "uartDesyncBytes", "aborted"]
    with open(base + ".csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    return base


def build_parser():
    p = argparse.ArgumentParser(description="ForgeAxe Hashrate Benchmark: tuning sweep for Braiins Forge Firmware miners")
    p.add_argument("host", help="miner IP or hostname, e.g. 192.168.1.50")
    p.add_argument("--mode", choices=["grid", "efficiency"], default="grid",
                   help="grid: raise frequency at each voltage; efficiency: hold frequency, lower voltage")
    p.add_argument("-v", "--voltage", type=int, help="start voltage in mV (default: current)")
    p.add_argument("-f", "--frequency", type=int, help="start frequency in MHz (default: current)")
    p.add_argument("--voltage-step", type=int, default=10)
    p.add_argument("--frequency-step", type=int, default=25)
    p.add_argument("--max-voltage", type=int, default=1200)
    p.add_argument("--min-voltage", type=int, default=1000, help="efficiency mode floor")
    p.add_argument("--max-frequency", type=int, default=800)
    p.add_argument("--max-error", type=float, default=2.0, help="error ceiling in percent (default 2.0)")
    p.add_argument("--max-chip-temp", type=float, default=105.0, help="hottest chip limit, C (firmware stops at 110)")
    p.add_argument("--max-pcb-temp", type=float, default=70.0)
    p.add_argument("--max-psu-temp", type=float, default=85.0)
    p.add_argument("--thermal-margin", type=float, default=2.0,
                   help="a passing setting must average this far under the chip/board limits")
    p.add_argument("--prefer", choices=["hashrate", "efficiency"],
                   help="what to pick among passers (default: efficiency in efficiency mode, else hashrate)")
    p.add_argument("--error-headroom", type=float, default=0.75,
                   help="prefer settings whose error is under this fraction of --max-error")
    p.add_argument("--grid-full", action="store_true",
                   help="grid: measure every frequency at every voltage instead of starting each "
                        "voltage where the previous one failed")
    p.add_argument("--warmup", type=int, default=120, help="seconds after applying before sampling")
    p.add_argument("--benchmark-time", type=int, default=300, help="sample window per setting, seconds")
    p.add_argument("--interval", type=int, default=5)
    p.add_argument("--soak", type=int, default=0, help="minutes to verify the chosen setting (0 = skip)")
    p.add_argument("--cores-per-chip", type=int, help="override small-core count (BM1370 = 2040)")
    p.add_argument("--user", help="web login user (else FORGE_USER, else prompt)")
    p.add_argument("--metrics-port", type=int, default=8081)
    p.add_argument("--check", action="store_true", help="read-only: measure the current setting, no login")
    p.add_argument("--dry-run", action="store_true", help="print the plan and exit without changes")
    p.add_argument("--verbose", action="store_true")
    return p


class Restorer:
    """Puts the original tuning back and confirms the miner took it. Retries
    with backoff, logs in again if the session expired, and ignores Ctrl+C
    while it works, so an impatient second Ctrl+C cannot abandon it."""

    def __init__(self, dev, original, user, password, deadline=180):
        self.dev, self.original, self.user, self.password = dev, original, user, password
        self.deadline = deadline
        self.done = False
        self.gave_up = False
        self.unconfirmed = False
        self.sleep = time.sleep

    def _apply_and_verify(self):
        try:
            self.dev.set_tuning(self.original)
        except AuthError:
            self.dev.login(self.user, self.password)
            self.dev.set_tuning(self.original)
        fixed = self.original.get("Fixed") if isinstance(self.original, dict) else None
        if fixed and "voltage_mv" in fixed and "frequency_khz" in fixed:
            try:
                self.dev.wait_applied(fixed["voltage_mv"], fixed["frequency_khz"] / 1000.0)
                return
            except RuntimeError:
                pass   # e.g. miner stopped after a fault: fall back to the saved config
        now = self.dev.get_json("/api/config")["miner"]["tuning"]
        if now != self.original:
            raise RuntimeError("config still shows %s" % json.dumps(now))
        if fixed:
            self.unconfirmed = True

    def __call__(self, reason):
        if self.done:
            return True
        if self.gave_up:
            return False
        log("Restoring original tuning (%s)" % reason)
        old = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            end = time.monotonic() + self.deadline
            delay, attempt = 2, 0
            while True:
                attempt += 1
                try:
                    self._apply_and_verify()
                    self.done = True
                    if self.unconfirmed:
                        log("  original tuning saved in the config; the miner is not running it yet, "
                            "so it is not confirmed live")
                    else:
                        log("  original tuning restored and confirmed")
                    return True
                except Exception as e:
                    if time.monotonic() >= end:
                        log("  RESTORE FAILED after %d tries (%s). Set it back in the web UI: %s"
                            % (attempt, e, json.dumps(self.original)))
                        self.gave_up = True
                        return False
                    log("  restore attempt %d failed (%s); retrying in %d s" % (attempt, e, delay))
                self.sleep(delay)
                delay = min(delay * 2, 30)
        finally:
            signal.signal(signal.SIGINT, old)


def _to_interrupt(signum, frame):
    raise KeyboardInterrupt


def validate_args(args):
    for name in ("voltage_step", "frequency_step", "interval", "benchmark_time"):
        if getattr(args, name) <= 0:
            return "--%s must be positive" % name.replace("_", "-")
    for name in ("warmup", "soak"):
        if getattr(args, name) < 0:
            return "--%s cannot be negative" % name
    if not 0 < args.error_headroom <= 1:
        return "--error-headroom must be between 0 and 1"
    return None


def check_start(v0, f0, args, bounds):
    vmin, vmax = bounds["vmin"], min(bounds["vmax"], args.max_voltage)
    fmin, fmax = bounds["fmin"], min(bounds["fmax"], args.max_frequency)
    if args.mode == "efficiency":
        vmin = max(vmin, args.min_voltage)
    if not vmin <= v0 <= vmax:
        return "start voltage %d mV is outside %d-%d mV" % (v0, vmin, vmax)
    if not fmin <= f0 <= fmax:
        return "start frequency %d MHz is outside %d-%d MHz" % (f0, fmin, fmax)
    return None


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.prefer is None:
        args.prefer = "efficiency" if args.mode == "efficiency" else "hashrate"
    bad = validate_args(args)
    if bad:
        print("Bad option: %s" % bad, file=sys.stderr)
        return 2
    lim = args
    dev = Forge(args.host, args.metrics_port)
    try:
        s = dev.snap()
    except OSError as e:
        print("Cannot read metrics from %s: %s" % (dev.metrics_url, e), file=sys.stderr)
        return 1
    cur_mv, cur_mhz = s["set_mv"], int(round(s["freq_hz"] / 1e6))
    log("ForgeAxe Hashrate Benchmark %s  |  %s: %d chips, %d mV / %d MHz, %.0f GH/s, hottest chip %s C"
        % (VERSION, args.host, s["chips"], cur_mv, cur_mhz, s["hashrate_hs"] / 1e9, _f(s["chip_max"], "%.1f")))
    if s["state"] != "running":
        print("Miner is not running (state: %s); start it before benchmarking." % s["state"], file=sys.stderr)
        return 1
    why = limit_breach(s, args)
    if why:
        print("Miner is already outside the limits (%s); not starting." % why, file=sys.stderr)
        return 1

    if args.check:
        cores = args.cores_per_chip or CORES_PER_CHIP["BM1370"]
        samples = [s]
        end = time.time() + args.benchmark_time
        try:
            while time.time() < end:
                time.sleep(args.interval)
                try:
                    samples.append(dev.snap())
                except NET_ERRORS:
                    pass
        except KeyboardInterrupt:
            log("interrupted; summarising what was sampled")
        try:
            r = summarize(samples, cores)
        except ValueError as e:
            print("Measurement discarded: %s" % e, file=sys.stderr)
            return 1
        r.update(voltageMv=cur_mv, frequencyMhz=cur_mhz)
        r["verdict"] = verdict(r, lim)
        print(describe(r))
        print("  per-chip mean temps: %s" % r["chipMeanPerChipC"])
        if not args.cores_per_chip:
            print("  (error assumes BM1370, %d cores per chip; use --cores-per-chip for other ASICs)"
                  % cores)
        return 0

    v0 = args.voltage or cur_mv
    f0 = args.frequency or cur_mhz
    if args.dry_run:
        bounds = {"vmin": 0, "vmax": 1200, "fmin": 250, "fmax": 1000}
        bad = check_start(v0, f0, args, bounds)
        if bad:
            print("Refusing: %s" % bad, file=sys.stderr)
            return 2
        steps = plan(args.mode, v0, f0, args, bounds)
        print("Plan (%s, may stop early): %d settings, ~%d min each" %
              (args.mode, len(steps), round((args.warmup + args.benchmark_time) / 60)))
        for mv, mhz in steps[:40]:
            print("  %d mV / %d MHz" % (mv, mhz))
        print("Limits: error %.2f%%, chip %.0f C, board %.0f C, PSU %.0f C, margin %.1f C"
              % (args.max_error, args.max_chip_temp, args.max_pcb_temp, args.max_psu_temp, args.thermal_margin))
        print("(dry run uses generic BM1370 bounds; a real run uses the limits the miner reports)")
        if args.mode == "grid" and not args.grid_full:
            print("(grid count is an upper bound: each voltage starts where the one below failed)")
        return 0

    user, pw = credentials(args)
    dev.login(user, pw)
    asic = dev.get_json("/api/system/asic")
    b = asic.get("bounds") or {}
    bounds = {"vmin": (b.get("voltageMv") or {}).get("start", 0),
              "vmax": (b.get("voltageMv") or {}).get("end", 1200),
              "fmin": (b.get("frequencyKhz") or {}).get("start", 250000) // 1000,
              "fmax": (b.get("frequencyKhz") or {}).get("end", 1000000) // 1000}
    bad = check_start(v0, f0, args, bounds)
    if bad:
        print("Refusing: %s" % bad, file=sys.stderr)
        return 2
    cores = args.cores_per_chip or CORES_PER_CHIP.get(asic.get("asicModel"), CORES_PER_CHIP["BM1370"])
    original = dev.get_json("/api/config")["miner"]["tuning"]
    log("Original tuning saved: %s" % json.dumps(original))
    restore = Restorer(dev, original, user, pw)
    baseline = s["chip_max"]
    del pw

    for name in ("SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _to_interrupt)

    rows = []
    base = results_base(args.host)
    meta = {"tool": "forge-benchmark", "version": VERSION, "host": args.host, "mode": args.mode,
            "started": datetime.now().isoformat(timespec="seconds"), "coresPerChip": cores,
            "asicModel": asic.get("asicModel"), "original": original,
            "limits": {k: getattr(args, k) for k in ("max_error", "max_chip_temp", "max_pcb_temp",
                                                      "max_psu_temp", "thermal_margin", "error_headroom")}}
    code = 0
    try:
        grid = GridState(min(bounds["fmax"], args.max_frequency), full=args.grid_full)
        fatal = None
        unreliable = None
        for mv, mhz in plan(args.mode, v0, f0, args, bounds):
            if args.mode == "grid":
                if grid.skip(mv, mhz):
                    if grid.exhausted():
                        log("Nothing left to find at higher voltages; sweep complete.")
                        break
                    continue
            for attempt in (1, 2):
                r = measure(dev, mv, mhz, args, lim, cores)
                r["verdict"] = verdict(r, lim)
                rows.append(r)
                save(rows, meta, base)
                print("  " + describe(r), flush=True)
                if r["verdict"] != "unreliable" or attempt == 2:
                    break
                log("  measurement unreliable (%s); repeating this setting once" % r["aborted"])
            if r["verdict"] == "unreliable":
                unreliable = r["aborted"]
                log("Measurements are not reliable (%s); stopping the run." % unreliable)
                break
            if is_fatal(r.get("aborted")):
                fatal = r["aborted"]
                log("Hardware fault (%s); stopping the run." % fatal)
                break
            hot_at_first = grid.record(mv, mhz, r["verdict"]) if args.mode == "grid" else False
            if r["verdict"] in ("thermal", "aborted"):
                if args.mode == "efficiency":
                    break
                if hot_at_first:
                    log("Too hot at the first frequency of this voltage; higher voltages only run hotter. Stopping.")
                    break
                dev.set_tuning(original)
                apply_original_wait(dev, original)
                if not cool_down(dev, lim, baseline):
                    log("Chips did not cool down on the original setting; stopping.")
                    break
            elif r["verdict"] in ("error", "invalid"):
                if args.mode == "efficiency":
                    break
        chosen = None
        if fatal:
            restore("hardware fault: %s" % fatal)
            code = 1
        elif unreliable and not rank(rows, args.prefer, args.max_error, args.error_headroom):
            restore("measurements unreliable")
            code = 1
        else:
            for cand in rank(rows, args.prefer, args.max_error, args.error_headroom):
                dev.set_fixed(cand["voltageMv"], cand["frequencyMhz"])
                dev.wait_applied(cand["voltageMv"], cand["frequencyMhz"])
                if args.soak:
                    ok, why = soak(dev, cand, args, lim, cores)
                    cand["soak"] = "pass" if ok else why
                    save(rows, meta, base)
                    if not ok:
                        if is_fatal(why):
                            log("Hardware fault during soak (%s); stopping." % why)
                            code = 1
                            break
                        log("  soak failed (%s); trying the next passer" % why)
                        dev.set_tuning(original)
                        apply_original_wait(dev, original)
                        cool_down(dev, lim, baseline)
                        continue
                chosen = cand
                break
        if chosen:
            restore.done = True
            log("Applied best: %d mV / %d MHz  (%.1f GH/s valid, %s error, %s J/TH, chip max %s C)"
                % (chosen["voltageMv"], chosen["frequencyMhz"], chosen["validHashrateGHs"],
                   _f(chosen["errorPct"], "%.2f%%"), _f(chosen["jPerTH"], "%.2f"),
                   _f(chosen["chipMaxC"], "%.1f")))
            meta["selected"] = {"voltageMv": chosen["voltageMv"], "frequencyMhz": chosen["frequencyMhz"]}
        else:
            restore("no setting passed every check")
    except KeyboardInterrupt:
        restore("interrupted")
        code = 130
    except Exception as e:
        log("Error: %s" % e)
        restore("error")
        raise
    finally:
        if not restore.done:
            restore("finished without a selection")
        meta["finished"] = datetime.now().isoformat(timespec="seconds")
        meta["restored"] = restore.done and "selected" not in meta
        if restore.gave_up:
            code = 1
        if rows:
            save(rows, meta, base)
            log("Results: %s.json / .csv" % base)
            print("\nAll settings tested:")
            for r in rows:
                print("  " + describe(r))
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AuthError as e:
        print("Login problem: %s" % e, file=sys.stderr)
        sys.exit(2)
    except OSError as e:
        print("Network problem: %s" % e, file=sys.stderr)
        sys.exit(1)
