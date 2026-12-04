#!/usr/bin/env python3
"""Terminal UI showing how much of your Claude usage limits is spent.

Reads the utilization block Claude Code caches in ~/.claude.json, so it needs
no credentials and makes no network calls.  Any running Claude Code session
refreshes that cache, which is what makes this live rather than a snapshot.

Each limit also says whether you are on pace to run out before it resets, the
weekly one where its usage went, and while it runs it draws how the session
limit has climbed since it was opened. Which models answered comes from Claude
Code's own session logs, so it covers Claude Code on this Mac only.
"""

import argparse
import curses
import json
import glob
import os
import re
import sys
import textwrap
import time
from collections import Counter
from datetime import datetime

CONFIG_PATH = os.path.expanduser("~/.claude.json")
PROJECTS_DIR = os.path.expanduser("~/.claude/projects")   # Claude Code's session logs
LOG_DAYS = 8              # logs untouched for longer can't hold a reply from this week
LOG_SCAN_SECONDS = 10     # how often to look for new lines in them
REFRESH_SECONDS = 2       # how often to stat the cache file
STALE_SECONDS = 10 * 60   # Claude Code rewrites them about every 5 minutes while a session is in use
MESSAGE_SECONDS = 5       # how long the answer to `r` stays in the footer
BAR_WIDTH = 32
BAR_FILLED = "█"
BAR_EMPTY = "░"
BAR_MARK = "│"            # how much of the limit's window has passed
MIN_PACE_FRACTION = 0.1   # before this much of a window has passed, a forecast is guesswork
TREND_CHARS = "▁▂▃▄▅▆▇█"
TREND_MIN_SPAN = 5        # percentage points the trend's height covers at least
MAX_SAMPLES = 5000

HOUR = 3600
# How long each kind of window lasts, which is what places the pace mark and the forecast.
WINDOWS = {"session": 5 * HOUR, "weekly": 7 * 24 * HOUR}

# Labels for the limit kinds the cache reports.  Anything unlisted falls back
# to a prettified version of its own key, so a new limit still shows up.
LIMIT_LABELS = {
    "session": "Session (5h)",
    "weekly_all": "Weekly (all models)",
    "weekly_opus": "Weekly (Opus)",
    "weekly_sonnet": "Weekly (Sonnet)",
    "weekly_cowork": "Weekly (Cowork)",
    "weekly_oauth_apps": "Weekly (OAuth apps)",
}

# Older caches have no "limits" array, only these top-level buckets.
LEGACY_BUCKETS = [
    ("five_hour", "session", "Session (5h)"),
    ("seven_day", "weekly_all", "Weekly (all models)"),
    ("seven_day_opus", "weekly_opus", "Weekly (Opus)"),
    ("seven_day_sonnet", "weekly_sonnet", "Weekly (Sonnet)"),
    ("seven_day_cowork", "weekly_cowork", "Weekly (Cowork)"),
    ("seven_day_oauth_apps", "weekly_oauth_apps", "Weekly (OAuth apps)"),
]

PLAN_NAMES = {
    "claude_pro": "Pro",
    "claude_max": "Max",
    "claude_team": "Team",
    "claude_enterprise": "Enterprise",
}


# ---------------------------------------------------------------- reading


def read_config(path):
    """Return (config dict, error). Never raises."""
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh), None
    except FileNotFoundError:
        return None, f"{path} not found - is Claude Code installed?"
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
        return None, f"cannot read {os.path.basename(path)}: {e}"


def parse_ts(text):
    """ISO-8601 (with Z or an offset) to an aware local datetime, or None."""
    if not isinstance(text, str) or not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return None


def label_for(kind, scope=None):
    label = LIMIT_LABELS.get(kind) or kind.replace("_", " ").capitalize()
    if scope and str(scope).lower() not in label.lower():
        label = f"{label} - {scope}"
    return label


def window_for(kind, group=None):
    """Seconds a limit's window lasts, or None for a kind it can't be known for."""
    for name in (group, kind):
        name = str(name or "")
        for prefix, seconds in WINDOWS.items():
            if name.startswith(prefix):
                return seconds
    return None


