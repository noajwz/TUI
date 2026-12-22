#!/usr/bin/env python3
"""Spotify remote — play/pause, previous, next, seeking, volume, shuffle and repeat for the
Spotify app, with the album cover in colour, animated visuals in four styles, a list of the
songs played while it's open, the global top 100 (daily, weekly and all time) to play from, a
sleep timer that fades out, and stats of what you've listened to (macOS).

It talks to the Spotify desktop app through AppleScript (`osascript`), so there is no login.
The network is used for the cover image and, once you open the charts, for kworb.net's pages.
The first run makes macOS ask whether the terminal may control Spotify.

The stats only know what played while this was open: a song counts once you've heard 30 seconds
of it. They are kept in ~/.local/state/spotify_tui/history.json.

The visuals are decoration: Spotify doesn't share its audio, so they move while a song plays and
settle when it's paused, coloured from the cover, but they don't follow the sound.
"""

import argparse
import colorsys
import curses
import json
import locale
import math
import os
import random
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from html.parser import HTMLParser

POLL_SECONDS = 1.0             # how often Spotify is asked what it's playing
OSA_TIMEOUT = 4
FRAME_MS = 50                  # the bars' frame time while playing
IDLE_MS = 500                  # and once everything has settled
VOLUME_STEP = 10
VIEWS = (("now", "Now playing"), ("list", "Played"), ("chart", "Charts"), ("stats", "Stats"))   # Tab goes round them
SLEEP_CHOICES = (15, 30, 45, 60, 90, "song")    # minutes, then the end of this song; t steps through, then off
SLEEP_FADE = 60                # seconds over which the volume falls before the sleep timer pauses
MIN_LISTEN = 30                # seconds of a song heard before it counts as played in the stats
HISTORY_FILE = os.path.expanduser("~/.local/state/spotify_tui/history.json")
# (key, label, days, buckets in the strip, what one bucket is); "all" spans from the first play
PERIODS = (("week", "7 days", 7, 7, "day"), ("month", "30 days", 30, 30, "day"),
           ("year", "Year", 364, 52, "week"), ("all", "All time", None, 40, ""))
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
    "pause": "pause",                           # not playpause: the sleep timer must never start anything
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


# ---------------------------------------------------------------- the charts
#
# The global top 100 in three charts, scraped from kworb.net (no key; a third-party summary of
# Spotify's own charts). Each is fetched the first time it's shown, and again only on r.

KWORB = "https://kworb.net/spotify/"
TOP_N = 100
# (key, label, page, column heading over the bars)
CHARTS = [
    ("daily", "Daily", "country/global_daily.html", "per day"),
    ("weekly", "Weekly", "country/global_weekly.html", "per week"),
    ("alltime", "All time", "songs.html", "all time"),
]
CHART_MIN_W, CHART_MIN_H = 50, 14
CHART_CHROME = 8               # title, chart names, headings, rule, two detail lines, now playing, keys
RANK_W, MOVE_W, VALUE_W = 3, 4, 6
TITLE_MAX, ARTIST_MAX = 46, 24
ARTIST_MIN_LABEL = 40          # below this the artist only appears in the detail lines
ACROSS = " ▏▎▍▌▋▊▉"            # eighths of a cell from the left, for the chart's bars
TRACK_RE = re.compile(r"/track/(\w+)")
DATE_RE = re.compile(r'class="pagetitle">[^<]*?(\d{4}/\d{2}/\d{2})')


@dataclass
class Song:
    rank: int
    artist: str
    title: str
    streams: int
    track_id: str = ""
    row: dict = field(default_factory=dict)    # the page's cells by column heading


@dataclass
class Chart:
    key: str
    date: str
    songs: list
    sel: int = 0
    top: int = 0


class TableParser(HTMLParser):
    """Headings and rows of the first table on the page, plus each row's track id if it links one."""

    def __init__(self):
        super().__init__()
        self.headers = []
        self.rows = []
        self.cell = None
        self.row = None
        self.track_id = ""
        self.done = False

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        if tag == "tr":
            self.row, self.track_id = [], ""
        elif tag in ("th", "td"):
            self.cell = []
        elif tag == "a" and self.cell is not None:
            match = TRACK_RE.search(dict(attrs).get("href") or "")
            if match:
                self.track_id = match.group(1)

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if self.done:
            return
        if tag in ("th", "td") and self.cell is not None:
            text = "".join(self.cell).strip()
            self.cell = None
            if tag == "th":
                self.headers.append(text)
            elif self.row is not None:
                self.row.append(text)
        elif tag == "tr":
            if self.row:
                self.rows.append((self.row, self.track_id))
            self.row = None
        elif tag == "table":
            self.done = True


def parse_int(text):
    try:
        return int(re.sub(r"[^\d-]", "", text or ""))
    except ValueError:
        return None


def parse_chart(key, html):
    """Page HTML → Chart. Columns are found by heading, so a reordered table still parses."""
    parser = TableParser()
    parser.feed(html)
    if "Artist and Title" not in parser.headers or "Streams" not in parser.headers:
        raise ValueError("the kworb page no longer has the expected table")
    songs = []
    for cells, track_id in parser.rows:
        if len(cells) != len(parser.headers):
            continue
        row = dict(zip(parser.headers, cells))
        streams = parse_int(row["Streams"])
        if streams is None:
            continue
        artist, sep, title = row["Artist and Title"].partition(" - ")
        if not sep:
            artist, title = "", artist
        songs.append(Song(parse_int(row.get("Pos")) or len(songs) + 1, artist, title, streams, track_id, row))
        if len(songs) == TOP_N:
            break
    if not songs:
        raise ValueError("the kworb page has no songs in its table")
    match = DATE_RE.search(html)
    return Chart(key, match.group(1) if match else "", songs)


