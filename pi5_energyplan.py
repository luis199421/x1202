#!/usr/bin/env python3
"""
pi5_energyplan.py - One-click energy plans for the Raspberry Pi 5 + Active Cooler.

Install (packages, I2C, menu entry, panel icon):  sudo sh install.sh

GUI:   python3 pi5_energyplan.py
CLI:   python3 pi5_energyplan.py --list
       python3 pi5_energyplan.py --status
       sudo python3 pi5_energyplan.py --apply Cool
       python3 pi5_energyplan.py --install-launcher   (adds a menu entry)
       sudo python3 pi5_energyplan.py --uninstall-service (stop restoring at boot)
       sudo python3 pi5_energyplan.py --uninstall-guard   (remove the UPS battery guard)
       sudo python3 pi5_energyplan.py --autotest          (fastest stable speed + lowest voltage)
       python3 pi5_energyplan.py --autotest-status        (progress / results)
       sudo python3 pi5_energyplan.py --autotest-cancel
       python3 pi5_energyplan.py --install-tray           (battery % in the panel)
       sudo python3 pi5_energyplan.py --eeprom-setup      (Geekworm bootloader settings)
       sudo python3 pi5_energyplan.py --usb-5v-when-off on|off  (5 V outputs after shutdown)
       python3 pi5_energyplan.py --battery                (live battery in terminal)
       python3 pi5_energyplan.py --monitor                (full UPS + Pi report, live)
       sudo python3 pi5_energyplan.py --charge-full on    (charge to 100 % once)

UPS / battery (Geekworm X1200/X1201/X1202): open "UPS settings…" in the GUI to set
  * Stop charging at X %        (charge limit, resumes 5 % below)
  * Safe shutdown at Y %        (on battery only; cancelled if power returns)
  * Shutdown after a power outage of 15 s to 1 h, with a 1-5 minute warning
  * Charge to 100 % once (e.g. before a trip), then back to the limit
  * Battery saver below Z %     (switches to Underclock/Eco on battery, back when plugged in)
  These run in the background as pi5-battery-guard.service, even with the GUI closed.

What a plan changes
  * Right away:    CPU governor, CPU max frequency, fan trip temperatures
                   (the trip temperatures only if the kernel allows writing them).
  * After reboot:  full fan curve (temperatures + speeds) and arm_freq, written to a
                   managed block at the end of /boot/firmware/config.txt.
                   A backup is made the first time: config.txt.energyplan.bak
  * Every boot:    a systemd service (pi5-energyplan.service) re-applies the saved
                   plan's CPU governor and max frequency, which Linux resets on boot.
                   It is installed automatically the first time you save a plan.

Edit PLANS below to make your own plans.
"""

import argparse
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque

try:
    import tkinter as tk
    from tkinter import messagebox
except ImportError:  # GUI optional; CLI still works
    tk = None

# --------------------------------------------------------------------------- #
#  PLANS - edit freely
#  fan: 4 points of (start temp °C, hysteresis °C, speed 0-255), rising temps
# --------------------------------------------------------------------------- #
# Fan profiles: 4 points of (start temp °C, hysteresis °C, speed 0-255), rising temps
FAN_PROFILES = {
    "Silent":  [(60, 5, 75), (67, 5, 125), (73, 5, 175), (80, 5, 250)],
    "Quiet":   [(55, 5, 75), (62, 5, 125), (70, 5, 175), (78, 5, 250)],
    "Default": [(50, 5, 75), (60, 5, 125), (67.5, 5, 175), (75, 5, 250)],
    "Cool":    [(40, 3, 100), (50, 3, 150), (58, 3, 200), (65, 3, 255)],
    "Strong":  [(35, 3, 150), (45, 3, 200), (52, 3, 230), (60, 3, 255)],
    "Max":     [(30, 2, 200), (40, 2, 230), (50, 2, 255), (55, 2, 255)],
}


def fan_profile_info(name):
    c = FAN_PROFILES[name]
    return f"starts at {c[0][0]:g} °C, full speed at {c[-1][0]:g} °C"


def fan_profile_of(curve):
    curve = [tuple(x) for x in curve]
    return next((n for n, c in FAN_PROFILES.items() if c == curve), "Custom")


# --------------------------------------------------------------------------- #
#  Which Raspberry Pi is this? Plans, fan control, overclocks and the UPS adapt.
# --------------------------------------------------------------------------- #
def _first_line(*paths):
    for path in paths:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                v = f.read().replace("\x00", "").strip()
        except OSError:
            continue
        if v:
            return v
    return ""


def detect_board():
    """Model, normal top CPU speed, lowest speed, config.txt filter and what the
    board supports. Only the Pi 5 family has the fan connector, the X120x UPS (it
    fits only the Pi 5), the V3D GPU clock setting and the tryboot overclock test."""
    model = _first_line("/proc/device-tree/model", "/sys/firmware/devicetree/base/model")

    def khz(name):
        v = _first_line(f"/sys/devices/system/cpu/cpu0/cpufreq/{name}")
        return int(v) // 1000 if v.isdigit() else None
    fam, top, low = "other", None, None
    if any(m in model for m in ("Raspberry Pi 5", "Raspberry Pi 500", "Compute Module 5")):
        fam, top, low = "pi5", 2400, 1500
    elif any(m in model for m in ("Raspberry Pi 4", "Raspberry Pi 400", "Compute Module 4")):
        fast = "Raspberry Pi 400" in model or any(r in model for r in ("Rev 1.4", "Rev 1.5"))
        fam, top, low = "pi4", 1800 if fast else 1500, 600
    elif "Zero 2" in model:
        fam, top, low = "pi02", 1000, 600
    elif "Zero" in model:
        fam, top, low = "pi0", 1000, 700
    elif "Raspberry Pi 3" in model or "Compute Module 3" in model:
        plus = "Plus" in model and "Compute Module" not in model
        fam, top, low = "pi3", 1400 if plus else 1200, 600
    elif "Raspberry Pi 2" in model:
        fam, top, low = "pi2", 900, 600
    elif "Raspberry Pi" in model or "Compute Module" in model:
        fam, top, low = "pi1", 700, 700
    top = top or khz("cpuinfo_max_freq") or 1000
    low = low or khz("cpuinfo_min_freq") or min(600, top)
    pi5 = fam == "pi5"
    return {"model": model or "unknown (not a Raspberry Pi?)", "family": fam,
            "filter": None if fam == "other" else fam, "top": top, "low": low,
            "fan": pi5, "gpu": pi5, "ups": pi5, "autotest": pi5,
            # The Custom plan's core voltage offset (the CPU and GPU share this rail):
            # negative = undervolt. Pi 5: over_voltage_delta in µV, any mV. Other
            # models: over_voltage in 25 mV steps (-16 = -0.4 V); only the Pi 4 is
            # allowed above 0 (the others aren't overclocked here).
            "volt_key": "over_voltage_delta" if pi5 else None if fam == "other" else
            "over_voltage",
            "volt_mv": (-200, 50, 1) if pi5 else (-400, 150, 25) if fam == "pi4" else
            (-400, 0, 25),
            # highest CPU speed the Custom plan allows (no overclock on Pi 3 / Zero / older)
            "oc_top": 3000 if pi5 else 2000 if fam == "pi4" else top}


BOARD = detect_board()


def _mhz(x):
    return int(round(x / 100.0)) * 100


def _speed(m):
    if m < 1000:
        return f"{m} MHz"
    ghz = f"{m / 1000:.3f}".rstrip("0")      # 2400 → 2.4, 2650 → 2.65, 1755 → 1.755
    return (ghz + "0" if ghz.endswith(".") else ghz) + " GHz"


def make_plans(b):
    """The built-in plans for this board, from its normal top speed."""
    top, low = b["top"], b["low"]
    under = max(low, _mhz(top * 0.625))
    eco = max(low, _mhz(top * 0.75))
    maxcool = max(low, _mhz(top * 0.833))
    kept_cool = "kept cool" if b["fan"] else "efficient"
    plans = {
        "Underclock": {"desc": f"Coolest & quietest. Max {_speed(under)}.",
                       "governor": "powersave", "max_freq_mhz": under,
                       "fan": list(FAN_PROFILES["Silent"]), "color": "#78909c"},
        "Eco": {"desc": f"Quiet & low power. Max {_speed(eco)}.", "governor": "conservative",
                "max_freq_mhz": eco, "fan": list(FAN_PROFILES["Quiet"]), "color": "#26a69a"},
        "Balanced": {"desc": f"Raspberry Pi defaults. {_speed(top)}.", "governor": "ondemand",
                     "max_freq_mhz": top, "fan": list(FAN_PROFILES["Default"]),
                     "color": "#42a5f5"},
        "Cool": {"desc": f"Full {_speed(top)}, {kept_cool}.", "governor": "schedutil",
                 "max_freq_mhz": top, "fan": list(FAN_PROFILES["Cool"]), "color": "#29b6f6"},
        "Max Cool": {"desc": f"Coolest at speed. Max {_speed(maxcool)}.",
                     "governor": "conservative", "max_freq_mhz": maxcool,
                     "fan": list(FAN_PROFILES["Max"]), "color": "#ab47bc"},
        "Performance": {"desc": f"Full {_speed(top)}, always top speed.",
                        "governor": "performance", "max_freq_mhz": top,
                        "fan": list(FAN_PROFILES["Cool"]), "color": "#ff7043"},
    }
    # ---- Overclock: need a good power supply and cooling.
    if b["family"] == "pi5":
        # over_voltage_delta is extra CPU voltage in microvolts (50000 = +0.05 V).
        # v3d_freq is the 3D GPU clock (Pi 5 default 960 MHz). Only the 3D block is
        # raised, as the Raspberry Pi docs recommend: gpu_freq would also overclock the
        # core / ISP / video clocks, and gpu_freq=1000 at 3.0 GHz freezes some Pi 5s.
        plans["OC 2.6 GHz"] = {"desc": "Mild overclock + GPU 1.0 GHz, works on most Pi 5s.",
                               "governor": "ondemand", "max_freq_mhz": 2600,
                               "over_voltage_delta": 25000, "v3d_freq": 1000,
                               "fan": list(FAN_PROFILES["Strong"]), "color": "#ffca28",
                               "warn": True}
        plans["OC 2.8 GHz"] = {"desc": "Medium overclock, +0.05 V, GPU 1.05 GHz.",
                               "governor": "ondemand", "max_freq_mhz": 2800,
                               "over_voltage_delta": 50000, "v3d_freq": 1050,
                               "fan": list(FAN_PROFILES["Strong"]), "color": "#ffa000",
                               "warn": True}
        plans["OC 3.0 GHz"] = {"desc": "Max overclock + GPU 1.1 GHz. Not every chip is stable.",
                               "governor": "ondemand", "max_freq_mhz": 3000,
                               "over_voltage_delta": 50000, "v3d_freq": 1100,
                               "fan": list(FAN_PROFILES["Max"]), "color": "#e53935",
                               "warn": True}
    elif b["family"] == "pi4":
        # the usual Pi 4 / 400 overclocks: over_voltage in 0.025 V steps (6 = +0.15 V);
        # needs a heatsink and fan
        if top < 1800:
            plans["OC 1.8 GHz"] = {"desc": "Mild overclock, +0.05 V.", "governor": "ondemand",
                                   "max_freq_mhz": 1800, "over_voltage": 2,
                                   "fan": list(FAN_PROFILES["Strong"]), "color": "#ffca28",
                                   "warn": True}
        plans["OC 2.0 GHz"] = {"desc": "Overclock, +0.15 V. Needs a fan.",
                               "governor": "ondemand", "max_freq_mhz": 2000,
                               "over_voltage": 6, "fan": list(FAN_PROFILES["Strong"]),
                               "color": "#ffa000", "warn": True}
    # Pi 3, Zero, Zero 2 W and older: no overclock plans (they throttle without
    # cooling, and the small boards can't power much more)
    return plans


PLANS = make_plans(BOARD)

# Raise on every release. An older copy never replaces a newer installed one
# (copies without this line, like the first versions, count as version 0).
VERSION = "2.0.0"

CONFIG_PATHS = ["/boot/firmware/config.txt", "/boot/config.txt"]
BLOCK_START = "# >>> pi5-energyplan (managed by pi5_energyplan.py) >>>"
BLOCK_END = "# <<< pi5-energyplan <<<"
CONFLICT_RE = re.compile(
    r"^\s*(dtparam=fan_temp\d|arm_freq(_min)?\s*=|over_voltage(_delta)?\s*=|gpu_freq\s*=|"
    r"v3d_freq(_min)?\s*=)")
THERMAL_ZONE = "/sys/class/thermal/thermal_zone0"
CPU0 = "/sys/devices/system/cpu/cpu0/cpufreq"
# If a kernel lacks a governor, use the closest one that exists.
GOVERNOR_FALLBACK = {"powersave": ["conservative", "ondemand"],
                     "conservative": ["ondemand", "schedutil"],
                     "schedutil": ["ondemand"], "ondemand": ["schedutil"],
                     "performance": ["ondemand"]}
REFRESH_MS = 3000          # GUI update interval
UPS_I2C_ADDR = 0x36        # Geekworm X120x fuel gauge (MAX1704x type)
PLD_GPIO = 6               # X120x power-loss-detect pin: high = adapter OK
CHARGE_GPIO = 16           # X120x charge control: high = charging off, low = on
BATTERY_CFG = "/etc/pi5-energyplan/battery.json"
GUARD_STATUS = "/run/pi5-energyplan/battery-guard.json"
TOPUP_FILE = "/run/pi5-energyplan/charge-full-once"  # in /run: forgotten on reboot
GOV_RECORD = "/run/pi5-energyplan/governor.json"    # who last set the governor, this boot
NO_BOOT_SERVICE = "/etc/pi5-energyplan/no-boot-service"  # --uninstall-service was used
# Used at boot (and when the power comes back) while no plan is saved, instead of the
# kernel's boot-time "powersave"
DEFAULT_PLAN = "Performance"
TOPUP_MAX_H = 12           # give up on "charge to 100 % once" after this long
GUARD_SERVICE = "pi5-battery-guard.service"
GUARD_UNIT_PATH = "/etc/systemd/system/" + GUARD_SERVICE
RESUME_GAP = 5             # resume charging this many % below the max limit
VOLT_FLOOR = 3.30          # also shut down below this cell voltage (on battery)
BLIND_MINUTES = 5          # on battery with the fuel gauge silent this long: shut down
SERVICE_NAME = "pi5-energyplan.service"
SERVICE_PATH = "/etc/systemd/system/" + SERVICE_NAME
INSTALLED_SCRIPT = "/usr/local/bin/pi5_energyplan.py"

# ---- Sweet spot auto test ---------------------------------------------------
STATE_DIR = "/var/lib/pi5-energyplan"
AUTOTEST_STATE = STATE_DIR + "/autotest.json"
AUTOTEST_LOG = STATE_DIR + "/autotest.log"
CUSTOM_PLANS = "/etc/pi5-energyplan/custom.json"
SWEET_SPOT = "Sweet Spot"
SWEET_FAN = list(FAN_PROFILES["Strong"])
TEST_FAN = [(30, 2, 220), (40, 2, 255), (50, 2, 255), (55, 2, 255)]
BOOT_DELAY = 45  # seconds after boot before each test (time to cancel / settle)
# (MHz, over_voltage_delta µV), tried in order. For each speed the lowest
# voltage is tried first; if it fails, the next voltage for that speed is tried.
AUTOTEST_STEPS = [(2600, 0), (2600, 25000), (2800, 25000), (2800, 50000), (3000, 50000)]
# Then the undervolt part: at the fastest stable speed (or the normal 2.4 GHz if no
# overclock was stable), lower the voltage 25 mV per step until a step fails. The
# result is the lowest stable voltage plus a safety margin, so it stays stable with
# loads the stress test doesn't make.
UV_STEP = 25000          # µV
UV_LOWEST = -200000      # µV, the Custom plan's lowest too
UV_MARGIN = 15000        # µV added back to the lowest stable voltage


# "Custom": a plan you fill in yourself in the window (Custom → Edit…) or with
# --set-custom. Until then it's empty and can't be applied.
CUSTOM = "Custom"
CUSTOM_COLOR = "#8d6e63"
VOLT_KEY = BOARD["volt_key"]           # over_voltage_delta (Pi 5) / over_voltage (others)
VOLT_MV = BOARD["volt_mv"]             # lowest, highest, step (mV)


def volt_mv(v):
    """A VOLT_KEY value in mV (over_voltage_delta is µV, over_voltage 25 mV units)."""
    return v / 1000 if VOLT_KEY == "over_voltage_delta" else v * 25


