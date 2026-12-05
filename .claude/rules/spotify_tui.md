---
paths:
  - "spotify_tui.py"
---

# spotify_tui.py

A remote for the Spotify desktop app: play/pause, previous, next, seeking, volume, shuffle, repeat,
with the cover in colour, decorative visuals in four styles, and a list of what was played.
Everything goes through AppleScript (`osascript`); there is no Spotify login or Web API.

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

Testing: never against the real Spotify, since commands change what's playing. Compile the scripts
with `osacompile -o /dev/null -e …`, which reads Spotify's dictionary without sending it anything.
Then put a stand-in `osascript` first on `PATH` that keeps a fake player in a JSON file, answers the
status script in the same `SEP`-joined form with a `file://` artwork URL, and logs commands (also
`set player position` and `play track`). Check 80×20, 50×15 (no cover), 120×34, "not running", a
stand-in that fails with -1743, each style with `v`, `[`/`]`, a click on the bar (X10 mouse:
`send-keys -H 1b 5b 4d 20 <32+col> <32+row>`, 1-based), and Tab, ↑↓ and Enter in the list.
