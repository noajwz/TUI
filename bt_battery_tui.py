#!/usr/bin/env python3
"""Terminal UI showing battery levels: this Mac's own and its Bluetooth devices' (macOS).

Three macOS tools, no network: `system_profiler` lists the Bluetooth devices and the levels of
earbuds and their case, `ioreg` has the level of devices it leaves out (a Magic Mouse, keyboard or
trackpad), matched by Bluetooth address, and `pmset` reports the Mac's battery and, with
`-g accps`, the accessories macOS shows a level for in the menu bar (a Logitech mouse, say),
matched by name.

An iPhone or iPad is out of reach of all three. If libimobiledevice is installed
(`brew install libimobiledevice`), its `ideviceinfo` reads one connected over USB, or over Wi-Fi
with "Show this iPhone when on Wi-Fi" on in Finder; without it nothing changes.
"""

import argparse
import curses
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import textwrap
import time

REFRESH_SECONDS = 5
IDEVICE_SECONDS = 30                           # how often to ask an iPhone, which changes slowly
COMMAND_TIMEOUT = 5
HOMEBREW_BINS = ("/opt/homebrew/bin", "/usr/local/bin")
LOW, MEDIUM = 20, 50                           # below these a level turns red, then yellow
MIN_BAR, MAX_BAR = 10, 30
LABEL_W = 8

BATTERY_LABELS = {
    "Main": "Battery",
    "Case": "Case",
    "Left": "Left",
    "Right": "Right",
}

# "83%; discharging; 5:05 remaining present: true", one line per internal battery
PMSET_RE = re.compile(r"InternalBattery.*?(\d+)%;\s*([^;]+);\s*([^\t\n]*?)\s*present")
# pmset -g accps: " -MX Master 3S (id=36836244)\t20%; " or "...\t96%; discharging present: true"
ACCPS_RE = re.compile(r"^\s*-(.+?) \(id=\d+\)\s+(\d+)%;\s*([a-z ]*?)\s*(?:present|;|$)", re.M)


# ---------------------------------------------------------------- reading


def run(command, text=True):
    """(stdout, error) of a command; never raises."""
    try:
        # Names can hold bytes that aren't UTF-8 (pmset mangles a curly apostrophe), so replace
        # them rather than let a device name crash the whole screen.
        out = subprocess.run(command, capture_output=True, timeout=COMMAND_TIMEOUT, check=True,
                             **({"encoding": "utf-8", "errors": "replace"} if text else {}))
        return out.stdout, None
    except subprocess.TimeoutExpired:
        return None, f"{command[0]} took longer than {COMMAND_TIMEOUT}s"
    except (subprocess.CalledProcessError, OSError) as e:
        return None, f"{command[0]} failed: {e}"


def address_key(address):
    """system_profiler writes 94:21:57:E2:09:A6 where ioreg writes 94-21-57-e2-09-a6."""
    return str(address or "").lower().replace("-", ":")


def ioreg_levels():
    """{address: percent} for the devices ioreg knows a level for; {} if it can't say."""
    out, error = run(["ioreg", "-r", "-k", "BatteryPercent", "-a"], text=False)
    if error or not out:
        return {}
    try:
        entries = plistlib.loads(out)
    except (plistlib.InvalidFileException, ValueError):
        return {}
    levels = {}
    for entry in entries if isinstance(entries, list) else []:
        percent = entry.get("BatteryPercent")
        if entry.get("DeviceAddress") and isinstance(percent, int):
            levels[address_key(entry["DeviceAddress"])] = percent
    return levels


def name_key(name):
    """A device name reduced to ASCII letters and digits, so "Noa’s AirPods" matches pmset's
    mangled "Noa?s AirPods"."""
    return "".join(c for c in name.lower() if c.isascii() and c.isalnum())


def accessory_levels():
    """{name_key: (name, percent, state)} for the accessories macOS has a level for; {} if none."""
    out, error = run(["pmset", "-g", "accps"])
    if error or not out:
        return {}
    levels = {}
    for match in ACCPS_RE.finditer(out):
        name = match.group(1).strip()
        if not name.startswith("InternalBattery"):
            levels[name_key(name)] = (name, int(match.group(2)), match.group(3).strip())
    return levels