def mv_volt(mv):
    """mV → the VOLT_KEY value."""
    return int(round(mv * 1000)) if VOLT_KEY == "over_voltage_delta" else int(mv // 25)


def fmt_volt(v):
    """+0.025 V, -0.05 V"""
    text = f"{volt_mv(v) / 1000:+.4f}".rstrip("0")
    return text + ("0" if text.endswith(".") else "") + " V"
V3D_DEFAULT = 960          # Pi 5 3D GPU clock, MHz
V3D_MIN_DEFAULT = 500      # and its lowest (v3d_freq_min), Raspberry Pi docs
# Any speed (MHz) can be typed in the Custom plan. Below the board's normal lowest
# speed (or 500 MHz for the GPU) the firmware's own minimum is lowered too
# (arm_freq_min / v3d_freq_min): not officially supported, but allowed.
SPEED_FLOOR = 100
CPU_RANGE = (SPEED_FLOOR, BOARD["oc_top"], 1)    # min, max, step (MHz)
GPU_RANGE = (SPEED_FLOOR, 1100, 1)               # Pi 5 3D GPU


def custom_empty():
    what = ", ".join(x for x, ok in (("CPU speed", True), ("GPU speed", BOARD["gpu"]),
                                      ("fan", BOARD["fan"])) if ok)
    return {"desc": f"Empty: click to choose {what} and governor.",
            "governor": "ondemand", "max_freq_mhz": BOARD["top"], "color": CUSTOM_COLOR,
            "fan": list(FAN_PROFILES["Default"]), "empty": True}


def load_custom_plans():
    """Add plans from custom.json to PLANS: the "Sweet Spot" from the auto test and
    the "Custom" plan (always last; empty until it's filled in)."""
    try:
        with open(CUSTOM_PLANS) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    for name, p in data.items():
        if isinstance(p, dict) and "max_freq_mhz" in p:
            p.setdefault("governor", "ondemand")
            p.setdefault("desc", "Custom plan")
            p.setdefault("color", "#66bb6a")
            p["fan"] = [tuple(x) for x in p.get("fan", SWEET_FAN)]
            PLANS[name] = p
    PLANS[CUSTOM] = PLANS.pop(CUSTOM, None) or custom_empty()   # keep it last


load_custom_plans()

# ---- Governor chosen per plan in the GUI --------------------------------------
GOV_FILE = "/etc/pi5-energyplan/governors.json"
GOV_INFO = {"powersave": "always slowest, least power",
            "conservative": "speeds up slowly, saves power",
            "ondemand": "jumps up fast when busy (Pi default)",
            "schedutil": "follows the load, efficient",
            "performance": "always full speed"}


def available_governors():
    avail = (read(CPU0 + "/scaling_available_governors") or "").split()
    return [g for g in GOV_INFO if g in avail] or list(GOV_INFO)


def load_governor_overrides():
    try:
        with open(GOV_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    for name, gov in data.items():
        if name in PLANS and gov in GOV_INFO:
            PLANS[name]["governor"] = gov


FAN_FILE = "/etc/pi5-energyplan/fans.json"


def load_fan_overrides():
    try:
        with open(FAN_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    for name, prof in data.items():
        if name in PLANS and prof in FAN_PROFILES:
            PLANS[name]["fan"] = list(FAN_PROFILES[prof])


def reload_plan_settings():
    """Reset plans to built-in (or custom.json) governor/fan, then apply the saved
    choices."""
    load_custom_plans()
    for p in PLANS.values():
        p.setdefault("_default_gov", p["governor"])
        p.setdefault("_default_fan", list(p["fan"]))
        p["governor"] = p["_default_gov"]
        p["fan"] = list(p["_default_fan"])
    load_governor_overrides()
    load_fan_overrides()


reload_plan_settings()


# --------------------------------------------------------------------------- #
#  Small helpers
# --------------------------------------------------------------------------- #
# Files are read and written as UTF-8, but bytes that aren't valid UTF-8 (a config.txt
# saved by another editor, or damaged by a power cut) are kept exactly as they are
# instead of stopping the program.
TEXT = {"encoding": "utf-8", "errors": "surrogateescape"}


def read(path, default=None):
    try:
        with open(path, **TEXT) as f:
            return f.read().strip()
    except OSError:
        return default


def write(path, value):
    with open(path, "w", **TEXT) as f:
        f.write(str(value))


def as_int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def find_plan(name):
    """Match plan names loosely: 'oc28', 'OC 2.8', 'maxcool' all work."""
    def norm(s):
        return re.sub(r"[^a-z0-9]", "", s.lower())
    key = norm(name)
    if not key:
        return None
    for plan in PLANS:
        if norm(plan) == key:
            return plan
    partial = [plan for plan in PLANS if norm(plan).startswith(key)]
    return partial[0] if len(partial) == 1 else None


def config_path():
    for p in CONFIG_PATHS:
        if os.path.exists(p):
            return p
    return CONFIG_PATHS[0]


# --------------------------------------------------------------------------- #
#  Reading status (no root needed)
# --------------------------------------------------------------------------- #
def fan_cooling_device():
    for d in glob.glob("/sys/class/thermal/cooling_device*"):
        if read(d + "/type") == "pwm-fan":
            return d
    return None


def fan_hwmon():
    for d in glob.glob("/sys/class/hwmon/hwmon*"):
        if read(d + "/name") == "pwmfan":
            return d
    return None


def throttle_bits():
    try:
        out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True,
                             text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"0x[0-9a-fA-F]+", out)
    return int(m.group(0), 16) if m else None


def gpu_clock_mhz():
    """Current 3D GPU (V3D) clock, from the firmware."""
    try:
        out = subprocess.run(["vcgencmd", "measure_clock", "v3d"], capture_output=True,
                             text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"=(\d+)", out)
    return round(int(m.group(1)) / 1e6) if m and int(m.group(1)) else None


def cpu_temp_c():
    t = as_int(read(THERMAL_ZONE + "/temp"))
    return t / 1000 if t is not None else None


def throttle_text():
    v = throttle_bits()
    if v is None:
        return None
    now = [label for bit, label in ((0x1, "under-voltage"), (0x2, "freq capped"),
                                    (0x4, "throttled"), (0x8, "soft temp limit")) if v & bit]
    if now:
        return "NOW: " + ", ".join(now)
    if v & 0xF0000:
        return "OK (issues earlier since boot)"
    return "OK"


def governor_source(current):
    """Who set the current governor since boot, for --status / the window."""
    try:
        with open(GOV_RECORD) as f:
            g = json.load(f)
    except (OSError, ValueError):
        return ("not set by Pi 5 Energy Plan since boot" +
                (": the kernel starts in powersave (is pi5-energyplan.service on?)"
                 if current == "powersave" else ""))
    if g.get("governor") != current:
        return "changed by something else"
    by = {"boot": "set at boot", "battery saver": "battery saver on",
          "power back": "restored when the power came back"}.get(g.get("by"), "")
    return g.get("plan", "?") + (f", {by}" if by else "")


def saved_plan():
    text = read(config_path(), "")
    m = re.search(re.escape(BLOCK_START) + r"\s*\n# plan: (.+)", text)
    return m.group(1).strip() if m else None


def get_status():
    t = as_int(read(THERMAL_ZONE + "/temp"))
    fd = fan_cooling_device()
    hw = fan_hwmon()
    return {
        "temp": t / 1000 if t is not None else None,
        "fan_level": read(fd + "/cur_state") if fd else None,
        "fan_max": read(fd + "/max_state") if fd else None,
        "fan_pwm": as_int(read(hw + "/pwm1")) if hw else None,
        "fan_rpm": read(hw + "/fan1_input") if hw else None,
        "freq": as_int(read(CPU0 + "/scaling_cur_freq")),
        "max_freq": as_int(read(CPU0 + "/scaling_max_freq")),
        "min_freq": as_int(read(CPU0 + "/scaling_min_freq")),
        "hw_min_freq": as_int(read(CPU0 + "/cpuinfo_min_freq")),
        "governor": read(CPU0 + "/scaling_governor"),
        "throttled": throttle_text(),
        "plan": saved_plan(),
    }


def fmt_fan(s):
    parts = []
    if s["fan_level"] is not None:
        parts.append(f"level {s['fan_level']}/{s['fan_max']}")
    if s["fan_pwm"] is not None:
        parts.append(f"{round(s['fan_pwm'] * 100 / 255)}%")
    if s["fan_rpm"]:
        parts.append(f"{s['fan_rpm']} rpm")
    return " · ".join(parts) if parts else "not found"


def fmt_freq(s):
    if s["freq"] is None:
        return "?"
    txt = f"{s['freq'] / 1e6:.2f} GHz"
    if s["max_freq"]:
        lowest = s.get("min_freq")
        raised = lowest and s.get("hw_min_freq") and lowest > s["hw_min_freq"]
        txt += f" (max {s['max_freq'] / 1e6:.1f}" + \
            (f", min {lowest / 1e6:.1f})" if raised else ")")
    return txt


# --------------------------------------------------------------------------- #
#  Battery: Geekworm X1200 / X1201 / X1202 UPS
#
#  Everything Geekworm's example scripts do (wiki "X120X Software", scripts from
#  github.com/suptronics/x120x 6bbfaa7) is done here, without their problems:
#   * GPIO: pld.py / merged.py open 'gpiochip4' with the gpiod v1 API, and the
#     -trixie.py versions hard-code 'gpiochip0' with the v2 API, so each one
#     only works on some kernels. Here GPIO 6 is read with `pinctrl` (no chip
#     name needed), with a gpiod v1/v2 fallback that finds the RP1 chip by name.
#   * bat.py shuts down on ONE reading under 3.2 V, even on mains. merged.py
#     shuts down below 20 % even while charging (a boot loop after an outage),
#     exits after one good check (Loop=False), and always shuts down after a
#     ~2 minute power cut (no setting). merged-trixie.py and
#     pld*.py have their shutdown commented out, and merged-trixie.py turns an
#     I2C error into "0 %" and hides crashes with `except: pass`.
#     Here: shutdown only on battery, after 3 readings in a row, with a warning
#     and cancelled when power returns; a power cut has its own timer (15 s to 1 h).
#   * qtx120x.py (Geekworm copy) re-runs `shutdown +5` every 30 s below 15 %, which
#     keeps pushing the shutdown back so it never happens. Its charge control
#     stops at a fixed 90 % with no gap, so it can switch on and off every 30 s,
#     and it makes a new GPIO device each time. Here the limit is yours, with
#     a 5 % gap, and the pin is checked to really pause / resume charging.
#   * If the fuel gauge stops answering, the scripts crash or read 0. Here GPIO 6
#     keeps working: the outage timer still runs, and on battery with no
#     reading for 5 minutes the Pi shuts down safely.
#   * Battery % isn't clamped (can read 103 %); "== 100" checks on a float.
#   * None of them can show time left: the board's fuel gauge has no current
#     sensor. Here the time is estimated from how fast the % changes.
# --------------------------------------------------------------------------- #
_pld_line = None


def read_pld():
    """Power-loss-detect pin. 1 = adapter OK, 0 = running on battery, None = unknown."""
    if shutil.which("pinctrl"):
        try:
            out = subprocess.run(["pinctrl", "get", str(PLD_GPIO)], capture_output=True,
                                 text=True, timeout=2).stdout
            m = re.search(r"\|\s*(hi|lo)\b", out)
            if m:
                return 1 if m.group(1) == "hi" else 0
        except (OSError, subprocess.SubprocessError):
            pass
    return _read_pld_gpiod()


def _read_pld_gpiod():
    global _pld_line
    try:
        import gpiod
    except ImportError:
        return None
    try:
        if _pld_line is None:
            for path in sorted(glob.glob("/dev/gpiochip*")):
                if hasattr(gpiod, "request_lines"):  # libgpiod v2
                    with gpiod.Chip(path) as chip:
                        if "rp1" not in chip.get_info().label:
                            continue
                    from gpiod.line import Direction
                    req = gpiod.request_lines(path, consumer="pi5-energyplan", config={
                        PLD_GPIO: gpiod.LineSettings(direction=Direction.INPUT)})
                    _pld_line = ("v2", req)
                else:  # libgpiod v1
                    chip = gpiod.Chip(path)
                    if "rp1" not in chip.label():
                        chip.close()
                        continue
                    line = chip.get_line(PLD_GPIO)
                    line.request(consumer="pi5-energyplan", type=gpiod.LINE_REQ_DIR_IN)
                    _pld_line = ("v1", line)
                break
        if _pld_line is None:
            return None
        kind, obj = _pld_line
        if kind == "v2":
            from gpiod.line import Value
            return 1 if obj.get_value(PLD_GPIO) == Value.ACTIVE else 0
        return obj.get_value()
    except Exception:  # noqa: BLE001
        _pld_line = None
        return None


def short_eta(b, g=None):
    """Time left on battery (to the safe shutdown when the guard is on) or to full /
    to the charge limit, short enough for the panel icon: "2h10", "45m", or ""."""
    if not b.get("ok") or b.get("rate") is None:
        return ""
    soc, rate, d = b["soc"], b["rate"], Battery.DEADBAND
    guard = g if g and g.get("enabled") else None
    if b["on_battery"] and rate < -d:
        h = max(0.0, soc - (guard["min"] if guard else 0)) / -rate
    elif b.get("charging") and rate > d:
        target = guard["max"] if guard and guard.get("max", 100) < 100 else 100
        h = max(0.0, target - soc) / rate
    else:
        return ""
    if h > 48:
        return ">2d"
    mins = max(1, round(h * 60))
    return f"{mins}m" if mins < 60 else f"{mins // 60}h{mins % 60:02d}"


def fmt_hours(h):
    if h > 48:
        return "more than 48 h"
    mins = max(1, round(h * 60))
    return f"{mins} min" if mins < 60 else f"{mins // 60} h {mins % 60:02d} min"


# A Li-ion cell's voltage at rest for each charge level (typical 18650 curve). The
# fuel gauge's % should roughly agree; the X120x LEDs also go by the voltage.
VOLT_SOC = [(3.30, 0), (3.50, 5), (3.60, 10), (3.65, 20), (3.70, 30), (3.75, 40),
            (3.80, 50), (3.85, 60), (3.92, 70), (4.00, 80), (4.10, 90), (4.20, 100)]
GAUGE_DOUBT = 40       # % apart from the voltage estimate: the gauge is off
GAUGE_DOUBT_S = 120    # ... for this long, while not charging
LOW_SOC_MAX_V = 3.80   # a cell really at the shutdown % is below this, even resting


def soc_from_volt(volt):
    """Rough charge % from the cell voltage at rest."""
    if volt <= VOLT_SOC[0][0]:
        return 0.0
    for (v0, s0), (v1, s1) in zip(VOLT_SOC, VOLT_SOC[1:]):
        if volt <= v1:
            return s0 + (s1 - s0) * (volt - v0) / (v1 - v0)
    return 100.0


class Battery:
    """Reads the X120x fuel gauge and estimates time left / time to full."""
    WINDOW = 300      # seconds of history used for the rate estimate
    MIN_SPAN = 90     # need this much history before showing a time
    DEADBAND = 0.3    # %/h treated as "not changing"
    JUMP = 2.0        # % between two readings a few seconds apart: a re-estimate

    def __init__(self):
        self.bus = None
        self.err = None
        self.hist = deque()
        self.last_ac = "unset"
        self.has_crate = False
        self.doubt_since = None

    def quick_start(self):
        """Ask the MAX17048 to estimate the charge again from the cell voltage right
        now (QuickStart, MODE register). It forgets its drifted estimate."""
        if not self._connect():
            raise RuntimeError(self.err)
        w = 0x4000
        self.bus.write_word_data(UPS_I2C_ADDR, 0x06, ((w & 0xFF) << 8) | (w >> 8))
        time.sleep(1.5)                  # the chip needs about a second
        self.hist.clear()
        self.doubt_since = None

    def _word(self, reg):
        w = self.bus.read_word_data(UPS_I2C_ADDR, reg)
        return ((w & 0xFF) << 8) | (w >> 8)  # chip sends MSB first

    def _connect(self):
        if self.bus:
            return True
        if not os.path.exists("/dev/i2c-1"):
            self.err = "I2C is off: sudo raspi-config nonint do_i2c 0, then reboot"
            return False
        mod = None
        for name in ("smbus2", "smbus"):
            try:
                mod = __import__(name)
                break
            except ImportError:
                pass
        if mod is None:
            self.err = "Missing I2C library: sudo apt install python3-smbus"
            return False
        try:
            self.bus = mod.SMBus(1)
        except OSError as e:
            self.err = f"Can't open I2C: {e}"
            return False
        try:  # MAX17048/49 report their own charge rate (CRATE register)
            self.has_crate = (self._word(0x08) & 0xFFF0) == 0x0010
        except OSError:
            self.has_crate = False
        return True

    def read(self):
        if not self._connect():
            return {"ok": False, "error": self.err}
        try:
            volt = self._word(0x02) * 1.25 / 16 / 1000
            soc_raw = self._word(0x04) / 256
            crate = None
            if self.has_crate:
                c = self._word(0x16)
                crate = (c - 65536 if c & 0x8000 else c) * 0.208  # %/h
                if abs(crate) > 200:
                    crate = None
        except OSError:
            try:
                self.bus.close()
            except Exception:  # noqa: BLE001
                pass
            self.bus = None
            return {"ok": False, "error": "UPS not answering on I2C 0x36 (is the X1202 seated?)"}

        ac = read_pld()
        now = time.monotonic()
        if ac != self.last_ac:  # plugged / unplugged: old trend no longer valid
            self.hist.clear()
            self.last_ac = ac
        if self.hist and abs(soc_raw - self.hist[-1][1]) > self.JUMP:
            self.hist.clear()   # the gauge was re-estimated: the old trend means nothing
        self.hist.append((now, soc_raw))
        while self.hist and now - self.hist[0][0] > self.WINDOW:
            self.hist.popleft()

        rate = self._slope()
        if rate is None and crate is not None and abs(crate) > self.DEADBAND:
            rate = crate
        soc = min(max(soc_raw, 0.0), 100.0)
        info = {"ok": True, "soc": soc, "volt": volt, "ac": ac, "rate": rate}
        info.update(self._describe(soc, ac, rate))
        g = read_guard_status()
        # Does the gauge's % fit the cell voltage? Only judged while the cell isn't
        # being charged (charging lifts the voltage): on battery, or charging paused.
        est = soc_from_volt(volt)
        resting = ac == 0 or (g and g.get("charging_allowed") is False)
        if resting and abs(soc - est) >= GAUGE_DOUBT:
            self.doubt_since = self.doubt_since or now
        elif not resting or abs(soc - est) < GAUGE_DOUBT / 2:
            self.doubt_since = None
        info["volt_soc"] = est
        info["gauge_doubt"] = bool(self.doubt_since and now - self.doubt_since >=
                                   GAUGE_DOUBT_S)
        self._apply_guard(info, g)
        return info

    @staticmethod
    def _apply_guard(info, g):
        """Adjust the text when the battery guard is limiting charge or shutting down."""
        if g and g.get("saver_active"):
            info["state"] += f" · saver on ({g['saver_active']})"
        if not g or not g.get("enabled"):
            return
        soc, rate = info["soc"], info["rate"]
        if g.get("shutdown_pending"):
            info["eta"] = f"Shutting down: {g.get('shutdown_reason', 'battery guard')}"
        elif info["on_battery"] and rate is not None and rate < -Battery.DEADBAND:
            left = max(0.0, soc - g["min"]) / -rate
            info["eta"] = f"≈ {fmt_hours(left)} until safe shutdown at {g['min']}%"
        elif not info["on_battery"] and g.get("charging_allowed") is False \
                and g.get("charge_check") != "unsupported":
            info["state"], info["charging"] = f"Charge limit {g['max']}% reached", False
            info["eta"] = f"Charging paused (resumes below {g['max'] - RESUME_GAP}%)"
            if rate is not None and rate > Battery.DEADBAND:
                info["eta"] += " · the % can creep up a little after a pause: that's the " \
                               "gauge catching up, not charging"
        elif info["charging"] and rate:
            info["eta"] = f"{g['max']}% limit in ≈ {fmt_hours(max(0.0, g['max'] - soc) / rate)}"

    def _slope(self):
        """Least-squares slope of battery % over the history window, in %/hour."""
        n = len(self.hist)
        if n < 20 or self.hist[-1][0] - self.hist[0][0] < self.MIN_SPAN:
            return None
        t0 = self.hist[0][0]
        xs = [t - t0 for t, _ in self.hist]
        ys = [s for _, s in self.hist]
        mx, my = sum(xs) / n, sum(ys) / n
        den = sum((x - mx) ** 2 for x in xs)
        if not den:
            return None
        return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den * 3600

    def _describe(self, soc, ac, rate):
        d = self.DEADBAND
        on_battery = ac == 0 or (ac is None and rate is not None and rate < -d)
        charging = False
        if on_battery:
            state = "On battery"
            eta = (f"≈ {fmt_hours(soc / -rate)} left" if rate is not None and rate < -d
                   else "Time left: estimating…")
        elif soc >= 99.5:
            state, eta = "Full", ""
        elif rate is None:
            state, eta = "Plugged in", "Estimating…"
        elif rate > d:
            state, charging = "Charging", True
            eta = f"Full in ≈ {fmt_hours((100 - soc) / rate)}"
        elif rate < -d:
            state = "Plugged in but draining"
            eta = f"Adapter too weak? ≈ {fmt_hours(soc / -rate)} left"
        else:
            state, eta = "Plugged in (not charging)", ""
        return {"state": state, "eta": eta, "charging": charging, "on_battery": on_battery}


def ups_status():
    """(found, why): is an X120x UPS here? It fits only the Raspberry Pi 5; its fuel
    gauge must answer on I2C."""
    if not BOARD["ups"]:
        return False, "no X120x UPS: it fits only the Raspberry Pi 5"
    b = Battery().read()
    return (True, "") if b["ok"] else (False, b["error"])


def battery_line(b):
    if not b["ok"]:
        return b["error"]
    line = f"{b['soc']:.1f}% · {b['state']} · {b['volt']:.2f} V"
    return line + (f" · {b['eta']}" if b["eta"] else "")


def battery_color(soc):
    return "#66bb6a" if soc >= 50 else "#ffa726" if soc >= 20 else "#ef5350"


def watch_battery():
    bat = Battery()
    try:
        while True:
            print(time.strftime("%H:%M:%S  ") + battery_line(bat.read()), flush=True)
            time.sleep(REFRESH_MS / 1000)
    except KeyboardInterrupt:
        pass


def gauge_reset():
    """--gauge-reset: the fuel gauge estimates the % again from the cell voltage."""
    bat = Battery()
    b = bat.read()
    if not b["ok"]:
        raise RuntimeError(b["error"])
    g = read_guard_status()
    charging = b["ac"] == 1 and not (g and g.get("charging_allowed") is False)
    bat.quick_start()
    a = bat.read()
    if not a["ok"]:
        raise RuntimeError(a["error"])
    text = (f"Fuel gauge re-estimated: {b['soc']:.0f}% → {a['soc']:.0f}% "
            f"(cell {a['volt']:.2f} V ≈ {soc_from_volt(a['volt']):.0f}% by the voltage).")
    if charging:
        text += (" It was charging, which lifts the voltage, so the new % may be a bit "
                 "high: it corrects itself as the battery is used.")
    return text


def battery_health(volt):
    """Same voltage levels as Geekworm/Suptronics merged.py."""
    if volt >= 3.87:
        return "Full"
    if volt >= 3.7:
        return "High"
    if volt >= 3.55:
        return "Medium"
    if volt >= 3.4:
        return "Low"
    return "Critical"


def read_pmic():
    """Pi 5 power readings (like qtx120x.py): input voltage and total Pi watts."""
    try:
        out = subprocess.run(["vcgencmd", "pmic_read_adc"], capture_output=True,
                             text=True, timeout=2).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    vals = {(n, u): float(v) for n, u, v in
            re.findall(r"(\w+)_([AV])\s+\w+\(\d+\)=([\d.]+)", out)}
    watts = sum(a * vals[(n, "V")] for (n, u), a in vals.items()
                if u == "A" and (n, "V") in vals)
    return {"ext5v": vals.get(("EXT5V", "V")), "watts": watts or None,
            "core_v": vals.get(("VDD_CORE", "V")), "core_a": vals.get(("VDD_CORE", "A"))}


# --------------------------------------------------------------------------- #
#  Battery guard (root service): charge limit + safe shutdown
#  Settings come from the GUI's "UPS settings" window, saved in BATTERY_CFG.
# --------------------------------------------------------------------------- #
DEFAULT_BATTERY_CFG = {"enabled": False, "max": 80, "min": 20,
                       "outage_minutes": 0, "warn_minutes": 1,
                       "saver_enabled": False, "saver_below": 50, "saver_plan": "Underclock",
                       "usb_5v_when_off": False, "gauge_recal": "boot"}
# Re-estimating the fuel gauge's % from the cell voltage (MAX17048 QuickStart), only
# with the battery at rest: plugged in and not charging (charging paused by the limit,
# or the charger done). Charging lifts the voltage, and on battery the Pi's load pulls
# it down, so both would give a wrong %. "off" = only when the % is far off, "boot" =
# also once after every boot, "5min" = also every 5 minutes when the gap between the %
# and the voltage changed by 5 points or more since the last re-estimate (the chip's
# own voltage curve differs a little from ours, so the gap itself isn't compared).
GAUGE_RECAL_CHOICES = [("off", "Only when it's far off"), ("boot", "At every boot"),
                       ("5min", "Every 5 minutes")]
GAUGE_RECAL_DRIFT = 5            # points from the voltage before a 5-minute re-estimate
GAUGE_SETTLE_S = 300             # s at rest first: the voltage settles slowly
SAVER_PLANS = [("Underclock", "Underclock · 1.5 GHz · powersave"),
               ("Eco", "Eco · 1.8 GHz · conservative")]
# 0.25 = 15 s: "shut down when the power goes", with a short debounce for glitches
OUTAGE_CHOICES = [(0, "Never"), (0.25, "15 seconds"), (1, "1 minute"),
                  (5, "5 minutes"), (15, "15 minutes"), (30, "30 minutes"), (60, "1 hour")]
WARN_CHOICES = [(1, "1 minute"), (2, "2 minutes"), (5, "5 minutes")]


def load_battery_cfg():
    cfg = dict(DEFAULT_BATTERY_CFG)
    try:
        with open(BATTERY_CFG) as f:
            cfg.update({k: v for k, v in json.load(f).items() if k in cfg})
    except (OSError, ValueError):
        pass
    return cfg


def validate_battery_cfg(cfg):
    c = dict(DEFAULT_BATTERY_CFG)
    c.update(cfg)
    c["enabled"] = bool(c["enabled"])
    c["max"] = int(min(100, max(50, c["max"])))
    c["min"] = int(min(50, max(5, c["min"])))
    if c["max"] - c["min"] < 20:
        raise ValueError("Keep at least 20 % between the low and high limits")
    if c["outage_minutes"] not in [m for m, _ in OUTAGE_CHOICES]:
        raise ValueError("Unknown outage time")
    if c["warn_minutes"] not in [m for m, _ in WARN_CHOICES]:
        raise ValueError("Unknown warning time")
    c["saver_enabled"] = bool(c["saver_enabled"])
    c["saver_below"] = int(min(100, max(15, c["saver_below"])))
    if c["saver_plan"] not in [p for p, _ in SAVER_PLANS]:
        raise ValueError("Unknown battery saver plan")
    c["usb_5v_when_off"] = bool(c["usb_5v_when_off"])
    if c["gauge_recal"] not in [k for k, _ in GAUGE_RECAL_CHOICES]:
        raise ValueError("gauge_recal: off, boot or 5min")
    return c


def set_plan_fan(name, profile):
    """Save the fan profile for one plan; apply it now if that plan is active."""
    plan = find_plan(name)
    if not plan:
        raise ValueError(f"Unknown plan '{name}'")
    if not BOARD["fan"]:
        raise ValueError("This Raspberry Pi has no fan control (only the Pi 5 has the fan "
                         "connector)")
    if profile not in FAN_PROFILES:
        raise ValueError(f"Unknown fan profile '{profile}'. Options: {', '.join(FAN_PROFILES)}")
    try:
        with open(FAN_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    data[plan] = profile
    write_json_atomic(FAN_FILE, data)
    PLANS[plan]["fan"] = list(FAN_PROFILES[profile])
    msg = f"{plan} will use the {profile} fan profile"
    if find_plan(saved_plan() or "") == plan:
        live = set_trip_points(PLANS[plan]["fan"])
        write_config(plan)
        msg += (" (temperatures applied now, " if live else " (") + "fan speeds after reboot)"
    subprocess.run(["systemctl", "try-restart", GUARD_SERVICE], capture_output=True)
    sync_installed_copy()
    return msg


def sync_installed_copy():
    """Keep the system copy used by the boot service and battery guard up to date."""
    return os.path.exists(INSTALLED_SCRIPT) and install_copy()


def version_of(path):
    """(2, 0, 0) from a copy's VERSION line; (0,) for copies without one."""
    m = re.search(r'^VERSION = "([\d.]+)"', read(path, "") or "", re.M)
    return tuple(int(x) for x in m.group(1).split(".")) if m else (0,)


def installed_is_newer():
    me = os.path.abspath(__file__)
    return me != INSTALLED_SCRIPT and os.path.exists(INSTALLED_SCRIPT) and \
        version_of(INSTALLED_SCRIPT) > version_of(me)


def install_copy():
    """Copy this file to INSTALLED_SCRIPT, the copy the services run. Never replaces
    a newer version with an older one. Returns True when it copied."""
    me = os.path.abspath(__file__)
    if me == INSTALLED_SCRIPT or file_sha(me) == file_sha(INSTALLED_SCRIPT) or \
            installed_is_newer():
        return False
    shutil.copy2(me, INSTALLED_SCRIPT)
    os.chmod(INSTALLED_SCRIPT, 0o755)
    return True


def file_sha(path):
    import hashlib
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def custom_desc(cpu, volt, gpu, cpu_min=None, gpu_min=0):
    text = f"Yours: CPU {_speed(cpu)}"
    if volt:
        text += " " + fmt_volt(volt)
    if cpu_min and cpu_min != min(BOARD["low"], cpu):
        text += f" (min {_speed(cpu_min)})"
    if BOARD["gpu"]:
        text += f", GPU {gpu} MHz" + (" (default)" if gpu == V3D_DEFAULT else "")
        if gpu_min:
            text += f" (min {gpu_min})"
    return text + "."


def validate_custom(c):
    if not isinstance(c, dict):
        raise ValueError("expected settings like {\"max_freq_mhz\": 2600, ...}")

    def num(key, default, lo, hi, step, what):
        try:
            v = int(c.get(key, default))
        except (TypeError, ValueError):
            raise ValueError(f"{what}: not a number") from None
        if not lo <= v <= hi or (v - lo) % step:
            raise ValueError(f"{what}: {lo}-{hi} MHz" +
                             (f" in steps of {step}" if step > 1 else ""))
        return v
    cpu = num("max_freq_mhz", BOARD["top"], *CPU_RANGE, "CPU speed")
    cpu_min = num("min_freq_mhz", min(BOARD["low"], cpu), *CPU_RANGE, "CPU min speed")
    if cpu_min > cpu:
        raise ValueError(f"CPU min speed: at most the max speed ({cpu} MHz)")
    if BOARD["gpu"]:
        gpu = num("v3d_freq", V3D_DEFAULT, *GPU_RANGE, "GPU speed")
        gpu_min = 0                                  # 0 = the firmware's own minimum
        if c.get("v3d_freq_min"):
            gpu_min = num("v3d_freq_min", 0, *GPU_RANGE, "GPU min speed")
            if gpu_min > gpu:
                raise ValueError(f"GPU min speed: at most the GPU speed ({gpu} MHz)")
    elif c.get("v3d_freq", V3D_DEFAULT) != V3D_DEFAULT or c.get("v3d_freq_min"):
        raise ValueError("GPU speed: only the Raspberry Pi 5 has this setting")
    else:
        gpu, gpu_min = V3D_DEFAULT, 0
    other = {"over_voltage_delta", "over_voltage"} - {VOLT_KEY}
    if any(c.get(k) for k in other):
        raise ValueError(f"Core voltage: on this Raspberry Pi use {VOLT_KEY or 'nothing'}")
    volt = 0
    if VOLT_KEY:
        try:
            volt = int(c.get(VOLT_KEY, 0))
        except (TypeError, ValueError):
            raise ValueError("Core voltage: not a number") from None
        lo, hi, step = VOLT_MV
        if not lo <= volt_mv(volt) <= hi:
            raise ValueError(f"Core voltage: {lo:+d} to {hi:+d} mV ({VOLT_KEY} "
                             f"{mv_volt(lo)} to {mv_volt(hi)})")
    fan = c.get("fan_profile", "Default")
    if fan not in FAN_PROFILES:
        raise ValueError(f"Fan profile: one of {', '.join(FAN_PROFILES)}")
    gov = c.get("governor", "ondemand")
    if gov not in GOV_INFO:
        raise ValueError(f"Governor: one of {', '.join(GOV_INFO)}")
    return {"max_freq_mhz": cpu, "min_freq_mhz": cpu_min, "v3d_freq": gpu,
            "v3d_freq_min": gpu_min, "volt": volt, "fan_profile": fan, "governor": gov}


def set_custom(c, reapply=True):
    """Save the Custom plan (root). If it's the plan in use, apply it again."""
    c = validate_custom(c)
    cpu, gpu, volt = c["max_freq_mhz"], c["v3d_freq"], c["volt"]
    cpu_min, gpu_min = c["min_freq_mhz"], c["v3d_freq_min"]
    low = min(BOARD["low"], cpu)        # the normal lowest speed, or the max if below it
    plan = {"desc": custom_desc(cpu, volt, gpu, cpu_min, gpu_min), "governor": c["governor"],
            "max_freq_mhz": cpu, "fan": FAN_PROFILES[c["fan_profile"]],
            "color": CUSTOM_COLOR,
            "warn": cpu > BOARD["top"] or volt > 0 or gpu > V3D_DEFAULT}
    if volt:
        plan[VOLT_KEY] = volt
    if volt < 0:
        plan["undervolt"] = True
    if gpu != V3D_DEFAULT:          # the default writes no line at all
        plan["v3d_freq"] = gpu
    if cpu_min != low:              # the normal lowest speed is what the kernel does anyway
        plan["min_freq_mhz"] = cpu_min
    if min(cpu_min, cpu) < BOARD["low"]:   # below the firmware's lowest: lower that too
        plan["arm_freq_min"] = min(cpu_min, cpu)
    if not gpu_min and gpu < V3D_MIN_DEFAULT:
        gpu_min = gpu                   # a GPU speed below the firmware's own minimum
    if gpu_min:
        plan["v3d_freq_min"] = gpu_min
    try:
        with open(CUSTOM_PLANS) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    data[CUSTOM] = plan
    write_json_atomic(CUSTOM_PLANS, data)
    for path in (GOV_FILE, FAN_FILE):   # the editor's choice wins over the row pickers
        try:
            with open(path) as f:
                over = json.load(f)
        except (OSError, ValueError):
            continue
        if over.pop(CUSTOM, None) is not None:
            write_json_atomic(path, over)
    reload_plan_settings()
    msgs = [f"Custom plan saved: CPU {cpu} MHz"
            + (" " + fmt_volt(volt) if volt else "")
            + (f" (min {cpu_min} MHz)" if cpu_min != low else "")
            + (f", GPU {gpu} MHz" if BOARD["gpu"] else "")
            + (f" (min {gpu_min} MHz)" if gpu_min else "")
            + (f", {c['fan_profile']} fan" if BOARD["fan"] else "")
            + f", {c['governor']} governor"]
    if reapply and find_plan(saved_plan() or "") == CUSTOM:
        if saver_active():
            msgs += save_plan_config(CUSTOM)
            msgs.append("The battery saver is on, so the rest applies when the power is "
                        "back")
        else:
            msgs += apply_plan(CUSTOM)
    subprocess.run(["systemctl", "try-restart", GUARD_SERVICE], capture_output=True)
    sync_installed_copy()
    return msgs


def set_plan_governor(name, gov):
    """Save the governor for one plan; apply it now if that plan is active."""
    plan = find_plan(name)
    if not plan:
        raise ValueError(f"Unknown plan '{name}'")
    if gov not in GOV_INFO:
        raise ValueError(f"Unknown governor '{gov}'. Options: {', '.join(GOV_INFO)}")
    try:
        with open(GOV_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    data[plan] = gov
    write_json_atomic(GOV_FILE, data)
    PLANS[plan]["governor"] = gov
    msg = f"{plan} will use the {gov} governor"
    if find_plan(saved_plan() or "") == plan:
        if saver_active():
            msg += " (battery saver is on: it applies when the power is back)"
        else:
            apply_live(plan)
            msg += " (applied now)"
    # the battery guard keeps plans in memory: restart it so the saver uses this too
    subprocess.run(["systemctl", "try-restart", GUARD_SERVICE], capture_output=True)
    sync_installed_copy()
    return msg


def write_json_atomic(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=1)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def saver_active():
    """Name of the battery saver plan while the guard has it on, else None."""
    g = read_guard_status()
    return g.get("saver_active") if g else None


def read_guard_status():
    """Latest status from the running guard, or None if it isn't running."""
    try:
        with open(GUARD_STATUS) as f:
            g = json.load(f)
    except (OSError, ValueError):
        return None
    return g if time.time() - g.get("updated", 0) < 30 else None


CHARGE_PIN_FILE = "/etc/pi5-energyplan/charge_pin_v3.json"
# What older versions learned, forgotten on update: v1 had a charging bug, and v2
# could mistake the fuel gauge catching up after a pause for "pause not working".
OLD_CHARGE_PIN_FILES = ("/etc/pi5-energyplan/charge_pin.json",
                        "/etc/pi5-energyplan/charge_pin_v2.json")
VOLT_MAX = 4.25  # a full 18650 sits at ~4.2 V; the X1202 charger stops at 4.23 V


class ChargeCheck:
    """Controls the X120x charge pin and checks it really works.

    Rule #1: when the battery should charge, it must charge. "Charging on" uses
    the Pi's own default pin state (input, pull-down), the same state the board
    charges with when no script is running (and what Geekworm's script uses).

    * PAUSED check (on mains, below 98 %): the battery must not keep charging. Only
      when the % rises 1 % AND the cell voltage rises too, the "off" level isn't
      working: try the opposite level once, then give up (pin released, board
      charges normally). The % alone isn't enough: the fuel gauge estimates it from
      the voltage with a lag, so it often creeps up 1-2 % after charging has
      stopped, while the voltage falls (no current flows into the cells).
    * ON check (on mains, below 95 %): if the % stays flat for 20 min, try the
      other pin state for 20 min as a PROBE. If that charges, use it from now
      on; if not, go back. A probe is never saved unless it made the battery
      charge, so a weak adapter can't leave charging switched off.
    Nothing is "verified" at 98 % or more, where the % can't rise anyway."""
    WINDOW = 20 * 60
    PAUSE_RISE, ON_RISE = 1.0, 0.5
    PAUSE_VRISE = 0.015   # V above the lowest reading since the pause = really charging

    def __init__(self, log=print):
        self.log = log
        try:
            with open(CHARGE_PIN_FILE) as f:
                d = json.load(f)
        except (OSError, ValueError):
            d = {}
        self.off_level = d.get("off_level", "high")  # Geekworm: high = charging off
        self.status = d.get("status", "unknown")       # unknown / ok / unsupported
        self.tried_flip = d.get("tried_flip", False)
        self.note = d.get("note", "")
        self.warn = ""          # shown in the GUI (e.g. adapter too weak)
        self.probe = None       # start time while testing the other "on" state
        self.no_probe_until = 0  # after a failed probe, wait before trying again
        self.base = None

    def save(self):
        write_json_atomic(CHARGE_PIN_FILE, {"off_level": self.off_level,
                                            "status": self.status,
                                            "tried_flip": self.tried_flip,
                                            "note": self.note})

    def _on_args(self, off_level):
        # "on" = the level opposite to "off". For the normal board that is low,
        # done the gentle way: input with pull-down = Pi default = board charges.
        return ["ip", "pd"] if off_level == "high" else ["op", "dh"]

    def pin_args(self, enabled):
        if self.status == "unsupported":
            return ["ip", "pd"]
        if enabled:
            lvl = self.off_level
            if self.probe is not None:
                lvl = "low" if lvl == "high" else "high"
            return self._on_args(lvl)
        return ["op", "dh"] if self.off_level == "high" else ["op", "dl"]

    def observe(self, charging, ac, soc, now, volt=None):
        """Feed one reading. Returns True when the pin must be set again."""
        if ac != 1 or charging is None or self.status == "unsupported":
            self.base = None
            if self.probe is not None:          # left mains during a probe: undo it
                self.probe = None
                return True
            return False
        mode = "on" if charging else "paused"
        if mode == "paused" and self.probe is not None:
            self.probe = None
        top = 98 if mode == "paused" else 95
        if soc >= top:
            self.base = None
            return False
        if not self.base or self.base["mode"] != mode:
            self.base = {"mode": mode, "t0": now, "s0": soc, "smin": soc, "vmin": volt}
            return False
        b = self.base
        b["smin"] = min(b["smin"], soc)
        if volt is not None:
            b["vmin"] = volt if b["vmin"] is None else min(b["vmin"], volt)
        if mode == "paused":
            return self._paused(b, soc, now, volt)
        return self._on(b, soc, now)

    def _paused(self, b, soc, now, volt=None):
        volt_up = volt is None or b["vmin"] is None or volt - b["vmin"] >= self.PAUSE_VRISE
        if soc - b["smin"] >= self.PAUSE_RISE and volt_up:
            self.base = None
            self.log(f"Charge pause not working: battery rose {b['smin']:.1f}% → {soc:.1f}%"
                     + (f", {b['vmin']:.3f} → {volt:.3f} V" if volt is not None and
                        b["vmin"] is not None else ""))
            if not self.tried_flip:
                self.off_level = "low" if self.off_level == "high" else "high"
                self.tried_flip, self.status = True, "unknown"
                self.note = "Trying the opposite pin setting to pause charging"
            else:
                self.status = "unsupported"
                self.note = ("This board can't pause charging, so the max limit has no "
                             "effect. Charging is left to the board.")
            self.log(self.note)
            self.save()
            return True
        if now - b["t0"] >= self.WINDOW and self.status != "ok":
            self.status, self.note = "ok", "Verified: charging pauses at your limit"
            self.log("Charge pause verified")
            self.save()
            self.base = None
        return False

    def _on(self, b, soc, now):
        if soc - b["s0"] >= self.ON_RISE:                  # it charges
            if self.probe is not None:                     # ...thanks to the probe
                self.off_level = "low" if self.off_level == "high" else "high"
                self.probe, self.status = None, "unknown"
                self.note = "Charging needed the opposite pin setting; using it now"
                self.log(self.note)
                self.save()
            self.warn, self.base, self.no_probe_until = "", None, 0
            return False
        if soc < b["s0"] - 0.5:                            # draining on mains
            self.warn = ("Plugged in but the battery is draining: the adapter can't "
                         "power the Pi and charge at the same time.")
            self.base = None
            if self.probe is not None:
                self.probe = None
                return True
            return False
        if now - b["t0"] < self.WINDOW:
            return False
        self.base = None
        if self.probe is None and now < self.no_probe_until:
            return False  # already know the pin isn't the cause; keep the warning
        if self.probe is None:
            self.probe = now
            self.log(f"Battery not charging at {soc:.0f}% for {self.WINDOW // 60} min: "
                     "trying the other pin setting for a while")
            return True
        self.probe = None
        self.no_probe_until = now + 6 * 3600
        self.warn = ("Plugged in but the battery isn't charging. The charge pin isn't "
                     "the cause: check the adapter and that the cells are seated.")
        self.log("Probe didn't help either: back to the normal setting. " + self.warn)
        return True


_charge_check = None


def set_charging(enabled):
    """Drive the X120x charge-control pin. Returns True on success."""
    if not shutil.which("pinctrl"):
        print("pinctrl not found (sudo apt install raspi-utils)", flush=True)
        return False
    args = _charge_check.pin_args(enabled) if _charge_check else \
        ["op", "dl" if enabled else "dh"]
    r = subprocess.run(["pinctrl", "set", str(CHARGE_GPIO)] + args,
                       capture_output=True, timeout=3)
    return r.returncode == 0


def battery_guard():
    def log(msg):
        print(time.strftime("%H:%M:%S  ") + msg, flush=True)

    global _charge_check
    _charge_check = ChargeCheck(log)
    bat = Battery()
    charging, low_count, pending, outage_since = None, 0, None, None
    blind_since, gauge_ok, ac = None, True, None
    ups_seen = False  # pins and UPS shutdowns only once the fuel gauge has answered
    saver = None  # name of the saver plan while it's active
    saver_count = 0   # readings in a row that want the saver (a glitch isn't enough)
    volt_high = False
    gauge_reset_at = 0.0
    recal_done, gauge_recal_at = False, 0.0   # "at every boot" = once per guard start
    rest_since, recal_gap = None, None
    tick = 0
    for old in OLD_CHARGE_PIN_FILES:  # forget what the older, faulty checks learned
        try:
            os.remove(old)
            log(f"Removed charge-pin data learned by an older version: {old}")
        except OSError:
            pass
    if not BOARD["ups"]:
        log(f"Battery guard: {BOARD['model']} has no X120x UPS (it fits only the "
            "Raspberry Pi 5): nothing to do")
        while True:              # stay idle instead of being restarted over and over
            time.sleep(3600)
    if os.path.exists("/run/systemd/shutdown/scheduled"):  # survived a restart
        pending = {"reason": "shutdown already scheduled", "at": None}

    def restore_plan():
        name = find_plan(saved_plan() or "") or DEFAULT_PLAN
        if PLANS[name].get("empty"):
            name = DEFAULT_PLAN
        apply_live(name, by="power back")
        return name

    log("Battery guard started")
    try:
        while True:
            cfg = load_battery_cfg()
            b = bat.read()
            now = time.time()
            if b["ok"] and not ups_seen:
                ups_seen = True
                set_charging(True)   # start charging; the limit logic decides next
                log("UPS found")

            # Battery saver: switch to a low-power plan on battery below the limit;
            # stay in it until the power comes back (no flip-flopping).
            if b["ok"]:
                want_saver = (cfg["saver_enabled"] and b["ac"] == 0 and
                              b["soc"] <= cfg["saver_below"])
                saver_count = saver_count + 1 if want_saver else 0
                if saver_count >= 2 and not saver:
                    apply_live(cfg["saver_plan"], by="battery saver")
                    saver = cfg["saver_plan"]
                    log(f"Battery saver ON at {b['soc']:.0f}%: switched to {saver}")
                elif saver and (b["ac"] == 1 or not cfg["saver_enabled"]):
                    log(f"Battery saver OFF: back to {restore_plan()}")
                    saver = None

            # Re-estimate the % from the voltage as chosen in the UPS settings, with
            # the battery at rest for 5 minutes: plugged in and not charging
            # (paused by the limit, or the charger done)
            rest = b["ok"] and b["ac"] == 1 and (
                charging is False or                     # paused by the charge limit
                (b["soc"] >= 95 and not b["charging"] and b.get("rate") is not None
                 and abs(b["rate"]) < Battery.DEADBAND))  # the charger is done: full
            rest_since = (rest_since or now) if rest else None
            if rest and now - rest_since >= GAUGE_SETTLE_S and cfg["gauge_recal"] != "off":
                gap = b["soc"] - b["volt_soc"]
                due = (cfg["gauge_recal"] in ("boot", "5min") and not recal_done) or \
                    (cfg["gauge_recal"] == "5min" and now - gauge_recal_at >= 300 and
                     recal_gap is not None and abs(gap - recal_gap) >= GAUGE_RECAL_DRIFT)
                if due:
                    try:
                        bat.quick_start()
                        after = bat.read()
                        log(f"Fuel gauge re-estimated from the voltage "
                            f"({dict(GAUGE_RECAL_CHOICES)[cfg['gauge_recal']].lower()}): "
                            f"{b['soc']:.0f}% → "
                            + (f"{after['soc']:.0f}%" if after["ok"] else "?")
                            + f" at {b['volt']:.2f} V")
                    except (OSError, RuntimeError) as e:
                        log(f"Fuel gauge re-estimate failed: {e}")
                    recal_done, gauge_recal_at = True, now
                    b = bat.read()
                    if b["ok"]:      # the chip's curve vs ours, right after it
                        recal_gap = b["soc"] - b["volt_soc"]

            # The fuel gauge's % far from what the cell voltage says, for minutes,
            # while not charging: let it estimate again (at most every 6 hours)
            if b["ok"] and b.get("gauge_doubt") and now - gauge_reset_at > 6 * 3600:
                before = b["soc"]
                try:
                    bat.quick_start()
                    after = bat.read()
                    now_txt = f"{after['soc']:.0f}%" if after["ok"] else "?"
                    log(f"Fuel gauge said {before:.0f}% at {b['volt']:.2f} V (≈ "
                        f"{b['volt_soc']:.0f}% by the voltage): re-estimated it, now "
                        f"{now_txt}")
                except (OSError, RuntimeError) as e:
                    log(f"Fuel gauge re-estimate failed: {e}")
                gauge_reset_at = now

            # Overcharge watch (always on): a full cell should never pass ~4.23 V
            if b["ok"]:
                if b["volt"] > VOLT_MAX and not volt_high:
                    log(f"WARNING: battery at {b['volt']:.2f} V: charger is not stopping")
                volt_high = b["ok"] and b["volt"] > VOLT_MAX

            # "Charge to 100 % once": lift the limit until the battery is full
            topup = as_int(read(TOPUP_FILE))
            if topup is not None and (not cfg["enabled"] or cfg["max"] >= 100 or
                                      (b["ok"] and b["soc"] >= 99.5) or
                                      now - topup > TOPUP_MAX_H * 3600):
                if cfg["enabled"] and cfg["max"] < 100:
                    log(f"Charge to 100 % once: done, back to the {cfg['max']}% limit")
                try:
                    os.remove(TOPUP_FILE)
                except OSError:
                    pass
                topup = None
            limit = 100 if topup is not None else cfg["max"]

            # GPIO 6 still works when the fuel gauge doesn't answer on I2C. Without a
            # UPS seen at all, GPIO 6 means nothing (it may just read low): ignore it.
            ac = b["ac"] if b["ok"] else (read_pld() if ups_seen else None)
            soc, volt = (b["soc"], b["volt"]) if b["ok"] else (None, None)
            if b["ok"] != gauge_ok:
                log("UPS fuel gauge answering again" if b["ok"] else
                    f"UPS fuel gauge not answering: {b['error']}")
                gauge_ok = b["ok"]

            if not cfg["enabled"]:
                tick += 1
                if ups_seen and (charging is not True or tick % 10 == 0) and \
                        set_charging(True):
                    if charging is False:
                        log("Protection off: charging allowed again")
                    charging = True

            if cfg["enabled"] and b["ok"]:
                # 1) charge limit with a gap so it doesn't toggle constantly
                if limit >= 100 or soc <= limit - RESUME_GAP:
                    want = True
                elif soc >= limit:
                    want = False
                else:
                    want = True if charging is None else charging
                if want != charging and set_charging(want):
                    charging = want
                    log(f"Charging {'ON' if want else 'PAUSED'} at {soc:.0f}% "
                        f"(limit {limit}%)")

                # 1b) check that charging really stops / starts; fix the pin if not.
                #     Also set the pin again every 30 s, in case anything else
                #     (another UPS script, a crash) changed it.
                reassert = _charge_check.observe(charging, ac, soc, now, volt)
                tick += 1
                if charging is not None and (reassert or tick % 10 == 0):
                    set_charging(charging)

            if cfg["enabled"]:
                # 2) shutdown conditions (only when really on battery)
                on_batt = ac == 0
                outage_since = (outage_since or now) if on_batt else None
                # on battery with no battery reading: can't see the level, so after a
                # while shut down safely rather than risk the power just being cut
                blind_since = (blind_since or now) if on_batt and not b["ok"] else None
                # the % only counts when the voltage agrees: a confused fuel gauge
                # saying 18 % at 4.1 V must not shut down a full battery
                soc_low = b["ok"] and soc <= cfg["min"] and volt < LOW_SOC_MAX_V
                low = b["ok"] and ((on_batt and (soc_low or volt < VOLT_FLOOR)) or
                                   (ac is None and volt < VOLT_FLOOR))
                low_count = low_count + 1 if low else 0   # 3 readings in a row
                reason = None
                if low_count >= 3:
                    reason = (f"battery at {soc:.0f}% (limit {cfg['min']}%)"
                              if soc <= cfg["min"] else f"battery voltage low ({volt:.2f} V)")
                elif on_batt and cfg["outage_minutes"] and \
                        now - outage_since >= cfg["outage_minutes"] * 60:
                    reason = f"power out for {dict(OUTAGE_CHOICES)[cfg['outage_minutes']]}"
                elif blind_since and now - blind_since >= BLIND_MINUTES * 60:
                    reason = "on battery and the battery level can't be read (I2C)"

                if reason and not pending:
                    warn = cfg["warn_minutes"]
                    subprocess.run(["shutdown", "-h", f"+{warn}",
                                    f"Battery guard: {reason}. Plug in power to cancel."])
                    pending = {"reason": reason, "at": now + warn * 60}
                    log(f"Shutdown in {warn} min: {reason}")
                elif pending and ac == 1:
                    subprocess.run(["shutdown", "-c", "Power restored: shutdown cancelled"])
                    log("Power restored: shutdown cancelled")
                    pending, low_count = None, 0

            write_json_atomic(GUARD_STATUS, {
                "updated": now, "enabled": cfg["enabled"], "min": cfg["min"],
                "max": limit, "limit": cfg["max"], "topup": topup is not None,
                "outage_minutes": cfg["outage_minutes"],
                "charging_allowed": charging, "on_battery_since": outage_since,
                "shutdown_pending": bool(pending),
                "shutdown_reason": pending["reason"] if pending else None,
                "shutdown_at": pending["at"] if pending else None,
                "saver_enabled": cfg["saver_enabled"], "saver_below": cfg["saver_below"],
                "saver_active": saver,
                "charge_check": _charge_check.status, "charge_note": _charge_check.note,
                "charge_warn": _charge_check.warn,
                "charge_probe": _charge_check.probe is not None,
                "volt_high": volt_high, "volt": b.get("volt"), "gauge_ok": b["ok"],
                "ac": ac})
            time.sleep(REFRESH_MS / 1000)
    finally:
        _charge_check.probe = None
        if ups_seen:
            set_charging(True)  # never leave charging switched off when the guard stops
        if saver:
            restore_plan()


GUARD_UNIT = f"""[Unit]
Description=Battery guard for Geekworm X120x UPS (charge limit and safe shutdown)
After=sysinit.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 {INSTALLED_SCRIPT} --battery-guard
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def apply_ups_config(new):
    found, why = ups_status()
    if not found:
        raise RuntimeError(f"No X120x UPS found ({why}). Battery features need it.")
    old = load_battery_cfg()
    cfg = validate_battery_cfg({**old, **new})   # keys left out keep their value
    write_json_atomic(BATTERY_CFG, cfg)
    halt = ""
    # only touch the bootloader when this choice really changed (the window always
    # sends it, and someone who skipped the bootloader settings shouldn't get them)
    if "usb_5v_when_off" in new and cfg["usb_5v_when_off"] != old["usb_5v_when_off"]:
        try:
            halt = " " + eeprom_setup(halt_only=True)
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            halt = f" (5 V setting not saved: {e})"
    install_copy()
    if read(GUARD_UNIT_PATH) != GUARD_UNIT.strip():
        write(GUARD_UNIT_PATH, GUARD_UNIT)
        subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", GUARD_SERVICE], capture_output=True, check=True)
    subprocess.run(["systemctl", "restart", GUARD_SERVICE], check=True)
    saver = ("" if not cfg["saver_enabled"] else
             f" Battery saver ({cfg['saver_plan']}) "
             + ("when power goes out." if cfg["saver_below"] >= 100
                else f"below {cfg['saver_below']}% on battery."))
    if not cfg["enabled"]:
        return "Battery protection is off (charging always on, no auto shutdown)." + saver \
            + halt
    outage = dict(OUTAGE_CHOICES)[cfg["outage_minutes"]]
    return (f"Saved: charge to {cfg['max']}%, safe shutdown at {cfg['min']}%"
            + ("" if not cfg["outage_minutes"] else f", or after {outage} without power")
            + "." + saver + halt)


def set_topup(on):
    """Start or stop "charge to 100 % once" (needs root; the guard does the work)."""
    cfg = load_battery_cfg()
    if not on:
        try:
            os.remove(TOPUP_FILE)
        except OSError:
            pass
        return f"Back to the normal {cfg['max']}% charge limit."
    if not cfg["enabled"] or cfg["max"] >= 100:
        return "There is no charge limit set, so the battery already charges to 100 %."
    if subprocess.run(["systemctl", "is-active", "--quiet", GUARD_SERVICE]).returncode:
        raise RuntimeError("the battery guard isn't running (save UPS settings first)")
    os.makedirs(os.path.dirname(TOPUP_FILE), exist_ok=True)
    write(TOPUP_FILE, int(time.time()))
    return (f"Charging to 100 % once. The {cfg['max']}% limit comes back when the battery "
            f"is full (or after {TOPUP_MAX_H} h, or a reboot).")


# Geekworm's X120x setup (wiki "Configure EEPROM"): tell the firmware the UPS can
# supply 5 A (otherwise USB is limited to 600 mA), and POWER_OFF_ON_HALT, which
# decides the Pi's 5 V outputs (USB, GPIO 5 V) once it is shut down:
#   1 = switched off (saves battery; Geekworm's setting), 0 = stay on.
# The choice is "usb_5v_when_off" in the UPS settings.
EEPROM_SETTINGS = {"POWER_OFF_ON_HALT": "1", "PSU_MAX_CURRENT": "5000"}
EEPROM_BACKUP = STATE_DIR + "/eeprom-before.conf"


def eeprom_wanted(halt_only=False):
    halt = "0" if load_battery_cfg()["usb_5v_when_off"] else "1"
    if load_wake_cfg()["enabled"]:          # the clock can only wake it from halt
        halt = "1"
    if halt_only:
        return {"POWER_OFF_ON_HALT": halt}
    return dict(EEPROM_SETTINGS, POWER_OFF_ON_HALT=halt)


def eeprom_with_settings(text, settings=None):
    """Return the bootloader config with `settings` set in its [all] part.
    Every other line is kept as it is."""
    settings = settings or EEPROM_SETTINGS
    out, seen, section, insert_at = [], set(), "all", None
    for line in text.splitlines():
        st = line.strip()
        if st.startswith("[") and st.endswith("]"):
            section = st[1:-1].strip().lower()
            if section != "all" and insert_at is None:
                insert_at = len(out)   # new keys go before the first filter section
        key = st.split("=", 1)[0].strip() if "=" in st and not st.startswith("#") else None
        if key in settings and section == "all":
            if key in seen:
                continue               # a duplicate: the first one is set below
            seen.add(key)
            line = f"{key}={settings[key]}"
        out.append(line)
    missing = [f"{k}={v}" for k, v in settings.items() if k not in seen]
    if insert_at is None:
        insert_at = len(out)
    while insert_at and not out[insert_at - 1].strip():
        insert_at -= 1                 # right after the last setting, not after a gap
    out[insert_at:insert_at] = missing
    if not any(line.strip().startswith("[") for line in out):
        out.insert(0, "[all]")
    return "\n".join(out).strip("\n") + "\n"


def eeprom_setup(halt_only=False):
    """Apply the bootloader settings (needs root; takes effect after a reboot).
    Writes nothing when they are already set."""
    if not is_pi5():
        raise RuntimeError("these bootloader settings are for the Raspberry Pi 5")
    if not halt_only:
        found, why = ups_status()
        if not found:   # PSU_MAX_CURRENT=5000 on a 3 A supply would let USB draw too much
            raise RuntimeError(f"no X120x UPS found ({why}): PSU_MAX_CURRENT=5000 is only "
                               "for a 5 A supply like the UPS, so nothing was changed")
    return eeprom_apply(eeprom_wanted(halt_only))


def eeprom_apply(settings):
    """Set these bootloader settings, keeping every other line. Writes nothing when
    they're already set."""
    if not shutil.which("rpi-eeprom-config"):
        raise RuntimeError("rpi-eeprom-config not found: sudo apt install rpi-eeprom")
    cur = subprocess.run(["rpi-eeprom-config"], capture_output=True, text=True,
                         timeout=30, check=True).stdout
    if not cur.strip():
        raise RuntimeError("couldn't read the current bootloader settings")
    new = eeprom_with_settings(cur, settings)
    wanted = ", ".join(f"{k}={v}" for k, v in settings.items())
    if new.strip() == cur.strip():
        return f"Bootloader already set: {wanted}"
    os.makedirs(STATE_DIR, exist_ok=True)
    if not os.path.exists(EEPROM_BACKUP):
        write(EEPROM_BACKUP, cur)
    tmp = STATE_DIR + "/eeprom-new.conf"
    write(tmp, new)
    r = subprocess.run(["rpi-eeprom-config", "--apply", tmp], capture_output=True,
                       text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError("rpi-eeprom-config --apply failed: " +
                           (r.stderr or r.stdout).strip()[-300:])
    return (f"Bootloader settings saved ({wanted}); they take effect after a reboot. "
            f"Old settings: {EEPROM_BACKUP}")


def single_instance(name, listen=False):
    """Return False if another copy (same name) is already running.
    listen=True: also take requests from later copies (see take_requests)."""
    import socket
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.bind("\0" + name)
    except OSError:
        s.close()
        return False
    if listen:
        s.listen(4)
        s.setblocking(False)
    globals().setdefault("_instance_socks", {})[name] = s
    return True


def take_requests(name):
    """Requests ("show") sent to this copy by later copies, without waiting."""
    s = globals().get("_instance_socks", {}).get(name)
    out = []
    while s is not None:
        try:
            conn, _ = s.accept()
        except (BlockingIOError, OSError):
            break
        try:
            conn.settimeout(1)
            out.append((conn.recv(64).decode(errors="replace").strip(), conn))
        except OSError:
            conn.close()
    return out


GUI_LOCK = "pi5-energyplan-gui"


def ask_open_window(timeout=15):
    """Ask the Energy Plan window that is already open to come to the front.
    Returns "shown", or why not: "old" (a copy that can't be asked, e.g. an older
    version), "frozen" (it didn't answer), or "gone" (it just closed)."""
    import socket
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect("\0" + GUI_LOCK)
    except ConnectionRefusedError:
        return "old"
    except OSError:
        return "gone"
    try:
        s.sendall(b"show\n")
        return "shown" if s.recv(16).startswith(b"ok") else "frozen"
    except OSError:
        return "frozen"
    finally:
        s.close()


def open_windows():
    """PIDs of this user's other Energy Plan windows (any version)."""
    me, uid, out = os.getpid(), os.getuid(), []
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == me:
            continue
        try:
            if os.stat(f"/proc/{pid}").st_uid != uid:
                continue
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read().decode(errors="replace").split("\0")
        except OSError:
            continue
        while argv and argv[-1] == "":
            argv.pop()
        # "python3 [-flags] …/pi5_energyplan.py" with nothing after it: the window
        if len(argv) >= 2 and "python" in os.path.basename(argv[0]) and \
                argv[-1].endswith("pi5_energyplan.py"):
            out.append(int(pid))
    return out


def replace_open_window():
    """Close the window that is open but doesn't answer, so this one can open."""
    import signal
    if single_instance(GUI_LOCK, listen=True):   # it closed in the meantime
        return True
    pids = open_windows()
    for sig, wait in ((signal.SIGTERM, 3), (signal.SIGKILL, 2)):
        for pid in pids:
            try:
                os.kill(pid, sig)
            except OSError:
                pass
        end = time.time() + wait
        while time.time() < end:
            if single_instance(GUI_LOCK, listen=True):
                return True
            time.sleep(0.1)
    return single_instance(GUI_LOCK, listen=True)


def log_to_file():
    """Started from the menu or the panel icon, errors would be lost: keep them in
    ~/.cache/pi5-energyplan/window.log."""
    if sys.stderr is not None and sys.stderr.isatty():
        return
    try:
        folder = os.path.expanduser("~/.cache/pi5-energyplan")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "window.log")
        mode = "w" if os.path.exists(path) and os.path.getsize(path) > 256 * 1024 else "a"
        sys.stderr = open(path, mode, buffering=1)
        print(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')} window opened "
              f"(version {VERSION}, pid {os.getpid()})", file=sys.stderr)
    except OSError:
        pass


# --------------------------------------------------------------------------- #
#  Panel (taskbar) battery icon
#  wf-panel-pi shows StatusNotifierItem tray icons. We publish one over D-Bus:
#  the icon is the battery % with a level bar (⚡ when charging), the tooltip
#  has the full details, and a left click opens the Energy Plan window.
# --------------------------------------------------------------------------- #
SNI_XML = """<node><interface name="org.kde.StatusNotifierItem">
<property name="Category" type="s" access="read"/>
<property name="Id" type="s" access="read"/>
<property name="Title" type="s" access="read"/>
<property name="Status" type="s" access="read"/>
<property name="IconName" type="s" access="read"/>
<property name="IconPixmap" type="a(iiay)" access="read"/>
<property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
<property name="ItemIsMenu" type="b" access="read"/>
<property name="XAyatanaLabel" type="s" access="read"/>
<property name="XAyatanaLabelGuide" type="s" access="read"/>
<method name="Activate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="SecondaryActivate"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="ContextMenu"><arg type="i" direction="in"/><arg type="i" direction="in"/></method>
<method name="Scroll"><arg type="i" direction="in"/><arg type="s" direction="in"/></method>
<signal name="NewIcon"/><signal name="NewToolTip"/>
<signal name="XAyatanaNewLabel"><arg type="s"/><arg type="s"/></signal>
</interface></node>"""
ICON_SIZE = 64
AUTOSTART = os.path.expanduser("~/.config/autostart/pi5-battery-tray.desktop")


def battery_icon_svg(b, eta=""):
    """The panel icon: the % with one decimal on top, the time left (or to full) under
    it (yellow with a ⚡ while charging), and a level bar at the bottom."""
    s = ICON_SIZE
    if not b["ok"]:
        text, soc, col, bolt = "?", 0, "#9aa0a6", False
    else:
        soc = b["soc"]
        text = "100" if soc >= 99.95 else f"{soc:.1f}"
        col, bolt = battery_color(soc), b["charging"]
    top_y, top_fs = (30, 26) if eta or bolt else (42, 30)
    lines = [f'<text x="32" y="{top_y}" font-family="DejaVu Sans" font-weight="bold" '
             f'font-size="{top_fs}" text-anchor="middle" letter-spacing="-1.5" '
             'fill="#ffffff" stroke="#000000" stroke-width="2.5" paint-order="stroke" '
             f'stroke-linejoin="round">{text}</text>']
    if bolt:
        lines.append('<path d="M9 33 L4 44 H8 L5 53 L14 40 H9 L13 33 Z" fill="#ffd54f" '
                     'stroke="#000" stroke-width="1.2"/>')
    if eta:
        x, anchor = (38, "middle") if bolt else (32, "middle")
        lines.append(f'<text x="{x}" y="51" font-family="DejaVu Sans" font-weight="bold" '
                     f'font-size="19" text-anchor="{anchor}" letter-spacing="-1" '
                     f'fill="{"#ffd54f" if bolt else "#ffffff"}" stroke="#000000" '
                     'stroke-width="2.2" paint-order="stroke" stroke-linejoin="round">'
                     f'{eta}</text>')
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{s}" height="{s}" viewBox="0 0 64 64">
{chr(10).join(lines)}
<rect x="3" y="56" width="58" height="7" rx="2" fill="#000000" fill-opacity="0.55"
 stroke="#ffffff" stroke-width="1.5"/>
<rect x="5" y="58" width="{max(0.0, 54 * soc / 100):.1f}" height="3" rx="1" fill="{col}"/>
</svg>"""


def render_argb(svg):
    """SVG -> ARGB32 bytes (big-endian), the pixel format tray icons use."""
    from gi.repository import GdkPixbuf
    s = ICON_SIZE
    try:
        loader = GdkPixbuf.PixbufLoader.new_with_type("svg")
        loader.write(svg.encode())
        loader.close()
        pb = loader.get_pixbuf()
        if pb.get_width() != s or pb.get_height() != s:
            pb = pb.scale_simple(s, s, GdkPixbuf.InterpType.BILINEAR)
        if not pb.get_has_alpha():
            pb = pb.add_alpha(False, 0, 0, 0)
    except Exception:  # noqa: BLE001  (no SVG support: plain level bar)
        m = re.search(r'width="([\d.]+)" height="3" rx="1" fill="#(\w{6})"', svg)
        w = int(float(m.group(1)) * s / 64) if m else 0
        r, g, bl = (int(m.group(2)[i:i + 2], 16) for i in (0, 2, 4)) if m else (150,) * 3
        out = bytearray(s * s * 4)
        for y in range(s // 3, s - s // 3):
            for x in range(4, 4 + w):
                o = (y * s + x) * 4
                out[o:o + 4] = bytes((255, r, g, bl))
        return bytes(out)

    w, h, rs = pb.get_width(), pb.get_height(), pb.get_rowstride()
    px = pb.get_pixels()
    out = bytearray(w * h * 4)
    for y in range(h):
        row = px[y * rs: y * rs + w * 4]
        seg = bytearray(w * 4)
        seg[0::4], seg[1::4], seg[2::4], seg[3::4] = row[3::4], row[0::4], row[1::4], row[2::4]
        out[y * w * 4:(y + 1) * w * 4] = seg
    return bytes(out)


def run_tray():
    try:
        from gi.repository import Gio, GLib
    except ImportError:
        sys.exit("Needs PyGObject: sudo apt install python3-gi gir1.2-gdkpixbuf-2.0")
    st = load_state()
    if st and st.get("phase") in ("pending", "running"):  # show the test's progress
        subprocess.Popen([sys.executable, os.path.abspath(__file__)], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    bat = Battery()
    st = {"pixmap": b"", "title": "Battery", "text": "Reading UPS…", "key": None,
          "label": ""}

    def esc(t):
        return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def get_prop(conn, sender, path, iface, prop):
        values = {
            "Category": GLib.Variant("s", "Hardware"),
            "Id": GLib.Variant("s", "pi5-battery"),
            "Title": GLib.Variant("s", "Battery"),
            "Status": GLib.Variant("s", "Active"),
            "IconName": GLib.Variant("s", ""),
            "IconPixmap": GLib.Variant("a(iiay)", [(ICON_SIZE, ICON_SIZE, st["pixmap"])]),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", ("", [], esc(st["title"]),
                                                    esc(st["text"]))),
            "ItemIsMenu": GLib.Variant("b", False),
            "XAyatanaLabel": GLib.Variant("s", st["label"]),
            "XAyatanaLabelGuide": GLib.Variant("s", "100.0% · 00h00"),
        }
        return values.get(prop)

    def method(conn, sender, path, iface, name, params, invocation):
        if name == "Activate":
            # a new copy opens the window, or brings the open one to the front
            try:
                windows.append(subprocess.Popen([sys.executable, os.path.abspath(__file__)],
                                                start_new_session=True))
            except OSError as e:
                print(f"Can't open the window: {e}", flush=True)
        invocation.return_value(None)

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    node = Gio.DBusNodeInfo.new_for_xml(SNI_XML)
    bus.register_object("/StatusNotifierItem", node.interfaces[0], method, get_prop, None)

    def emit(sig, args=None):
        try:
            bus.emit_signal(None, "/StatusNotifierItem", "org.kde.StatusNotifierItem", sig,
                            args)
        except GLib.Error:
            pass

    windows = []

    def update():
        windows[:] = [w for w in windows if w.poll() is None]   # reap closed windows
        b = bat.read()
        eta = short_eta(b, read_guard_status()) if b["ok"] else ""
        if b["ok"]:
            title = f"Battery {b['soc']:.1f}% · {b['state']}"
            text = "\n".join(x for x in (b["eta"], f"{b['volt']:.2f} V per cell",
                                         "Click: open Energy Plan") if x)
            key = (f"{b['soc']:.1f}", b["charging"], eta)
            label = f"{b['soc']:.1f}%" + (f" · {eta}" if eta else "")
        else:
            title, text, key = "Battery: UPS not found", b["error"], (None, False, "")
            label = "?"
        if key != st["key"]:
            st["key"], st["pixmap"] = key, render_argb(battery_icon_svg(b, eta))
            emit("NewIcon")
        if label != st["label"]:        # panels that show a text next to tray icons
            st["label"] = label
            emit("XAyatanaNewLabel", GLib.Variant("(ss)", (label, "100.0% · 00h00")))
        if (title, text) != (st["title"], st["text"]):
            st["title"], st["text"] = title, text
            emit("NewToolTip")
        return True

    def register(*_):
        try:
            bus.call_sync("org.kde.StatusNotifierWatcher", "/StatusNotifierWatcher",
                          "org.kde.StatusNotifierWatcher", "RegisterStatusNotifierItem",
                          GLib.Variant("(s)", ("/StatusNotifierItem",)), None,
                          Gio.DBusCallFlags.NONE, 3000, None)
        except GLib.Error as e:
            print(f"Panel tray not available yet: {e.message}", flush=True)

    update()
    # (re)register whenever the panel's tray appears, e.g. after a panel restart
    Gio.bus_watch_name_on_connection(bus, "org.kde.StatusNotifierWatcher",
                                     Gio.BusNameWatcherFlags.NONE, register, None)
    GLib.timeout_add(REFRESH_MS, update)
    GLib.MainLoop().run()


def install_tray():
    os.makedirs(os.path.dirname(AUTOSTART), exist_ok=True)
    with open(AUTOSTART, "w") as f:
        f.write("[Desktop Entry]\nType=Application\nName=Pi 5 Battery\n"
                "Comment=Battery level in the panel (Geekworm X120x)\n"
                f"Exec={sys.executable} {os.path.abspath(__file__)} --tray\n"
                "Terminal=false\nX-GNOME-Autostart-enabled=true\n")
    restart_tray()
    print("Battery icon added to the panel and set to start at login.\n"
          f"Remove it: rm {AUTOSTART}  (and log out/in)")


def restart_tray():
    """Stop any running battery icon (maybe an older version) and start this one."""
    subprocess.run(["pkill", "-u", str(os.getuid()), "-f", "pi5_energyplan.py --tray"],
                   capture_output=True)
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "--tray"],
                     start_new_session=True, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)


# --------------------------------------------------------------------------- #
#  Power limit (Pi 5): keep the Pi's power use under a number of watts you choose
#
#  The Pi 5's power chip (PMIC) measures every supply rail of the board
#  (vcgencmd pmic_read_adc). Their sum is the Pi's own power use; USB devices and
#  the fan aren't included. A small root service reads it every 2 s:
#   * CPU (right away): over the limit, the CPU's top speed goes down one 100 MHz
#     step (two when far over). It learns how many watts one step makes, and goes
#     back up a step when that still fits under the limit, never above the plan's
#     own top speed.
#   * GPU (after a reboot): Linux can't change the 3D GPU's speed while running, only
#     config.txt can (v3d_freq). If the Pi stays over the limit for a minute with the
#     CPU already at its lowest speed, the GPU's top speed is lowered 100 MHz for the
#     next boot; after 30 minutes with plenty of room it goes back up 100 MHz. At most
#     one GPU change per boot, never below 500 MHz (the GPU's normal lowest speed).
# --------------------------------------------------------------------------- #
POWER_CFG = "/etc/pi5-energyplan/power.json"
POWER_STATUS = "/run/pi5-energyplan/power-limit.json"
PLAN_LIMITS = "/run/pi5-energyplan/plan-limits.json"   # the plan's CPU speeds (kHz)
POWER_SERVICE = "pi5-power-limit.service"
POWER_UNIT_PATH = "/etc/systemd/system/" + POWER_SERVICE
POWER_RANGE = (2.0, 30.0)   # W
DEFAULT_POWER_CFG = {"enabled": False, "watts": 8.0, "gpu": True, "gpu_cap": None}

POWER_UNIT = f"""[Unit]
Description=Pi 5 power limit (keeps the Pi's power use under the chosen watts)
After=sysinit.target

[Service]
Type=simple
ExecStart=/usr/bin/python3 {INSTALLED_SCRIPT} --power-limit-run
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def load_power_cfg():
    cfg = dict(DEFAULT_POWER_CFG)
    try:
        with open(POWER_CFG) as f:
            cfg.update({k: v for k, v in json.load(f).items() if k in cfg})
    except (OSError, ValueError):
        pass
    return cfg


def validate_power_cfg(cfg):
    try:
        watts = round(float(cfg["watts"]) * 10) / 10
    except (TypeError, ValueError):
        raise ValueError("Power limit: a number of watts, e.g. 6 or 7.5") from None
    if not POWER_RANGE[0] <= watts <= POWER_RANGE[1]:
        raise ValueError(f"Power limit: {POWER_RANGE[0]:g}-{POWER_RANGE[1]:g} W")
    cap = cfg.get("gpu_cap")
    return {"enabled": bool(cfg["enabled"]), "watts": watts, "gpu": bool(cfg["gpu"]),
            "gpu_cap": int(cap) if cap else None}


def power_gpu_cap():
    """The GPU top speed the power limit chose for this boot (MHz), or None."""
    if not BOARD["gpu"]:
        return None
    cfg = load_power_cfg()
    return cfg["gpu_cap"] if cfg["enabled"] and cfg["gpu"] else None


def plan_gpu(p):
    """A plan's GPU top and lowest speed in config.txt, with the power limit's cap."""
    top, low = p.get("v3d_freq"), p.get("v3d_freq_min")
    cap = power_gpu_cap()
    if cap and cap < (top or V3D_DEFAULT):
        top = cap
        low = min(low, cap) if low else None
    return top, low


def read_power_status():
    try:
        with open(POWER_STATUS) as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    return st if time.time() - st.get("updated", 0) < 30 else None


def plan_limits(pol):
    """The CPU speeds (kHz) the plan in use wants for this cpufreq policy."""
    try:
        with open(PLAN_LIMITS) as f:
            d = json.load(f).get(os.path.basename(pol))
            return int(d["max"]), int(d["min"])
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return (as_int(read(pol + "/cpuinfo_max_freq"), 0),
                as_int(read(pol + "/cpuinfo_min_freq"), 0))


def cpu_steps(pol, top):
    """The CPU speeds (kHz) Linux can use up to `top`, lowest first."""
    freqs = sorted(int(f) for f in (read(pol + "/scaling_available_frequencies") or
                                    "").split() if f.isdigit())
    if not freqs:                                  # 100 MHz steps, like the Pi's driver
        lo = as_int(read(pol + "/cpuinfo_min_freq"), 0)
        hi = as_int(read(pol + "/cpuinfo_max_freq"), 0)
        freqs = list(range(lo, hi + 1, 100000)) if lo and hi >= lo else []
    return [f for f in freqs if f <= top] or [top]


def set_cpu_speeds(pol, top, low):
    """Set a policy's top and lowest speed (kHz) in a safe order."""
    hw_min = as_int(read(pol + "/cpuinfo_min_freq"), 0)
    low = max(hw_min, min(low, top))
    if as_int(read(pol + "/scaling_max_freq")) == top and \
            as_int(read(pol + "/scaling_min_freq")) == low:
        return
    if hw_min:
        write(pol + "/scaling_min_freq", hw_min)
    write(pol + "/scaling_max_freq", top)
    if hw_min:
        write(pol + "/scaling_min_freq", low)


class PowerLimiter:
    """One step every couple of seconds (see power_limit_run)."""
    UP_AFTER = 3                  # readings in a row with room before a step up
    FAR_OVER = 1.5                # W: two steps down at once
    STEP_W = 0.4                  # W per 100 MHz step, until it's measured
    GPU_OVER_S = 60               # over the limit at the CPU's lowest speed: GPU down
    GPU_ROOM_S = 30 * 60          # plenty of room this long: GPU up again
    GPU_ROOM_W = 1.5              # "plenty" = this far under the limit
    GPU_FLOOR = V3D_MIN_DEFAULT

    def __init__(self, log=print):
        self.log = log
        self.readings = []
        self.cap = {}             # policy -> kHz while limited
        self.set_to = {}          # policy -> the top speed this limiter last set
        self.step_w = self.STEP_W
        self.changed_at = None    # (watts, steps) just before the last change
        self.room = 0
        self.over_since = None
        self.room_since = None
        self.gpu_done = False     # one GPU change per boot
        self.note = ""

    def policies(self):
        return sorted(glob.glob("/sys/devices/system/cpu/cpufreq/policy*"))

    def restore(self):
        """Give the plan its own speeds back."""
        for pol in self.policies():
            set_cpu_speeds(pol, *plan_limits(pol))
        self.cap = {}

    def step(self, now):
        cfg = load_power_cfg()
        limit = cfg["watts"]
        watts = read_pmic().get("watts")
        if watts is None:
            self.note = "can't read the Pi's power use (vcgencmd pmic_read_adc)"
            return self.status(cfg, None, now)
        # a plan (or the battery saver) just set its own speeds: put the limit back
        # and judge the power again from the next readings
        moved = [pol for pol, khz in self.set_to.items()
                 if as_int(read(pol + "/scaling_max_freq")) != khz]
        if moved:
            for pol in self.policies():
                top, low = plan_limits(pol)
                self.set_to[pol] = min(self.cap.get(pol, top), top)
                set_cpu_speeds(pol, self.set_to[pol], low)
            self.readings, self.room, self.changed_at = [], 0, None
            return self.status(cfg, None, now)
        self.readings = (self.readings + [watts])[-3:]
        avg = sum(self.readings) / len(self.readings)
        if self.changed_at and len(self.readings) >= 2:   # learn the watts per step
            before, steps = self.changed_at
            per_step = abs(before - avg) / steps
            if per_step > 0.05:
                self.step_w = min(3.0, max(0.1, (self.step_w + per_step) / 2))
            self.changed_at = None
        fits = avg + self.step_w * 1.1 < limit         # one step up would still fit
        changed = at_floor = False
        moved_steps = 0
        for pol in self.policies():
            top, low = plan_limits(pol)
            steps = cpu_steps(pol, top)
            cur = min(self.cap.get(pol, top), top)
            new = cur
            if avg > limit:
                lower = [f for f in steps if f < cur]
                n = 2 if avg > limit + self.FAR_OVER else 1
                if lower:
                    new = lower[-n] if len(lower) >= n else lower[0]
            elif fits and cur < top and self.room + 1 >= self.UP_AFTER:
                new = min([f for f in steps if f > cur] or [top])
            if new >= top:
                self.cap.pop(pol, None)
            else:
                self.cap[pol] = new
            if new != cur:
                changed = True
                moved_steps = max(moved_steps, sum(1 for f in steps
                                                   if min(new, cur) < f <= max(new, cur)))
            at_floor |= new == steps[0]
            set_cpu_speeds(pol, new, low)     # also puts it back if a plan changed it
            self.set_to[pol] = new
        if fits and self.cap and not changed:
            self.room += 1
        else:
            self.room = 0
        if changed:
            self.readings = []                # judge the new speed on its own readings
            self.changed_at = (avg, max(1, moved_steps))
        self.note = ""
        if cfg["gpu"] and BOARD["gpu"]:
            self.gpu_step(cfg, avg, at_floor, now)
        return self.status(cfg, avg, now)

    def gpu_step(self, cfg, avg, at_floor, now):
        over = avg > cfg["watts"] and at_floor
        self.over_since = (self.over_since or now) if over else None
        roomy = avg < cfg["watts"] - self.GPU_ROOM_W and not self.cap and cfg["gpu_cap"]
        self.room_since = (self.room_since or now) if roomy else None
        if self.gpu_done:
            return
        plan = find_plan(saved_plan() or "")
        top = (PLANS[plan].get("v3d_freq") or V3D_DEFAULT) if plan else V3D_DEFAULT
        cap = cfg["gpu_cap"]
        new = cap
        if self.over_since and now - self.over_since >= self.GPU_OVER_S:
            new = min(cap or top, top) - 100
            if new < self.GPU_FLOOR:
                self.note = (f"over the limit at the lowest CPU speed and the GPU is at "
                             f"{self.GPU_FLOOR} MHz already: the limit is too low")
                return
        elif self.room_since and now - self.room_since >= self.GPU_ROOM_S:
            new = cap + 100
            if new >= top:
                new = None
        if new == cap:
            return
        if not plan:
            self.note = ("to lower the GPU too, keep a plan after reboot (it needs the "
                         "plan's block in config.txt)")
            return
        st = load_state()
        if st and st.get("phase") in ("pending", "running"):
            return
        self.gpu_done = True
        save_power_cfg(dict(cfg, gpu_cap=new))
        write_config(plan)
        self.log(f"GPU top speed {'lowered' if new and new < (cap or top) else 'raised'} to "
                 f"{new or top} MHz for the next boot ({avg:.1f} W, limit {cfg['watts']} W)")

    def status(self, cfg, avg, now):
        caps = sorted(set(self.cap.values()))
        st = {"updated": now, "limit": cfg["watts"],
              "watts": round(avg, 2) if avg is not None else None,
              "cpu_cap_mhz": caps[0] // 1000 if caps else None,
              "gpu_cap_mhz": cfg["gpu_cap"] if cfg["gpu"] else None, "note": self.note}
        try:
            write_json_atomic(POWER_STATUS, st)
        except OSError:
            pass
        return st


def save_power_cfg(cfg):
    write_json_atomic(POWER_CFG, validate_power_cfg(cfg))


def power_limit_run():
    """The service: keep the power under the limit until stopped."""
    lim = PowerLimiter(log=lambda m: print(m, flush=True))
    last = None
    try:
        while True:
            if not load_power_cfg()["enabled"]:
                break
            st, trial = load_state(), load_trial()
            if (st and st.get("phase") in ("pending", "running")) or \
                    (trial and trial.get("phase") == "running"):
                lim.note = "paused while a test checks the settings"
                lim.status(load_power_cfg(), None, time.time())
                time.sleep(10)                 # a test sets the speeds itself
                continue
            out = lim.step(time.time())
            key = (out.get("cpu_cap_mhz"), out.get("note"))
            if key != last:
                print(f"{out['watts'] or '?'} W (limit {out['limit']} W): " +
                      (f"CPU top speed {key[0]} MHz" if key[0] else "CPU at the plan's speed")
                      + (f"; {key[1]}" if key[1] else ""), flush=True)
                last = key
            time.sleep(2)
    finally:
        lim.restore()
        try:
            os.remove(POWER_STATUS)
        except OSError:
            pass


def set_power_limit(value):
    """--power-limit: "off", a number of watts, or JSON settings (root)."""
    cfg = load_power_cfg()
    if isinstance(value, str) and value.strip().lower() in ("off", "0", "false"):
        if not cfg["enabled"] and not os.path.exists(POWER_UNIT_PATH):
            return ["Power limit is off"]
        new = dict(cfg, enabled=False)
    elif isinstance(value, dict):
        new = dict(cfg, **{k: v for k, v in value.items() if k in ("enabled", "watts", "gpu")})
    else:
        new = dict(cfg, enabled=True, watts=value)
    new = validate_power_cfg(new)
    if new["enabled"]:
        if not BOARD["gpu"]:
            raise RuntimeError("the power limit needs a Raspberry Pi 5: only its power chip "
                               "measures the power use")
        if read_pmic().get("watts") is None:
            raise RuntimeError("can't read the Pi's power use (vcgencmd pmic_read_adc)")
    gpu_was = power_gpu_cap()
    if not (new["enabled"] and new["gpu"]):
        new["gpu_cap"] = None
    write_json_atomic(POWER_CFG, new)
    msgs = []
    if new["enabled"]:
        install_copy()
        if read(POWER_UNIT_PATH) != POWER_UNIT.strip():
            write(POWER_UNIT_PATH, POWER_UNIT)
            subprocess.run(["systemctl", "daemon-reload"])
        subprocess.run(["systemctl", "enable", "--now", POWER_SERVICE], capture_output=True)
        msgs.append(f"Power limit on: {new['watts']:g} W. The CPU's top speed follows it "
                    "right away" + ("; the GPU's after a reboot when needed" if new["gpu"]
                                    else "") + ".")
    else:
        subprocess.run(["systemctl", "disable", "--now", POWER_SERVICE], capture_output=True)
        if os.path.exists(POWER_UNIT_PATH):
            os.remove(POWER_UNIT_PATH)
            subprocess.run(["systemctl", "daemon-reload"])
        PowerLimiter().restore()                 # in case the service wasn't running
        msgs.append("Power limit off: the plan's own speeds are back.")
    if gpu_was and not power_gpu_cap():
        plan = find_plan(saved_plan() or "")
        if plan:
            write_config(plan)
            msgs.append("GPU speed back to the plan's after a reboot.")
    return msgs


# --------------------------------------------------------------------------- #
#  Applying a plan (root needed)
# --------------------------------------------------------------------------- #
def build_block(name, p=None, watchdog=False):
    """The plan's lines for config.txt, under this board's own filter (e.g. [pi4]), so
    if the SD card goes into another Raspberry Pi model they're not used there.
    watchdog=True (one-time trial boots only): the firmware starts the hardware
    watchdog, so if the Pi hangs while starting it resets by itself, and the next
    boot uses the normal config.txt again."""
    p = p or PLANS[name]
    flt = BOARD["filter"]
    lines = [BLOCK_START, f"# plan: {name}", f"[{flt or 'all'}]"]
    if BOARD["fan"]:                        # the Pi 5 fan connector's curve
        for i, (temp, hyst, speed) in enumerate(p["fan"]):
            lines += [
                f"dtparam=fan_temp{i}={int(temp * 1000)}",
                f"dtparam=fan_temp{i}_hyst={int(hyst * 1000)}",
                f"dtparam=fan_temp{i}_speed={int(speed)}",
            ]
    lines.append(f"arm_freq={p['max_freq_mhz']}")
    if p.get("arm_freq_min"):               # Custom plan below the normal lowest speed
        lines.append(f"arm_freq_min={int(p['arm_freq_min'])}")
    for key in ("over_voltage_delta", "over_voltage"):
        if p.get(key):
            lines.append(f"{key}={int(p[key])}")
    if BOARD["gpu"]:
        if p.get("gpu_freq"):                   # older custom plans may use it
            lines.append(f"gpu_freq={int(p['gpu_freq'])}")
        for key, mhz in zip(("v3d_freq", "v3d_freq_min"), plan_gpu(p)):
            if mhz:
                lines.append(f"{key}={int(mhz)}")
    if watchdog:
        lines.append(f"kernel_watchdog_timeout={TRIAL_WATCHDOG_S}")
    if flt:
        lines.append("[all]")               # what comes after applies to every model
    lines.append(BLOCK_END)
    return "\n".join(lines) + "\n"


def write_config(name, p=None, target=None, watchdog=False):
    """Put the plan block into config.txt (or into `target`, e.g. tryboot.txt)."""
    CONFIG_NOTES.clear()
    path = config_path()
    target = target or path
    if not os.path.exists(path):
        raise RuntimeError(f"{path} not found")
    with open(path, **TEXT) as f:
        text = f.read()

    backup = path + ".energyplan.bak"
    if target == path and not os.path.exists(backup):
        shutil.copy2(path, backup)

    # Drop our old block. Lines someone added after it (audio HAT guides say "add
    # this at the end of config.txt", raspi-config appends there too) were under
    # the block's [all]: an [all] in its place keeps them there. Without it they'd
    # end up in the section above (on a stock file [cm5]), which a Pi 5 ignores.
    def old_block(m):
        return "[all]\n" if text[m.end():].strip() else ""
    text = re.sub(re.escape(BLOCK_START) + r".*?" + re.escape(BLOCK_END) + r"\n?",
                  old_block, text, flags=re.S)
    if target == path:
        text = repair_moved_lines(text, read(backup, "") or "", path)

    # Comment out fan/arm_freq lines elsewhere in [all] / this model's section so ours win
    out, section, seen_disabled = [], "all", set()
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s[1:-1].strip().lower()
        if CONFLICT_RE.match(line) and section in ("all", BOARD["filter"]):
            line = "#energyplan-disabled# " + line.strip()
        if line.startswith("#energyplan-disabled#"):
            if (section, line) in seen_disabled:   # same old line twice: keep one
                continue
            seen_disabled.add((section, line))
        out.append(line)

    # drop a section header that has nothing under it (e.g. left by a double paste)
    tidy = []
    for i, line in enumerate(out):
        st = line.strip()
        if st.startswith("[") and st.endswith("]"):
            nxt = next((x.strip() for x in out[i + 1:] if x.strip()), None)
            if nxt is None or (nxt.startswith("[") and nxt.endswith("]")):
                continue
        tidy.append(line)
    text = "\n".join(tidy).rstrip("\n") + "\n\n" + build_block(name, p, watchdog)

    tmp = target + ".tmp"
    with open(tmp, "w", **TEXT) as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, target)
    return target


CONFIG_NOTES = []   # messages from write_config for the caller to show


def sections(lines):
    """[(header or None, [lines])] in file order."""
    out = [(None, [])]
    for line in lines:
        st = line.strip()
        if st.startswith("[") and st.endswith("]"):
            out.append((st.lower(), []))
        else:
            out[-1][1].append(line)
    return out


def repair_moved_lines(text, backup, path):
    """Versions before 2.0.0 moved lines that were added after the plan block into
    the section above it when they rewrote the block (e.g. under [cm5], which a
    Pi 5 ignores: an audio overlay added at the end stopped working). Find lines
    appended to that last section since the backup was made and put them back
    under [all]. Lines already there before the first change are never moved."""
    secs = sections(text.splitlines())
    header, body = secs[-1]
    if header in (None, "[all]", f"[{BOARD['filter']}]"):
        return text

    def content(lines):
        lines = list(lines)
        while lines and not lines[-1].strip():
            lines.pop()
        return lines
    cur = content(body)
    before = [b for h, b in sections(backup.splitlines()) if h == header]
    if not before:
        return text
    orig = content(before[-1])
    if len(cur) <= len(orig) or cur[:len(orig)] != orig:
        return text
    k = len(orig)
    while k < len(cur) and not cur[k].strip():
        k += 1
    moved = [x.strip() for x in cur[k:] if x.strip() and not x.strip().startswith("#")]
    if not moved:
        return text
    lines = text.splitlines()
    lines.insert(len(lines) - len(body) + k, "[all]")   # body = the file's last lines
    if not os.path.exists(path + ".before-repair"):
        shutil.copy2(path, path + ".before-repair")      # the file as it was
    CONFIG_NOTES.append(f"config.txt repaired: {', '.join(moved)} moved back under [all] "
                        f"(an older version had put {'it' if len(moved) == 1 else 'them'} "
                        f"under {header}, where a Pi 5 ignores it). Reboot to apply.")
    return "\n".join(lines) + "\n"


def set_trip_points(fan):
    """Move the fan's active trip temps live. Returns True if the kernel accepted it."""
    trips = []
    for f in glob.glob(THERMAL_ZONE + "/trip_point_*_type"):
        if read(f) == "active":
            idx = int(re.search(r"trip_point_(\d+)_type", f).group(1))
            trips.append(idx)
    if not trips:
        return False
    trips.sort(key=lambda i: as_int(read(f"{THERMAL_ZONE}/trip_point_{i}_temp"), 0))

    pairs = list(zip(trips, fan))
    for _ in range(2):  # 2nd pass catches writes rejected due to ordering
        failed = 0
        for idx, (temp, hyst, _speed) in pairs:
            try:
                write(f"{THERMAL_ZONE}/trip_point_{idx}_temp", int(temp * 1000))
            except OSError:
                failed += 1
            try:
                write(f"{THERMAL_ZONE}/trip_point_{idx}_hyst", int(hyst * 1000))
            except OSError:
                pass
        if not failed:
            return True
    return False


def apply_live(name, by="plan"):
    """Settings that take effect immediately but are lost on reboot.
    `by` (plan / boot / battery saver / power back) is remembered for --status."""
    p = PLANS[name]
    msgs = []
    needs_reboot = False
    used_gov = "unchanged"

    limits = {}
    for pol in glob.glob("/sys/devices/system/cpu/cpufreq/policy*"):
        avail = (read(pol + "/scaling_available_governors") or "").split()
        gov = next((g for g in [p["governor"]] + GOVERNOR_FALLBACK.get(p["governor"], [])
                    if g in avail), None)
        if gov:
            write(pol + "/scaling_governor", gov)
            used_gov = gov
        hw_max = as_int(read(pol + "/cpuinfo_max_freq"), 0)
        hw_min = as_int(read(pol + "/cpuinfo_min_freq"), 0)
        target = p["max_freq_mhz"] * 1000
        if hw_max:
            needs_reboot |= target > hw_max
            target = min(target, hw_max)
        target = max(target, hw_min)
        # lowest speed: the plan's minimum, or the board's own lowest. The min goes
        # down first so the new max is always allowed, then up to the plan's min.
        low = max(hw_min, min(p.get("min_freq_mhz", 0) * 1000, target))
        if hw_min:
            write(pol + "/scaling_min_freq", hw_min)
        write(pol + "/scaling_max_freq", target)
        if hw_min:
            write(pol + "/scaling_min_freq", low)
        limits[os.path.basename(pol)] = {"max": target, "min": low}
    try:     # for the power limit: the speeds it may lower, and gives back
        write_json_atomic(PLAN_LIMITS, limits)
    except OSError:
        pass
    lowest = ""
    if p.get("min_freq_mhz"):
        # below the CPU's lowest until the reboot lowers it (arm_freq_min)
        later = as_int(read(CPU0 + "/cpuinfo_min_freq"), 0) > p["min_freq_mhz"] * 1000
        lowest = f", min {p['min_freq_mhz']} MHz" + (" after reboot" if later else "")
    if needs_reboot:
        msgs.append(f"CPU: {used_gov} governor now; {p['max_freq_mhz']} MHz unlocks after "
                    f"reboot{lowest}")
    else:
        msgs.append(f"CPU: {used_gov} governor, max {p['max_freq_mhz']} MHz{lowest} "
                    "(applied now)")
    try:
        write_json_atomic(GOV_RECORD, {"plan": name, "by": by, "governor": used_gov,
                                       "time": time.time()})
    except OSError:
        pass

    if not BOARD["fan"]:
        msgs.append("Fan: this Raspberry Pi has no fan control (only the Pi 5 has the fan "
                    "connector)")
    elif set_trip_points(p["fan"]):
        msgs.append("Fan temps: applied now (new speeds after reboot)")
    else:
        msgs.append("Fan temps: kernel doesn't allow live change, applies after reboot")
    return msgs


def apply_plan(name, save_config=True, trial=True):
    if PLANS[name].get("empty"):
        raise ValueError(f"The {name} plan is empty: fill it in first (in the window: "
                         f"{name} → Edit…, or with --set-custom)")
    st = load_state()
    if save_config and st and st.get("phase") in ("pending", "running"):
        raise RuntimeError("the sweet spot test is running: wait for it, or cancel it")
    msgs = apply_live(name)
    if save_config:
        msgs += save_plan_config(name, trial)
        try:
            install_service()
            msgs.append("Boot service on: this plan is restored at every boot")
        except Exception as e:  # noqa: BLE001
            msgs.append(f"Warning: boot service not installed ({e})")
    return msgs


def save_plan_config(name, trial=True):
    """Write the plan into config.txt, or, when it could stop the Pi from starting
    (overclock, voltage, speeds below normal) and isn't proven yet, prepare a
    one-time trial boot instead (see the fail-safe section)."""
    risks = plan_risks(PLANS[name])
    if trial and risks and not config_has_block(name):
        return start_trial(name, risks)
    cancel_trial(quiet=True)             # a safe plan replaces one waiting for its trial
    path = write_config(name)
    return [f"Saved to {path} (reboot for full fan curve)"] + CONFIG_NOTES


# --------------------------------------------------------------------------- #
#  Keep the plan across reboots (systemd service)
# --------------------------------------------------------------------------- #
SERVICE_UNIT = f"""[Unit]
Description=Restore Pi 5 energy plan (CPU governor and max frequency)
After=sysinit.target raspi-config.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 {INSTALLED_SCRIPT} --boot

[Install]
WantedBy=multi-user.target
"""


# --------------------------------------------------------------------------- #
#  The password prompt (polkit)
#  The window runs its root steps through pkexec. ROOT_HELPER is a tiny
#  root-owned program that only starts the installed copy of this script, and
#  POLKIT_ACTION describes it to polkit: the password is remembered for a few
#  minutes (auth_admin_keep). With "Don't ask for my password", POLKIT_RULE
#  lets the chosen users run it without a password, only from their own desktop
#  session (local and active), and only this program: nothing else gets root.
# --------------------------------------------------------------------------- #
ROOT_HELPER = "/usr/local/bin/pi5-energyplan-root"
POLKIT_ID = "io.github.luis199421.pi5-energyplan"
POLKIT_ACTION = f"/usr/share/polkit-1/actions/{POLKIT_ID}.policy"
POLKIT_RULE = "/etc/polkit-1/rules.d/49-pi5-energyplan.rules"
NO_PASSWORD_FILE = "/etc/pi5-energyplan/no-password.json"   # the same list, readable

ROOT_HELPER_TEXT = f"""#!/bin/sh
# Pi 5 Energy Plan: runs the installed copy as root for the window (through pkexec).
exec /usr/bin/python3 {INSTALLED_SCRIPT} "$@"
"""

POLKIT_ACTION_TEXT = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE policyconfig PUBLIC "-//freedesktop//DTD PolicyKit Policy Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/PolicyKit/1/policyconfig.dtd">
<policyconfig>
  <action id="{POLKIT_ID}.run">
    <description>Change Pi 5 Energy Plan settings</description>
    <message>Pi 5 Energy Plan needs your password to change system settings</message>
    <defaults>
      <allow_any>auth_admin</allow_any>
      <allow_inactive>auth_admin</allow_inactive>
      <allow_active>auth_admin_keep</allow_active>
    </defaults>
    <annotate key="org.freedesktop.policykit.exec.path">{ROOT_HELPER}</annotate>
  </action>
</policyconfig>
"""


def install_root_helper():
    """The pkexec helper and its polkit description (root). Rewritten only when
    different, so nothing is ever added twice."""
    for path, text, mode in ((ROOT_HELPER, ROOT_HELPER_TEXT, 0o755),
                             (POLKIT_ACTION, POLKIT_ACTION_TEXT, 0o644)):
        if read(path) != text.strip():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            write(path, text)
        os.chmod(path, mode)


def no_password_users():
    try:
        with open(NO_PASSWORD_FILE) as f:
            users = json.load(f).get("users", [])
    except (OSError, ValueError, AttributeError):
        return []
    return [u for u in users if isinstance(u, str) and re.fullmatch(r"[a-z_][a-z0-9_.-]*", u)]


def calling_user():
    """The desktop user behind sudo / pkexec."""
    import pwd
    uid = os.environ.get("PKEXEC_UID")
    if uid and uid.isdigit():
        try:
            return pwd.getpwuid(int(uid)).pw_name
        except KeyError:
            pass
    return os.environ.get("SUDO_USER") or None


def set_no_password(on, user=None):
    """--no-password on|off (root): stop or start asking this user for the password."""
    user = user or calling_user()
    if not user or user == "root":
        raise RuntimeError("run it from your own account with sudo (or from the window)")
    users = [u for u in no_password_users() if u != user] + ([user] if on else [])
    install_root_helper()
    if users:
        os.makedirs(os.path.dirname(POLKIT_RULE), exist_ok=True)
        write(POLKIT_RULE, f"""// Pi 5 Energy Plan: these users change its settings without a password,
// from their own desktop session, and only through {ROOT_HELPER}.
polkit.addRule(function(action, subject) {{
    if (action.id == "{POLKIT_ID}.run" && subject.local && subject.active &&
        {json.dumps(sorted(users))}.indexOf(subject.user) >= 0) {{
        return polkit.Result.YES;
    }}
}});
""")
        os.chmod(POLKIT_RULE, 0o644)
    elif os.path.exists(POLKIT_RULE):
        os.remove(POLKIT_RULE)
    write_json_atomic(NO_PASSWORD_FILE, {"users": sorted(users)})
    return (f"Pi 5 Energy Plan won't ask {user} for the password any more (only for its "
            "own settings)." if on else
            f"Pi 5 Energy Plan asks {user} for the password again (remembered for a few "
            "minutes).")


def remove_root_helper():
    for path in (ROOT_HELPER, POLKIT_ACTION, POLKIT_RULE, NO_PASSWORD_FILE):
        if os.path.exists(path):
            os.remove(path)


def install_service():
    """Copy this script to /usr/local/bin and enable the boot service."""
    if os.path.exists(NO_BOOT_SERVICE):
        os.remove(NO_BOOT_SERVICE)
    install_copy()
    install_root_helper()
    if read(SERVICE_PATH) != SERVICE_UNIT.strip():
        write(SERVICE_PATH, SERVICE_UNIT)
        subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", SERVICE_NAME], check=True,
                   capture_output=True)


def uninstall_service():
    subprocess.run(["systemctl", "disable", SERVICE_NAME], capture_output=True)
    os.makedirs(os.path.dirname(NO_BOOT_SERVICE), exist_ok=True)
    write(NO_BOOT_SERVICE, "removed with --uninstall-service: updates don't add it back\n")
    # the battery guard runs from the same system copy: keep it while the guard is there
    paths = [SERVICE_PATH] + ([] if os.path.exists(GUARD_UNIT_PATH) or
                             os.path.exists(POWER_UNIT_PATH) else [INSTALLED_SCRIPT])
    for path in paths:
        if os.path.exists(path):
            os.remove(path)
    subprocess.run(["systemctl", "daemon-reload"])
    print("Boot service removed (updates won't add it back; applying a plan with 'keep "
          "after reboot' does). Fan curve in config.txt is kept; pick 'Balanced' first if "
          "you want defaults back.")


def uninstall_guard():
    # stopping the guard switches charging back on (see battery_guard's finally)
    subprocess.run(["systemctl", "disable", "--now", GUARD_SERVICE], capture_output=True)
    paths = [GUARD_UNIT_PATH, GUARD_STATUS] + \
        ([] if os.path.exists(SERVICE_PATH) or os.path.exists(POWER_UNIT_PATH)
         else [INSTALLED_SCRIPT])
    for path in paths:
        if os.path.exists(path):
            os.remove(path)
    subprocess.run(["systemctl", "daemon-reload"])
    print("Battery guard removed: no charge limit, no auto shutdown, no battery saver. "
          f"Your settings stay in {BATTERY_CFG}.")


def boot_apply():
    """Run by the service at boot: re-apply the saved plan's live settings.

    The Raspberry Pi kernel starts in the 'powersave' governor (1.5 GHz). Without a
    saved plan, use DEFAULT_PLAN (performance governor, full speed) instead of
    leaving it there."""
    st = load_state()
    if st and st.get("phase") in ("pending", "running"):
        autotest_boot(st)
        return
    trial = load_trial()
    if trial and trial.get("phase") in ("rebooting", "running"):
        if booted_with_tryboot():
            trial_boot(trial)
            return
        trial_failed(trial, "the Pi froze while it was checked" if trial["phase"] == "running"
                     else "the Pi didn't start with it")
    name = find_plan(saved_plan() or "")
    if not name or PLANS[name].get("empty"):
        print(f"No saved plan: using {DEFAULT_PLAN} ({PLANS[DEFAULT_PLAN]['governor']} "
              "governor, full speed) instead of the kernel's boot-time powersave")
        name = DEFAULT_PLAN
    # Raspberry Pi OS may switch the governor back to 'ondemand' shortly after
    # boot, so apply once more after things have settled.
    for again in (False, True):
        if again:
            time.sleep(60)
        g = read_guard_status()
        if g and g.get("saver_active"):     # on battery: the saver's plan stays
            print(f"Battery saver is on ({g['saver_active']}): {name} comes back when the "
                  "power does")
            continue
        for line in apply_live(name, by="boot"):
            print(f"[{name}] {'re-check: ' if again else ''}{line}")


# --------------------------------------------------------------------------- #
#  Sweet spot auto test
#
#  How it stays safe: each test overclock is written to tryboot.txt, NOT
#  config.txt, and the Pi is rebooted with "reboot '0 tryboot'". The firmware
#  uses tryboot.txt for that ONE boot only. If the test freezes, the hardware
#  watchdog (or you, by unplugging power) reboots it, and it comes back with
#  your normal config.txt. The boot service then marks that step as failed and
#  continues. Only the winning setting is written to config.txt at the end.
# --------------------------------------------------------------------------- #
def load_state():
    try:
        with open(AUTOTEST_STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_state(state):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = AUTOTEST_STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, AUTOTEST_STATE)
    os.sync()


def at_log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S  ") + msg
    print(line, flush=True)
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(AUTOTEST_LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


def tryboot_path():
    return os.path.join(os.path.dirname(config_path()), "tryboot.txt")


def booted_with_tryboot():
    """True/False from the firmware flag, or None if the flag isn't exposed."""
    try:
        with open("/proc/device-tree/chosen/bootloader/tryboot", "rb") as f:
            return int.from_bytes(f.read(4), "big") == 1
    except OSError:
        return None


def is_pi5():
    # /proc/device-tree is a link to /sys/firmware/devicetree/base
    model = read("/proc/device-tree/model") or \
        read("/sys/firmware/devicetree/base/model", "") or ""
    return any(m in model for m in ("Raspberry Pi 5", "Raspberry Pi 500",
                                    "Compute Module 5"))


def step_label(freq, ovd):
    return f"{freq} MHz {ovd / 1000:+g} mV"


def current_step(state):
    """(MHz, µV) being tested. Tests started by older versions only have "index"."""
    step = state.get("step")
    return tuple(step) if step else AUTOTEST_STEPS[state["index"]]


def autotest_summary():
    st = load_state()
    if not st:
        return "not tested"
    phase = st.get("phase")
    if phase in ("pending", "running"):
        f, v = current_step(st)
        text = f"TESTING {step_label(f, v)} (step {len(st['results']) + 1}" + \
            (", undervolt)" if st.get("mode") == "undervolt" else ")")
        left = (st.get("stage_ends") or 0) - time.time()
        if left > 0:
            what = {"starting": "stress test starts in", "stress": "stress test",
                    "continuing": "next step in"}.get(st.get("stage"), "")
            text += f" · {what} {int(left) // 60}:{int(left) % 60:02d}" + \
                (" left" if st.get("stage") == "stress" else "")
        else:
            text += " · waiting for the test reboot"
        return text
    if phase == "done":
        if st.get("best"):
            return f"{step_label(*st['best'])} → plan '{SWEET_SPOT}'"
        return "done, nothing better than the normal settings was stable"
    if phase == "error":
        last = (read(AUTOTEST_LOG, "") or "").strip().splitlines()
        return "error: " + (last[-1][21:] if last else "see --autotest-status")
    return phase or "?"


def autotest_stuck():
    """True if a test is in progress but nothing is driving it (no boot service
    running for a few minutes after boot)."""
    st = load_state()
    if not st or st.get("phase") not in ("pending", "running"):
        return False
    try:
        uptime = float((read("/proc/uptime", "0") or "0").split()[0])
    except ValueError:
        uptime = 0
    if uptime < 240 or (st.get("stage_ends") or 0) > time.time() - 120:
        return False
    r = subprocess.run(["systemctl", "is-active", "--quiet", SERVICE_NAME])
    return r.returncode != 0


def resume_autotest():
    st = load_state()
    if not st or st.get("phase") not in ("pending", "running", "error"):
        raise RuntimeError("No sweet spot test to continue")
    install_service()
    st["phase"] = "pending"
    save_state(st)
    at_log("Test continued by user")
    tryboot_step(st)


def start_autotest(minutes, max_temp, undervolt=True):
    if not is_pi5():
        raise RuntimeError("The sweet spot test is only for the Raspberry Pi 5")
    st = load_state()
    if st and st.get("phase") in ("pending", "running"):
        raise RuntimeError("A test is already running (stop it with --autotest-cancel)")
    if running_on_battery():
        raise RuntimeError("the Pi runs on battery: plug in the adapter first")
    if not shutil.which("stress-ng"):
        print("Installing stress-ng for a stronger test…", flush=True)
        subprocess.run(["apt-get", "install", "-y", "stress-ng"],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=600)
    install_service()
    cancel_trial(quiet=True)             # the test uses tryboot.txt itself
    os.makedirs(STATE_DIR, exist_ok=True)
    open(AUTOTEST_LOG, "w").close()
    state = {"phase": "pending", "index": 0, "step": list(AUTOTEST_STEPS[0]),
             "mode": "speed", "undervolt": undervolt, "minutes": minutes,
             "max_temp": max_temp, "results": [], "best": None,
             "started": time.strftime("%Y-%m-%d %H:%M")}
    save_state(state)
    at_log(f"Sweet spot test started: {minutes} min per step, fail above {max_temp} °C"
           + (", then the lowest stable voltage" if undervolt else ""))
    tryboot_step(state)


def tryboot_step(state):
    freq, ovd = current_step(state)
    plan = {"governor": "ondemand", "max_freq_mhz": freq,
            "over_voltage_delta": ovd, "fan": TEST_FAN}
    write_config(f"Autotest {step_label(freq, ovd)}", plan, target=tryboot_path(),
                 watchdog=True)
    state["stage"], state["stage_ends"] = "rebooting", None
    save_state(state)
    at_log(f"Rebooting into test {step_label(freq, ovd)} (one-time tryboot)")
    os.sync()
    subprocess.run(["reboot", "0 tryboot"])


def cpu_full_speed_for_test(freq_mhz):
    """Make the stress test really run at the test speed: performance governor and
    the max frequency unlocked. Without this the CPU can sit at 1.5 GHz (powersave)
    and every step would 'pass' without being tested."""
    got = []
    for pol in glob.glob("/sys/devices/system/cpu/cpufreq/policy*"):
        avail = (read(pol + "/scaling_available_governors") or "").split()
        for gov in ("performance", "ondemand", "schedutil"):
            if gov in avail:
                try:
                    write(pol + "/scaling_governor", gov)
                except OSError:
                    continue
                break
        hw_max = as_int(read(pol + "/cpuinfo_max_freq"), 0)
        try:
            write(pol + "/scaling_max_freq", hw_max or freq_mhz * 1000)
        except OSError:
            pass
        got.append(f"{read(pol + '/scaling_governor')}, max {hw_max // 1000} MHz")
    return "; ".join(got) or "cpufreq not found"


def set_stage(state, stage, seconds):
    """Remember what the test is doing right now, so the GUI can show a countdown."""
    state["stage"], state["stage_ends"] = stage, time.time() + seconds
    save_state(state)


def autotest_boot(state):
    """Called at boot while a test is in progress."""
    freq, ovd = current_step(state)
    cancel_hint = f"cancel: sudo python3 {INSTALLED_SCRIPT} --autotest-cancel"

    if state["phase"] == "running":
        at_log(f"{step_label(freq, ovd)} froze or reset during the stress test")
        at_log(f"Continuing in {BOOT_DELAY}s ({cancel_hint})")
        set_stage(state, "continuing", BOOT_DELAY)
        time.sleep(BOOT_DELAY)
        if (load_state() or {}).get("phase") == "running":
            finish_step(load_state(), False, "crashed", None)
        return

    flag = booted_with_tryboot()
    in_test = flag if flag is not None else \
        as_int(read(CPU0 + "/cpuinfo_max_freq"), 0) == freq * 1000
    if not in_test:
        if not state["results"]:
            at_log("The test settings were not used on boot. Update the bootloader "
                   "(sudo rpi-eeprom-update -a, then reboot) and try again.")
            state["phase"] = "error"
            save_state(state)
            remove_tryboot()
            return
        at_log(f"{step_label(freq, ovd)} did not boot")
        set_stage(state, "continuing", BOOT_DELAY)
        time.sleep(BOOT_DELAY)
        if (load_state() or {}).get("phase") == "pending":
            finish_step(load_state(), False, "no boot", None)
        return

    at_log(f"Booted {step_label(freq, ovd)}. Stress test in {BOOT_DELAY}s ({cancel_hint})")
    set_stage(state, "starting", BOOT_DELAY)
    time.sleep(BOOT_DELAY)
    state = load_state()
    if not state or state.get("phase") != "pending":
        return
    at_log("CPU set for the test: " + cpu_full_speed_for_test(freq))
    core_v = read_pmic().get("core_v")
    if core_v:
        at_log(f"Core voltage now {core_v:.3f} V")
    state["phase"] = "running"
    set_stage(state, "stress", state["minutes"] * 60)
    result = run_stress(state["minutes"] * 60, state["max_temp"])
    if result is None:
        at_log("Cancelled. Reboot to return to your normal settings.")
        return
    finish_step(load_state() or state, *result)


def finish_step(state, passed, reason, peak):
    i = state["index"]
    freq, ovd = current_step(state)
    state["results"].append({"freq": freq, "ovd": ovd, "passed": passed,
                             "reason": reason, "peak_temp": peak})
    peak_txt = f", peak {peak:.1f} °C" if peak else ""
    at_log(f"{step_label(freq, ovd)}: {'PASS' if passed else 'FAIL'} ({reason}{peak_txt})")

    if state.get("mode") == "undervolt":
        if passed:
            state["uv_low"] = ovd
            next_step(state, freq, ovd - UV_STEP)
        else:
            finish_autotest(state)
        return

    if passed:
        state["best"] = [freq, ovd]
        nxt = next((j for j in range(i + 1, len(AUTOTEST_STEPS))
                    if AUTOTEST_STEPS[j][0] > freq), None)
    elif reason in ("unstable", "crashed", "no boot"):
        # same speed, more voltage
        j = i + 1
        nxt = j if j < len(AUTOTEST_STEPS) and AUTOTEST_STEPS[j][0] == freq else None
    else:
        nxt = None  # too hot / power problem: going higher won't help

    if nxt is not None:
        state["index"], state["step"], state["phase"] = nxt, list(AUTOTEST_STEPS[nxt]), \
            "pending"
        save_state(state)
        tryboot_step(state)
    elif not state.get("undervolt", False):
        finish_autotest(state)
    else:
        # the speed is found: now the lowest voltage that's still stable at it
        freq, ovd = state["best"] or (BOARD["top"], 0)
        state["mode"], state["uv_base"] = "undervolt", [freq, ovd]
        at_log(f"Fastest stable speed: {step_label(freq, ovd)}"
               + ("" if state["best"] else " (no overclock was stable: the normal speed)")
               + ". Now looking for the lowest stable voltage at it")
        next_step(state, freq, ovd - UV_STEP)


def next_step(state, freq, ovd):
    """Test (freq, ovd) next, unless it's below the lowest voltage or already failed."""
    failed = any(r["freq"] == freq and r["ovd"] <= ovd and not r["passed"]
                 for r in state["results"])
    if ovd < UV_LOWEST or failed:
        finish_autotest(state)
        return
    state["step"], state["phase"] = [freq, ovd], "pending"
    save_state(state)
    tryboot_step(state)


def save_custom_plan(freq, ovd):
    plan = {"desc": f"Found by auto test: {_speed(freq)}, {ovd / 1000:+g} mV.",
            "governor": "ondemand", "max_freq_mhz": freq, "over_voltage_delta": ovd,
            "fan": SWEET_FAN, "color": "#66bb6a",
            "warn": freq > BOARD["top"] or ovd > 0}
    if ovd < 0:
        plan["undervolt"] = True
    os.makedirs(os.path.dirname(CUSTOM_PLANS), exist_ok=True)
    try:
        with open(CUSTOM_PLANS) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    data[SWEET_SPOT] = plan
    with open(CUSTOM_PLANS, "w") as f:
        json.dump(data, f, indent=1)
    PLANS[SWEET_SPOT] = dict(plan, fan=[tuple(x) for x in plan["fan"]])


def remove_tryboot():
    try:
        os.remove(tryboot_path())
    except OSError:
        pass


def finish_autotest(state):
    state["phase"] = "done"
    state["finished"] = time.strftime("%Y-%m-%d %H:%M")
    remove_tryboot()
    if state.get("uv_low") is not None:
        # the lowest stable voltage plus a margin, never above what the speed needed
        freq, base = state["uv_base"]
        ovd = min(base, state["uv_low"] + UV_MARGIN)
        at_log(f"Lowest stable voltage: {step_label(freq, state['uv_low'])}; with a "
               f"{UV_MARGIN // 1000} mV safety margin: {step_label(freq, ovd)}")
        state["best"] = [freq, ovd]
    elif state.get("mode") == "undervolt":
        at_log("No lower voltage was stable: the voltage stays as it was")
    if state.get("best"):
        freq, ovd = state["best"]
        save_custom_plan(freq, ovd)
        write_config(SWEET_SPOT)
        at_log(f"SWEET SPOT: {step_label(freq, ovd)}. Saved as plan '{SWEET_SPOT}' "
               "and set as your plan.")
    else:
        at_log("Nothing better than the normal settings was stable. Your current plan "
               "was kept.")
    save_state(state)
    at_log("Rebooting into your normal settings")
    os.sync()
    subprocess.run(["reboot"])


def _burn_worker(seconds, q):
    """Fallback load when stress-ng isn't installed: repeat a fixed calculation
    and report if the answer ever changes (a sign of an unstable CPU)."""
    import hashlib
    import math
    try:
        os.nice(10)
    except OSError:
        pass

    def block():
        h = b"pi5-energyplan"
        for _ in range(20000):
            h = hashlib.sha256(h).digest()
        x = 0.0
        for i in range(1, 30000):
            x += math.sqrt(i) * math.sin(i)
        return h.hex() + repr(x)

    ref = block()
    q.put(("ref", ref))
    end = time.time() + seconds
    while time.time() < end:
        if block() != ref:
            q.put(("err", None))
            return


def open_watchdog():
    """The hardware watchdog: once open, the Pi resets if we stop writing to it."""
    try:
        return open("/dev/watchdog", "wb", buffering=0)
    except OSError:
        return None


def close_watchdog(wd):
    if wd:
        try:
            wd.write(b"V")  # "magic close": stop the watchdog cleanly
            wd.close()
        except OSError:
            pass


def run_stress(seconds, max_temp, still=None, wd=None):
    """Load every core. Returns (passed, reason, peak_temp), or None if cancelled.
    `still()` says whether to go on (default: the sweet spot test is running).
    `wd`: a watchdog the caller holds open (it stays open)."""
    own_wd = wd is None
    if own_wd:
        wd = open_watchdog()           # resets the Pi if we freeze
        if wd is None:
            at_log("Hardware watchdog not available: if it freezes, hold the power "
                   "button to turn it off, then press it again")
    if still is None:
        def still():
            return (load_state() or {}).get("phase") == "running"

    peak, ng, procs, q, refs = 0.0, None, [], None, set()
    use_ng = shutil.which("stress-ng") is not None
    try:
        if use_ng:
            ng = subprocess.Popen(["nice", "-n", "10", "stress-ng", "--cpu", "0",
                                   "--cpu-method", "all", "--verify",
                                   "--timeout", f"{seconds}s"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            import multiprocessing as mp
            q = mp.Queue()
            procs = [mp.Process(target=_burn_worker, args=(seconds, q), daemon=True)
                     for _ in range(os.cpu_count() or 4)]
            for p in procs:
                p.start()

        end = time.time() + seconds
        while True:
            time.sleep(2)
            if wd:
                wd.write(b"1")
            t = cpu_temp_c()
            if t is not None:
                peak = max(peak, t)
            bits = throttle_bits() or 0
            if bits & 0x10001:
                return False, "power", peak
            if (t is not None and t >= max_temp) or bits & 0xE:
                return False, "too hot", peak
            if q is not None:
                while not q.empty():
                    kind, val = q.get_nowait()
                    if kind == "err":
                        return False, "unstable", peak
                    refs.add(val)
                if len(refs) > 1:
                    return False, "unstable", peak
            if not still():
                return None
            if use_ng:
                if ng.poll() is not None:
                    if ng.returncode != 0:
                        return False, "unstable", peak
                    break
                if time.time() > end + 120:
                    break
            elif time.time() >= end:
                break
        cur = as_int(read(CPU0 + "/scaling_cur_freq"), 0) // 1000
        return True, f"stable, ran at {cur} MHz", peak
    finally:
        if ng and ng.poll() is None:
            ng.terminate()
        for p in procs:
            if p.is_alive():
                p.terminate()
        if own_wd:
            close_watchdog(wd)


def cancel_autotest():
    remove_tryboot()
    st = load_state()
    if st and st.get("phase") in ("pending", "running"):
        st["phase"] = "cancelled"
        save_state(st)
        at_log("Test cancelled by user")
    print("Sweet spot test cancelled. config.txt was never changed by the test.\n"
          "If the Pi is in a test boot right now, reboot to return to normal.")


# --------------------------------------------------------------------------- #
#  Fail-safe: settings that could stop the Pi from starting are tried once first
#
#  Overclocks, voltage changes (also undervolts) and speeds below the normal
#  lowest only take effect at boot, and if they're wrong the Pi doesn't start.
#  So they go into tryboot.txt, not config.txt, and the Pi reboots with
#  "reboot '0 tryboot'": the firmware uses tryboot.txt for that ONE boot. That
#  boot also starts the hardware watchdog (kernel_watchdog_timeout). The boot
#  service then keeps the watchdog fed, waits a little and runs a short stress
#  test. If everything is fine, the settings are written to config.txt and kept.
#  If the Pi hangs while starting, or during the check, the watchdog resets it,
#  and the next boot is a normal one: your previous settings, and the trial is
#  marked as failed. If it hangs before Linux starts (no watchdog yet), hold the
#  power button until it turns off and press it again: same result.
# --------------------------------------------------------------------------- #
TRIAL_STATE = STATE_DIR + "/trial.json"
TRIAL_WATCHDOG_S = 180      # s: the firmware's watchdog until our service takes it over
TRIAL_SETTLE_S = 20         # s after the boot service starts, before the check
TRIAL_STRESS_S = 90         # s of stress test on every core
TRIAL_MAX_TEMP = 85


def plan_risks(p):
    """What in this plan could stop the Pi from starting (empty: nothing)."""
    risks = []
    if p.get("max_freq_mhz", 0) > BOARD["top"]:
        risks.append("CPU overclock")
    volt = p.get("over_voltage_delta") or p.get("over_voltage")
    if volt:
        risks.append("undervolt" if volt < 0 else "extra voltage")
    if p.get("arm_freq_min"):
        risks.append("CPU below its normal lowest speed")
    if BOARD["gpu"]:
        top, low = plan_gpu(p)
        if (top or V3D_DEFAULT) > V3D_DEFAULT or p.get("gpu_freq"):
            risks.append("GPU overclock")
        if min(x for x in (top, low, V3D_MIN_DEFAULT) if x) < V3D_MIN_DEFAULT:
            risks.append("GPU below its normal lowest speed")
    return risks


def current_block():
    text = read(config_path(), "") or ""
    m = re.search(re.escape(BLOCK_START) + r".*?" + re.escape(BLOCK_END) + r"\n?", text,
                  flags=re.S)
    return m.group(0) if m else None


def config_has_block(name):
    """True if config.txt already has exactly this plan: it started with it before."""
    return (current_block() or "").strip() == build_block(name).strip()


def load_trial():
    try:
        with open(TRIAL_STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_trial(st):
    os.makedirs(STATE_DIR, exist_ok=True)
    tmp = TRIAL_STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, TRIAL_STATE)
    os.sync()


def trial_log(msg):
    """The trial's story goes into the same log as the sweet spot test."""
    at_log(f"[trial] {msg}")


def start_trial(name, risks):
    write_config(name, target=tryboot_path(), watchdog=True)
    save_trial({"plan": name, "phase": "pending", "risks": risks, "time": time.time()})
    trial_log(f"{name} ({', '.join(risks)}) is waiting for its trial boot")
    return [f"{name} has {', '.join(risks)}: to be safe it's tried once first, config.txt "
            "isn't changed yet. Reboot to try it (the window asks; or "
            "sudo pi5_energyplan.py --trial-reboot). If the Pi starts and passes a 2-minute "
            "check, it's kept. If it hangs, it restarts by itself with your previous "
            "settings (or hold the power button until it turns off, then press it again)."]


def running_on_battery():
    """True while an X120x UPS runs the Pi from its batteries."""
    if not BOARD["ups"] or not ups_status()[0]:
        return False
    b = Battery().read()
    return bool(b["ok"] and b["ac"] == 0)


def trial_reboot():
    st = load_trial()
    if not st or st.get("phase") != "pending":
        raise RuntimeError("No settings are waiting for a trial boot")
    if running_on_battery():
        raise RuntimeError("the Pi runs on battery: plug in the adapter first (a test boot "
                           "with a stress test could run the battery empty)")
    if not os.path.exists(tryboot_path()):
        raise RuntimeError("The trial settings are gone: choose the plan again")
    st["phase"], st["rebooted"] = "rebooting", time.time()
    save_trial(st)
    trial_log(f"Rebooting to try {st['plan']} (one-time boot)")
    os.sync()
    subprocess.run(["reboot", "0 tryboot"])


def trial_skip():
    """--trial-skip: write the settings waiting for their trial to config.txt now."""
    st = load_trial()
    if not st or st.get("phase") != "pending":
        raise RuntimeError("No settings are waiting for a trial boot")
    name = st["plan"]
    if name not in PLANS or PLANS[name].get("empty"):
        raise RuntimeError(f"The plan '{name}' is gone")
    path = write_config(name)
    remove_tryboot()
    st["phase"], st["ended"] = "skipped", time.time()
    save_trial(st)
    trial_log(f"{name} written to config.txt without a trial boot (skipped by the user)")
    return [f"{name} saved to {path} without testing. Reboot to use it. If the Pi won't "
            "start, replace the pi5-energyplan block in config.txt with [all] on another "
            "computer."] + CONFIG_NOTES


def cancel_trial(quiet=False):
    st = load_trial()
    if not st or st.get("phase") not in ("pending", "rebooting", "running"):
        if not quiet:
            print("No trial boot is waiting")
        return
    at = load_state()
    if not (at and at.get("phase") in ("pending", "running")):
        remove_tryboot()
    st["phase"] = "cancelled"
    save_trial(st)
    trial_log(f"Trial of {st['plan']} cancelled")
    if not quiet:
        print(f"Trial of {st['plan']} cancelled: config.txt keeps your current settings.")


def trial_failed(st, reason):
    remove_tryboot()
    st["phase"], st["reason"], st["ended"] = "failed", reason, time.time()
    save_trial(st)
    trial_log(f"{st['plan']} NOT kept: {reason}. Your previous settings are in use.")


def trial_boot(st):
    """Called at boot when the Pi started with the trial settings (tryboot). If
    anything goes wrong here, the watchdog isn't closed: it resets the Pi, and the
    next boot uses the normal settings."""
    name = st["plan"]
    wd = open_watchdog()            # keep the firmware's watchdog fed from now on

    def still():
        return (load_trial() or {}).get("phase") == "running"

    if name not in PLANS or PLANS[name].get("empty"):
        trial_failed(st, "the plan is gone")
        close_watchdog(wd)
        subprocess.run(["reboot"])
        return
    st["phase"], st["booted"] = "running", time.time()
    st["check_ends"] = time.time() + TRIAL_SETTLE_S + TRIAL_STRESS_S
    save_trial(st)
    trial_log(f"Started with {name}. Checking it for {TRIAL_SETTLE_S + TRIAL_STRESS_S} s"
              + ("" if wd else " (no hardware watchdog: if it hangs, hold the power "
                 "button until it turns off, then press it again)"))
    for line in apply_live(name, by="trial boot"):
        print(f"[{name}] {line}")
    end = time.time() + TRIAL_SETTLE_S
    while time.time() < end:
        if wd:
            wd.write(b"1")
        time.sleep(2)
    if not still():
        close_watchdog(wd)
        return                         # cancelled: the next boot is a normal one
    result = run_stress(TRIAL_STRESS_S, TRIAL_MAX_TEMP, still=still, wd=wd)
    if result is None:
        close_watchdog(wd)
        return
    passed, reason, peak = result
    peak_txt = f", peak {peak:.1f} °C" if peak else ""
    if passed:
        write_config(name)
        remove_tryboot()
        st["phase"], st["ended"] = "kept", time.time()
        save_trial(st)
        close_watchdog(wd)
        trial_log(f"{name} passed ({reason}{peak_txt}): saved to config.txt and kept")
        return
    trial_failed(st, f"the check failed: {reason}{peak_txt}")
    close_watchdog(wd)
    trial_log("Rebooting into your previous settings")
    os.sync()
    subprocess.run(["reboot"])


def trial_summary():
    """One line for --status and the window, or None if there's nothing to say."""
    st = load_trial()
    if not st:
        return None
    phase, name = st.get("phase"), st.get("plan")
    if phase == "pending":
        return f"{name} waits for its trial boot (reboot to try it)"
    if phase == "rebooting":
        return f"{name}: rebooting to try it"
    if phase == "running":
        left = int((st.get("check_ends") or 0) - time.time())
        return f"{name} on trial: checking it" + \
            (f", {left // 60}:{left % 60:02d} left" if left > 0 else "")
    recent = time.time() - (st.get("ended") or 0) < 24 * 3600
    if phase == "failed" and recent:
        return f"{name} NOT kept: {st.get('reason')}. Your previous settings are in use."
    if phase == "kept" and recent:
        return f"{name} passed its trial boot and is kept"
    return None


# --------------------------------------------------------------------------- #
#  Wake-on-LAN: turn the Pi on from another device with a "magic packet"
#  It needs an Ethernet cable (not Wi-Fi) and an Ethernet chip that stays powered
#  and listening after shutdown. ethtool says what the chip supports; the window
#  shows the details a Wake-on-LAN app needs.
# --------------------------------------------------------------------------- #
WOL_SERVICE = "pi5-wake-on-lan.service"
WOL_UNIT_PATH = "/etc/systemd/system/" + WOL_SERVICE
NET = "/sys/class/net"


def ethernet_iface():
    """The wired network interface (eth0 / end0), or None."""
    try:
        names = sorted(os.listdir(NET))
    except OSError:
        return None
    wired = [n for n in names if n != "lo" and not os.path.exists(f"{NET}/{n}/wireless")
             and not n.startswith(("wl", "docker", "veth", "br", "virbr", "tun", "tap"))
             and read(f"{NET}/{n}/address")]
    return next((n for n in wired if n.startswith(("eth", "end", "en"))), None)


def wol_info():
    """What a Wake-on-LAN app needs, and what this Ethernet chip can do."""
    import ipaddress
    import socket
    iface = ethernet_iface()
    info = {"iface": iface, "mac": None, "ip": None, "broadcast": None,
            "host": socket.gethostname(), "supports": None, "now": None,
            "cable": None, "ethtool": bool(shutil.which("ethtool"))}
    if not iface:
        return info
    info["mac"] = read(f"{NET}/{iface}/address")
    info["cable"] = read(f"{NET}/{iface}/carrier") == "1"
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", "dev", iface],
                             capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/(\d+)(?: brd (\d+\.\d+\.\d+\.\d+))?", out)
    if m:
        info["ip"] = m.group(1)
        info["broadcast"] = m.group(3) or str(ipaddress.ip_network(
            f"{m.group(1)}/{m.group(2)}", strict=False).broadcast_address)
    if info["ethtool"]:
        try:
            out = subprocess.run(["ethtool", iface], capture_output=True, text=True,
                                 timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        sup = re.search(r"Supports Wake-on:\s*(\w+)", out)
        now = re.search(r"^\s*Wake-on:\s*(\w+)", out, re.M)
        info["supports"] = sup.group(1) if sup else ""
        info["now"] = now.group(1) if now else ""
    return info


def wol_summary(i=None):
    """One line for the window and --status."""
    i = i or wol_info()
    if not i["iface"]:
        return "no Ethernet port found"
    if not i["ethtool"]:
        return "can't check: install ethtool (sudo apt install ethtool)"
    if "g" not in (i["supports"] or ""):
        return f"not supported by this Ethernet chip ({i['iface']})"
    return ("on" if "g" in (i["now"] or "") else "off") + f" · {i['iface']} · {i['mac']}"


def wol_text():
    """--wol: the details to type into a Wake-on-LAN app."""
    i = wol_info()
    if not i["iface"]:
        return "No Ethernet port found: Wake-on-LAN needs a network cable."
    lines = ["Wake-on-LAN: put these in the app (e.g. \"Wake On Lan\" on Android / iOS)",
             f"  Name / host  : {i['host']}",
             f"  MAC address  : {i['mac']}",
             f"  IP address   : {i['ip'] or '? (no IPv4 address on ' + i['iface'] + ')'}"
             + ("   (give the Pi a fixed address in your router)" if i["ip"] else ""),
             f"  Broadcast    : {i['broadcast'] or '255.255.255.255'}",
             "  Port         : 9 (UDP)   (some apps use 7: both work)",
             "",
             f"Status: {wol_summary(i)}"]
    if i["cable"] is False:
        lines.append(f"Note: no cable is plugged into {i['iface']}. Wake-on-LAN only works "
                     "over a cable, not Wi-Fi.")
    if i["ethtool"] and "g" not in (i["supports"] or ""):
        lines.append("This Ethernet chip can't wake the Pi with a magic packet "
                     f"(ethtool: \"Supports Wake-on: {i['supports'] or 'nothing'}\"). "
                     "Alternatives: the X1202's or the Pi's power button, or a scheduled "
                     "wake-up with the Pi's clock: echo +3600 | sudo tee "
                     "/sys/class/rtc/rtc0/wakealarm, then shut down.")
    else:
        lines.append("It wakes the Pi only if the Ethernet chip keeps power after shutdown: "
                     "set UPS settings → \"After shutdown, the Pi's 5 V outputs\" to "
                     "\"Stay on\", shut down, then try the app once.")
    return "\n".join(lines)


def set_wol(on):
    """--wol on|off (root): turn Wake-on-LAN on (kept at every boot) or off."""
    i = wol_info()
    if not i["iface"]:
        raise RuntimeError("no Ethernet port found: Wake-on-LAN needs a network cable")
    if not i["ethtool"]:
        raise RuntimeError("ethtool is missing: sudo apt install ethtool")
    if on and "g" not in (i["supports"] or ""):
        raise RuntimeError(f"this Ethernet chip ({i['iface']}) can't wake the Pi with a "
                           f"magic packet (ethtool: \"Supports Wake-on: "
                           f"{i['supports'] or 'nothing'}\")")
    r = subprocess.run(["ethtool", "-s", i["iface"], "wol", "g" if on else "d"],
                       capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        raise RuntimeError("ethtool: " + ((r.stderr or r.stdout).strip() or
                                          f"failed (code {r.returncode})"))
    if on:      # ethtool's setting is lost at reboot: set it again at every boot
        unit = (f"[Unit]\nDescription=Wake-on-LAN for {i['iface']} (Pi 5 Energy Plan)\n"
                "After=network.target\n\n[Service]\nType=oneshot\n"
                f"ExecStart={shutil.which('ethtool')} -s {i['iface']} wol g\n\n"
                "[Install]\nWantedBy=multi-user.target\n")
        if read(WOL_UNIT_PATH) != unit.strip():
            write(WOL_UNIT_PATH, unit)
            subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
        subprocess.run(["systemctl", "enable", WOL_SERVICE], capture_output=True)
    else:
        subprocess.run(["systemctl", "disable", WOL_SERVICE], capture_output=True)
        if os.path.exists(WOL_UNIT_PATH):
            os.remove(WOL_UNIT_PATH)
            subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
    if shutil.which("nmcli"):   # NetworkManager: keep its own setting in line
        r = subprocess.run(["nmcli", "-t", "-g", "GENERAL.CONNECTION", "device", "show",
                            i["iface"]], capture_output=True, text=True, timeout=10)
        con = r.stdout.strip()
        if con:
            subprocess.run(["nmcli", "connection", "modify", con, "802-3-ethernet.wake-on-lan",
                            "magic" if on else "ignore"], capture_output=True, timeout=10)
    return ("Wake-on-LAN on, also after every reboot.\n\n" + wol_text()) if on else \
        "Wake-on-LAN off."


# --------------------------------------------------------------------------- #
#  Turn on by itself at a set time (Pi 5 clock wake alarm)
#  The Raspberry Pi 5's real-time clock can switch the board back on from its
#  low-power off state (about 3 mA) at a set time. The firmware needs
#  POWER_OFF_ON_HALT=1 and WAKE_ON_GPIO=0 for it (Raspberry Pi documentation, RTC).
#  An alarm only rings once, so pi5-wake-alarm.service sets the next one at every
#  boot and again at shutdown (in case the clock or the settings changed).
# --------------------------------------------------------------------------- #
WAKE_CFG = "/etc/pi5-energyplan/wake.json"
WAKE_SERVICE = "pi5-wake-alarm.service"
WAKE_UNIT_PATH = "/etc/systemd/system/" + WAKE_SERVICE
RTC_ALARM = "/sys/class/rtc/rtc0/wakealarm"
DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
WAKE_UNIT = f"""[Unit]
Description=Turn the Pi on by itself at the set time (Pi 5 Energy Plan)
After=time-sync.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/python3 {INSTALLED_SCRIPT} --wake-alarm-set
ExecStop=/usr/bin/python3 {INSTALLED_SCRIPT} --wake-alarm-set

[Install]
WantedBy=multi-user.target
"""


def load_wake_cfg():
    try:
        with open(WAKE_CFG) as f:
            c = json.load(f)
    except (OSError, ValueError):
        c = {}
    return {"enabled": bool(c.get("enabled")), "time": c.get("time", "14:00"),
            "days": c.get("days", list(range(7)))}


def validate_wake_cfg(c):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(c.get("time", "")).strip())
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ValueError("Time: HH:MM, e.g. 14:00")
    days = c.get("days", list(range(7)))
    if not isinstance(days, list) or not days or \
            any(not isinstance(d, int) or not 0 <= d <= 6 for d in days):
        raise ValueError("Days: a list of 0 (Monday) to 6 (Sunday), at least one")
    return {"enabled": bool(c.get("enabled", True)),
            "time": f"{int(m.group(1)):02d}:{m.group(2)}", "days": sorted(set(days))}


def next_wake(cfg, now=None):
    """The next time (local) the Pi should turn on, at least 2 minutes from now."""
    import datetime
    now = now or datetime.datetime.now()
    hh, mm = (int(x) for x in cfg["time"].split(":"))
    for add in range(8):
        day = (now + datetime.timedelta(days=add)).replace(hour=hh, minute=mm, second=0,
                                                           microsecond=0)
        if day.weekday() in cfg["days"] and day - now >= datetime.timedelta(minutes=2):
            return day
    return None


def days_text(days):
    if len(days) == 7:
        return "every day"
    if days == [0, 1, 2, 3, 4]:
        return "Monday to Friday"
    return ", ".join(DAY_NAMES[d] for d in days)


def set_rtc_alarm(when=None):
    """Set (a datetime) or clear (None) the clock's wake alarm."""
    write(RTC_ALARM, 0)                    # a new alarm needs the old one cleared
    if when is not None:
        write(RTC_ALARM, int(when.timestamp()))


def wake_alarm_set():
    """--wake-alarm-set (the service, at boot and at shutdown): the next alarm."""
    cfg = load_wake_cfg()
    if not cfg["enabled"]:
        set_rtc_alarm(None)
        return "Auto power-on is off"
    when = next_wake(cfg)
    set_rtc_alarm(when)
    return f"Next power-on: {when:%a %d %b %H:%M}"


def wake_summary():
    cfg = load_wake_cfg()
    if not cfg["enabled"]:
        return "off"
    when = next_wake(cfg)
    return (f"{days_text(cfg['days'])} at {cfg['time']}" +
            (f" · next: {when:%a %H:%M}" if when else ""))


def set_wake(value):
    """--wake-at HH:MM | off | JSON (root)."""
    cfg = load_wake_cfg()
    if isinstance(value, str) and value.strip().lower() in ("off", "0", "false"):
        new = dict(cfg, enabled=False)
    elif isinstance(value, dict):
        new = dict(cfg, enabled=True)    # giving a time means: turn it on
        new.update({k: v for k, v in value.items() if k in ("enabled", "time", "days")})
    else:
        new = dict(cfg, enabled=True, time=value)
    new = validate_wake_cfg(new)
    if new["enabled"]:
        if not BOARD["gpu"]:
            raise RuntimeError("turning on at a set time needs the Raspberry Pi 5's clock")
        if not os.path.exists(os.path.dirname(RTC_ALARM)):
            raise RuntimeError("no real-time clock found (/sys/class/rtc/rtc0)")
    write_json_atomic(WAKE_CFG, new)
    msgs = []
    if new["enabled"]:
        install_copy()
        if read(WAKE_UNIT_PATH) != WAKE_UNIT.strip():
            write(WAKE_UNIT_PATH, WAKE_UNIT)
            subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
        subprocess.run(["systemctl", "enable", WAKE_SERVICE], capture_output=True)
        msgs.append(f"The Pi turns on by itself {days_text(new['days'])} at {new['time']} "
                    f"(when it's off). {wake_alarm_set()}.")
        try:   # the firmware needs these for the clock to switch it on
            msgs.append(eeprom_apply({"POWER_OFF_ON_HALT": "1", "WAKE_ON_GPIO": "0"}))
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            msgs.append(f"Warning: bootloader not set ({e}). Needed: POWER_OFF_ON_HALT=1 "
                        "and WAKE_ON_GPIO=0 (sudo rpi-eeprom-config --edit).")
        if load_battery_cfg()["usb_5v_when_off"]:
            msgs.append("Note: the 5 V outputs now turn off after shutdown: the clock can "
                        "only switch the Pi on from that low-power state.")
        msgs.append("Shut it down normally (menu → Shutdown, or sudo shutdown now); it "
                    "needs power from the adapter or the X1202 while it's off. Try it once "
                    "with More… → Auto power-on → Test (2 minutes).")
    else:
        set_rtc_alarm(None)
        subprocess.run(["systemctl", "disable", WAKE_SERVICE], capture_output=True)
        if os.path.exists(WAKE_UNIT_PATH):
            os.remove(WAKE_UNIT_PATH)
            subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
        msgs.append("Auto power-on off.")
    return msgs


def wake_test(minutes=2):
    """--wake-test: shut down now and turn on again in a few minutes."""
    if not os.path.exists(os.path.dirname(RTC_ALARM)):
        raise RuntimeError("no real-time clock found (/sys/class/rtc/rtc0)")
    import datetime
    when = datetime.datetime.now() + datetime.timedelta(minutes=minutes)
    set_rtc_alarm(when)
    try:
        eeprom_apply({"POWER_OFF_ON_HALT": "1", "WAKE_ON_GPIO": "0"})
    except (OSError, RuntimeError, subprocess.SubprocessError):
        pass
    os.sync()
    subprocess.run(["shutdown", "-h", "now",
                    f"Auto power-on test: turning on again at {when:%H:%M}"])
    return f"Shutting down; it should turn on again at {when:%H:%M}"


# --------------------------------------------------------------------------- #
#  Privilege handling for the GUI
# --------------------------------------------------------------------------- #
def run_privileged(name, save_config):
    """Apply a plan, asking for the password with pkexec if needed. Returns (ok, text)."""
    if os.geteuid() == 0:
        try:
            return True, "\n".join(apply_plan(name, save_config))
        except Exception as e:  # noqa: BLE001
            return False, str(e)

    extra = ["--apply", name] + ([] if save_config else ["--no-config"])
    return run_root(extra)


def run_root(extra, timeout=180):
    """Run this script with root rights (pkexec password prompt). Returns (ok, text)."""
    me = os.path.abspath(__file__)
    args = [sys.executable, me] + extra
    if os.geteuid() == 0:
        cmd = args
    elif shutil.which("pkexec"):
        # the helper runs the installed copy: use it when that's this same program
        # (then polkit remembers the password, or doesn't ask, see install_root_helper)
        same = os.path.exists(ROOT_HELPER) and (me == INSTALLED_SCRIPT or
                                                file_sha(me) == file_sha(INSTALLED_SCRIPT))
        cmd = ["pkexec"] + ([ROOT_HELPER] + extra if same else args)
    else:
        cmd = ["sudo", "-n"] + args

    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return False, "No answer in time (was the password window closed or hidden?)"
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    if r.returncode == 0:
        return True, r.stdout.strip()
    if r.returncode in (126, 127) and cmd[0] == "pkexec":
        return False, "Password prompt cancelled or not authorized."
    return False, (r.stderr or r.stdout).strip() or f"Failed (code {r.returncode})"


# --------------------------------------------------------------------------- #
#  GUI
# --------------------------------------------------------------------------- #
BG, CARD, FG, MUTED = "#1e1f24", "#2a2c33", "#e8e8e8", "#9aa0a6"


SCROLLBAR = 18     # wide enough to drag with a finger on a touch screen


def screen_room(win):
    """Usable screen size for a window: minus the taskbar and the title bar."""
    return win.winfo_screenwidth() - 16, win.winfo_screenheight() - 80


def make_scrollable(win, footer=False, **pad):
    """Build a window's contents in the frame this returns. If the screen is too small
    for it (e.g. the 800x480 Touch Display) the window is sized to the screen and gets
    scroll bars; on a big screen it looks exactly as without.
    footer=True also returns a frame pinned below the scrolling part, for the
    buttons, so they are always visible."""
    bg = win["bg"]
    canvas = tk.Canvas(win, bg=bg, highlightthickness=0, bd=0)
    bar = {"width": SCROLLBAR, "bg": CARD, "troughcolor": bg, "activebackground": "#555",
           "highlightthickness": 0, "bd": 0, "relief": "flat"}
    vbar = tk.Scrollbar(win, orient="vertical", command=canvas.yview, **bar)
    hbar = tk.Scrollbar(win, orient="horizontal", command=canvas.xview, **bar)
    canvas.configure(yscrollcommand=vbar.set, xscrollcommand=hbar.set)
    canvas.grid(row=0, column=0, sticky="nsew")
    win.grid_rowconfigure(0, weight=1)
    win.grid_columnconfigure(0, weight=1)
    inner = tk.Frame(canvas, bg=bg, **pad)
    canvas.create_window(0, 0, window=inner, anchor="nw")
    foot = None
    if footer:
        foot = tk.Frame(win, bg=bg, padx=pad.get("padx", 0))
        foot.grid(row=2, column=0, columnspan=2, sticky="ew")

    def fit(_=None):
        w, h = inner.winfo_reqwidth(), inner.winfo_reqheight()
        room_w, room_h = screen_room(win)
        if foot is not None:
            room_h -= foot.winfo_reqheight()
        need_v = h > room_h
        need_h = w > room_w - (SCROLLBAR if need_v else 0)
        need_v = need_v or h > room_h - (SCROLLBAR if need_h else 0)
        canvas.config(width=min(w, room_w - (SCROLLBAR if need_v else 0)),
                      height=min(h, room_h - (SCROLLBAR if need_h else 0)),
                      scrollregion=(0, 0, w, h))
        if need_v:
            vbar.grid(row=0, column=1, sticky="ns")
        else:
            vbar.grid_remove()
            canvas.yview_moveto(0)
        if need_h:
            hbar.grid(row=1, column=0, sticky="ew")
        else:
            hbar.grid_remove()
            canvas.xview_moveto(0)
        win.scrolls = (need_v, need_h)
    inner.bind("<Configure>", fit)
    if foot is not None:
        foot.bind("<Configure>", fit)

    def wheel(e):
        try:
            if e.widget.winfo_toplevel() is not win or vbar.winfo_ismapped() == 0:
                return
        except (AttributeError, tk.TclError):
            return
        step = -1 if getattr(e, "num", 0) == 4 or getattr(e, "delta", 0) > 0 else 1
        canvas.yview_scroll(step * 3, "units")
    for seq in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
        win.bind_all(seq, wheel, add="+")
    win.scrolls = (False, False)
    return (inner, foot) if footer else inner


def keep_on_screen(win):
    """Move a window back inside the screen if part of it is outside."""
    win.update_idletasks()
    room_w, room_h = screen_room(win)
    x = max(0, min(win.winfo_rootx(), room_w - win.winfo_reqwidth()))
    y = max(0, min(win.winfo_rooty(), room_h - win.winfo_reqheight()))
    if (x, y) != (win.winfo_rootx(), win.winfo_rooty()):
        win.geometry(f"+{x}+{y}")


def temp_color(t):
    if t is None:
        return MUTED
    if t < 50:
        return "#66bb6a"
    if t < 65:
        return "#ffa726"
    return "#ef5350"


class App:
    HISTORY = 90  # samples (3 s each = 4.5 min)

    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Pi 5 Energy Plan")
        self.root.configure(bg=BG)
        self.history = []
        self.buttons = {}
        self.busy = False
        self.busy_task, self.busy_since = "", time.time()
        self.result = None
        self.save_var = tk.BooleanVar(value=True)
        self.battery = Battery()
        self.ups_found, self.ups_why = ups_status()
        self.root.report_callback_exception = self._show_error
        self._build()
        self.refresh()
        self.root.after(800, self.check_update)
        news = trial_summary()                 # e.g. "Custom NOT kept: …"
        if news:
            self.msg.config(text=f"Trial boot: {news}",
                            fg="#ef5350" if "NOT kept" in news else "#ffa726")
        self.root.after(300, self.serve_requests)

    def serve_requests(self):
        """Another launch (menu, panel icon) asks this window to come to the front."""
        try:
            for req, conn in take_requests(GUI_LOCK):
                try:
                    if req == "show":
                        self.show_window()
                    conn.sendall(b"ok\n")
                except OSError:
                    pass
                finally:
                    conn.close()
        finally:
            self.root.after(300, self.serve_requests)

    def show_window(self):
        """Bring the window back: un-minimise it, put it back on the screen and on
        top. Mapping it again makes the desktop raise and focus it, which a plain
        lift() doesn't do on Wayland."""
        root = self.root
        geo = root.geometry()
        root.withdraw()
        root.update_idletasks()
        root.deiconify()
        root.geometry(geo[geo.index("+"):] if "+" in geo else "")
        keep_on_screen(root)
        root.lift()
        root.attributes("-topmost", True)
        root.after(500, lambda: root.attributes("-topmost", False))
        try:
            root.focus_force()
        except tk.TclError:
            pass
        print(f"{time.strftime('%H:%M:%S')} brought to the front", file=sys.stderr)

    def check_update(self):
        me = os.path.abspath(__file__)
        if me == INSTALLED_SCRIPT or not os.path.exists(INSTALLED_SCRIPT) or \
                file_sha(me) == file_sha(INSTALLED_SCRIPT):
            return
        if installed_is_newer():
            self.msg.config(text=f"This is an older copy (version {VERSION}). Version "
                                 f"{fmt_version(version_of(INSTALLED_SCRIPT))} is installed: "
                                 "open Pi 5 Energy Plan from the menu instead.", fg="#ffa726")
            return
        self.choose("Update", [("yes", "Update the background services now"),
                               ("no", "Not now")], self.do_update,
                    text=f"This copy (version {VERSION}) differs from the one the background "
                         f"services use (version {fmt_version(version_of(INSTALLED_SCRIPT))})"
                         ". Nothing will be added twice.")

    def do_update(self, answer):
        if answer == "yes" and not self.blocked("the update", lock_during_test=False):
            self.set_busy("updating the background services")
            self.msg.config(text="Updating… (enter your password if asked)", fg=MUTED)

            def work():
                refresh_old_copies()
                if os.path.exists(AUTOSTART):
                    restart_tray()
                if os.path.exists(LAUNCHER):
                    install_launcher()
                self.result = ("Update", False) + run_root(["--update-root"], timeout=300)
            threading.Thread(target=work, daemon=True).start()
            self.root.after(200, self.poll_result)

    def choose(self, title, options, callback, anchor=None, current=None, text=None):
        """Small picker window. Used instead of Tk drop-down menus, which often
        don't open on the Raspberry Pi's Wayland desktop."""
        old = getattr(self, "chooser", None)
        if old is not None and old.winfo_exists():
            old.destroy()
        win = self.chooser = tk.Toplevel(self.root)
        win.title(title)
        win.configure(bg=BG, padx=10, pady=8)
        win.resizable(False, False)
        win.transient(self.root)
        self._label(win, title, 11, bold=True).pack(anchor="w")
        if text:
            self._label(win, text, 9, MUTED, wraplength=340, justify="left") \
                .pack(anchor="w", pady=(2, 0))
        box = tk.Frame(win, bg=BG)
        box.pack(fill="x", pady=(6, 0))

        def pick(value):
            win.destroy()
            callback(value)
        for value, label in options:
            sel = value == current
            tk.Button(box, text=("●  " if sel else "○  ") + label, anchor="w",
                      justify="left", relief="flat", bd=0, padx=10, pady=6,
                      bg="#3a5a7a" if sel else CARD, fg=FG, activebackground="#4a6a8a",
                      activeforeground=FG, font=("DejaVu Sans", 10),
                      command=lambda v=value: pick(v)).pack(fill="x", pady=1)
        tk.Button(win, text="Close", command=win.destroy, relief="flat", bg=CARD, fg=FG,
                  activebackground="#555", activeforeground=FG,
                  font=("DejaVu Sans", 9)).pack(anchor="e", pady=(8, 0), ipadx=8)
        win.bind("<Escape>", lambda _e: win.destroy())
        win.update_idletasks()
        if anchor is not None:
            x = anchor.winfo_rootx()
            y = anchor.winfo_rooty() + anchor.winfo_height()
            sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
            x = max(0, min(x, sw - win.winfo_reqwidth() - 8))
            y = max(0, min(y, sh - win.winfo_reqheight() - 40))
            win.geometry(f"+{x}+{y}")
        win.lift()
        win.focus_force()
        return win

    def picker_button(self, parent, var, width, on_click):
        """A button that shows the current value with a ▾ and opens a picker."""
        b = tk.Button(parent, text=f"{var.get()}  ▾", width=width, anchor="w",
                      relief="flat", bd=0, padx=6, pady=3, bg=CARD, fg=FG,
                      activebackground="#3a3d45", activeforeground=FG,
                      font=("DejaVu Sans", 9))
        b.config(command=lambda: on_click(b))
        var.trace_add("write", lambda *_: b.config(text=f"{var.get()}  ▾"))
        return b

    def _label(self, parent, text="", size=10, color=FG, bold=False, **kw):
        font = ("DejaVu Sans", size, "bold" if bold else "normal")
        return tk.Label(parent, text=text, bg=parent["bg"], fg=color, font=font, **kw)

    def _build(self):
        body, foot = make_scrollable(self.root, footer=True)
        self._label(body, "Pi 5 Energy Plan", 15, bold=True).pack(anchor="w", padx=14,
                                                                   pady=(6, 0))
        about = [BOARD["model"]]
        if not BOARD["fan"]:
            about.append("no fan control")
        if not BOARD["ups"]:
            about.append("no UPS")
        self._label(body, "  ·  ".join(about), 8, MUTED, wraplength=440,
                    justify="left").pack(anchor="w", padx=14, pady=(0, 6))

        # Live stats card
        card = tk.Frame(body, bg=CARD, padx=12, pady=10)
        card.pack(fill="x", padx=14)
        self.temp_lbl = self._label(card, "--.- °C", 30, bold=True)
        self.temp_lbl.grid(row=0, column=0, rowspan=6, sticky="w", padx=(0, 18))

        self.stat = {}
        rows = (("Fan",) if BOARD["fan"] else ()) + \
            ("CPU", "Governor", "Power", "Saved plan") + \
            (("Sweet spot",) if BOARD["autotest"] else ())
        for r, key in enumerate(rows):
            self._label(card, key, 9, MUTED).grid(row=r, column=1, sticky="w")
            v = self._label(card, "…", 10)
            v.grid(row=r, column=2, sticky="w", padx=(8, 0))
            self.stat[key] = v

        # Battery card (Geekworm X120x UPS): only with the UPS; on a Pi 5 without it,
        # one line saying why (e.g. I2C is off)
        if not self.ups_found:
            if BOARD["ups"]:
                note = tk.Frame(body, bg=CARD, padx=12, pady=6)
                note.pack(fill="x", padx=14, pady=(6, 0))
                self._label(note, f"No X120x UPS found: {self.ups_why}", 9, MUTED,
                            wraplength=420, justify="left").pack(anchor="w")
        else:
            self._build_battery_card(body)
        self._build_rest(body, foot)

    def _build_battery_card(self, body):
        bcard = tk.Frame(body, bg=CARD, padx=12, pady=8)
        bcard.pack(fill="x", padx=14, pady=(6, 0))
        self.bat_pct = self._label(bcard, "--%", 22, bold=True)
        self.bat_pct.grid(row=0, column=0, rowspan=3, sticky="w", padx=(0, 14))
        self.bat_bar = tk.Canvas(bcard, width=250, height=12, bg="#3a3d45",
                                 highlightthickness=0)
        self.bat_bar.grid(row=0, column=1, sticky="w", pady=(2, 4))
        self.bat_state = self._label(bcard, "Reading UPS…", 10, wraplength=290,
                                     justify="left")
        self.bat_state.grid(row=1, column=1, sticky="w")
        self.bat_eta = self._label(bcard, "", 10, MUTED)
        self.bat_eta.grid(row=2, column=1, sticky="w")
        self.bat_info = self._label(bcard, "", 8, MUTED, wraplength=420, justify="left")
        self.bat_info.grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))
        tk.Button(bcard, text="UPS settings…", command=self.open_ups_settings,
                  relief="flat", bg="#3a3d45", fg=FG, activebackground="#4a4d55",
                  activeforeground=FG, font=("DejaVu Sans", 9)) \
            .grid(row=0, column=2, rowspan=2, sticky="ne", padx=(8, 0))
        self.bat_banner = tk.Label(bcard, text="", fg="#000", font=("DejaVu Sans", 9, "bold"),
                                   wraplength=410, justify="left", padx=8, pady=4)
        self.bat_banner.grid(row=4, column=0, columnspan=3, sticky="we", pady=(6, 0))
        self.bat_banner.grid_remove()

    def _build_rest(self, body, foot):
        self.canvas = tk.Canvas(body, width=440, height=70, bg=CARD,
                                highlightthickness=0)
        self.canvas.pack(padx=14, pady=(6, 4))

        # Plan buttons
        plans = tk.Frame(body, bg=BG)
        plans.pack(fill="x", padx=14, pady=4)
        for c, head in enumerate(("Plan", "Governor", "Fan" if BOARD["fan"] else "", "")):
            self._label(plans, head, 8, MUTED).grid(row=0, column=c, sticky="w",
                                                    padx=(0 if c == 0 else 8, 0))
        self.gov_vars, self.fan_vars, self.desc_labels = {}, {}, {}
        govs = available_governors()
        for r, name in enumerate(PLANS, start=1):
            p = PLANS[name]
            b = tk.Button(plans, text=name, width=12, relief="flat", bd=0,
                          bg=CARD, fg=FG, activebackground=p["color"],
                          activeforeground="#000", font=("DejaVu Sans", 10, "bold"),
                          command=lambda n=name: self.on_plan(n))
            b.grid(row=r, column=0, sticky="w", pady=3, ipady=4)
            self.buttons[name] = b

            var = tk.StringVar(value=p["governor"])
            self.picker_button(plans, var, 12, lambda btn, n=name: self.choose(
                f"{n}: CPU governor",
                [(g, f"{g}  ·  {GOV_INFO[g]}") for g in govs],
                lambda g, n=n: self.on_governor(n, g), anchor=btn,
                current=PLANS[n]["governor"])).grid(row=r, column=1, sticky="w", padx=8)
            self.gov_vars[name] = var

            if BOARD["fan"]:
                fvar = tk.StringVar(value=fan_profile_of(p["fan"]))
                self.picker_button(plans, fvar, 8, lambda btn, n=name: self.choose(
                    f"{n}: fan profile",
                    [(f, f"{f}  ·  {fan_profile_info(f)}") for f in FAN_PROFILES],
                    lambda f, n=n: self.on_fan(n, f), anchor=btn,
                    current=fan_profile_of(PLANS[n]["fan"]))).grid(row=r, column=2,
                                                                   sticky="w")
                self.fan_vars[name] = fvar

            cell = tk.Frame(plans, bg=BG)
            cell.grid(row=r, column=3, sticky="w", padx=(8, 0))
            self.desc_labels[name] = self._label(cell, p["desc"], 9, MUTED, wraplength=170,
                                                 justify="left")
            self.desc_labels[name].pack(anchor="w")
            if name == CUSTOM:
                tk.Button(cell, text="Edit…", command=self.open_custom_editor, relief="flat",
                          bd=0, padx=8, pady=1, bg="#3a3d45", fg=FG,
                          activebackground="#4a4d55", activeforeground=FG,
                          font=("DejaVu Sans", 9)).pack(anchor="w", pady=(2, 0))

        row = tk.Frame(body, bg=BG)
        row.pack(fill="x", padx=12)
        tk.Checkbutton(row, text="Keep this plan after reboot",
                       variable=self.save_var, bg=BG, fg=FG, selectcolor=CARD,
                       activebackground=BG, activeforeground=FG,
                       font=("DejaVu Sans", 9)).pack(side="left")
        import getpass
        self.nopass_var = tk.BooleanVar(value=getpass.getuser() in no_password_users())
        tk.Checkbutton(row, text="Don't ask for my password", variable=self.nopass_var,
                       command=self.on_no_password, bg=BG, fg=FG, selectcolor=CARD,
                       activebackground=BG, activeforeground=FG,
                       font=("DejaVu Sans", 9)).pack(side="left", padx=(12, 0))

        self.msg = self._label(foot, "Pick a plan.", 9, MUTED, wraplength=440,
                               justify="left")
        self.msg.pack(anchor="w", padx=14, pady=(4, 6))

        bottom = tk.Frame(foot, bg=BG)
        bottom.pack(fill="x", padx=14, pady=(0, 12))
        actions = [("Quit", self.root.destroy), ("Reboot now", self.on_reboot)]
        if BOARD["autotest"]:
            actions.append(("Find sweet spot…", self.on_autotest))
        if BOARD["gpu"]:
            actions.append(("Power limit…", self.open_power_limit))
        actions.append(("More…", self.open_more))
        for text, cmd in actions:
            tk.Button(bottom, text=text, command=cmd, relief="flat", bg=CARD, fg=FG,
                      activebackground="#444", activeforeground=FG,
                      font=("DejaVu Sans", 9)).pack(side="right", padx=(6, 0), ipadx=6)

    # ----- live refresh -----
    def refresh(self):
        try:
            self._refresh()
        finally:   # an error once must not stop the updates for good
            self.root.after(REFRESH_MS, self.refresh)

    def _refresh(self):
        s = get_status()
        t = s["temp"]
        self.temp_lbl.config(text=f"{t:.1f} °C" if t is not None else "--.- °C",
                             fg=temp_color(t))
        if "Fan" in self.stat:
            self.stat["Fan"].config(text=fmt_fan(s))
        self.stat["CPU"].config(text=fmt_freq(s))
        gov = s["governor"] or "?"
        src = governor_source(gov)
        short = "not set since boot" if src.startswith("not set") else \
            "battery saver" if "battery saver" in src else src.split(",")[0]
        self.stat["Governor"].config(text=f"{gov} · {short}",
                                     fg="#ffa726" if short == "not set since boot" else FG)
        thr = s["throttled"] or "?"
        pw = self.power_text() if BOARD["gpu"] else ""     # Pi 5: watts and the limit
        self.stat["Power"].config(text=f"{pw} · {thr}" if pw else thr,
                                  fg="#ef5350" if thr.startswith("NOW") else
                                  "#ffa726" if "limited" in pw else FG)
        plan = s["plan"] or f"none ({DEFAULT_PLAN} at boot)"
        trial = load_trial() or {}
        phase, tname = trial.get("phase"), trial.get("plan")
        recent = time.time() - (trial.get("ended") or 0) < 24 * 3600
        extra, color = {
            "pending": (f"{tname} waits for its trial reboot", "#ffa726"),
            "rebooting": (f"{tname}: trial reboot", "#ffa726"),
            "running": (f"{tname} on trial (being checked)", "#ffa726"),
            "failed": (f"{tname} not kept: trial failed" if recent else "", "#ef5350"),
        }.get(phase, ("", FG))
        self.stat["Saved plan"].config(text=f"{plan} · {extra}" if extra else plan,
                                       fg=color if extra else FG)
        sweet = autotest_summary() if "Sweet spot" in self.stat else ""
        if sweet:
            self.stat["Sweet spot"].config(text=sweet, fg="#ffa726" if sweet.startswith(
                "TESTING") else "#ef5350" if sweet.startswith("error") else FG)
        if sweet.startswith("TESTING") and not getattr(self, "stuck_asked", False) \
                and not self.busy and autotest_stuck():
            self.stuck_asked = True
            self.choose("Sweet spot test",
                        [("resume", "Continue the test (the Pi reboots)"),
                         ("cancel", "Cancel the test"), ("later", "Leave it for now")],
                        self.on_stuck_answer,
                        text="The sweet spot test seems to have stopped.")

        for name, b in self.buttons.items():
            active = name == s["plan"]
            b.config(bg=PLANS[name]["color"] if active else CARD,
                     fg="#000" if active else FG)

        self.update_battery()

        if t is not None:
            self.history = (self.history + [t])[-self.HISTORY:]
        self.draw_graph()

    def on_stuck_answer(self, ans):
        if ans == "later" or self.blocked("the test", lock_during_test=False):
            return
        self.set_busy("continuing the sweet spot test" if ans == "resume"
                      else "cancelling the sweet spot test")
        cmd = ["--autotest-resume"] if ans == "resume" else ["--autotest-cancel"]
        threading.Thread(target=lambda: setattr(
            self, "result", ("Sweet spot test", False) + run_root(cmd)),
            daemon=True).start()
        self.root.after(200, self.poll_result)

    def update_battery(self):
        if not self.ups_found:
            return
        b = self.battery.read()
        self.bat_bar.delete("all")
        if not b["ok"]:
            self.bat_pct.config(text="--%", fg=MUTED)
            self.bat_state.config(text=b["error"], fg=MUTED)
            self.bat_eta.config(text="")
            self.bat_info.config(text="")
            self.bat_banner.grid_remove()
            return
        g = read_guard_status()
        col = battery_color(b["soc"])
        self.bat_pct.config(text=f"{b['soc']:.1f}%", fg=col)
        self.bat_bar.create_rectangle(0, 0, 250 * b["soc"] / 100, 12, fill=col, width=0)
        if g and g.get("enabled") and g["max"] < 100:   # mark the charge limit
            x = 250 * g["max"] / 100
            self.bat_bar.create_line(x, 0, x, 12, fill="#ffffff", width=2)
        icon = "⚡ " if b["charging"] else ""
        self.bat_state.config(text=f"{icon}{b['state']}",
                              fg="#ffa726" if b["on_battery"] else FG)
        self.bat_eta.config(text=b["eta"])

        pm = read_pmic()
        info = [f"Cell {b['volt']:.2f} V ({battery_health(b['volt'])})"]
        if b.get("gauge_doubt"):
            info.insert(0, f"⚠ The % doesn't fit the cell voltage (≈ {b['volt_soc']:.0f} % "
                           "by voltage): fuel gauge off, More… → Recalibrate fuel gauge")
        if pm.get("ext5v"):
            info.append(f"Pi input {pm['ext5v']:.2f} V")
        if pm.get("watts"):
            info.append(f"Pi uses {pm['watts']:.1f} W")
        if pm.get("core_v") is not None and pm.get("core_a") is not None:
            info.append(f"CPU core {pm['core_v']:.2f} V {pm['core_a']:.2f} A")
        if g and g.get("topup"):
            info.append("Charging to 100 % once")
        info.append("Protection ON" if g and g.get("enabled") else "Protection off")
        if g and g.get("enabled") and g.get("max", 100) < 100:
            info.append({"ok": "Charge stop ✓ verified", "unsupported": "Charge stop ✗",
                         }.get(g.get("charge_check"), "Charge stop: checking…"))
        if g and g.get("saver_enabled"):
            info.append("Saver ON" if g.get("saver_active") else f"Saver at {g['saver_below']} %")
        self.bat_info.config(text="  ·  ".join(info))

        text, bg = self.battery_banner(b, g)
        if text:
            self.bat_banner.config(text=text, bg=bg)
            self.bat_banner.grid()
        else:
            self.bat_banner.grid_remove()

    @staticmethod
    def battery_banner(b, g):
        """Warning levels while on battery (like qtx120x.py), plus shutdown countdown."""
        red, orange = "#ef5350", "#ffa726"
        if g and g.get("volt_high"):
            return (f"⚠ Battery at {g.get('volt', 0):.2f} V: the charger isn't stopping "
                    "when full. Unplug the adapter and check the board/cells.", red)
        if g and g.get("charge_warn") and not b["on_battery"]:
            return "⚠ " + g["charge_warn"], orange
        if g and g.get("enabled") and g.get("charge_check") == "unsupported" \
                and not b["on_battery"]:
            return ("Charging can't be paused on this board, so the max limit has no "
                    "effect. The board still stops by itself at full (4.2 V).", orange)
        if g and g.get("shutdown_pending"):
            at = g.get("shutdown_at")
            left = f" in {int(max(0, at - time.time())) // 60}:" \
                   f"{int(max(0, at - time.time())) % 60:02d}" if at else ""
            return (f"⚠ Shutting down{left}: {g['shutdown_reason']}. "
                    "Plug in power to cancel.", red)
        if not b["on_battery"]:
            return "", None
        soc = b["soc"]
        if b.get("gauge_doubt"):            # judge by the voltage instead
            soc = b.get("volt_soc", soc)
        limit = g["min"] if g and g.get("enabled") else 15
        if soc <= max(24, limit + 5):
            text, bg = "⚠ Battery critical: plug in power now", red
        elif soc <= 50:
            text, bg = "Battery approaching critical: running on backup power", orange
        else:
            text, bg = "Running on backup battery power", orange
        if g and g.get("enabled") and g.get("outage_minutes") and g.get("on_battery_since"):
            left = g["outage_minutes"] * 60 - (time.time() - g["on_battery_since"])
            if left > 0:
                when = f"{int(left)} s" if left < 60 else fmt_hours(left / 3600)
                text += f" · auto shutdown in {when} if power stays off"
        elif not (g and g.get("enabled")):
            text += " · no auto shutdown set (UPS settings)"
        if g and g.get("saver_active"):
            text += f" · Battery saver ON ({g['saver_active']})"
        elif g and g.get("saver_enabled"):
            text += f" · battery saver starts at {g['saver_below']} %"
        return text, bg

    # ----- UPS settings window -----
    def open_ups_settings(self):
        old = getattr(self, "ups_win", None)
        if old is not None and old.winfo_exists():
            old.destroy()  # Wayland often can't raise a hidden window: open a fresh one
        try:
            self._build_ups_settings()
        except Exception as e:  # noqa: BLE001 - show it instead of failing silently
            if getattr(self, "ups_win", None) is not None and self.ups_win.winfo_exists():
                self.ups_win.destroy()
            self.msg.config(text=f"✘ Couldn't open UPS settings: {type(e).__name__}: {e}",
                            fg="#ef5350")

    def _build_ups_settings(self):
        cfg = load_battery_cfg()
        top = self.ups_win = tk.Toplevel(self.root)
        top.geometry(f"+{self.root.winfo_rootx() + 30}+{max(0, self.root.winfo_rooty() - 10)}")
        top.title("UPS & battery settings")
        top.configure(bg=BG)
        top.transient(self.root)
        win, foot = make_scrollable(top, footer=True, padx=16, pady=12)  # widgets go here

        enabled = tk.BooleanVar(value=cfg["enabled"] or not os.path.exists(BATTERY_CFG))
        def step5(v, lo, hi, default):
            try:
                return int(min(hi, max(lo, round(float(v) / 5) * 5)))
            except (TypeError, ValueError):
                return default
        vmax = tk.IntVar(value=step5(cfg["max"], 50, 100, 80))
        vmin = tk.IntVar(value=step5(cfg["min"], 5, 50, 20))
        outage_lbl = dict(OUTAGE_CHOICES)
        warn_lbl = dict(WARN_CHOICES)
        def nearest(choices, value):
            keys = [k for k, _ in choices]
            v = value if isinstance(value, (int, float)) else keys[0]
            return min(keys, key=lambda k: abs(k - v))
        vout = tk.StringVar(value=outage_lbl[nearest(OUTAGE_CHOICES, cfg["outage_minutes"])])
        vwarn = tk.StringVar(value=warn_lbl[nearest(WARN_CHOICES, cfg["warn_minutes"])])

        self._label(win, "Battery protection", 13, bold=True).pack(anchor="w")
        self._label(win, "Keeping the battery between about 20 % and 80 % gives it many more "
                         "charge cycles. These settings keep working in the background, "
                         "even when this window is closed.", 9, MUTED, wraplength=380,
                    justify="left").pack(anchor="w", pady=(2, 8))
        tk.Checkbutton(win, text="Turn on battery protection", variable=enabled, bg=BG,
                       fg=FG, selectcolor=CARD, activebackground=BG, activeforeground=FG,
                       font=("DejaVu Sans", 10, "bold")).pack(anchor="w")

        def slider(title, var, lo, hi, hint):
            box = tk.Frame(win, bg=CARD, padx=10, pady=6)
            box.pack(fill="x", pady=(8, 0))
            top = tk.Frame(box, bg=CARD)
            top.pack(fill="x")
            self._label(top, title, 10).pack(side="left")
            val = self._label(top, "", 12, bold=True)
            val.pack(side="right")
            scale = tk.Scale(box, from_=lo, to=hi, resolution=5, orient="horizontal",
                             variable=var, showvalue=False, length=360, bg=CARD,
                             troughcolor="#3a3d45", highlightthickness=0, bd=0,
                             activebackground="#90caf9")
            scale.pack(fill="x")
            self._label(box, hint, 8, MUTED, wraplength=360, justify="left").pack(anchor="w")
            return val, scale

        max_val, max_scale = slider("Stop charging at", vmax, 50, 100,
                                    "80 % = longest battery life · 100 % = no limit")
        min_val, min_scale = slider("Safe shutdown when battery drops to", vmin, 5, 50,
                                    "Only when running on battery. 20 % is a good choice.")

        def menu(title, var, choices):
            row = tk.Frame(win, bg=BG)
            row.pack(fill="x", pady=(8, 0))
            self._label(row, title, 10).pack(side="left")
            labels = [label for _, label in choices]
            self.picker_button(row, var, max(len(x) for x in labels) + 1,
                               lambda btn: self.choose(
                                   title, [(x, x) for x in labels], var.set,
                                   anchor=btn, current=var.get())).pack(side="right")

        menu("If the power goes out, shut down after", vout, OUTAGE_CHOICES)
        menu("Warning before shutting down", vwarn, WARN_CHOICES)

        # POWER_OFF_ON_HALT: the Pi's 5 V outputs after it has shut down
        usb_choices = [(False, "Turn off · saves battery"), (True, "Stay on · powers USB")]
        usb_lbl = dict(usb_choices)
        vusb = tk.StringVar(value=usb_lbl[bool(cfg["usb_5v_when_off"])])
        menu("After shutdown, the Pi's 5 V outputs", vusb, usb_choices)
        self._label(win, "USB ports and GPIO 5 V pins. 'Turn off' is Geekworm's setting "
                         "(POWER_OFF_ON_HALT=1); 'Stay on' keeps USB devices powered from "
                         "the battery. Takes effect after a reboot.", 8, MUTED,
                    wraplength=380, justify="left").pack(anchor="w")

        # Fuel gauge re-estimates from the voltage
        recal_lbl = dict(GAUGE_RECAL_CHOICES)
        vrecal = tk.StringVar(value=recal_lbl.get(cfg["gauge_recal"], recal_lbl["boot"]))
        menu("Recalibrate the battery % from the voltage", vrecal, GAUGE_RECAL_CHOICES)
        self._label(win, "Only with the battery at rest for 5 minutes: plugged in and not "
                         "charging (paused by the limit, or full). Charging lifts the "
                         "voltage and the Pi's load on battery pulls it down, so both would "
                         "give a wrong %. 'Every 5 minutes' only re-estimates when the % has "
                         "drifted 5 points or more.", 8, MUTED, wraplength=380,
                    justify="left").pack(anchor="w")

        # Battery saver
        vsaver_on = tk.BooleanVar(value=cfg["saver_enabled"] or not os.path.exists(BATTERY_CFG))
        vsaver = tk.IntVar(value=step5(cfg["saver_below"], 15, 100, 50))
        saver_choices = [(n, f"{n} · {PLANS[n]['max_freq_mhz'] / 1000:.1f} GHz · "
                             f"{PLANS[n]['governor']}") for n, _ in SAVER_PLANS]
        saver_lbl = dict(saver_choices)
        vsplan = tk.StringVar(value=saver_lbl.get(cfg["saver_plan"], saver_lbl["Underclock"]))
        self._label(win, "Battery saver", 12, bold=True).pack(anchor="w", pady=(14, 0))
        tk.Checkbutton(win, text="Save power on battery so it lasts the day", variable=vsaver_on, bg=BG, fg=FG,
                       selectcolor=CARD, activebackground=BG, activeforeground=FG,
                       font=("DejaVu Sans", 10)).pack(anchor="w")
        saver_val, saver_scale = slider("Start battery saver at", vsaver, 15, 100,
                                        "100 % = as soon as the power goes out. Off again when plugged in.")
        menu("Saver mode", vsplan, saver_choices)
        self._label(win, "Underclock gives the longest runtime; Eco is a bit faster.", 8,
                    MUTED).pack(anchor="w")

        summary = self._label(win, "", 9, "#90caf9", wraplength=380, justify="left")
        summary.pack(anchor="w", pady=(10, 4))

        def refresh_summary(*_):
            # keep at least 20 % between the limits, pushing the other slider
            if vmax.get() - vmin.get() < 20:
                if refresh_summary.last == "min":
                    vmax.set(min(100, vmin.get() + 20))
                else:
                    vmin.set(max(5, vmax.get() - 20))
            max_val.config(text="no limit" if vmax.get() >= 100 else f"{vmax.get()} %")
            min_val.config(text=f"{vmin.get()} %")
            if vsaver.get() <= vmin.get():  # saver must start before the shutdown level
                vsaver.set(min(100, vmin.get() + 5))
            saver_val.config(text="when power goes out" if vsaver.get() >= 100
                             else f"{vsaver.get()} %")
            saver_scale.config(state="normal" if vsaver_on.get() else "disabled")
            plan_short = vsplan.get().split(" ·")[0]
            saver_txt = ("" if not vsaver_on.get() else
                         f" Battery saver ({plan_short}) starts "
                         + ("as soon as the power goes out." if vsaver.get() >= 100
                            else f"at {vsaver.get()} % on battery."))
            on = enabled.get()
            for w in (max_scale, min_scale):
                w.config(state="normal" if on else "disabled")
            if not on:
                summary.config(text="Protection off: charges to 100 % and never shuts down "
                                    "by itself." + saver_txt + usb_txt())
                return
            parts = [("Charges to 100 %." if vmax.get() >= 100 else
                      f"Charges to {vmax.get()} %, starts again below "
                      f"{vmax.get() - RESUME_GAP} %."),
                     f"On battery, shuts down safely at {vmin.get()} %"]
            o = [m for m, l in OUTAGE_CHOICES if l == vout.get()][0]
            if o:
                parts[-1] += f" or after {vout.get()} without power"
            parts[-1] += f", with a {vwarn.get()} warning. Plugging in cancels it."
            summary.config(text=" ".join(parts) + saver_txt + usb_txt())
        refresh_summary.last = "max"

        def touched(which):
            def cb(*_):
                refresh_summary.last = which
                refresh_summary()
            return cb
        max_scale.config(command=touched("max"))
        min_scale.config(command=touched("min"))
        saver_scale.config(command=touched("saver"))
        def usb_txt():
            return (" After shutdown, USB / 5 V stay powered." if vusb.get() == usb_lbl[True]
                    else "")
        for v in (vout, vwarn, enabled, vsaver_on, vsplan, vusb):
            v.trace_add("write", refresh_summary)
        refresh_summary()

        def recommended():
            enabled.set(True)
            vmax.set(80)
            vmin.set(20)
            vsaver_on.set(True)
            vsaver.set(50)
            vsplan.set(saver_lbl["Underclock"])
            refresh_summary()

        def save():
            new = {"enabled": enabled.get(), "max": vmax.get(), "min": vmin.get(),
                   "outage_minutes": [m for m, l in OUTAGE_CHOICES if l == vout.get()][0],
                   "warn_minutes": [m for m, l in WARN_CHOICES if l == vwarn.get()][0],
                   "saver_enabled": vsaver_on.get(), "saver_below": vsaver.get(),
                   "saver_plan": [p for p, l in saver_choices if l == vsplan.get()][0],
                   "usb_5v_when_off": vusb.get() == usb_lbl[True],
                   "gauge_recal": [k for k, l in GAUGE_RECAL_CHOICES if l == vrecal.get()][0]}
            if self.blocked("UPS settings", lock_during_test=False):
                return
            self.set_busy("saving UPS settings")
            self.msg.config(text="Saving UPS settings… (enter your password if asked)",
                            fg=MUTED)
            threading.Thread(target=lambda: setattr(
                self, "result", ("UPS settings", False) +
                run_root(["--ups-config", json.dumps(new)])), daemon=True).start()
            self.root.after(200, self.poll_result)
            top.destroy()

        g = read_guard_status()
        topup_on = bool(g and g.get("topup"))

        def topup():
            if self.blocked("charging", lock_during_test=False):
                return
            self.set_busy("changing charging")
            threading.Thread(target=lambda: setattr(
                self, "result", ("Charging", False) +
                run_root(["--charge-full", "off" if topup_on else "on"])),
                daemon=True).start()
            self.root.after(200, self.poll_result)
            top.destroy()
        if cfg["enabled"] and cfg["max"] < 100:
            row = tk.Frame(win, bg=BG)
            row.pack(fill="x", pady=(10, 0))
            tk.Button(row, text=("Stop charging to 100 %" if topup_on
                                 else "Charge to 100 % once"), command=topup,
                      relief="flat", bg=CARD, fg=FG, activebackground="#555",
                      activeforeground=FG, font=("DejaVu Sans", 9)).pack(side="left", ipadx=6)
            self._label(row, "e.g. before a trip; the limit comes back when it's full", 8,
                        MUTED).pack(side="left", padx=(8, 0))

        btns = tk.Frame(foot, bg=BG)
        btns.pack(fill="x", pady=(4, 12))
        for text, cmd, bg in (("Save", save, "#43a047"), ("Cancel", top.destroy, CARD),
                              ("Recommended (20–80 %)", recommended, CARD)):
            tk.Button(btns, text=text, command=cmd, relief="flat", bg=bg, fg=FG,
                      activebackground="#555", activeforeground=FG,
                      font=("DejaVu Sans", 9, "bold" if text == "Save" else "normal")) \
                .pack(side="right", padx=(6, 0), ipadx=6, ipady=2)
        keep_on_screen(top)

    def draw_graph(self):
        c = self.canvas
        c.delete("all")
        w, h, lo, hi = 440, 70, 30.0, 85.0

        def y(v):
            return h - 4 - (min(max(v, lo), hi) - lo) / (hi - lo) * (h - 8)

        for mark in (50, 70):
            c.create_line(0, y(mark), w, y(mark), fill="#3a3d45", dash=(2, 3))
            c.create_text(4, y(mark) - 7, text=f"{mark}°", fill=MUTED, anchor="w",
                          font=("DejaVu Sans", 7))
        if len(self.history) > 1:
            step = w / (self.HISTORY - 1)
            x0 = w - step * (len(self.history) - 1)
            pts = []
            for i, v in enumerate(self.history):
                pts += [x0 + i * step, y(v)]
            c.create_line(*pts, fill=temp_color(self.history[-1]), width=2, smooth=True)

    # ----- actions -----
    def _show_error(self, exc_type, exc, tb):
        import traceback
        traceback.print_exception(exc_type, exc, tb)
        try:
            self.msg.config(text=f"✘ Something went wrong: {exc_type.__name__}: {exc}",
                            fg="#ef5350")
        except Exception:  # noqa: BLE001
            pass

    def set_busy(self, task):
        self.busy, self.busy_task, self.busy_since = True, task, time.time()

    def blocked(self, what, lock_during_test=True):
        """Return True (and say why) if this click can't be done right now."""
        if self.busy:
            self.msg.config(text=f"⏳ Still waiting for: {self.busy_task}. If a password "
                                 "window is open, it may be hidden behind this window.",
                            fg="#ffa726")
            self.root.bell()
            self.sync_governors()
            return True
        st = load_state()
        if lock_during_test and st and st.get("phase") in ("pending", "running"):
            self.msg.config(text=f"Locked: {what} can't change while the sweet spot test is "
                                 "running, or it would spoil the test. Click 'Find sweet "
                                 "spot…' to cancel the test first.", fg="#ffa726")
            self.root.bell()
            self.sync_governors()
            return True
        return False

    def on_plan(self, name):
        if PLANS[name].get("empty"):
            self.open_custom_editor()
            return
        if self.blocked("the plan"):
            return
        if PLANS[name].get("warn") and not self.confirm_overclock(name):
            return
        self.set_busy(f"applying {name}")
        for b in self.buttons.values():
            b.config(state="disabled")
        self.msg.config(text=f"Applying {name}… (enter your password if asked)", fg=MUTED)
        save = self.save_var.get()
        threading.Thread(target=lambda: setattr(self, "result",
                         (name, save) + run_privileged(name, save)), daemon=True).start()
        self.root.after(200, self.poll_result)

    @staticmethod
    def confirm_overclock(name):
        return messagebox.askyesno(
                "Overclock",
                f"{name} raises the CPU / GPU speed or voltage.\n\n"
                "• Use the official 27 W power supply\n"
                "• Fail-safe: it's tried once first. If the Pi doesn't start or\n"
                "  isn't stable, it comes back with your current settings by itself\n"
                "  (if it stays dark, hold the power button until it turns off,\n"
                "  then press it again)\n\n"
                "Continue?")

    # ----- Custom plan editor -----
    def open_custom_editor(self):
        old = getattr(self, "custom_win", None)
        if old is not None and old.winfo_exists():
            old.destroy()
        p = PLANS[CUSTOM]
        empty = p.get("empty")
        top = self.custom_win = tk.Toplevel(self.root)
        top.title("Custom plan")
        top.configure(bg=BG)
        top.transient(self.root)
        win, foot = make_scrollable(top, footer=True, padx=16, pady=12)

        def text_of(v):
            return "" if v is None else str(v)
        vcpu = tk.StringVar(value=text_of(p["max_freq_mhz"]))
        vcpu_min = tk.StringVar(value=text_of(p.get("min_freq_mhz") or
                                              min(BOARD["low"], p["max_freq_mhz"])))
        vgpu = tk.StringVar(value=text_of(V3D_DEFAULT if empty else
                                          p.get("v3d_freq", V3D_DEFAULT)))
        vgpu_min = tk.StringVar(value=text_of(p.get("v3d_freq_min")))   # "" = default
        mv = volt_mv(p.get(VOLT_KEY, 0)) if VOLT_KEY else 0
        vvolt = tk.StringVar(value=f"{mv:g}")                           # mV, 0 = normal
        vfan = tk.StringVar(value=fan_profile_of(p["fan"]) if not empty else "Default")
        vgov = tk.StringVar(value=p["governor"])

        self._label(win, "Custom plan", 13, bold=True).pack(anchor="w")
        self._label(win, "Type the exact speeds in MHz (or use the arrows). The CPU min "
                         "speed and the governor (and fan) start right away; the rest "
                         "after a reboot.", 9, MUTED,
                    wraplength=380, justify="left").pack(anchor="w", pady=(2, 6))

        def mhz(var):
            """The number typed in a box, None if it's empty, False if it isn't one
            (whole numbers; the voltage box may have a sign)."""
            t = var.get().strip().replace("−", "-")
            if not t:
                return None
            return int(t) if re.fullmatch(r"[+-]?\d+", t) else False

        def speedbox(title, var, rng, inc, fmt, hint, unit="MHz"):
            box = tk.Frame(win, bg=CARD, padx=10, pady=6)
            box.pack(fill="x", pady=(6, 0))
            row = tk.Frame(box, bg=CARD)
            row.pack(fill="x")
            self._label(row, title, 10).pack(side="left")
            self._label(row, unit, 9, MUTED).pack(side="right", padx=(4, 0))
            typed = var.get()
            tk.Spinbox(row, textvariable=var, from_=rng[0], to=rng[1], increment=inc,
                       width=6, justify="right", bg="#3a3d45", fg=FG, insertbackground=FG,
                       buttonbackground="#3a3d45", relief="flat",
                       font=("DejaVu Sans", 11, "bold")).pack(side="right")
            var.set(typed)          # a Spinbox fills an empty box with its lowest value
            val = self._label(row, "", 9, MUTED)
            val.pack(side="right", padx=(0, 8))
            self._label(box, hint, 8, MUTED, wraplength=360, justify="left").pack(anchor="w")
            var.trace_add("write", lambda *_: refresh())

            def show():
                v = mhz(var)
                val.config(text="" if v is None or v is False else fmt(v))
            return show

        def picker(title, var, options):
            row = tk.Frame(win, bg=BG)
            row.pack(fill="x", pady=(8, 0))
            self._label(row, title, 10).pack(side="left")
            self.picker_button(row, var, max(len(v) for v, _ in options) + 2,  # value width
                               lambda btn: self.choose(title, options, var.set, anchor=btn,
                                                       current=var.get())).pack(side="right")

        low, top_speed = BOARD["low"], _speed(BOARD["top"])
        steps = ("Linux changes the CPU speed in 100 MHz steps: a speed in between runs at "
                 "the step below it (max) or above it (min).")
        show_cpu = speedbox("CPU max speed", vcpu, CPU_RANGE, 100, _speed,
                            f"{top_speed} = this Pi's normal top speed." +
                            (" Above it is an overclock." if BOARD["oc_top"] > BOARD["top"]
                             else " This model isn't overclocked here."))
        show_cpu_min = speedbox("CPU min speed", vcpu_min, CPU_RANGE, 100,
                                lambda v: _speed(v) + (" · normal" if v == low else ""),
                                f"Slowest the CPU goes when idle. {_speed(low)} = normal. "
                                "Higher feels snappier but uses more power and heat. "
                                + steps)
        show_volt = lambda: None   # noqa: E731
        if VOLT_KEY:
            vlo, vhi, vstep = VOLT_MV
            show_volt = speedbox(
                "Core voltage (CPU + GPU)", vvolt, (vlo, vhi), max(vstep, 5),
                lambda v: "normal" if v == 0 else "undervolt" if v < 0 else "overvolt",
                f"Change from the normal voltage, {vlo:+d} to {vhi:+d} mV"
                + (f" in steps of {vstep}" if vstep > 1 else "") + ". Negative = "
                "undervolt: less power and heat, but too low and the Pi freezes or won't "
                "boot, so go down in small steps and test. The CPU and the GPU share this "
                "voltage, so it's one setting for both. Applies after a reboot.", unit="mV")
        show_gpu = show_gpu_min = lambda: None   # noqa: E731
        if BOARD["gpu"]:
            show_gpu = speedbox("GPU (3D) speed", vgpu, GPU_RANGE, 10,
                                lambda v: "default" if v == V3D_DEFAULT else "",
                                f"{V3D_DEFAULT} MHz = default. Lower saves power, higher is a "
                                "GPU overclock.")
            show_gpu_min = speedbox("GPU min speed", vgpu_min, GPU_RANGE, 10,
                                    lambda v: "always full speed" if v == mhz(vgpu) else "",
                                    f"Slowest the 3D GPU goes. Empty = default "
                                    f"({V3D_MIN_DEFAULT} MHz when idle). Higher can make "
                                    "games and video smoother but uses more power.")
        if BOARD["fan"]:
            picker("Fan profile", vfan, [(f, f"{f}  ·  {fan_profile_info(f)}")
                                         for f in FAN_PROFILES])
        picker("CPU governor", vgov, [(g, f"{g}  ·  {GOV_INFO[g]}")
                                      for g in available_governors()])
        note = self._label(win, "", 9, "#ffa726", wraplength=380, justify="left")
        note.pack(anchor="w", pady=(10, 0))

        def settings():
            """The settings as --set-custom takes them; raises ValueError if wrong."""
            boxes = [("max_freq_mhz", vcpu, "CPU max speed"),
                     ("min_freq_mhz", vcpu_min, "CPU min speed")]
            if BOARD["gpu"]:
                boxes += [("v3d_freq", vgpu, "GPU speed"),
                          ("v3d_freq_min", vgpu_min, "GPU min speed")]
            c = {"fan_profile": vfan.get(), "governor": vgov.get()}
            for key, var, what in boxes:
                v = mhz(var)
                if v is False or (v is None and key != "v3d_freq_min"):
                    raise ValueError(f"{what}: type a number (MHz)")
                if v is not None:
                    c[key] = v
            if VOLT_KEY:
                v = mhz(vvolt)
                if v is False:
                    raise ValueError("Core voltage: type a number (mV), e.g. -25")
                v = v or 0
                if v % VOLT_MV[2]:
                    raise ValueError(f"Core voltage: in steps of {VOLT_MV[2]} mV on this "
                                     "Raspberry Pi")
                c[VOLT_KEY] = mv_volt(v)
            validate_custom(c)
            return c

        def volt_of(c):
            return c.get(VOLT_KEY, 0) if VOLT_KEY else 0

        def refresh(*_):
            for show in (show_cpu, show_cpu_min, show_volt, show_gpu, show_gpu_min):
                show()
            try:
                c = settings()
            except ValueError as e:
                note.config(text=f"✘ {e}", fg="#ef5350")
                return
            warn = []
            top = BOARD["top"]
            if c["max_freq_mhz"] > top or c.get("v3d_freq", 0) > V3D_DEFAULT or \
                    volt_of(c) > 0:
                warn.append("Overclock: use the official power supply and a fan.")
            if c["max_freq_mhz"] >= top + 400 and volt_of(c) <= 0:
                warn.append(f"{_speed(top + 400)} and more usually need extra voltage.")
            if volt_of(c) > 0 and c["max_freq_mhz"] <= top:
                warn.append(f"Extra voltage only makes the Pi warmer at {_speed(top)} or "
                            "less.")
            if volt_of(c) < 0:
                warn.append("Undervolt: too low and the Pi freezes, crashes under load or "
                            "won't start." + (" With an overclock it's even more likely."
                                              if c["max_freq_mhz"] > top else ""))
            if min(c["max_freq_mhz"], c["min_freq_mhz"]) < low or \
                    0 < min(c.get("v3d_freq", 999), c.get("v3d_freq_min") or 999) < \
                    V3D_MIN_DEFAULT:
                warn.append(f"Below the normal lowest speed (CPU {_speed(low)}"
                            + (f", GPU {V3D_MIN_DEFAULT} MHz" if BOARD["gpu"] else "")
                            + ") isn't officially supported by Raspberry Pi: it applies "
                            "after a reboot, and if the firmware ignores it the Pi just "
                            "runs at its normal lowest speed. It saves little power.")
            risky = c["max_freq_mhz"] > top or c.get("v3d_freq", 0) > V3D_DEFAULT or \
                volt_of(c) or min(c["max_freq_mhz"], c["min_freq_mhz"]) < low or \
                0 < min(c.get("v3d_freq", 999), c.get("v3d_freq_min") or 999) < \
                V3D_MIN_DEFAULT
            if risky:
                warn.append("Fail-safe: with 'Save and use' you can test it once first; "
                            "if the Pi doesn't start or isn't stable, it comes back with "
                            "your current settings by itself. You can also apply it "
                            "without testing.")
            note.config(text="\n".join(warn), fg="#ffa726")
        for v in (vvolt, vfan, vgov):
            v.trace_add("write", refresh)
        refresh()

        def save(use):
            try:
                c = settings()
            except ValueError as e:
                note.config(text=f"✘ {e}", fg="#ef5350")
                self.root.bell()
                return
            overclock = c["max_freq_mhz"] > BOARD["top"] or \
                c.get("v3d_freq", 0) > V3D_DEFAULT or volt_of(c) > 0
            if self.blocked("the plan" if use else "the Custom plan",
                            lock_during_test=use):
                return
            if use and overclock and not self.confirm_overclock(CUSTOM):
                return
            args = ["--set-custom", json.dumps(c)]
            save_cfg = self.save_var.get()
            if use:
                args += ["--apply", CUSTOM] + ([] if save_cfg else ["--no-config"])
            self.set_busy("saving the Custom plan")
            self.msg.config(text="Saving the Custom plan… (enter your password if asked)",
                            fg=MUTED)
            threading.Thread(target=lambda: setattr(
                self, "result", ("Custom plan", use and save_cfg) + run_root(args)),
                daemon=True).start()
            self.root.after(200, self.poll_result)
            top.destroy()

        btns = tk.Frame(foot, bg=BG)
        btns.pack(fill="x", pady=(4, 12))
        self.custom_controls = {"cpu": vcpu, "cpu_min": vcpu_min, "gpu": vgpu,
                                "gpu_min": vgpu_min, "volt": vvolt, "fan": vfan,
                                "gov": vgov, "note": note}
        for text, cmd, bg in (("Save and use", lambda: save(True), "#43a047"),
                              ("Save", lambda: save(False), CARD),
                              ("Cancel", top.destroy, CARD)):
            b = tk.Button(btns, text=text, command=cmd, relief="flat", bg=bg, fg=FG,
                          activebackground="#555", activeforeground=FG,
                          font=("DejaVu Sans", 9, "bold" if text == "Save and use" else
                                "normal"))
            b.pack(side="right", padx=(6, 0), ipadx=6, ipady=2)
            self.custom_controls[text] = b
        top.geometry(f"+{self.root.winfo_rootx() + 30}+{max(0, self.root.winfo_rooty() - 10)}")
        keep_on_screen(top)

    def on_governor(self, name, gov):
        if self.blocked("the governor"):
            return
        if gov == PLANS[name]["governor"]:
            self.msg.config(text=f"{name} already uses {gov}.", fg=MUTED)
            return
        self.gov_vars[name].set(gov)  # show the choice while saving
        self.set_busy(f"saving the {name} governor")
        self.msg.config(text=f"Setting {name} to {gov}… (enter your password if asked)",
                        fg=MUTED)
        threading.Thread(target=lambda: setattr(
            self, "result", (f"{name}: {gov}", False) +
            run_root(["--set-governor", name, gov])), daemon=True).start()
        self.root.after(200, self.poll_result)

    def on_fan(self, name, profile):
        if self.blocked("the fan profile"):
            return
        if profile == fan_profile_of(PLANS[name]["fan"]):
            self.msg.config(text=f"{name} already uses the {profile} fan.", fg=MUTED)
            return
        self.fan_vars[name].set(profile)
        self.set_busy(f"saving the {name} fan profile")
        self.msg.config(text=f"Setting {name} fan to {profile}… (enter your password if "
                             "asked)", fg=MUTED)
        threading.Thread(target=lambda: setattr(
            self, "result", (f"{name} fan: {profile}", False) +
            run_root(["--set-fan", name, profile])), daemon=True).start()
        self.root.after(200, self.poll_result)

    def sync_governors(self):
        """Show what's really saved (reverts a dropdown if saving failed)."""
        reload_plan_settings()
        for name, var in getattr(self, "gov_vars", {}).items():
            var.set(PLANS[name]["governor"])
        for name, var in getattr(self, "fan_vars", {}).items():
            var.set(fan_profile_of(PLANS[name]["fan"]))
        for name, lbl in getattr(self, "desc_labels", {}).items():
            lbl.config(text=PLANS[name]["desc"])

    def poll_result(self):
        if self.result is None:
            waited = time.time() - getattr(self, "busy_since", time.time())
            if waited > 6:
                self.msg.config(text=f"⏳ {self.busy_task[:1].upper()}{self.busy_task[1:]}… "
                                     f"{int(waited) // 60}:{int(waited) % 60:02d}. Enter your "
                                     "password in the password window (it may be behind "
                                     "this window).", fg="#ffa726")
            self.root.after(200, self.poll_result)
            return
        name, saved, ok, text = self.result
        self.result, self.busy = None, False
        show = getattr(self, "show_after", None)
        self.show_after = None
        if show:                             # e.g. the charge test: its whole output
            self.show_text(show, text if ok else f"✘ {text}")
        self.sync_governors()
        if name == "Password setting" and not ok:     # cancelled: show what's really set
            import getpass
            self.nopass_var.set(getpass.getuser() in no_password_users())
        for b in self.buttons.values():
            b.config(state="normal")
        self.msg.config(text=(f"✔ {name}\n" if ok else "✘ ") + text,
                        fg="#66bb6a" if ok else "#ef5350")
        trial = load_trial()
        if ok and trial and trial.get("phase") == "pending":
            self.choose(
                "Try it now?",
                [("try", "Test it first (safe): reboot once and check it"),
                 ("skip", "Apply now without testing, and reboot"),
                 ("later", "Later")], self.on_trial_choice,
                text=f"{trial['plan']} has {', '.join(trial.get('risks', []))}. "
                     "Tested: the Pi reboots once with it and checks it for about 2 "
                     "minutes (don't use it meanwhile); if all is fine it's kept, if not it "
                     "comes back with your current settings by itself. Without testing: "
                     "it's written to config.txt right away; if the Pi then won't start, "
                     "you have to fix config.txt on another computer.")
            return
        question = "Saved without testing.\nReboot now to use it?" \
            if name == "Applied without testing" else \
            f"{name} saved.\nReboot now to apply the full fan curve?"
        if ok and saved and messagebox.askyesno("Reboot?", question):
            self.on_reboot(confirm=False)

    def on_no_password(self):
        on = self.nopass_var.get()
        if self.blocked("the password setting", lock_during_test=False):
            self.nopass_var.set(not on)
            return
        self.set_busy("saving the password setting")
        self.msg.config(text="Enter your password one last time…" if on else
                        "Turning the password prompt back on…", fg=MUTED)

        threading.Thread(target=lambda: setattr(
            self, "result", ("Password setting", False) +
            run_root(["--no-password", "on" if on else "off"])), daemon=True).start()
        self.root.after(200, self.poll_result)

    def on_trial_choice(self, answer):
        if answer == "try":
            self.on_trial_reboot()
        elif answer == "skip":
            self.set_busy("applying without testing")
            self.msg.config(text="Applying without testing…", fg=MUTED)
            threading.Thread(target=lambda: setattr(
                self, "result", ("Applied without testing", True) +
                run_root(["--trial-skip"])), daemon=True).start()
            self.root.after(200, self.poll_result)
        else:
            self.msg.config(text="The new settings wait for their trial: choose the plan "
                                 "again when you want to try them.", fg="#ffa726")

    def on_trial_reboot(self):
        self.set_busy("rebooting for the trial")
        self.msg.config(text="Rebooting to try the new settings…", fg=MUTED)
        threading.Thread(target=lambda: setattr(
            self, "result", ("Trial boot", False) + run_root(["--trial-reboot"])),
            daemon=True).start()
        self.root.after(200, self.poll_result)

    def on_autotest(self, minutes=5, max_temp=80, undervolt=True):
        if self.blocked("the sweet spot test", lock_during_test=False):
            return
        st = load_state()
        if st and st.get("phase") in ("pending", "running"):
            if messagebox.askyesno("Sweet spot test",
                                   f"A test is running: {autotest_summary()}\n\n"
                                   "Cancel it? Your normal settings come back on reboot."):
                self.set_busy("cancelling the sweet spot test")
                threading.Thread(target=lambda: setattr(
                    self, "result", ("Sweet spot test cancelled", False) +
                    run_root(["--autotest-cancel"])), daemon=True).start()
                self.root.after(200, self.poll_result)
            return
        if not messagebox.askyesno(
                "Find sweet spot",
                "The Pi will reboot several times and stress-test each overclock\n"
                "(2.6 → 2.8 → 3.0 GHz)"
                + (", then lower voltages (undervolt, 25 mV\n"
                   "at a time) at the fastest stable speed, for less power and heat"
                   if undervolt else "") +
                f".\n{minutes} minutes per step, a step fails above {max_temp} °C.\n\n"
                "• Save your work and don't use the Pi during the test\n"
                "• Use the official 27 W power supply\n"
                "• If it freezes for more than a minute, unplug and replug power.\n"
                "  It always comes back with your normal settings.\n\n"
                "At the end the fastest speed with the lowest stable voltage\n"
                "(plus a small safety margin) is saved as the\n"
                f"'{SWEET_SPOT}' plan and turned on.\n\nStart now?"):
            return
        self.set_busy("starting the sweet spot test")
        self.msg.config(text="Starting sweet spot test… the Pi will reboot shortly.",
                        fg=MUTED)
        args = ["--autotest", "--yes", "--minutes", str(minutes), "--max-temp", str(max_temp)]
        threading.Thread(target=lambda: setattr(
            self, "result", ("Sweet spot test", False) +
            run_root(args + ([] if undervolt else ["--no-undervolt"]), timeout=900)),
            daemon=True).start()
        self.root.after(200, self.poll_result)

    def power_text(self):
        """'5.8 W · limit 6 W (CPU ≤ 1.8 GHz)' for the stats card."""
        cfg, st = load_power_cfg(), read_power_status()
        watts = st["watts"] if st and st.get("watts") else read_pmic().get("watts")
        text = f"{watts:.1f} W" if watts else "?"
        if cfg["enabled"]:
            text += f" · limit {cfg['watts']:g} W"
            if not st:
                text += " (not running)"
            elif (st.get("note") or "").startswith("paused"):
                text += " (paused for a test)"
            elif st.get("cpu_cap_mhz"):
                text += f" · limited: CPU ≤ {_speed(st['cpu_cap_mhz'])}"
        return text

    def open_power_limit(self):
        old = getattr(self, "power_win", None)
        if old is not None and old.winfo_exists():
            old.destroy()
        cfg = load_power_cfg()
        top = self.power_win = tk.Toplevel(self.root)
        top.title("Power limit")
        top.configure(bg=BG)
        top.transient(self.root)
        win, foot = make_scrollable(top, footer=True, padx=16, pady=12)
        self._label(win, "Power limit", 13, bold=True).pack(anchor="w")
        self._label(win, "Keeps the Pi's power use under the watts you choose. The CPU's "
                         "top speed is lowered and raised by itself every 2 seconds. The "
                         "GPU's speed can only change at boot: if the CPU is already at "
                         "its lowest and it's still too much, the GPU's top speed is "
                         "lowered for the next boot (and raised again later). Measured by "
                         "the Pi 5's power chip: USB devices and the fan aren't counted.",
                    9, MUTED, wraplength=380, justify="left").pack(anchor="w", pady=(2, 8))
        ven = tk.BooleanVar(value=cfg["enabled"])
        vgpu = tk.BooleanVar(value=cfg["gpu"])
        vw = tk.StringVar(value=f"{cfg['watts']:g}")
        box = tk.Frame(win, bg=CARD, padx=10, pady=8)
        box.pack(fill="x")
        tk.Checkbutton(box, text="Limit the power use", variable=ven, bg=CARD, fg=FG,
                       selectcolor=BG, activebackground=CARD, activeforeground=FG,
                       font=("DejaVu Sans", 10, "bold")).pack(anchor="w")
        row = tk.Frame(box, bg=CARD)
        row.pack(fill="x", pady=(6, 0))
        self._label(row, "Most power", 10).pack(side="left")
        self._label(row, "W", 9, MUTED).pack(side="right", padx=(4, 0))
        tk.Spinbox(row, textvariable=vw, from_=POWER_RANGE[0], to=POWER_RANGE[1],
                   increment=0.5, width=5, justify="right", bg="#3a3d45", fg=FG,
                   insertbackground=FG, buttonbackground="#3a3d45", relief="flat",
                   font=("DejaVu Sans", 11, "bold")).pack(side="right")
        vw.set(f"{cfg['watts']:g}")
        tk.Checkbutton(box, text="Also lower the GPU speed when needed (after a reboot)",
                       variable=vgpu, bg=CARD, fg=FG, selectcolor=BG, activebackground=CARD,
                       activeforeground=FG, font=("DejaVu Sans", 9)).pack(anchor="w",
                                                                         pady=(6, 0))
        self._label(box, "Idle, a Pi 5 uses about 2.5-3 W; busy at 2.4 GHz about 7-9 W. "
                         "A limit under what it needs at the lowest speeds can't be "
                         "kept.", 8, MUTED, wraplength=360, justify="left") \
            .pack(anchor="w", pady=(6, 0))
        now = self._label(win, "", 10)
        now.pack(anchor="w", pady=(10, 0))
        note = self._label(win, "", 9, "#ffa726", wraplength=380, justify="left")
        note.pack(anchor="w", pady=(4, 0))

        def live():
            if not top.winfo_exists():
                return
            st = read_power_status()
            now.config(text="Now: " + self.power_text() +
                       (f" · GPU ≤ {st['gpu_cap_mhz']} MHz from boot"
                        if st and st.get("gpu_cap_mhz") else ""))
            note.config(text=st.get("note", "") if st else "")
            top.after(2000, live)
        live()

        def save():
            try:
                c = validate_power_cfg({"enabled": ven.get(), "watts": vw.get().strip(),
                                        "gpu": vgpu.get()})
            except ValueError as e:
                note.config(text=f"✘ {e}", fg="#ef5350")
                self.root.bell()
                return
            if self.blocked("the power limit"):
                return
            args = ["--power-limit", json.dumps({k: c[k] for k in
                                                 ("enabled", "watts", "gpu")})]
            self.set_busy("saving the power limit")
            self.msg.config(text="Saving the power limit… (enter your password if asked)",
                            fg=MUTED)
            threading.Thread(target=lambda: setattr(
                self, "result", ("Power limit", False) + run_root(args)),
                daemon=True).start()
            self.root.after(200, self.poll_result)
            top.destroy()

        btns = tk.Frame(foot, bg=BG)
        btns.pack(fill="x", pady=(4, 12))
        self.power_controls = {"enabled": ven, "watts": vw, "gpu": vgpu, "now": now,
                               "note": note}
        for text, cmd, bg in (("Save", save, "#43a047"), ("Close", top.destroy, CARD)):
            b = tk.Button(btns, text=text, command=cmd, relief="flat", bg=bg, fg=FG,
                          activebackground="#555", activeforeground=FG,
                          font=("DejaVu Sans", 9, "bold" if text == "Save" else "normal"))
            b.pack(side="right", padx=(6, 0), ipadx=6, ipady=2)
            self.power_controls[text] = b
        top.geometry(f"+{self.root.winfo_rootx() + 30}+{max(0, self.root.winfo_rooty() - 10)}")
        keep_on_screen(top)

    # ----- "More…": every option of the command line, in the window -----
    def show_text(self, title, text):
        """A window with a long text (status, logs, reports) that can be copied."""
        win = tk.Toplevel(self.root)
        win.title(title)
        win.configure(bg=BG)
        win.transient(self.root)
        room_w, room_h = screen_room(win)
        lines = text.count("\n") + 1
        box = tk.Text(win, bg=CARD, fg=FG, insertbackground=FG, relief="flat", wrap="word",
                      font=("DejaVu Sans Mono", 9), padx=8, pady=6,
                      width=min(96, max(50, room_w // 8 - 4)),
                      height=min(lines + 1, max(8, room_h // 16 - 6)))
        bar = tk.Scrollbar(win, command=box.yview, width=SCROLLBAR, bg=CARD,
                           troughcolor=BG, highlightthickness=0, bd=0)
        box.config(yscrollcommand=bar.set)
        foot = tk.Frame(win, bg=BG)
        foot.pack(side="bottom", fill="x", padx=10, pady=8)
        bar.pack(side="right", fill="y")
        box.pack(side="left", fill="both", expand=True)
        box.insert("1.0", text)
        box.config(state="disabled")
        tk.Button(foot, text="Close", command=win.destroy, relief="flat", bg=CARD, fg=FG,
                  activebackground="#555", activeforeground=FG,
                  font=("DejaVu Sans", 9)).pack(side="right", ipadx=8)
        win.bind("<Escape>", lambda _e: win.destroy())
        keep_on_screen(win)
        self.text_win, self.text_box = win, box
        return win

    def run_task(self, name, args, busy, timeout=180, saved=False, show=None,
                 lock_during_test=False):
        """Run a root step of this program in the background (one password prompt, or
        none, see "Don't ask for my password"). show: a title to open the whole
        output in a text window afterwards."""
        if self.blocked(name.lower(), lock_during_test=lock_during_test):
            return
        self.set_busy(busy)
        self.show_after = show
        self.msg.config(text=f"{busy[:1].upper()}{busy[1:]}…", fg=MUTED)
        threading.Thread(target=lambda: setattr(
            self, "result", (name, saved) + run_root(args, timeout=timeout)),
            daemon=True).start()
        self.root.after(200, self.poll_result)

    def own_output(self, args):
        """This program's output for read-only options (no root needed)."""
        try:
            r = subprocess.run([sys.executable, os.path.abspath(__file__)] + args,
                               capture_output=True, text=True, errors="replace",
                               timeout=60)
            return (r.stdout + r.stderr).strip() or "(nothing)"
        except (OSError, subprocess.SubprocessError) as e:
            return f"✘ {e}"

    def open_more(self):
        old = getattr(self, "more_win", None)
        if old is not None and old.winfo_exists():
            old.destroy()
        top = self.more_win = tk.Toplevel(self.root)
        top.title("More options")
        top.configure(bg=BG)
        top.transient(self.root)
        win, foot = make_scrollable(top, footer=True, padx=16, pady=12)
        self.more_controls = ctl = {}

        def section(title, text=""):
            box = tk.Frame(win, bg=CARD, padx=10, pady=8)
            box.pack(fill="x", pady=(8, 0))
            self._label(box, title, 11, bold=True).pack(anchor="w")
            if text:
                lbl = self._label(box, text, 8, MUTED, wraplength=400, justify="left")
                lbl.pack(anchor="w", pady=(2, 0))
                ctl[title] = lbl
            return box

        def buttons(box, items):
            row = tk.Frame(box, bg=CARD)
            row.pack(fill="x", pady=(6, 0))
            for text, cmd in items:
                b = tk.Button(row, text=text, command=cmd, relief="flat", bg="#3a3d45",
                              fg=FG, activebackground="#4a4d55", activeforeground=FG,
                              font=("DejaVu Sans", 9))
                b.pack(side="left", padx=(0, 6), pady=2, ipadx=4)
                ctl[text] = b
            return row

        def number(box, title, value, lo, hi, inc, unit):
            row = tk.Frame(box, bg=CARD)
            row.pack(fill="x", pady=(4, 0))
            self._label(row, title, 9).pack(side="left")
            self._label(row, unit, 9, MUTED).pack(side="right", padx=(4, 0))
            var = tk.StringVar(value=str(value))
            tk.Spinbox(row, textvariable=var, from_=lo, to=hi, increment=inc, width=5,
                       justify="right", bg="#3a3d45", fg=FG, insertbackground=FG,
                       buttonbackground="#3a3d45", relief="flat",
                       font=("DejaVu Sans", 10, "bold")).pack(side="right")
            var.set(str(value))
            return var

        def whole(var, lo, hi, what):
            t = var.get().strip()
            if not t.isdigit() or not lo <= int(t) <= hi:
                self.msg.config(text=f"✘ {what}: {lo}-{hi}", fg="#ef5350")
                self.root.bell()
                return None
            return int(t)

        self._label(win, "More options", 13, bold=True).pack(anchor="w")
        self._label(win, f"Pi 5 Energy Plan {VERSION} · {BOARD['model']}", 9, MUTED,
                    wraplength=400, justify="left").pack(anchor="w")

        # --- status -------------------------------------------------------------
        box = section("Status", "Everything --status shows: temperature, fan, CPU, GPU, "
                                "power, plan, trial boot, battery, power limit, storage.")
        buttons(box, [("Full status", lambda: self.show_text(
            "Status", self.own_output(["--status"])))])

        # --- sweet spot test ----------------------------------------------------
        if BOARD["autotest"]:
            box = section("Sweet spot test", autotest_summary())
            vmin = number(box, "Stress test per step", 5, 1, 30, 1, "min")
            vtemp = number(box, "A step fails above", 80, 60, 90, 1, "°C")
            vuv = tk.BooleanVar(value=True)
            tk.Checkbutton(box, text="Then find the lowest stable voltage (undervolt)",
                           variable=vuv, bg=CARD, fg=FG, selectcolor=BG,
                           activebackground=CARD, activeforeground=FG,
                           font=("DejaVu Sans", 9)).pack(anchor="w", pady=(4, 0))
            ctl.update(test_minutes=vmin, test_temp=vtemp, test_undervolt=vuv)

            def start():
                m = whole(vmin, 1, 30, "Minutes per step")
                t = whole(vtemp, 60, 90, "Temperature")
                if m is not None and t is not None:
                    self.on_autotest(m, t, vuv.get())
            buttons(box, [("Start test", start),
                          ("Show log", lambda: self.show_text(
                              "Sweet spot test", self.own_output(["--autotest-status"]))),
                          ("Continue", lambda: self.run_task(
                              "Sweet spot test", ["--autotest-resume"],
                              "continuing the sweet spot test")),
                          ("Cancel test", lambda: self.run_task(
                              "Sweet spot test cancelled", ["--autotest-cancel"],
                              "cancelling the sweet spot test"))])

        # --- trial boot ---------------------------------------------------------
        box = section("Trial boot (fail-safe)", trial_summary() or
                      "Nothing is waiting. Overclock, voltage and below-normal speeds are "
                      "tried once before they're kept.")
        buttons(box, [("Test it now", lambda: self.on_trial_choice("try")),
                      ("Apply without testing", lambda: self.on_trial_choice("skip")),
                      ("Cancel trial", lambda: self.run_task(
                          "Trial cancelled", ["--trial-cancel"], "cancelling the trial"))])

        # --- battery (X120x) ----------------------------------------------------
        if self.ups_found:
            box = section("Battery (X120x)",
                          "Charge test: pauses charging and checks by the cell voltage that "
                          "it really stops (adapter plugged in, battery below 90 %).")
            vct = number(box, "Charge test length", 10, 2, 30, 1, "min")
            ctl["charge_minutes"] = vct

            def charge_test():
                m = whole(vct, 2, 30, "Charge test minutes")
                if m is not None:
                    self.run_task("Charge test", ["--charge-test", str(m)],
                                  f"testing charging for {m} minutes", timeout=m * 60 + 180,
                                  show="Charge test")
            buttons(box, [("Recalibrate fuel gauge", lambda: self.run_task(
                "Fuel gauge", ["--gauge-reset"], "recalibrating the fuel gauge",
                show="Fuel gauge"))])
            buttons(box, [("Charge test", charge_test),
                          ("Charging details", lambda: self.show_text(
                              "Charging details", self.own_output(["--charge-debug"]))),
                          ("Full UPS report", lambda: self.show_text(
                              "UPS report", monitor_report(self.battery)))])
            buttons(box, [("Battery icon in the panel", self.on_tray),
                          ("Bootloader settings", lambda: messagebox.askyesno(
                              "Bootloader settings",
                              "Set Geekworm's bootloader settings (PSU_MAX_CURRENT=5000 and "
                              "your 5 V choice)? They take effect after a reboot.")
                           and self.run_task("Bootloader settings", ["--eeprom-setup"],
                                             "saving the bootloader settings")),
                          ("Remove battery guard", lambda: messagebox.askyesno(
                              "Remove battery guard",
                              "Remove the battery guard? No charge limit, no safe shutdown "
                              "and no battery saver until you save the UPS settings again.")
                           and self.run_task("Battery guard removed", ["--uninstall-guard"],
                                             "removing the battery guard"))])

        # --- auto power-on at a set time -----------------------------------------
        if BOARD["gpu"]:
            wcfg = load_wake_cfg()
            box = section("Auto power-on", "The Pi turns on by itself at this time when "
                                           "it's off (the Pi 5's clock). Now: " +
                          wake_summary())
            row = tk.Frame(box, bg=CARD)
            row.pack(fill="x", pady=(4, 0))
            self._label(row, "Time (24 h)", 9).pack(side="left")
            vtime = tk.StringVar(value=wcfg["time"])
            tk.Entry(row, textvariable=vtime, width=6, justify="center", bg="#3a3d45",
                     fg=FG, insertbackground=FG, relief="flat",
                     font=("DejaVu Sans", 10, "bold")).pack(side="right")
            drow = tk.Frame(box, bg=CARD)
            drow.pack(fill="x", pady=(4, 0))
            vdays = []
            for d, name in enumerate(DAY_NAMES):
                v = tk.BooleanVar(value=d in wcfg["days"])
                tk.Checkbutton(drow, text=name, variable=v, bg=CARD, fg=FG, selectcolor=BG,
                               activebackground=CARD, activeforeground=FG,
                               font=("DejaVu Sans", 8)).pack(side="left")
                vdays.append(v)
            ctl.update(wake_time=vtime, wake_days=vdays)

            def wake_save():
                c = {"enabled": True, "time": vtime.get().strip(),
                     "days": [d for d, v in enumerate(vdays) if v.get()]}
                try:
                    validate_wake_cfg(c)
                except ValueError as e:
                    self.msg.config(text=f"✘ {e}", fg="#ef5350")
                    self.root.bell()
                    return
                self.run_task("Auto power-on", ["--wake-at", json.dumps(c)],
                              "saving the auto power-on", show="Auto power-on")
            buttons(box, [("Save power-on time", wake_save),
                          ("Power-on off", lambda: self.run_task(
                              "Auto power-on", ["--wake-at", "off"],
                              "turning the auto power-on off")),
                          ("Test (2 minutes)", lambda: messagebox.askyesno(
                              "Test auto power-on",
                              "Shut down now and turn on again by itself in 2 minutes?")
                           and self.run_task("Auto power-on test", ["--wake-test", "2"],
                                             "shutting down for the test"))])

        # --- Wake-on-LAN ---------------------------------------------------------
        box = section("Wake-on-LAN", "Turn the Pi on from your phone or PC with a network "
                                     "cable. Now: " + wol_summary())
        buttons(box, [("Info for the app", lambda: self.show_text(
                          "Wake-on-LAN", self.own_output(["--wol"]))),
                      ("Wake-on-LAN on", lambda: self.run_task(
                          "Wake-on-LAN", ["--wol", "on"], "turning Wake-on-LAN on",
                          show="Wake-on-LAN")),
                      ("Wake-on-LAN off", lambda: self.run_task(
                          "Wake-on-LAN", ["--wol", "off"], "turning Wake-on-LAN off"))])

        # --- storage ------------------------------------------------------------
        box = section("Storage", storage_line())
        self._label(box, "On slow storage (SD card, USB 2) with RAM to spare, keep more in "
                         "RAM: file cache, swap and /tmp.", 8, MUTED, wraplength=400,
                    justify="left").pack(anchor="w")
        buttons(box, [(f"Storage: {mode}", lambda m=mode: self.run_task(
            "Storage", ["--storage-tune", m], f"storage: {m}", show="Storage"))
            for mode in ("auto", "on", "off")])

        # --- system ---------------------------------------------------------------
        box = section("System", "Boot service: sets your plan (or Performance) at every "
                                "boot. " + ("It's on." if os.path.exists(SERVICE_PATH)
                                            else "It's off."))
        buttons(box, [("Boot service on", lambda: self.run_task(
                          "Boot service", ["--install-service", "--yes"],
                          "turning the boot service on")),
                      ("Boot service off", lambda: self.run_task(
                          "Boot service", ["--uninstall-service"],
                          "turning the boot service off"))])
        buttons(box, [("Menu entry", self.on_launcher),
                      ("Update everything", self.on_update_all)])

        tk.Button(foot, text="Close", command=top.destroy, relief="flat", bg=CARD, fg=FG,
                  activebackground="#555", activeforeground=FG,
                  font=("DejaVu Sans", 9)).pack(side="right", pady=(4, 12), ipadx=8)
        top.geometry(f"+{self.root.winfo_rootx() + 30}+{max(0, self.root.winfo_rooty() - 10)}")
        keep_on_screen(top)

    def on_update_all(self):
        """--update: the menu entry and panel icon (as you), then the system part (it
        asks for the password itself when needed)."""
        if self.blocked("the update", lock_during_test=False):
            return
        self.set_busy("updating")
        self.show_after = "Update"
        self.msg.config(text="Updating…", fg=MUTED)

        def work():
            try:
                r = subprocess.run([sys.executable, os.path.abspath(__file__), "--update"],
                                   capture_output=True, text=True, timeout=300,
                                   stdin=subprocess.DEVNULL)
                self.result = ("Update", False, r.returncode == 0,
                               (r.stdout + r.stderr).strip())
            except (OSError, subprocess.SubprocessError) as e:
                self.result = ("Update", False, False, str(e))
        threading.Thread(target=work, daemon=True).start()
        self.root.after(200, self.poll_result)

    def on_launcher(self):
        install_launcher()
        self.msg.config(text="✔ Pi 5 Energy Plan is in the menu.", fg="#66bb6a")

    def on_tray(self):
        install_tray()
        self.msg.config(text="✔ Battery icon added to the panel (starts at every login).",
                        fg="#66bb6a")

    def on_reboot(self, confirm=True):
        if confirm and not messagebox.askyesno("Reboot", "Reboot the Raspberry Pi now?"):
            return
        subprocess.Popen(["systemctl", "reboot"])

    def run(self):
        self.root.mainloop()


# --------------------------------------------------------------------------- #
#  Extras
# --------------------------------------------------------------------------- #
LAUNCHER = os.path.expanduser("~/.local/share/applications/pi5-energyplan.desktop")


def install_launcher():
    apps = os.path.dirname(LAUNCHER)
    os.makedirs(apps, exist_ok=True)
    path = LAUNCHER
    with open(path, "w") as f:
        f.write("[Desktop Entry]\nType=Application\nName=Pi 5 Energy Plan\n"
                "Comment=Switch fan and CPU energy plans\n"
                f"Exec={sys.executable} {os.path.abspath(__file__)}\n"
                "Icon=applications-system\nTerminal=false\n"
                "Categories=System;Settings;\n")
    print(f"Menu entry created: {path} (look under Preferences/System Tools)")


def fmt_version(v):
    return ".".join(map(str, v)) if v != (0,) else "an older one without a number"


def refresh_old_copies():
    """Bring older copies of this script that the menu entry / panel icon pointed at
    up to date (the old copy is kept next to it as .previous). Otherwise opening
    one later would run old code."""
    me = os.path.abspath(__file__)
    msgs = []
    for entry in (LAUNCHER, AUTOSTART):
        m = re.search(r"^Exec=.*?(\S*pi5_energyplan\.py)", read(entry, "") or "", re.M)
        old = os.path.abspath(m.group(1)) if m else None
        if not old or old in (me, INSTALLED_SCRIPT) or not os.path.isfile(old) or \
                BLOCK_START not in (read(old, "") or "") or \
                version_of(old) >= version_of(me) or not os.access(old, os.W_OK):
            continue
        shutil.copy2(old, old + ".previous")
        shutil.copy2(me, old)
        msgs.append(f"Older copy updated to version {VERSION}: {old}")
    return msgs


def install_desktop():
    """User part of an install or update: older copies updated, then the menu entry
    and panel icon pointing at this copy (each always the same single file)."""
    msgs = refresh_old_copies()
    install_launcher()
    found, why = ups_status()
    if found:
        install_tray()
    else:
        msgs.append(f"Battery icon not added: {why}")
    return msgs


def refresh_desktop():
    """User part of an update: older copies updated, and the menu entry / panel icon
    refreshed if this user has them (nothing is added that wasn't there)."""
    msgs = refresh_old_copies()
    if os.path.exists(LAUNCHER):
        install_launcher()
        msgs.append("Menu entry refreshed")
    if os.path.exists(AUTOSTART):
        install_tray()
        msgs.append("Battery icon restarted with the new version")
    return msgs


def update_root():
    """Root part of an update. Every step overwrites in place, so running it
    any number of times never adds anything twice."""
    msgs = []
    changed = False
    if os.path.exists(INSTALLED_SCRIPT) or os.path.exists(ROOT_HELPER):
        install_root_helper()
    installed = [p for p in (SERVICE_PATH, GUARD_UNIT_PATH, POWER_UNIT_PATH)
                 if os.path.exists(p)]
    if installed and installed_is_newer():
        msgs.append(f"A newer version ({fmt_version(version_of(INSTALLED_SCRIPT))}) is "
                    f"installed: this older copy ({VERSION}) was not installed")
    elif installed and install_copy():
        msgs.append(f"System copy updated to version {VERSION}: {INSTALLED_SCRIPT}")
        changed = True
    reload_needed = False
    for path, unit in ((SERVICE_PATH, SERVICE_UNIT), (GUARD_UNIT_PATH, GUARD_UNIT),
                       (POWER_UNIT_PATH, POWER_UNIT), (WAKE_UNIT_PATH, WAKE_UNIT)):
        if os.path.exists(path) and read(path) != unit.strip():
            write(path, unit)
            reload_needed = True
            msgs.append(f"Service file refreshed: {os.path.basename(path)}")
    if reload_needed:
        subprocess.run(["systemctl", "daemon-reload"])
    if os.path.exists(GUARD_UNIT_PATH) and (changed or reload_needed):
        subprocess.run(["systemctl", "try-restart", GUARD_SERVICE], capture_output=True)
        msgs.append("Battery guard restarted with the new version")
    if os.path.exists(POWER_UNIT_PATH) and (changed or reload_needed):
        subprocess.run(["systemctl", "try-restart", POWER_SERVICE], capture_output=True)
    old_pin = [f for f in OLD_CHARGE_PIN_FILES if os.path.exists(f)]
    if old_pin:
        for f in old_pin:
            os.remove(f)
        msgs.append("Old charge-pin data removed (an older version could learn it wrong); "
                    "it is checked again")
        changed = True
        if os.path.exists(GUARD_UNIT_PATH):
            subprocess.run(["systemctl", "try-restart", GUARD_SERVICE], capture_output=True)
    plan = find_plan(saved_plan() or "")
    st = load_state()
    if plan and plan_risks(PLANS[plan]) and not config_has_block(plan):
        msgs.append(f"config.txt left as it is: '{plan}' changed and needs a trial boot "
                    f"first (choose it again)")
    elif plan and not (st and st.get("phase") in ("pending", "running")):
        path = config_path()
        before = read(path, "")
        write_config(plan)
        msgs += CONFIG_NOTES
        if read(path, "") != before and not CONFIG_NOTES:
            msgs.append(f"config.txt tidied (one '{plan}' block, no duplicates)")
    return msgs or ["System part already up to date"]


def update_all():
    """User part (menu entry, panel icon) plus the root part when needed."""
    msgs = refresh_desktop()
    if any(os.path.exists(p) for p in (SERVICE_PATH, GUARD_UNIT_PATH, POWER_UNIT_PATH)) \
            or saved_plan():
        if os.geteuid() == 0:
            msgs += update_root()
        elif sys.stdin.isatty():
            r = subprocess.run(["sudo", sys.executable, os.path.abspath(__file__),
                                "--update-root"])
            if r.returncode != 0:
                msgs.append("System part not updated (sudo failed)")
        else:
            ok, text = run_root(["--update-root"])
            msgs.append(text if ok else f"System part not updated: {text}")
    return msgs or ["Nothing installed yet, nothing to update"]


CHARGE_TEST_LOG = STATE_DIR + "/charge-test.log"


def pin_level(pin):
    """'hi' / 'lo' of a GPIO, from pinctrl."""
    try:
        out = subprocess.run(["pinctrl", "get", str(pin)], capture_output=True, text=True,
                             timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return "?"
    m = re.search(r"\|\s*(hi|lo)\b", out)
    return m.group(1) if m else "?"


def charge_test(minutes=10, interval=15):
    """Does this board really stop charging when GPIO 16 is high? Pause charging for
    a while and watch the cell VOLTAGE: it rises only while current flows into the
    cells. The % isn't proof: the fuel gauge's estimate keeps rising for a while after
    charging stops. Charging is always switched back on at the end."""
    log_lines = []

    def out(line=""):
        print(line, flush=True)
        log_lines.append(line)

    bat = Battery()
    b = bat.read()
    if not b["ok"]:
        raise RuntimeError(b["error"])
    if b["ac"] != 1:
        raise RuntimeError("plug in the adapter first: the test needs mains power")
    if b["soc"] >= 90 or b["volt"] >= 4.15:
        # a full cell takes no current anyway: "stops" would prove nothing
        raise RuntimeError(
            f"the battery is full ({b['soc']:.0f} %, {b['volt']:.2f} V), so the charger has "
            "already stopped by itself and the test can't tell anything. Unplug the adapter "
            "and let the Pi run on battery until it's below 85 % (about 4.05 V), then plug "
            "the adapter back in and run the test again")
    guard_on = subprocess.run(["systemctl", "is-active", "--quiet", GUARD_SERVICE]).returncode == 0
    if guard_on:   # it sets the pin every 30 s; stopping it switches charging on
        subprocess.run(["systemctl", "stop", GUARD_SERVICE], capture_output=True)
    samples = []
    try:
        out(f"Charge test: charging paused (GPIO 16 high) for {minutes} min, "
            f"reading every {interval} s. Charging is switched back on at the end.")
        subprocess.run(["pinctrl", "set", str(CHARGE_GPIO), "op", "dh"], capture_output=True,
                       timeout=3)
        out("  time   battery   cell V   GPIO16  adapter")
        end = time.time() + minutes * 60
        while True:
            b = bat.read()
            if b["ok"]:
                samples.append((b["soc"], b["volt"]))
                out(f"  {time.strftime('%H:%M:%S')}  {b['soc']:5.1f} %  {b['volt']:.3f}    "
                    f"{pin_level(CHARGE_GPIO):5}  {'yes' if b['ac'] == 1 else 'NO'}")
                if b["ac"] != 1:
                    raise RuntimeError("the adapter was unplugged during the test")
            if time.time() >= end:
                break
            time.sleep(interval)
    finally:
        subprocess.run(["pinctrl", "set", str(CHARGE_GPIO), "ip", "pd"], capture_output=True,
                       timeout=3)
        if guard_on:
            subprocess.run(["systemctl", "start", GUARD_SERVICE], capture_output=True)
        out("Charging switched back on." + (" Battery guard restarted." if guard_on else ""))
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            write(CHARGE_TEST_LOG, "\n".join(log_lines) + "\n")
        except OSError:
            pass

    if len(samples) < 4:
        return "Too few readings for a result: run it again (at least 2 minutes)."
    volts = [v for _, v in samples]
    lowest = min(volts[:max(2, len(volts) // 3)])     # right after the pause starts
    last = sum(volts[-3:]) / 3
    soc_rise = samples[-1][0] - samples[0][0]
    verdict = (f"Result: cell voltage {lowest:.3f} → {last:.3f} V ({(last - lowest) * 1000:+.0f} mV), "
               f"battery {samples[0][0]:.1f} → {samples[-1][0]:.1f} %.\n")
    if last - lowest >= ChargeCheck.PAUSE_VRISE:
        verdict += ("STILL CHARGING with GPIO 16 high: the voltage kept rising. This board "
                    "doesn't stop charging with the pin, so a charge limit can't work on it. "
                    "(The battery guard sees this too and leaves charging to the board.)")
    elif soc_rise >= 0.5:
        verdict += ("Charging STOPS correctly: the voltage didn't rise. The % went up only "
                    "because the fuel gauge's estimate catches up after charging stops; it "
                    "settles. The charge limit works on this board.")
    else:
        verdict += "Charging STOPS correctly: the charge limit works on this board."
    try:
        with open(CHARGE_TEST_LOG, "a") as f:
            f.write(verdict + "\n")
    except OSError:
        pass
    return verdict + f"\nLog: {CHARGE_TEST_LOG}"


def charge_debug():
    """Everything needed to see why the battery is or isn't charging."""
    def run(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError) as e:
            return f"({e})"
    b = Battery().read()
    print("Battery      :", battery_line(b))
    print("Adapter (GPIO6) :", run(["pinctrl", "get", str(PLD_GPIO)]) or "?")
    print("Charge pin (GPIO16):", run(["pinctrl", "get", str(CHARGE_GPIO)]) or "?")
    print("  normal board: 'pd | lo' or 'dl | lo' = charging allowed, 'dh | hi' = paused")
    print("  Paused but the % still rises? Watch the cell voltage for 15-20 min: falling or")
    print("  flat = charging really stopped (the gauge's % lags behind); rising = still charging")
    print("Guard service:", run(["systemctl", "is-active", GUARD_SERVICE]) or "?")
    g = read_guard_status()
    if g:
        keys = ("enabled", "max", "limit", "topup", "min", "charging_allowed", "charge_check",
                "charge_probe",
                "charge_warn", "charge_note", "volt_high")
        for k in keys:
            print(f"  {k:17}: {g.get(k)}")
    else:
        print("  (guard not running or no status yet)")
    print("Learned pin data:", read(CHARGE_PIN_FILE, "(none)"))
    if os.path.exists(CHARGE_TEST_LOG):
        print("Last charge test:", (read(CHARGE_TEST_LOG, "") or "").strip().splitlines()[-1])
    else:
        print("Charge test   : not run yet (sudo pi5_energyplan.py --charge-test)")
    print("Settings     :", read(BATTERY_CFG, "(none)"))
    pm = read_pmic()
    if pm.get("ext5v"):
        print(f"Pi input     : {pm['ext5v']:.2f} V, Pi uses {pm.get('watts') or 0:.1f} W")
    print("\nLast guard messages:")
    print(run(["journalctl", "-u", GUARD_SERVICE, "-n", "25", "--no-pager", "-o", "cat"])
          or "(none, try with sudo)")


# --------------------------------------------------------------------------- #
#  Slow storage (SD card, USB 2): keep more in RAM, but only with RAM to spare,
#  so a 512 MB / 1 GB board is never made slower.
# --------------------------------------------------------------------------- #
MEMINFO, SWAPS = "/proc/meminfo", "/proc/swaps"
RAM_MIN_MB = 1500       # 2 GB boards report ~1.8-1.9 GB; 1 GB boards ~0.9 GB
SYSCTL_FILE = "/etc/sysctl.d/90-pi5-energyplan.conf"
TMP_MOUNT = "/etc/systemd/system/tmp.mount"
NO_STORAGE_TUNE = "/etc/pi5-energyplan/no-storage-tuning"
STORAGE_MARK = "# pi5-energyplan"
TMP_MOUNT_UNIT = """# pi5-energyplan: /tmp in RAM (slow storage, RAM to spare). Undo with:
#   sudo pi5_energyplan.py --storage-tune off
[Unit]
Description=Temporary Directory /tmp
ConditionPathIsSymbolicLink=!/tmp
DefaultDependencies=no
Conflicts=umount.target
Before=local-fs.target umount.target
After=swap.target

[Mount]
What=tmpfs
Where=/tmp
Type=tmpfs
Options=mode=1777,strictatime,nosuid,nodev,size=50%%,nr_inodes=1m

[Install]
WantedBy=local-fs.target
"""


def findmnt(target, field):
    try:
        return subprocess.run(["findmnt", "-n", "-o", field, target], capture_output=True,
                              text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def root_storage():
    """(what, slow) for the disk the system runs from."""
    src = findmnt("/", "SOURCE")
    dev = os.path.basename(os.path.realpath(src)) if src.startswith("/dev/") else ""
    if not dev:
        return (src or "unknown"), False
    node = os.path.realpath(f"/sys/class/block/{dev}")
    disk = os.path.basename(os.path.dirname(node)) \
        if os.path.exists(f"/sys/class/block/{dev}/partition") else dev
    if disk.startswith("mmcblk"):
        if read(f"/sys/block/{disk}/device/type") == "MMC":
            return "eMMC", False
        return "SD card", True
    if disk.startswith("nvme"):
        return "NVMe SSD", False
    if disk.startswith("sd"):
        path = os.path.realpath(f"/sys/block/{disk}/device")
        while path not in ("/", ""):
            speed = as_int(read(path + "/speed"))
            if speed:
                return ("USB 2 drive", True) if speed <= 480 else ("USB 3 drive", False)
            path = os.path.dirname(path)
        return "USB / SATA drive", False
    return disk, False


def mem_total_mb():
    m = re.search(r"MemTotal:\s+(\d+)", read(MEMINFO, "") or "")
    return int(m.group(1)) // 1024 if m else 0


def swap_kind():
    """'zram' if swap starts in RAM (Trixie's rpi-swap), 'file' / 'partition' if
    it's on the disk, 'none'."""
    names = [line.split()[0] for line in (read(SWAPS, "") or "").splitlines()[1:]
             if line.split()]
    if any("zram" in n for n in names):
        return "zram"
    if names:
        return "file" if not names[0].startswith("/dev/") else "partition"
    return "none"


def storage_plan():
    what, slow = root_storage()
    ram = mem_total_mb()
    swap = swap_kind()
    tmp_ram = findmnt("/tmp", "FSTYPE") == "tmpfs"
    plan = {"what": what, "slow": slow, "ram": ram, "swap": swap, "tmp_ram": tmp_ram,
            "tune": False, "sysctl": {}, "tmp": False, "why": ""}
    if not slow:
        plan["why"] = f"{what}: fast enough, nothing to change"
    elif ram < RAM_MIN_MB:
        plan["why"] = (f"{what} is slow, but with only {ram} MB of RAM keeping more in "
                       "RAM would make it slower: nothing changed")
    else:
        plan["tune"] = True
        plan["sysctl"]["vm.vfs_cache_pressure"] = 50     # keep the file cache longer
        if swap in ("file", "partition"):                # zram is RAM already
            plan["sysctl"]["vm.swappiness"] = 10
        plan["tmp"] = not tmp_ram or STORAGE_MARK in (read(TMP_MOUNT, "") or "")
    return plan


def storage_line():
    p = storage_plan()
    tuned = os.path.exists(SYSCTL_FILE)
    ram = f"{p['ram'] / 1024:.1f} GB RAM" if p["ram"] >= 1024 else f"{p['ram']} MB RAM"
    text = f"{p['what']}{' (slow)' if p['slow'] else ''} · {ram} · swap: {p['swap']}"
    if tuned:
        kept = ["file cache"] + (["/tmp"] if p["tmp_ram"] or p["tmp"] else []) + \
            (["swap only when needed"] if "vm.swappiness = 10" in
             (read(SYSCTL_FILE, "") or "") else [])
        return text + " · kept in RAM: " + ", ".join(kept)
    if os.path.exists(NO_STORAGE_TUNE):
        return text + " · tuning off"
    return text + ("" if p["tune"] else " · not tuned")


def storage_tune(mode="auto"):
    """auto: tune if the storage is slow and there's RAM to spare (installs call this;
    respects 'off'). on: same, and forget an earlier 'off'. off: undo and remember.
    undo: undo only (uninstall)."""
    msgs = []
    if mode in ("off", "undo"):
        changed = False
        if os.path.exists(SYSCTL_FILE):
            os.remove(SYSCTL_FILE)
            subprocess.run(["sysctl", "--system"], capture_output=True)   # distro values
            changed = True
        if STORAGE_MARK in (read(TMP_MOUNT, "") or ""):
            subprocess.run(["systemctl", "disable", "tmp.mount"], capture_output=True)
            os.remove(TMP_MOUNT)
            subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
            changed = True
        if mode == "off":
            os.makedirs(os.path.dirname(NO_STORAGE_TUNE), exist_ok=True)
            write(NO_STORAGE_TUNE, "storage tuning turned off; --storage-tune on to use it\n")
        return ["Storage tuning removed" + (" (/tmp back on disk after a reboot)"
                                            if changed else ": nothing was tuned")]
    if mode == "auto" and os.path.exists(NO_STORAGE_TUNE):
        return ["Storage tuning is off (turn it on with: --storage-tune on)"]
    if mode == "on" and os.path.exists(NO_STORAGE_TUNE):
        os.remove(NO_STORAGE_TUNE)
    p = storage_plan()
    if not p["tune"]:
        return [p["why"]] + (storage_tune("undo") if os.path.exists(SYSCTL_FILE) else [])
    body = (f"{STORAGE_MARK}: the system runs from slow storage ({p['what']}) and has "
            f"RAM to spare ({p['ram']} MB),\n# so keep more in RAM. Undo with: "
            "sudo pi5_energyplan.py --storage-tune off\n" +
            "".join(f"{k} = {v}\n" for k, v in p["sysctl"].items()))
    if read(SYSCTL_FILE) != body.strip():
        write(SYSCTL_FILE, body)
        subprocess.run(["sysctl", "-p", SYSCTL_FILE], capture_output=True)
    msgs.append(f"{p['what']} is slow and there are {p['ram']} MB of RAM: file cache kept "
                "in RAM longer" + (", swap only when really needed"
                                   if "vm.swappiness" in p["sysctl"] else
                                   f" (swap is {p['swap']}: left as it is)"))
    if p["tmp"] and read(TMP_MOUNT) != TMP_MOUNT_UNIT.strip():
        if os.path.exists(TMP_MOUNT) and STORAGE_MARK not in (read(TMP_MOUNT, "") or ""):
            msgs.append("/tmp: there's already a tmp.mount of your own, left as it is")
        else:
            write(TMP_MOUNT, TMP_MOUNT_UNIT)
            subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
            subprocess.run(["systemctl", "enable", "tmp.mount"], capture_output=True)
            msgs.append("/tmp in RAM from the next boot")
    elif p["tmp_ram"]:
        msgs.append("/tmp is already in RAM")
    return msgs


def print_status():
    s = get_status()
    t = s["temp"]
    print(f"Board       : {BOARD['model']}" + ("" if BOARD["fan"] else " · no fan control")
          + ("" if BOARD["ups"] else " · no UPS"))
    print(f"Temperature : {t:.1f} °C" if t is not None else "Temperature : ?")
    print(f"Fan         : {fmt_fan(s) if BOARD['fan'] else 'no fan control on this model'}")
    print(f"CPU         : {fmt_freq(s)}")
    print(f"Governor    : {s['governor']} ({governor_source(s['governor'])})")
    gpu = gpu_clock_mhz()
    if BOARD["gpu"]:
        print(f"GPU (3D)    : {f'{gpu} MHz' if gpu else '?'}")
    print(f"Power       : {s['throttled']}")
    print(f"Saved plan  : {s['plan'] or f'none ({DEFAULT_PLAN} is used at boot)'}")
    trial = trial_summary()
    if trial:
        print(f"Trial boot  : {trial}")
    if BOARD["autotest"]:
        print(f"Sweet spot  : {autotest_summary()}")
    found, why = ups_status()
    print(f"Battery     : {battery_line(Battery().read()) if BOARD['ups'] else why}")
    if BOARD["family"] == "pi5":
        print(f"Pi power    : {fmt_pmic(read_pmic())}")
    if BOARD["gpu"]:
        print(f"Power limit : {power_limit_line()}")
    if BOARD["gpu"]:
        print(f"Auto on     : {wake_summary()}")
    print(f"Wake-on-LAN : {wol_summary()}")
    print(f"Storage     : {storage_line()}")


def power_limit_line():
    cfg = load_power_cfg()
    if not cfg["enabled"]:
        return "off"
    st = read_power_status()
    if not st:
        return (f"{cfg['watts']:g} W, but the service isn't running "
                f"(systemctl status {POWER_SERVICE})")
    parts = [f"{cfg['watts']:g} W", f"now {st['watts']:.1f} W" if st.get("watts") else
             "power use unknown"]
    parts.append(f"CPU limited to {_speed(st['cpu_cap_mhz'])}" if st.get("cpu_cap_mhz")
                 else "CPU at the plan's speed")
    if st.get("gpu_cap_mhz"):
        parts.append(f"GPU limited to {st['gpu_cap_mhz']} MHz")
    return " · ".join(parts) + (f" ({st['note']})" if st.get("note") else "")


def fmt_pmic(pm):
    parts = []
    if pm.get("ext5v"):
        parts.append(f"input {pm['ext5v']:.2f} V")
    if pm.get("watts"):
        parts.append(f"uses {pm['watts']:.1f} W")
    if pm.get("core_v") is not None and pm.get("core_a") is not None:
        parts.append(f"CPU core {pm['core_v']:.3f} V {pm['core_a']:.2f} A")
    return " · ".join(parts) or "? (vcgencmd pmic_read_adc not available)"


def monitor_report(bat):
    """Full UPS + Pi report, like Geekworm's qtx120xTerminal.py but read-only:
    it never changes charging or schedules a shutdown (the battery guard does that)."""
    b, g, s = bat.read(), read_guard_status(), get_status()
    out = [time.strftime("==== X120x UPS ====================  %H:%M:%S")]
    if not b["ok"]:
        out.append(f"UPS          : {b['error']}")
    else:
        out.append(f"Battery      : {b['soc']:.1f} % ({battery_health(b['volt'])}) · "
                   f"{b['volt']:.3f} V per cell")
        out.append(f"State        : {b['state']}" + (f" · {b['eta']}" if b["eta"] else ""))
        out.append("Mains power  : " + {1: "OK (adapter connected)",
                                         0: "LOST, running on battery"}.get(
                                             b["ac"], "unknown (GPIO 6 not readable)"))
        if not g:
            charge = "board default (battery guard not running)"
        elif g.get("charging_allowed") is False:
            charge = f"paused at the {g['max']}% limit"
        else:
            charge = "allowed" + (" (charging to 100 % once)" if g.get("topup") else
                                  f", limit {g['max']}%" if g.get("enabled") and
                                  g["max"] < 100 else "")
        out.append(f"Charging     : {charge}")
        if g and g.get("enabled"):
            prot = f"on (shutdown at {g['min']}% on battery"
            if g.get("outage_minutes"):
                prot += f", or after {dict(OUTAGE_CHOICES).get(g['outage_minutes'], '?')}" \
                        " without power"
            out.append(f"Protection   : {prot})")
        else:
            out.append("Protection   : off (no auto shutdown)")
        warn = App.battery_banner(b, g)[0]
        if warn:
            out.append(f"WARNING      : {warn}")
    t = s["temp"]
    out += ["==== Raspberry Pi 5 ===============",
            f"Pi power     : {fmt_pmic(read_pmic())}",
            f"CPU          : {f'{t:.1f} °C' if t is not None else '? °C'} · {fmt_freq(s)} · "
            f"{s['governor'] or '?'}",
            f"GPU (3D)     : {gpu_clock_mhz() or '?'} MHz",
            f"Fan          : {fmt_fan(s)}",
            f"Power        : {s['throttled'] or '?'}",
            f"Plan         : {s['plan'] or 'none'}"]
    return "\n".join(out)


def monitor(interval):
    bat = Battery()
    tty = sys.stdout.isatty()
    try:
        while True:
            report = monitor_report(bat)
            print(("\033[H\033[2J" if tty else "") + report + "\n", flush=True)
            time.sleep(interval)
    except KeyboardInterrupt:
        pass


def main():
    ap = argparse.ArgumentParser(description="Energy plans for Raspberry Pi 5 + Active Cooler")
    ap.add_argument("--apply", metavar="PLAN", help="apply a plan (needs sudo)")
    ap.add_argument("--no-config", action="store_true",
                    help="with --apply: change live settings only, don't edit config.txt")
    ap.add_argument("--list", action="store_true", help="list plans")
    ap.add_argument("--status", action="store_true", help="show temperature, fan, CPU")
    ap.add_argument("--install-launcher", action="store_true",
                    help="add a desktop menu entry for the GUI")
    ap.add_argument("--install-service", action="store_true",
                    help="restore the saved plan (or Performance) at every boot (sudo)")
    ap.add_argument("--uninstall-service", action="store_true",
                    help="stop restoring the plan at boot (needs sudo)")
    ap.add_argument("--uninstall-guard", action="store_true",
                    help="remove the UPS battery guard service (needs sudo)")
    ap.add_argument("--autotest", action="store_true",
                    help="find the highest stable overclock, then the lowest stable "
                         "voltage at it (reboots several times)")
    ap.add_argument("--no-password", choices=["on", "off"],
                    help="on: the window stops asking you for your password for its own "
                         "settings (only from your desktop session); off: it asks again "
                         "(sudo)")
    ap.add_argument("--trial-reboot", action="store_true",
                    help="reboot once with the settings waiting for their trial boot "
                         "(overclock, voltage, speeds below normal); kept only if the Pi "
                         "starts and passes a short check (sudo)")
    ap.add_argument("--trial-skip", action="store_true",
                    help="write the settings waiting for their trial boot to config.txt "
                         "now, without testing (sudo)")
    ap.add_argument("--trial-cancel", action="store_true",
                    help="drop the settings waiting for their trial boot (sudo)")
    ap.add_argument("--no-trial", action="store_true",
                    help="with --apply: write overclock / voltage settings to config.txt "
                         "right away, without the fail-safe trial boot (sudo)")
    ap.add_argument("--no-undervolt", action="store_true",
                    help="with --autotest: only the speed, don't look for a lower voltage")
    ap.add_argument("--minutes", type=int, default=5,
                    help="with --autotest: stress test minutes per step (default 5)")
    ap.add_argument("--max-temp", type=int, default=80,
                    help="with --autotest: fail a step above this °C (default 80)")
    ap.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    ap.add_argument("--autotest-status", action="store_true",
                    help="show sweet spot test progress and results")
    ap.add_argument("--autotest-cancel", action="store_true",
                    help="stop a running sweet spot test")
    ap.add_argument("--autotest-resume", action="store_true",
                    help="continue a sweet spot test that stopped (reboots)")
    ap.add_argument("--charge-debug", action="store_true",
                    help="show why the battery is or isn't charging")
    ap.add_argument("--charge-test", nargs="?", type=int, const=10, metavar="MINUTES",
                    help="pause charging for 10 min and check the board really stops "
                         "charging (sudo, adapter plugged in)")
    ap.add_argument("--battery", action="store_true",
                    help="live battery readout in the terminal (every 3 s)")
    ap.add_argument("--monitor", nargs="?", type=float, const=3, metavar="SECONDS",
                    help="full UPS and Pi report in the terminal, refreshed every 3 s")
    ap.add_argument("--wake-at", metavar="HH:MM|off|JSON",
                    help="Pi 5: turn on by itself at this time (every day; JSON "
                         '\'{"time": "14:00", "days": [0,1,2,3,4]}\' for some days, '
                         "0 = Monday); off = never (sudo)")
    ap.add_argument("--wake-test", nargs="?", type=int, const=2, metavar="MINUTES",
                    help="shut down now and turn on again in 2 minutes, to try it (sudo)")
    ap.add_argument("--wake-alarm-set", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--wol", nargs="?", const="info", choices=["info", "on", "off"],
                    help="Wake-on-LAN: show what to put in a Wake-on-LAN app (info), or "
                         "turn it on / off (sudo)")
    ap.add_argument("--gauge-reset", action="store_true",
                    help="X120x: the battery %% doesn't fit the LEDs / the cell voltage: let "
                         "the fuel gauge estimate it again from the voltage (sudo)")
    ap.add_argument("--charge-full", choices=("on", "off"),
                    help="charge to 100 %% once, ignoring the limit until full (sudo)")
    ap.add_argument("--tray", action="store_true", help="run the panel battery icon")
    ap.add_argument("--install-tray", action="store_true",
                    help="add the battery icon to the panel and start it at login")
    ap.add_argument("--install-desktop", action="store_true",
                    help="menu entry + panel icon, and update older copies they used")
    ap.add_argument("--refresh-desktop", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--version", action="store_true", help="print the version")
    ap.add_argument("--storage-tune", choices=("auto", "on", "off", "undo"),
                    help="slow storage (SD card, USB 2) + 2 GB RAM or more: keep more in "
                         "RAM; off undoes it (sudo)")
    ap.add_argument("--detect-sh", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--ups-config", metavar="JSON",
                    help='battery limits, e.g. \'{"enabled":true,"min":20,"max":80}\' (sudo)')
    ap.add_argument("--set-governor", nargs=2, metavar=("PLAN", "GOVERNOR"),
                    help="choose the CPU governor a plan uses (sudo)")
    ap.add_argument("--set-custom", metavar="JSON",
                    help='fill in the Custom plan (sudo), e.g. \'{"max_freq_mhz": 2600, '
                         '"min_freq_mhz": 1800, "v3d_freq": 1000, "v3d_freq_min": 800, '
                         '"over_voltage_delta": 25000, "fan_profile": "Strong", "governor": '
                         '"ondemand"}\' (min_freq_mhz / v3d_freq_min: lowest CPU / GPU speed; '
                         'leave them out for the normal lowest); add --apply Custom to use it')
    ap.add_argument("--power-limit", metavar="WATTS|off|JSON",
                    help="Pi 5: keep the Pi's power use under WATTS (2-30); the CPU speed "
                         "follows right away, the GPU's after a reboot. off = no limit. "
                         'JSON: \'{"watts": 6, "gpu": false}\' (gpu: also lower the GPU '
                         "speed, default on) (sudo)")
    ap.add_argument("--power-limit-run", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--set-fan", nargs=2, metavar=("PLAN", "PROFILE"),
                    help=f"choose a plan's fan profile: {', '.join(FAN_PROFILES)} (sudo)")
    ap.add_argument("--eeprom-setup", action="store_true",
                    help="set Geekworm's bootloader settings: PSU_MAX_CURRENT=5000 and "
                         "POWER_OFF_ON_HALT (from --usb-5v-when-off, default 1) (sudo)")
    ap.add_argument("--usb-5v-when-off", choices=("on", "off"),
                    help="keep the Pi's 5 V outputs (USB, GPIO 5 V) on when it is shut down, "
                         "or turn them off to save battery (sets POWER_OFF_ON_HALT; sudo)")
    ap.add_argument("--update", action="store_true",
                    help="after replacing this file: refresh everything it installed, "
                         "without adding anything twice")
    ap.add_argument("--update-root", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--battery-guard", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--boot", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.set_custom:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        try:
            print("\n".join(set_custom(json.loads(args.set_custom),
                                        reapply=not args.apply)))
        except (ValueError, OSError, subprocess.CalledProcessError) as e:
            sys.exit(f"Error: {e}")
        if not args.apply:
            return
    if args.set_governor or args.set_fan or args.update_root:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        try:
            if args.update_root:
                print("\n".join(update_root()))
            elif args.set_fan:
                print(set_plan_fan(*args.set_fan))
            else:
                print(set_plan_governor(*args.set_governor))
        except (ValueError, OSError, subprocess.CalledProcessError) as e:
            sys.exit(f"Error: {e}")
        return
    if args.update:
        for line in update_all():
            print(line)
        return

    if args.power_limit is not None or args.power_limit_run:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        if args.power_limit_run:
            if not single_instance("pi5-energyplan-power"):
                sys.exit("The power limit is already running")
            power_limit_run()
            return
        value = args.power_limit.strip()
        try:
            for line in set_power_limit(json.loads(value) if value.startswith("{")
                                        else value):
                print(line)
        except (ValueError, RuntimeError, OSError) as e:
            sys.exit(f"Error: {e}")
        return

    if args.ups_config or args.battery_guard:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        if args.battery_guard:
            # never two guards driving the charge pin / scheduling shutdowns
            if not single_instance("pi5-energyplan-guard"):
                sys.exit("The battery guard is already running")
            battery_guard()
            return
        try:
            print(apply_ups_config(json.loads(args.ups_config)))
        except (ValueError, OSError, subprocess.CalledProcessError) as e:
            sys.exit(f"Error: {e}")
        return

    if args.battery:
        watch_battery()
        return
    if args.monitor is not None:
        monitor(max(1.0, args.monitor))
        return
    if args.usb_5v_when_off:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        cfg = load_battery_cfg()
        cfg["usb_5v_when_off"] = args.usb_5v_when_off == "on"
        write_json_atomic(BATTERY_CFG, validate_battery_cfg(cfg))
        try:
            print(eeprom_setup(halt_only=True))
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            sys.exit(f"Error: {e}")
        return
    if args.eeprom_setup:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        try:
            print(eeprom_setup())
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            sys.exit(f"Error: {e}")
        return
    if args.wake_at is not None or args.wake_test is not None or args.wake_alarm_set:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        try:
            if args.wake_alarm_set:
                print(wake_alarm_set())
            elif args.wake_test is not None:
                print(wake_test(max(1, args.wake_test)))
            else:
                v = args.wake_at.strip()
                print("\n".join(set_wake(json.loads(v) if v.startswith("{") else v)))
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as e:
            sys.exit(f"Error: {e}")
        return
    if args.wol:
        if args.wol == "info":
            print(wol_text())
            return
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        try:
            print(set_wol(args.wol == "on"))
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            sys.exit(f"Error: {e}")
        return
    if args.gauge_reset:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        try:
            print(gauge_reset())
        except (OSError, RuntimeError) as e:
            sys.exit(f"Error: {e}")
        return
    if args.charge_full:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        try:
            print(set_topup(args.charge_full == "on"))
        except (OSError, RuntimeError) as e:
            sys.exit(f"Error: {e}")
        return
    if args.charge_debug:
        charge_debug()
        return
    if args.charge_test is not None:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        try:
            print(charge_test(max(2, args.charge_test)))
        except (RuntimeError, OSError) as e:
            sys.exit(f"Error: {e}")
        return
    if args.tray:
        for _ in range(10):  # an old icon may still be closing after an update
            if single_instance("pi5-energyplan-tray"):
                break
            time.sleep(0.5)
        else:
            sys.exit("Battery icon is already running")
        run_tray()
        return
    if args.install_tray:
        install_tray()
        return
    if args.install_desktop or args.refresh_desktop:
        for line in (install_desktop() if args.install_desktop else refresh_desktop()):
            print(line)
        return
    if args.version:
        print(VERSION)
        return
    if args.detect_sh:     # for install.sh: what this board has
        import shlex
        found, _ = ups_status()
        for k, v in (("BOARD_MODEL", BOARD["model"]), ("BOARD_FAMILY", BOARD["family"]),
                     ("HAS_FAN", int(BOARD["fan"])), ("HAS_UPS", int(found)),
                     ("UPS_POSSIBLE", int(BOARD["ups"]))):
            print(f"{k}={shlex.quote(str(v))}")
        return
    if args.storage_tune:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        print("\n".join(storage_tune(args.storage_tune)))
        return

    if args.autotest_status:
        print(f"Sweet spot: {autotest_summary()}\n")
        print(read(AUTOTEST_LOG, "(no test log yet)"))
        return

    if args.autotest_resume:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        try:
            resume_autotest()
        except Exception as e:  # noqa: BLE001
            sys.exit(f"Error: {e}")
        return

    if args.install_service:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        if os.path.exists(NO_BOOT_SERVICE) and not args.yes:
            print("Boot service not added: it was removed with --uninstall-service "
                  "(add it back with --install-service --yes)")
            return
        install_service()
        print(f"Boot service on: the saved plan (or {DEFAULT_PLAN}) is set at every boot")
        return
    if args.no_password:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        try:
            print(set_no_password(args.no_password == "on"))
        except (RuntimeError, OSError) as e:
            sys.exit(f"Error: {e}")
        return
    if args.trial_reboot or args.trial_cancel or args.trial_skip:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        try:
            if args.trial_skip:
                print("\n".join(trial_skip()))
            else:
                trial_reboot() if args.trial_reboot else cancel_trial()
        except RuntimeError as e:
            sys.exit(f"Error: {e}")
        return
    if args.boot or args.uninstall_service or args.uninstall_guard or args.autotest or \
            args.autotest_cancel:
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        # stop cleanly (and release the watchdog) on shutdown / systemctl stop
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        if args.boot:
            if not single_instance("pi5-energyplan-boot"):
                sys.exit("The boot task is already running")
            boot_apply()
        elif args.uninstall_service:
            uninstall_service()
        elif args.uninstall_guard:
            uninstall_guard()
        elif args.autotest_cancel:
            cancel_autotest()
        else:
            if not args.yes:
                print("The Pi will reboot several times to test 2.6 → 3.0 GHz, then lower "
                      "voltages at the best speed"
                      f" ({args.minutes} min each, ~40-90 min total).\n"
                      "If it freezes for over a minute, unplug and replug power; it "
                      "returns to your normal settings.")
                if input("Type 'yes' to start: ").strip().lower() != "yes":
                    sys.exit("Not started")
            try:
                start_autotest(max(1, args.minutes), args.max_temp,
                               undervolt=not args.no_undervolt)
            except Exception as e:  # noqa: BLE001
                sys.exit(f"Error: {e}")
        return

    if args.list:
        for name, p in PLANS.items():
            if p.get("empty"):
                print(f"{name:12} (empty: fill it in the window, Custom → Edit…, or with "
                      "--set-custom)")
                continue
            fan = fan_profile_of(p["fan"]) if BOARD["fan"] else "-"
            print(f"{name:12} {p['governor']:12} fan {fan:8} {p['desc']}")
        return
    if args.status:
        print_status()
        return
    if args.install_launcher:
        install_launcher()
        return
    if args.apply:
        name = find_plan(args.apply)
        if not name:
            sys.exit(f"Unknown plan '{args.apply}'. Options: {', '.join(PLANS)}")
        if os.geteuid() != 0:
            sys.exit("Needs root: run with sudo")
        if PLANS[name].get("warn"):
            print(f"Overclock: {name}. Use the official 27 W supply.")
        elif PLANS[name].get("undervolt"):
            print(f"Undervolt: {name} (applies after a reboot).")
        if args.no_trial and plan_risks(PLANS[name]) and not args.no_config:
            print("No trial boot (--no-trial): if the Pi won't start, remove the "
                  "pi5-energyplan block from config.txt on another computer.")
        try:
            for line in apply_plan(name, save_config=not args.no_config,
                                   trial=not args.no_trial):
                print(line)
        except Exception as e:  # noqa: BLE001
            sys.exit(f"Error: {e}")
        return

    if tk is None:
        sys.exit("tkinter not found. Install it with: sudo apt install python3-tk")
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        sys.exit("No desktop display found. Over SSH use --status / --apply PLAN instead.")
    open_gui()


def open_gui():
    """Open the window, or bring the one that is already open to the front.
    A window that doesn't answer (stuck, or an older version) is replaced."""
    if not single_instance(GUI_LOCK, listen=True):
        why = ask_open_window()
        if why == "shown":
            print("Energy Plan is already open: brought it to the front.")
            return
        print(f"The open Energy Plan window didn't answer ({why}): opening a new one.",
              file=sys.stderr)
        if not replace_open_window():
            sys.exit("Energy Plan is already open, and it couldn't be replaced.")
    log_to_file()
    App().run()


if __name__ == "__main__":
    main()
