#!/usr/bin/env python3
"""File tool — a folder listed ls -l style to walk around in, with duplicate files, bulk renaming,
folders watched for changes and text statistics, a tab each (macOS).

List (the tab it opens on): the folder as ls -l shows it — mode, size, date, name, where a link
points — sorted by name, date, size or kind with folders on top, and folders to walk into and back
out of. Folders are added up on request, files previewed with Quick Look and trashed one at a
time, copies the duplicate scan found are flagged, and w points Duplicates and Rename at the
folder being listed. W pins a folder to watch beside the list, i shows a file's or folder's text
stats.

Duplicates: files are grouped by size, then by a hash of their first 64 kB, then by a hash of the
whole file, so only files that could be the same are read in full. Hard links are one file, not
duplicates; files that live only in iCloud are skipped rather than downloaded. Extra copies are
marked by hand or by a rule and moved to the Trash, and one copy of every set always stays.

With a size margin (m, or --near MB) it finds files whose sizes are within that many MB of each
other instead — the same video saved twice, say — without reading them.

Rename: find and replace (plain or regex), a name template with a counter, the date and the folder
name, case and extension rules — all previewed old → new with conflicts flagged before anything
is touched. Renames go through temporary names, so swaps and chains work, a failure puts
everything back, and u undoes the last batch.

Duplicates scans only once the tab is first opened.

Watch: the changes in the pinned folders — files created, deleted, modified and renamed anywhere
below them — as a live log with an activity strip. There is no FSEvents in the stdlib, so the
folders are polled: whatever comes and goes between two scans is not seen.

Text: lines of code, comments and blanks per language, word frequency, and line endings,
indentation, encodings, readability and TODOs, for a file or a folder (git's files in a repo).
"""

import argparse
import curses
import errno
import fnmatch
import hashlib
import json
import keyword
import locale
import os
import re
import stat
import subprocess
import sys
import threading
import time
import unicodedata
from collections import Counter, deque, namedtuple
from concurrent.futures import ThreadPoolExecutor

TICK_MS = 250
MESSAGE_SECONDS = 4
MIN_W, MIN_H = 60, 12
TABS = (("list", "List"), ("dupes", "Duplicates"), ("rename", "Rename"), ("watch", "Watch"), ("text", "Text"))
MAX_PINS = 6
PINS_FILE = os.path.expanduser("~/.local/state/file_tool_tui/pins.json")
PANEL_MIN_W = 100            # the pinned folders get a panel beside the list from this width
MIN_SIZE = 1                   # bytes; every empty file is "the same" as every other
PARTIAL_BYTES = 64 * 1024      # the first pass hashes this much of each candidate
CHUNK = 1 << 20
HASH_THREADS = 4
TRASH = "/usr/bin/trash"
SF_DATALESS = 0x40000000       # st_flags: the contents are in iCloud, opening it downloads them
# skipped unless --all, along with everything whose name starts with a dot
IGNORED = {"__pycache__", "node_modules"}
# app data rather than your files; skipped unless --all, but can be scanned by naming it
SKIPPED_PATHS = {os.path.expanduser("~/Library")}
# packages whose insides belong to an app: trashing a file in there breaks the library
BUNDLES = (".app", ".photoslibrary", ".musiclibrary", ".tvlibrary", ".aplibrary", ".imovielibrary",
           ".fcpbundle", ".logicx", ".band", ".framework", ".bundle", ".pkg", ".xcodeproj")

KEEP_RULES = ("oldest", "newest", "shortest path")
CASES = ("as is", "lower", "upper", "title")
EXT_RULES = ("keep", "lower", "upper")       # or ".xyz", set with E
SORTS = ("name", "date", "size")
LIST_SORTS = ("name", "date", "size", "kind")  # folders stay on top in each
RECENT_SECONDS = 182 * 86400   # ls shows the time for dates this close, the year for older ones
FIELDS = ("name", "n", "date", "folder")
TEMPLATE_RE = re.compile(r"\{([^{}]*)\}")

Rule = namedtuple("Rule", "find replace regex nocase template case ext start")
DEFAULT_RULE = Rule("", "", False, False, "{name}", "as is", "keep", 1)
# raw is the name as the disk has it (NFD on APFS), name the NFC form the rules work on
Item = namedtuple("Item", "raw name mtime size")
# new is None when the name stays as it is
Change = namedtuple("Change", "item new problem")
# kind is dir, file, link or other (sockets, devices, entries that can't be stat'ed)
Entry = namedtuple("Entry", "raw name kind mode size mtime target cloud")


class Stopped(Exception):
    pass


# -- duplicates --

class File:
    __slots__ = ("path", "size", "mtime", "links", "marked")

    def __init__(self, path, size, mtime):
        self.path, self.size, self.mtime = path, size, mtime
        self.links = []                    # other paths of the same inode
        self.marked = False


class Group:
    """Files with the same contents."""
    __slots__ = ("size", "files")

    def __init__(self, files):
        self.size, self.files = files[0].size, files

    def extra(self):
        return self.size * (len(self.files) - 1)


class Scan:
    """Walks the tree and finds the duplicates on a thread of its own. Groups are published as
    they are confirmed, biggest files first; the UI reads `groups` under `lock`."""

    def __init__(self, root, min_size=MIN_SIZE, everything=False, margin=None):
        self.root, self.min_size, self.everything = root, min_size, everything
        self.margin = margin               # bytes: match sizes within this, contents unread; None: contents
        self.lock = threading.Lock()
        self.phase = "listing"             # then "comparing" (first 64 kB), "hashing", "done"
        self.error = None
        self.stop = False
        self.files = self.bytes = 0
        self.cloud = self.unreadable = self.bundles = self.volumes = 0
        self.todo_files = self.done_files = self.todo_bytes = self.done_bytes = 0
        self.groups = []
        self.started, self.took = time.monotonic(), None
        self.begun = False                 # not until the Duplicates tab is first opened

    def start(self):
        self.begun, self.started = True, time.monotonic()
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        try:
            self.work()
        except Stopped:
            return
        except OSError as e:
            self.error = f"can't read the folder: {e.strerror or e}"
        self.took = time.monotonic() - self.started
        self.phase = "done"

    def work(self):
        by_size = self.walk()
        if self.margin is not None:
            self.publish(near_sizes([f for fs in by_size.values() for f in fs], self.margin))
            return
        sets = [fs for fs in by_size.values() if len(fs) > 1]
        sets.sort(key=lambda fs: -fs[0].size)
        pool = ThreadPoolExecutor(HASH_THREADS)
        try:
            self.begin("comparing", [f for fs in sets for f in fs], PARTIAL_BYTES)
            heads = self.hash_all(pool, [f for fs in sets for f in fs], PARTIAL_BYTES)
            alike = [same for fs in sets for same in split(fs, heads)]
            self.publish([s for s in alike if s[0].size <= PARTIAL_BYTES])   # read whole already
            rest = [s for s in alike if s[0].size > PARTIAL_BYTES]
            self.begin("hashing", [f for s in rest for f in s], None)
            for same in rest:              # biggest first: the sets that matter most show first
                self.publish(split(same, self.hash_all(pool, same, None)))
        finally:
            # a stopped scan drops the files still queued, or quitting would wait for them all
            pool.shutdown(wait=not self.stop, cancel_futures=True)

    def walk(self):
        """{size: [File]} of every regular file big enough, one File per inode."""
        by_size, seen = {}, {}
        device = os.stat(self.root).st_dev
        stack = [self.root]
        while stack:
            if self.stop:
                raise Stopped
            folder = stack.pop()
            try:
                it = os.scandir(folder)
            except OSError:
                if folder == self.root:
                    raise
                self.unreadable += 1
                continue
            try:
                with it:
                    for e in it:
                        self.add(e, device, stack, by_size, seen)
            except OSError:                # a listing can fail halfway: a mount that times out
                if folder == self.root:
                    raise
                self.unreadable += 1
        return by_size

    def add(self, e, device, stack, by_size, seen):
        """One directory entry: a folder to visit, or a file to compare."""
        name = e.name
        if not self.everything and (name.startswith(".") or name in IGNORED or e.path in SKIPPED_PATHS):
            return
        try:
            st = e.stat(follow_symlinks=False)
        except OSError:
            return
        if stat.S_ISDIR(st.st_mode):
            if st.st_dev != device:
                self.volumes += 1          # another disk, or a network or cloud mount
            elif not self.everything and name.lower().endswith(BUNDLES):
                self.bundles += 1
            else:
                stack.append(e.path)
            return
        if not stat.S_ISREG(st.st_mode):
            return                         # symlinks, sockets, devices
        self.files += 1
        self.bytes += st.st_size
        if st.st_size < self.min_size:
            return
        if getattr(st, "st_flags", 0) & SF_DATALESS:
            self.cloud += 1
            return
        f = seen.get((st.st_dev, st.st_ino))
        if f:
            f.links.append(e.path)
            return
        f = seen[(st.st_dev, st.st_ino)] = File(e.path, st.st_size, st.st_mtime)
        by_size.setdefault(st.st_size, []).append(f)

    def begin(self, phase, files, limit):
        with self.lock:
            self.phase = phase
            self.todo_files, self.done_files = len(files), 0
            self.todo_bytes = sum(f.size if limit is None else min(f.size, limit) for f in files)
            self.done_bytes = 0

    def hash_all(self, pool, files, limit):
        """{File: digest}; files that can't be read are left out."""
        return {f: h for f, h in zip(files, pool.map(lambda f: self.digest(f, limit), files)) if h}

    def digest(self, f, limit):
        if self.stop:
            raise Stopped
        h = hashlib.blake2b(digest_size=20)
        left = f.size if limit is None else min(f.size, limit)
        try:
            with open(f.path, "rb") as fh:
                while left > 0:
                    if self.stop:
                        raise Stopped
                    block = fh.read(min(CHUNK, left))
                    if not block:
                        break
                    h.update(block)
                    left -= len(block)
                    with self.lock:
                        self.done_bytes += len(block)
        except OSError:
            with self.lock:
                self.unreadable += 1
            return None
        finally:
            with self.lock:
                self.done_files += 1
        return h.digest()

    def publish(self, sets):
        if sets:
            with self.lock:
                self.groups.extend(Group(s) for s in sets)

    def snapshot(self):
        """The groups that still have two or more files, most space in extra copies first."""
        with self.lock:
            groups = [g for g in self.groups if len(g.files) > 1]
        groups.sort(key=lambda g: (-g.extra(), g.files[0].path))
        return groups


def split(files, digests):
    """`files` split by digest, keeping the parts with two or more."""
    parts = {}
    for f in files:
        if f in digests:
            parts.setdefault(digests[f], []).append(f)
    return [sorted(p, key=lambda f: f.path) for p in parts.values() if len(p) > 1]


def near_sizes(files, margin):
    """Sets of files whose sizes all lie within `margin` bytes of each other, smallest first in
    each. In size order, a run that spreads wider than the margin is cut at its biggest gap, and
    the pieces likewise, until every piece fits: the closest pairs are the last to be parted.

    The cuts come from a Cartesian tree over the gaps (each gap the parent of the smaller ones
    beside it), built in one pass, so it stays linear however the gaps fall. Equal gaps are told
    apart by a scrambled index, as in a treap, so a run of evenly spaced sizes is cut near its
    middle rather than one file at a time — which would be quadratic and leave most files out."""
    files = sorted(files, key=lambda f: (f.size, f.path))
    n = len(files)
    if n < 2:
        return []
    # gap k lies between files k and k + 1
    keys = [(files[k + 1].size - files[k].size, (k * 2654435761) & 0xFFFFFFFF) for k in range(n - 1)]
    left, right, stack = [-1] * (n - 1), [-1] * (n - 1), []
    for k, key in enumerate(keys):
        last = -1
        while stack and keys[stack[-1]] < key:
            last = stack.pop()
        left[k] = last
        if stack:
            right[stack[-1]] = k
        stack.append(k)
    out, todo = [], [(stack[0], 0, n - 1)]   # (the biggest gap in files[lo..hi], lo, hi)
    while todo:
        k, lo, hi = todo.pop()
        if hi <= lo:
            continue
        if files[hi].size - files[lo].size <= margin:
            out.append(files[lo:hi + 1])
            continue
        todo += [(left[k], lo, k), (right[k], k + 1, hi)]
    return out


def size_range(g):
    """"12 MB–14 MB · 1.6 MB apart", or "the same size"; one size when both round alike."""
    lo, hi = min(f.size for f in g.files), max(f.size for f in g.files)
    if lo == hi:
        return f"{fmt_size(lo)} · the same size"
    sizes = fmt_size(lo) if fmt_size(lo) == fmt_size(hi) else f"{fmt_size(lo)}–{fmt_size(hi)}"
    return f"{sizes} · {fmt_size(hi - lo)} apart"


def fmt_margin(margin):
    return f"{margin / 1e6:g} MB"


def unchanged(f):
    """Still the file the scan hashed, as far as size and modification time tell."""
    try:
        st = os.lstat(f.path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size == f.size and st.st_mtime == f.mtime


def pick(files, rule):
    """The copy a keep rule keeps."""
    if rule == "oldest":
        return min(files, key=lambda f: (f.mtime, f.path))
    if rule == "newest":
        return max(files, key=lambda f: (f.mtime, f.path))
    return min(files, key=lambda f: (len(f.path), f.path))


def trash(paths):
    """Moves `paths` to the Trash; returns the set of those that are gone, and an error or None."""
    if os.path.exists(TRASH):
        cmds = [[TRASH, *paths[i:i + 100]] for i in range(0, len(paths), 100)]
    else:
        cmds = [["osascript", "-e", "on run argv", "-e",
                 'tell application "Finder" to delete (POSIX file (item 1 of argv) as alias)',
                 "-e", "end run", p] for p in paths]
    error = None
    for cmd in cmds:
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.TimeoutExpired) as e:
            error = str(e)
            break
        if res.returncode != 0:
            lines = (res.stderr or res.stdout).strip().splitlines()
            error = lines[-1] if lines else f"exit status {res.returncode}"
    return {p for p in paths if not os.path.lexists(p)}, error


# -- rename --

def natural(name):
    """Sort key that puts IMG_9 before IMG_10."""
    return [int(t) if t.isdigit() else t.casefold() for t in re.split(r"(\d+)", name)]


def compile_find(rule):
    """The find pattern, or None when there is nothing to find. Raises re.error."""
    if not rule.find:
        return None
    flags = re.IGNORECASE if rule.nocase else 0
    return re.compile(rule.find if rule.regex else re.escape(rule.find), flags)


def parse_template(template):
    """[(literal, field, arg)] — the last one has no field. Raises ValueError."""
    parts, pos = [], 0
    for m in TEMPLATE_RE.finditer(template):
        field, _, arg = m[1].partition(":")
        if field not in FIELDS:
            raise ValueError(f"unknown {{{m[1]}}} — use {{name}}, {{n}}, {{n:3}}, {{date}} or {{folder}}")
        if field == "n" and arg and not arg.isdigit():
            raise ValueError("{n:…} takes a width, like {n:3}")
        parts.append((template[pos:m.start()], field, arg))
        pos = m.end()
    parts.append((template[pos:], None, None))
    if any("{" in lit or "}" in lit for lit, _, _ in parts):
        raise ValueError("a { or } without its pair")
    return parts


def recase(text, case):
    if case == "lower":
        return text.lower()
    if case == "upper":
        return text.upper()
    if case == "title":                    # str.title() would make "it's" into "It'S"
        return re.sub(r"[^\W_]+(?:['’][^\W_]+)*", lambda m: m[0][:1].upper() + m[0][1:].lower(), text)
    return text


def new_name(name, rule, pattern, parts, n, mtime, folder):
    """What one file is called after the rule: find/replace on the whole name, then the template,
    case and extension rule on its two halves. Raises re.error for a bad replacement."""
    if pattern:
        name = pattern.sub(rule.replace if rule.regex else lambda m: rule.replace, name)
    stem, ext = os.path.splitext(name)
    out = []
    for lit, field, arg in parts:
        out.append(lit)
        if field == "name":
            out.append(stem)
        elif field == "n":
            out.append(str(n).zfill(int(arg or 0)))
        elif field == "date":
            out.append(time.strftime(arg or "%Y-%m-%d", time.localtime(mtime)))
        elif field == "folder":
            out.append(folder)
    stem = recase("".join(out), rule.case)
    if rule.ext == "lower":
        ext = ext.lower()
    elif rule.ext == "upper":
        ext = ext.upper()
    elif rule.ext not in EXT_RULES:
        ext = rule.ext
    return stem + ext


def name_key(insensitive):
    """How the volume compares names: APFS ignores Unicode normalisation, and by default case."""
    if insensitive:
        return lambda s: unicodedata.normalize("NFD", s).casefold()
    return lambda s: unicodedata.normalize("NFD", s)


def make_plan(chosen, fixed, rule, folder, insensitive):
    """([Change] for `chosen` in order, error). `fixed` are the raw names of everything else in
    the folder, which keep their names and so can be collided with. A rule that can't run at all
    gives ([], why)."""
    try:
        pattern = compile_find(rule)
        parts = parse_template(rule.template)
    except re.error as e:
        return [], f"find: {e}"
    except ValueError as e:
        return [], f"name: {e}"
    changes = []
    for i, item in enumerate(chosen):
        try:
            new = new_name(item.name, rule, pattern, parts, rule.start + i, item.mtime, folder)
        except (re.error, IndexError) as e:
            return [], f"replace: {e}"
        changes.append((item, None if new == item.name else new))
    key = name_key(insensitive)
    staying = Counter(key(n) for n in fixed)
    staying.update(key(item.raw) for item, new in changes if new is None)
    taken = Counter(key(new) for _, new in changes if new is not None)
    out = []
    for item, new in changes:
        problem = None
        if new is None:
            pass
        elif new in ("", ".", ".."):
            problem = "empty name"
        elif "/" in new or "\0" in new:
            problem = "has a /"
        elif len(new.encode()) > 255:
            problem = "longer than 255 bytes"
        elif staying[key(new)]:
            problem = "already exists"
        elif taken[key(new)] > 1:
            problem = "two files get this name"
        out.append(Change(item, new, problem))
    return out, None


def case_insensitive(folder, names):
    """Whether the volume ignores case, tried on names that are there. pathconf can't tell on
    macOS, so look the swapped-case name up: the same inode means it ignored the case."""
    for path in [folder] + [os.path.join(folder, n) for n in names[:50]]:
        head, tail = os.path.split(path)
        if tail.swapcase() == tail:
            continue
        try:
            a = os.lstat(path)
            b = os.lstat(os.path.join(head, tail.swapcase()))
        except FileNotFoundError:
            return False
        except OSError:
            continue
        return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)
    return True                            # nothing to try it on: APFS's default