def precise(entry, key, fallback):
    value = entry.get(key)
    return float(value) if isinstance(value, (int, float)) else fallback


def limits_from(util):
    """Flatten the utilization block into [{label, percent, severity, ...}]."""
    limits = []
    entries = util.get("limits")
    if isinstance(entries, list) and entries:
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            percent = entry.get("percent")
            if not isinstance(percent, (int, float)):
                continue
            kind = entry.get("kind") or entry.get("group") or "limit"
            limits.append({
                "kind": str(kind),
                "label": label_for(str(kind), entry.get("scope")),
                "percent": float(percent),
                "precise": precise(entry, "percent_precise", float(percent)),
                "severity": entry.get("severity"),
                "resets_at": parse_ts(entry.get("resets_at")),
                "window": window_for(kind, entry.get("group")),
                "active": bool(entry.get("is_active", True)),
            })
        return limits

    for key, kind, label in LEGACY_BUCKETS:
        bucket = util.get(key)
        if not isinstance(bucket, dict):
            continue
        percent = bucket.get("utilization")
        if not isinstance(percent, (int, float)):
            continue
        limits.append({
            "kind": kind,
            "label": label,
            "percent": float(percent),
            "precise": precise(bucket, "utilization_precise", float(percent)),
            "severity": None,
            "resets_at": parse_ts(bucket.get("resets_at")),
            "window": window_for(kind),
            "active": True,
        })
    return limits


def breakdown_from(util):
    """Where the week's usage went: [(source, percent of the weekly limit)], biggest first.

    Sources with nothing to show are left out, so an empty list means there is nothing to say.
    """
    rows = (util.get("seven_day_breakdown") or {}).get("rows")
    if not isinstance(rows, list):
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        share = row.get("percent_of_limit")
        name = row.get("display_name") or str(row.get("key") or "").replace("_", " ").capitalize()
        if isinstance(share, (int, float)) and share > 0 and name:
            out.append((str(name), float(share)))
    return sorted(out, key=lambda item: -item[1])


def spend_line(util):
    """One line about paid extra usage, or None when it is off."""
    spend = util.get("spend")
    if not isinstance(spend, dict) or not spend.get("enabled"):
        return None
    used = spend.get("used") or {}
    amount = used.get("amount_minor")
    exponent = used.get("exponent", 2)
    currency = used.get("currency", "")
    if not isinstance(amount, (int, float)):
        return None
    text = f"Extra usage: {amount / (10 ** exponent):.2f} {currency}".strip()
    percent = spend.get("percent")
    if isinstance(percent, (int, float)):
        text += f" ({percent:.0f}% of cap)"
    return text


def read_usage(path=CONFIG_PATH):
    """Return (snapshot, error). Snapshot is None when there is nothing to show."""
    config, error = read_config(path)
    if error:
        return None, error

    cached = config.get("cachedUsageUtilization")
    if not isinstance(cached, dict):
        return None, "no usage data cached yet - open a Claude Code session once"
    util = cached.get("utilization")
    if not isinstance(util, dict):
        return None, "cached usage data is empty"

    account = config.get("oauthAccount") or {}
    fetched_ms = cached.get("fetchedAtMs")
    org_type = account.get("organizationType") or ""
    return {
        "limits": limits_from(util),
        "fetched_at": fetched_ms / 1000 if isinstance(fetched_ms, (int, float)) else None,
        "name": account.get("displayName") or account.get("emailAddress") or "",
        "plan": PLAN_NAMES.get(org_type, org_type),
        "spend": spend_line(util),
        "breakdown": breakdown_from(util),
    }, None


