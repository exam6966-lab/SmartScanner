#!/usr/bin/env python3
"""Heat, power and resource benchmark for every SmartScanner operating scenario.

Run it on the Raspberry Pi with the service stopped (only one process can own the camera):

    sudo systemctl stop smartscanner
    ./venv/bin/python benchmark.py                 # all scenarios, 120 s each
    ./venv/bin/python benchmark.py --secs 60 --only camera_720p_record,scanner_8MP_view
    ./venv/bin/python benchmark.py --list
    sudo systemctl start smartscanner

For each scenario it samples every 2 s: CPU temperature, throttle flags, CPU load, free RAM,
live-view frame rate and (when a PiSugar is readable) battery voltage and current.
Results are written to ~/smartscanner-benchmark/<timestamp>/ as samples.csv, summary.json and
summary.md, and the summary is printed at the end.
"""
import argparse
import csv
import json
import os
import statistics
import sys
import threading
import time
from datetime import datetime

import config
import health
import camera_engine

SAMPLE_SEC = 2.0
USER = "benchmark"


def _num(text):
    """Extract the first float from replies such as 'battery_i: 0.35'."""
    if not text:
        return None
    try:
        return float(str(text).split(":")[-1].strip().split()[0])
    except Exception:
        return None


def read_power():
    """Return (volts, milliamps) from pisugar-server, or (None, None)."""
    try:
        v = _num(health._pisugar_socket_query("get battery_v"))
        i = _num(health._pisugar_socket_query("get battery_i"))
    except Exception:
        return None, None
    return v, (i * 1000.0 if i is not None else None)


def read_sample(eng):
    st = eng.get_status()
    cpu = health._get_cpu_percent()
    v, ma = read_power()
    thr = health.get_throttled()
    return {
        "t": time.time(),
        "temp_c": health.get_cpu_temp_c(),
        "throttled": thr.get("raw"),
        "under_voltage_now": bool(thr.get("under_voltage_now")),
        "cpu_pct": cpu,
        "mem_avail_mb": health.get_mem_available_mb(),
        "fps": st.get("fps"),
        "state": st.get("state"),
        "battery_v": v,
        "battery_ma": ma,
        "thermal_limit_active": bool(st.get("thermal_throttled")),
    }


# ---- Scenarios ---------------------------------------------------------------------------

def _wake(eng, mode, **kw):
    eng._sleep_timeout_sec = 10 ** 6  # never auto-sleep during a measurement
    eng.set_device_mode(mode)
    if mode == "camera" and "camera_res" in kw:
        eng.set_camera_resolution(kw["camera_res"])
    if mode == "scanner" and "scan_res" in kw:
        eng.set_scanner_resolution(kw["scan_res"])
    eng.start_stream()


def _sc_idle(eng):
    eng.set_motion_wake(False)
    eng.stop_stream()


def _sc_standby(eng):
    eng.set_motion_wake(True, "medium")
    eng.stop_stream()


def _make_view(mode, **kw):
    def setup(eng):
        eng.set_motion_wake(False)
        _wake(eng, mode, **kw)
    return setup


def _make_record(mode, **kw):
    def setup(eng):
        eng.set_motion_wake(False)
        _wake(eng, mode, **kw)
        time.sleep(4)
        eng.start_recording(USER)
    return setup


def _make_scan_burst(res):
    state = {"stop": False, "thread": None}

    def loop(eng):
        while not state["stop"]:
            try:
                eng.capture_scan(res, "enhanced", True, USER)
            except Exception as exc:
                print(f"    scan failed: {exc}")
            for _ in range(10):
                if state["stop"]:
                    return
                time.sleep(1)

    def setup(eng):
        eng.set_motion_wake(False)
        _wake(eng, "scanner", scan_res=res)
        state["stop"] = False
        state["thread"] = threading.Thread(target=loop, args=(eng,), daemon=True)
        state["thread"].start()

    def teardown(eng):
        state["stop"] = True
        if state["thread"]:
            state["thread"].join(timeout=30)

    return setup, teardown


def _stop_all(eng):
    try:
        eng.stop_recording("benchmark")
    except Exception:
        pass


