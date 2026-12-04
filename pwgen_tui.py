#!/usr/bin/env python3
"""Terminal UI random password and passphrase generator.

Passwords mix the chosen kinds of character, each guaranteed to appear; passphrases are words
from the Mac's own dictionary. Both show their strength in bits. `c` copies the result, and the
clipboard is wiped CLEAR_SECONDS later, even after quitting, unless something else was copied since.
"""

import curses
import math
import secrets
import string
import subprocess
import sys
import textwrap
import time

AMBIGUOUS = "Il1O0"
SYMBOLS = "!@#$%^&*()-_=+[]{};:,.<>?/|~"
CLASSES = {                                    # option key → its characters
    "upper": string.ascii_uppercase,
    "lower": string.ascii_lowercase,
    "digits": string.digits,
    "symbols": SYMBOLS,
}

PASSWORD_OPTIONS = [
    ("Uppercase (A-Z)", "upper", True),
    ("Lowercase (a-z)", "lower", True),
    ("Digits (0-9)", "digits", True),
    ("Symbols (!@#$...)", "symbols", False),
    ("Exclude ambiguous (Il1O0)", "no_ambiguous", False),
]
PASSPHRASE_OPTIONS = [
    ("Capitalise each word", "capitalise", False),
    ("Add a digit to one word", "add_digit", False),
]

MIN_LEN, MAX_LEN, DEFAULT_LEN = 4, 128, 16
MIN_WORDS, MAX_WORDS, DEFAULT_WORDS = 3, 12, 5
SEPARATORS = ["-", " ", ".", "_", ""]
WORDS_FILE = "/usr/share/dict/words"
WORD_LEN = (4, 6)                              # shorter words are easier to type, longer to remember
CLEAR_SECONDS = 30
STRENGTH = [(40, "Weak"), (60, "Fair"), (80, "Good")]   # below this many bits; above them "Strong"

# Run detached on every copy, so the wipe happens even if the TUI has quit by then. The password
# reaches it on stdin rather than as an argument, where `ps` would show it.
CLEAR_CHILD = """
import subprocess, sys, time
secret = sys.stdin.read()
time.sleep(float(sys.argv[1]))
try:
    now = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=5).stdout
    if now == secret:
        subprocess.run(["pbcopy"], input="", text=True, timeout=5)
except (OSError, subprocess.SubprocessError):
    pass
"""


# ---------------------------------------------------------------- generating


def chosen_classes(state):
    """The character sets that are switched on, with the ambiguous ones taken out if asked."""
    out = []
    for key, chars in CLASSES.items():
        if state[key]:
            if state["no_ambiguous"]:
                chars = "".join(c for c in chars if c not in AMBIGUOUS)
            out.append(chars)
    return out


def generate_password(length, classes):
    """A password with at least one character of every class, uniform over all such passwords."""
    if not classes or length < len(classes):
        return ""
    charset = "".join(classes)
    while True:                                 # rejection keeps it uniform; it rarely loops long
        password = "".join(secrets.choice(charset) for _ in range(length))
        if all(any(c in chars for c in password) for chars in classes):
            return password


def password_bits(length, classes):
    """log2 of how many passwords fit the rules, by inclusion-exclusion over missing classes."""
    if not classes or length < len(classes):
        return 0.0
    total = 0
    for mask in range(1 << len(classes)):
        missing = [classes[i] for i in range(len(classes)) if mask >> i & 1]
        pool = sum(len(c) for c in classes) - sum(len(c) for c in missing)
        total += (-1) ** len(missing) * pool ** length
    return math.log2(total)


def load_words(path=WORDS_FILE):
    """Plain lower-case words of WORD_LEN letters, or [] if the dictionary isn't there."""
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            words = fh.read().split()
    except OSError:
        return []
    low, high = WORD_LEN
    return sorted({w for w in words if w.isascii() and w.isalpha() and w.islower() and low <= len(w) <= high})


def generate_passphrase(count, words, state, separator):
    if not words:
        return ""
    chosen = [secrets.choice(words) for _ in range(count)]
    if state["capitalise"]:
        chosen = [w.capitalize() for w in chosen]
    if state["add_digit"]:
        at = secrets.randbelow(count)
        chosen[at] += str(secrets.randbelow(10))
    return separator.join(chosen)


