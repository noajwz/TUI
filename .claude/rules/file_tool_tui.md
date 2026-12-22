---
paths:
  - "file_tool_tui.py"
---

# file_tool_tui.py

Five tabs: **List** (an `ls -l` you can walk around in; it opens on this one), **Duplicates**
(everything below the folder), **Rename** (its own files), **Watch** (the pinned folders'
changes; what `folder_watch_tui.py` was) and **Text** (text stats of a file or folder; what
`text_stats_tui.py` was). `TABS` holds them in order; `self.tab` is a key of it, and `switch()`
does what each needs on arrival. Tab, ⇧Tab and `1`–`5` change tabs everywhere, which is why the
Text tab's own views moved from Tab and digits to ←→. Under 80 columns the title goes and
"Duplicates" reads "Dupes", so the tab row fits the 60-column minimum.

`--dupes`, `--ls`, `--watch` (the old `folder_watch --print`, with `-i` and `--depth`) and `--text`
(the old `text_stats --once`, with `--top`, `--lang` and `--no-git`; the path may be a file)
print without curses. `-d` (or `--near`) and `-r` open on Duplicates and Rename.

## Duplicates

- **The scan waits for the tab.** `Scan.begun` stays false until Duplicates is first opened (or
  `-d`/`--near`), so browsing a folder doesn't hash all of it. `rescan()` (and `w`, through
  `move_root()`) only starts the new scan if the old one had begun. Until then List has no
  copy tags, and `D` says the scan hasn't run.

- **`Scan` narrows in three steps**: group by `st_size`, then hash the first `PARTIAL_BYTES` of
  every candidate, then hash whole only the files that still match. A worker thread does the walk,
  a `ThreadPoolExecutor` of `HASH_THREADS` does the reading. Sets are published under `lock` as
  they are confirmed, biggest files first. The hash is blake2b; files aren't compared byte by
  byte.
- What it won't count, and why each one is there:
  - **hard links** are one `File` (keyed by `(st_dev, st_ino)`) with the other paths in
    `links`, never a duplicate of themselves; trashing one trashes all its paths, or no space
    would be freed;
  - **iCloud-only files** (`SF_DATALESS` in `st_flags`) are counted and skipped, because opening
    one to hash it downloads it;
  - **empty files** fall under `MIN_SIZE` (every empty file matches every other);
  - **other volumes** are not entered. `~/Library/CloudStorage` holds File Provider mounts, and
    one (ShellFish) times out on listing. A listing that fails partway counts as unreadable
    rather than aborting the scan; only the root folder failing is fatal;
  - **hidden entries, `IGNORED`, `~/Library` (`SKIPPED_PATHS`) and the insides of `BUNDLES`**
    (`.app`, `.photoslibrary`, …) are skipped unless `--all`. Trashing one file inside a
    library package corrupts the library. Naming `~/Library` as the folder still scans it.
- **One copy of every set always stays.** `toggle_mark()` won't mark the last unmarked copy.
  `trash_marked()` checks again at the moment of trashing: each marked file and at least one kept
  copy must still match the scan's size and mtime, or those are skipped. `a` marks all but one
  per set by `KEEP_RULES`. With a `/` search active it marks the matches instead, keeping a
  non-matching copy where there is one: that is the "clear the duplicates out of this folder"
  workflow.
- Trashing is `disk_usage_tui`'s way (`/usr/bin/trash`, Finder through `osascript` as the
  fallback), batched 100 paths per call, and it checks with `lexists` afterwards.
- Quitting during a scan sets `stop`, and `work()` shuts the pool down with `cancel_futures`;
  without that, exiting waited for every queued file to be opened.
- **Near sizes** (`m`, or `--near MB`; `Scan.margin` in bytes, `None` for contents) swaps the
  hashing for `near_sizes()`: files whose sizes all lie within the margin, contents never read.
  A run in size order that spreads wider than the margin is cut at its biggest gap, recursively,
  so the closest pairs part last. The cuts come from a Cartesian tree over the gaps, built in
  one stack pass, so it is linear; equal gaps are ordered by a scrambled index (treap-style).
  Without that, evenly spaced sizes were cut one file at a time — quadratic, and most files
  ended up in no set. Since the files can differ, `a` refuses to mark in this mode, the trash
  question starts "Sizes only, contents not compared!", and rows show exact bytes, because
  rounded sizes look alike. `M` sets the minimum size at runtime; small files make noisy sets.

