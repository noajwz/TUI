#!/usr/bin/env python3
"""Terminal UI Minesweeper: clear the field without stepping on a mine.

The board fills the terminal: a level is a mine density (the classic Beginner, Intermediate and
Expert ones), and a new game is as big as the window. The fastest time on each level and board
size, and how many games were played and won there, are kept in a small file outside the
repository (RECORDS_PATH).
"""

import argparse
import curses
import datetime
import json
import os
import random
import time

# key: (name, rows, cols, mines). The classic boards; a level plays at their mine density, on a
# board the size of the window.
LEVELS = {
    "1": ("Beginner", 9, 9, 10),
    "2": ("Intermediate", 16, 16, 40),
    "3": ("Expert", 16, 30, 99),
}
LEVEL_NAMES = {name.lower(): key for key, (name, *_) in LEVELS.items()}

TICK_MS = 250  # how often the clock repaints while waiting for a key
RECORDS_PATH = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"),
                            "minesweeper_tui.json")

# Columns per cell, roomiest first. draw() takes the first that fits a --rows/--cols board. A
# board that fills the window uses 2: two columns by one line is about square in a terminal.
CELL_WIDTHS = (3, 2)
FILL_CELL_W = 2
CHROME_ROWS = 4  # header, box top, box bottom, footer

HIDDEN, FLAG, MINE, WRONG = "■", "⚑", "✱", "✗"

# Colour pair numbers. 1-8 are the classic per-count colours.
P_HIDDEN, P_FLAG, P_BOOM, P_TITLE, P_WON, P_LOST = 9, 10, 11, 12, 13, 14
COUNT_COLORS = (
    curses.COLOR_BLUE,
    curses.COLOR_GREEN,
    curses.COLOR_RED,
    curses.COLOR_MAGENTA,
    curses.COLOR_YELLOW,
    curses.COLOR_CYAN,
    curses.COLOR_WHITE,
    curses.COLOR_WHITE,
)

MOVES = {
    curses.KEY_UP: (-1, 0), ord("k"): (-1, 0), ord("w"): (-1, 0),
    curses.KEY_DOWN: (1, 0), ord("j"): (1, 0), ord("s"): (1, 0),
    curses.KEY_LEFT: (0, -1), ord("h"): (0, -1), ord("a"): (0, -1),
    curses.KEY_RIGHT: (0, 1), ord("l"): (0, 1), ord("d"): (0, 1),
}  # fmt: skip
DIG_KEYS = {ord(" "), ord("\n"), curses.KEY_ENTER}

HELP = "←↑↓→/hjkl move  space dig  f flag  n new  1-3 level  q quit"


def neighbours(p, rows, cols):
    r, c = p
    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            if (dr or dc) and 0 <= r + dr < rows and 0 <= c + dc < cols:
                yield r + dr, c + dc


class Board:
    """All game rules, no curses. Cells are (row, col) tuples."""

    def __init__(self, rows, cols, mines, rng=None):
        self.rows, self.cols, self.n_mines = rows, cols, mines
        self.rng = rng or random.Random()
        self.mines = set()
        self.counts = {}
        self.revealed = set()
        self.flags = set()
        self.state = "ready"  # ready -> playing -> won | lost
        self.boom = None
        self.started = self.finished = None

    @property
    def over(self):
        return self.state in ("won", "lost")

    @property
    def mines_left(self):
        return self.n_mines - len(self.flags)

    def elapsed(self):
        return int(self.seconds())

    def seconds(self):
        """The exact time, which decides a best time that would tie in whole seconds."""
        if self.started is None:
            return 0.0
        return (self.finished or time.monotonic()) - self.started

    def place_mines(self, safe):
        """Lay the mines after the first dig, keeping it and (room allowing) its ring clear."""
        cells = [(r, c) for r in range(self.rows) for c in range(self.cols)]
        keep_out = {safe, *neighbours(safe, self.rows, self.cols)}
        pool = [p for p in cells if p not in keep_out]
        if len(pool) < self.n_mines:
            pool = [p for p in cells if p != safe]
        self.mines = set(self.rng.sample(pool, self.n_mines))
        self.counts = {
            p: sum(n in self.mines for n in neighbours(p, self.rows, self.cols)) for p in cells
        }

    def dig(self, p):
        """Open a hidden cell, or chord a revealed number. Flags protect a cell from both."""
        if self.over or p in self.flags:
            return
        if self.state == "ready":
            self.place_mines(p)
            self.state = "playing"
            self.started = time.monotonic()
        if p in self.revealed:
            self._chord(p)
        else:
            self._open([p])

    def toggle_flag(self, p):
        if not self.over and p not in self.revealed:
            self.flags ^= {p}

    def _chord(self, p):
        around = list(neighbours(p, self.rows, self.cols))
        if self.counts[p] and sum(n in self.flags for n in around) == self.counts[p]:
            self._open(around)

    def _open(self, start):
        stack = list(start)
        while stack:
            p = stack.pop()
            if p in self.revealed or p in self.flags:
                continue
            if p in self.mines:
                self.boom = p
                self._finish("lost")
                return
            self.revealed.add(p)
            if self.counts[p] == 0:
                stack.extend(neighbours(p, self.rows, self.cols))
        if len(self.revealed) == self.rows * self.cols - self.n_mines:
            self.flags = set(self.mines)
            self._finish("won")

    def _finish(self, state):
        self.state = state
        self.finished = time.monotonic()


