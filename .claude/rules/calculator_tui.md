---
paths:
  - "calculator_tui.py"
---

# calculator_tui.py

Two tools in one window, a tab each: **Bits** (what used to be `bits_tui.py`) and **Interest**
(`compound_tui.py`). They share nothing but the window, the tab bar and `main()`.

- **Switching** is `[` / `]`, or F1 / F2 straight to one. Not 1/2, since Bits writes bits with 0
  and 1 and Interest types amounts with digits; not Tab, which Interest uses to read the graph.
  `[`/`]` are ignored while an Interest amount is being typed. Each tab keeps its state.
- `draw_tabs()` paints row 0's left end over each tab's own first row; the tabs keep their own
  right-hand notes there. Each keeps its own minimum size (Bits 80×24, Interest 66×20).
- **Colour pairs**: Bits keeps 1–6, 8 and 9; Interest's code was moved ten up, to 11–16, when the
  two were merged. `TAB_PAIR` is 20. `init_colours()` sets
  them all.
- The command line: `calculator_tui.py` opens on Bits, `calculator_tui.py bits [value] [-w] [-f]
  [--print]` and `calculator_tui.py interest [--start …]` take what the old scripts did, the
  other tab starting from its defaults. `bits --print` writes without the window, as before.
- The Bits tab's start value is stored inside curses (`run_tabs`), since `store()` reports through
  the message line.

## Bits

A number as its bits, at 8, 16, 32 or 64 bits wide: a grid to move along and flip, every way of
reading the bits, and a key for each bit operation. `--print` writes the same readings without
the window.

- **The value is the raw bits.** `Bits.v` is an unsigned int masked to `Bits.w`. Everything else
  is computed from it: signed, the float, the bytes, the character. Whole-number results go in as
  two's complement and are truncated to the width, with a message when they didn't fit. Floats
  go in as their IEEE-754 bits (`struct` with `e`/`f`/`d`, so 16 bits is half precision), and
  8 bits refuses them. Changing width keeps the low bits; undo (`u`, the stack of
  `(value, width)`) brings back the rest.
- **`evaluate()` is a whitelist walk over `ast`**: number and string constants (one character is
  its code point, longer strings are their UTF-8 bytes read big-endian), `$` (rewritten to `_v`),
  `pi e tau inf nan`, and arithmetic and bit operators. Nothing else is evaluated: no calls,
  attributes, names or comprehensions. `MAX_EXPR_BITS` refuses `2**100000` and `1 << 10**9`
  before they are computed.
- `readings()`, `float_readings()` and `facts()` are plain functions returning
  `(label, value, colour)`, where the colour is a pair number or `"bold"`. That's so `--print`
  works without curses: they used to call `curses.color_pair` and crashed outside the window.
- The grid (`layout_bits`) picks the widest cell, 5 down to 1, with gaps between nibbles and
  bytes, that fits the window: 64 bits at 80 columns is 1 a bit. Bit numbers go on every bit
  when cells are 3 or wider, on each nibble's top bit at 2, and each byte's at 1, since narrower
  numbers run together. Left is the top bit; the cursor is a bit index (0 the lowest).
- The float view colours sign, exponent and mantissa. It shows the raw and unbiased exponent,
  the formula, the class (normal, subnormal, zero, infinity, quiet or signalling NaN), the exact
  decimal value (`Decimal(float)`), and the next float toward +∞. That's the bits minus one below
  zero, plus one above.

Testing: `calculator_tui.py bits --print` with `0xDEADBEEF` (−559,038,737 signed; −6.2598534e18 as a float), `3.14`
(exactly 3.1400001049041748046875 as single), `-w 8 -- -1`, and `"'😀'"` (U+1F600, F0 9F 98 80).
Call `evaluate` on the forbidden forms (`__import__('os')`, `(1).bit_length()`, `lambda`,
`2**100000`, `1/0`, `3.5 & 1`) and round-trip `from_float`/`to_float` at 16, 32 and 64 bits
through zero, −0, a subnormal, the largest finite value and infinity. In tmux, at 100×28 and
80×24 (`calculator_tui.py bits -w 8`): type `1 0 1 1` into 8 bits (176), then `< < ~ n` (193), `u` four times, `^` `0xF0`
(64), `w` through the widths, Enter `-2.5` (pass `-l --` to tmux so it isn't read as a flag).

## Interest

A compound interest calculator: five inputs, a results panel, and a stacked area graph of deposits
(blue) with interest on top (green). No network and nothing saved. It recalculates on every repaint,
which is cheap (at most 1200 months), and that is why the graph can follow a number as it is typed:
`App.current()` applies the unfinished `draft` to a copy of the values, and Esc just drops the draft.

- **Growth is at the equivalent monthly rate**, `(1 + r/n)^(n/12)`, whatever the compounding. Lump
  sums therefore match `P(1 + r/n)^(nt)` exactly, and monthly deposits at monthly compounding match
  the ordinary annuity formula; those are the checks to run after touching `project()`. Deposits
  land at month end. A real account on yearly compounding credits interest once a year, so its
  balance would climb in steps between those dates where this curve is smooth.
- **The graph is eighth-blocks, not braille**, because it needs two filled colours. A cell holding
  the top of the deposits is drawn with the deposits as foreground and the interest as background
  (`BOTH`). When the top of the balance falls in that same cell there is empty space above too, and
  a cell cannot show three things, so `area_cell()` paints it in whichever colour has the larger
  share. That leaves a kink under a cell tall where the interest band is still thin; it can't be
  removed, only moved.
- Rates can't go below 0, because the stack assumes the balance is never under the deposits.
- Amounts default to euros; `c` switches to dollars and back (`SYMBOLS`), and `--symbol` takes any
  other symbol, which then joins the cycle. It only changes the symbol: there is no exchange rate.
- ←→ change a field and also move the graph cursor, so Tab switches between the two. The graph is
  read a year at a time, or by the month up to `MONTH_STEP_YEARS`.

`project()`, `nudge()`, `nice_top()`, `area_cell()`, `tick_rows()` and the `fmt_*` helpers are pure.
Testing the curses half: a tmux pane plus `capture-pane -p`, at 66×20 (the minimum) and 80×24; run it
with `calculator_tui.py interest --start 1000000000000 --monthly 1000000000 --rate 100 --years 100 --compounding daily` for the
widest numbers. Text capture can't tell a `BOTH` cell from a filled one, so check colours with `-e`.
