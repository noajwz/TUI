---
paths:
  - "claude_usage_tui.py"
---

# claude_usage_tui.py

Reads the usage block Claude Code caches in `~/.claude.json` (`cachedUsageUtilization`). It is
strictly read-only and makes no network calls; Claude Code rewrites the cache about every five
minutes while a session is open. `Cache` re-reads only when the file's mtime changes.

- **`r` can't fetch anything**, only re-read the file, so it is labelled "re-read" and says
  whether Claude Code had written anything newer. With no session in use the numbers just age;
  past `STALE_SECONDS` a warning at the top says how old they are and why. Fetching the numbers
  ourselves (Keychain token plus an undocumented endpoint) was considered and turned down.
- **Two cache shapes**: the `limits` list, and the older top-level buckets (`five_hour`,
  `seven_day`, ...) in `LEGACY_BUCKETS`, which map to the same kinds. Unknown kinds still show,
  labelled from their key; the many other keys in the block are null placeholders and are ignored.
- **Pace** assumes a limit's window is `WINDOWS[group]` long and ends at `resets_at`: 5 hours for
  session, 7 days for weekly. The bar's `│` marks how much of it has passed (now); the forecast
  extrapolates the precise percent in a straight line from the window's start, measured at
  `fetchedAtMs`, as that is when the number was true. Before `MIN_PACE_FRACTION` of the window it
  says it's too early rather than guess.
- **Where the week went** is `seven_day_breakdown.rows`, shown as `percent_of_limit` so the parts
  add up to the weekly bar. Rows at 0% are left out.
- **The trend** is in memory only: one reading per new `fetchedAtMs` of the session limit, drawn
  as a step line from the first reading to now. Nothing is written to disk; keep it that way.
- **Models** come from Claude Code's session logs (`~/.claude/projects/**/*.jsonl`, subagents
  included), not from the usage cache, which has no per-model figures. So they cover Claude Code
  on this Mac only, and count replies, not usage of the limit. One reply is logged as several
  lines sharing `message.id`, so replies are counted by id; `<synthetic>` entries are skipped.
  `ModelLog` reads each log from where it last stopped (the logs only grow) and never a
  half-written last line. "session" and "week" are the limits' current windows.
- `rows_for()` lays out everything below the title as `[(text, style)]` rows that both the TUI
  (curses attributes) and `--once` (ANSI) render; `fit_rows()` wraps the text rows for narrow
  windows.

Testing: point `--config` at a made-up file holding only a `cachedUsageUtilization` block and
rewrite it while the TUI runs (in a tmux pane) to see the trend and the pace lines move. Don't
copy the real `~/.claude.json` around; it holds account details.