def fetch_chart(key):
    page = next(c[2] for c in CHARTS if c[0] == key)
    req = urllib.request.Request(KWORB + page, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            html = resp.read().decode("utf-8", "replace")
        return parse_chart(key, html), None
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code} from kworb.net"
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return None, f"network error: {getattr(e, 'reason', e)}"
    except ValueError as e:
        return None, str(e)


def song_link(song):
    """The song in the Spotify app, or a search there when the chart doesn't link it."""
    if song.track_id:
        return f"spotify:track:{song.track_id}"
    return "spotify:search:" + urllib.parse.quote(f"{song.artist} {song.title}")


def fmt_big(value):
    for limit, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(value) >= limit * 0.9995:       # so 999.6M reads 1.00B and not 1.00e+03M
            return f"{value / limit:#.3g}".rstrip(".") + suffix
    return str(value)


def cwidth(text):
    """Display columns: titles here include CJK, accents and emoji, so len() is wrong."""
    width = 0
    for ch in text:
        if unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            continue
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def fit(text, width):
    """Clip with an ellipsis and pad to exactly `width` display columns."""
    if width <= 0:
        return ""
    if cwidth(text) > width:
        kept, used = [], 0
        for ch in text:
            w = cwidth(ch)
            if used + w > width - 1:
                break
            kept.append(ch)
            used += w
        text = "".join(kept) + "…"
    return text + " " * (width - cwidth(text))


def stream_bar(value, top, width):
    """A bar from zero in eighths of a cell; anything above zero shows at least a sliver."""
    eighths = round(value / top * width * 8) if top > 0 else 0
    if value > 0:
        eighths = max(eighths, 1)
    full, part = divmod(min(eighths, width * 8), 8)
    return "█" * full + (ACROSS[part] if part else "")


def move_cell(text):
    """kworb's P+ column → (cell text, style). NEW and RE fall through as they are."""
    if text == "=":
        return "=", "dim"
    change = parse_int(text)
    if change is None:
        return text, "fresh"
    return (f"▲{change}", "up") if change > 0 else (f"▼{-change}", "down")


def detail(song):
    """The selected song's numbers, most useful first; whatever the chart lacks is left out."""
    row = song.row
    streams = f"{song.streams:,} streams"
    change = parse_int(row.get("Streams+"))
    if change is not None:
        streams += f" ({change:+,})"
    parts = [streams]
    daily = parse_int(row.get("Daily"))
    if daily is not None:
        parts.append(f"{daily:,} a day")
    peak = parse_int(row.get("Pk"))
    if peak is not None:
        times = parse_int(row.get("(x?)"))
        parts.append(f"peak #{peak}" + (f" ×{times}" if times else ""))
    days = parse_int(row.get("Days"))
    if days is not None:
        parts.append(f"{days} day" + ("" if days == 1 else "s"))
    weeks = parse_int(row.get("Wks"))
    if weeks is not None:
        parts.append(f"{weeks} week" + ("" if weeks == 1 else "s"))
    week = parse_int(row.get("7Day"))
    if week is not None:
        parts.append(f"7-day {fmt_big(week)}")
    total = parse_int(row.get("Total"))
    if total is not None:
        parts.append(f"total {fmt_big(total)}")
    return "  ".join(parts)


