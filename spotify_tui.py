#!/usr/bin/env python3
"""Spotify remote — play/pause, previous, next, seeking, volume, shuffle and repeat for the
Spotify app, with the album cover in colour, animated visuals in four styles, and a list of the
songs played while it's open (macOS).

It talks to the Spotify desktop app through AppleScript (`osascript`), so there is no login and
no network use beyond fetching the cover image. The first run makes macOS ask whether the
terminal may control Spotify.

The visuals are decoration: Spotify doesn't share its audio, so they move while a song plays and
settle when it's paused, coloured from the cover, but they don't follow the sound.
"""

import argparse
import colorsys
import curses
import locale
import math
import os
import random
import re
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import urllib.error
import urllib.request

POLL_SECONDS = 1.0             # how often Spotify is asked what it's playing
OSA_TIMEOUT = 4
FRAME_MS = 50                  # the bars' frame time while playing
IDLE_MS = 500                  # and once everything has settled
VOLUME_STEP = 10
SEEK_STEP = 10                 # seconds per [ or ]
HISTORY_MAX = 100
STYLES = ("bars", "mirror", "wave", "sparks")
BAR_ROWS = 5
BAR_W = 2                      # columns per bar, the second one a gap
MIN_W, MIN_H = 44, 14
COVER_MAX = 36                 # columns (and pixels) of the cover at most
USER_AGENT = "spotify-tui/1.0"
SPOTIFY_GREEN = (30, 215, 96)
SEP = "\x1f"                   # between the fields AppleScript sends back
EIGHTHS = " ▁▂▃▄▅▆▇█"

# One AppleScript call for everything shown. It checks that Spotify is running first, because
# `tell application` would otherwise start it.
STATUS_SCRIPT = """
if application "Spotify" is running then
    tell application "Spotify"
        set sep to (ASCII character 31)
        set playerState to player state as string
        if playerState is "stopped" then return "stopped"
        set trk to current track
        return playerState & sep & (name of trk) & sep & (artist of trk) & sep & (album of trk) & sep & ¬
            ((duration of trk) as string) & sep & ((player position) as string) & sep & ¬
            ((sound volume) as string) & sep & (shuffling as string) & sep & ¬
            (repeating as string) & sep & (artwork url of trk) & sep & (id of trk)
    end tell
else
    return "not running"
end if
"""
TRACK_URI = re.compile(r"^spotify:[A-Za-z0-9:._%-]+$")   # all that's ever put inside quotes
COMMANDS = {
    "playpause": "playpause",
    "next": "next track",
    "previous": "previous track",
    "shuffle": "set shuffling to not shuffling",
    "repeat": "set repeating to not repeating",
}


# ---------------------------------------------------------------- talking to Spotify