def passphrase_bits(count, words, state):
    if not words:
        return 0.0
    bits = count * math.log2(len(words))
    if state["add_digit"]:
        bits += math.log2(10 * count)           # which digit, and on which word
    return bits                                 # capitalising every word adds nothing


def strength(bits):
    """(label, level 0-4) for a number of bits."""
    if bits <= 0:
        return "N/A", 0
    for level, (limit, label) in enumerate(STRENGTH, 1):
        if bits < limit:
            return label, level
    return "Strong", 4


# ---------------------------------------------------------------- clipboard


def copy_to_clipboard(text):
    """Copy, and start the detached wipe. Returns an error message, or None."""
    try:
        subprocess.run(["pbcopy"], input=text.encode(), check=True, timeout=5)
    except (subprocess.SubprocessError, OSError):
        return "Copy failed (pbcopy unavailable)."
    if CLEAR_SECONDS > 0:
        try:
            child = subprocess.Popen([sys.executable, "-c", CLEAR_CHILD, str(CLEAR_SECONDS)],
                                     stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True, text=True)
            child.stdin.write(text)
            child.stdin.close()
        except OSError:
            return "Copied, but the clipboard won't be wiped by itself."
    return None


# ---------------------------------------------------------------- curses UI


class App:
    def __init__(self, stdscr):
        self.stdscr = stdscr
        self.mode = "password"
        self.state = {key: default for _, key, default in PASSWORD_OPTIONS + PASSPHRASE_OPTIONS}
        self.length = DEFAULT_LEN
        self.count = DEFAULT_WORDS
        self.separator = 0
        self.words = None                       # loaded the first time passphrases are asked for
        self.selected = 0
        self.message = ""
        self.copied_at = None
        self.result = ""
        self.generate()

    # -- model --

    def options(self):
        return PASSWORD_OPTIONS if self.mode == "password" else PASSPHRASE_OPTIONS

    def rows(self):
        """Selectable rows: ("number" | "separator" | option key | "generate")."""
        rows = ["number"]
        if self.mode == "passphrase":
            rows.append("separator")
        return rows + [key for _, key, _ in self.options()] + ["generate"]

    def generate(self):
        if self.mode == "password":
            self.result = generate_password(self.length, chosen_classes(self.state))
        else:
            if self.words is None:
                self.words = load_words()
            self.result = generate_passphrase(self.count, self.words, self.state, SEPARATORS[self.separator])

    def bits(self):
        if self.mode == "password":
            return password_bits(self.length, chosen_classes(self.state))
        return passphrase_bits(self.count, self.words or [], self.state)

    def problem(self):
        """Why there is nothing to show, if there isn't."""
        if self.mode == "passphrase" and not self.words:
            return f"No word list found at {WORDS_FILE}."
        classes = chosen_classes(self.state)
        if self.mode == "password" and not classes:
            return "Choose at least one kind of character."
        if self.mode == "password" and self.length < len(classes):
            return "Too short to fit one of each kind of character."
        return "Nothing to show."

    # -- drawing --

    def put(self, y, x, text, attr=0):
        h, w = self.stdscr.getmaxyx()
        if 0 <= y < h and x < w - 1:
            self.stdscr.addnstr(y, x, text, max(0, w - x - 1), attr)

    def draw(self):
        stdscr = self.stdscr
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        title = " Password Generator " if self.mode == "password" else " Passphrase Generator "
        self.put(0, max(0, (w - len(title)) // 2), title, curses.color_pair(1) | curses.A_BOLD)

        tabs = [("password", " Password "), ("passphrase", " Passphrase ")]
        x = 2
        for mode, label in tabs:
            self.put(1, x, label, curses.A_REVERSE if mode == self.mode else curses.color_pair(5))
            x += len(label) + 1

        y = 3
        self.put(y, 2, "Result:", curses.color_pair(5))
        if self.result:
            # Long passwords wrap rather than run off the screen.
            room = max(10, w - 5)
            for start in range(0, len(self.result), room):
                y += 1
                self.put(y, 2, self.result[start:start + room], curses.color_pair(2) | curses.A_BOLD)
        else:
            y += 1
            self.put(y, 2, self.problem(), curses.color_pair(4))

        bits = self.bits() if self.result else 0
        label, level = strength(bits)
        colours = [4, 4, 3, 2, 2]
        bar = "█" * level + "░" * (4 - level)
        detail = f"  {bits:.0f} bits" if bits else ""
        self.put(y + 1, 2, f"Strength: {label:7s}{bar}{detail}", curses.color_pair(colours[level]))

        y += 3
        rows = self.rows()
        for index, row in enumerate(rows):
            chosen = index == self.selected
            marker = "> " if chosen else "  "
            attr = curses.color_pair(3) | curses.A_BOLD if chosen else 0
            if row == "number":
                text = (f"Length: < {self.length:3d} >" if self.mode == "password"
                        else f"Words:  < {self.count:3d} >")
                y_gap = 2 if self.mode == "password" else 1   # the separator sits right under it
            elif row == "separator":
                shown = {" ": "space", "": "none"}.get(SEPARATORS[self.separator], SEPARATORS[self.separator])
                text = f"Separator: < {shown} >"
                y_gap = 2
            elif row == "generate":
                y += 1
                text = "[ Generate new ]"
                attr = curses.color_pair(1) | (curses.A_BOLD if chosen else 0)
                y_gap = 1
            else:
                name = next(text for text, key, _ in self.options() if key == row)
                text = f"{'[x]' if self.state[row] else '[ ]'} {name}"
                y_gap = 1
            self.put(y, 2, marker + text, attr)
            y += y_gap

        note = self.message
        if not note and self.copied_at is not None:
            left = CLEAR_SECONDS - (time.monotonic() - self.copied_at)
            if left > 0:
                note = f"Copied. The clipboard is wiped in {left:.0f}s, unless you copy something else."
            else:
                self.copied_at = None
        for offset, line in enumerate(textwrap.wrap(note, max(10, w - 5)) if note else []):
            if y + 1 + offset < h - 1:          # never over the footer
                self.put(y + 1 + offset, 2, line, curses.color_pair(2))

        footer = "↑↓ move  ←→ adjust  space toggle  Enter new  c copy  m mode  q quit"
        if len(footer) > w - 3:
            footer = "Enter new  c copy  m mode  q quit"
        self.put(h - 1, 2, footer, curses.color_pair(5))
        stdscr.refresh()

    # -- keys --

    def adjust(self, step):
        row = self.rows()[self.selected]
        if row == "number":
            if self.mode == "password":
                self.length = max(MIN_LEN, min(MAX_LEN, self.length + step))
            else:
                self.count = max(MIN_WORDS, min(MAX_WORDS, self.count + step))
        elif row == "separator":
            self.separator = (self.separator + step) % len(SEPARATORS)
        else:
            return
        self.generate()

    def handle(self, key):
        """Returns False to quit."""
        rows = self.rows()
        self.message = ""
        if key in (ord("q"), ord("Q")):
            return False
        if key in (curses.KEY_UP, ord("k")):
            self.selected = (self.selected - 1) % len(rows)
        elif key in (curses.KEY_DOWN, ord("j")):
            self.selected = (self.selected + 1) % len(rows)
        elif key in (curses.KEY_LEFT, ord("h")):
            self.adjust(-1)
        elif key in (curses.KEY_RIGHT, ord("l")):
            self.adjust(1)
        elif key == ord(" ") and rows[self.selected] in self.state:
            self.state[rows[self.selected]] = not self.state[rows[self.selected]]
            self.generate()
        elif key in (10, 13, curses.KEY_ENTER, ord("r"), ord("R")):
            self.generate()
        elif key in (ord("m"), ord("M"), ord("\t"), curses.KEY_BTAB):
            self.mode = "passphrase" if self.mode == "password" else "password"
            self.selected = 0
            self.generate()
        elif key in (ord("c"), ord("C")) and self.result:
            error = copy_to_clipboard(self.result)
            self.message = error or ""
            self.copied_at = None if error else time.monotonic()
        return True


def main(stdscr):
    curses.curs_set(0)
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_CYAN, -1)     # title / highlights
    curses.init_pair(2, curses.COLOR_GREEN, -1)    # password / good
    curses.init_pair(3, curses.COLOR_YELLOW, -1)   # selection
    curses.init_pair(4, curses.COLOR_RED, -1)      # weak
    curses.init_pair(5, curses.COLOR_WHITE, -1)    # dim
    stdscr.timeout(1000)                           # the clipboard countdown ticks over
    app = App(stdscr)
    while True:
        app.draw()
        key = stdscr.getch()
        if key != -1 and not app.handle(key):
            break


if __name__ == "__main__":
    try:
        curses.wrapper(main)
    except KeyboardInterrupt:
        pass
