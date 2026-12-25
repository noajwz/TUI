# TUI

A collection of small terminal programs, written for fun with [Claude Code](https://claude.com/claude-code).

None of these are serious tools — they're hobby projects, built to see how far you get in a
terminal with nothing but the Python standard library. No dependencies and no build step: every
script runs on its own with `python3`.

| Script | What it does |
| --- | --- |
| `wiki_tui.py` | Full-screen Wikipedia browser — followable links, search, contents, history |
| `psychonaut_tui.py` | The same browser for PsychonautWiki, with the dosage and duration tables rendered |
| `archwiki_tui.py` | The same browser for the Arch Wiki — commands you can copy with one key, note and warning boxes, tables drawn as grids, bookmarks, and offline reading from saved pages or the arch-wiki-docs package |
| `chan_tui.py` | 4chan reader — boards, catalogs and threads with greentext, quote previews, back-links and a watch mode, followed threads with new-post counts, and saving a thread's files |
| `bbc_tui.py` | BBC News world headlines from the RSS feeds, by region, with the full text of each story |
| `termimage.py` | Shows images in the terminal, as real pixels or as coloured characters |
| `claude_usage_tui.py` | Live view of how much of your Claude usage limits is spent — whether you're on pace to run out before each reset, where the week's usage went, which models answered in Claude Code, and how the session climbs while you watch |
| `rooster_tui.py` | Work roster from an `.ics` subscription feed, re-fetched while you watch — the next shift with a countdown, and hours per week and month |
| `reminders_tui.py` | Apple Reminders in the terminal: tick off, add, reschedule, edit notes |
| `calendar_tui.py` | Apple Calendar in the terminal — month, week, agenda and year views of every account, the year shaded by how busy each day is, read-only |
| `wiki_reader.py` | One-shot Wikipedia reader that pipes into `less` |
| `crypto_tui.py` | Crypto in three views — Prices: live BTC, ETH, DOGE and XMR with braille charts, volume, and a crosshair to read past prices; Transactions: a Bitcoin, Ethereum or Dogecoin transaction by hash, or an address with its balance, what's pending and its latest transactions, valued at the price now; Saved: your addresses by name, with balances and a total |
| `calculator_tui.py` | Calculator in two tabs — Bits: a number as 8 to 64 bits you can flip, shift and rotate, read as unsigned, signed, hex, bytes in both orders, a character, and an IEEE-754 float taken apart to its exact value; Interest: compound interest with a live stacked graph of deposits against interest |
| `spotify_tui.py` | Remote for the Spotify app — play/pause, previous, next, seeking, volume, shuffle, the songs played while open, the album cover in colour above animated visuals in four styles (decoration, not the real audio), the global top 100 (daily, weekly and all time, with rank movement) as a bar chart you can play songs from, a sleep timer that fades out, and stats of your top artists and songs per week, month and year |
| `election_tui.py` | Every US presidential election since 1788, with the electoral map, results and state-by-state table of each |
| `git_glance_tui.py` | Recent commits of GitHub repos at a glance — one feed across every repo, 14-day activity per repo, each branch's lead or lag on the default branch, and each commit's message and changed files |
| `bt_battery_tui.py` | Battery levels of this Mac and its Bluetooth devices, including the mice and keyboards System Information leaves out |
| `disk_usage_tui.py` | What is filling the disk, in the manner of WinDirStat — folders by size, a shaded treemap, file types and the largest files, with reveal in Finder and move to Trash |
| `usb_speed_tui.py` | Read and write speed of USB drives, sequential and 4K random, with a live graph |
| `snake_tui.py` | Snake — square cells, a shaded snake, apples plus gold, berries and peppers that don't wait, six modes (classic, wrap, maze, portal — a world of rooms that get deeper through portals —, shed, zen), solo, versus the autopilot or two players on one keyboard, a field that fills the window, buffered turns, and an autopilot that plays itself |
| `cascade_tui.py` | Cascade, a falling-block puzzle — ghost, hold and next three, lock delay, and three modes: marathon, a 40-row sprint, and cascade, where loose blocks fall after a clear and can set off chains |
| `life_tui.py` | Conway's Game of Life and nine other rules — braille, half-block or big cells, a pattern library with guns and spaceships, RLE files, drawing with the mouse, rewind, and spotting when it settles |
| `spiro_tui.py` | Spirograph — a toothed wheel rolls round a ring and the pen draws in fine braille lines, layered in colours or a rainbow, with presets, random designs and a demo mode |
| `clock_tui.py` | A clock with three faces — braille analog, big digits, or a 24-hour sun dial coloured by day, twilight and night — with the date, ISO week, day of the year, the moon's phase, sunrise and sunset, progress through the day, week, month and year, a calendar with week numbers, and world clocks |
| `sort_tui.py` | Sorting algorithms animated as bars, like the videos — 37 of them from bubble to bitonic to bogosort, comparisons and writes lit up, races side by side, a demo mode, input shapes and rainbow colours |
| `sql_tui.py` | SQL scratchpad for SQLite — schema browser, an editor with highlighting and name completion, results you can sort, copy and export; CSV files load as tables, databases open read-only unless asked |
| `sunken_tui.py` | A roguelike in a drowned city — twelve depths down to the Tide-Heart, a tide that rises and falls, darkness and silence as cover, unidentified vials, shells and rods, tameable beasts, relics and shrine pacts, permadeath and a hall of records |
| `magnet_tui.py` | Picks the magnet links and torrent info hashes out of any pasted text into a list — Enter copies one and moves to the next, duplicates merged, the list kept between runs, and an optional watch on the clipboard |
| `diff_tui.py` | Two text files side by side — changed characters highlighted, edited lines paired with their originals, unchanged stretches folded, whitespace or case ignored, and line endings, final newlines and encodings that differ pointed out |
| `json_peek_tui.py` | Explore JSON from a file, a URL or a pipe — a folding tree with previews, a table for arrays of objects, search, jq-style paths, and dates, JSON inside strings and JWTs made readable |
| `file_tool_tui.py` | Files in five tabs — List: the folder ls -l style to walk around in, folder sizes, Quick Look, trash; Duplicates: found by size and hash with one copy of each always kept, or by near size; Rename: find and replace, regex, a numbering template, case and extension, previewed with conflicts before anything changes; Watch: folders pinned with W, their changes (created, deleted, modified, renamed) beside the list and in a live log; Text: lines of code, comments and blanks per language, word frequency and text metrics of any file or folder |
| `test_watch_tui.py` | Reruns a Python project's tests on every save (unittest or pytest) — failures first, tracebacks a key away, rerun only what failed, jump to the line in your editor |
| `csv_tui.py` | CSV, TSV and Excel `.xlsx` files as a spreadsheet — sort, search, filter, one record at a time, statistics per column; guesses the delimiter and encoding, Dutch Excel exports included, and reads workbooks sheet by sheet |
| `md_tui.py` | Markdown reader — tables, code, quotes and footnotes rendered, links followable between files, contents, search, and a live redraw while you edit |
| `url_tui.py` | Takes a URL apart and explains each piece — the real domain, tracking parameters, secrets, look-alike letters, links hidden inside links — with a clean copy and the redirect chain on request |
| `unit_tui.py` | Unit converter you type at — `100 usd to eur`, `72 F`, `3 h 20 min / 4`, `1.5 GiB to MB`, `255 to hex` — with Currency, Temperature, Time, Data and Number up front and every other kind (`5 ft 11 in to cm`, `1 cup flour to g`, `8 L/100km to mpg` …) under Extras |
| `day_tui.py` | Plan the day in time blocks and track it with start/stop timers — plan and actual side by side on one timeline, and a summary of tracked against planned per day, week or month |
| `pwgen_tui.py` | Password and passphrase generator — every chosen kind of character guaranteed, strength in bits, and a copied password wiped from the clipboard after 30 seconds |
| `typing_tui.py` | Typing speed test — timed or word-count runs, WPM, accuracy, a per-second chart and personal bests |
| `wordle_tui.py` | Wordle — six tries at a five-letter word, with hard mode, a shareable grid, and statistics and streaks kept between games |
| `minesweeper_tui.py` | Minesweeper — a board that fills the window at three densities, or a custom one, safe first dig, chording, mouse support, and best times kept per level and board size |
| `pokemon_types_tui.py` | Pokémon type calculator — weaknesses of any type pair or any Pokémon by name (with abilities that change them), move coverage, and the full chart |
| `tictactoe.py` | Tic-tac-toe, two players or against an unbeatable AI |

`man ./termimage.1` documents the image viewer.

`ascii_city.py` grew up and moved out — it now lives in
[noajwz/ascii_city](https://github.com/noajwz/ascii_city).

Written on macOS — a few of them lean on `system_profiler`, `pbcopy` and `sips`, and
`reminders_tui.py` and `calendar_tui.py` compile a small Swift helper with `swiftc` on first run (Command Line Tools).