def find_tool(name):
    """A Homebrew tool's path, also when Homebrew's bin isn't on PATH; None if it isn't installed."""
    return shutil.which(name, path=os.pathsep.join([os.environ.get("PATH", ""), *HOMEBREW_BINS]))


def ideviceinfo(tool, udid, network, *query):
    """One `ideviceinfo` answer as a dict; {} if the device didn't answer (locked, not trusted)."""
    out, error = run([tool, "-u", udid, *(["-n"] if network else []), *query, "-x"], text=False)
    if error or not out:
        return {}
    try:
        info = plistlib.loads(out)
    except (plistlib.InvalidFileException, ValueError):
        return {}
    return info if isinstance(info, dict) else {}


_idevices = {"at": None, "devices": []}


def idevice_levels():
    """[{name, address, kind, percent, state}] for the iPhones and iPads libimobiledevice reaches
    over USB or Wi-Fi; [] without it. Asked at most every IDEVICE_SECONDS, then remembered."""
    now = time.time()
    if _idevices["at"] is not None and now - _idevices["at"] < IDEVICE_SECONDS:
        return _idevices["devices"]
    devices = []
    ids, info = find_tool("idevice_id"), find_tool("ideviceinfo")
    if ids and info:
        seen = set()
        for network in (False, True):           # USB first: a phone on both is asked over the cable
            out, _ = run([ids, "-n" if network else "-l"])
            for udid in (out or "").split():
                if udid in seen:
                    continue
                seen.add(udid)
                battery = ideviceinfo(info, udid, network, "-q", "com.apple.mobile.battery")
                percent = battery.get("BatteryCurrentCapacity")
                if not isinstance(percent, int):
                    continue
                about = ideviceinfo(info, udid, network)
                devices.append({
                    "name": about.get("DeviceName") or about.get("DeviceClass") or "iPhone",
                    "address": address_key(about.get("BluetoothAddress")),
                    "kind": about.get("DeviceClass", ""),
                    "percent": percent,
                    "state": "charged" if battery.get("FullyCharged")
                             else "charging" if battery.get("BatteryIsCharging") else "",
                })
    _idevices.update(at=now, devices=devices)
    return devices


def add_idevices(devices):
    """Give each reachable iPhone's level to its Bluetooth entry, matched by address (or name),
    and move it in with the connected devices; one that isn't paired over Bluetooth is added."""
    for phone in idevice_levels():
        by_address = (d for d in devices if phone["address"] and d.get("address") == phone["address"])
        by_name = (d for d in devices if name_key(d["name"]) == name_key(phone["name"]))
        entry = next(by_address, None) or next(by_name, None)
        if entry:
            devices.remove(entry)
        else:
            entry = {"name": phone["name"], "address": phone["address"], "kind": ""}
        kind = phone["kind"] if phone["kind"].lower() != entry["name"].lower() else ""  # not "iPhone  iPhone"
        entry.update(connected=True, batteries=[("Battery", phone["percent"])], state=phone["state"],
                     kind=entry["kind"] or kind)
        first_offline = next((i for i, d in enumerate(devices) if not d["connected"]), len(devices))
        devices.insert(first_offline, entry)