SCENARIOS = {
    "idle_deep": (_sc_idle, None, "Camera fully stopped (Deep Idle), Wi-Fi on"),
    "standby_motion": (_sc_standby, None, "Motion Standby (320x240 at ~1.5 fps)"),
    "camera_720p_view": (_make_view("camera", camera_res="720p"), None, "Camera mode, 720p live view"),
    "camera_1080p_view": (_make_view("camera", camera_res="1080p"), None, "Camera mode, 1080p live view"),
    "camera_720p_record": (_make_record("camera", camera_res="720p"), _stop_all, "Camera mode, 720p recording"),
    "camera_1080p_record": (_make_record("camera", camera_res="1080p"), _stop_all, "Camera mode, 1080p recording"),
    "scanner_5MP_view": (_make_view("scanner", scan_res="5MP"), None, "Scanner mode, 5MP live view"),
    "scanner_8MP_view": (_make_view("scanner", scan_res="8MP"), None, "Scanner mode, 8MP live view"),
    "scanner_10MP_view": (_make_view("scanner", scan_res="10MP"), None, "Scanner mode, 10MP live view"),
    "scanner_8MP_record": (_make_record("scanner", scan_res="8MP"), _stop_all, "Scanner mode, 8MP view + recording"),
}
_b_setup, _b_tear = _make_scan_burst("8MP")
SCENARIOS["scanner_8MP_scan_burst"] = (_b_setup, _b_tear, "Scanner mode, 8MP, one scan every ~10 s")


# ---- Runner ------------------------------------------------------------------------------

def summarize(name, desc, samples, secs):
    def vals(key):
        return [s[key] for s in samples if s.get(key) is not None]

    temps = vals("temp_c")
    cpu = vals("cpu_pct")
    mem = vals("mem_avail_mb")
    fps = [f for f in vals("fps") if f is not None]
    ma = vals("battery_ma")
    flags = sorted({s["throttled"] for s in samples if s.get("throttled") and s["throttled"] not in ("unknown", "0x0")})
    out = {
        "scenario": name,
        "description": desc,
        "seconds": secs,
        "temp_start_c": temps[0] if temps else None,
        "temp_avg_c": round(statistics.mean(temps), 1) if temps else None,
        "temp_max_c": max(temps) if temps else None,
        "temp_rise_c": round(temps[-1] - temps[0], 1) if len(temps) > 1 else None,
        "cpu_avg_pct": round(statistics.mean(cpu), 1) if cpu else None,
        "cpu_max_pct": max(cpu) if cpu else None,
        "mem_min_avail_mb": min(mem) if mem else None,
        "fps_avg": round(statistics.mean(fps), 1) if fps else None,
        "throttle_flags_seen": flags,
        "under_voltage_seen": any(s.get("under_voltage_now") for s in samples),
        "thermal_limit_triggered": any(s.get("thermal_limit_active") for s in samples),
        "current_avg_ma": round(statistics.mean(ma), 0) if ma else None,
        "battery_v_avg": round(statistics.mean(vals("battery_v")), 2) if vals("battery_v") else None,
    }
    if out["current_avg_ma"]:
        draw = abs(out["current_avg_ma"])
        out["est_runtime_h"] = round(config.BATTERY_CAPACITY_MAH / draw, 1) if draw > 20 else None
    else:
        out["est_runtime_h"] = None
    return out


def to_markdown(rows, started):
    head = ("| Scenario | Avg temp | Max temp | Rise | CPU avg | Free RAM min | FPS | mA avg | Est. hours | Notes |\n"
            "|---|---|---|---|---|---|---|---|---|---|\n")
    lines = []
    for r in rows:
        notes = []
        if r["thermal_limit_triggered"]:
            notes.append("thermal limit hit")
        if r["under_voltage_seen"]:
            notes.append("UNDER-VOLTAGE")
        if r["throttle_flags_seen"]:
            notes.append("throttle " + "/".join(r["throttle_flags_seen"]))
        f = lambda v, u="": "n/a" if v is None else f"{v}{u}"
        lines.append(
            f"| {r['scenario']} | {f(r['temp_avg_c'], ' C')} | {f(r['temp_max_c'], ' C')} | {f(r['temp_rise_c'], ' C')} "
            f"| {f(r['cpu_avg_pct'], '%')} | {f(r['mem_min_avail_mb'], ' MB')} | {f(r['fps_avg'])} "
            f"| {f(r['current_avg_ma'])} | {f(r['est_runtime_h'])} | {', '.join(notes) or 'ok'} |"
        )
    return f"# SmartScanner benchmark ({started})\n\n" + head + "\n".join(lines) + "\n"