def osascript(script):
    """(output, error) of an AppleScript; never raises."""
    try:
        out = subprocess.run(["osascript", "-e", script], capture_output=True, timeout=OSA_TIMEOUT,
                             encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return None, "Spotify didn't answer in time"
    except OSError as e:
        return None, f"osascript failed: {e}"
    if out.returncode:
        err = out.stderr.strip()
        if "-1743" in err or "Not authorized" in err:
            return None, ("not allowed to control Spotify: System Settings → Privacy & Security → "
                          "Automation, then switch on Spotify under your terminal app")
        return None, err.split("execution error: ")[-1] or "osascript failed"
    return out.stdout.rstrip("\n"), None


def number(text):
    """AppleScript writes reals with the system's decimal mark, which is a comma in Dutch."""
    try:
        return float(text.replace(",", "."))
    except ValueError:
        return 0.0


def parse_status(text):
    """The STATUS_SCRIPT answer as a dict; "state" alone when nothing is playing."""
    if text in ("not running", "stopped"):
        return {"state": text}
    parts = text.split(SEP)
    if len(parts) < 11:
        return {"state": "unknown"}
    state, name, artist, album, duration, position, volume, shuffle, repeat, art, track_id = parts[:11]
    return {
        "state": state, "name": name, "artist": artist, "album": album,
        "duration": number(duration) / 1000, "position": number(position),
        "volume": int(number(volume)), "shuffle": shuffle == "true", "repeat": repeat == "true",
        "artwork": art, "id": track_id,
    }


def command(name, volume=None, seconds=None, uri=None):
    """Send one command. Returns an error message, or None."""
    if name == "volume":
        action = f"set sound volume to {int(volume)}"
    elif name == "seek":
        action = f"set player position to {max(0.0, float(seconds)):.1f}"
    elif name == "play":
        if not TRACK_URI.match(uri or ""):
            return "that song can't be played from here"
        action = f'play track "{uri}"'
    else:
        action = COMMANDS[name]
    _, error = osascript(f'if application "Spotify" is running then tell application "Spotify" to {action}')
    return error


# ---------------------------------------------------------------- the cover


def read_bmp(data):
    """(width, height, [rows of (r, g, b)]) from an uncompressed 24- or 32-bit BMP, top row first."""
    if data[:2] != b"BM":
        raise ValueError("not a BMP")
    offset = struct.unpack_from("<I", data, 10)[0]
    width, height = struct.unpack_from("<ii", data, 18)
    bpp, compression = struct.unpack_from("<HI", data, 28)
    if bpp not in (24, 32) or compression not in (0, 3):
        raise ValueError(f"unsupported BMP ({bpp} bits, compression {compression})")
    step = bpp // 8
    stride = (width * step + 3) & ~3
    rows = []
    for y in range(abs(height)):
        start = offset + y * stride
        line = data[start:start + width * step]
        rows.append([(line[x + 2], line[x + 1], line[x]) for x in range(0, width * step, step)])
    if height > 0:                              # stored bottom-up
        rows.reverse()
    return width, abs(height), rows


def load_cover(url, size):
    """The cover scaled to size × size pixels, or None. `sips` does the decoding and scaling."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=8) as resp:
            image = resp.read()
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    with tempfile.TemporaryDirectory() as tmp:
        src, dst = os.path.join(tmp, "cover"), os.path.join(tmp, "cover.bmp")
        with open(src, "wb") as fh:
            fh.write(image)
        try:
            subprocess.run(["sips", "-s", "format", "bmp", "-z", str(size), str(size), src, "--out", dst],
                           capture_output=True, timeout=10, check=True)
            with open(dst, "rb") as fh:
                return read_bmp(fh.read())[2]
        except (subprocess.SubprocessError, OSError, ValueError, struct.error, IndexError):
            return None


def palette_from(rows, count=3):
    """A few vivid colours of the cover, in hue order, for the bars; Spotify green without one."""
    if not rows:
        return [SPOTIFY_GREEN]
    pixels = [p for row in rows for p in row]
    scored = []
    for r, g, b in pixels:
        h, s, v = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
        scored.append((s * v, h, (r, g, b)))
    scored.sort(reverse=True)
    vivid = [x for x in scored[: max(1, len(scored) // 8)] if x[0] > 0.15]
    if not vivid:                               # a black-and-white cover: its brightest grey
        bright = max(pixels, key=sum)
        return [bright if sum(bright) > 150 else SPOTIFY_GREEN]
    bins = {}
    for _, h, rgb in vivid:
        bins.setdefault(int(h * 12) % 12, []).append(rgb)
    best = sorted(bins.items(), key=lambda kv: -len(kv[1]))[:count]
    colours = []
    for hue, group in sorted(best):
        colours.append(tuple(sum(c[i] for c in group) // len(group) for i in range(3)))
    return colours


def mix(colours, t):
    """The colour a fraction t along the gradient through `colours`."""
    if len(colours) == 1:
        return colours[0]
    t = max(0.0, min(1.0, t)) * (len(colours) - 1)
    i = min(int(t), len(colours) - 2)
    f = t - i
    a, b = colours[i], colours[i + 1]
    return tuple(round(a[k] + (b[k] - a[k]) * f) for k in range(3))


CUBE = (0, 95, 135, 175, 215, 255)


def xterm256(rgb):
    """The nearest of the 256 terminal colours: the 6×6×6 cube or the grey ramp."""
    r, g, b = rgb

    def nearest(v):
        return min(range(6), key=lambda i: abs(CUBE[i] - v))

    ci = (nearest(r), nearest(g), nearest(b))
    cube = tuple(CUBE[i] for i in ci)
    grey_i = max(0, min(23, round((sum(rgb) / 3 - 8) / 10)))
    grey = (8 + 10 * grey_i,) * 3

    def dist(c):
        return sum((c[k] - rgb[k]) ** 2 for k in range(3))

    if dist(grey) < dist(cube):
        return 232 + grey_i
    return 16 + 36 * ci[0] + 6 * ci[1] + ci[2]


# ---------------------------------------------------------------- the bars


class Bars:
    """Decorative bars: smooth, wandering heights while playing, falling to rest when paused."""

    def __init__(self, count=48):
        self.rng = random.Random()
        self.resize(count)
        self.pulse = 0.0
        self.next_pulse = 0.0

    def resize(self, count):
        self.heights = [0.0] * count
        self.phases = [self.rng.uniform(0, 2 * math.pi) for _ in range(count)]
        self.speeds = [self.rng.uniform(1.5, 4.5) for _ in range(count)]

    def step(self, now, playing):
        """Advance one frame. Returns True while anything is still moving."""
        n = len(self.heights)
        if playing and now >= self.next_pulse:  # an irregular "kick" that lifts every bar a little
            self.pulse = self.rng.uniform(0.5, 1.0)
            self.next_pulse = now + self.rng.uniform(0.35, 0.7)
        self.pulse *= 0.85
        moving = False
        for i in range(n):
            if playing:
                low = 1 - i / max(1, n - 1)     # the left (low) end stands a little taller
                wave = 0.5 + 0.5 * math.sin(now * self.speeds[i] + self.phases[i])
                target = 0.15 + 0.45 * wave * (0.6 + 0.4 * low) + 0.35 * self.pulse * (0.5 + 0.5 * low)
                target += self.rng.uniform(-0.08, 0.08)
            else:
                target = 0.0
            h = self.heights[i] + (max(0.0, min(1.0, target)) - self.heights[i]) * (0.35 if playing else 0.18)
            moving |= abs(h - self.heights[i]) > 0.002
            self.heights[i] = h
        return moving or playing


class Sparks:
    """Decorative sparks that rise from the bottom while playing and fade out when paused."""

    def __init__(self):
        self.rng = random.Random()
        self.items = []                         # [x, y, speed, life], in cells, y from the top

    def step(self, playing, width, height, energy):
        if playing and width > 0:
            for _ in range(1 + int(energy * 4)):
                self.items.append([self.rng.uniform(0, width - 1), height - 0.01,
                                   self.rng.uniform(0.12, 0.45) * (0.6 + energy), 1.0])
        for item in self.items:
            item[1] -= item[2]
            item[2] *= 0.97
            item[3] -= 0.025 if playing else 0.06
        self.items = [i for i in self.items if i[1] >= 0 and i[3] > 0][-600:]
        return bool(self.items)


BRAILLE_BITS = ((0x01, 0x08), (0x02, 0x10), (0x04, 0x20), (0x40, 0x80))   # [row][col] in a cell


# ---------------------------------------------------------------- the window


def fmt_time(seconds):
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


class App:
    def __init__(self, stdscr):
        self.s = stdscr
        self.status = {"state": "unknown"}
        self.polled_at = 0.0
        self.error = ""
        self.message, self.message_until = "", 0.0
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.covers = {}                        # (url, size) → rows of pixels, or None while loading
        self.colours = [SPOTIFY_GREEN]
        self.colour_for = None
        self.pairs = {}
        self.bars = Bars()
        self.sparks = Sparks()
        self.style = 0
        self.vis = (0, 0)                       # the visuals' width and rows, from the last frame
        self.view = "now"                       # or "list": the songs played while open
        self.history, self.chosen = [], 0
        self.seekbar = None                     # (row, first column, width, length) of the progress bar
        self.has_256 = curses.COLORS >= 256
        threading.Thread(target=self.poll_loop, daemon=True).start()

    # -- state --

    def poll_loop(self):
        while True:
            text, error = osascript(STATUS_SCRIPT)
            with self.lock:
                self.error = error or ""
                if not error:
                    self.status = parse_status(text)
                    self.polled_at = time.monotonic()
                    self.remember(self.status)
            self.wake.wait(POLL_SECONDS)
            self.wake.clear()

    def remember(self, status):
        """Add the song to the played list when a new one starts. Called with the lock held."""
        track = status.get("id")
        if not track or (self.history and self.history[0]["id"] == track):
            return
        self.history.insert(0, {"id": track, "name": status.get("name", ""), "artist": status.get("artist", ""),
                                "at": time.strftime("%H:%M")})
        del self.history[HISTORY_MAX:]
        if self.view == "list" and self.chosen:
            self.chosen += 1                    # stay on the same song as the list grows at the top

    def snapshot(self):
        with self.lock:
            return dict(self.status), self.polled_at, self.error

    def position(self, status, polled_at):
        """Where in the song it is now: the last answer moved on by the time since, while playing."""
        pos = status.get("position", 0.0)
        if status.get("state") == "playing":
            pos += time.monotonic() - polled_at
        return min(pos, status.get("duration", pos) or pos)

    def say(self, text):
        self.message, self.message_until = text, time.monotonic() + 3

    def do(self, name, **kw):
        error = command(name, **kw)
        if error:
            self.say(error)
        self.wake.set()                         # ask again now rather than on the next tick

    def seek(self, seconds):
        """Jump to a point in the song, and show it there at once rather than after the next poll."""
        status, polled_at, _ = self.snapshot()
        length = status.get("duration", 0)
        if not length:
            return
        seconds = max(0.0, min(length - 1, seconds))
        self.do("seek", seconds=seconds)
        with self.lock:
            self.status["position"], self.polled_at = seconds, time.monotonic()

    def step_visuals(self, now, playing):
        """Advance the visuals one frame. Returns True while anything still moves."""
        moving = self.bars.step(now, playing)
        if STYLES[self.style] == "sparks":
            energy = sum(self.bars.heights) / max(1, len(self.bars.heights))
            moving |= self.sparks.step(playing, self.vis[0], self.vis[1], energy)
        return moving

    # -- colour --

    def pair(self, fg, bg=-1):
        """A colour pair for two 256-colour indexes, made the first time it's needed."""
        key = (fg, bg)
        if key not in self.pairs:
            n = len(self.pairs) + 10
            if n >= curses.COLOR_PAIRS:          # out of pairs: start over (a new cover, usually)
                self.pairs.clear()
                n = 10
            curses.init_pair(n, fg, bg)
            self.pairs[key] = n
        return curses.color_pair(self.pairs[key])

    def cover(self, url, size):
        """The cover's pixels if loaded; starts loading it in the background otherwise."""
        if not url or not self.has_256:
            return None
        key = (url, size)
        if key not in self.covers:
            self.covers[key] = None

            def load():
                self.covers[key] = load_cover(url, size) or []
            threading.Thread(target=load, daemon=True).start()
        rows = self.covers[key]
        if rows and self.colour_for != url:
            self.colours, self.colour_for = palette_from(rows), url
        return rows

    # -- drawing --

    def put(self, y, x, text, attr=0):
        h, w = self.s.getmaxyx()
        if 0 <= y < h and 0 <= x < w:
            try:
                self.s.addnstr(y, x, text, max(0, w - x - (1 if y == h - 1 else 0)), attr)
            except curses.error:
                pass

    def draw(self):
        s = self.s
        s.erase()
        h, w = s.getmaxyx()
        if w < MIN_W or h < MIN_H:
            self.put(0, 0, f"window too small — needs {MIN_W}×{MIN_H}")
            s.refresh()
            return
        status, polled_at, error = self.snapshot()
        green = self.pair(xterm256(SPOTIFY_GREEN)) if self.has_256 else curses.color_pair(2)
        dim = curses.color_pair(1)
        self.put(0, 2, "Spotify", green | curses.A_BOLD)

        state = status.get("state")
        if error and state == "unknown":
            for n, line in enumerate(textwrap.wrap(error, w - 4)):
                self.put(2 + n, 2, line, curses.color_pair(3) | curses.A_BOLD)
        elif state in ("not running", "unknown"):
            self.put(2, 2, "Spotify isn't running." if state == "not running" else "Asking Spotify…",
                     curses.A_BOLD)
            if state == "not running":
                self.put(3, 2, "o opens it.", dim)
        elif state == "stopped":
            self.put(2, 2, "Nothing is playing.", curses.A_BOLD)
        else:
            self.draw_track(status, polled_at, h, w)

        if time.monotonic() < self.message_until:
            self.put(h - 1, 2, self.message, curses.color_pair(3))
        else:
            if self.view == "list":
                keys = ["↑↓ choose  enter play it  tab back  space ⏯  q quit", "↑↓ enter tab q"]
            else:
                keys = ["space ⏯  ← → prev/next  [ ] seek  +/- vol  s shuffle  r repeat  v style  tab played  q quit",
                        "space ⏯  ←→ ⏮⏭  [ ] seek  +/- vol  v style  tab played  q",
                        "space ←→ [ ] +- v tab q"]
            self.put(h - 1, 2, next((k for k in keys if len(k) <= w - 4), keys[-1]), dim)
        s.refresh()

    def draw_track(self, status, polled_at, h, w):
        dim = curses.color_pair(1)
        size = min(COVER_MAX, (h - BAR_ROWS - 5) * 2, w // 3) // 2 * 2
        show_cover = size >= 12 and self.has_256
        x0 = 2 + (size + 3 if show_cover else 0)
        if show_cover:
            rows = self.cover(status.get("artwork"), size)
            for cy in range(size // 2):
                for cx in range(size):
                    if rows:                    # upper pixel as the foreground of ▀, lower as its background
                        top, bottom = rows[2 * cy][cx], rows[2 * cy + 1][cx]
                        self.put(2 + cy, 2 + cx, "▀", self.pair(xterm256(top), xterm256(bottom)))
                    else:
                        self.put(2 + cy, 2 + cx, "░", dim)
        else:
            self.cover(status.get("artwork"), 12)   # still worth having for the bars' colours

        room = w - x0 - 2
        y = 2
        info_bottom = max(y + 9, 2 + size // 2 if show_cover else 0)
        self.seekbar = None
        if self.view == "list":
            self.draw_list(status, x0, y, room, info_bottom - y)
        else:
            self.draw_info(status, polled_at, x0, y, room)

        # The visuals take what's left between the controls and the footer, up to BAR_ROWS.
        rows = min(BAR_ROWS, h - 2 - info_bottom)
        if rows >= 1:
            self.draw_visuals(h - 2 - rows, w, rows)

    def draw_info(self, status, polled_at, x0, y, room):
        dim = curses.color_pair(1)
        self.put(y, x0, status.get("name", ""), curses.A_BOLD)
        self.put(y + 1, x0, status.get("artist", ""))
        self.put(y + 2, x0, status.get("album", ""), dim)

        pos, length = self.position(status, polled_at), status.get("duration", 0)
        left, right = fmt_time(pos), fmt_time(length)
        bar = max(10, room - len(left) - len(right) - 2)
        done = int(bar * pos / length) if length else 0
        accent = self.pair(xterm256(self.colours[0])) if self.has_256 else curses.color_pair(2)
        self.seekbar = (y + 4, x0 + len(left) + 1, bar, length)
        self.put(y + 4, x0, left, dim)
        self.put(y + 4, x0 + len(left) + 1, "━" * done, accent | curses.A_BOLD)
        self.put(y + 4, x0 + len(left) + 1 + done, "─" * (bar - done), dim)
        self.put(y + 4, x0 + len(left) + 2 + bar, right, dim)

        playing = status.get("state") == "playing"
        self.put(y + 6, x0, "⏮   " + ("⏸" if playing else "▶") + "   ⏭", curses.A_BOLD)
        self.put(y + 6, x0 + 13, "playing" if playing else "paused", dim)
        vol = status.get("volume", 0)
        vbar = 10
        filled = round(vbar * vol / 100)
        self.put(y + 8, x0, "vol ", dim)
        self.put(y + 8, x0 + 4, "━" * filled, accent)
        self.put(y + 8, x0 + 4 + filled, "─" * (vbar - filled), dim)
        self.put(y + 8, x0 + 5 + vbar, f"{vol}%", dim)
        flags = [("shuffle", status.get("shuffle")), ("repeat", status.get("repeat"))]
        fx = x0 + 11 + vbar
        for name, on in flags:
            self.put(y + 8, fx, name, accent | curses.A_BOLD if on else dim)
            fx += len(name) + 2

    def draw_list(self, status, x0, y, room, height):
        """The songs played while open, newest first; the one playing now is marked."""
        dim = curses.color_pair(1)
        accent = self.pair(xterm256(self.colours[0])) if self.has_256 else curses.color_pair(2)
        with self.lock:
            history = list(self.history)
        self.put(y, x0, f"Played while open ({len(history)})", curses.A_BOLD)
        if not history:
            self.put(y + 2, x0, "nothing yet", dim)
            return
        self.chosen = max(0, min(self.chosen, len(history) - 1))
        visible = max(1, height - 2)
        first = max(0, min(self.chosen - visible // 2, len(history) - visible))
        for n, item in enumerate(history[first:first + visible]):
            i = first + n
            now = item["id"] == status.get("id") and i == 0
            line = f"{'▶' if now else ' '} {item['at']}  {item['name']} — {item['artist']}"
            attr = accent | curses.A_BOLD if now else 0
            if i == self.chosen:
                attr |= curses.A_REVERSE
            self.put(y + 2 + n, x0, line[:room].ljust(min(room, 60)), attr)

    def draw_visuals(self, top, w, rows):
        width = w - 4
        self.vis = (width, rows)
        count = max(4, width // BAR_W)
        if len(self.bars.heights) != count:
            self.bars.resize(count)
        style = STYLES[self.style]
        if style == "wave":
            self.draw_wave(top, width, rows)
        elif style == "sparks":
            self.draw_sparks(top, width, rows)
        else:
            self.draw_bars(top, rows, mirror=style == "mirror")

    def colour_at(self, fraction):
        return self.pair(xterm256(mix(self.colours, fraction))) if self.has_256 else curses.color_pair(2)

    def draw_bars(self, top, bar_rows, mirror=False):
        count = len(self.bars.heights)
        for i, height in enumerate(self.bars.heights):
            attr = self.colour_at(i / max(1, count - 1))
            x = 2 + i * BAR_W
            if not mirror:
                eighths = round(height * bar_rows * 8)
                for row in range(bar_rows):
                    level = max(0, min(8, eighths - row * 8))
                    if level:
                        self.put(top + bar_rows - 1 - row, x, EIGHTHS[level], attr)
                continue
            # Mirrored: up from the middle in eighths, and the same height down in halves.
            half = bar_rows // 2
            middle = top + half
            eighths = round(height * max(1, half) * 8)
            for row in range(half):
                level = max(0, min(8, eighths - row * 8))
                if level:
                    self.put(middle - 1 - row, x, EIGHTHS[level], attr)
            halves = round(height * (bar_rows - half) * 2)
            for row in range(bar_rows - half):
                level = max(0, min(2, halves - row * 2))
                if level:
                    self.put(middle + row, x, "█" if level == 2 else "▀", attr)

    def draw_wave(self, top, width, rows):
        """Two waves in braille dots, their height following the bars' mean."""
        now = time.monotonic()
        energy = sum(self.bars.heights) / max(1, len(self.bars.heights))
        dots_w, dots_h = width * 2, rows * 4
        middle = (dots_h - 1) / 2
        cells = {}
        for k, (amp, speed, freq) in enumerate(((1.0, 3.0, 0.11), (0.55, -2.1, 0.07))):
            previous = None
            for x in range(dots_w):
                swell = 0.65 + 0.35 * math.sin(x * 0.023 - now * 1.3 + k)
                y = middle + amp * energy * middle * swell * math.sin(x * freq + now * speed + k * 2)
                y = int(round(max(0, min(dots_h - 1, y))))
                span = range(min(y, previous), max(y, previous) + 1) if previous is not None else (y,)
                for yy in span:                 # join steep steps so the line stays unbroken
                    key = (x // 2, yy // 4)
                    cells[key] = cells.get(key, 0) | BRAILLE_BITS[yy % 4][x % 2]
                previous = y
        for (cx, cy), bits in cells.items():
            self.put(top + cy, 2 + cx, chr(0x2800 + bits), self.colour_at(cx / max(1, width - 1)) | curses.A_BOLD)

    def draw_sparks(self, top, width, rows):
        for x, y, _, life in self.sparks.items:
            ch = "✦" if life > 0.7 else "•" if life > 0.4 else "·"
            attr = self.colour_at(x / max(1, width - 1)) | (curses.A_BOLD if life > 0.5 else 0)
            self.put(top + int(y), 2 + int(x), ch, attr)

    # -- keys --

    def handle(self, ch):
        status, polled_at, _ = self.snapshot()
        if ch in (ord("q"), ord("Q")):
            return False
        if ch == curses.KEY_MOUSE:
            self.click()
        elif ch in (ord("\t"), curses.KEY_BTAB) or (ch == 27 and self.view == "list"):
            self.view = "now" if self.view == "list" or ch == 27 else "list"
            self.chosen = 0
        elif self.view == "list" and ch in (curses.KEY_UP, ord("k")):
            self.chosen = max(0, self.chosen - 1)
        elif self.view == "list" and ch in (curses.KEY_DOWN, ord("j")):
            self.chosen += 1                    # draw_list keeps it within the list
        elif self.view == "list" and ch in (10, 13, curses.KEY_ENTER):
            with self.lock:
                item = self.history[self.chosen] if self.chosen < len(self.history) else None
            if item:
                self.do("play", uri=item["id"])
                self.say(f"playing {item['name']}")
        elif ch in (ord(" "), ord("p"), 10, 13):
            self.do("playpause")
        elif ch == ord("["):
            self.seek(self.position(status, polled_at) - SEEK_STEP)
        elif ch == ord("]"):
            self.seek(self.position(status, polled_at) + SEEK_STEP)
        elif ch == ord("v"):
            self.style = (self.style + 1) % len(STYLES)
            self.sparks.items.clear()
            self.say(f"style: {STYLES[self.style]}")
        elif ch in (curses.KEY_RIGHT, ord("n"), ord("l")):
            self.do("next")
        elif ch in (curses.KEY_LEFT, ord("b"), ord("h")):
            self.do("previous")
        elif ch in (ord("+"), ord("="), curses.KEY_UP):
            self.do("volume", volume=min(100, status.get("volume", 0) + VOLUME_STEP))
        elif ch in (ord("-"), ord("_"), curses.KEY_DOWN):
            self.do("volume", volume=max(0, status.get("volume", 0) - VOLUME_STEP))
        elif ch == ord("s"):
            self.do("shuffle")
            self.say("shuffle off" if status.get("shuffle") else "shuffle on")
        elif ch == ord("r"):
            self.do("repeat")
            self.say("repeat off" if status.get("repeat") else "repeat on")
        elif ch == ord("o"):
            subprocess.run(["open", "-a", "Spotify"], capture_output=True)
            self.wake.set()
        return True

    def click(self):
        """A click on the progress bar seeks to that point."""
        try:
            _, x, y, _, _ = curses.getmouse()
        except curses.error:
            return
        if self.seekbar:
            row, first, width, length = self.seekbar
            if y == row and first <= x < first + width:
                self.seek((x - first + 0.5) / width * length)


def run(stdscr):
    curses.curs_set(0)
    curses.use_default_colors()
    curses.init_pair(1, 8 if curses.COLORS > 8 else curses.COLOR_WHITE, -1)   # dim
    curses.init_pair(2, curses.COLOR_GREEN, -1)
    curses.init_pair(3, curses.COLOR_RED, -1)
    stdscr.keypad(True)
    curses.mousemask(curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED)
    curses.mouseinterval(0)
    app = App(stdscr)
    while True:
        status, _, _ = app.snapshot()
        moving = app.step_visuals(time.monotonic(), status.get("state") == "playing")
        app.draw()
        stdscr.timeout(FRAME_MS if moving else IDLE_MS)
        ch = stdscr.getch()
        if ch != -1 and not app.handle(ch):
            return


def print_once():
    text, error = osascript(STATUS_SCRIPT)
    if error:
        print(f"Spotify: {error}", file=sys.stderr)
        return 1
    status = parse_status(text)
    if status["state"] in ("not running", "stopped", "unknown"):
        print({"not running": "Spotify isn't running.", "stopped": "Nothing is playing."}.get(
            status["state"], "Spotify gave an answer this doesn't understand."))
        return 0
    print(f"{'▶' if status['state'] == 'playing' else '⏸'} {status['name']} — {status['artist']}")
    print(f"  {status['album']}  ·  {fmt_time(status['position'])} / {fmt_time(status['duration'])}"
          f"  ·  vol {status['volume']}%")
    return 0


def main():
    parser = argparse.ArgumentParser(description="A remote for the Spotify app, with the cover and animated bars.")
    parser.add_argument("--once", action="store_true", help="print what's playing and exit")
    for name in ("playpause", "next", "previous"):
        parser.add_argument(f"--{name}", action="store_true", help=f"send {name} to Spotify and exit")
    args = parser.parse_args()
    for name in ("playpause", "next", "previous"):
        if getattr(args, name):
            error = command(name)
            if error:
                print(f"Spotify: {error}", file=sys.stderr)
            raise SystemExit(1 if error else 0)
    if args.once or not sys.stdout.isatty():
        raise SystemExit(print_once())
    locale.setlocale(locale.LC_ALL, "")
    curses.set_escdelay(25)
    try:
        curses.wrapper(run)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