def apply_moves(folder, moves):
    """Renames [(old, new)] inside `folder` all or nothing. Every file goes to a temporary name
    first, so swaps and chains work; on any failure everything is put back. Returns (error,
    stranded): the names that couldn't be put back, which is hopefully never anything."""
    def at(n):
        return os.path.join(folder, n)
    tag = f".file_tool-{os.getpid()}-{time.monotonic_ns()}-"
    staged, done = [], []
    try:
        for i, (old, new) in enumerate(moves):
            tmp = f"{tag}{i}"
            os.rename(at(old), at(tmp))
            staged.append((old, tmp, new))
        for old, tmp, new in staged:
            if os.path.lexists(at(new)):   # rename() would replace it without a word
                raise FileExistsError(errno.EEXIST, "already exists", new)
            os.rename(at(tmp), at(new))
            done.append((old, tmp, new))
        return None, []
    except OSError as e:
        error = f"{os.path.basename(e.filename or '?')}: {e.strerror or e}"
    stranded, waiting = [], {tmp for _, tmp, _ in staged} - {tmp for _, tmp, _ in done}
    for old, tmp, new in reversed(done):
        try:
            os.rename(at(new), at(tmp))
            waiting.add(tmp)
        except OSError:
            stranded.append(new)
    for old, tmp, new in reversed(staged):
        if tmp not in waiting:
            continue
        try:
            if os.path.lexists(at(old)):
                raise FileExistsError
            os.rename(at(tmp), at(old))
        except OSError:
            stranded.append(tmp)
    return error, stranded


class Renamer:
    """The files of one folder and the rule that renames them."""

    def __init__(self, folder, everything=False):
        self.folder, self.everything = folder, everything
        self.rule = DEFAULT_RULE
        self.sort = "name"
        self.glob = ""
        self.excluded = set()              # raw names left out with space
        self.history = []                  # [(moves, rule)] for undo
        self.items, self.others = [], []
        self.error = None
        self.insensitive = True
        self.cache = None
        self.load()

    def load(self):
        items, others = [], []
        try:
            with os.scandir(self.folder) as it:
                for e in it:
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        others.append(e.name)
                        continue
                    hidden = e.name.startswith(".") and not self.everything
                    if stat.S_ISREG(st.st_mode) and not hidden:
                        items.append(Item(e.name, unicodedata.normalize("NFC", e.name), st.st_mtime, st.st_size))
                    else:
                        others.append(e.name)   # folders, links, hidden files: not renamed, but taken
            self.error = None
        except OSError as e:
            self.error = f"can't read the folder: {e.strerror or e}"
        self.items, self.others = items, others
        self.insensitive = case_insensitive(self.folder, [i.raw for i in items] + others)
        self.excluded &= {i.raw for i in items}
        self.cache = None

    def shown(self):
        """The files the glob lets through, in the sort order the counter follows."""
        items = matching(self.items, self.glob)
        if self.sort == "date":
            return sorted(items, key=lambda i: (i.mtime, natural(i.name)))
        if self.sort == "size":
            return sorted(items, key=lambda i: (i.size, natural(i.name)))
        return sorted(items, key=lambda i: natural(i.name))

    def plan(self):
        """(shown items, {raw: Change}, error), cached until anything it depends on changes;
        load() drops the cache, since the listing is not part of the key."""
        state = (self.rule, self.sort, self.glob, frozenset(self.excluded))
        if self.cache and self.cache[0] == state:
            return self.cache[1]
        shown = self.shown()
        chosen = [i for i in shown if i.raw not in self.excluded]
        picked = {i.raw for i in chosen}
        fixed = self.others + [i.raw for i in self.items if i.raw not in picked]
        changes, error = make_plan(chosen, fixed, self.rule, os.path.basename(self.folder), self.insensitive)
        result = (shown, {c.item.raw: c for c in changes}, error)
        self.cache = (state, result)
        return result

    def moves(self):
        _, changes, _ = self.plan()
        return [(c.item.raw, c.new) for c in changes.values() if c.new]


def matching(items, glob):
    """The items whose name the filter lets through: a glob like *.jpg, or any part of the name."""
    if not glob:
        return items
    pat = glob.casefold()
    if not any(c in pat for c in "*?["):
        pat = f"*{pat}*"
    return [i for i in items if fnmatch.fnmatchcase(i.name.casefold(), pat)]


# -- list --

def entry(e):
    """One directory entry as the List tab shows it; a link is described, not followed."""
    name = unicodedata.normalize("NFC", e.name)
    try:
        st = e.stat(follow_symlinks=False)
    except OSError:
        return Entry(e.name, name, "other", 0, 0, 0.0, None, False)
    target = None
    if stat.S_ISLNK(st.st_mode):
        kind = "link"
        try:
            target = os.readlink(e.path)
        except OSError:
            target = "?"
    elif stat.S_ISDIR(st.st_mode):
        kind = "dir"
    elif stat.S_ISREG(st.st_mode):
        kind = "file"
    else:
        kind = "other"
    cloud = bool(getattr(st, "st_flags", 0) & SF_DATALESS)
    return Entry(e.name, name, kind, st.st_mode, st.st_size, st.st_mtime, target, cloud)


class Lister:
    """One folder's entries, ls -l style, and the folder it is at."""

    def __init__(self, folder, hidden=False):
        self.folder, self.hidden = folder, hidden
        self.sort, self.glob = "name", ""
        self.entries, self.error = [], None
        self.load()

    @staticmethod
    def read(folder):
        with os.scandir(folder) as it:
            return [entry(e) for e in it]

    def load(self):
        try:
            self.entries, self.error = self.read(self.folder), None
        except OSError as e:
            self.entries, self.error = [], f"can't read the folder: {e.strerror or e}"

    def cd(self, folder):
        """Moves to `folder` and clears the filter; on an error stays put and returns it."""
        try:
            entries = self.read(folder)
        except OSError as e:
            return e.strerror or str(e)
        self.folder, self.entries, self.error, self.glob = folder, entries, None, ""
        return None

    def visible(self):
        return [e for e in self.entries if self.hidden or not e.name.startswith(".")]

    def shown(self, measured=None):
        """Folders first, then the rest; dates and sizes biggest first, as ls -t and -S have it.
        `measured` is {raw name: bytes} for folders that have been added up; a folder's own
        st_size says nothing about its contents, so the others sort as 0."""
        measured = measured or {}
        by = {"date": lambda e: -e.mtime,
              "size": lambda e: -measured.get(e.raw, 0) if e.kind == "dir" else -e.size,
              "kind": lambda e: os.path.splitext(e.name)[1].casefold(),
              "name": lambda e: 0}[self.sort]
        items = matching(self.visible(), self.glob)
        return sorted(items, key=lambda e: (e.kind != "dir", by(e), natural(e.name)))


class Sizer:
    """Adds up folders on a thread of its own, one at a time. `sizes` maps a path to
    [bytes, files, done, unreadable]. Sizes are st_size, as the List column shows them; it stays
    on the folder's volume and counts each inode once, as the scan does."""

    def __init__(self):
        self.lock = threading.Lock()
        self.sizes, self.queue = {}, []
        self.current, self.thread, self.stop = None, None, False

    def add(self, paths):
        with self.lock:
            for p in paths:
                if p in self.queue or (p == self.current and not self.sizes[p][2]):
                    continue                   # already on its way
                self.sizes[p] = [0, 0, False, 0]
                self.queue.append(p)
            if self.queue and self.thread is None:
                self.thread = threading.Thread(target=self.run, daemon=True)
                self.thread.start()

    def run(self):
        while True:
            with self.lock:
                if self.stop or not self.queue:
                    self.thread = self.current = None
                    return
                path = self.current = self.queue.pop(0)
                row = self.sizes[path]
            self.measure(path, row)

    def measure(self, path, row):
        seen = set()
        try:
            device = os.lstat(path).st_dev
        except OSError:
            row[3] += 1
            row[2] = True
            return
        stack = [path]
        while stack and not self.stop:
            folder = stack.pop()
            try:
                with os.scandir(folder) as it:
                    for e in it:
                        try:
                            st = e.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if stat.S_ISDIR(st.st_mode):
                            if st.st_dev == device:
                                stack.append(e.path)
                            continue
                        if st.st_nlink > 1:
                            if (st.st_dev, st.st_ino) in seen:
                                continue
                            seen.add((st.st_dev, st.st_ino))
                        row[0] += st.st_size
                        row[1] += 1
            except OSError:
                row[3] += 1
        row[2] = True

    def forget(self, path):
        """Drops what is known about `path`, what is below it and the folders above it."""
        with self.lock:
            for p in list(self.sizes):
                if p == path or p.startswith(path.rstrip("/") + "/") or path.startswith(p.rstrip("/") + "/"):
                    if p not in self.queue and p != self.current:
                        del self.sizes[p]


# -- formatting --

def fmt_size(n):
    """Decimal units, as Finder shows them."""
    for unit, limit in (("TB", 1e12), ("GB", 1e9), ("MB", 1e6), ("kB", 1e3)):
        if n >= limit * 0.9995:
            v = n / limit
            return f"{v:.1f} {unit}" if v < 99.95 else f"{v:.0f} {unit}"
    return f"{n} B"


def parse_size(text):
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmgt]?)b?\s*", text.lower())
    if not m:
        raise ValueError(text)
    return int(float(m[1]) * 1000 ** " kmgt".index(m[2] or " "))


def plural(n, word, many=None):
    return f"{n:,} {word if n == 1 else many or word + 's'}"


def fmt_seconds(s):
    return f"{s:.1f} s" if s < 10 else f"{s:.0f} s" if s < 120 else f"{s // 60:.0f} min {s % 60:.0f} s"


def clean(name):
    """Filenames come NFD-normalised from APFS and may hold control characters."""
    name = unicodedata.normalize("NFC", name)
    if any(ord(c) < 32 or ord(c) == 127 for c in name):
        name = "".join("?" if ord(c) < 32 or ord(c) == 127 else c for c in name)
    return name.encode("utf-8", "replace").decode("utf-8")


def cwidth(text):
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


def fit_left(text, width):
    """Like fit(), but a path keeps its end: the file name matters more than the top folders."""
    if cwidth(text) <= width:
        return fit(text, width)
    kept, used = [], 1
    for ch in reversed(text):
        w = cwidth(ch)
        if used + w > width:
            break
        kept.append(ch)
        used += w
    return fit("…" + "".join(reversed(kept)), width)


def fmt_when(mtime, now):
    """ls's date: the time for the last six months, the year before that."""
    t = time.localtime(mtime)
    return time.strftime("%b %e %H:%M" if abs(now - mtime) < RECENT_SECONDS else "%b %e  %Y", t)


def list_name(e):
    """The name as ls -F shows it, with a link's target."""
    name = clean(e.name) + ("/" if e.kind == "dir" else "")
    return name + (f" → {clean(e.target)}" if e.kind == "link" else "")


def short(path):
    home = os.path.expanduser("~")
    return "~" + path[len(home):] if path == home or path.startswith(home + "/") else path


# ======================================================================== folder watch
#
# Pinned folders are polled, since the stdlib has no FSEvents: a Watcher lstat()s the tree every
# interval on its own thread and diff() compares the scans (what folder_watch_tui.py was).

WATCH_SECONDS = 1.0
WATCH_STEPS = (0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0)   # what + and - step through
WATCH_MAX_ENTRIES = 200_000          # a bigger tree is refused: every scan would take seconds
WATCH_MAX_EVENTS = 5000              # the log keeps this many, oldest dropped
BUCKET_SECONDS = 10            # one column of the activity strip
# skipped unless --all: Finder and Spotlight litter, and the inside of git and Python caches
WATCH_IGNORED = {".DS_Store", ".localized", ".Spotlight-V100", ".fseventsd", ".Trashes", ".git", "__pycache__"}

SPARKS = " ▁▂▃▄▅▆▇█"
# kind of change -> (mark, colour pair)
CHANGES = {"created": ("+", 2), "deleted": ("-", 4), "modified": ("~", 3), "renamed": ("→", 6)}
CHANGE_FILTERS = [None, "created", "deleted", "modified", "renamed"]

# size is the file's new size (old size when deleted, the total for a folder with `count` items)
Event = namedtuple("Event", "when kind path dest is_dir size delta count")
# one scanned entry; dev and ino recognise a file under a new name
Seen = namedtuple("Seen", "is_dir size mtime dev ino")


class TooBig(Exception):
    pass


def tree_snapshot(root, depth=None, everything=False, old=None):
    """{relative path: Seen} for everything below `root`, symlinks not followed. A folder that
    can't be read keeps what `old` had below it, so losing access isn't reported as deletions."""
    entries, unreadable = {}, []
    stack = [("", 0)]
    while stack:
        rel, level = stack.pop()
        try:
            with os.scandir(os.path.join(root, rel)) as it:
                for e in it:
                    if not everything and e.name in WATCH_IGNORED:
                        continue
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue           # gone between the listing and the stat
                    path = f"{rel}/{e.name}" if rel else e.name
                    is_dir = stat.S_ISDIR(st.st_mode)
                    entries[path] = Seen(is_dir, st.st_size, st.st_mtime_ns, st.st_dev, st.st_ino)
                    if len(entries) > WATCH_MAX_ENTRIES:
                        raise TooBig
                    if is_dir and (depth is None or level < depth):
                        stack.append((path, level + 1))
        except OSError:
            if not rel:
                raise                      # the watched folder itself
            unreadable.append(rel + "/")
    if unreadable and old:
        prefixes = tuple(unreadable)
        for path, entry in old.items():
            if path.startswith(prefixes):
                entries.setdefault(path, entry)
    return entries


def parent_of(path):
    return path.rpartition("/")[0]


def diff(old, new, when):
    """The changes from snapshot `old` to `new`, as Events sorted by path."""
    gone = {p: e for p, e in old.items() if p not in new}
    born = {p: e for p, e in new.items() if p not in old}
    events = []

    replaced = {}                          # path -> its old Seen, for files with a new inode
    for p in old.keys() & new.keys():
        o, n = old[p], new[p]
        if o.is_dir != n.is_dir:           # a file became a folder or the other way round
            gone[p], born[p] = o, n
        elif not n.is_dir and (o.size, o.mtime, o.ino) != (n.size, n.mtime, n.ino):
            events.append(Event(when, "modified", p, None, False, n.size, n.size - o.size, 0))
            if o.ino != n.ino:
                replaced[(n.dev, n.ino)] = p

    by_inode = {}
    for p, e in gone.items():
        by_inode.setdefault((e.dev, e.ino), []).append(p)
    renames = {}
    for p, e in sorted(born.items()):
        src = by_inode.get((e.dev, e.ino))
        if src and gone[src[0]].is_dir == e.is_dir:
            renames[src.pop(0)] = p
    # a temp file renamed over its target is the save, already reported as the target's change
    for key, target in replaced.items():
        for src in by_inode.get(key, ()):
            if not gone[src].is_dir:
                gone.pop(src)
    for src, dst in sorted(renames.items()):
        up = parent_of(src)
        if up in renames and renames[up] + src[len(up):] == dst:
            continue                       # moved along with its folder
        e = new[dst]
        events.append(Event(when, "renamed", src, dst, e.is_dir, e.size if not e.is_dir else 0, 0, 0))

    moved_to = set(renames.values())
    for kind, side in (("deleted", gone), ("created", born)):
        tops = {}                          # outermost folder created or deleted -> [items, bytes]
        loose = []
        for p, e in side.items():
            if p in renames or p in moved_to:
                continue
            top, up = p, parent_of(p)
            while up and up in side and up not in renames and up not in moved_to:
                top, up = up, parent_of(up)
            if top == p:
                loose.append(p)
                if e.is_dir:
                    tops.setdefault(p, [0, 0])
            else:
                t = tops.setdefault(top, [0, 0])
                t[0] += 1
                t[1] += 0 if e.is_dir else e.size
        for p in loose:
            e = side[p]
            if e.is_dir:
                count, size = tops[p]
                events.append(Event(when, kind, p, None, True, size, 0, count))
            else:
                events.append(Event(when, kind, p, None, False, e.size, 0, 0))
    events.sort(key=lambda ev: ev.path)
    return events


class Watcher:
    """Scans the tree every `interval` seconds on a thread of its own and keeps the log."""

    def __init__(self, root, depth=None, everything=False, interval=WATCH_SECONDS):
        self.root, self.depth, self.everything, self.interval = root, depth, everything, interval
        self.name = os.path.basename(root.rstrip("/")) or root
        self.lock = threading.Lock()
        self.events = deque(maxlen=WATCH_MAX_EVENTS)
        self.snap = None
        self.error = None
        self.stopped = False               # a tree over WATCH_MAX_ENTRIES is not watched at all
        self.paused = False
        self.scan_ms = 0
        self.scanned_at = None
        self.files = self.dirs = self.bytes = 0
        self.total = 0                     # changes since the start, including any dropped from the log
        self.wake = threading.Event()

    def start(self):
        threading.Thread(target=self.loop, daemon=True).start()

    def stop(self):
        self.stopped = True
        self.wake.set()

    def state(self):
        """(mark, colour pair) for its pin."""
        if self.error and self.stopped:
            return "■", 4
        if self.error:
            return "!", 4
        return ("‖", 3) if self.paused else ("●", 2)

    def loop(self):
        while not self.stopped:
            if not self.paused:
                self.poll()
            self.wake.wait(self.interval)
            self.wake.clear()

    def poll(self):
        """One scan; returns the changes it found. A pause doesn't lose changes: the first scan
        after it compares against the last one before it."""
        started = time.monotonic()
        try:
            new = tree_snapshot(self.root, self.depth, self.everything, self.snap)
        except TooBig:
            self.error = (f"more than {WATCH_MAX_ENTRIES:,} files and folders — too many to poll;"
                          " pin a smaller folder" + (" or use --depth" if self.depth is None else ""))
            self.stopped = True
            return []
        except OSError as e:
            self.error = f"can't read the folder: {e.strerror or e}"
            return []
        changes = diff(self.snap, new, time.time()) if self.snap is not None else []
        files = sum(not e.is_dir for e in new.values())
        with self.lock:
            self.snap = new
            self.error = None
            self.scan_ms = (time.monotonic() - started) * 1000
            self.scanned_at = time.time()
            self.files, self.dirs = files, len(new) - files
            self.bytes = sum(e.size for e in new.values() if not e.is_dir)
            self.events.extend(changes)
            self.total += len(changes)
        return changes

    def clear(self):
        with self.lock:
            self.events.clear()

    def log(self):
        with self.lock:
            return list(self.events)