def fetch_devices():
    """([device], error) for every paired Bluetooth device, connected ones first."""
    out, error = run(["system_profiler", "-json", "SPBluetoothDataType"])
    if error:
        return [], error
    try:
        data = json.loads(out)["SPBluetoothDataType"][0]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as e:
        return [], f"unexpected output from system_profiler: {e}"

    extra = ioreg_levels()
    accessories = accessory_levels()
    listed = set()                              # accessories that are also in the Bluetooth list
    devices = []
    for connected, key in ((True, "device_connected"), (False, "device_not_connected")):
        for entry in data.get(key, []):
            for name, attrs in entry.items():
                batteries = []
                for field, value in attrs.items():
                    if "batteryLevel" in field:
                        suffix = field.replace("device_batteryLevel", "")
                        label = BATTERY_LABELS.get(suffix, suffix or "Battery")
                        try:
                            batteries.append((label, int(str(value).rstrip("%"))))
                        except ValueError:
                            continue
                level = extra.get(address_key(attrs.get("device_address")))
                if connected and not batteries and level is not None:
                    batteries.append(("Battery", level))
                state = ""
                accessory = accessories.get(name_key(name)) if connected else None
                if accessory:
                    listed.add(name_key(name))
                    if not batteries:           # the last resort: what the menu bar shows
                        batteries.append(("Battery", accessory[1]))
                        state = accessory[2] if accessory[2] in ("charging", "charged") else ""
                devices.append({
                    "name": name,
                    "address": address_key(attrs.get("device_address")),
                    "connected": connected,
                    "kind": attrs.get("device_minorType", ""),
                    "batteries": batteries,
                    "state": state,
                })
    # Anything else macOS has a level for (a mouse on a USB receiver, say) goes with the connected.
    # An entry whose name starts with a connected device's ("Noa's AirPods Pro Case") is a part of
    # that device, which system_profiler already gave with its parts, so it isn't listed twice.
    connected_keys = [name_key(d["name"]) for d in devices if d["connected"] and d["batteries"]]
    others = [{"name": name.replace("\ufffd", "’"), "connected": True, "kind": "",
               "batteries": [("Battery", pct)], "state": state if state in ("charging", "charged") else ""}
              for key, (name, pct, state) in accessories.items()
              if key not in listed and not any(key.startswith(k) for k in connected_keys)]
    # AirPods in their case are "not connected" to system_profiler while pmset still has their
    # level, so they're one of those; drop the name-only entry rather than list them twice.
    other_keys = {name_key(o["name"]) for o in others}
    devices = [d for d in devices if d["connected"] or name_key(d["name"]) not in other_keys]
    first_offline = next((i for i, d in enumerate(devices) if not d["connected"]), len(devices))
    devices[first_offline:first_offline] = others
    add_idevices(devices)
    return devices, None


def fetch_mac():
    """The Mac's own battery as {percent, state, remaining, on_power}, or None without one."""
    out, error = run(["pmset", "-g", "batt"])
    if error or not out:
        return None
    match = PMSET_RE.search(out)
    if not match:
        return None                             # a desktop Mac has no battery to report
    remaining = match.group(3).strip()
    remaining = remaining.replace(" remaining", "") if re.match(r"\d+:\d\d", remaining) else ""
    if remaining == "0:00":
        remaining = ""
    return {
        "percent": int(match.group(1)),
        "state": match.group(2).strip(),
        "remaining": remaining,
        "on_power": "'AC Power'" in out,
    }


def fetch():
    devices, error = fetch_devices()
    return {"mac": fetch_mac(), "devices": devices, "error": error, "at": time.time()}


# ---------------------------------------------------------------- layout


def level_style(pct):
    if pct < LOW:
        return "low"
    if pct < MEDIUM:
        return "medium"
    return "good"


def draw_bar(width, pct):
    filled = max(0, min(width, round(width * pct / 100)))
    return "█" * filled + "░" * (width - filled)


def battery_row(indent, label, pct, bar_w, note=""):
    style = level_style(pct)
    row = [(" " * indent + label.ljust(LABEL_W), "plain"), (draw_bar(bar_w, pct), style),
           (f" {pct:3d}%", style + "_bold")]
    if note:
        row.append(("  " + note, "dim"))
    return row


def mac_note(mac):
    state = mac["state"]
    if state == "charging":
        text = "charging" + (f", full in {mac['remaining']}" if mac["remaining"] else "")
    elif state == "discharging":
        text = "on battery" + (f", {mac['remaining']} left" if mac["remaining"] else "")
    elif state in ("charged", "finishing charge"):
        text = state
    else:
        text = "plugged in, not charging" if mac["on_power"] else state
    return text


