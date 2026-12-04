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
- **`pmset -g batt`** gives the Mac's battery; a desktop Mac has none and the section is left out.
  `0:00 remaining` and `(no estimate)` mean no estimate, not empty.
- macOS keeps no level for a device that isn't connected, so those are only listed by name, on
  as few lines as fit; names don't break across lines.
- `build_rows()` is shared by the TUI and `--once` (also used when the output is piped).

Testing: replace `bt_battery_tui.run` with a function returning canned output to try the charging,
charged, "AC attached" and no-battery cases of pmset, and a failing system_profiler.