class Cache:
    """Re-reads the config only when it changes on disk."""

    def __init__(self, path=CONFIG_PATH):
        self.path = path
        self.snapshot = None
        self.error = None
        self._mtime = None
        self._checked = 0.0

    def poll(self, force=False):
        now = time.monotonic()
        if self.snapshot is None and self.error is None:
            force = True
        if force or now - self._checked >= REFRESH_SECONDS:
            self._checked = now
            try:
                mtime = os.path.getmtime(self.path)
            except OSError:
                mtime = None
            if force or mtime != self._mtime:
                self._mtime = mtime
                self.snapshot, self.error = read_usage(self.path)
        return self.snapshot, self.error


# ---------------------------------------------------------------- formatting


def fmt_delta(seconds):
    seconds = int(seconds)
    if seconds <= 0:
        return "now"
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def fmt_reset(when, now=None):
    """'resets in 4h 12m  (02:00)' for a reset time, '' when unknown."""
    if when is None:
        return ""
    now = now or datetime.now().astimezone()
    delta = (when - now).total_seconds()
    clock = when.strftime("%H:%M") if when.date() == now.date() else when.strftime("%a %d %b %H:%M")
    if delta <= 0:
        return f"reset due  ({clock})"
    return f"resets in {fmt_delta(delta)}  ({clock})"


def fmt_age(fetched_at, now=None):
    if fetched_at is None:
        return "age unknown"
    age = max(0.0, (now or time.time()) - fetched_at)
    return f"updated {fmt_delta(age)} ago" if age >= 1 else "updated just now"


def stale_note(fetched_at, now=None):
    """A warning that the numbers are old and why, or None while they are fresh."""
    if not is_stale(fetched_at, now):
        return None
    age = fmt_delta((now or time.time()) - fetched_at)
    return (f"These numbers are {age} old. Claude Code only updates them while a session is in use, "
            f"and this tool can't fetch them itself.")


def is_stale(fetched_at, now=None):
    return fetched_at is not None and (now or time.time()) - fetched_at > STALE_SECONDS


def elapsed_fraction(limit, at):
    """How much of the limit's window had passed at `at` (an aware datetime), or None."""
    if limit["resets_at"] is None or not limit["window"]:
        return None
    left = (limit["resets_at"] - at).total_seconds()
    return max(0.0, min(1.0, 1 - left / limit["window"]))


def pace(limit, fetched_at):
    """(text, level) saying where this limit is heading, or None when there's nothing to say.

    It extrapolates the window's use so far in a straight line, measured at the moment the
    numbers were fetched rather than now, as that is when they were true.
    """
    if fetched_at is None:
        return None
    at = datetime.fromtimestamp(fetched_at).astimezone()
    elapsed = elapsed_fraction(limit, at)
    if elapsed is None or elapsed >= 1:
        return None
    used = limit["precise"]
    if used >= 100:
        return None                             # the reset line already says when it's back
    if elapsed < MIN_PACE_FRACTION:
        return "too early in the window to forecast", 0
    projected = used / elapsed
    if projected < 100:
        return f"on pace for about {projected:.0f}% by the reset", level({"percent": projected})
    start = limit["resets_at"].timestamp() - limit["window"]
    runs_out = start + (fetched_at - start) * 100 / used
    early = limit["resets_at"].timestamp() - runs_out
    clock = datetime.fromtimestamp(runs_out).astimezone()
    stamp = clock.strftime("%H:%M") if clock.date() == at.date() else clock.strftime("%a %H:%M")
    return f"at this rate it runs out at {stamp}, {fmt_delta(early)} before the reset", 2


def bar_cells(limit, width, now=None):
    """The bar as [(text, style)]: filled, the mark for time passed, then empty."""
    filled = max(0, min(width, round(width * limit["percent"] / 100)))
    style = ("good", "warn", "alert")[level(limit)]
    cells = [(BAR_FILLED, style)] * filled + [(BAR_EMPTY, style)] * (width - filled)
    elapsed = elapsed_fraction(limit, now or datetime.now().astimezone())
    if elapsed is not None:
        cells[min(width - 1, int(elapsed * width))] = (BAR_MARK, "mark")
    runs = []
    for char, style in cells:
        if runs and runs[-1][1] == style:
            runs[-1] = (runs[-1][0] + char, style)
        else:
            runs.append((char, style))
    return runs