def build_rows(snapshot, width):
    """Everything below the title as rows of [(text, style)], for the TUI and --once alike."""
    bar_w = max(MIN_BAR, min(MAX_BAR, width - LABEL_W - 26))
    rows = []
    if snapshot["mac"]:
        mac = snapshot["mac"]
        rows.append([("This Mac", "heading")])
        rows.append(battery_row(2, "Battery", mac["percent"], bar_w, mac_note(mac)))
        rows.append([])

    if snapshot["error"]:
        rows.append([(f"Bluetooth: {snapshot['error']}", "low")])
        return rows

    devices = snapshot["devices"]
    connected = [d for d in devices if d["connected"]]
    offline = [d for d in devices if not d["connected"]]
    if connected:
        rows.append([("Connected", "heading")])
        for device in connected:
            name_w = max(10, width - 4 - len(device["kind"]) - 2)
            name = device["name"] if len(device["name"]) <= name_w else device["name"][:name_w - 1] + "…"
            rows.append([("  " + name, "bold")]
                        + ([("  " + device["kind"], "dim")] if device["kind"] else [])
                        + ([("  " + device["state"], "good")] if device.get("state") else []))
            for label, pct in device["batteries"]:
                rows.append(battery_row(4, label, pct, bar_w))
            if not device["batteries"]:
                rows.append([("    no battery level reported", "dim")])
        rows.append([])
    elif not offline:
        rows.append([("No Bluetooth devices paired.", "dim")])

    if offline:
        # macOS keeps no level for a device that isn't connected, so the names are all there is.
        rows.append([(f"Not connected ({len(offline)})", "heading")])
        # Non-breaking spaces inside each name, so a line only breaks between names.
        names = ", ".join(d["name"].replace(" ", "\xa0") for d in offline)
        for line in textwrap.wrap(names, max(10, width - 4)):
            rows.append([("  " + line.replace("\xa0", " "), "dim")])
    while rows and not rows[-1]:
        rows.pop()
    return rows


def fmt_age(seconds):
    seconds = int(seconds)
    return f"{seconds}s ago" if seconds < 60 else f"{seconds // 60}m {seconds % 60}s ago"


# ---------------------------------------------------------------- curses UI


def main(stdscr):
    curses.curs_set(0)
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_CYAN, -1)    # title, headings
    curses.init_pair(2, curses.COLOR_GREEN, -1)   # good battery
    curses.init_pair(3, curses.COLOR_YELLOW, -1)  # medium battery
    curses.init_pair(4, curses.COLOR_RED, -1)     # low battery
    curses.init_pair(5, curses.COLOR_WHITE, -1)   # dim / labels
    attrs = {"plain": 0, "bold": curses.A_BOLD, "dim": curses.color_pair(5),
             "heading": curses.color_pair(1) | curses.A_BOLD,
             "good": curses.color_pair(2), "medium": curses.color_pair(3), "low": curses.color_pair(4)}
    for name in ("good", "medium", "low"):
        attrs[name + "_bold"] = attrs[name] | curses.A_BOLD

    stdscr.timeout(1000)
    snapshot = fetch()

    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()

        def put(y, x, text, attr=0, h=h, w=w):
            if 0 <= y < h and x < w - 1:
                stdscr.addnstr(y, x, text, max(0, w - x - 1), attr)

        title = "Battery levels"
        put(0, max(0, (w - len(title)) // 2), title, attrs["heading"])

        y = 2
        for row in build_rows(snapshot, w - 3):
            if y >= h - 2:
                break
            x = 2
            for text, style in row:
                put(y, x, text, attrs[style])
                x += len(text)
            y += 1

        footer = f"updated {fmt_age(time.time() - snapshot['at'])}  ·  r refresh  ·  q quit"
        if len(footer) > w - 3:
            footer = f"r refresh  q quit  {fmt_age(time.time() - snapshot['at'])}"
        put(h - 1, 2, footer, attrs["dim"])

        stdscr.refresh()
        key = stdscr.getch()

        if key in (ord("q"), ord("Q")):
            break
        elif key in (ord("r"), ord("R")) or (key == -1 and time.time() - snapshot["at"] >= REFRESH_SECONDS):
            snapshot = fetch()


# ---------------------------------------------------------------- one-shot

ANSI = {"plain": "", "bold": "\033[1m", "dim": "\033[2m", "heading": "\033[1;36m",
        "good": "\033[32m", "medium": "\033[33m", "low": "\033[31m",
        "good_bold": "\033[1;32m", "medium_bold": "\033[1;33m", "low_bold": "\033[1;31m"}
RESET = "\033[0m"


def print_once(color):
    snapshot = fetch()
    for row in build_rows(snapshot, 76):
        line = "".join(f"{ANSI[style]}{text}{RESET}" if color and ANSI[style] else text for text, style in row)
        print(line.rstrip())
    return 1 if snapshot["error"] and not snapshot["mac"] else 0


def cli():
    parser = argparse.ArgumentParser(description="Battery levels of this Mac and its Bluetooth devices.")
    parser.add_argument("--once", action="store_true", help="print the levels once and exit")
    args = parser.parse_args()
    if args.once or not sys.stdout.isatty():
        return print_once(sys.stdout.isatty())
    try:
        curses.wrapper(main)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(cli())