def wait_cooldown(secs):
    if secs <= 0:
        return
    print(f"  cooling down {secs}s ...")
    time.sleep(secs)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--secs", type=int, default=120, help="measurement time per scenario (default 120)")
    ap.add_argument("--warmup", type=int, default=15, help="seconds ignored after switching (default 15)")
    ap.add_argument("--cooldown", type=int, default=45, help="pause between scenarios (default 45)")
    ap.add_argument("--only", default="", help="comma separated scenario names")
    ap.add_argument("--list", action="store_true", help="list scenarios and exit")
    args = ap.parse_args()

    if args.list:
        for k, (_, _, d) in SCENARIOS.items():
            print(f"{k:26s} {d}")
        return 0

    names = [n.strip() for n in args.only.split(",") if n.strip()] or list(SCENARIOS)
    unknown = [n for n in names if n not in SCENARIOS]
    if unknown:
        print("Unknown scenario(s): " + ", ".join(unknown))
        return 2
    if not camera_engine.PICAMERA2_AVAILABLE:
        print("picamera2 is not available: run this on the Raspberry Pi inside the project venv.")
        return 2

    started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    out_dir = os.path.expanduser("~/smartscanner-benchmark/" + datetime.now().strftime("%Y%m%d-%H%M%S"))
    os.makedirs(out_dir, exist_ok=True)

    health.start_battery_poller()
    eng = camera_engine.CameraEngine()
    v0, ma0 = read_power()
    print(f"Output: {out_dir}")
    print(f"Battery telemetry: {'available' if v0 is not None else 'NOT available (no PiSugar reading)'}")
    print(f"Scenarios: {', '.join(names)}  ({args.secs}s each + {args.warmup}s warm-up)\n")

    rows = []
    csv_path = os.path.join(out_dir, "samples.csv")
    with open(csv_path, "w", newline="") as fh:
        writer = None
        for idx, name in enumerate(names):
            setup, teardown, desc = SCENARIOS[name]
            print(f"[{idx + 1}/{len(names)}] {name}: {desc}")
            try:
                setup(eng)
            except Exception as exc:
                print(f"  setup failed: {exc}")
                rows.append({"scenario": name, "description": desc + " (FAILED: %s)" % exc, "seconds": 0,
                             "temp_start_c": None, "temp_avg_c": None, "temp_max_c": None, "temp_rise_c": None,
                             "cpu_avg_pct": None, "cpu_max_pct": None, "mem_min_avail_mb": None, "fps_avg": None,
                             "throttle_flags_seen": [], "under_voltage_seen": False,
                             "thermal_limit_triggered": False, "current_avg_ma": None, "battery_v_avg": None,
                             "est_runtime_h": None})
                continue
            time.sleep(args.warmup)
            samples = []
            t_end = time.time() + args.secs
            while time.time() < t_end:
                s = read_sample(eng)
                samples.append(s)
                row = dict(s, scenario=name)
                if writer is None:
                    writer = csv.DictWriter(fh, fieldnames=list(row.keys()))
                    writer.writeheader()
                writer.writerow(row)
                fh.flush()
                time.sleep(SAMPLE_SEC)
            if teardown:
                teardown(eng)
            r = summarize(name, desc, samples, args.secs)
            rows.append(r)
            print(f"  temp avg {r['temp_avg_c']} C (max {r['temp_max_c']}), cpu {r['cpu_avg_pct']}%, "
                  f"fps {r['fps_avg']}, free RAM min {r['mem_min_avail_mb']} MB, current {r['current_avg_ma']} mA")
            eng.stop_recording("scenario end")
            _sc_idle(eng)
            wait_cooldown(args.cooldown if idx < len(names) - 1 else 0)

    eng.shutdown()
    with open(os.path.join(out_dir, "summary.json"), "w") as fh:
        json.dump(rows, fh, indent=2)
    md = to_markdown(rows, started)
    with open(os.path.join(out_dir, "summary.md"), "w") as fh:
        fh.write(md)
    print("\n" + md)
    print(f"Saved to {out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