def level(limit):
    """0 fine, 1 getting close, 2 nearly out - severity first, percent as backup."""
    severity = str(limit.get("severity") or "").lower()
    if severity in ("critical", "exceeded", "blocked"):
        return 2
    if severity in ("warning", "warn", "elevated"):
        return 1
    percent = limit["percent"]
    if percent >= 90:
        return 2
    if percent >= 70:
        return 1
    return 0


# ---------------------------------------------------------------- trend


class Trend:
    """Readings of one limit, kept for as long as the TUI runs. Nothing is written to disk."""

    def __init__(self):
        self.samples = []                       # [(fetched_at, precise percent)]

    def add(self, fetched_at, percent):
        if fetched_at is None or (self.samples and fetched_at <= self.samples[-1][0]):
            return                              # the same reading, seen again
        self.samples.append((fetched_at, percent))
        del self.samples[:-MAX_SAMPLES]

    def ready(self):
        return len(self.samples) >= 2

    def line(self, width, now=None):
        """The readings as a step line from the first to `now`, one character per time slice."""
        now = max(now or time.time(), self.samples[-1][0])
        start = self.samples[0][0]
        values = [v for _, v in self.samples]
        low = min(values)
        high = max(max(values), low + TREND_MIN_SPAN)
        out, at = [], 0
        for col in range(width):
            edge = start + (now - start) * (col + 1) / width
            while at + 1 < len(self.samples) and self.samples[at + 1][0] <= edge:
                at += 1
            share = (self.samples[at][1] - low) / (high - low)
            out.append(TREND_CHARS[min(len(TREND_CHARS) - 1, int(share * len(TREND_CHARS)))])
        return "".join(out)

    def caption(self, now=None):
        first_at, first = self.samples[0]
        last = self.samples[-1][1]
        since = datetime.fromtimestamp(first_at).strftime("%H:%M")
        span = fmt_delta((now or time.time()) - first_at)
        change = last - first
        moved = f"{change:+.0f} points" if round(change) else "no change"
        return f"since {since}: {first:.0f}% → {last:.0f}%  ({moved} in {span})"


# ---------------------------------------------------------------- models


MODEL_RE = re.compile(r"^claude-(?:(\d+)-(\d+)-)?([a-z]+)(?:-(\d+))?(?:-(\d+))?(?:-\d{8})?$")


def model_name(model_id):
    """claude-opus-5-5 → Opus 5.5; claude-3-5-sonnet-20241022 → Sonnet 3.5; anything else as is."""
    match = MODEL_RE.match(model_id)
    if not match:
        return model_id
    old_major, old_minor, family, major, minor = match.groups()
    if old_major:                               # the older id puts the version first
        major, minor = old_major, old_minor
    version = ".".join(part for part in (major, minor) if part)
    return f"{family.capitalize()} {version}".strip()


def parse_log_time(text):
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class ModelLog:
    """Which model wrote each Claude Code reply, read from the session logs as they grow.

    Logs only ever get lines added, so each file is read from where the last look stopped.
    One reply is logged as several lines (one per part of it) sharing a message id, so replies
    are counted by id. Subagents keep their own logs, under the session's directory.
    """

    def __init__(self, root=PROJECTS_DIR):
        self.root = root
        self.offsets = {}                       # path → bytes already read
        self.replies = {}                       # message id → (timestamp, model id)
        self.checked = 0.0

    def poll(self, force=False):
        now = time.monotonic()
        if not force and self.checked and now - self.checked < LOG_SCAN_SECONDS:
            return
        self.checked = now
        oldest = time.time() - LOG_DAYS * 86400
        for path in glob.glob(os.path.join(self.root, "**", "*.jsonl"), recursive=True):
            try:
                if os.path.getmtime(path) >= oldest:
                    self.read(path)
            except OSError:
                continue                        # deleted between the listing and the read
        self.replies = {k: v for k, v in self.replies.items() if v[0] >= oldest}

    def read(self, path):
        offset = self.offsets.get(path, 0)
        if os.path.getsize(path) < offset:
            offset = 0                          # the file was replaced, not added to
        with open(path, "rb") as fh:
            fh.seek(offset)
            data = fh.read()
        end = data.rfind(b"\n") + 1             # a half-written last line waits for next time
        self.offsets[path] = offset + end
        for line in data[:end].splitlines():
            if b'"assistant"' not in line:      # most lines aren't replies; skip the JSON work
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            message = entry.get("message") if isinstance(entry, dict) else None
            if entry.get("type") != "assistant" or not isinstance(message, dict):
                continue
            model = message.get("model")
            stamp = parse_log_time(entry.get("timestamp"))
            if not model or model.startswith("<") or stamp is None:
                continue                        # <synthetic> marks replies no model wrote
            key = message.get("id") or entry.get("requestId") or entry.get("uuid")
            self.replies.setdefault(key, (stamp, model))

    def counts(self, since):
        return Counter(model for stamp, model in self.replies.values() if stamp >= since)


