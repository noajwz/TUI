---
paths:
  - "spotify_tui.py"
---

# spotify_tui.py

A remote for the Spotify desktop app: play/pause, previous, next, seeking, volume, shuffle, repeat,
with the cover in colour, decorative visuals in four styles, a list of what was played, the
global top 100 to play from (what used to be `spotify_chart_tui.py`), a sleep timer and stats of
what was heard. Everything that talks to Spotify goes through AppleScript (`osascript`); there
is no Spotify login or Web API.

Four views (`VIEWS`), with Tab and ⇧Tab going round them, Esc back to Now playing and `c` to and
from Charts: **Now playing**, **Played**, **Charts** and **Stats**. Under 64 columns the first
tab reads "Now", so all four fit in the 44-column minimum.

- **One status script, polled on a thread** (`poll_loop`, every `POLL_SECONDS`), so the bars keep
  their frame rate while `osascript` takes its ~50 ms. It returns the fields joined by ASCII 31
  (`SEP`). It checks `application "Spotify" is running` first, because `tell application` would
  start Spotify. Commands run on the main thread and then wake the poller.
- **AppleScript reserves `st`** (as in "1st"), which is why the variables are `playerState` and
  `trk`. Reals come back with the system's decimal mark (a comma in Dutch), hence `number()`.
- **The progress bar runs between polls**: the last position plus the time since, while playing.
- **The cover** is the track's `artwork url`, fetched once per track on a thread, scaled by `sips`
  straight to a BMP of size × size and read by `read_bmp()` (24/32-bit, bottom-up or top-down).
  Each cell is `▀` with the upper pixel as foreground and the lower as background, quantised to
  the 256-colour palette (`xterm256`), with colour pairs made on demand (`App.pair`). Without
  256 colours the cover is left out.
- **Seeking** is `set player position`: `[`/`]` move `SEEK_STEP` from the interpolated position,
  and a click on the progress bar (its geometry is kept in `App.seekbar` by `draw_info`) goes to
  that fraction. `seek()` also sets the local position at once, so the bar doesn't jump back
  until the next poll.
- **The played list** (`Tab`) is built by `remember()` in the poller whenever the track id
  changes; it lives only while the window is open. Enter sends `play track "<id>"`. That leaves
  the playlist or album being played, which is the only way AppleScript can start a given song.
  The id is checked against `TRACK_URI` before it goes between quotes in the script.
