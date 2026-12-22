---
paths:
  - "snake_tui.py"
---

# snake_tui.py

Snake on square cells (two characters wide), shaded from head to tail. Four foods:

- apple: grow by 1, 10 points;
- gold: grow by 2, 50 points;
- berry: shrink by 3, 5 points;
- pepper: faster for 60 steps, with points doubled.

Gold, berry and pepper only stay a while and blink before they go. Five modes:

- classic: the walls kill;
- wrap: the edges lead round;
- maze: `maze(level)` gives a new layout every 10 apples (counted over both snakes);
- shed: every `SHED_EVERY` apples a snake leaves everything behind its first `START_LEN` cells
  as skin (`Game.skin`, cell → snake index, drawn `▒▒` in that snake's tail colour), a wall for
  everyone, `SHED_POINTS` a cell;
- zen: a bite into your own tail cuts it off instead of ending the game (the other snake still kills).

Three ways to play (`PLAYERS`, `--versus`, `--duel`, ←→ in the menu): solo; versus, you against
the autopilot (`rival`); duel, two players on one keyboard (P1 `WASD`, P2 arrows and `hjkl`).
An autopilot (`o`) plays for you in solo and versus. The best ten solo scores per mode are kept
in `~/.local/state/snake_tui/scores.json` (with the field size, since fields now vary), but not
games the autopilot played or games of 0 points. Versus keeps won/lost/drawn per mode under the
`versus` key, not when you had the autopilot on. Duel only counts for the session.

- It is an original snake game in a long-public genre, not a copy of any one version. Its own
  foods, modes and look; keep it that way.
- `Game` has no screen and holds a list of `Snake`s (body, heading, turn queue, score). The
  single-snake attributes (`g.body`, `g.score`, `g.steer(name)`, `g.autopilot()`) still work and
  mean snake 0. Turns queue up (`TURN_QUEUE`), so two quick presses inside one step both count,
  and a turn straight back into the neck is dropped.
- **A step moves every snake at once.** `staying` maps every cell still occupied after the step
  (a body less its tail, unless that snake grows) to its snake, so the other snake's moving tail
  is free too; heads bound for the same cell both die, and two heads swapping places run into
  each other. If anyone crashes nobody moves, and the game is over: with two snakes the
  survivor wins, or with both down the one with more points (`winner()`, None for a draw).
- Food only goes on cells some head can still reach (`free_cells()` floods from the heads), so
  shed skin can't seal an apple away. The shed happens before the next apple is placed.
- Speed is `BASE_TICK`, faster by 2.5 ms per cell of the longest snake down to `FASTEST`, and
  divided by `PEPPER_SPEED` while anyone has a pepper. A pepper only doubles its eater's points.
- **The autopilot** (`autopilot(i, careful)`): a BFS to the nearest food (berries only once the
  snake is long), with the other snake's body in the way and the cells next to its head avoided.
  It takes that route only if a simulated snake that has eaten could still reach its own tail;
  otherwise the neighbour that keeps the tail reachable and clear of the other head, farthest
  from the food. In versus the rival is careless on `RIVAL_SLIP` of its steps (it goes straight
  for food without the tail check), which is what lets you beat it.
- **The field fills the window** beside the `PANEL_W` panel (`field_size()`), with no upper
  limit. A resize before the first step starts the game again at the new size; after that,
  shrinking the window under the field pauses with a message and `r` starts a new game that fits.
- Maze layouts leave every open cell joined to every other. `lanes()` picks each snake's start:
  the nearest spot with room for it and seven cells of road, rows weighing double, on separate
  rows for two snakes facing each other. The column moves too, because some widths leave no
  row clear at the usual one (the bars layout did that for 144 field sizes in the old code).

Testing: sweep `maze(level)` starts over every field size from 12×8 to 60×30, with one and two
snakes (in bounds, off the walls, on different rows), and check that a flood fill reaches every
open cell. Check that turning back is ignored, that classic ends at the wall, that wrap survives
30 steps into it, that zen cuts the tail on a bite, that a shed leaves skin and kills on contact,
that food never lands in a sealed pocket, and the two-snake cases: head on, into the body, into
the moving tail (lives), swapping places. Run the autopilot for 4,000 steps in every mode over a
dozen seeds, and versus (careful against slipping) over twenty. In tmux with `HOME=<scratch>`,
check the menu (←→ players), versus shed with `o`, duel with `w` and `Down` into the walls (the
draw banner), a resize before the first step, and 50×16.