def window_start(limit, default_seconds):
    """When the limit's current window began, or `default_seconds` ago if that isn't known."""
    if limit and limit["resets_at"] and limit["window"]:
        start = limit["resets_at"].timestamp() - limit["window"]
        if start <= time.time():
            return start
    return time.time() - default_seconds


def model_rows(snapshot, log):
    limits = snapshot["limits"]
    session = next((lim for lim in limits if lim["kind"] == "session"), None)
    weekly = next((lim for lim in limits if lim["kind"] == "weekly_all"), None)
    in_session = log.counts(window_start(session, WINDOWS["session"]))
    in_week = log.counts(window_start(weekly, WINDOWS["weekly"]))
    rows = [[("Models", "bold"), ("  Claude Code on this Mac", "dim")]]
    if not in_week:
        rows.append([("  no Claude Code replies this week", "dim")])
        return rows
    names = {model: model_name(model) for model in in_week}
    name_w = max(12, max(len(n) for n in names.values()))
    rows.append([(" " * (2 + name_w) + f"{'session':>9}{'week':>9}", "dim")])
    total = sum(in_week.values())
    for model, count in in_week.most_common():
        share = f"{100 * count / total:5.0f}%"
        rows.append([("  " + names[model].ljust(name_w), "plain"),
                     (f"{in_session.get(model, 0):>9,}{count:>9,}", "plain"), (share, "dim")])
    rows.append([("  replies; chats, Cowork and other computers aren't counted", "dim")])
    return rows


# ---------------------------------------------------------------- layout


def rows_for(snapshot, bar_w, now, trend=None, trend_w=0, log=None):
    """Everything below the title as rows of [(text, style)], shared by the TUI and --once."""
    rows = []
    limits = snapshot["limits"]
    label_w = max(len(lim["label"]) for lim in limits)
    indent = " " * (label_w + 2)
    for lim in limits:
        style = ("good", "warn", "alert")[level(lim)]
        rows.append([(lim["label"].ljust(label_w) + "  ", "bold")]
                    + bar_cells(lim, bar_w, now) + [(f" {lim['percent']:>3.0f}%", style + "_bold")])
        reset = fmt_reset(lim["resets_at"], now)
        if reset:
            suffix = "" if lim["active"] else "   not the binding limit"
            rows.append([(indent + reset + suffix, "dim")])
        forecast = pace(lim, snapshot["fetched_at"])
        if forecast:
            text, how = forecast
            rows.append([(indent + text, ("dim", "warn", "alert")[how])])
        if lim["kind"] == "weekly_all" and snapshot["breakdown"]:
            parts = " · ".join(f"{name} {share:.0f}%" for name, share in snapshot["breakdown"])
            rows.append([(indent + "used by " + parts, "dim")])
        rows.append([])

    if snapshot["spend"]:
        rows.append([(snapshot["spend"], "dim")])
        rows.append([])

    if log is not None:
        rows += model_rows(snapshot, log)
        rows.append([])

    if trend is not None:
        session = next((lim for lim in limits if lim["kind"] == "session"), None)
        if session:
            rows.append([("Session trend", "bold")])
            if trend.ready():
                rows.append([(trend.line(trend_w), "title")])
                rows.append([(trend.caption(), "dim")])
            else:
                rows.append([("waiting for a second reading; Claude Code refreshes the numbers every few "
                              "minutes while a session is open", "dim")])
    while rows and not rows[-1]:
        rows.pop()
    return rows


