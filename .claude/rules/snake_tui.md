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

Gold, berry and pepper only stay a while and blink before they go. Six modes:

- classic: the walls kill;
- wrap: the edges lead round;
- maze: `maze(level)` gives a new layout every 10 apples (counted over both snakes);
- portal: a world of rooms joined by portals, for one snake only (the menu plays it solo, the
  command line refuses `--versus`/`--duel`); see below;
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

## Portal mode

- **Rooms** (`Room`: walls, portals, food, apples eaten there) are made the first time you go
  through a portal to them, by `make_room(key, depth)`, from `Random(f"{seed}/{key}")`. The key is
  the way there ("0", "0.1", "0.1.0": which portal deeper of each room), so a seed gives the same
  world whatever order you explore it in. Depth 1 is open, 2–3 a `maze()` level, 4+ `corridors()`
  two cells wide (one from depth 8), with a maze level now and then (1 in 5). If a layout leaves no
  room for its portals, the room is open instead.
- `corridors()` is a random depth-first maze with every dead end opened into a neighbour (a snake
  can't turn round in one) and an eighth as many extra links, so it has loops.
- **Portals** (`Portal`: the way out, back or deeper, where it leads): each room has
  `PORTALS_AHEAD` deeper and, past the first, one back. `portal_spots()` puts them in a wall, or
  in an open cell against a wall or the edge that `simple()` says can close without cutting the
  room in two, with `RUN_UP` clear cells in front (3 or 2 if none has 5), as far apart as it can.
  A portal cell is not a wall (it's taken out of `walls`) and not road: `neighbours()` skips it,
  so food, flooding and the autopilot keep off it.
- The way back is always open; the ways deeper once `ROOM_APPLES` apples are eaten in the room;
  none while the snake is still coming out of one (`portal_open()`). A closed one kills.
- **Going through** (`travel()`): the snake comes out of the portal at the other end heading out
  of it, as one cell with `transit` cells still to come, one a step (the tail stays put till then,
  which the collision check and the autopilot both know; `Snake.length` counts them). A berry cuts
  those first. `busy` is the portal the tail is in, drawn in its colour. Rooms keep their food as
  you left it, and only the room you're in runs.
- Deeper is worth more: points × (3 + depth) / 4, `ROOM_BONUS` × depth for a new room, steps 3%
  faster a depth, and gold, berries and peppers a little more often (up to 40%).
- Scores rank by depth, then points (`entry["depth"]`). The panel has the room's apples, a map (a
  column a depth, the last ten; the way you came lit) and drops the food list under 32 rows.
- **The autopilot** heads for the nearest open portal deeper once a room is done, without the
  tail check (it leaves the room anyway). Its tail check takes the tail as fixed while in transit.

## The autopilot's tail check

A route to the food is taken if the snake could then still reach its tail with its body standing
still. That test alone can fail for ever, when a long snake's body would briefly close the only
gap (the bars layout does it), and the snake goes round in circles; portal mode showed it, since a
room then never gets its five apples. So once a snake has gone longer than the field's area
without eating (`Snake.hungry`), it also takes a route if `escapes()` says it could follow its
own body out, each cell free once the tail has passed it. Only then: used on every step, that
bolder test died far more in classic and wrap (and a "room enough to wait" shortcut was unsound:
a long strip along a wall passes it), so play is unchanged until a snake is stuck.

Testing: sweep `maze(level)` starts over every field size from 12×8 to 60×30, with one and two
snakes (in bounds, off the walls, on different rows), and check that a flood fill reaches every
open cell. Check that turning back is ignored, that classic ends at the wall, that wrap survives
30 steps into it, that zen cuts the tail on a bite, that a shed leaves skin and kills on contact,
that food never lands in a sealed pocket, and the two-snake cases: head on, into the body, into
the moving tail (lives), swapping places. Run the autopilot for 4,000 steps in every mode over a
dozen seeds, and versus (careful against slipping) over twenty. For portal mode, sweep its rooms
(depths 1–10 over the same field sizes: joined with the portals shut, the right count, run-ups
clear, the start lane clear), check its rules (a closed portal kills, an open one keeps the length
and shuts the rest while coming through, the way back returns to the room as left, the same seed
gives the same world), and run the autopilot through it over twenty seeds, checking it is never
on a wall or portal and never overlaps itself. In tmux with `HOME=<scratch>`, check the menu (←→
players), versus shed with `o`, duel with `w` and `Down` into the walls (the draw banner), a
resize before the first step, 50×16, and portal mode with `o` until it goes through a portal.