def fmt_delta(n):
    if n == 0:
        return "touched"
    return ("+" if n > 0 else "−") + fmt_size(abs(n))


def fmt_ago(seconds):
    s = int(seconds)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    return f"{s // 3600}h {s % 3600 // 60}m"


def fmt_interval(s):
    return f"{s:g}s"


def describe(ev):
    """The path column of a log line."""
    slash = "/" if ev.is_dir else ""
    text = clean(ev.path) + slash
    if ev.kind == "renamed":
        text += " → " + clean(ev.dest) + slash
    if ev.count:
        text += f"  ({ev.count:,} item{'s' if ev.count != 1 else ''})"
    return text


def amount(ev):
    """The size column of a log line."""
    if ev.kind == "modified":
        return fmt_delta(ev.delta)
    if ev.is_dir:
        return fmt_size(ev.size) if ev.count else ""
    return fmt_size(ev.size)


def activity(events, buckets, now):
    """Changes per BUCKET_SECONDS for the last `buckets` buckets, oldest first."""
    counts = [0] * buckets
    for ev in events:
        i = int((now - ev.when) // BUCKET_SECONDS)
        if 0 <= i < buckets:
            counts[buckets - 1 - i] += 1
    return counts


def spark(counts):
    top = max(counts, default=0)
    if not top:
        return "·" * len(counts)
    return "".join("·" if c == 0 else SPARKS[max(1, round(c / top * (len(SPARKS) - 1)))] for c in counts)


# ======================================================================== text stats
#
# Lines of code, comments and blanks per language, words and metrics of a file or a folder of
# text (what text_stats_tui.py was). In a git work tree the files are git's.

TEXT_MAX_BYTES = 10_000_000    # bigger files are skipped as "too big"
LONG_LINES = (80, 120)         # lines longer than these are counted
TEXT_SKIP_DIRS = {"node_modules", "__pycache__", "venv", "env", "build", "dist", "target", "vendor",
             "site-packages", "Pods", "DerivedData"}   # and hidden folders; only used outside git
HBARS = " ▏▎▍▌▋▊▉█"

# name -> (extensions and file names, line comments, block comments, string quotes, kind)
# A block comment written (start, end, True) only counts at the start of a line (Python docstrings);
# elsewhere it's a string. kind is code, markup, prose (readability applies) or data.
C_LIKE = (("//",), (("/*", "*/"),), ('"', "'"))
HASH = (("#",), (), ('"', "'"))
LANGUAGES = {
    "Python": (".py .pyw .pyi", ("#",), (('"""', '"""', True), ("'''", "'''", True)), ('"""', "'''", '"', "'"), "code"),
    "JavaScript": (".js .mjs .cjs .jsx", *C_LIKE[:2], ('"', "'", "`"), "code"),
    "TypeScript": (".ts .tsx .mts .cts", *C_LIKE[:2], ('"', "'", "`"), "code"),
    "Java": (".java", *C_LIKE, "code"),
    "Kotlin": (".kt .kts", *C_LIKE[:2], ('"""', '"', "'"), "code"),
    "Swift": (".swift", *C_LIKE[:2], ('"""', '"'), "code"),
    "Objective-C": (".m .mm", *C_LIKE, "code"),
    "C": (".c", *C_LIKE, "code"),
    "C header": (".h", *C_LIKE, "code"),
    "C++": (".cpp .cc .cxx .hpp .hh .hxx", *C_LIKE, "code"),
    "C#": (".cs", *C_LIKE, "code"),
    "Go": (".go", *C_LIKE[:2], ('"', "'", "`"), "code"),
    "Rust": (".rs", *C_LIKE[:2], ('"',), "code"),
    "Zig": (".zig", ("//",), (), ('"',), "code"),
    "Dart": (".dart", *C_LIKE[:2], ("'''", '"""', '"', "'"), "code"),
    "Scala": (".scala .sc", *C_LIKE[:2], ('"""', '"'), "code"),
    "Groovy": (".groovy .gradle", *C_LIKE, "code"),
    "PHP": (".php", ("//", "#"), (("/*", "*/"),), ('"', "'"), "code"),
    "Ruby": (".rb .rake Gemfile Rakefile", ("#",), (("=begin", "=end", True),), ('"', "'"), "code"),
    "Perl": (".pl .pm", ("#",), (("=pod", "=cut", True),), ('"', "'"), "code"),
    "Lua": (".lua", ("--",), (("--[[", "]]"),), ('"', "'"), "code"),
    "R": (".r .R", ("#",), (), ('"', "'"), "code"),
    "Julia": (".jl", ("#",), (("#=", "=#"),), ('"""', '"'), "code"),
    "Haskell": (".hs", ("--",), (("{-", "-}"),), ('"',), "code"),
    "Elixir": (".ex .exs", ("#",), (), ('"""', '"', "'"), "code"),
    "Erlang": (".erl .hrl", ("%",), (), ('"',), "code"),
    "Clojure": (".clj .cljs .cljc .edn", (";",), (), ('"',), "code"),
    "Lisp": (".lisp .lsp .el .scm .rkt", (";",), (("#|", "|#"),), ('"',), "code"),
    "OCaml": (".ml .mli", (), (("(*", "*)"),), ('"',), "code"),
    "Nim": (".nim", ("#",), (("#[", "]#"),), ('"""', '"'), "code"),
    "Fortran": (".f .f90 .f95 .for", ("!",), (), ('"', "'"), "code"),
    "Pascal": (".pas .pp", ("//",), (("{", "}"), ("(*", "*)")), ("'",), "code"),
    "Visual Basic": (".vb .vbs .bas", ("'",), (), ('"',), "code"),
    "Assembly": (".s .S .asm", (";", "#"), (("/*", "*/"),), ('"',), "code"),
    "Shell": (".sh .bash .zsh .ksh .bashrc .zshrc .profile .bash_profile .zprofile", *HASH, "code"),
    "Fish": (".fish", *HASH, "code"),
    "PowerShell": (".ps1 .psm1 .psd1", ("#",), (("<#", "#>"),), ('"', "'"), "code"),
    "Batch": (".bat .cmd", ("REM ", "rem ", "Rem ", "::", "@REM ", "@rem "), (), ('"',), "code"),
    "AutoHotkey": (".ahk", (";",), (("/*", "*/", True),), ('"',), "code"),
    "AppleScript": (".applescript .scpt", ("--", "#"), (("(*", "*)"),), ('"',), "code"),
    "Vim script": (".vim .vimrc", ('"',), (), ("'",), "code"),
    "SQL": (".sql", ("--",), (("/*", "*/"),), ("'", '"'), "code"),
    "Makefile": (".mk Makefile makefile GNUmakefile", ("#",), (), (), "code"),
    "Dockerfile": ("Dockerfile .dockerfile Containerfile", ("#",), (), (), "code"),
    "CMake": (".cmake CMakeLists.txt", ("#",), (), ('"',), "code"),
    "Nix": (".nix", ("#",), (("/*", "*/"),), ('"',), "code"),
    "Terraform": (".tf .tfvars .hcl", ("#", "//"), (("/*", "*/"),), ('"',), "code"),
    "Protobuf": (".proto", *C_LIKE[:2], ('"', "'"), "code"),
    "GraphQL": (".graphql .gql", ("#",), (), ('"""', '"'), "code"),
    "HTML": (".html .htm .xhtml", (), (("<!--", "-->"),), (), "markup"),
    "XML": (".xml .xsl .xslt .svg .plist .xib .storyboard .csproj", (), (("<!--", "-->"),), (), "markup"),
    "Vue": (".vue", ("//",), (("<!--", "-->"), ("/*", "*/")), ('"', "'", "`"), "markup"),
    "Svelte": (".svelte", ("//",), (("<!--", "-->"), ("/*", "*/")), ('"', "'", "`"), "markup"),
    "CSS": (".css", (), (("/*", "*/"),), ('"', "'"), "markup"),
    "SCSS": (".scss .sass .less", ("//",), (("/*", "*/"),), ('"', "'"), "markup"),
    "TeX": (".tex .sty .cls .bib", ("%",), (), (), "prose"),
    "Markdown": (".md .markdown .mdx", (), (("<!--", "-->"),), (), "prose"),
    "reStructuredText": (".rst", (), (), (), "prose"),
    "Org": (".org", (), (), (), "prose"),
    "Roff": (".1 .2 .3 .4 .5 .6 .7 .8 .9 .man .roff .mdoc", ('.\\"', "'\\\"", '.\\#'), (), (), "markup"),
    "Text": (".txt .text README LICENSE COPYING AUTHORS CHANGELOG NOTICE", (), (), (), "prose"),
    "JSON": (".json .jsonc .json5 .geojson .ipynb", ("//",), (("/*", "*/"),), ('"',), "data"),
    "YAML": (".yaml .yml", ("#",), (), ('"', "'"), "data"),
    "TOML": (".toml", ("#",), (), ('"""', '"', "'"), "data"),
    "INI": (".ini .cfg .conf .properties .editorconfig .gitconfig", ("#", ";"), (), (), "data"),
    "CSV": (".csv .tsv", (), (), (), "data"),
    "Git config": (".gitignore .gitattributes .gitmodules .dockerignore .npmignore", ("#",), (), (), "data"),
    "Other": ("", (), (), (), "data"),
}
SHEBANGS = {"python": "Python", "python3": "Python", "bash": "Shell", "sh": "Shell", "zsh": "Shell",
            "ksh": "Shell", "fish": "Fish", "node": "JavaScript", "deno": "TypeScript", "ruby": "Ruby",
            "perl": "Perl", "lua": "Lua", "php": "PHP", "Rscript": "R", "osascript": "AppleScript",
            "pwsh": "PowerShell", "make": "Makefile"}

STOPWORDS = set("""a about above after again against all am an and any are as at be because been before being
below between both but by can could did do does doing down during each few for from further had has have having
he her here hers herself him himself his how i if in into is it its itself just me more most my myself no nor not
now of off on once only or other our ours ourselves out over own same she should so some such than that the their
theirs them themselves then there these they this those through to too under until up very was we were what when
where which while who whom why will with would you your yours yourself yourselves s t don isn doesn it's i'm
you're can't won't didn't don't isn't let's that's there's what's""".split())
# hidden from the word list with `c`: Python's own keywords plus the common ones of other languages
KEYWORDS = {k.lower() for k in keyword.kwlist + keyword.softkwlist} | set("""self cls this super new delete
null nil undefined true false void int char long short float double bool boolean string str var let const func
function fn def end elif elsif else then fi done esac do while for foreach switch case default break continue
return goto try catch finally throw throws raise public private protected static final abstract virtual override
struct enum class interface extends implements package import include using namespace typedef sizeof unsigned
signed auto extern register volatile inline async await yield echo local export typeof instanceof mut impl pub
crate use mod match where trait dyn ref println printf print len range dict list tuple set get none""".split())
WORD = re.compile(r"[^\W\d_]+(?:['’][^\W\d_]+)*")
SENTENCE_END = re.compile(r"[.!?]+(?=\s|$)")
VOWELS = re.compile(r"[aeiouy]+")
EOL = re.compile(r"\r\n|\r|\n")
TODO = re.compile(r"\b(TODO|FIXME|XXX|HACK)\b")
TEXT_VIEWS = ["languages", "files", "words", "metrics"]


class Lang:
    """A LANGUAGES entry compiled for counting: one regex finds the next comment or string start."""

    def __init__(self, name, spec):
        names, line, blocks, quotes, kind = spec
        self.name, self.kind = name, kind
        self.exts = names.split()
        self.tokens = {}                   # token -> (what, end, start-of-line only)
        for q in quotes:
            self.tokens[q] = ("string", q, False)
        for block in blocks:
            self.tokens[block[0]] = ("block", block[1], len(block) > 2)
        for lc in line:
            self.tokens[lc] = ("line", None, False)
        ordered = sorted(self.tokens, key=len, reverse=True)   # """ before "
        self.rx = re.compile("|".join(map(re.escape, ordered))) if ordered else None
        self.ends = {q: re.compile(r"\\.|" + re.escape(q)) for q in quotes}


LANGS = {name: Lang(name, spec) for name, spec in LANGUAGES.items()}
BY_NAME = {}
for _lang in LANGS.values():
    for _e in _lang.exts:
        BY_NAME[_e if _e.startswith(".") else "=" + _e] = _lang


def prose(lang):
    """Keywords are left in when the scope is a prose language: "use" and "end" are words there."""
    return lang is not None and LANGS[lang].kind == "prose"


def detect(path, first_line):
    base = os.path.basename(path)
    lang = BY_NAME.get("=" + base)
    if lang is None:
        ext = os.path.splitext(base)[1]
        lang = BY_NAME.get(ext) or BY_NAME.get(ext.lower())
    if lang is None and first_line.startswith("#!"):
        parts = first_line[2:].split()
        if parts:
            prog = os.path.basename(parts[0])
            if prog == "env" and len(parts) > 1:
                prog = parts[1] if not parts[1].startswith("-") else parts[-1]
            lang = LANGS.get(SHEBANGS.get(re.sub(r"[\d.]+$", "", prog)) or SHEBANGS.get(prog, ""))
    if lang is None and "." not in base.lstrip("."):
        lang = LANGS["Text"]               # LICENSE-like names without an extension
    return lang or LANGS["Other"]


def classify(lines, lang):
    """(code, comment, blank) line counts."""
    code = comment = blank = 0
    in_block = in_str = None
    for raw in lines:
        s = raw.strip()
        if not s:
            blank += 1
            continue
        if lang.rx is None:
            code += 1
            continue
        has_code = has_comment = False
        i, n = 0, len(s)
        while i < n:
            if in_block:
                has_comment = True
                j = s.find(in_block, i)
                if j < 0:
                    break
                i, in_block = j + len(in_block), None
            elif in_str:
                has_code = True
                for m in lang.ends[in_str].finditer(s, i):
                    if m.group() == in_str:
                        i, in_str = m.end(), None
                        break
                else:
                    break
            else:
                m = lang.rx.search(s, i)
                if (s[i:m.start()] if m else s[i:]).strip():
                    has_code = True
                if not m:
                    break
                what, end, line_start = lang.tokens[m.group()]
                i = m.end()
                if what == "line":
                    has_comment = True
                    break
                if what == "block" and (not line_start or (m.start() == 0 and not has_code)):
                    in_block, has_comment = end, True
                elif what == "block" and m.group() not in lang.ends:
                    has_code = True        # a start-of-line-only marker mid-line is just code
                else:
                    in_str, has_code = m.group(), True
        if in_str and len(in_str) == 1 and in_str != "`":
            in_str = None                  # ordinary quotes don't run past the line
        if has_code:
            code += 1
        elif has_comment:
            comment += 1
        else:
            code += 1
    return code, comment, blank


def syllables(word):
    word = word.lower()
    count = len(VOWELS.findall(word))
    if word.endswith("e") and not word.endswith(("le", "ee")) and count > 1:
        count -= 1
    return max(1, count)


def indent_width(counts):
    """The indent step of a file from how many lines start with n spaces."""
    total = sum(counts.values())
    if not total:
        return None
    for width in (8, 4, 3, 2):
        if sum(c for n, c in counts.items() if n % width == 0) >= 0.9 * total:
            return width
    return 1


class FileStat:
    __slots__ = ("path", "lang", "bytes", "chars", "lines", "code", "comment", "blank", "words",
                 "longest", "longest_at", "long", "eol", "final_newline", "trailing", "indent",
                 "width", "encoding", "todos", "sentences", "syllables", "non_ascii")


def analyse(path, rel):
    """A FileStat and the file's words, or (None, reason) for a skipped file."""
    try:
        size = os.path.getsize(path)
        if size > TEXT_MAX_BYTES:
            return None, "too big"
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None, "unreadable"
    if b"\0" in data[:8192]:
        return None, "binary"
    bom = data.startswith(b"\xef\xbb\xbf")
    try:
        text = data.decode("utf-8-sig")
        encoding = "ASCII" if data.isascii() else "UTF-8 with BOM" if bom else "UTF-8"
    except UnicodeDecodeError:
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            return None, "binary"          # UTF-16 is rare enough in source to treat as binary
        text, encoding = data.decode("latin-1"), "Latin-1"
    st = FileStat()
    st.path, st.bytes, st.chars, st.encoding = rel, size, len(text), encoding
    crlf = text.count("\r\n")
    cr, lf = text.count("\r") - crlf, text.count("\n") - crlf
    kinds = [name for name, n in (("CRLF", crlf), ("LF", lf), ("CR", cr)) if n]
    st.eol = kinds[0] if len(kinds) == 1 else "mixed" if kinds else "none"
    st.final_newline = text.endswith(("\n", "\r")) or not text
    lines = EOL.split(text)                # not splitlines(): that also breaks at form feeds and \x85
    if lines[-1] == "":
        lines.pop()
    st.lang = detect(rel, lines[0] if lines else "")
    st.lines = len(lines)
    st.code, st.comment, st.blank = classify(lines, st.lang)
    st.longest, st.longest_at = 0, 0
    st.long = [0] * len(LONG_LINES)
    st.trailing = 0
    tabs = spaces = 0
    widths = Counter()
    for no, line in enumerate(lines, 1):
        n = len(line)
        if n > st.longest:
            st.longest, st.longest_at = n, no
        for k, limit in enumerate(LONG_LINES):
            if n > limit:
                st.long[k] += 1
        if line and line[-1] in " \t":
            st.trailing += 1
        if line[:1] == "\t":
            tabs += 1
        elif line[:1] == " " and line.strip():
            spaces += 1
            widths[n - len(line.lstrip(" "))] += 1
    st.indent = None if not tabs and not spaces else "tabs" if not spaces else "spaces" if not tabs else "mixed"
    st.width = indent_width(widths) if st.indent == "spaces" else None
    words = WORD.findall(text)
    st.words = len(words)
    st.todos = Counter(TODO.findall(text))
    st.non_ascii = 0 if encoding == "ASCII" else len(text) - len(text.encode("ascii", "ignore"))
    if st.lang.kind == "prose":
        st.sentences = len(SENTENCE_END.findall(text))
        st.syllables = sum(syllables(w) for w in words)
    else:
        st.sentences = st.syllables = 0
    return st, Counter(w.lower() for w in words)


def git_files(root):
    """(paths relative to root, through git) — or None when root isn't in a git work tree."""
    try:
        out = subprocess.run(["git", "-C", root, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                             capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    return [p for p in out.stdout.decode("utf-8", "surrogateescape").split("\0") if p]


def text_walk(root):
    """Outside git: hidden folders, dependencies, ~/Library and the insides of packages are left out."""
    for folder, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in TEXT_SKIP_DIRS
                         and not d.endswith(BUNDLES) and os.path.join(folder, d) not in SKIPPED_PATHS)
        for name in sorted(files):
            if name != ".DS_Store":
                yield os.path.relpath(os.path.join(folder, name), root)


class TextScan:
    def __init__(self, root, use_git=True):
        self.root = root
        self.lock = threading.Lock()
        self.files = []
        self.words = {}                    # language name -> Counter
        self.skipped = Counter()           # reason -> files
        self.source = "file"
        self.busy = True
        self.started = time.monotonic()
        self.elapsed = 0.0
        self.seen = 0
        self.use_git = use_git
        self.stop = False                  # set when another file or folder is looked at, or on quitting
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        try:
            self.collect()
        finally:                           # an unexpected error mustn't leave --once waiting forever
            self.elapsed = time.monotonic() - self.started
            self.busy = False

    def collect(self):
        if os.path.isfile(self.root):
            paths, base = [os.path.basename(self.root)], os.path.dirname(self.root)
        else:
            listed = git_files(self.root) if self.use_git else None
            if not listed:
                listed = None              # not a repository, or a folder it ignores (Homebrew's Cellar)
            self.source = "git" if listed is not None else "walk"
            paths, base = (listed if listed is not None else text_walk(self.root)), self.root
        for rel in paths:
            if self.stop:
                return
            full = os.path.join(base, rel)
            self.seen += 1
            if os.path.islink(full) or not os.path.isfile(full):
                continue                   # symlinks, submodules, deleted-but-tracked
            st, words = analyse(full, rel)
            with self.lock:
                if st is None:
                    self.skipped[words] += 1
                    continue
                self.files.append(st)
                self.words.setdefault(st.lang.name, Counter()).update(words)

    def snapshot(self):
        with self.lock:
            return list(self.files)

    def word_counts(self, lang):
        with self.lock:
            if lang is not None:
                return Counter(self.words.get(lang, ()))
            total = Counter()
            for c in self.words.values():
                total.update(c)
            return total


def languages(files):
    """[(name, kind, files, lines, code, comment, blank, bytes)]"""
    rows = {}
    for f in files:
        r = rows.setdefault(f.lang.name, [f.lang.name, f.lang.kind, 0, 0, 0, 0, 0, 0])
        r[2] += 1
        r[3] += f.lines
        r[4] += f.code
        r[5] += f.comment
        r[6] += f.blank
        r[7] += f.bytes
    return [tuple(r) for r in rows.values()]


def metrics(files, words):
    """The Metrics page as [(section, [(label, value)])]."""
    if not files:
        return []
    n = len(files)
    lines = sum(f.lines for f in files)
    code, comment, blank = (sum(getattr(f, k) for f in files) for k in ("code", "comment", "blank"))
    total_words = sum(words.values())
    unique = len(words)
    once = sum(1 for c in words.values() if c == 1)
    letters = sum(len(w) * c for w, c in words.items())
    nonblank = lines - blank
    chars = sum(f.chars for f in files)
    longest = max(files, key=lambda f: f.longest)
    biggest = max(files, key=lambda f: f.lines)
    pct = lambda a, b: f"{a / b:.1%}" if b else "–"
    out = [("Size", [
        ("files", f"{n:,}"),
        ("lines", f"{lines:,}  ({code:,} code · {comment:,} comment · {blank:,} blank)"),
        ("comment density", f"{pct(comment, code + comment)} of non-blank lines"),
        ("bytes", fmt_size(sum(f.bytes for f in files))),
        ("characters", f"{chars:,}  ({sum(f.non_ascii for f in files):,} outside ASCII)"),
        ("average file", f"{lines / n:,.0f} lines"),
        ("largest file", f"{biggest.path}  {biggest.lines:,} lines"),
    ]), ("Words", [
        ("words", f"{total_words:,}"),
        ("distinct words", f"{unique:,}"),
        ("lexical diversity", f"{pct(unique, total_words)}  (distinct ÷ total; lower means more repetition)"),
        ("used only once", f"{once:,}  ({pct(once, unique)} of distinct words: the hapax legomena)"),
        ("average word length", f"{letters / total_words:.1f} letters" if total_words else "–"),
    ]), ("Lines", [
        ("average line length", f"{(chars - lines) / nonblank:.0f} characters (non-blank)" if nonblank else "–"),
        ("longest line", f"{longest.longest:,} characters  {longest.path}:{longest.longest_at}"),
    ] + [(f"longer than {limit}", f"{sum(f.long[k] for f in files):,} lines in "
          f"{sum(1 for f in files if f.long[k]):,} files") for k, limit in enumerate(LONG_LINES)] + [
        ("trailing whitespace", f"{sum(f.trailing for f in files):,} lines in {sum(1 for f in files if f.trailing):,} files"),
        ("no newline at the end", f"{sum(1 for f in files if not f.final_newline):,} files"),
    ])]

    def tally(key, order=None):
        c = Counter(key(f) for f in files)
        c.pop(None, None)
        items = sorted(c.items(), key=lambda kv: (order.index(kv[0]) if order and kv[0] in order else 99, -kv[1]))
        return "  ·  ".join(f"{k} {v:,}" for k, v in items) or "–"

    out.append(("Format (files)", [
        ("line endings", tally(lambda f: f.eol, ["LF", "CRLF", "CR", "mixed", "none"])),
        ("encoding", tally(lambda f: f.encoding, ["ASCII", "UTF-8", "UTF-8 with BOM", "Latin-1"])),
        ("indentation", tally(lambda f: f.indent, ["spaces", "tabs", "mixed"])),
        ("indent width", tally(lambda f: f"{f.width} spaces" if f.width and f.width > 1 else
                               "irregular" if f.width else None)),
    ]))
    todos = Counter()
    for f in files:
        todos.update(f.todos)
    out.append(("Markers", [("TODO · FIXME · XXX · HACK",
                             "  ".join(f"{todos.get(k, 0):,}" for k in ("TODO", "FIXME", "XXX", "HACK")))]))
    prose = [f for f in files if f.lang.kind == "prose" and f.sentences]
    if prose:
        pw, ps, psyl = sum(f.words for f in prose), sum(f.sentences for f in prose), sum(f.syllables for f in prose)
        ease = 206.835 - 1.015 * pw / ps - 84.6 * psyl / pw if pw else 0
        grade = 0.39 * pw / ps + 11.8 * psyl / pw - 15.59 if pw else 0
        out.append((f"Readability ({plural(len(prose), 'prose file')}, English formulas)", [
            ("sentences", f"{ps:,}  ({pw / ps:.1f} words each)"),
            ("Flesch reading ease", f"{ease:.0f}  ({ease_label(round(ease))})"),
            ("Flesch–Kincaid grade", f"{grade:.1f}  (US school years)"),
            ("reading time", f"{fmt_minutes(pw / 238)} at 238 words a minute"),
        ]))
    return out


def ease_label(score):
    for limit, label in ((90, "very easy"), (80, "easy"), (70, "fairly easy"), (60, "plain English"),
                         (50, "fairly difficult"), (30, "difficult")):
        if score >= limit:
            return label
    return "very difficult"


def fmt_minutes(m):
    if m < 1:
        return "under a minute"
    return f"{m:.0f} min" if m < 60 else f"{int(m) // 60} h {int(m) % 60:02d} min"


def hbar(fraction, width):
    cells = max(0.0, min(1.0, fraction)) * width
    full = int(cells)
    part = HBARS[int((cells - full) * 8)] if full < width else ""
    return ("█" * full + part.strip()).ljust(width)


LANG_SORTS = [("code", 4), ("lines", 3), ("files", 2), ("comment", 5), ("name", 0)]
FILE_SORTS = [("lines", "lines"), ("code", "code"), ("comment", "comment"), ("size", "bytes"), ("path", "path")]



class WatchView:
    """The Watch tab: the changes in the pinned folders, newest first. `p` picks one folder or all."""

    def __init__(self, app):
        self.app = app
        self.filter = None                 # one of CHANGE_FILTERS
        self.search = ""
        self.focus = None                  # a pinned Watcher, or None for all of them
        self.sel = None                    # the selected Event; None follows the newest
        self.top = 0
        self.bell = False
        self.heard = 0                     # the total when the bell last rang
        self.seen = 0                      # the total when the changes were last on screen
        self.interval = WATCH_SECONDS

    def total(self):
        return sum(wt.total for wt in self.app.pins)

    def watchers(self):
        return [self.focus] if self.focus in self.app.pins else self.app.pins

    def rows(self):
        """(watcher, event), newest first, with the kind filter and search applied."""
        pairs = sorted(((wt, ev) for wt in self.watchers() for ev in wt.log()), key=lambda p: p[1].when)
        needle = self.search.lower()
        return [(wt, ev) for wt, ev in reversed(pairs)
                if (self.filter is None or ev.kind == self.filter)
                and (not needle or needle in ev.path.lower() or needle in (ev.dest or "").lower())]

    def label(self, wt, ev):
        """A log line's path: with the pinned folder's name in front when all of them are shown."""
        return describe(ev) if self.focus is not None else f"{clean(wt.name)}/{describe(ev)}"

    # -- drawing --

    def draw(self, h, w):
        app = self.app
        dim = curses.color_pair(5)
        if not app.pins:
            app.put(2, 2, "No folders are watched.", curses.A_BOLD)
            app.put(3, 2, "W on a folder in the List tab pins it: its changes show to the side of the list "
                    "and here.", dim)
            return
        self.seen = self.total()
        x = 1
        for wt in [None] + app.pins:
            if wt is None:
                text, attr = f" all {len(app.pins)} ", curses.color_pair(1)
            else:
                mark, pair = wt.state()
                text, attr = f" {mark} {clean(wt.name)} ", curses.color_pair(pair)
            if wt is self.focus:
                attr = curses.A_REVERSE | curses.A_BOLD
            if x + cwidth(text) >= w:
                break
            app.put(1, x, text, attr, cwidth(text))
            x += cwidth(text) + 1

        shown = self.watchers()
        error = next((f"{clean(wt.name)}: {wt.error}" for wt in shown if wt.error), None)
        if error:
            app.put(2, 1, error, curses.color_pair(4))
        elif all(wt.scanned_at is None for wt in shown):
            app.put(2, 1, "first scan…", curses.color_pair(3))
        else:
            files, dirs = sum(wt.files for wt in shown), sum(wt.dirs for wt in shown)
            size, ms = sum(wt.bytes for wt in shown), sum(wt.scan_ms for wt in shown)
            where = f"{clean(short(self.focus.root))} · " if self.focus else ""
            app.put(2, 1, f"{where}{plural(files, 'file')} · {plural(dirs, 'folder')} · {fmt_size(size)}   "
                    f"scan {ms:.0f} ms every {fmt_interval(self.interval)}", dim)

        now = time.time()
        events = [ev for wt in shown for ev in wt.log()]
        total = sum(wt.total for wt in shown)
        lead = "activity "
        newest = max((ev.when for ev in events), default=None)
        last = (f"  last change {fmt_ago(now - newest)} ago" if newest
                else f"  {plural(total, 'change')}" if total else "  no changes yet")
        span = max(0, w - 2 - len(lead) - len(last) - 1)
        app.put(3, 1, lead, dim)
        app.put(3, 1 + len(lead), spark(activity(events, span, now)), curses.color_pair(1), span)
        app.put(3, 1 + len(lead) + span, last, dim)

        tally = {k: 0 for k in CHANGES}
        for ev in events:
            tally[ev.kind] += 1
        x = 1
        for kind, (mark, pair) in CHANGES.items():
            text = f"{mark} {tally[kind]:,} {kind}"
            on = self.filter in (None, kind)
            attr = curses.color_pair(pair) | (curses.A_BOLD if self.filter == kind else 0) if on else dim
            app.put(4, x, text, attr, len(text))
            x += len(text) + 3
        if self.search:
            app.put(4, x, f"/ {self.search}", curses.color_pair(1))
        self.draw_log(5, h - 6, w)

    def draw_log(self, y0, height, w):
        app = self.app
        rows = self.rows()
        if not rows:
            if any(wt.scanned_at for wt in self.watchers()):
                what = "nothing matches" if self.filter or self.search else "no changes yet — this updates on its own"
                app.put(y0 + 1, 2, what, curses.color_pair(5))
            return
        index = self.index(rows)
        self.top = app.scroll(self.top, index, index, height, len(rows))
        size_w = 10
        path_w = w - 1 - 9 - 2 - 2 - size_w - 1
        for i, (wt, ev) in enumerate(rows[self.top:self.top + height]):
            y = y0 + i
            mark, pair = CHANGES[ev.kind]
            base = curses.A_REVERSE if self.top + i == index else 0
            app.put(y, 0, " " * w, base)
            app.put(y, 1, time.strftime("%H:%M:%S", time.localtime(ev.when)), base | curses.color_pair(5), 8)
            app.put(y, 11, mark, base | curses.color_pair(pair) | curses.A_BOLD, 1)
            app.put(y, 13, fit_left(self.label(wt, ev), path_w), base | (curses.A_BOLD if ev.is_dir else 0), path_w)
            app.put(y, w - size_w - 1, amount(ev).rjust(size_w), base | curses.color_pair(pair), size_w)
        if len(rows) > height:
            app.shown = f"{self.top + 1}–{min(len(rows), self.top + height)} of {len(rows):,}"

    def keys(self):
        return ["↑↓ move", "⏎ Finder", "p folder", f"f {self.filter or 'all'}", "/ find", "␣ pause",
                f"+- {fmt_interval(self.interval)}", "W stop watching", "x clear", "c copy",
                f"b bell{' on' if self.bell else ''}", "⇥ text"]

    # -- selection --

    def index(self, rows):
        if self.sel is not None:
            for i, (_, ev) in enumerate(rows):
                if ev is self.sel:
                    return i
            self.sel = None                # filtered away or dropped from the log
        return 0

    def move(self, delta):
        rows = self.rows()
        if rows:
            i = max(0, min(len(rows) - 1, self.index(rows) + delta))
            self.sel = None if i == 0 else rows[i][1]   # back at the top it follows the newest again

    def selected(self):
        rows = self.rows()
        return rows[self.index(rows)] if rows else (None, None)

    # -- keys --

    def handle(self, ch, steps):
        app = self.app
        wt, ev = self.selected()
        path = os.path.join(wt.root, ev.dest if ev.kind == "renamed" else ev.path) if ev else None
        if ch in steps:
            self.move(steps[ch])
        elif ch in (curses.KEY_ENTER, 10, 13, ord("o")) and ev:
            if os.path.lexists(path):
                app.reveal(path)
            else:
                app.warn(f"{describe(ev)} is no longer there")
        elif ch == ord("c") and ev:
            app.copy(path)
        elif ch == ord("p"):
            order = [None] + app.pins
            self.focus = order[(order.index(self.focus) + 1) % len(order)] if self.focus in order else None
            self.sel, self.top = None, 0
        elif ch == ord("W"):
            if self.focus is None:
                app.say("p picks a folder first; W then stops watching it")
            else:
                app.toggle_pin(self.focus.root)
        elif ch == ord("f"):
            self.filter = CHANGE_FILTERS[(CHANGE_FILTERS.index(self.filter) + 1) % len(CHANGE_FILTERS)]
            self.top = 0
        elif ch == ord("/"):
            text = app.prompt(" search the changes: ", self.search)
            if text is not None:
                self.search, self.top = text.strip(), 0
        elif ch == 27 and (self.search or self.filter):
            self.search, self.filter, self.top = "", None, 0
        elif ch == ord(" "):
            paused = not all(w_.paused for w_ in self.watchers())
            for w_ in self.watchers():
                w_.paused = paused
                w_.wake.set()
            app.say("paused — changes made meanwhile show up on resume" if paused else "watching again")
        elif ch == ord("x"):
            for w_ in self.watchers():
                w_.clear()
            self.sel, self.top = None, 0
        elif ch == ord("r"):
            for w_ in self.watchers():
                w_.wake.set()
        elif ch in (ord("+"), ord("="), ord("-"), ord("_")):
            up = ch in (ord("+"), ord("="))
            later = [s for s in WATCH_STEPS if (s > self.interval if up else s < self.interval)]
            if later:
                self.interval = min(later) if up else max(later)
                for w_ in app.pins:
                    w_.interval = self.interval
                    w_.wake.set()
                app.say(f"scanning every {fmt_interval(self.interval)}")
        elif ch == ord("b"):
            self.bell = not self.bell
            app.say("bell on: it beeps when something changes" if self.bell else "bell off")


class TextView:
    """The Text tab, over one TextScan. Drawn between the tab row and the footer of the App."""

    def __init__(self, app, scan):
        self.app, self.scan = app, scan
        self.view = "languages"
        self.lang = None                   # the language filter of the files, words and metrics views
        self.sel = dict.fromkeys(TEXT_VIEWS, 0)
        self.top = dict.fromkeys(TEXT_VIEWS, 0)
        self.lang_sort = 0
        self.file_sort = 0
        self.stop = True                   # hide English stop words
        self.keywords = True               # hide programming-language keywords
        self.min_len = 3
        self.cache = {}                    # (what, key) -> (files seen, value)
        self.page = 1

    def say(self, text, attr=None):
        self.app.say(text, attr)

    def put(self, y, x, text, attr=0, width=None):
        self.app.put(y, x, text, attr, width)

    def cached(self, what, key, make):
        """Recomputed when more files are in, at most once a second while the scan runs."""
        stamp = len(self.scan.files)
        hit = self.cache.get((what, key))
        if hit and (hit[0] == stamp or (self.scan.busy and time.monotonic() - hit[1] < 1)):
            return hit[2]
        value = make()
        self.cache[(what, key)] = (stamp, time.monotonic(), value)
        return value

    def files(self):
        files = self.scan.snapshot()
        return files if self.lang is None else [f for f in files if f.lang.name == self.lang]

    # -- rows of each view --

    def lang_rows(self):
        name, col = LANG_SORTS[self.lang_sort]
        rows = self.cached("langs", None, lambda: languages(self.scan.snapshot()))
        return sorted(rows, key=lambda r: r[0].lower() if col == 0 else -r[col])

    def file_rows(self):
        name, attr = FILE_SORTS[self.file_sort]
        files = self.files()
        return sorted(files, key=lambda f: f.path.lower() if attr == "path" else -getattr(f, attr))

    def word_rows(self):
        counts = self.cached("words", self.lang, lambda: self.scan.word_counts(self.lang))
        keywords = self.keywords and not prose(self.lang)
        return self.cached("wordrows", (self.lang, self.stop, keywords, self.min_len), lambda: [
            (w, c) for w, c in counts.most_common() if len(w) >= self.min_len
            and not (self.stop and w in STOPWORDS) and not (keywords and w in KEYWORDS)])

    def metric_rows(self):
        def make():
            rows = []
            for section, items in metrics(self.files(), self.scan.word_counts(self.lang)):
                rows.append((section, None))
                rows += items
                rows.append(("", None))
            return rows
        return self.cached("metrics", self.lang, make)

    # -- drawing --

    def draw(self, h, w):
        sc = self.scan
        if sc.busy:
            state, pair = f"scanning… {len(sc.files):,} files", 3
        else:
            skipped = ", ".join(f"{n:,} {why}" for why, n in sc.skipped.most_common())
            state = f"{plural(len(sc.files), 'file')} in {sc.elapsed:.1f}s" + (f" · skipped {skipped}" if skipped else "")
            pair = 5
        state = fit(state, max(10, w // 2)).rstrip()
        self.put(1, w - cwidth(state) - 1, state, curses.color_pair(pair))
        label = short(sc.root) + ("  (git)" if sc.source == "git" else "")
        self.put(1, 1, fit_left(label, w - 4 - cwidth(state)), curses.A_BOLD, w - 4 - cwidth(state))
        x = 1
        for i, v in enumerate(TEXT_VIEWS, 1):
            text = f" {v.capitalize()} "
            on = v == self.view
            self.put(2, x, text, (curses.color_pair(1) | curses.A_REVERSE | curses.A_BOLD) if on else curses.color_pair(5),
                     len(text))
            x += len(text) + 1
        if self.lang and self.view != "languages":
            self.put(2, x + 1, f"only {self.lang}  (Esc: all)", curses.color_pair(3))
        self.page = h - 5
        getattr(self, "draw_" + self.view)(3, h - 4, w)

    def scrolled(self, view, rows, height):
        n = len(rows)
        self.sel[view] = max(0, min(self.sel[view], n - 1))
        sel, top = self.sel[view], self.top[view]
        if sel < top:
            top = sel
        elif sel >= top + height:
            top = sel - height + 1
        top = max(0, min(top, n - height))
        self.top[view] = top
        if n > height:
            self.app.shown = f"{top + 1}–{min(n, top + height)} of {n:,}"
        return top

    def draw_languages(self, y0, height, w):
        rows = self.lang_rows()
        cols = [("Files", 7, 2), ("Lines", 11, 3), ("Code", 11, 4), ("Comment", 9, 5), ("Blank", 8, 6)]
        size_w = 10 if w >= 80 else 0      # a narrow window drops the size and the bar
        name_w = max(10, min(22, w - 2 - sum(c[1] for c in cols) - size_w - 20))
        bar_w = w - 2 - name_w - sum(c[1] for c in cols) - size_w if size_w else 0
        sort_col = LANG_SORTS[self.lang_sort][1]
        x = 1 + name_w
        self.put(y0, 1, "Language", curses.color_pair(5) | (curses.A_BOLD if sort_col == 0 else 0), name_w)
        for title, cw, col in cols:
            self.put(y0, x, title.rjust(cw), curses.color_pair(5) | (curses.A_BOLD if col == sort_col else 0), cw)
            x += cw
        self.put(y0, x, "Size".rjust(size_w), curses.color_pair(5), size_w)
        total_code = sum(r[4] for r in rows) or 1
        body = height - 2
        top = self.scrolled("languages", rows, body)
        for i, r in enumerate(rows[top:top + body]):
            y = y0 + 1 + i
            chosen = top + i == self.sel["languages"]
            base = curses.A_REVERSE if chosen else 0
            self.put(y, 0, " " * w, base)
            self.put(y, 1, r[0], base | curses.A_BOLD, name_w)
            x = 1 + name_w
            for _, cw, col in cols:
                self.put(y, x, f"{r[col]:,}".rjust(cw), base | (curses.color_pair(5) if col in (5, 6) else 0), cw)
                x += cw
            self.put(y, x, fmt_size(r[7]).rjust(size_w), base | curses.color_pair(5), size_w)
            if bar_w > 3:
                self.put(y, x + 11, hbar(r[4] / total_code, bar_w - 1), base | curses.color_pair(1), bar_w - 1)
        if rows:
            y = y0 + 1 + min(body, len(rows))
            tot = [sum(r[c] for r in rows) for c in range(2, 8)]
            self.put(y, 1, "Total", curses.A_BOLD | curses.color_pair(1), name_w)
            x = 1 + name_w
            for (_, cw, col), v in zip(cols, tot):
                self.put(y, x, f"{v:,}".rjust(cw), curses.A_BOLD, cw)
                x += cw
            self.put(y, x, fmt_size(tot[5]).rjust(size_w), curses.A_BOLD, size_w)
        elif not self.scan.busy:
            self.put(y0 + 2, 2, "no text files here", curses.color_pair(5))

    def draw_files(self, y0, height, w):
        rows = self.file_rows()
        cols = [("Lines", 8, "lines"), ("Code", 8, "code"), ("Comment", 8, "comment"), ("Blank", 7, "blank")]
        lang_w = 12 if self.lang is None and w >= 80 else 0
        path_w = w - 2 - lang_w - sum(c[1] for c in cols) - 9
        sort_attr = FILE_SORTS[self.file_sort][1]
        self.put(y0, 1, "Path", curses.color_pair(5) | (curses.A_BOLD if sort_attr == "path" else 0), path_w)
        x = 1 + path_w
        if lang_w:
            self.put(y0, x + 1, "Language", curses.color_pair(5), lang_w - 1)
            x += lang_w
        for title, cw, attr in cols:
            self.put(y0, x, title.rjust(cw), curses.color_pair(5) | (curses.A_BOLD if attr == sort_attr else 0), cw)
            x += cw
        self.put(y0, x, "Size".rjust(9), curses.color_pair(5) | (curses.A_BOLD if sort_attr == "bytes" else 0), 9)
        body = height - 1
        top = self.scrolled("files", rows, body)
        for i, f in enumerate(rows[top:top + body]):
            y = y0 + 1 + i
            base = curses.A_REVERSE if top + i == self.sel["files"] else 0
            self.put(y, 0, " " * w, base)
            self.put(y, 1, fit_left(f.path, path_w - 1), base, path_w - 1)
            x = 1 + path_w
            if lang_w:
                self.put(y, x + 1, f.lang.name, base | curses.color_pair(5), lang_w - 1)
                x += lang_w
            for _, cw, attr in cols:
                self.put(y, x, f"{getattr(f, attr):,}".rjust(cw), base | (curses.color_pair(5) if attr in ("comment", "blank") else 0), cw)
                x += cw
            self.put(y, x, fmt_size(f.bytes).rjust(9), base | curses.color_pair(5), 9)

    def draw_words(self, y0, height, w):
        rows = self.word_rows()
        counts = self.cached("words", self.lang, lambda: self.scan.word_counts(self.lang))
        total = sum(counts.values())
        keywords = self.keywords and not prose(self.lang)
        hidden = " and ".join(filter(None, ["stop words" if self.stop else "", "keywords" if keywords else ""]))
        info = (f"{total:,} words · {len(counts):,} distinct · shown: {self.min_len}+ letters"
                f"{', without ' + hidden if hidden else ''}")
        self.put(y0, 1, info, curses.color_pair(5))
        body = height - 1
        top = self.scrolled("words", rows, body)
        if not rows:
            if not self.scan.busy:
                self.put(y0 + 2, 2, "no words", curses.color_pair(5))
            return
        peak = rows[0][1]
        word_w = min(24, max(10, max(cwidth(r[0]) for r in rows[top:top + body]) + 1))
        bar_w = w - 1 - 7 - word_w - 10 - 8 - 2
        for i, (word, c) in enumerate(rows[top:top + body]):
            y = y0 + 1 + i
            rank = top + i
            base = curses.A_REVERSE if rank == self.sel["words"] else 0
            self.put(y, 0, " " * w, base)
            self.put(y, 1, f"{rank + 1:>5}", base | curses.color_pair(5), 6)
            self.put(y, 8, word, base | curses.A_BOLD, word_w)
            self.put(y, 8 + word_w, f"{c:,}".rjust(9), base, 9)
            self.put(y, 8 + word_w + 10, f"{c / total:.2%}".rjust(7) if total else "", base | curses.color_pair(5), 7)
            if bar_w > 3:
                self.put(y, 8 + word_w + 19, hbar(c / peak, bar_w), base | curses.color_pair(1), bar_w)

    def draw_metrics(self, y0, height, w):
        rows = self.metric_rows()
        if not rows:
            if not self.scan.busy:
                self.put(y0 + 1, 2, "no text files here", curses.color_pair(5))
            return
        self.sel["metrics"] = max(0, min(self.sel["metrics"], max(0, len(rows) - height)))
        top = self.sel["metrics"]
        if len(rows) > height:
            self.app.shown = f"{top + 1}–{min(len(rows), top + height)} of {len(rows)}"
        label_w = max(cwidth(r[0]) for r in rows if r[1] is not None) + 3
        for i, (label, value) in enumerate(rows[top:top + height]):
            y = y0 + i
            if value is None:
                self.put(y, 1, label, curses.color_pair(1) | curses.A_BOLD)
            else:
                self.put(y, 3, label, curses.color_pair(5), label_w)
                self.put(y, 3 + label_w, value, 0)

    def keys(self):
        return {"languages": ["↑↓ move", "⏎ files", "w words", "m metrics", f"s sort:{LANG_SORTS[self.lang_sort][0]}"],
                "files": ["↑↓ move", f"s sort:{FILE_SORTS[self.file_sort][0]}", "l language", "o Finder", "Esc all"],
                "words": ["↑↓ move", "l language", f"x stop words:{'hidden' if self.stop else 'shown'}",
                          f"c keywords:{'hidden' if self.keywords else 'shown'}", f"+- min {self.min_len}", "/ find",
                          "Esc all"],
                "metrics": ["↑↓ scroll", "l language", "Esc all"]}[self.view] + ["←→ view", "⇥ list"]

    # -- actions --

    def find_word(self):
        text = (self.app.prompt(" find word: ") or "").strip()
        if not text:
            return
        word = text.lower()
        rows = self.word_rows()
        for i, (w, c) in enumerate(rows):
            if w == word:
                self.sel["words"] = i
                self.say(f"“{w}”: {c:,} times, #{i + 1}")
                return
        counts = self.cached("words", self.lang, lambda: self.scan.word_counts(self.lang))
        if counts.get(word):
            self.say(f"“{word}”: {counts[word]:,} times — hidden by the stop-word or length filter")
        else:
            self.say(f"“{word}” doesn't occur", curses.color_pair(4))

    def cycle_lang(self):
        names = [r[0] for r in sorted(self.lang_rows(), key=lambda r: -r[4])]
        order = [None] + names
        self.lang = order[(order.index(self.lang) + 1) % len(order)] if self.lang in order else None
        self.sel.update(files=0, words=0, metrics=0)

    def reveal(self, f):
        path = os.path.join(self.scan.root if os.path.isdir(self.scan.root) else os.path.dirname(self.scan.root), f.path)
        try:
            subprocess.run(["open", "-R", path], check=True, capture_output=True)
            self.say(f"shown in Finder: {f.path}")
        except (OSError, subprocess.CalledProcessError):
            self.say("couldn't open Finder", curses.color_pair(4))

    def handle(self, ch, steps):
        """The Text tab's keys. ←→ change the view, since Tab and the digits change the App's tab."""
        v = self.view
        if ch in steps:
            self.sel[v] = max(0, self.sel[v] + steps[ch])
        elif ch == curses.KEY_RIGHT:
            self.view = TEXT_VIEWS[(TEXT_VIEWS.index(v) + 1) % len(TEXT_VIEWS)]
        elif ch == curses.KEY_LEFT:
            self.view = TEXT_VIEWS[(TEXT_VIEWS.index(v) - 1) % len(TEXT_VIEWS)]
        elif ch == 27:
            self.lang = None
        elif v == "languages":
            rows = self.lang_rows()
            chosen = rows[min(self.sel[v], len(rows) - 1)][0] if rows else None
            if ch in (curses.KEY_ENTER, 10, 13, ord("w"), ord("m")) and chosen:
                self.lang = chosen
                self.view = {ord("w"): "words", ord("m"): "metrics"}.get(ch, "files")
                self.sel.update(files=0, words=0, metrics=0)
            elif ch == ord("s"):
                self.lang_sort = (self.lang_sort + 1) % len(LANG_SORTS)
        elif ch == ord("l"):
            self.cycle_lang()
        elif v == "files":
            if ch == ord("s"):
                self.file_sort = (self.file_sort + 1) % len(FILE_SORTS)
            elif ch in (ord("o"), curses.KEY_ENTER, 10, 13):
                rows = self.file_rows()
                if rows:
                    self.reveal(rows[min(self.sel[v], len(rows) - 1)])
        elif v == "words":
            if ch == ord("x"):
                self.stop = not self.stop
            elif ch == ord("c"):
                self.keywords = not self.keywords
            elif ch in (ord("+"), ord("=")):
                self.min_len = min(15, self.min_len + 1)
            elif ch in (ord("-"), ord("_")):
                self.min_len = max(1, self.min_len - 1)
            elif ch == ord("/"):
                self.find_word()


# -- the window --

class App:
    def __init__(self, stdscr, root, args):
        self.stdscr, self.root, self.args = stdscr, root, args
        self.prefix = root.rstrip("/") + "/"
        self.tab = "list"                  # a key of TABS
        self.min_size = args.min_size
        self.margin = None if args.near is None else round(args.near * 1e6)
        self.scan = Scan(root, self.min_size, args.all, self.margin)   # started by the Duplicates tab
        self.dsel, self.dtop = None, 0     # selected File
        self.keep = KEEP_RULES[0]
        self.search = ""
        self.rn = Renamer(root, args.all)
        self.rsel, self.rtop = 0, 0
        self.ls = Lister(root, args.all)
        self.lpick, self.ltop = None, 0    # the selected entry's raw name: orders change as folders get sizes
        self.sizer = Sizer()
        self.quicklook = None
        self.pins = []                     # Watchers of the pinned folders
        self.watch = WatchView(self)
        self.text = None                   # the Text tab's TextView, once i was pressed
        for path in load_pins():
            if os.path.isdir(path):
                self.pin(path, save=False)
        self.confirm = None               # (question, action) waiting for y
        self.message, self.message_at, self.message_attr = "", 0.0, 0
        self.shown = ""

    def say(self, text, attr=None):
        self.message, self.message_at = text, time.monotonic()
        self.message_attr = curses.color_pair(3) if attr is None else attr

    def warn(self, text):
        self.say(text, curses.color_pair(4))

    def put(self, y, x, text, attr=0, width=None):
        h, w = self.stdscr.getmaxyx()
        width = w - x if width is None else min(width, w - x)
        if width <= 0 or y < 0 or y >= h:
            return
        try:
            self.stdscr.addstr(y, x, fit(text, width), attr)
        except curses.error:
            pass

    def rel(self, path):
        return clean(path[len(self.prefix):] if path.startswith(self.prefix) else path)

    # -- drawing --

    def draw(self, footer=True):
        s = self.stdscr
        s.erase()
        h, w = s.getmaxyx()
        if w < MIN_W or h < MIN_H:
            self.put(0, 0, f"window too small — needs {MIN_W}×{MIN_H}", curses.color_pair(4))
            s.refresh()
            return
        if self.watch.bell and self.watch.total() > self.watch.heard:
            curses.beep()
        self.watch.heard = self.watch.total()
        names = [(key, label) for key, label in TABS]
        if w < 80:                         # narrow: no title, shorter names
            names = [(key, {"Duplicates": "Dupes"}.get(label, label)) for key, label in names]
        x = 0 if w < 80 else 12
        if x:
            self.put(0, 0, " File tool ", curses.color_pair(1) | curses.A_BOLD)
        unseen = self.watch.total() - self.watch.seen
        for i, (key, label) in enumerate(names, 1):
            text = f" {i} {label} " + (f"·{unseen} " if key == "watch" and unseen > 0 else "")
            attr = curses.A_REVERSE | curses.A_BOLD if key == self.tab else curses.color_pair(3 if key == "watch" and unseen > 0 else 5)
            self.put(0, x, text, attr, cwidth(text))
            x += cwidth(text)
        label = {"list": short(self.ls.folder), "watch": plural(len(self.pins), "folder") + " watched",
                 "text": short(self.text.scan.root) if self.text else ""}.get(self.tab, short(self.root))
        if w - x - 2 > 8:
            self.put(0, x + 1, fit_left(label, w - x - 2).rstrip().rjust(w - x - 2), curses.A_BOLD)
        self.shown = ""
        if self.tab == "dupes":
            self.draw_dupes_header(w)
            self.draw_dupes(4, h - 5, w)
        elif self.tab == "rename":
            self.draw_rename_header(w)
            self.draw_rename(4, h - 5, w)
        elif self.tab == "watch":
            self.watch.draw(h, w)
        elif self.tab == "text":
            if self.text:
                self.text.draw(h, w)
            else:
                self.put(2, 2, "No text stats yet.", curses.A_BOLD)
                self.put(3, 2, "i on a file or a folder in the List tab counts its lines of code, words and more "
                         "here; i here does the folder being listed.", curses.color_pair(5))
        else:
            panel = self.panel_width(w)
            self.draw_list_header(w - panel)
            self.draw_list(4, h - 5, w - panel)
            if panel:
                self.draw_pins(w - panel, panel, h)
        if footer:
            self.draw_footer(h - 1, w)
        s.refresh()

    def draw_footer(self, y, w):
        if self.confirm:
            self.put(y, 0, f" {self.confirm[0]}  y/n", curses.color_pair(3) | curses.A_REVERSE | curses.A_BOLD)
            return
        if self.message and time.monotonic() - self.message_at < MESSAGE_SECONDS:
            self.put(y, 0, " " + self.message, self.message_attr)
            return
        if self.tab == "dupes":
            mark = [] if self.scan.margin is not None else [
                f"a mark all (keep {self.keep})" if not self.search else "a mark matches"]
            keys = ["␣ mark", *mark, "t trash", "m match by size", "⇥ rename", "v look", "k keep rule",
                    "⏎ Finder", "o open", "/ find", "M min size", "c copy", "r rescan"]
        elif self.tab == "rename":
            keys = ["f find", "r replace", "n name", "⏎ rename", "u undo", "⇥ watch", "␣ in/out", "c case",
                    "e ext", "x regex", "i ignore case", "s sort", "# start", "/ filter", "0 reset",
                    "v look", "o Finder", "R reread"]
        elif self.tab == "watch":
            keys = self.watch.keys()
        elif self.tab == "text":
            keys = self.text.keys() if self.text else ["i the listed folder", "⇥ list"]
        else:
            keys = ["⏎ go in", "← up", "␣ look", "i text stats", "W watch", "z size", "t trash", "w work here",
                    "s sort", "D its copies", ". hidden", "/ filter", "Z all sizes", "o open", "c copy", "⇥ dupes",
                    "~ home", "R reread"]
        room = w - 2 - (len(self.shown) + 2 if self.shown else 0)
        while len(keys) > 1 and cwidth("  ".join(keys + ["q quit"])) > room:
            keys.pop()                     # the least needed go first in a narrow window
        self.put(y, 0, " " + "  ".join(keys + ["q quit"]), curses.color_pair(5))
        if self.shown:
            self.put(y, w - len(self.shown) - 1, self.shown, curses.color_pair(1))

    def scroll(self, top, index, first, height, count):
        """The new top row: `index` in view, and `first` (its group's header) too if it fits."""
        if first < top:
            top = first
        if index >= top + height:
            top = index - height + 1
        return max(0, min(top, count - height))

    # -- duplicates tab --

    def groups(self):
        groups = self.scan.snapshot()
        if self.search:
            needle = self.search.casefold()
            groups = [g for g in groups if any(needle in self.rel(f.path).casefold() for f in g.files)]
        return groups

    def dupe_rows(self, groups):
        rows = []
        for g in groups:
            rows.append((g, None))
            rows.extend((g, f) for f in g.files)
        return rows

    def draw_dupes_header(self, w):
        sc = self.scan
        if sc.error:
            self.put(1, 1, sc.error, curses.color_pair(4))
        elif sc.phase == "listing":
            self.put(1, 1, f"listing… {plural(sc.files, 'file')} · {fmt_size(sc.bytes)}", curses.color_pair(3))
        elif sc.phase in ("comparing", "hashing"):
            what = "comparing the first 64 kB of" if sc.phase == "comparing" else "reading in full"
            pct = sc.done_bytes / sc.todo_bytes * 100 if sc.todo_bytes else 100
            self.put(1, 1, f"{what} {sc.done_files:,} of {plural(sc.todo_files, 'file')} · "
                     f"{fmt_size(sc.done_bytes)} of {fmt_size(sc.todo_bytes)} ({pct:.0f}%)", curses.color_pair(3))
        else:
            self.put(1, 1, f"{plural(sc.files, 'file')} · {fmt_size(sc.bytes)} scanned in {fmt_seconds(sc.took)}",
                     curses.color_pair(5))
        groups = self.scan.snapshot()
        copies = sum(len(g.files) - 1 for g in groups)
        extra = sum(g.extra() for g in groups)
        marked = [f for g in groups for f in g.files if f.marked]
        if sc.margin is None:
            line = (f"{plural(len(groups), 'set')} of duplicates · {plural(copies, 'extra copy', 'extra copies')}"
                    f" · {fmt_size(extra)} in extra copies")
        else:
            line = (f"{plural(len(groups), 'set')} of files within {fmt_margin(sc.margin)} in size · "
                    f"{plural(sum(len(g.files) for g in groups), 'file')} · contents not compared")
        self.put(2, 1, line, curses.color_pair(1) | curses.A_BOLD)
        notes = []
        if sc.min_size > MIN_SIZE:
            notes.append((f"from {fmt_size(sc.min_size)} up", curses.color_pair(5)))
        if marked:
            notes.append((f"{len(marked):,} marked, {fmt_size(sum(f.size for f in marked))}", curses.color_pair(4) | curses.A_BOLD))
        if self.search:
            notes.append((f"/ {self.search}", curses.color_pair(1)))
        skipped = [plural(sc.cloud, "file") + " only in iCloud" if sc.cloud else "",
                   f"{sc.unreadable:,} unreadable" if sc.unreadable else "",
                   plural(sc.bundles, "package") + " not opened" if sc.bundles else "",
                   plural(sc.volumes, "other volume") if sc.volumes else ""]
        if any(skipped):
            notes.append(("skipped: " + ", ".join(s for s in skipped if s), curses.color_pair(5)))
        x = 1
        for text, attr in notes:
            self.put(3, x, text, attr, len(text))
            x += cwidth(text) + 3

    def draw_dupes(self, y0, height, w):
        groups = self.groups()
        rows = self.dupe_rows(groups)
        if not rows:
            if self.scan.phase == "done" and not self.scan.error:
                self.put(y0 + 1, 2, "nothing matches" if self.search else "no duplicates here", curses.color_pair(5))
            return
        index = self.dupe_index(rows)
        first = index - 1 if index > 0 and rows[index - 1][1] is None else index
        self.dtop = self.scroll(self.dtop, index, first, height, len(rows))
        by_size = self.scan.margin is not None
        date_w = 13 if by_size else 10          # exact bytes there: rounded sizes would all look alike
        for i, (g, f) in enumerate(rows[self.dtop:self.dtop + height]):
            y = y0 + i
            if f is None:
                n_marked = sum(x.marked for x in g.files)
                if by_size:
                    text, _, tail = f"{len(g.files)} × {size_range(g)}".partition(" · ")
                else:
                    text = f"{len(g.files)} × {fmt_size(g.size)}"
                    tail = f"{fmt_size(g.extra())} extra"
                self.put(y, 1, text, curses.color_pair(1) | curses.A_BOLD)
                tail += f" · {n_marked} marked" if n_marked else ""
                self.put(y, 3 + cwidth(text), tail, curses.color_pair(5))
                continue
            chosen = self.dtop + i == index
            base = curses.A_REVERSE if chosen else 0
            self.put(y, 0, " " * w, base)
            self.put(y, 3, "✗" if f.marked else "·", base | (curses.color_pair(4) | curses.A_BOLD if f.marked else curses.color_pair(5)), 1)
            path = self.rel(f.path) + (f"  (+{plural(len(f.links), 'hard link')})" if f.links else "")
            path_w = w - 5 - date_w - 2
            attr = base | (curses.color_pair(4) if f.marked else 0)
            self.put(y, 5, fit_left(path, path_w), attr, path_w)
            when = f"{f.size:,}".rjust(date_w) if by_size else time.strftime("%Y-%m-%d", time.localtime(f.mtime))
            self.put(y, w - date_w - 1, when, base | curses.color_pair(5), date_w)
        if len(rows) > height:
            self.shown = f"{self.dtop + 1}–{min(len(rows), self.dtop + height)} of {len(rows):,}"

    def dupe_index(self, rows):
        for i, (_, f) in enumerate(rows):
            if f is not None and f is self.dsel:
                return i
        return next((i for i, (_, f) in enumerate(rows) if f is not None), 0)

    def dupe_move(self, delta, by_group=False):
        rows = self.dupe_rows(self.groups())
        files = [i for i, (_, f) in enumerate(rows) if f is not None]
        if not files:
            return
        index = self.dupe_index(rows)
        pos = files.index(index) if index in files else 0
        if by_group:
            heads = [i for i, (_, f) in enumerate(rows) if f is None]
            here = max((h for h in heads if h < index), default=0)
            later = [h for h in heads if (h > here if delta > 0 else h < here)]
            if later:
                self.dsel = rows[(min(later) if delta > 0 else max(later)) + 1][1]
            return
        pos = max(0, min(len(files) - 1, pos + delta))
        self.dsel = rows[files[pos]][1]

    def selected_file(self):
        rows = self.dupe_rows(self.groups())
        if not rows:
            return None
        g, f = rows[self.dupe_index(rows)]
        return f

    def group_of(self, f):
        return next((g for g in self.scan.snapshot() if f in g.files), None)

    def toggle_mark(self):
        f = self.selected_file()
        if not f:
            return
        g = self.group_of(f)
        if not f.marked and sum(not x.marked for x in g.files) == 1:
            self.warn("that is the last unmarked copy — one copy of each set always stays")
            return
        f.marked = not f.marked
        self.dupe_move(1)

    def auto_mark(self):
        if self.scan.margin is not None:
            self.warn("a marks only copies with the same contents — here the sizes match, so mark by hand with space")
            return
        groups = self.groups()
        needle = self.search.casefold()
        count = 0
        for g in groups:
            if needle:                     # mark what matches, keeping one copy, if possible one that doesn't
                hits = [f for f in g.files if needle in self.rel(f.path).casefold()]
                misses = [f for f in g.files if f not in hits]
                keep = next((f for f in misses if not f.marked), None) or (misses and misses[0]) or pick(hits, self.keep)
                keep.marked = False
                for f in hits:
                    f.marked = f is not keep
            else:
                keep = pick(g.files, self.keep)
                for f in g.files:
                    f.marked = f is not keep
            count += sum(f.marked for f in g.files)
        what = f"matching “{self.search}”" if needle else f"keeping the {self.keep} of each set"
        self.say(f"{plural(count, 'file')} marked, {what}" + ("" if self.scan.phase == "done" else " — the scan is still going"))

    def unmark_all(self):
        for g in self.scan.snapshot():
            for f in g.files:
                f.marked = False
        self.say("marks cleared")

    def ask_trash(self):
        marked = [f for g in self.scan.snapshot() for f in g.files if f.marked]
        if not marked:
            self.warn("nothing marked — space marks a file, a marks every extra copy")
            return
        links = sum(len(f.links) for f in marked)
        extra = f" and their {plural(links, 'hard link')}" if links else ""
        unsure = "Sizes only, contents not compared! " if self.scan.margin is not None else ""
        self.confirm = (f"{unsure}Move {plural(len(marked), 'marked file')}{extra} ({fmt_size(sum(f.size for f in marked))}) to the Trash?",
                        self.trash_marked)

    def trash_marked(self):
        """Checks every marked file and a kept copy of it against the scan before it goes."""
        paths, going, skipped = [], [], 0
        for g in self.scan.snapshot():
            marked = [f for f in g.files if f.marked]
            if not marked:
                continue
            if not any(not f.marked and unchanged(f) for f in g.files):
                skipped += len(marked)     # the copy that would stay is gone or changed
                continue
            for f in marked:
                if unchanged(f):
                    going.append((g, f))
                    paths += [f.path, *f.links]
                else:
                    skipped += 1
                    f.marked = False
        if not going:
            self.warn("nothing moved: the files changed since the scan — r rescans")
            return
        gone, error = trash(paths)
        freed = moved = 0
        for g, f in going:
            if f.path in gone:
                g.files.remove(f)
                f.marked = False
                moved += 1
                freed += f.size
        text = f"Moved {plural(moved, 'file')} ({fmt_size(freed)}) to the Trash; empty it to free the space"
        if skipped:
            text += f" · {skipped:,} skipped, changed since the scan"
        if error or moved < len(going):
            self.warn(f"{text} · {len(going) - moved:,} not moved: {error or 'still there'}")
        else:
            self.say(text, curses.color_pair(2))
        self.rn.load()

    def rescan(self, text="scanning again"):
        begun = self.scan.begun
        self.scan.stop = True
        self.scan = Scan(self.root, self.min_size, self.args.all, self.margin)
        if begun or self.tab == "dupes":   # one that hadn't started yet still waits for the tab
            self.scan.start()
        self.dsel, self.dtop = None, 0
        self.say(text)

    def ask_margin(self):
        now = "" if self.margin is None else f"{self.margin / 1e6:g}"
        text = self.prompt(" sizes within how many MB of each other (0: the same size; empty: same contents): ", now)
        if text is None:
            return
        text = text.strip().lower().removesuffix("mb").strip()
        if not text:
            self.margin = None
            self.rescan("matching contents again")
            return
        try:
            mb = float(text)
            if not mb >= 0:                # also refuses nan
                raise ValueError
        except ValueError:
            self.warn("a number of MB, like 0.5 or 10")
            return
        self.margin = round(mb * 1e6)
        self.rescan(f"looking for files within {fmt_margin(self.margin)} of each other's size — contents aren't compared")

    def ask_min_size(self):
        now = "" if self.min_size <= MIN_SIZE else fmt_size(self.min_size).replace(" ", "")
        text = self.prompt(" ignore files smaller than (100k, 5M, 1G; empty: none): ", now)
        if text is None:
            return
        try:
            self.min_size = max(MIN_SIZE, parse_size(text)) if text.strip() else MIN_SIZE
        except ValueError:
            self.warn("a size like 100k, 5M or 1G")
            return
        self.rescan(f"scanning again, files from {fmt_size(self.min_size)} up")

    def forget(self, path):
        """Takes `path`, and anything below it, out of the duplicate sets after it went to the Trash."""
        def gone(p):
            return p == path or p.startswith(path.rstrip("/") + "/")
        for g in self.scan.snapshot():
            for f in list(g.files):
                f.links = [p for p in f.links if not gone(p)]
                if gone(f.path):
                    if f.links:
                        f.path = f.links.pop(0)
                    else:
                        g.files.remove(f)
                        f.marked = False

    def move_root(self, folder):
        """Points Duplicates and Rename at `folder`."""
        self.root, self.prefix = folder, folder.rstrip("/") + "/"
        self.rn = Renamer(folder, self.args.all)
        self.rsel = self.rtop = 0
        self.rescan(f"working in {clean(short(folder))} now — looking for duplicates")

    def remap(self, moves):
        """Keeps the duplicates list right after files in the rename folder change names."""
        renamed = {os.path.join(self.root, old): os.path.join(self.root, new) for old, new in moves}
        for g in self.scan.snapshot():
            for f in g.files:
                f.path = renamed.get(f.path, f.path)
                f.links = [renamed.get(p, p) for p in f.links]

    # -- rename tab --

    def draw_rename_header(self, w):
        rn, rule = self.rn, self.rn.rule
        shown, changes, error = rn.plan()
        n_change = sum(1 for c in changes.values() if c.new)
        n_bad = sum(1 for c in changes.values() if c.problem)
        line = f"{plural(len(shown), 'file')}"
        if rn.glob:
            line += f" matching “{rn.glob}” of {len(rn.items):,}"
        if rn.excluded:
            line += f" · {len(rn.excluded & {i.raw for i in shown}):,} left out"
        self.put(1, 1, line, curses.color_pair(5))
        x = 2 + cwidth(line) + 1
        if rn.error or error:
            self.put(1, x, rn.error or error, curses.color_pair(4) | curses.A_BOLD)
        elif n_bad:
            self.put(1, x, f"{n_change:,} to rename · {plural(n_bad, 'conflict')}", curses.color_pair(4) | curses.A_BOLD)
        else:
            self.put(1, x, f"{n_change:,} to rename" if n_change else "nothing changes yet", curses.color_pair(2) | curses.A_BOLD)

        def field(y, x, key, label, value, on=True):
            self.put(y, x, key, curses.color_pair(1) | curses.A_BOLD, len(key))
            self.put(y, x + len(key) + 1, label, curses.color_pair(5), len(label))
            attr = curses.A_BOLD if on else curses.color_pair(5)
            self.put(y, x + len(key) + len(label) + 2, value, attr, cwidth(value))
            return x + len(key) + len(label) + cwidth(value) + 5

        x = field(2, 1, "f", "find", f"“{rule.find}”" if rule.find else "—", bool(rule.find))
        x = field(2, x, "r", "replace", f"“{rule.replace}”" if rule.find else "—", bool(rule.find))
        x = field(2, x, "x", "regex", "on" if rule.regex else "off", rule.regex)
        field(2, x, "i", "ignore case", "on" if rule.nocase else "off", rule.nocase)
        x = field(3, 1, "n", "name", rule.template, rule.template != "{name}")
        x = field(3, x, "c", "case", rule.case, rule.case != "as is")
        x = field(3, x, "e", "ext", rule.ext, rule.ext != "keep")
        x = field(3, x, "s", "sort", rn.sort, True)
        field(3, x, "#", "from", str(rule.start), "{n" in rule.template)

    def draw_rename(self, y0, height, w):
        shown, changes, error = self.rn.plan()
        if not shown:
            self.put(y0 + 1, 2, "nothing matches the filter" if self.rn.glob else "no files in this folder", curses.color_pair(5))
            return
        self.rsel = max(0, min(self.rsel, len(shown) - 1))
        self.rtop = self.scroll(self.rtop, self.rsel, self.rsel, height, len(shown))
        col = (w - 8) // 2
        for i, item in enumerate(shown[self.rtop:self.rtop + height]):
            y = y0 + i
            chosen = self.rtop + i == self.rsel
            base = curses.A_REVERSE if chosen else 0
            out = item.raw in self.rn.excluded
            c = changes.get(item.raw)
            self.put(y, 0, " " * w, base)
            self.put(y, 1, "○" if out else "●", base | curses.color_pair(5 if out else 1), 1)
            self.put(y, 3, clean(item.name), base | (curses.color_pair(5) if out or not (c and c.new) else 0), col)
            if c and c.new:
                bad = c.problem is not None
                self.put(y, 4 + col, "→", base | curses.color_pair(4 if bad else 2), 1)
                text = clean(c.new) + (f"  ✗ {c.problem}" if bad else "")
                self.put(y, 6 + col, text, base | curses.color_pair(4 if bad else 2) | (curses.A_BOLD if bad else 0), w - 7 - col)
            elif out:
                self.put(y, 6 + col, "left out", base | curses.color_pair(5), w - 7 - col)
        if len(shown) > height:
            self.shown = f"{self.rtop + 1}–{min(len(shown), self.rtop + height)} of {len(shown):,}"

    def set_rule(self, **kw):
        self.rn.rule = self.rn.rule._replace(**kw)

    def edit(self, label, field, live=True):
        """A prompt that previews the rule while it is typed; ESC puts the old value back."""
        old = getattr(self.rn.rule, field)
        text = self.prompt(label, old, (lambda t: self.set_rule(**{field: t})) if live else None)
        self.set_rule(**{field: old if text is None else text})

    def ask_rename(self):
        rn = self.rn
        shown, changes, error = rn.plan()
        if rn.error or error:
            self.warn(rn.error or error)
            return
        bad = sum(1 for c in changes.values() if c.problem)
        if bad:
            self.warn(f"{plural(bad, 'conflict')} — change the rule, or leave those files out with space")
            return
        moves = rn.moves()
        if not moves:
            self.warn("no names change — f find, n name, c case or e ext set the rule")
            return
        self.confirm = (f"Rename {plural(len(moves), 'file')}?", lambda: self.rename(moves))

    def rename(self, moves):
        rn = self.rn
        error, stranded = apply_moves(rn.folder, moves)
        if error:
            if stranded:
                self.warn(f"{error} — and these could not be put back: {', '.join(map(clean, stranded))}")
            else:
                self.warn(f"nothing renamed, all put back: {error}")
            rn.load()
            return
        rn.history.append((moves, rn.rule))
        rn.rule = DEFAULT_RULE
        rn.load()
        self.remap(moves)
        self.say(f"Renamed {plural(len(moves), 'file')} — u undoes", curses.color_pair(2))

    def undo(self):
        rn = self.rn
        if not rn.history:
            self.warn("nothing to undo")
            return
        moves, rule = rn.history[-1]
        back = [(new, old) for old, new in moves]
        error, stranded = apply_moves(rn.folder, back)
        rn.load()
        if error:
            extra = f"; stuck under a temporary name: {', '.join(map(clean, stranded))}" if stranded else ""
            self.warn(f"couldn't undo: {error}{extra}")
            return
        rn.history.pop()
        rn.rule = rule                     # the rule comes back too, to adjust and try again
        self.remap(back)
        self.say(f"Undone: {plural(len(moves), 'file')} have their old names back")

    def rename_item(self):
        shown, _, _ = self.rn.plan()
        return shown[self.rsel] if shown and self.rsel < len(shown) else None

    def toggle_item(self):
        item = self.rename_item()
        if item:
            self.rn.excluded ^= {item.raw}
            self.rsel += 1

    def toggle_all(self):
        shown, _, _ = self.rn.plan()
        names = {i.raw for i in shown}
        if names <= self.rn.excluded:
            self.rn.excluded -= names
        else:
            self.rn.excluded |= names

    # -- list tab --

    def measured(self):
        """{raw name: bytes} of the listed folder's folders that have been added up."""
        with self.sizer.lock:
            sizes = dict(self.sizer.sizes)
        base = self.ls.folder.rstrip("/") + "/"
        return {p[len(base):]: row[0] for p, row in sizes.items() if row[2] and p.startswith(base) and "/" not in p[len(base):]}

    def copies(self):
        """{path: Group} for every path in a duplicate set, hard links included."""
        out = {}
        for g in self.scan.snapshot():
            for f in g.files:
                for p in (f.path, *f.links):
                    out[p] = g
        return out

    def draw_list_header(self, w):
        ls = self.ls
        shown = ls.shown(self.measured())
        dirs = [e for e in shown if e.kind == "dir"]
        files = [e for e in shown if e.kind == "file"]
        line = f"{plural(len(dirs), 'folder')} · {plural(len(files), 'file')} · {fmt_size(sum(e.size for e in files))}"
        others = len(shown) - len(dirs) - len(files)
        if others:
            line += f" · {plural(others, 'other')}"
        if ls.glob:
            line += f" matching “{ls.glob}”"
        sizes = self.measured()
        done = [sizes[e.raw] for e in dirs if e.raw in sizes]
        if done:
            line += f" · folders {fmt_size(sum(done))}" + (f" ({len(done)} of {len(dirs)} added up)" if len(done) < len(dirs) else "")
        self.put(1, 1, ls.error or line, curses.color_pair(4) | curses.A_BOLD if ls.error else curses.color_pair(1) | curses.A_BOLD)
        x = 1
        for key, label, value in (("s", "sort", ls.sort), (".", "hidden", "shown" if ls.hidden else "not shown")):
            self.put(2, x, key, curses.color_pair(1) | curses.A_BOLD, len(key))
            self.put(2, x + len(key) + 1, label, curses.color_pair(5), len(label))
            self.put(2, x + len(key) + len(label) + 2, value, curses.A_BOLD, cwidth(value))
            x += len(key) + len(label) + cwidth(value) + 5
        hidden = len(ls.entries) - len(ls.visible())
        if hidden and not ls.hidden:
            text = f"({hidden:,} hidden)"
            self.put(2, x, text, curses.color_pair(5), len(text))
            x += len(text) + 3
        if ls.folder != self.root:
            self.put(2, x, f"other tabs: {clean(short(self.root))} — w moves them here", curses.color_pair(5))
        cols = self.list_columns(w)
        if cols[0]:
            self.put(3, 1, "mode", curses.color_pair(5), 10)
        self.put(3, cols[1], "size".rjust(8), curses.color_pair(5), 8)
        self.put(3, cols[2], "modified", curses.color_pair(5), 12)
        self.put(3, cols[3], "name", curses.color_pair(5))

    def list_columns(self, w):
        """Where mode, size, date and name start; the mode goes in a narrow window."""
        x = 12 if w >= 72 else 0
        return (x, 1 + x, 11 + x, 25 + x)

    def draw_list(self, y0, height, w):
        shown = self.ls.shown(self.measured())
        if not shown:
            if not self.ls.error:
                self.put(y0 + 1, 2, "nothing matches the filter" if self.ls.glob else "an empty folder", curses.color_pair(5))
            return
        sel = self.list_index(shown)
        self.ltop = self.scroll(self.ltop, sel, sel, height, len(shown))
        cols, now = self.list_columns(w), time.time()
        copies = self.copies()
        pinned = {wt.root for wt in self.pins}
        with self.sizer.lock:
            sizes = {p: list(row) for p, row in self.sizer.sizes.items()}
        for i, e in enumerate(shown[self.ltop:self.ltop + height]):
            y = y0 + i
            path = os.path.join(self.ls.folder, e.raw)
            base = curses.A_REVERSE if self.ltop + i == sel else 0
            self.put(y, 0, " " * w, base)
            if cols[0]:
                self.put(y, 1, stat.filemode(e.mode) if e.mode else "?", base | curses.color_pair(5), 10)
            size, size_attr = fmt_size(e.size), 0
            if e.kind == "dir":
                row = sizes.get(path)
                if row is None:
                    size, size_attr = "—", curses.color_pair(5)
                elif row[2]:
                    size = fmt_size(row[0])
                else:
                    size, size_attr = f"…{fmt_size(row[0])}", curses.color_pair(3)
            self.put(y, cols[1], size.rjust(8), base | size_attr, 8)
            self.put(y, cols[2], fmt_when(e.mtime, now) if e.mtime else "", base | curses.color_pair(5), 12)
            if e.kind == "dir":
                attr = curses.color_pair(1) | curses.A_BOLD
            elif e.kind == "link":
                attr = curses.color_pair(1)
            elif e.kind == "other":
                attr = curses.color_pair(3)
            elif e.cloud or e.name.startswith("."):
                attr = curses.color_pair(5)
            elif e.mode & 0o111:
                attr = curses.color_pair(2)
            else:
                attr = 0
            name = list_name(e)
            self.put(y, cols[3], name, base | attr, w - cols[3] - 1)
            tag = "  ☁ only in iCloud" if e.cloud else ""
            if e.kind in ("dir", "link") and (path in pinned or (e.kind == "link" and os.path.realpath(path) in pinned)):
                tag += "  ◉ watched"
            g = copies.get(path)
            if g and e.kind == "file":
                n = len(g.files) - 1
                tag += (f"  ≈ {n} of a similar size" if self.scan.margin is not None
                        else f"  ⧉ {plural(n, 'other copy', 'other copies')}")
            if tag:
                x = cols[3] + cwidth(name)
                if x + 4 < w - 1:
                    self.put(y, x, tag, base | curses.color_pair(3 if g else 1 if "◉" in tag else 5), w - x - 1)
        if len(shown) > height:
            self.shown = f"{self.ltop + 1}–{min(len(shown), self.ltop + height)} of {len(shown):,}"

    def list_index(self, shown):
        names = [e.raw for e in shown]
        return names.index(self.lpick) if self.lpick in names else 0

    def list_item(self):
        shown = self.ls.shown(self.measured())
        return shown[self.list_index(shown)] if shown else None

    def list_move(self, delta):
        shown = self.ls.shown(self.measured())
        if shown:
            self.lpick = shown[max(0, min(len(shown) - 1, self.list_index(shown) + delta))].raw

    def list_cd(self, folder, select=None):
        error = self.ls.cd(folder)
        if error:
            self.warn(f"can't open {clean(short(folder))}: {error}")
            return
        self.ltop, self.lpick = 0, select

    def list_reload(self):
        self.ls.load()

    def ask_trash_entry(self, e, path):
        if path == self.root or self.root.startswith(path.rstrip("/") + "/"):
            self.warn("the other tabs work in there — w somewhere else first")
            return
        what = clean(e.name)
        if e.kind == "dir":
            row = self.sizer.sizes.get(path)
            what += "/ and everything in it" + (f" ({fmt_size(row[0])})" if row and row[2] else "")
        elif e.kind == "file":
            what += f" ({fmt_size(e.size)})"
        self.confirm = (f"Move {what} to the Trash?", lambda: self.trash_entry(e, path))

    def trash_entry(self, e, path):
        gone, error = trash([path])
        if path not in gone:
            self.warn(f"not moved: {error or 'still there'}")
            return
        shown = self.ls.shown(self.measured())
        i = self.list_index(shown)
        rest = shown[:i] + shown[i + 1:]
        self.lpick = rest[min(i, len(rest) - 1)].raw if rest else None   # the next one, as Finder does
        self.forget(path)
        self.sizer.forget(path)
        self.ls.load()
        self.rn.load()
        self.say(f"Moved {clean(e.name)} to the Trash", curses.color_pair(2))

    def ask_work_here(self):
        folder = self.ls.folder
        if folder == self.root:
            self.say("the other tabs already work in this folder")
            return
        lose = []
        if any(f.marked for g in self.scan.snapshot() for f in g.files):
            lose.append("the marks")
        if self.rn.history:
            lose.append("rename undo")
        if lose:
            self.confirm = (f"Work in {clean(short(folder))}? It rescans, and {' and '.join(lose)} go.",
                            lambda: self.move_root(folder))
        else:
            self.move_root(folder)

    def show_copies(self, path):
        for g in self.scan.snapshot():
            for f in g.files:
                if path == f.path or path in f.links:
                    self.dsel, self.search = f, ""
                    self.switch("dupes")
                    return
        if not self.scan.begun:
            self.warn("the duplicate scan hasn't run yet — 2 starts it, then D finds the copies")
            return
        busy = "" if self.scan.phase == "done" else " (yet — the scan is still going)"
        self.warn(f"not in a duplicate set{busy}" if path.startswith(self.prefix) or path == self.root
                  else "outside the folder the scan covers — w works here")

    def handle_list(self, ch, steps):
        ls = self.ls
        e = self.list_item()
        path = os.path.join(ls.folder, e.raw) if e else None
        if ch in steps:
            self.list_move(steps[ch])
        elif ch in (curses.KEY_ENTER, 10, 13, curses.KEY_RIGHT, ord("l")) and e:
            if os.path.isdir(path):        # a link to a folder is gone into, like cd does
                self.list_cd(path)
            elif ch in (curses.KEY_ENTER, 10, 13):
                self.reveal(path)
        elif ch in (curses.KEY_LEFT, ord("h"), curses.KEY_BACKSPACE, 127, 8):
            parent = os.path.dirname(ls.folder)
            if parent != ls.folder:
                self.list_cd(parent, os.path.basename(ls.folder))
        elif ch == ord("~"):
            self.list_cd(os.path.expanduser("~"))
        elif ch in (ord(" "), ord("v")) and e:
            self.quick_look(path)
        elif ch == ord("z") and e:
            if e.kind == "dir":
                self.sizer.add([path])
            else:
                self.warn("z adds up a folder — Z does every folder here")
        elif ch == ord("Z"):
            dirs = [os.path.join(ls.folder, x.raw) for x in ls.shown() if x.kind == "dir"]
            self.sizer.add(dirs)
            self.say(f"adding up {plural(len(dirs), 'folder')}" if dirs else "no folders here")
        elif ch in (ord("t"), ord("d"), curses.KEY_DC) and e:
            self.ask_trash_entry(e, path)
        elif ch == ord("w"):
            self.ask_work_here()
        elif ch == ord("W"):
            self.toggle_pin(os.path.realpath(path if e and os.path.isdir(path) else ls.folder))
        elif ch == ord("i"):
            self.text_stats(path if e else ls.folder)
        elif ch == ord("D") and e:
            self.show_copies(path)
        elif ch == ord("s"):
            ls.sort = LIST_SORTS[(LIST_SORTS.index(ls.sort) + 1) % len(LIST_SORTS)]
        elif ch == ord("."):
            ls.hidden = not ls.hidden
            self.say("hidden files shown" if ls.hidden else "hidden files not shown")
        elif ch == ord("/"):
            text = self.prompt(" only names matching (*.pdf, or any part of the name): ", ls.glob)
            if text is not None:
                ls.glob, self.lpick = text.strip(), None
        elif ch == 27 and ls.glob:
            ls.glob = ""
        elif ch == ord("o") and e:
            self.reveal(path, "open")
        elif ch == ord("c") and e:
            self.copy(path)
        elif ch == ord("R"):
            self.list_reload()
            self.say("folder read again")


    # -- pinned folders --

    def panel_width(self, w):
        return min(48, max(34, w // 3)) if self.pins and w >= PANEL_MIN_W else 0

    def draw_pins(self, x0, pw, h):
        """The pinned folders beside the list: each its state, an activity strip and its newest changes."""
        dim = curses.color_pair(5)
        for y in range(1, h - 1):
            self.put(y, x0, "│", dim, 1)
            self.put(y, x0 + 1, " " * (pw - 1), 0, pw - 1)
        x, width = x0 + 2, pw - 3
        each = max(4, (h - 2) // len(self.pins))
        now, y = time.time(), 1
        self.watch.seen = self.watch.total()      # what's on screen here counts as seen
        for n, wt in enumerate(self.pins):
            if y + 3 > h - 1:
                self.put(h - 2, x, f"+{len(self.pins) - n} more — 4 Watch shows them", dim, width)
                break
            bottom = min(h - 1, y + each)
            mark, pair = wt.state()
            count = plural(wt.total, "change") if wt.total else ""
            self.put(y, x, mark, curses.color_pair(pair) | curses.A_BOLD, 1)
            self.put(y, x + 2, clean(wt.name), curses.color_pair(1) | curses.A_BOLD, width - 3 - len(count))
            self.put(y, x + width - len(count), count, dim, len(count))
            events = wt.log()
            self.put(y + 1, x, spark(activity(events, width, now)), curses.color_pair(1), width)
            yy = y + 2
            if wt.error:
                self.put(yy, x, wt.error, curses.color_pair(4), width)
            elif wt.scanned_at is None:
                self.put(yy, x, "first scan…", curses.color_pair(3), width)
            elif not events:
                self.put(yy, x, "no changes yet", dim, width)
            for ev in reversed(events):
                if yy >= bottom - 1 or wt.error:     # a blank line between folders
                    break
                mark, pair = CHANGES[ev.kind]
                size = amount(ev)
                name_w = width - 8 - (len(size) + 1 if size else 0)
                self.put(yy, x, time.strftime("%H:%M", time.localtime(ev.when)), dim, 5)
                self.put(yy, x + 6, mark, curses.color_pair(pair) | curses.A_BOLD, 1)
                self.put(yy, x + 8, fit_left(describe(ev), name_w), curses.A_BOLD if ev.is_dir else 0, name_w)
                if size:
                    self.put(yy, x + width - len(size), size, curses.color_pair(pair), len(size))
                yy += 1
            y = bottom

    def pin(self, path, save=True):
        wt = Watcher(path, None, self.args.all, self.watch.interval)
        wt.start()
        self.pins.append(wt)
        if save:
            self.save_pins()

    def toggle_pin(self, path):
        """W: watch a folder, or stop watching it."""
        for wt in self.pins:
            if wt.root == path:
                wt.stop()
                self.pins.remove(wt)
                if self.watch.focus is wt:
                    self.watch.focus, self.watch.sel = None, None
                self.save_pins()
                self.say(f"stopped watching {clean(short(path))}")
                return
        if len(self.pins) >= MAX_PINS:
            self.warn(f"{MAX_PINS} folders are watched already — W on one of them stops it")
            return
        self.pin(path)
        self.say(f"watching {clean(short(path))}" + ("" if self.panel_width(self.stdscr.getmaxyx()[1])
                                                    else " — 4 Watch shows its changes"), curses.color_pair(2))

    def save_pins(self):
        error = save_pins([wt.root for wt in self.pins])
        if error:
            self.warn(error)

    # -- the Text tab --

    def text_stats(self, path):
        """i: the Text tab, counting `path` (a file or a folder). The same path again keeps its scan."""
        path = os.path.realpath(path)
        if not (self.text and self.text.scan.root == path):
            if self.text:
                self.text.scan.stop = True
            self.text = TextView(self, TextScan(path))
        self.tab = "text"

    # -- input --

    def prompt(self, label, initial="", live=None):
        curses.curs_set(1)
        buf = list(initial)
        try:
            while True:
                if live:
                    live("".join(buf))
                self.draw(footer=False)
                h, w = self.stdscr.getmaxyx()
                text = label + "".join(buf)
                self.put(h - 1, 0, text, curses.color_pair(1) | curses.A_REVERSE)
                self.stdscr.move(h - 1, max(0, min(cwidth(text), w - 2)))
                self.stdscr.refresh()
                try:
                    key = self.stdscr.get_wch()
                except curses.error:
                    continue               # the tick: redraw, the scan may have moved on
                if isinstance(key, str):
                    if key in ("\n", "\r"):
                        return "".join(buf)
                    if key == "\x1b":
                        return None
                    if key in ("\x7f", "\b"):
                        if buf:
                            buf.pop()
                    elif key == "\x15":
                        buf = []
                    elif key.isprintable():
                        buf.append(key)
                elif key in (curses.KEY_BACKSPACE, curses.KEY_DC):
                    if buf:
                        buf.pop()
                elif key == curses.KEY_ENTER:
                    return "".join(buf)
        finally:
            curses.curs_set(0)

    def reveal(self, path, how="reveal"):
        cmd = ["open", "-R", path] if how == "reveal" else ["open", path]
        try:
            subprocess.run(cmd, check=True, capture_output=True)
            self.say(("shown in Finder: " if how == "reveal" else "opened ") + self.rel(path))
        except (OSError, subprocess.CalledProcessError):
            self.warn(f"couldn't open {self.rel(path)}")

    def quick_look(self, path):
        """Finder's space bar: a Quick Look window, one at a time. qlmanage runs until it is
        closed, so it isn't waited for; the next one replaces it."""
        self.close_look()
        try:
            self.quicklook = subprocess.Popen(["qlmanage", "-p", path], stdin=subprocess.DEVNULL,
                                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.say(f"Quick Look: {clean(os.path.basename(path))} — click back here for the keys")
        except OSError:
            self.warn("couldn't start Quick Look — qlmanage not found")

    def close_look(self):
        if self.quicklook and self.quicklook.poll() is None:
            self.quicklook.terminate()
        self.quicklook = None

    def close(self):
        self.scan.stop = self.sizer.stop = True
        for wt in self.pins:
            wt.stop()
        if self.text:
            self.text.scan.stop = True
        self.close_look()

    def copy(self, path):
        try:
            subprocess.run(["pbcopy"], input=path.encode(), check=True)
            self.say(f"copied {clean(path)}")
        except (OSError, subprocess.CalledProcessError):
            self.warn("couldn't copy — pbcopy not found")

    def handle(self, ch):
        if self.confirm:
            action = self.confirm[1]
            self.confirm = None
            if ch in (ord("y"), ord("Y")):
                action()
            else:
                self.say("cancelled")
            return True
        if ch in (ord("q"), ord("Q")):
            return False
        keys = [k for k, _ in TABS]
        if ch in (9, curses.KEY_BTAB) or ord("1") <= ch < ord("1") + len(keys):
            i = keys.index(self.tab)
            self.switch(keys[(i + (1 if ch == 9 else -1)) % len(keys)] if ch in (9, curses.KEY_BTAB)
                        else keys[ch - ord("1")])
            return True
        page = max(1, self.stdscr.getmaxyx()[0] - 6)
        steps = {curses.KEY_UP: -1, curses.KEY_DOWN: 1, ord("j"): 1,
                 curses.KEY_PPAGE: -page, curses.KEY_NPAGE: page,
                 curses.KEY_HOME: -10**9, ord("g"): -10**9, curses.KEY_END: 10**9, ord("G"): 10**9}
        if self.tab == "dupes":
            self.handle_dupes(ch, steps)   # k is the keep rule there
        elif self.tab == "rename":
            self.handle_rename(ch, steps | {ord("k"): -1})
        elif self.tab == "watch":
            self.watch.handle(ch, steps | {ord("k"): -1})
        elif self.tab == "text":
            if ch == ord("i"):
                self.text_stats(self.ls.folder)
            elif self.text:
                self.text.handle(ch, steps | {ord("k"): -1})
        else:
            self.handle_list(ch, steps | {ord("k"): -1})
        return True

    def switch(self, tab):
        self.tab = tab
        if tab == "dupes" and not self.scan.begun:
            self.scan.start()
        elif tab == "rename":              # files may have come and gone meanwhile
            self.rn.load()
        elif tab == "list":
            self.list_reload()

    def handle_dupes(self, ch, steps):
        f = self.selected_file()
        if ch in steps:
            self.dupe_move(steps[ch])
        elif ch in (curses.KEY_RIGHT, ord("l"), ord("]")):
            self.dupe_move(1, by_group=True)
        elif ch in (curses.KEY_LEFT, ord("h"), ord("[")):
            self.dupe_move(-1, by_group=True)
        elif ch == ord(" "):
            self.toggle_mark()
        elif ch == ord("a"):
            self.auto_mark()
        elif ch in (ord("u"), ord("A")):
            self.unmark_all()
        elif ch == ord("k"):
            self.keep = KEEP_RULES[(KEEP_RULES.index(self.keep) + 1) % len(KEEP_RULES)]
            self.say(f"a now keeps the {self.keep} copy of each set")
        elif ch in (ord("t"), ord("d"), curses.KEY_DC):
            self.ask_trash()
        elif ch in (curses.KEY_ENTER, 10, 13) and f:
            self.reveal(f.path)
        elif ch == ord("o") and f:
            self.reveal(f.path, "open")
        elif ch == ord("c") and f:
            self.copy(f.path)
        elif ch == ord("v") and f:
            self.quick_look(f.path)
        elif ch == ord("m"):
            self.ask_margin()
        elif ch == ord("M"):
            self.ask_min_size()
        elif ch == ord("/"):
            text = self.prompt(" find in paths: ", self.search)
            if text is not None:
                self.search, self.dtop = text.strip(), 0
        elif ch == 27 and self.search:
            self.search, self.dtop = "", 0
        elif ch == ord("r"):
            self.rescan()

    def handle_rename(self, ch, steps):
        rn = self.rn
        if ch in steps:
            self.rsel = max(0, self.rsel + steps[ch])
        elif ch == ord(" "):
            self.toggle_item()
        elif ch == ord("a"):
            self.toggle_all()
        elif ch == ord("f"):
            self.edit(" find: ", "find")
        elif ch == ord("r"):
            if not rn.rule.find:
                self.warn("set f find first — replace swaps what find matches")
            else:
                hint = " replace (\\1 for a group): " if rn.rule.regex else " replace with: "
                self.edit(hint, "replace")
        elif ch == ord("n"):
            self.edit(" name — {name} {n} {n:3} {date} {folder}: ", "template")
        elif ch == ord("x"):
            self.set_rule(regex=not rn.rule.regex)
        elif ch == ord("i"):
            self.set_rule(nocase=not rn.rule.nocase)
        elif ch == ord("c"):
            self.set_rule(case=CASES[(CASES.index(rn.rule.case) + 1) % len(CASES)])
        elif ch == ord("e"):
            i = EXT_RULES.index(rn.rule.ext) if rn.rule.ext in EXT_RULES else -1
            self.set_rule(ext=EXT_RULES[(i + 1) % len(EXT_RULES)])
        elif ch == ord("E"):
            text = self.prompt(" new extension for every file (empty: keep): ",
                               rn.rule.ext.lstrip(".") if rn.rule.ext not in EXT_RULES else "")
            if text is not None:
                text = text.strip().lstrip(".")
                self.set_rule(ext="." + text if text else "keep")
        elif ch == ord("s"):
            rn.sort = SORTS[(SORTS.index(rn.sort) + 1) % len(SORTS)]
        elif ch == ord("#"):
            text = self.prompt(" number from: ", str(rn.rule.start))
            if text is not None:
                if text.strip().isdigit():
                    self.set_rule(start=int(text))
                else:
                    self.warn("a whole number, like 1")
        elif ch == ord("/"):
            text = self.prompt(" only files matching (*.jpg, or any part of the name): ", rn.glob)
            if text is not None:
                rn.glob, self.rsel = text.strip(), 0
        elif ch == 27 and rn.glob:
            rn.glob = ""
        elif ch in (curses.KEY_ENTER, 10, 13):
            self.ask_rename()
        elif ch == ord("u"):
            self.undo()
        elif ch == ord("0"):
            rn.rule = DEFAULT_RULE
            self.say("rule reset")
        elif ch == ord("R"):
            rn.load()
            self.say("folder read again")
        elif ch in (ord("o"), ord("v")):
            item = self.rename_item()
            if item and ch == ord("o"):
                self.reveal(os.path.join(rn.folder, item.raw))
            elif item:
                self.quick_look(os.path.join(rn.folder, item.raw))


def run(stdscr, root, args):
    curses.curs_set(0)
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_CYAN, -1)     # title, set headers, keys
    curses.init_pair(2, curses.COLOR_GREEN, -1)    # new names, done
    curses.init_pair(3, curses.COLOR_YELLOW, -1)   # progress, messages
    curses.init_pair(4, curses.COLOR_RED, -1)      # marked, conflicts, errors
    curses.init_pair(5, 8 if curses.COLORS > 8 else curses.COLOR_WHITE, -1)   # dim
    curses.init_pair(6, curses.COLOR_BLUE, -1)     # renamed, in the watch log
    stdscr.keypad(True)
    stdscr.timeout(TICK_MS)
    app = App(stdscr, root, args)
    if args.rename:
        app.switch("rename")
    elif args.duplicates or args.near is not None:
        app.switch("dupes")
    try:
        while True:
            app.draw()
            ch = stdscr.getch()
            if ch != -1 and not app.handle(ch):
                return
    finally:
        app.close()


def margin_mb(text):
    try:
        mb = float(text.lower().removesuffix("mb"))
    except ValueError:
        mb = -1
    if not mb >= 0:
        raise argparse.ArgumentTypeError(f"a number of MB, like 0.5 or 10: {text!r}")
    return mb


def print_dupes(root, args):
    """The duplicate sets as plain lines, biggest waste first; pipeable. With --near, the sets of
    files whose sizes are close, each with its sizes."""
    margin = None if args.near is None else round(args.near * 1e6)
    scan = Scan(root, args.min_size, args.all, margin)
    scan.run()
    if scan.error:
        print(f"error: {scan.error}", file=sys.stderr)
        return 1
    groups = scan.snapshot()
    for g in groups:
        if margin is None:
            print(f"{len(g.files)} × {fmt_size(g.size)}  ({fmt_size(g.extra())} extra)")
        else:
            print(f"{len(g.files)} × {size_range(g).replace(' · ', '  (')})")
        for f in g.files:
            links = f"  (+{plural(len(f.links), 'hard link')}: {', '.join(f.links)})" if f.links else ""
            size = "" if margin is None else f"{f.size:>15,}  "
            print(f"  {size}{f.path}{links}")
    sys.stdout.flush()                     # the summary comes after the sets, even through a pipe
    skipped = []
    if scan.cloud:
        skipped.append(f"{plural(scan.cloud, 'file')} only in iCloud")
    if scan.unreadable:
        skipped.append(f"{scan.unreadable:,} unreadable")
    if scan.bundles:
        skipped.append(f"{plural(scan.bundles, 'package')} not opened")
    if scan.volumes:
        skipped.append(plural(scan.volumes, "other volume"))
    found = (f"{plural(len(groups), 'set')} of duplicates, {fmt_size(sum(g.extra() for g in groups))} in extra copies"
             if margin is None else
             f"{plural(len(groups), 'set')} of files within {fmt_margin(margin)} in size, contents not compared")
    print(f"{plural(scan.files, 'file')} in {fmt_seconds(scan.took)}: {found}"
          + (f"; skipped {', '.join(skipped)}" if skipped else ""), file=sys.stderr)
    return 0


def print_list(root, args):
    """The folder as ls -l would show it, folders first; pipeable."""
    ls = Lister(root, args.all)
    if ls.error:
        print(f"error: {ls.error}", file=sys.stderr)
        return 1
    now = time.time()
    for e in ls.shown():
        size = "-" if e.kind == "dir" else fmt_size(e.size)
        mode = stat.filemode(e.mode) if e.mode else "?" * 10
        when = fmt_when(e.mtime, now) if e.mtime else ""
        print(f"{mode}  {size:>8}  {when:<12}  {list_name(e)}")
    return 0


def load_pins():
    try:
        with open(PINS_FILE, encoding="utf-8") as fh:
            paths = json.load(fh)
        return [p for p in paths if isinstance(p, str)][:MAX_PINS]
    except (OSError, ValueError):
        return []


def save_pins(paths):
    try:
        os.makedirs(os.path.dirname(PINS_FILE), exist_ok=True)
        with open(PINS_FILE + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(paths, fh, indent=1)
        os.replace(PINS_FILE + ".tmp", PINS_FILE)
    except OSError as e:
        return f"couldn't keep the watched folders: {e.strerror or e}"
    return None


def print_changes(watcher):
    """Streams the changes as lines until Ctrl-C, like a headless log."""
    tty = sys.stdout.isatty()
    colors = {"created": "\033[32m", "deleted": "\033[31m", "modified": "\033[33m", "renamed": "\033[34m"}
    dim, reset = ("\033[2m", "\033[0m") if tty else ("", "")
    watcher.poll()
    if watcher.error:
        print(f"error: {watcher.error}", file=sys.stderr)
        if watcher.stopped:
            return 1
    else:
        print(f"{dim}watching {watcher.root}: {plural(watcher.files, 'file')}, {plural(watcher.dirs, 'folder')}, "
              f"every {fmt_interval(watcher.interval)} — Ctrl-C stops{reset}", file=sys.stderr)
    try:
        while True:
            time.sleep(watcher.interval)
            error = watcher.error
            for ev in watcher.poll():
                mark = CHANGES[ev.kind][0]
                color = colors[ev.kind] if tty else ""
                size = amount(ev)
                print(f"{dim}{time.strftime('%H:%M:%S', time.localtime(ev.when))}{reset}  "
                      f"{color}{mark}{reset} {describe(ev)}" + (f"  {dim}{size}{reset}" if size else ""),
                      flush=True)
            if watcher.error and watcher.error != error:
                print(f"error: {watcher.error}", file=sys.stderr)
            if watcher.stopped:
                return 1
    except KeyboardInterrupt:
        pass
    return 0


def print_text(scan, top, lang):
    tty = sys.stdout.isatty()
    bold, dim, cyan, reset = ("\033[1m", "\033[2m", "\033[36m", "\033[0m") if tty else ("", "", "", "")
    while scan.busy:
        time.sleep(0.05)
    files = scan.files if lang is None else [f for f in scan.files if f.lang.name == lang]
    rows = sorted(languages(files), key=lambda r: -r[4])
    skipped = ", ".join(f"{n} {why}" for why, n in scan.skipped.most_common())
    print(f"{dim}{short(scan.root)} · {plural(len(scan.files), 'file')} ({scan.source}) in {scan.elapsed:.2f}s"
          + (f" · skipped {skipped}" if skipped else "") + reset)
    print(f"\n{bold}{'Language':<18}{'Files':>7}{'Lines':>11}{'Code':>11}{'Comment':>10}{'Blank':>9}{'Size':>10}{reset}")
    for r in rows:
        print(f"{r[0]:<18}{r[2]:>7,}{r[3]:>11,}{r[4]:>11,}{r[5]:>10,}{r[6]:>9,}{fmt_size(r[7]):>10}")
    tot = [sum(r[c] for r in rows) for c in range(2, 8)]
    print(f"{bold}{'Total':<18}{tot[0]:>7,}{tot[1]:>11,}{tot[2]:>11,}{tot[3]:>10,}{tot[4]:>9,}{fmt_size(tot[5]):>10}{reset}")
    counts = scan.word_counts(lang)
    keywords = KEYWORDS if not prose(lang) else set()
    words = [(w, c) for w, c in counts.most_common()
             if len(w) >= 3 and w not in STOPWORDS and w not in keywords][:top]
    if words:
        print(f"\n{bold}Top words{reset} {dim}(3+ letters, without stop words{' and keywords' if keywords else ''}){reset}")
        width = max(len(w) for w, _ in words)
        for w, c in words:
            print(f"  {w:<{width}}  {c:>8,}")
    for section, items in metrics(files, counts):
        print(f"\n{cyan}{bold}{section}{reset}")
        label_w = max(len(k) for k, _ in items)
        for k, v in items:
            print(f"  {dim}{k:<{label_w}}{reset}  {v}")
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="List a folder ls -l style, find duplicate files under it, rename its files in bulk, watch "
                    "folders for changes, and count the lines of code and words of text files.",
        epilog="Hidden files, ~/Library, node_modules, __pycache__ and the insides of packages such as "
               ".app and .photoslibrary are skipped unless --all. The scan never leaves the folder's volume.")
    parser.add_argument("path", nargs="?", default=".",
                        help="folder to work in (default: the current one); with --text it may be a file")
    parser.add_argument("-m", "--min-size", type=parse_size, default=MIN_SIZE, metavar="SIZE",
                        help="ignore files smaller than this, like 100k or 5M (default: 1 byte, so not empty files)")
    parser.add_argument("-n", "--near", type=margin_mb, metavar="MB",
                        help="match files whose sizes are within this many MB of each other instead of the "
                             "same contents (0: exactly the same size); contents aren't compared")
    parser.add_argument("-a", "--all", action="store_true",
                        help="include hidden files, ~/Library, caches and package contents")
    start = parser.add_mutually_exclusive_group()
    start.add_argument("-l", "--list", action="store_true", help="start on the List tab (the default)")
    start.add_argument("-d", "--duplicates", action="store_true",
                       help="start on the Duplicates tab, scanning at once (so does --near)")
    start.add_argument("-r", "--rename", action="store_true", help="start on the Rename tab")
    out = parser.add_mutually_exclusive_group()
    out.add_argument("--dupes", action="store_true", help="print the duplicates instead of opening the window")
    out.add_argument("--ls", action="store_true", help="print the folder's listing instead of opening the window")
    out.add_argument("--watch", action="store_true",
                     help="print the changes below the folder as they happen, until Ctrl-C")
    out.add_argument("--text", action="store_true",
                     help="print the text stats of the folder or file: languages, top words, metrics")
    watch = parser.add_argument_group("with --watch")
    watch.add_argument("-i", "--interval", type=float, default=WATCH_SECONDS, metavar="SECONDS",
                       help=f"seconds between scans (default {WATCH_SECONDS:g}; in the window, + and -)")
    watch.add_argument("--depth", type=int, metavar="N",
                       help="only look N folders deep (0: the folder's own entries); default unlimited")
    text = parser.add_argument_group("with --text")
    text.add_argument("--top", type=int, default=20, metavar="N", help="how many words to print (default 20)")
    text.add_argument("--lang", metavar="NAME", help="only this language, e.g. Python")
    text.add_argument("--no-git", action="store_true", help="walk the folder even in a git repository")
    args = parser.parse_args()
    root = os.path.realpath(os.path.expanduser(args.path))
    if args.text:
        if not os.path.exists(root):
            parser.error(f"no such file or folder: {args.path}")
        lang = args.lang
        if lang and lang not in LANGS:
            match = [n for n in LANGS if n.lower() == lang.lower()]
            if not match:
                parser.error(f"unknown language {lang!r}; one of: {', '.join(LANGS)}")
            lang = match[0]
        raise SystemExit(print_text(TextScan(root, use_git=not args.no_git), args.top, lang))
    if not os.path.isdir(root):
        parser.error(f"not a folder: {args.path}")
    if args.watch:
        if args.interval <= 0:
            parser.error("--interval must be more than 0")
        if args.depth is not None and args.depth < 0:
            parser.error("--depth can't be negative")
        raise SystemExit(print_changes(Watcher(root, args.depth, args.all, args.interval)))
    if args.dupes:
        raise SystemExit(print_dupes(root, args))
    if args.ls:
        raise SystemExit(print_list(root, args))
    os.environ.setdefault("ESCDELAY", "25")
    locale.setlocale(locale.LC_ALL, "")
    try:
        curses.wrapper(run, root, args)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