def fit_rows(rows, width):
    """Wraps rows that are a single run of text to `width`, keeping their indent; bars stay as they are."""
    out = []
    for row in rows:
        if len(row) != 1 or len(row[0][0]) <= width:
            out.append(row)
            continue
        text, style = row[0]
        indent = text[:len(text) - len(text.lstrip())]
        if len(indent) > width // 2:            # a narrow window gets the space back
            indent = "  "
        for line in textwrap.wrap(text.strip(), width, initial_indent=indent, subsequent_indent=indent):
            out.append([(line, style)])
    return out


# ---------------------------------------------------------------- curses UI

TITLE_PAIR, GOOD_PAIR, WARN_PAIR, ALERT_PAIR, DIM_PAIR = 1, 2, 3, 4, 5
LEVEL_PAIRS = (GOOD_PAIR, WARN_PAIR, ALERT_PAIR)


def main(stdscr, path=CONFIG_PATH):
    curses.curs_set(0)
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(TITLE_PAIR, curses.COLOR_CYAN, -1)    # title
    curses.init_pair(GOOD_PAIR, curses.COLOR_GREEN, -1)    # plenty left
    curses.init_pair(WARN_PAIR, curses.COLOR_YELLOW, -1)   # getting close
    curses.init_pair(ALERT_PAIR, curses.COLOR_RED, -1)     # nearly out
    curses.init_pair(DIM_PAIR, curses.COLOR_WHITE, -1)     # labels / chrome
    attrs = {
        "bold": curses.A_BOLD,
        "dim": curses.color_pair(DIM_PAIR),
        "title": curses.color_pair(TITLE_PAIR),
        "mark": curses.A_BOLD,
        "good": curses.color_pair(GOOD_PAIR),
        "warn": curses.color_pair(WARN_PAIR),
        "alert": curses.color_pair(ALERT_PAIR),
    }
    for name in ("good", "warn", "alert"):
        attrs[name + "_bold"] = attrs[name] | curses.A_BOLD

    stdscr.timeout(1000)
    cache = Cache(path)
    trend = Trend()
    log = ModelLog()
    force = False
    message, message_until = "", 0.0

    while True:
        before = cache.snapshot["fetched_at"] if cache.snapshot else None
        snapshot, error = cache.poll(force)
        log.poll(force)
        if force:
            # `r` can only re-read the file; say whether Claude Code had written anything newer.
            after = snapshot["fetched_at"] if snapshot else None
            message = ("Newer numbers loaded." if after != before else
                       "Nothing newer yet: Claude Code writes new numbers while a session is in use.")
            message_until = time.monotonic() + MESSAGE_SECONDS
        force = False
        stdscr.erase()
        h, w = stdscr.getmaxyx()

        def put(y, x, text, attr=0, h=h, w=w):
            if 0 <= y < h and 0 <= x < w - 1:
                stdscr.addnstr(y, x, text, w - x - 1, attr)

        title = "Claude usage limits"
        put(0, max(0, (w - len(title)) // 2), title, curses.color_pair(TITLE_PAIR) | curses.A_BOLD)

        y = 2
        note = stale_note(snapshot["fetched_at"]) if snapshot else None
        if note:
            for row in fit_rows([[(note, "warn")]], w - 3):
                put(y, 2, row[0][0], curses.color_pair(WARN_PAIR))
                y += 1
            y += 1
        if error:
            put(y, 2, error, curses.color_pair(ALERT_PAIR))
        elif not snapshot["limits"]:
            put(y, 2, "No limits reported.", curses.color_pair(DIM_PAIR))
        else:
            session = next((lim for lim in snapshot["limits"] if lim["kind"] == "session"), None)
            if session:
                trend.add(snapshot["fetched_at"], session["precise"])
            now = datetime.now().astimezone()
            label_w = max(len(lim["label"]) for lim in snapshot["limits"])
            bar_w = max(8, min(BAR_WIDTH, w - label_w - 12))
            trend_w = max(8, min(label_w + 2 + bar_w + 5, w - 5))
            for row in fit_rows(rows_for(snapshot, bar_w, now, trend, trend_w, log), w - 3):
                if y >= h - 3:
                    break
                x = 2
                for text, style in row:
                    put(y, x, text, attrs.get(style, 0))
                    x += len(text)
                y += 1

        if snapshot:
            info_y = h - 2   # sits just above the footer, whatever the height
            who = " - ".join(part for part in (snapshot["name"], snapshot["plan"]) if part)
            if who:
                put(info_y, 2, who, curses.color_pair(DIM_PAIR))
            age = fmt_age(snapshot["fetched_at"])
            attr = curses.color_pair(WARN_PAIR if is_stale(snapshot["fetched_at"]) else DIM_PAIR)
            put(info_y, max(0, w - len(age) - 3), age, attr)

        keys = f"q quit    r re-read    {BAR_MARK} time passed in the window"
        if len(keys) > w - 3:
            keys = f"q quit  r re-read  {BAR_MARK} time passed"
        if message and time.monotonic() < message_until:
            keys = message if len(message) <= w - 3 else message.split(":")[0] + "."
        put(h - 1, 2, keys, curses.color_pair(DIM_PAIR))
        stdscr.refresh()

        key = stdscr.getch()
        if key in (ord("q"), ord("Q"), 27):
            break
        if key in (ord("r"), ord("R")):
            force = True


# ---------------------------------------------------------------- one-shot

BOLD = "\033[1m"
DIM = "\033[2m"
CYAN = "\033[36m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
RESET = "\033[0m"
ANSI = {"plain": "", "bold": BOLD, "dim": DIM, "title": CYAN, "mark": BOLD, "good": GREEN, "warn": YELLOW,
        "alert": RED, "good_bold": GREEN + BOLD, "warn_bold": YELLOW + BOLD, "alert_bold": RED + BOLD}


def print_once(path=CONFIG_PATH, color=True):
    """Plain-text dump for scripts, prompts and 'just tell me the number'."""
    def paint(text, code):
        return f"{code}{text}{RESET}" if color else text

    snapshot, error = read_usage(path)
    if error:
        print(paint(f"Claude usage: {error}", RED), file=sys.stderr)
        return 1

    limits = snapshot["limits"]
    if not limits:
        print("Claude usage: no limits reported.")
        return 0

    now = datetime.now().astimezone()
    print(paint("Claude usage limits", CYAN + BOLD))
    log = ModelLog()
    log.poll(force=True)
    for row in rows_for(snapshot, BAR_WIDTH, now, log=log):
        print(("  " + "".join(paint(text, ANSI[style]) for text, style in row)) if row else "")
    print()
    print(f"  {paint(fmt_age(snapshot['fetched_at']), YELLOW if is_stale(snapshot['fetched_at']) else DIM)}")
    note = stale_note(snapshot["fetched_at"])
    if note:
        print(f"  {paint(note, YELLOW)}")
    return 0


def cli():
    parser = argparse.ArgumentParser(description="Show Claude usage limits in the terminal.")
    parser.add_argument("--once", action="store_true",
                        help="print the limits once and exit instead of running the TUI")
    parser.add_argument("--no-color", action="store_true", help="plain text output with --once")
    parser.add_argument("--config", default=CONFIG_PATH,
                        help=f"path to Claude Code's config (default: {CONFIG_PATH})")
    args = parser.parse_args()

    if args.once:
        return print_once(args.config, color=not args.no_color and sys.stdout.isatty())
    curses.wrapper(main, args.config)
    return 0


if __name__ == "__main__":
    sys.exit(cli())