- **The visuals are decoration and say so** in the docstring and README: Spotify doesn't share its
  audio, and hearing it needs a loopback driver (BlackHole) or the microphone. They wander while
  playing, with an irregular "kick", fall to rest when paused, and are coloured along a gradient
  of the cover's vivid hues (`palette_from`). Frames are `FRAME_MS` while anything moves and
  `IDLE_MS` once it's still. They get whatever rows are left under the controls, up to `BAR_ROWS`.
  `v` cycles `STYLES`: bars, mirror (eighths up from the middle, halves down), wave (two braille
  sine lines whose height follows the bars' mean, steep steps joined), and sparks (`Sparks`,
  particles spawned by the bars' energy that rise and fade). Every style reads `Bars`, so they all
  settle together when paused.
- Error -1743 means macOS hasn't allowed the terminal to control Spotify; the message says where
  to switch it on.

## Charts

The global top 100 as a bar chart, in three views (`CHARTS`): daily, weekly and all time. The data is
scraped from kworb.net's HTML, which needs no key but is a third-party summary of Spotify's charts.
A chart is fetched once when first opened and again only on `r`.

- **The three pages are not the same table.** Daily and weekly have rank movement (`P+`), peak and
  time on chart and link each track; all time has only streams and a daily figure, no track links and
  no date. `parse_chart()` finds columns by heading and `detail()` shows whichever exist, so `o` falls
  back to a search in the Spotify app when a row has no track id, and Enter can't play those.
- **The date in the title is the chart's own**, read off the page, and it lags: on 6 Nov 2026 the daily
  chart was dated 3 Nov. Don't replace it with today's date.
- **Bars start at zero and share one scale across the whole chart**, set by the #1 song, so they don't
  change length on scrolling. Cyan (pair 5) is for the
  bars; green and red are kept for the movement arrows, yellow (4) for new entries.
- `columns()` hands spare width to the bars. Under `ARTIST_MIN_LABEL` the artist column goes and the
  artist appears only in the detail lines. Widths go through `cwidth()`, since titles include CJK and emoji.
- **Fetched on a thread** (`load_chart`), so the visuals and the playing line don't stop for
  kworb's up to 15 s. `chart_loading` and `chart_error` are per chart, under `lock`; a failed
  refresh keeps the old chart and says so. Nothing is fetched until the Charts view opens.
- **Enter plays the song** with `play track "spotify:track:<id>"`, the same command as the played
  list (and the same caveat: it leaves the playlist or album being played). `o` opens the song in
  the Spotify app through `open spotify:track:…` (or `spotify:search:…`), not a browser.
- The song playing now is in Spotify green in the chart, and a line above the keys says what's
  playing. A click chooses a row, a click on the chosen row plays it; only `BUTTON1_PRESSED`
  counts, since curses also reports the click after it and the song would start twice.
- **Keys the chart takes over** from the remote: ↑↓, ←→ and `h`/`l` (the chart, not prev/next;
  `n`/`b` still skip), `r` (refresh, not repeat), `o`, Enter, `1`–`3`, PgUp/PgDn, `g`/`G`. Space
  stays ⏯, so it no longer pages down as it did in the old chart script. The rest fall through.
- The visuals don't step behind the chart; it redraws at `IDLE_MS` for the playing line.
- `--chart [key]` opens on Charts, `--once --chart [key]` prints one (`print_chart`).

## Sleep timer

- `t` steps through `SLEEP_CHOICES` (15, 30, 45, 60, 90 minutes, then the end of this song) and
  then off; `T` is off at once. `--sleep MIN` starts with one set (1 minute at least, since the
  fade takes the last one). It lives in the window: quitting ends it.
- **The poller runs it** (`tick_sleep`, once a poll), and `sleep_action()` decides, with no
  screen, so it can be tested alone. A minutes timer lowers the volume over its last
  `SLEEP_FADE` seconds from wherever it stood when the fade began, then sends `pause` and puts
  that volume back, so the next play isn't silent. It uses `pause` and never `playpause`, which
  would *start* Spotify if you'd paused it yourself. Paused, it doesn't fade; at the end it just
  restores. Turning it off, setting another, or quitting during a fade also gives the volume back.
- **End of the song**: pauses when the song it was set on has under a poll and a half left.
  Skipping on moves it to the new song; a song that ran out between two polls (the id changed
  with little left at the last one) pauses the next one at once.
- `sleep_lock` is held while the timer sends commands, so `t` can't race a fade. Drawing reads
  `self.sleep` without it. `sleep_text()` shows on row 0 (when there's room) and next to
  shuffle/repeat.

## Stats

- **Only what played with the window open.** AppleScript has no history, so `account()` (in the
  poller, under `lock`) adds the time between polls while playing to the song being heard, at
  most three polls' worth (a sleeping Mac shouldn't count). A play is finished when the id
  changes, the same song is back at its start (repeat one, ⏮), or the window closes (`close()`
  in `run()`'s `finally`). It counts if `MIN_LISTEN` (30 s) was heard, like Spotify's own stream rule.
- Plays go to `~/.local/state/spotify_tui/history.json` (`{"version": 1, "plays": [...]}`, each
  id, name, artist, album, start time and seconds heard), rewritten whole through a `.tmp` file
  after each play. A file that won't parse is moved to `.bad`, never overwritten; one that can't
  be moved leaves the history unsaved for the session, and the Stats view says so.
- `period_span()` works in calendar days to the end of today: 7 and 30 days, a year as 52 weeks,
  and all time from the first play's day, in at most 40 buckets. `summarize()` ranks artists and
  songs by plays and then time, and fills the strip. Both are pure. The summary is cached on
  (plays, period, day).
- The view: periods (←→, `1`–`4`), a summary line, a strip of time per day or week (two rows, four
  from 26 rows up), then top artists and top songs. Side by side from 96 columns, otherwise a few
  artists over the songs. ↑↓ choose a song and Enter plays it (`play track`), and the song
  playing now is green. Like the chart, it doesn't step the visuals. `--stats` opens on it.

Testing: never against the real Spotify, since commands change what's playing. Compile the scripts
with `osacompile -o /dev/null -e …`, which reads Spotify's dictionary without sending it anything.
Then put a stand-in `osascript` first on `PATH` that keeps a fake player in a JSON file, answers the
status script in the same `SEP`-joined form with a `file://` artwork URL, and logs commands (also
`set player position` and `play track`). Check 80×20, 50×15 (no cover), 120×34, "not running", a
stand-in that fails with -1743, each style with `v`, `[`/`]`, a click on the bar (X10 mouse:
`send-keys -H 1b 5b 4d 20 <32+col> <32+row>`, 1-based), and Tab, ↑↓ and Enter in the list.
For Charts, replace `fetch_chart` (one chart returning an error) with a synthetic kworb page, a
CJK title included, and put a fake `open` on `PATH`. `parse_chart()`, `columns()`, `row_runs()`,
`detail()` and `stream_bar()` are pure: assert no row is wider than the window at 50, 80 and 120.
In tmux: loading, Enter (check the logged `play track`), the failed chart, all time (Enter
refuses, `o` searches), 50×14, a click then a second click (send the release too: `… 23 …`; without
it curses takes the button as still held), "not running" and -1743 on the playing line.
For the timer and stats, run with `HOME` pointed at a scratch folder, so the real history is
never written. Call `sleep_action()` with made-up statuses (the fade's steps, pause plus
restore, already paused, end of song, a skip, a song run out between polls, stopped), and
`account()` on an `App.__new__` with a fake `time.monotonic` (30 s rule, a quick skip, paused
time, repeat one). Check that `load_plays()` moves a broken file aside, and `period_span()` and
`summarize()` on plays at set days. In tmux, seed a history with a CJK title and a long one, and
check Stats at 100×28, 70×18 and 50×14. Let the stand-in keep the volume and pause state:
`--sleep 1` with a minute's patience, or a test copy with a shorter timer, must log falling
volumes, then `pause`, then the old volume. Quitting mid-fade must log the old volume, and 35 s of
playing then `q` must add one play.
