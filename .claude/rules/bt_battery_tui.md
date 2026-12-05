---
paths:
  - "bt_battery_tui.py"
---

# bt_battery_tui.py

Battery levels of this Mac and its Bluetooth devices, from three macOS tools and no network.
Each is run through `run()`, which returns `(stdout, error)` and never raises.

- **`system_profiler -json SPBluetoothDataType`** lists every paired device and the levels of
  earbuds and their case (`device_batteryLevel*` fields). It leaves out Apple's own mice,
  keyboards and trackpads.
- **`ioreg -r -k BatteryPercent -a`** has those, keyed by `DeviceAddress`. It writes the address
  as `94-21-57-e2-09-a6` where system_profiler has `94:21:57:E2:09:A6`; `address_key()` matches
  them. Its level is only used when system_profiler gave none.
- **`pmset -g accps`** is the last resort, and the one that covers third-party devices: it lists
  every accessory macOS shows a level for in the menu bar and Batteries widget (a Logitech
  MX Master reports only there). It has no addresses, so it's matched by `name_key()`, the name
  reduced to ASCII letters and digits, because pmset mangles a curly apostrophe into a byte that
  isn't UTF-8 (`run()` decodes with `errors="replace"` for that reason). An accessory with a level
  that isn't in the Bluetooth list (a USB receiver's mouse) is added to the connected devices, unless its
  name starts with a connected device's that already has levels: pmset lists AirPods and
  "AirPods Pro Case" separately, and the case is already one of the AirPods' rows. pmset's
  mangled apostrophe is shown as ’ in those names. The iPhone isn't in pmset or ioreg at all;
  macOS gets its level through iCloud, out of reach. Over USB, `ideviceinfo` (libimobiledevice)
  could read it, which would be the first non-built-in tool here.
- **`pmset -g batt`** gives the Mac's battery; a desktop Mac has none and the section is left out.
  `0:00 remaining` and `(no estimate)` mean no estimate, not empty.
- macOS keeps no level for a device that isn't connected, so those are only listed by name, on
  as few lines as fit; names don't break across lines.
- `build_rows()` is shared by the TUI and `--once` (also used when the output is piped).

Testing: replace `bt_battery_tui.run` with a function returning canned output to try the charging,
charged, "AC attached" and no-battery cases of pmset, and a failing system_profiler.