# ---------------------------------------------------------------- records


def load_records(path=RECORDS_PATH):
    """(records, error). Missing is a fresh start; unreadable is reported and never overwritten."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as e:
        return None, f"records not saved: can't read {path} ({e.__class__.__name__})"
    return (data if isinstance(data, dict) else {}), None


def save_records(records, path=RECORDS_PATH):
    """Write through a temporary file. Returns an error message, or None."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(records, fh, indent=1)
        os.replace(path + ".tmp", path)
    except OSError as e:
        return f"records not saved: {e.strerror or e}"
    return None


def record_game(records, level, won, seconds, today=None):
    """Count a finished game on a level. Returns True when it's a new best time."""
    entry = records.setdefault(level, {})
    entry["played"] = entry.get("played", 0) + 1
    if not won:
        return False
    entry["won"] = entry.get("won", 0) + 1
    best = entry.get("best")
    if isinstance(best, (int, float)) and best <= seconds:
        return False
    entry["best"] = round(seconds, 1)
    entry["date"] = str(today or datetime.date.today())
    return True


def best_time(records, level):
    best = (records or {}).get(level, {}).get("best")
    return best if isinstance(best, (int, float)) else None


def init_colors():
    if not curses.has_colors():
        return
    curses.start_color()
    curses.use_default_colors()
    for i, color in enumerate(COUNT_COLORS, 1):
        curses.init_pair(i, color, -1)
    grey = 8 if curses.COLORS >= 16 else curses.COLOR_WHITE
    curses.init_pair(P_HIDDEN, grey, -1)
    curses.init_pair(P_FLAG, curses.COLOR_RED, -1)
    curses.init_pair(P_BOOM, curses.COLOR_WHITE, curses.COLOR_RED)
    curses.init_pair(P_TITLE, curses.COLOR_CYAN, -1)
    curses.init_pair(P_WON, curses.COLOR_GREEN, -1)
    curses.init_pair(P_LOST, curses.COLOR_RED, -1)


def pair(n):
    return curses.color_pair(n) if curses.has_colors() else 0


def cell_look(board, p):
    """(glyph, attr) for one cell in the board's current state."""
    if p in board.revealed:
        n = board.counts[p]
        attr = pair(n) | curses.A_BOLD
        if n == 8:
            attr = pair(n) | curses.A_DIM
        return (str(n), attr) if n else (" ", 0)
    if p in board.flags:
        if board.state == "lost" and p not in board.mines:
            return WRONG, pair(P_FLAG) | curses.A_BOLD
        return FLAG, pair(P_FLAG) | curses.A_BOLD
    if board.state == "lost" and p in board.mines:
        if p == board.boom:
            return MINE, pair(P_BOOM) | curses.A_BOLD
        return MINE, curses.A_BOLD
    return HIDDEN, pair(P_HIDDEN)


def put(win, y, x, text, attr=0):
    """addstr that clips at the window edge instead of raising."""
    h, w = win.getmaxyx()
    if 0 <= y < h and x < w:
        text = text[: max(0, w - x - (y == h - 1))]
        if text:
            win.addstr(y, max(0, x), text, attr)


