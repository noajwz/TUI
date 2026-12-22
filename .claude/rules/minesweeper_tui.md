---
paths:
  - "minesweeper_tui.py"
---

# minesweeper_tui.py

`Board` holds every rule and imports nothing from curses, so a game can be played from a test:
`Board(rows, cols, mines, random.Random(seed))`, then `dig()` / `toggle_flag()` and assert on
`state`, `revealed`, `mines`. Mines are laid on the **first dig**, never before, keeping that cell
and its ring clear (just the cell, if the board is too dense for a ring), so the opening always
flood-fills. `dig()` on a revealed number chords: it opens the neighbours once the flags around it
match the count, and a wrong flag there loses the game, as it should.

**The board fills the window.** `fill_size()` gives the biggest board the terminal holds at
`FILL_CELL_W` = 2 columns a cell (two columns by one line is about square), and a level is only a
mine density, taken from the classic board in `LEVELS` (`mines_for()`). A new game (`n`, `1`–`3`)
takes the window's size at that moment; a resize rebuilds the board only while nothing is dug,
since mines can't move mid-game, so a window shrunk during a game shows "too small". `--rows` /
`--cols` / `--mines` make a fixed Custom board that doesn't follow the window, until a level key.

**Records** (best time, played and won per level *and board size*, keyed like `Expert 38×20`,
because a bigger board at the same density is a longer game; shown in the header line) live in
`RECORDS_PATH` (`$XDG_CACHE_HOME` or `~/.cache`, `minesweeper_tui.json`), written through a
temp file. Records from before the board filled the window are keyed by the bare level name and
are no longer shown. A game
counts once it ends; custom boards and `--seed` games never count, since a seeded board can be
replayed. Times are kept to a tenth of a second (`Board.seconds()`) so whole-second ties are
decided, and shown whole. An unreadable file is reported and never overwritten. To test the
screens without playing, wrap `Board.dig` so the first dig wins after a known delay, and point
`XDG_CACHE_HOME` at a temp folder.

ESC is deliberately not a quit key. A mouse or key sequence ncurses doesn't recognise arrives as a
bare ESC followed by junk, and quitting on it ends the game out from under the player.

Testing the curses half: a tmux pane plus `capture-pane -p`. Under `TERM=tmux-256color` ncurses
expects **X10** mouse reports, not SGR — a left press on 1-based column X, row Y is
`send-keys -H 1b 5b 4d 20 <32+X> <32+Y>` (`22` for the right button, `23` for the release).