## Rename

- `new_name()` runs a fixed pipeline: find/replace on the **whole name** (so `.jpeg` → `.jpg`
  works), then the template on the stem (`{name}` `{n}` `{n:3}` `{date}` `{date:%Y%m%d}`
  `{folder}`), then case on the stem, then the extension rule (`keep`/`lower`/`upper`, or a
  fixed `.xyz` set with `E`). Rules work on the NFC form of the name (APFS hands out NFD, and what
  you type is NFC). `os.rename` gets the raw name.
- **`make_plan()` decides conflicts** by comparing names the way the volume does (`name_key`):
  normalisation-insensitive, and case-insensitive unless `case_insensitive()` finds otherwise.
  `pathconf` has no case-sensitivity name on macOS, so it looks up a swapped-case name and
  compares inodes. A file's own old name doesn't count against it, so `Foo` → `foo` and swaps
  are allowed. A target that matches a folder, a hidden file or a left-out file is "already
  exists". Any conflict blocks the whole batch.
- **`apply_moves()` is all-or-nothing**: everything goes to a temporary `.file_tool-…` name
  first (which is what lets `a`↔`b` swaps and chains work), then to its target, with a `lexists`
  check before each, since `rename()` would replace a file without a word. On any error it
  puts everything back and reports what it couldn't. Undo (`u`) is the same call reversed, and
  it brings the rule back. After a successful batch the rule resets, so pressing Enter twice
  can't add a prefix twice.
- The counter follows the sort order (`natural()`: `IMG_9` before `IMG_10`) over the included,
  filtered files only. Find, replace and name prompts preview live as you type; ESC puts the
  old value back.
- Renaming in the folder updates the Duplicates list (`remap()`), and switching to the Rename
  tab rereads the folder (`R` rereads it in place; `o` shows the selected file in Finder).

## List

- `Lister` holds its own folder, separate from `App.root`: walking around in the List tab doesn't
  change what Duplicates scans or Rename renames. Entering a folder (⏎, →, `l`) clears the
  filter; going up (←, `h`, Backspace) selects the folder you came out of. A folder that can't be
  read is a warning and the listing stays where it was.
- Entries are `lstat`ed, so a link shows as itself with `→ target` (broken ones too), but
  `os.path.isdir` follows it on ⏎, like `cd`. iCloud-only files are marked, never opened.
- Folders stay on top in every sort; date and size sort biggest first as `ls -t`/`-S` do. A
  folder's size is `—`: its `st_size` says nothing about its contents, and summing them would mean
  walking it. The date is ls's (time within six months, year before). Below 72 columns the
  mode column goes.
- The listing is read on entering a folder, switching to the tab and `R`, never on the tick.
  The selection is held by name (`lpick`), not index, since measured folders reorder a size sort.