def box_width(cols, cell_w):
    # A 3-wide cell is " X " and self-spacing; a 2-wide one is " X" and needs a pad
    # before the right border.
    return cols * cell_w + 2 + (cell_w == 2)


def density(level_key):
    _, rows, cols, mines = LEVELS[level_key]
    return mines / (rows * cols)


def fill_size(h, w):
    """(rows, cols) of the biggest board a h×w window holds, at least 2×2."""
    return max(2, h - CHROME_ROWS), max(2, (w - 3) // FILL_CELL_W)


def mines_for(rows, cols, level_key):
    """The level's density on a rows×cols board, leaving the first dig and its ring clear."""
    cells = rows * cols
    return max(1, min(round(cells * density(level_key)), cells - 9 if cells > 18 else cells - 1))


def draw(stdscr, board, cursor, level_name, records=None, result=""):
    """Paint a frame. Returns (top, left, cell_w) of the grid for mouse hits, or None."""
    stdscr.erase()
    h, w = stdscr.getmaxyx()
    rows_needed = board.rows + CHROME_ROWS
    cell_w = next((cw for cw in CELL_WIDTHS if box_width(board.cols, cw) <= w), None)
    if cell_w is None or h < rows_needed:
        need = f"{box_width(board.cols, CELL_WIDTHS[-1])}×{rows_needed}"
        msg = f"Window too small: need {need}, have {w}×{h}"
        put(stdscr, h // 2, max(0, (w - len(msg)) // 2), msg)
        stdscr.refresh()
        return None

    box_w = box_width(board.cols, cell_w)
    top = max(0, (h - rows_needed) // 2)
    left = (w - box_w) // 2

    title = f"{level_name} {board.cols}×{board.rows}"
    stats = f"{FLAG} {board.mines_left:>3}   ⏱ {board.elapsed():>3}"
    put(stdscr, top, left, title, pair(P_TITLE) | curses.A_BOLD)
    put(stdscr, top, left + box_w - len(stats), stats, curses.A_BOLD)
    entry = (records or {}).get(title)
    if entry:                                   # this board's record, between title and clock when it fits
        best = best_time(records, title)
        line = (f"best {int(best)}s · " if best is not None else "") + \
            f"won {entry.get('won', 0)} of {entry.get('played', 0)}"
        room = box_w - len(title) - len(stats) - 4
        if len(line) <= room:
            put(stdscr, top, left + len(title) + 2 + (room - len(line)) // 2, line, curses.A_DIM)

    gy = top + 2
    put(stdscr, gy - 1, left, "┌" + "─" * (box_w - 2) + "┐")
    for r in range(board.rows):
        put(stdscr, gy + r, left, "│")
        for c in range(board.cols):
            glyph, attr = cell_look(board, (r, c))
            text = glyph.center(cell_w) if cell_w == 3 else " " + glyph
            if (r, c) == cursor and not board.over:
                attr |= curses.A_REVERSE
            put(stdscr, gy + r, left + 1 + c * cell_w, text, attr)
        put(stdscr, gy + r, left + box_w - 1, "│")
    put(stdscr, gy + board.rows, left, "└" + "─" * (box_w - 2) + "┘")

    fy = gy + board.rows + 1
    if board.state == "won":
        msg, attr = f"Cleared in {board.elapsed()}s!{result}  n for a new game", pair(P_WON)
    elif board.state == "lost":
        msg, attr = f"Boom.{result}  n for a new game", pair(P_LOST)
    else:
        msg, attr = HELP, curses.A_DIM
    msg = msg[:w]
    put(stdscr, fy, max(0, (w - len(msg)) // 2), msg, attr | curses.A_BOLD * board.over)
    stdscr.refresh()
    return gy, left + 1, cell_w


def run(stdscr, args):
    curses.curs_set(0)
    stdscr.keypad(True)
    stdscr.timeout(TICK_MS)
    init_colors()
    # Report presses straight away rather than waiting to assemble clicks.
    curses.mouseinterval(0)
    curses.mousemask(curses.BUTTON1_PRESSED | curses.BUTTON2_PRESSED | curses.BUTTON3_PRESSED)

    rng = random.Random(args.seed)
    level, fixed = args.level_key, args.fixed   # fixed: a --rows/--cols board, which doesn't follow the window

    def new_board():
        """A board for the level; unless fixed, as big as the window is now."""
        if fixed:
            return Board(*fixed, rng)
        rows, cols = fill_size(*stdscr.getmaxyx())
        return Board(rows, cols, mines_for(rows, cols, level), rng)

    records, records_error = load_records()
    counts = args.seed is None              # a seeded board can be replayed, so it isn't a record
    board = new_board()
    cursor = (board.rows // 2, board.cols // 2)
    recorded, result = False, ""
    while True:
        rows, cols = board.rows, board.cols
        name = "Custom" if fixed else f"{LEVELS[level][0]} {cols}×{rows}"   # records are kept per size
        if board.over and not recorded:
            recorded = True
            if fixed or not counts:
                result = ""                     # custom boards and seeded games aren't recorded
            elif records is None:
                result = f"  ({records_error})"
            else:
                before = best_time(records, name)
                new_best = record_game(records, name, board.state == "won", board.seconds())
                error = save_records(records)
                if error:
                    result = f"  ({error})"
                elif new_best:
                    result = "  New best!" if before is not None else "  First win on this level!"
                elif board.state == "won":
                    result = f"  Best {int(best_time(records, name))}s."
        geo = draw(stdscr, board, cursor, name.split(" ")[0], records, result)
        key = stdscr.getch()
        if key == ord("q"):
            return
        if key == curses.KEY_RESIZE and board.state == "ready" and not fixed:
            board = new_board()                 # nothing dug yet: grow or shrink with the window
            cursor = (min(cursor[0], board.rows - 1), min(cursor[1], board.cols - 1))
            continue
        if key in MOVES:
            dr, dc = MOVES[key]
            cursor = (min(max(cursor[0] + dr, 0), rows - 1), min(max(cursor[1] + dc, 0), cols - 1))
        elif key in DIG_KEYS:
            board.dig(cursor)
        elif key == ord("f"):
            board.toggle_flag(cursor)
        elif key == ord("n") or (0 <= key < 256 and chr(key) in LEVELS):
            if key != ord("n"):
                level, fixed = chr(key), None   # a level fills the window, even after --rows/--cols
            board, recorded, result = new_board(), False, ""
            cursor = (min(cursor[0], board.rows - 1), min(cursor[1], board.cols - 1))
            if key != ord("n"):
                cursor = (board.rows // 2, board.cols // 2)
        elif key == curses.KEY_MOUSE and geo:
            try:
                _, mx, my, _, bstate = curses.getmouse()
            except curses.error:
                continue
            top, left, cell_w = geo
            r, c = my - top, (mx - left) // cell_w
            if mx >= left and 0 <= r < rows and 0 <= c < cols:
                cursor = (r, c)
                if bstate & curses.BUTTON1_PRESSED:
                    board.dig(cursor)
                else:
                    board.toggle_flag(cursor)


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--level",
        default="beginner",
        type=str.lower,
        choices=[*LEVEL_NAMES, *LEVELS],
        help="mine density: beginner (12%%), intermediate (16%%) or expert (21%%), or 1/2/3; "
             "the board fills the window",
    )
    ap.add_argument("--rows", type=int, help="a fixed board height instead of filling the window")
    ap.add_argument("--cols", type=int, help="a fixed board width instead of filling the window")
    ap.add_argument("--mines", type=int, help="custom mine count")
    ap.add_argument("--seed", type=int, help="seed the mine layout, for repeatable games")
    args = ap.parse_args()

    args.level_key = LEVEL_NAMES.get(args.level, args.level)
    _, rows, cols, mines = LEVELS[args.level_key]
    args.fixed = None
    if args.rows or args.cols or args.mines:
        rows, cols = args.rows or rows, args.cols or cols
        if not (2 <= rows <= 99 and 2 <= cols <= 99):
            ap.error("--rows and --cols must be between 2 and 99")
        if args.mines is None:
            mines = round(rows * cols * 0.16)
        else:
            mines = args.mines
        if not 1 <= mines < rows * cols:
            ap.error(f"--mines must be between 1 and {rows * cols - 1} for a {cols}×{rows} board")
        args.fixed = (rows, cols, mines)
    return args


def main():
    args = parse_args()
    try:
        curses.wrapper(run, args)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