def columns(width, has_move):
    """Column widths for a window `width` wide. Whatever the labels can't use goes to the bars."""
    avail = width - RANK_W - 1 - (MOVE_W + 1 if has_move else 0) - VALUE_W - 2
    bar_w = max(10, avail // 4)
    label = avail - bar_w - 1
    if label >= ARTIST_MIN_LABEL:
        artist = min(ARTIST_MAX, label * 2 // 5)
        title = min(TITLE_MAX, label - artist - 1)
    else:
        artist, title = 0, label
    used = title + (artist + 1 if artist else 0)
    return {"move": MOVE_W if has_move else 0, "title": title, "artist": artist, "bar": avail - used - 1}


def row_runs(song, top, cols):
    """One chart row as (text, style) runs; the screen and --once each map styles to their colours."""
    runs = [(f"{song.rank:>{RANK_W}} ", "text")]
    if cols["move"]:
        move, style = move_cell(song.row.get("P+", ""))
        runs += [(fit(move, cols["move"]), style), (" ", "text")]
    runs.append((fit(song.title, cols["title"]) + " ", "text"))
    if cols["artist"]:
        runs.append((fit(song.artist, cols["artist"]) + " ", "dim"))
    runs.append((f"{fmt_big(song.streams):>{VALUE_W}} ", "text"))
    runs.append((" " + stream_bar(song.streams, top, cols["bar"]), "bar"))
    return runs


def heading_text(key, cols):
    label = next(c[3] for c in CHARTS if c[0] == key)
    text = f"{'#':>{RANK_W}} "
    if cols["move"]:
        text += fit("move", cols["move"]) + " "
    text += fit("song", cols["title"]) + " "
    if cols["artist"]:
        text += fit("artist", cols["artist"]) + " "
    return text[:-1] + "streams  " + label


# ---------------------------------------------------------------- sleep timer and stats


def sleep_action(timer, status, now):
    """What the sleep timer does on one poll: (commands, finished). It keeps its bookkeeping in
    `timer`. A minutes timer fades the volume over its last SLEEP_FADE seconds, pauses, and puts
    the volume back. A song timer pauses as the song it was set on ends; skipping on moves it to
    the next song, and a song that ran out between polls pauses the one after it at once."""
    playing = status.get("state") == "playing"
    if timer["choice"] == "song":
        track = status.get("id")
        if not track:                           # stopped, or Spotify quit
            return [], True
        left = status.get("duration", 0) - status.get("position", 0)
        if track != timer["id"]:
            if timer.get("left") is not None and timer["left"] > POLL_SECONDS + 2:
                timer["id"], timer["left"] = track, left
                return [], False
            return ([("pause",)] if playing else []), True
        timer["left"] = left
        if playing and left <= POLL_SECONDS + 0.5:
            return [("pause",)], True
        return [], False
    left = timer["until"] - now
    if left <= 0:
        commands = [("pause",)] if playing else []
        if timer.get("volume") is not None:
            commands.append(("volume", timer["volume"]))
        return commands, True
    if playing and left <= SLEEP_FADE:
        if timer.get("volume") is None:
            timer["volume"] = status.get("volume", 0)
        target = round(timer["volume"] * left / SLEEP_FADE)
        if target != status.get("volume"):
            return [("volume", target)], False
    return [], False


def sleep_text(timer, now):
    if not timer:
        return ""
    if timer["choice"] == "song":
        return "sleep after song"
    left = max(0, timer["until"] - now)
    return f"sleep {fmt_time(left)}" + (" fading" if left <= SLEEP_FADE else "")


def load_plays(path):
    """(plays, note, writable). A file that doesn't parse is moved aside, never written over."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        keys = {"id", "name", "artist", "at", "secs"}
        return [p for p in data.get("plays", []) if isinstance(p, dict) and keys <= p.keys()], "", True
    except FileNotFoundError:
        return [], "", True
    except (OSError, ValueError, AttributeError) as e:
        aside = path + ".bad"
        try:
            os.replace(path, aside)
        except OSError:
            return [], f"couldn't read the history ({e}), so nothing new is saved", False
        return [], f"the history didn't read, so it was moved to {aside}", True


def save_plays(path, plays):
    """Write the history whole, through a temporary file. Returns an error, or None."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "plays": plays}, fh, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError as e:
        return f"couldn't save the history: {e}"
    return None


def period_span(key, plays, today=None):
    """(start, end, buckets) in epoch seconds for a period: whole days up to the end of today."""
    _, _, days, buckets, _ = next(pp for pp in PERIODS if pp[0] == key)
    today = today or date.today()
    end = datetime.combine(today + timedelta(days=1), datetime.min.time()).timestamp()
    if days is None:
        first = min((p["at"] for p in plays), default=end - 86400)
        start = datetime.combine(date.fromtimestamp(first), datetime.min.time()).timestamp()
        buckets = max(1, min(buckets, round((end - start) / 86400)))
    else:
        start = datetime.combine(today - timedelta(days=days - 1), datetime.min.time()).timestamp()
    return start, end, buckets


def summarize(plays, start, end, buckets):
    """Plays, time, artists and songs ranked by plays (then time), and listening time per bucket."""
    artists, songs, strip = {}, {}, [0.0] * buckets
    count, secs = 0, 0.0
    span = (end - start) / buckets
    for p in plays:
        if not start <= p["at"] < end:
            continue
        count += 1
        secs += p["secs"]
        strip[min(buckets - 1, int((p["at"] - start) / span))] += p["secs"]
        a = artists.setdefault(p["artist"] or "unknown artist", {"name": p["artist"] or "unknown artist",
                                                                 "plays": 0, "secs": 0.0})
        a["plays"] += 1
        a["secs"] += p["secs"]
        song = songs.setdefault(p["id"], {"id": p["id"], "plays": 0, "secs": 0.0})
        song.update(name=p["name"], artist=p["artist"])          # the latest spelling wins
        song["plays"] += 1
        song["secs"] += p["secs"]

    def ranked(items):
        return sorted(items, key=lambda x: (-x["plays"], -x["secs"], x["name"].lower()))
    return {"plays": count, "secs": secs, "artists": ranked(artists.values()), "songs": ranked(songs.values()),
            "strip": strip}


def fmt_span(secs, short=False):
    hours, minutes = divmod(int(secs // 60), 60)
    if short:
        return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


# ---------------------------------------------------------------- the window


def fmt_time(seconds):
    seconds = max(0, int(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


class App:
    def __init__(self, stdscr, view="now", chart="daily", sleep=None):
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
        self.view = "now"                       # a key of VIEWS
        self.history, self.chosen = [], 0
        self.seekbar = None                     # (row, first column, width, length) of the progress bar
        self.has_256 = curses.COLORS >= 256
        self.chart_key = chart
        self.charts = {}                        # key → Chart, fetched the first time it's shown
        self.chart_loading = set()
        self.chart_error = {}
        self.chart_rows = None                  # (first row, first song, rows) on screen, for clicks
        self.sleep = None                       # the sleep timer: a dict for sleep_action(), or None
        self.sleep_lock = threading.Lock()      # held while the timer sends commands, not for drawing
        if sleep:
            self.sleep = {"choice": sleep, "until": time.time() + sleep * 60, "volume": None}
        self.plays, self.history_note, self.history_writable = load_plays(HISTORY_FILE)
        self.current = None                     # the song being heard: what counts towards a play
        self.last_poll = None
        self.period, self.stat_sel, self.stat_top = "week", 0, 0
        self.stats_cache = (None, None)
        threading.Thread(target=self.poll_loop, daemon=True).start()
        self.set_view(view)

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
                    finished = self.account(self.status)
                status = dict(self.status)
            if not error:
                if finished:
                    self.save_history()
                self.tick_sleep(status)
            self.wake.wait(POLL_SECONDS)
            self.wake.clear()

    def account(self, status):
        """Count the time heard towards the song playing. Returns True when a play was finished and
        recorded (it needs saving). Called with the lock held."""
        now = time.monotonic()
        gap = min(now - self.last_poll, 3 * POLL_SECONDS) if self.last_poll else 0.0
        self.last_poll = now
        track, cur, finished = status.get("id"), self.current, False
        position = status.get("position", 0.0)
        # the same song back at its start (repeat one, or ⏮): a new play
        again = cur and track == cur["id"] and position < 3 and cur["pos"] > position + 5
        if cur and (track != cur["id"] or again):
            finished = self.finish_current()
            cur = None
        if cur is None and track:
            cur = self.current = {"id": track, "name": status.get("name", ""), "artist": status.get("artist", ""),
                                  "album": status.get("album", ""), "at": int(time.time()), "secs": 0.0, "pos": 0.0}
        if cur:
            if status.get("state") == "playing":
                cur["secs"] += gap
            cur["pos"] = position
        return finished

    def finish_current(self):
        """Record the song being heard if enough of it was. Called with the lock held."""
        cur, self.current = self.current, None
        if not cur or cur["secs"] < MIN_LISTEN:
            return False
        self.plays.append({"id": cur["id"], "name": cur["name"], "artist": cur["artist"], "album": cur["album"],
                           "at": cur["at"], "secs": int(cur["secs"])})
        return True

    def save_history(self):
        if not self.history_writable:
            return
        with self.lock:
            plays = list(self.plays)
        error = save_plays(HISTORY_FILE, plays)
        if error:
            self.say(error)

    def close(self):
        """On quitting: the song being heard counts if it got far enough, and a fade gives the volume back."""
        with self.lock:
            finished = self.finish_current()
        if finished:
            self.save_history()
        self.cancel_sleep()

    # -- the sleep timer --

    def tick_sleep(self, status):
        with self.sleep_lock:
            timer = self.sleep
            if not timer:
                return
            commands, finished = sleep_action(timer, status, time.time())
            for cmd in commands:
                if cmd[0] == "volume":
                    command("volume", volume=cmd[1])
                else:
                    command(cmd[0])
            if finished:
                self.sleep = None
                self.say("the sleep timer paused Spotify" if ("pause",) in commands else "sleep timer done")
        if commands:
            self.wake.set()

    def next_sleep(self, status):
        """t: the next of SLEEP_CHOICES, or off after the last."""
        timer = self.sleep
        choice = timer["choice"] if timer else None
        i = SLEEP_CHOICES.index(choice) + 1 if choice in SLEEP_CHOICES else 0
        self.cancel_sleep()                     # gives the volume back if a fade had begun
        choice = SLEEP_CHOICES[i] if i < len(SLEEP_CHOICES) else None
        if choice == "song" and not status.get("id"):
            choice = None                       # nothing playing to wait for the end of
        if choice is None:
            self.say("sleep timer off")
            return
        with self.sleep_lock:
            if choice == "song":
                self.sleep = {"choice": "song", "id": status["id"], "left": None}
            else:
                self.sleep = {"choice": choice, "until": time.time() + choice * 60, "volume": None}
        self.say("pausing at the end of this song — t again turns it off" if choice == "song"
                 else f"pausing in {choice} min, the last minute fading out — t for longer, T off")

    def cancel_sleep(self):
        with self.sleep_lock:
            timer, self.sleep = self.sleep, None
            if timer and timer.get("volume") is not None:
                command("volume", volume=timer["volume"])
        self.wake.set()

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
        """Send a command; returns its error, which is also shown, or None."""
        error = command(name, **kw)
        if error:
            self.say(error)
        self.wake.set()                         # ask again now rather than on the next tick
        return error

    def set_view(self, view):
        self.view, self.chosen = view, 0
        if view == "chart":
            self.show_chart()

    # -- the charts --

    def chart(self):
        with self.lock:
            return self.charts.get(self.chart_key)

    def show_chart(self, key=None):
        self.chart_key = key or self.chart_key
        if self.chart() is None:
            self.load_chart()

    def load_chart(self):
        """Fetch the current chart on a thread. A failed refresh keeps the chart on screen and says so."""
        key = self.chart_key
        with self.lock:
            if key in self.chart_loading:
                return
            self.chart_loading.add(key)

        def work():
            chart, error = fetch_chart(key)
            with self.lock:
                self.chart_loading.discard(key)
                self.chart_error[key] = error or ""
                old = self.charts.get(key)
                if chart:
                    if old:
                        chart.sel, chart.top = min(old.sel, len(chart.songs) - 1), old.top
                    self.charts[key] = chart
            if error and old:
                self.say(f"couldn't refresh the chart: {error}")
        threading.Thread(target=work, daemon=True).start()

    def chart_move(self, delta):
        chart = self.chart()
        if chart:
            chart.sel = max(0, min(len(chart.songs) - 1, chart.sel + delta))

    def play_song(self, song, status):
        """Play a chart song. Only a song the chart links can be started; the all-time chart has none."""
        if not song.track_id:
            self.say("the all-time chart doesn't link its songs — o finds it in Spotify")
        elif status.get("state") == "not running":
            self.say("Spotify isn't running — o opens the song there")
        elif not self.do("play", uri=f"spotify:track:{song.track_id}"):
            self.say(f"playing {song.title}")

    def open_song(self, song):
        try:
            subprocess.run(["open", song_link(song)], check=True, capture_output=True, timeout=10)
            self.say(f"opened {song.title} in Spotify")
        except (OSError, subprocess.SubprocessError) as e:
            self.say(f"couldn't open Spotify: {e}")
        self.wake.set()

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
        min_w, min_h = (CHART_MIN_W, CHART_MIN_H) if self.view in ("chart", "stats") else (MIN_W, MIN_H)
        if w < min_w or h < min_h:
            self.put(0, 0, f"window too small — needs {min_w}×{min_h}")
            s.refresh()
            return
        status, polled_at, error = self.snapshot()
        green = self.pair(xterm256(SPOTIFY_GREEN)) if self.has_256 else curses.color_pair(2)
        dim = curses.color_pair(1)
        self.put(0, 2, "Spotify", green | curses.A_BOLD)
        x = 11
        for key, label in VIEWS:
            label = "Now" if key == "now" and w < 64 else label
            self.put(0, x, f" {label} ", curses.A_REVERSE if key == self.view else dim)
            x += len(label) + 3
        sleep = sleep_text(self.sleep, time.time())
        if sleep and x + len(sleep) + 2 <= w:
            self.put(0, w - len(sleep) - 2, sleep, green)

        state = status.get("state")
        if self.view == "chart":
            self.draw_charts(status, polled_at, error, h, w, green)
        elif self.view == "stats":
            self.draw_stats(status, h, w, green)
        elif error and state == "unknown":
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
            room = w - 4
            if self.view == "chart":
                keys = ["↑↓ move  ←→ chart  ⏎ play  o open in Spotify  r refresh  space ⏯  tab view  q quit",
                        "↑↓ move  ←→ chart  ⏎ play  o open  r refresh  space ⏯  q",
                        "↑↓ ←→  ⏎ play  o open  r refresh  q", "↑↓ ←→ ⏎ o r q"]
                chart = self.chart()
                if chart:
                    where = f"{chart.sel + 1}/{len(chart.songs)}"
                    self.put(h - 1, w - len(where) - 2, where, dim)
                    room -= len(where) + 2
            elif self.view == "stats":
                keys = ["↑↓ song  ←→ period  ⏎ play  space ⏯  t sleep  tab view  q quit",
                        "↑↓ ←→  ⏎ play  t sleep  q quit", "↑↓ ←→ ⏎ q"]
            elif self.view == "list":
                keys = ["↑↓ choose  enter play it  tab view  esc back  space ⏯  q quit", "↑↓ enter tab q"]
            else:
                keys = ["space ⏯  ← → prev/next  [ ] seek  +/- vol  s shuffle  r repeat  v style  t sleep  tab view  "
                        "q quit",
                        "space ⏯  ←→ ⏮⏭  [ ] seek  +/- vol  v style  t sleep  tab view  q",
                        "space ←→ [ ] +- v t tab q"]
            self.put(h - 1, 2, next((k for k in keys if len(k) <= room), keys[-1]), dim)
        s.refresh()

    def put_cols(self, y, x, text, width, attr=0):
        """put() for text measured in display columns, since chart titles include CJK and emoji."""
        if width <= 0:
            return
        if cwidth(text) > width:
            text = fit(text, width)
        try:
            self.s.addstr(y, x, text, attr)
        except curses.error:
            pass

    def draw_charts(self, status, polled_at, error, h, w, green):
        """The chart view: the songs as bars, the chosen one's numbers, and what's playing now."""
        dim = curses.color_pair(1)
        with self.lock:
            chart = self.charts.get(self.chart_key)
            loading = self.chart_key in self.chart_loading
            failed = self.chart_error.get(self.chart_key, "")
        x = 1
        for n, (key, label, _, _) in enumerate(CHARTS, 1):
            text = f" {n} {label} "
            self.put(1, x, text, curses.A_REVERSE if key == self.chart_key else dim)
            x += len(text)
        where = f"Global {chart.date}" if chart and chart.date else "Global"   # the chart's own date; it lags
        if x + 2 + len(where) < w:
            self.put(1, w - len(where) - 1, where, dim)

        self.chart_rows = None
        if not chart:
            text = failed if failed and not loading else "Loading the chart from kworb.net…"
            for n, line in enumerate(textwrap.wrap(text, w - 4)):
                self.put(3 + n, 2, line, curses.color_pair(3) if failed and not loading else dim)
        else:
            visible = h - CHART_CHROME
            if chart.sel < chart.top:
                chart.top = chart.sel
            elif chart.sel >= chart.top + visible:
                chart.top = chart.sel - visible + 1
            chart.top = max(0, min(chart.top, len(chart.songs) - visible))
            cols = columns(w, "P+" in chart.songs[0].row)
            self.put_cols(2, 0, heading_text(chart.key, cols), w, dim)
            styles = {"text": 0, "dim": dim, "up": curses.color_pair(2), "down": curses.color_pair(3),
                      "fresh": curses.color_pair(4), "bar": curses.color_pair(5)}
            most = max(song.streams for song in chart.songs)
            playing = status.get("id", "")
            shown = chart.songs[chart.top:chart.top + visible]
            for i, song in enumerate(shown):
                selected = chart.top + i == chart.sel
                now = bool(song.track_id) and playing == f"spotify:track:{song.track_id}"
                x = 0
                for text, style in row_runs(song, most, cols):
                    attr = green | curses.A_BOLD if now and style == "text" else styles[style]
                    if selected:                # the bar keeps its length readable against the reverse row
                        attr = attr | curses.A_BOLD if style == "bar" else (attr if now else 0) | curses.A_REVERSE
                    self.put_cols(3 + i, x, text, w - x, attr)
                    x += cwidth(text)
            self.chart_rows = (3, chart.top, len(shown))
            song = chart.songs[chart.sel]
            self.put(h - 5, 0, "─" * w, dim)
            name = f"#{song.rank}  {song.title}" + (f" — {song.artist}" if song.artist else "")
            self.put_cols(h - 4, 1, name, w - 2, curses.A_BOLD)
            self.put_cols(h - 3, 1, detail(song), w - 2)
        self.draw_playing_line(status, polled_at, error, h - 2, w, green)

    def stats(self):
        """The summary for the period on show, worked out again only when there's a new play,
        another period or another day."""
        with self.lock:
            plays = list(self.plays)
        key = (len(plays), self.period, date.today())
        if self.stats_cache[0] != key:
            start, end, buckets = period_span(self.period, plays)
            self.stats_cache = (key, (summarize(plays, start, end, buckets), start))
        return self.stats_cache[1]

    def draw_stats(self, status, h, w, green):
        """Top artists and songs of a period, the time listened, and a strip of it per day or week."""
        dim = curses.color_pair(1)
        bar_attr = curses.color_pair(5)
        x = 1
        for n, (key, label, *_rest) in enumerate(PERIODS, 1):
            text = f" {n} {label} "
            self.put(1, x, text, curses.A_REVERSE if key == self.period else dim)
            x += len(text)
        summary, start = self.stats()
        unit = next(pp[4] for pp in PERIODS if pp[0] == self.period)
        if not summary["plays"]:
            lines = [self.history_note] if self.history_note else []
            lines += ["Nothing heard in this period yet." if self.plays else "Nothing recorded yet.",
                      f"A song counts once you've heard {MIN_LISTEN} seconds of it with this open. "
                      f"Plays are kept in {HISTORY_FILE.replace(os.path.expanduser('~'), '~')}."]
            y = 3
            for line in lines:
                for part in textwrap.wrap(line, w - 4):
                    self.put(y, 2, part, dim if y > 3 or not self.history_note else curses.color_pair(3))
                    y += 1
                y += 1
            return
        since = f"since {date.fromtimestamp(start):%-d %b %Y}" if self.period == "all" else ""
        line = (f"{summary['plays']} play{'s' * (summary['plays'] != 1)} · {fmt_span(summary['secs'])} · "
                f"{len(summary['artists'])} artist{'s' * (len(summary['artists']) != 1)} · "
                f"{len(summary['songs'])} song{'s' * (len(summary['songs']) != 1)}")
        self.put_cols(2, 2, line, w - 4, curses.A_BOLD)
        if since and 2 + cwidth(line) + 3 + len(since) < w:
            self.put(2, w - len(since) - 2, since, dim)

        # the strip: rows of eighths (two, or four in a tall window), every bucket the same width
        strip = summary["strip"]
        tall = 4 if h >= 26 else 2
        most = max(strip) or 1
        cell = max(1, (w - 4) // len(strip))
        for i, value in enumerate(strip):
            eighths = round(value / most * tall * 8)
            if value > 0:
                eighths = max(eighths, 1)
            for row in range(tall):
                level = max(0, min(8, eighths - row * 8))
                if level:
                    self.put(2 + tall - row, 2 + i * cell, EIGHTHS[level] * max(1, cell - (cell > 2)), bar_attr)
        caption = f"time per {unit}, most {fmt_span(most, short=True)}" if unit else f"over time, most {fmt_span(most, short=True)}"
        if x + 2 + len(caption) < w:
            self.put(1, w - len(caption) - 2, caption, dim)

        y0 = 3 + tall                            # the headings, under the strip
        rows = h - 1 - y0                        # down to the keys
        songs = summary["songs"]
        self.stat_sel = max(0, min(self.stat_sel, len(songs) - 1))
        if w >= 96:                              # side by side
            half = (w - 5) // 2
            self.draw_ranking(y0, 2, half, rows, "Top artists", summary["artists"], None, bar_attr)
            self.draw_ranking(y0, 3 + half, w - 5 - half, rows, "Top songs", songs, status, bar_attr)
        else:                                    # stacked: a few artists, then the songs
            top = max(2, min(5, (rows - 2) // 3))
            self.draw_ranking(y0, 2, w - 4, top + 1, "Top artists", summary["artists"], None, bar_attr)
            self.draw_ranking(y0 + top + 1, 2, w - 4, rows - top - 1, "Top songs", songs, status, bar_attr)

    def draw_ranking(self, y, x, width, rows, title, items, status, bar_attr):
        """A heading and up to rows-1 ranked items. With `status`, it's the songs: selectable, the one
        playing in green."""
        dim = curses.color_pair(1)
        self.put(y, x, title, dim | curses.A_BOLD)
        visible = rows - 1
        if visible < 1 or not items:
            return
        first = 0
        if status is not None:
            if self.stat_sel < self.stat_top:
                self.stat_top = self.stat_sel
            elif self.stat_sel >= self.stat_top + visible:
                self.stat_top = self.stat_sel - visible + 1
            self.stat_top = first = max(0, min(self.stat_top, len(items) - visible))
        most = items[0]["plays"]
        bar_w = width // 5 if width >= 44 else 0
        for n, item in enumerate(items[first:first + visible]):
            i = first + n
            numbers = f" {item['plays']:>4}× {fmt_span(item['secs'], short=True):>7}"
            label = item["name"] + (f" · {item['artist']}" if status is not None and item.get("artist") else "")
            name_w = width - 4 - len(numbers) - (bar_w + 1 if bar_w else 0)
            text = f"{i + 1:>3} " + fit(label, name_w) + numbers
            attr = 0
            if status is not None:
                if item["id"] == status.get("id"):
                    attr = curses.color_pair(2) | curses.A_BOLD
                if i == self.stat_sel:
                    attr |= curses.A_REVERSE
            self.put_cols(y + 1 + n, x, text, width, attr)
            if bar_w:
                self.put(y + 1 + n, x + cwidth(text) + 1, stream_bar(item["plays"], most, bar_w), bar_attr)

    def draw_playing_line(self, status, polled_at, error, y, w, green):
        """One line of what Spotify is doing, under the chart."""
        dim = curses.color_pair(1)
        state = status.get("state")
        if state in ("playing", "paused"):
            times = f"{fmt_time(self.position(status, polled_at))} / {fmt_time(status.get('duration', 0))}"
            line = f"{'▶' if state == 'playing' else '⏸'} {status.get('name', '')} — {status.get('artist', '')}"
            self.put_cols(y, 1, line, w - len(times) - 4, green | curses.A_BOLD)
            self.put(y, w - len(times) - 1, times, dim)
        elif error and state == "unknown":
            self.put_cols(y, 1, error, w - 2, curses.color_pair(3))
        else:
            self.put(y, 1, {"not running": "Spotify isn't running", "stopped": "Nothing is playing"}.get(
                state, "Asking Spotify…"), dim)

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
        sleep = sleep_text(self.sleep, time.time())
        if sleep:
            self.put(y + 8, fx, sleep, accent | curses.A_BOLD)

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
        elif ch in (ord("\t"), curses.KEY_BTAB):
            order = [v[0] for v in VIEWS]
            self.set_view(order[(order.index(self.view) + (1 if ch == ord("\t") else -1)) % len(order)])
        elif ch == 27 and self.view != "now":
            self.set_view("now")
        elif ch == ord("c"):
            self.set_view("now" if self.view == "chart" else "chart")
        elif self.view == "chart" and self.handle_chart(ch, status):
            pass
        elif self.view == "stats" and self.handle_stats(ch):
            pass
        elif self.view == "list" and ch in (curses.KEY_UP, ord("k")):
            self.chosen = max(0, self.chosen - 1)
        elif self.view == "list" and ch in (curses.KEY_DOWN, ord("j")):
            self.chosen += 1                    # draw_list keeps it within the list
        elif self.view == "list" and ch in (10, 13, curses.KEY_ENTER):
            with self.lock:
                item = self.history[self.chosen] if self.chosen < len(self.history) else None
            if item and not self.do("play", uri=item["id"]):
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
        elif ch == ord("t"):
            self.next_sleep(status)
        elif ch == ord("T"):
            self.cancel_sleep()
            self.say("sleep timer off")
        return True

    def handle_stats(self, ch):
        """The stats view's keys; False for any it leaves to the remote."""
        order = [pp[0] for pp in PERIODS]
        if ch in (curses.KEY_DOWN, ord("j")):
            self.stat_sel += 1                  # draw_ranking keeps it within the list
        elif ch in (curses.KEY_UP, ord("k")):
            self.stat_sel = max(0, self.stat_sel - 1)
        elif ch in (curses.KEY_HOME, ord("g")):
            self.stat_sel = 0
        elif ch in (curses.KEY_END, ord("G")):
            self.stat_sel = 10 ** 6
        elif ch in (curses.KEY_RIGHT, ord("l"), curses.KEY_LEFT, ord("h")):
            step = 1 if ch in (curses.KEY_RIGHT, ord("l")) else -1
            self.period, self.stat_sel = order[(order.index(self.period) + step) % len(order)], 0
        elif ord("1") <= ch < ord("1") + len(order):
            self.period, self.stat_sel = order[ch - ord("1")], 0
        elif ch in (10, 13, curses.KEY_ENTER):
            songs = self.stats()[0]["songs"]
            if songs:
                song = songs[min(self.stat_sel, len(songs) - 1)]
                if not self.do("play", uri=song["id"]):
                    self.say(f"playing {song['name']}")
        else:
            return False
        return True

    def handle_chart(self, ch, status):
        """The chart view's keys. False for any it leaves to the remote (space, n, b, +, -, s …)."""
        page = max(1, self.s.getmaxyx()[0] - CHART_CHROME - 1)
        order = [c[0] for c in CHARTS]
        chart = self.chart()
        if ch in (curses.KEY_DOWN, ord("j")):
            self.chart_move(1)
        elif ch in (curses.KEY_UP, ord("k")):
            self.chart_move(-1)
        elif ch == curses.KEY_NPAGE:
            self.chart_move(page)
        elif ch == curses.KEY_PPAGE:
            self.chart_move(-page)
        elif ch in (curses.KEY_HOME, ord("g")):
            self.chart_move(-TOP_N)
        elif ch in (curses.KEY_END, ord("G"), ord("e")):
            self.chart_move(TOP_N)
        elif ch in (curses.KEY_RIGHT, ord("l")):
            self.show_chart(order[(order.index(self.chart_key) + 1) % len(order)])
        elif ch in (curses.KEY_LEFT, ord("h")):
            self.show_chart(order[(order.index(self.chart_key) - 1) % len(order)])
        elif ord("1") <= ch < ord("1") + len(order):
            self.show_chart(order[ch - ord("1")])
        elif ch in (ord("r"), ord("R")):
            self.load_chart()
            self.say("fetching the chart again from kworb.net…")
        elif ch in (ord("o"), ord("O")):
            if chart:
                self.open_song(chart.songs[chart.sel])
        elif ch in (10, 13, curses.KEY_ENTER):
            if chart:
                self.play_song(chart.songs[chart.sel], status)
        else:
            return False
        return True

    def click(self):
        """A click on the progress bar seeks to that point; on a chart row it chooses that song, and on
        the chosen one plays it."""
        try:
            _, x, y, _, bstate = curses.getmouse()
        except curses.error:
            return
        if self.view == "chart":
            if not bstate & curses.BUTTON1_PRESSED:    # the click that follows a press would count twice
                return
            chart = self.chart()
            if chart and self.chart_rows and self.chart_rows[0] <= y < self.chart_rows[0] + self.chart_rows[2]:
                i = self.chart_rows[1] + y - self.chart_rows[0]
                if i == chart.sel:
                    self.play_song(chart.songs[i], self.snapshot()[0])
                chart.sel = i
            return
        if self.seekbar:
            row, first, width, length = self.seekbar
            if y == row and first <= x < first + width:
                self.seek((x - first + 0.5) / width * length)


def run(stdscr, view, chart, sleep):
    curses.curs_set(0)
    curses.use_default_colors()
    curses.init_pair(1, 8 if curses.COLORS > 8 else curses.COLOR_WHITE, -1)   # dim
    curses.init_pair(2, curses.COLOR_GREEN, -1)
    curses.init_pair(3, curses.COLOR_RED, -1)
    curses.init_pair(4, curses.COLOR_YELLOW, -1)    # a chart's new entries and re-entries
    curses.init_pair(5, curses.COLOR_CYAN, -1)      # a chart's bars
    stdscr.keypad(True)
    curses.mousemask(curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED)
    curses.mouseinterval(0)
    app = App(stdscr, view, chart, sleep)
    try:
        while True:
            status, _, _ = app.snapshot()
            # the visuals stand still behind the chart and the stats, redrawn at IDLE_MS
            moving = app.view in ("now", "list") and app.step_visuals(time.monotonic(),
                                                                      status.get("state") == "playing")
            app.draw()
            stdscr.timeout(FRAME_MS if moving else IDLE_MS)
            ch = stdscr.getch()
            if ch != -1 and not app.handle(ch):
                return
    finally:
        app.close()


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


def print_chart(key):
    chart, err = fetch_chart(key)
    if err:
        print(err, file=sys.stderr)
        return 1
    colors = {"dim": "\033[90m", "up": "\033[32m", "down": "\033[31m", "fresh": "\033[33m", "bar": "\033[36m"}
    tty = sys.stdout.isatty()
    label = next(c[1] for c in CHARTS if c[0] == key)
    print(f"Spotify Top {len(chart.songs)}, {label}" + (f", Global {chart.date}" if chart.date else ""))
    width = max(CHART_MIN_W, shutil.get_terminal_size().columns)
    cols = columns(width, "P+" in chart.songs[0].row)
    most = max(s.streams for s in chart.songs)
    for song in chart.songs:
        line = ""
        for text, style in row_runs(song, most, cols):
            line += f"{colors[style]}{text}\033[0m" if tty and style in colors else text
        print(line.rstrip())
    return 0


def main():
    parser = argparse.ArgumentParser(description="A remote for the Spotify app, with the cover, animated bars "
                                                 "and the global top 100 to play from.")
    parser.add_argument("--once", action="store_true", help="print what's playing (or with --chart, the chart) and exit")
    parser.add_argument("--chart", nargs="?", const=CHARTS[0][0], choices=[c[0] for c in CHARTS],
                        help=f"open on the charts, at this one (default {CHARTS[0][0]})")
    parser.add_argument("--stats", action="store_true", help="open on the stats of what you've listened to")
    parser.add_argument("--sleep", type=float, metavar="MIN",
                        help="start with the sleep timer set: pause after this many minutes (it needs the window open)")
    for name in ("playpause", "next", "previous"):
        parser.add_argument(f"--{name}", action="store_true", help=f"send {name} to Spotify and exit")
    args = parser.parse_args()
    if args.sleep is not None and not 1 <= args.sleep <= 24 * 60:
        parser.error("--sleep takes minutes, from 1 (the fade takes the last one) to a day")
    for name in ("playpause", "next", "previous"):
        if getattr(args, name):
            error = command(name)
            if error:
                print(f"Spotify: {error}", file=sys.stderr)
            raise SystemExit(1 if error else 0)
    if args.once or not sys.stdout.isatty():
        raise SystemExit(print_chart(args.chart) if args.chart else print_once())
    locale.setlocale(locale.LC_ALL, "")
    curses.set_escdelay(25)
    try:
        view = "stats" if args.stats else "chart" if args.chart else "now"
        curses.wrapper(run, view, args.chart or CHARTS[0][0], args.sleep)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
