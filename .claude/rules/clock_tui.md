---
paths:
  - "clock_tui.py"
---

# clock_tui.py

A clock with the date beside it. Three faces, switched with `f` (`--face` picks the first): a
braille analog clock, big block digits, and a 24-hour sun dial. Beside the face:

- the date, ISO week and day of the year;
- the quarter and week of the month;
- UTC, the offset and DST, and Unix time;
- the moon, and sunrise and sunset;
- how far through the day, week, month and year it is;
- the month's calendar with ISO week numbers, and world clocks.

`--once` prints a small version of the chosen face and the facts as text.

- **The face is braille** (`Canvas`): each character is 2×4 dots, and a terminal cell is about
  twice as tall as wide, so a dot is about square and the circle comes out round. Each dot
  belongs to a layer (`LAYERS`), and the highest layer in a cell picks its colour, so the
  second hand is red wherever it crosses. Numerals are text laid over the dots, except where a
  hand passes. Only the twelve hours are marked (minute dots were noise), and the hour and minute
  hands are filled and taper to a point, their width growing with the face.
- **Every face returns `{(col, row): (text, layer)}`** and knows nothing of curses
  (`draw_face`, `draw_digital`, `draw_sun`), which is what lets `--once` print any of them.
- **Digital** is HH:MM in `FONT` (5 × 7 dots) drawn with half blocks by `big_text()`; a dot is
  `scale` columns by `scale` half-rows, about square, and the largest scale that fits is used.
  Under it: the date, and a bar that fills over the minute.
- **The sun dial** is a 24-hour ring with noon at the top, clockwise. `sun_day()` gives dawn,
  sunrise, sunset and dusk (civil twilight, the sun 6° down) as local hours, and `sky_state()`
  colours each point of the ring day, twilight or night. Its colours (`SKY`) don't follow the
  theme, as they mean something. It always shows local time, even after `z`, because the sun
  is where you are. The pointer starts at 0.66 of the radius so it never crosses the text inside.
- Ticking (the default) sleeps until the next whole second (`wait_ms`), so the hand moves on the
  second. `s` sweeps it with a redraw every `SMOOTH_MS`.
- The layout keeps `PANEL_W` (36) columns beside the clock. The round faces take at most a third
  of the width (`ANALOG_SHARE`), digital at most `DIGITAL_MAX_W`, and the panel at most
  `PANEL_MAX`; face and panel are centred together. Only below 24 columns for the face does it
  show alone. Panel sections are dropped whole when they
  don't fit, the later ones first: head, sky, progress bars, calendar, world clocks.
- **The sky is computed, offline.** The moon is the age since a known new moon (2000-01-06
  18:14 UTC) modulo the synodic month; the illuminated share is (1 − cos)/2. Sunrise and sunset
  use the almanac algorithm (`sun_event`), which is good to a minute or two and returns "up" or
  "down" in polar summer and winter. The place comes from `--lat/--lon`, else from the Mac's
  time zone (`/etc/localtime` → `CITIES`, a few dozen zones); without either there is no sun
  line.
- `z` moves the face through the world clocks and back to local time. The panel always shows
  local time.

Testing: `--once`. Then call `sun_times` for Amsterdam on 21 June (≈05:17/22:06) and 21 December
(≈08:48/16:28), and for Tromsø at both solstices (`up`/`down`). Call `moon()` at known full moons
(2024-04-23 23:49 UTC, 2025-01-13 22:27 UTC) and the new moon of 2024-04-08 18:21 UTC: the lit
share should be ≈1 and ≈0. `sun_day()` for Tromsø at the solstices gives "up" and "down", and for
Amsterdam on 21 December sunrise 8.8 and sunset 16.48 hours. In tmux, check each face (`f`) at
62×20 (face alone), 80×24, 120×36 and 160×45, and `n`, `z`, `c`, `?`; `capture-pane -e` shows the
sun dial's colours.