- **Folder sizes** (`z` the selected one, `Z` every folder listed) come from `Sizer`: one thread
  working down a queue, results in `sizes[path] = [bytes, files, done, unreadable]` under `lock`,
  shown as `…partial` while running. It sums `st_size` (what the size column shows, unlike
  `disk_usage_tui`'s allocated `st_blocks`), each inode once, and stays on the volume.
  Trashing something forgets its own and its ancestors' sizes.
- **`t` trashes the selected entry** (a folder with everything in it) via `trash()`, after y,
  then takes it out of the duplicate sets (`App.forget()`; a hard link left behind takes the
  File's place). It refuses `App.root` and the folders above it.
- **Copies**: a file the scan put in a set is tagged `⧉ N other copies` (or `≈ N of a similar
  size`), and `D` jumps to it in the Duplicates tab. **`w`** points Duplicates and Rename at the
  listed folder (`move_root()`: a new `Scan` and `Renamer`), asking first if marks or rename undo
  would be lost.
- **Quick Look** (space in List, `v` in every tab) is `qlmanage -p` started with `Popen` and not
  waited for. The next one, or quitting, terminates the last.

- **`W` pins a folder** (the selected one, or the listed folder when a file is selected) to
  watch, and `W` again stops it; `i` sends the selected file or folder to the Text tab (`i` there
  does the listed folder). Pinned folders are tagged `◉ watched`.
- **The panel**: from `PANEL_MIN_W` columns, `draw_pins()` takes the right third (34–48 columns)
  beside the list, drawn after it, so it covers whatever the list header ran into. Each pinned
  folder gets an equal share of rows: its state, an activity strip and its newest changes. With
  the panel on screen the changes count as seen; otherwise the Watch tab's label shows `·N`
  unseen ones.

## Watch

Up to `MAX_PINS` folders, each with a `Watcher` of its own, kept in `PINS_FILE`
(`~/.local/state/file_tool_tui/pins.json`) and watched again on the next start, unless a folder
has gone. The log merges every pin's events (`WatchView.rows()`), with the pin's name in front of
the path; `p` narrows it to one pin (and `W` then stops watching that one). `f`, `/`, space
(pause), `+`/`-` (interval, for all pins), `x`, `b` (the bell rings from `App.draw`, on any tab),
⏎ (Finder) and `c` work as they did. `-a` passes `everything` to the watchers. The engine is
unchanged apart from renames (`tree_snapshot`, `Seen`, `parent_of`, `WATCH_*`, `CHANGES`,
`SPARKS`), and the notes below are folder_watch's, with the new names:

Watches a folder tree and logs what is created, deleted, modified and renamed in it, newest first,
with an activity strip (changes per `BUCKET_SECONDS`) and a tally per kind. `--watch` streams the
same changes for the folder given as plain lines until Ctrl-C (pipeable).

- **It polls, by design.** The stdlib has no FSEvents binding and kqueue needs a descriptor per
  file, so `Watcher` re-`lstat`s the whole tree every interval on a daemon thread (`tree_snapshot()`)
  and `diff()` compares it with the last scan. That's why there is a `WATCH_MAX_ENTRIES` cap (a bigger
  tree stops that watcher with a message: pin a smaller folder, or `--depth` with `--watch`) and why the header shows the scan
  time. Anything that comes and goes within one interval is invisible.
- `diff()` is where the care is, and each rule is there because the naive diff got it wrong:
  - renames are matched by `(st_dev, st_ino)`; children of a renamed folder are dropped when
    they moved along with it, so `mv dir other` is one line;
  - a folder created or deleted with its contents is one line with an item count and the total
    size, not one per file;
  - a file whose inode changed at the same path is one "modified" (an editor's save-by-rename),
    and the temp file it was renamed from is not reported as deleted;
  - folders' own mtimes are ignored — their children's changes say it better;
  - a folder that turns unreadable keeps its old entries (`tree_snapshot(old=…)`) so losing access
    doesn't look like everything inside was deleted.
- `WATCH_IGNORED` (`.DS_Store`, `.git`, `__pycache__`, Spotlight litter) is skipped unless `-a`.
  Symlinks are never followed.
- Pausing (space) stops scanning but keeps the last snapshot, so the first scan after resuming
  reports everything that changed meanwhile. The selection is tracked by `Event` identity, and
  at the top of the list it follows the newest change.

## Text

`TextView` is text_stats' App, drawn below the tab row: the path and scan state on row 1, the
views on row 2, the body from row 3 as before. A new path stops the old `TextScan` (`stop`,
checked per file); the same path again keeps it. Walking (outside git) now also leaves out
`SKIPPED_PATHS` (`~/Library`) and the insides of `BUNDLES`, so `i` on `~` doesn't read the
Library. Renames: `TextScan`, `TEXT_VIEWS`, `HBARS`, `hbar`, `text_walk`, `git_files`,
`TEXT_MAX_BYTES`, `TEXT_SKIP_DIRS`. The notes below are text_stats', with the new names:

Statistics of a folder (or one file) of text, in four views: Languages (files, lines, code,
comment, blank and size per language, like tokei/cloc), Files, Words (frequency with stop words,
programming keywords and short words filtered out) and Metrics (comment density, lexical
diversity, hapax legomena, line lengths, trailing whitespace, line endings, encodings,
indentation, TODO/FIXME markers, Flesch readability of the prose files). Enter on a language
(or `l` in the other views) narrows the other views to it; Esc clears that. `--text` prints all of it.

- **Which files:** in a git work tree, `git ls-files --cached --others --exclude-standard`, so
  .gitignore is respected. When git lists nothing, the folder is walked instead (it isn't a
  repository, or it's ignored inside one, like Homebrew's Cellar under /opt/homebrew). Walking
  skips hidden folders and `TEXT_SKIP_DIRS`. NUL bytes in the first 8 KB mean binary and the file is
  skipped, as is anything over `TEXT_MAX_BYTES`. UTF-8 is tried first, then Latin-1.
- **Lines are counted like tokei:** blank, comment (a comment and no code) or code. `LANGUAGES`
  gives each language its line comments, block comments and string quotes. `Lang` compiles them
  into one regex for the next interesting token, and `classify()` follows strings so a `#` in
  quotes isn't a comment. Single quotes end at the line end; triple quotes and backticks carry
  over. A block marked `True` only counts as a comment at the start of a line, which is how
  Python docstrings are comments while a `"""` mid-expression is a string. Nested block comments
  aren't tracked.
- Language comes from the file name, then the extension, then a `#!` line (`SHEBANGS`). A name
  without an extension falls back to Text (LICENSE); an unknown extension is Other.
- Words are runs of letters (`WORD`), lower-cased, kept as one Counter per language in `Scan`
  so the language filter costs nothing. `KEYWORDS` is `keyword.kwlist` plus common keywords of
  other languages; `c` toggles it. `k` is taken by vim-style movement.
- Readability uses the English Flesch formulas with a vowel-group syllable guess, only over files
  of kind `prose` (Markdown, Text, reST, TeX, Org). It's a rough figure and the page says so.
- The scan runs on a thread; the views recompute from it at most once a second while it runs
  (`App.cached`). The Python stdlib (2,600 files, 1.1 M lines) takes about 3 s.

Testing: build a scratch tree with copies, a hard link, a symlink, two
empty files, same-size files with different contents, and two 170 kB files that share their first
64 kB, plus copies in a `.hidden` folder and an `X.app`, then run `--dupes` with and without
`--all`. Exercise rename by importing the module and calling `Renamer`, `make_plan` and
`apply_moves` on a scratch folder: a swap, a case-only rename, a blocked target that must roll
back. The curses half works in tmux with `capture-pane -p`, at 80×24 and the 60×12 minimum.
`--all ~` makes a heavy run (≈190k files, ≈20 s here) for watching progress and quitting
mid-hash. For List, add a folder link, a broken link, an executable, a socket, a
`chmod 000` folder and a file `touch -t`ed into an earlier year; check `--ls` with and without
`-a`, and in tmux go in and out (`capture-pane -e` shows the selection). For near sizes, call
`near_sizes()` on synthetic `File`s: 100k evenly spaced sizes must finish in well under a
second with every file in a set. Don't run Quick Look from a test: it opens a real window. Only trash scratch
files.

For Watch, run `--watch -i 0.3 DIR` in the background while a script touches, appends, `mv`s,
`rm -rf`s, saves by rename (in one step: two shell commands can straddle a scan) and
`chmod 000`s things in a scratch dir, and check each `diff()` rule above; stop it with `pkill`,
since a backgrounded job in a non-interactive shell ignores SIGINT. In tmux, run with `HOME`
pointed at a scratch folder so `PINS_FILE` isn't yours: pin two folders, change things in them,
and check the panel at 120 columns, the `·N` count at 80, and 60×12. Restart to see the pins
come back; then `p`, `f` and `W` in the Watch tab.

For Text, `--text` on this repo and on one file with `--lang` and `--top`; `../win_scripts`
(CRLF, PowerShell block comments, Batch `REM`) and the Python stdlib for speed. `classify()` is
easy to check directly with small samples per language. Don't point it at `~/src` itself: that's
not a repo, so it walks into `KP/`. In tmux: `i` on a file and on a folder, ←→ through the
views, `i` inside the Text tab, and a package (`X.app`) and `~/Library` left out of a walk.
