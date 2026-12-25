#!/usr/bin/env python3
"""Snake — steer a growing snake to the food without running into anything.

Square cells, a snake shaded from head to tail, and four kinds of food: apples to grow on, and
three that don't wait for long — gold for points, a berry that shrinks you, and a pepper that makes
you fast and doubles what you score while it lasts. Six ways to play:

- classic: the walls and your own tail are deadly
- wrap: leave by one edge and come back by the other
- maze: walls inside the field, a new layout every ten apples
- portal: a world of rooms; five apples open a room's portals, and each leads deeper, into
  tighter mazes, faster and worth more (on your own only)
- shed: every five apples your tail stays behind as a wall, and the field slowly closes in
- zen: your own tail can't kill you; biting it just cuts it off there

Alone, against the autopilot (versus), or two of you on one keyboard (duel: wasd and the arrows).
With two snakes the first to crash loses. The field fills the window.

Turns are buffered, so a quick left-then-up registers both. Press o and the snake plays itself:
the shortest way to the food that still leaves a way back to its tail, or the long way round when
there isn't one. The best scores of each mode are kept (~/.local/state/snake_tui/scores.json),
and so is the count of games won and lost against the autopilot.
"""

import argparse
import colorsys
import curses
import json
import locale
import os
import random
import tempfile
import time
from collections import deque

MODES = ("classic", "wrap", "maze", "portal", "shed", "zen")
PLAYERS = ("solo", "versus", "duel")
NAMES = {"solo": ("you",), "versus": ("you", "rival"), "duel": ("P1", "P2")}
PANEL_W = 24                            # the column of numbers beside the field
MIN_W, MIN_H = 50, 16
START_LEN = 4
BASE_TICK = 0.13                        # seconds a step at the start
FASTEST = 0.055
PEPPER_SPEED = 1.6
TURN_QUEUE = 3
SHED_EVERY = 5                          # shed mode: apples between sheds
SHED_POINTS = 2                         # for each cell of skin left behind
ROOM_APPLES = 5                         # portal mode: apples that open a room's portals
PORTALS_AHEAD = 2                       # portals in each room that lead deeper
RUN_UP = 5                              # clear cells in front of a portal, where you come out
ROOM_BONUS = 25                         # points for each new room, times its depth
RIVAL_SLIP = 0.1                        # chance a step that the rival goes for food without checking it can get out
SCORES_PATH = os.path.expanduser("~/.local/state/snake_tui/scores.json")
FOODS = {  # kind: (points, ticks it stays — 0 for always, chance it appears after an apple, colour)
    "apple": (10, 0, 1.0, 196),
    "gold": (50, 45, 0.12, 220),
    "berry": (5, 70, 0.08, 135),
    "pepper": (15, 55, 0.08, 208),
}
EIGHT = {"apple": 1, "gold": 3, "berry": 5, "pepper": 3}
DIRS = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}
WASD = {ord("w"): "up", ord("s"): "down", ord("a"): "left", ord("d"): "right"}
ARROWS = {curses.KEY_UP: "up", curses.KEY_DOWN: "down", curses.KEY_LEFT: "left", curses.KEY_RIGHT: "right",
          ord("k"): "up", ord("j"): "down", ord("h"): "left", ord("l"): "right"}


def maze(level, w, h):
    """Walls for a maze level: a few layouts that come round again."""
    walls = set()
    kind = (level - 1) % 5
    cx, cy = w // 2, h // 2
    if kind == 0:                       # a box with a gap in each side
        for x in range(3, w - 3):
            if abs(x - cx) > 2:
                walls |= {(x, 3), (x, h - 4)}
        for y in range(3, h - 3):
            if abs(y - cy) > 2:
                walls |= {(3, y), (w - 4, y)}
    elif kind == 1:                     # a cross
        for x in range(4, w - 4):
            if abs(x - cx) > 1:
                walls.add((x, cy))
        for y in range(3, h - 3):
            if abs(y - cy) > 1:
                walls.add((cx, y))
    elif kind == 2:                     # bars from alternating sides
        for i, x in enumerate(range(5, w - 4, 6)):
            ys = range(0, h - 6) if i % 2 == 0 else range(6, h)
            walls |= {(x, y) for y in ys}
    elif kind == 3:                     # four rooms with doors
        for x in range(w):
            if x not in (cx - 8, cx + 8) and not (cx - 1 <= x <= cx + 1):
                walls.add((x, cy))
        for y in range(h):
            if y not in (cy - 5, cy + 5) and not (cy - 1 <= y <= cy + 1):
                walls.add((cx, y))
    else:                               # pillars
        for x in range(4, w - 3, 5):
            for y in range(3, h - 2, 4):
                walls |= {(x, y), (x + 1, y), (x, y + 1), (x + 1, y + 1)}
    return {(x, y) for x, y in walls if 0 <= x < w and 0 <= y < h}


def corridors(w, h, width, rng):
    """Walls for a maze of corridors `width` cells wide, with no dead ends, since a snake can't
    turn round in one, and a few extra loops. Every open cell joins every other."""
    p = width + 1
    nx, ny = max(2, (w + 1) // p), max(2, (h + 1) // p)

    def span(i, n, size):               # the last row or column of rooms takes what's left over
        return range(i * p, size if i == n - 1 else i * p + width)

    opened, links, degree = set(), set(), {}
    for i in range(nx):
        for j in range(ny):
            opened |= {(x, y) for x in span(i, nx, w) for y in span(j, ny, h)}

    def link(a, b):
        links.add(frozenset((a, b)))
        for c in (a, b):
            degree[c] = degree.get(c, 0) + 1
        (i, j), (k, _) = sorted((a, b))
        if k == i + 1:
            opened.update((i * p + width, y) for y in span(j, ny, h))
        else:
            opened.update((x, j * p + width) for x in span(i, nx, w))

    def around(c):
        i, j = c
        return [(a, b) for a, b in ((i + 1, j), (i - 1, j), (i, j + 1), (i, j - 1)) if 0 <= a < nx and 0 <= b < ny]

    first = (rng.randrange(nx), rng.randrange(ny))
    seen, stack = {first}, [first]
    while stack:                        # a random depth-first tree
        fresh = [c for c in around(stack[-1]) if c not in seen]
        if not fresh:
            stack.pop()
            continue
        c = rng.choice(fresh)
        link(stack[-1], c)
        seen.add(c)
        stack.append(c)
    cells = sorted(seen)
    rng.shuffle(cells)
    for c in cells:                     # every dead end opens into a neighbour, another dead end if it can
        if degree.get(c, 0) == 1:
            shut = [n for n in around(c) if frozenset((c, n)) not in links]
            if shut:
                ends = [n for n in shut if degree.get(n, 0) == 1]
                link(c, rng.choice(ends or shut))
    for _ in range(nx * ny // 8):
        c = rng.choice(cells)
        shut = [n for n in around(c) if frozenset((c, n)) not in links]
        if shut:
            link(c, rng.choice(shut))
    return {(x, y) for x in range(w) for y in range(h)} - opened


RING = ((-1, -1), (0, -1), (1, -1), (1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0))


def simple(c, opened):
    """Whether closing cell c leaves its open neighbours joined around it, so nothing is cut off."""
    ring = [opened((c[0] + dx, c[1] + dy)) for dx, dy in RING]
    if all(ring):
        return True
    runs = 0
    for k in range(8):                  # each run of open cells round the ring, which joins its cells
        if ring[k] and not ring[k - 1]:
            j = k
            while ring[j % 8]:
                j += 1
            runs += any(i % 2 for i in range(k, j))     # odd places are c's four sides
    return runs <= 1


def portal_spots(w, h, walls, n, rng, avoid=frozenset()):
    """n places for portals as (cell, the way out), far apart: in a wall, or an open cell against
    one that can be closed without cutting the room in two, with RUN_UP clear cells in front (fewer
    if the room has no such place). None if there aren't n."""
    def opened(c):
        return 0 <= c[0] < w and 0 <= c[1] < h and c not in walls

    cells = [(x, y) for y in range(h) for x in range(w) if (x, y) not in avoid]
    for run in (RUN_UP, 3, 2):
        spots = []
        for c in cells:
            for d in DIRS.values():
                if opened(c) and opened((c[0] - d[0], c[1] - d[1])):
                    continue
                if all(opened((c[0] + d[0] * k, c[1] + d[1] * k)) for k in range(1, run + 1)):
                    spots.append((c, d))
        rng.shuffle(spots)
        chosen = []
        while len(chosen) < n:
            taken = {c for c, _ in chosen}
            roads = {(c[0] + d[0] * k, c[1] + d[1] * k) for c, d in chosen for k in range(1, run + 1)}

            def fits(spot):
                c, d = spot
                if c in taken or c in roads or any((c[0] + d[0] * k, c[1] + d[1] * k) in taken for k in range(1, run + 1)):
                    return False
                return not opened(c) or simple(c, lambda q: opened(q) and q not in taken)

            pool = [spot for spot in spots if fits(spot)]
            if not pool:
                break
            if chosen:                  # the farthest from the others
                pool = [max(pool, key=lambda spot: min(abs(spot[0][0] - x) + abs(spot[0][1] - y) for x, y in taken))]
            chosen.append(pool[0])
        if len(chosen) == n:
            return chosen
    return None


class Room:
    """A room of portal mode: its walls, its portals (cell -> Portal), its food, kept as you left
    it, and how many apples you've eaten there."""

    def __init__(self, key, depth, walls):
        self.key, self.depth, self.walls = key, depth, walls
        self.portals, self.food = {}, {}
        self.eaten = 0


class Portal:
    """A way out of a room: you come out of the one at the other end heading `dir`. A portal
    deeper leads nowhere yet until you first go through it."""

    def __init__(self, d, back=False, index=0, dest=None, cell=None):
        self.dir, self.back, self.index = d, back, index
        self.dest, self.cell = dest, cell           # the room it leads to and the portal there


class Snake:
    """One snake: its cells (the head is body[0]), its heading, the turns queued up and its score."""

    def __init__(self, name, body, d):
        self.name = name
        self.body = deque(body)
        self.dir = d
        self.turns = deque()
        self.grow = self.score = self.apples = self.pepper = self.bitten = self.shed = 0
        self.transit = 0                # portal mode: cells still to come out of the portal
        self.hungry = 0                 # steps since it last ate
        self.alive, self.cause = True, ""

    @property
    def head(self):
        return self.body[0]

    @property
    def length(self):
        return len(self.body) + self.transit

    def own(self):
        return "your" if self.name == "you" else "its"

    def steer(self, name):
        """Queues a turn; one straight back into the neck is ignored."""
        d = DIRS[name]
        last = self.turns[-1] if self.turns else self.dir
        if d == last or (d[0] == -last[0] and d[1] == -last[1]):
            return
        if len(self.turns) < TURN_QUEUE:
            self.turns.append(d)


class Game:
    """The field and everything on it, with no screen. One snake, or two that share the food and
    can run into each other; a game is over as soon as any snake dies."""

    def __init__(self, mode, w, h, seed=None, names=("you",)):
        self.mode, self.w, self.h, self.names = mode, w, h, tuple(names)
        self.rng = random.Random(seed)
        self.level = 1
        self.walls = maze(1, w, h) if mode == "maze" else set()
        self.skin = {}                  # shed mode: cell -> index of the snake that left it there
        self.portals, self.room, self.busy, self.note = {}, None, None, None
        if mode == "portal":
            self.seed = seed if seed is not None else random.randrange(1 << 30)
            avoid = set()
            for body, d in self.lanes():
                avoid |= set(body) | {(body[0][0] + d[0] * k, body[0][1] + d[1] * k) for k in range(1, 8)}
            self.rooms, self.order = {}, []
            self.go(self.make_room("0", 1, avoid=avoid))
            self.deepest = 1
            self.note = [f"{ROOM_APPLES} apples open the portals", 40]
        self.start()
        if self.room:
            self.room.food = self.food

    # -- portal mode --

    def make_room(self, key, depth, parent=None, avoid=frozenset()):
        """A room, the same every time for a seed and a place in the world: open at depth 1, a maze
        level at 2 and 3, and corridors from 4 on, two cells wide and then one from depth 8, with
        now and then a maze level between. `parent` is (room, portal cell) the way back leads to."""
        rr = random.Random(f"{self.seed}/{key}")
        if depth == 1:
            walls = set()
        elif depth <= 3 or rr.random() < 0.2:
            walls = maze(rr.randint(1, 5), self.w, self.h)
        else:
            walls = corridors(self.w, self.h, 2 if depth < 8 else 1, rr)
        n = PORTALS_AHEAD + (1 if parent else 0)
        spots = portal_spots(self.w, self.h, walls, n, rr, avoid)
        if spots is None:               # a field too small for this layout's portals
            walls = set()
            spots = portal_spots(self.w, self.h, walls, n, rr, avoid)
        room = Room(key, depth, walls - {cell for cell, _ in spots})     # one in a wall replaces it
        for k, (cell, d) in enumerate(spots):
            if parent and k == 0:
                room.portals[cell] = Portal(d, back=True, dest=parent[0], cell=parent[1])
            else:
                room.portals[cell] = Portal(d, index=k - (1 if parent else 0))
        self.rooms[key] = room
        return room

    def go(self, room):
        if room.key not in self.order:
            self.order.append(room.key)
        self.room, self.walls, self.portals, self.food = room, room.walls, room.portals, room.food

    def portal_open(self, s, p):
        """The way back is always open, the ways on once the room's apples are eaten; none while
        the snake is still coming out of one."""
        return s.transit == 0 and (p.back or self.room.eaten >= ROOM_APPLES)

    def travel(self, s, cell):
        """The head goes into the portal at `cell` and comes out in the room it leads to, heading
        out of the portal there; the rest follows a cell a step."""
        p = self.portals[cell]
        length, here = s.length, self.room
        first = p.dest is None
        if first:
            room = self.make_room(f"{here.key}.{p.index}", here.depth + 1, parent=(here.key, cell))
            p.dest, p.cell = room.key, next(c for c, q in room.portals.items() if q.back)
        self.go(self.rooms[p.dest])
        q = self.portals[p.cell]
        mouth = (p.cell[0] + q.dir[0], p.cell[1] + q.dir[1])
        s.body, s.dir, s.transit = deque([mouth]), q.dir, length - 1
        s.turns.clear()
        self.busy = p.cell
        depth = self.room.depth
        if first:
            s.score += ROOM_BONUS * depth
            self.deepest = max(self.deepest, depth)
            self.note = [f"depth {depth} · +{ROOM_BONUS * depth}", 30]
        else:
            self.note = [f"depth {depth}", 20]
        food = self.food.pop(mouth, None)
        if food:
            self.eat(s, food[0])
        if not any(k == "apple" for k, _ in self.food.values()):
            self.place_food("apple")

    def start(self, keep=None):
        """The snakes at their starting places and one apple; `keep` is [(score, apples)] to carry
        over to a new maze level."""
        self.snakes = [Snake(name, body, d) for name, (body, d) in zip(self.names, self.lanes())]
        for s, (score, apples) in zip(self.snakes, keep or []):
            s.score, s.apples = score, apples
        self.food = {}                  # (x, y) -> [kind, ticks left]
        self.steps = 0
        self.over = False
        self.place_food("apple")

    def lanes(self):
        """([cells], heading) for each snake: one on a row near the middle heading right, or two
        facing each other on rows a third of the way in from top and bottom."""
        w, h = self.w, self.h
        x0 = max(START_LEN, w // 4)
        plans = [(h // 2, x0, 1)] if len(self.names) == 1 else [(h // 3, x0, 1), (h - 1 - h // 3, w - 1 - x0, -1)]
        out, used = [], set()
        for goal, x, step in plans:
            # the nearest spot with room, rows counting double: some maze bars leave no row clear
            # at the usual column, so the column moves too
            spots = sorted(((xx, yy) for yy in range(h) for xx in range(w) if yy not in used),
                           key=lambda p: (2 * abs(p[1] - goal) + abs(p[0] - x), p))
            x, y = next((p for p in spots if self.lane_free(*p, step)), (x, goal))
            used.add(y)
            out.append(([(x - step * i, y) for i in range(START_LEN)], (step, 0)))
        return out

    def lane_free(self, x, y, step):
        """Room for the snake and a little road ahead of it."""
        return all(0 <= cx < self.w and (cx, y) not in self.walls
                   for cx in range(x - step * (START_LEN - 1), x + step * 7, step))

    # one snake's numbers, for the single-player screens and older callers

    @property
    def snake(self):
        return self.snakes[0]

    @property
    def body(self):
        return self.snake.body

    @property
    def head(self):
        return self.snake.head

    @property
    def score(self):
        return self.snake.score

    @property
    def apples(self):
        return self.snake.apples

    @property
    def dir(self):
        return self.snake.dir

    @property
    def turns(self):
        return self.snake.turns

    @property
    def cause(self):
        return self.snake.cause

    def steer(self, name, i=0):
        self.snakes[i].steer(name)

    def living(self):
        return [s for s in self.snakes if s.alive]

    def winner(self):
        """The index of the snake that won a two-snake game, or None for a draw: the one still
        alive, or if both crashed on the same step, the one with more points."""
        alive = [i for i, s in enumerate(self.snakes) if s.alive]
        if len(alive) == 1:
            return alive[0]
        a, b = (s.score for s in self.snakes)
        return None if a == b else (0 if a > b else 1)

    def free_cells(self):
        """Where food can go: empty cells a snake can still get to, which in shed mode is not all."""
        heads = [s.head for s in self.living()]
        reach = self.reachable(heads) if heads else {(x, y) for x in range(self.w) for y in range(self.h)}
        taken = {c for s in self.living() for c in s.body} | set(self.food)
        return sorted(c for c in reach if c not in taken)

    def reachable(self, starts):
        seen, queue = set(starts), deque(starts)
        while queue:
            for _, nxt in self.neighbours(queue.popleft()):
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        return seen

    def place_food(self, kind):
        cells = self.free_cells()
        if cells:
            life = FOODS[kind][1]
            self.food[self.rng.choice(cells)] = [kind, life]

    def interval(self):
        alive = self.living() or self.snakes
        t = BASE_TICK - 0.0025 * (max(s.length for s in alive) - START_LEN)
        if self.room:
            t *= 0.97 ** (self.room.depth - 1)
        t = max(FASTEST, t)
        return t / PEPPER_SPEED if any(s.pepper for s in alive) else t

    def next_cell(self, cell, d):
        x, y = cell[0] + d[0], cell[1] + d[1]
        if self.mode in ("wrap", "zen"):
            x, y = x % self.w, y % self.h
        return x, y

    def step(self):
        if self.over:
            return
        self.steps += 1
        for s in self.living():
            if s.turns:
                s.dir = s.turns.popleft()
        moves = {i: self.next_cell(s.head, s.dir) for i, s in enumerate(self.snakes) if s.alive}
        staying = {}                    # cell -> the snake still there after this step: a tail moves on unless it
        #                                 grows or is still coming out of a portal
        for i, s in enumerate(self.snakes):
            if s.alive:
                cells = list(s.body)
                for c in (cells if s.grow or s.transit else cells[:-1]):
                    staying[c] = i
        for i, cell in moves.items():
            s = self.snakes[i]
            if not (0 <= cell[0] < self.w and 0 <= cell[1] < self.h):
                self.die(s, "hit the wall")
            elif cell in self.walls:
                self.die(s, "ran into the maze")
            elif cell in self.portals:
                if not self.portal_open(s, self.portals[cell]):
                    self.die(s, f"went in before {s.own()} tail was out" if s.transit else "hit a closed portal")
            elif cell in self.skin:
                j = self.skin[cell]
                self.die(s, f"ran into {s.own()} old skin" if j == i else f"ran into {self.snakes[j].name}'s old skin")
            elif cell in staying and staying[cell] != i:
                self.die(s, f"ran into {self.snakes[staying[cell]].name}")
            elif cell in staying and self.mode != "zen":
                self.die(s, f"bit {s.own()} own tail")
        if len(moves) == 2:
            (i, a), (j, b) = moves.items()
            if a == b:
                for k in (i, j):
                    self.die(self.snakes[k], "met the other head on")
        if self.over:
            return                      # nobody moves on the step somebody crashed
        for i, cell in moves.items():
            s = self.snakes[i]
            if cell in self.portals:
                self.travel(s, cell)
                continue
            if cell in staying:         # zen: cut the tail off at the bite and carry on
                body = list(s.body)
                lost = len(body) - body.index(cell)
                for _ in range(lost):
                    s.body.pop()
                s.bitten += lost
            s.body.appendleft(cell)
            s.hungry += 1
            if s.transit:               # another cell out of the portal
                s.transit -= 1
            elif s.grow:
                s.grow -= 1
            else:
                s.body.pop()
            food = self.food.pop(cell, None)
            if food:
                self.eat(s, food[0])
        for pos in list(self.food):
            kind, left = self.food[pos]
            if left:
                if left == 1:
                    del self.food[pos]
                else:
                    self.food[pos][1] = left - 1
        for s in self.living():
            if s.pepper:
                s.pepper -= 1
        if self.note:
            self.note[1] -= 1
            if self.note[1] <= 0:
                self.note = None

    def eat(self, s, kind):
        s.hungry = 0
        depth = self.room.depth if self.room else 1
        s.score += FOODS[kind][0] * (3 + depth) // 4 * (2 if s.pepper else 1)
        if kind == "apple":
            s.grow += 1
            s.apples += 1
            if self.room:
                self.room.eaten += 1
                if self.room.eaten == ROOM_APPLES:
                    self.note = ["the portals are open", 30]
            if self.mode == "shed" and s.apples % SHED_EVERY == 0:
                self.shed(s)            # before the next apple, so it isn't put where nobody can get
            if self.mode == "maze" and sum(x.apples for x in self.snakes) % 10 == 0:
                self.next_level()
                return
            self.place_food("apple")
            for extra in ("gold", "berry", "pepper"):
                chance = min(0.4, FOODS[extra][2] * (1 + 0.15 * (depth - 1)))
                if extra not in (k for k, _ in self.food.values()) and self.rng.random() < chance:
                    self.place_food(extra)
        elif kind == "gold":
            s.grow += 2
        elif kind == "berry":
            lose = max(0, min(3, s.length - 3))
            cut = min(lose, s.transit)      # what hasn't come out of the portal goes first
            s.transit -= cut
            for _ in range(lose - cut):
                s.body.pop()
        elif kind == "pepper":
            s.pepper = 60

    def shed(self, s):
        """Shed mode: everything behind the first START_LEN cells stays where it is, as a wall."""
        i = self.snakes.index(s)
        while len(s.body) > START_LEN:
            self.skin[s.body.pop()] = i
            s.shed += 1
            s.score += SHED_POINTS

    def next_level(self):
        self.level += 1
        self.walls = maze(self.level, self.w, self.h)
        self.start([(s.score, s.apples) for s in self.snakes])

    def die(self, s, cause):
        if s.alive:
            s.alive, s.cause = False, cause
        self.over = True

    # -- the snake that plays itself --

    def neighbours(self, cell):
        for d in DIRS.values():
            x, y = cell[0] + d[0], cell[1] + d[1]
            if self.mode in ("wrap", "zen"):
                x, y = x % self.w, y % self.h
            if (0 <= x < self.w and 0 <= y < self.h and (x, y) not in self.walls and (x, y) not in self.skin
                    and (x, y) not in self.portals):
                yield d, (x, y)

    def path(self, start, goals, blocked):
        """Shortest path from start to any goal, as a list of cells, or None. A portal is never on
        the way, only at the end of it, if it is a goal."""
        gates = [c for c in goals if c in self.portals]
        prev, queue = {start: None}, deque([start])
        while queue:
            cur = queue.popleft()
            if cur in goals and cur != start:
                out = []
                while cur != start:
                    out.append(cur)
                    cur = prev[cur]
                return out[::-1]
            for _, nxt in self.neighbours(cur):
                if nxt not in prev and nxt not in blocked:
                    prev[nxt] = cur
                    queue.append(nxt)
            for gate in gates:
                if gate not in prev and abs(gate[0] - cur[0]) + abs(gate[1] - cur[1]) == 1:
                    prev[gate] = cur
                    queue.append(gate)
        return None

    def autopilot(self, i=0, careful=True):
        """The turn snake `i` makes on its own: to the food if it can still get back to its tail
        afterwards, otherwise after its tail, the long way. The other snake is in the way, and the
        cells next to its head are kept clear when there is a choice. A careless step goes
        straight for the food without that check."""
        s = self.snakes[i]
        body = list(s.body)
        others, near = set(), set()
        for j, o in enumerate(self.snakes):
            if j != i and o.alive:
                others |= set(o.body)
                near |= {c for _, c in self.neighbours(o.head)}
        wanted = {p for p, (k, _) in self.food.items() if k != "berry" or len(body) > 12}
        blocked = set(body[:-1]) | others
        exits = {c for c, p in self.portals.items() if not p.back and self.portal_open(s, p)}
        if exits:                       # portal mode, room done: on, deeper
            route = self.path(s.head, exits, blocked | near)
            if route:
                return self.dir_to(s, route[0])
        route = self.path(s.head, wanted, blocked | near)
        if route:
            if not careful:
                return self.dir_to(s, route[0])
            sim, left = deque(body), s.transit
            for cell in route:
                sim.appendleft(cell)
                if left:                # the tail stays put while the rest comes out of a portal
                    left -= 1
                else:
                    sim.pop()
            sim.append(body[-1])            # it grows on the food
            if self.path(sim[0], {sim[-1]}, set(list(sim)[1:-1]) | others) is not None:
                return self.dir_to(s, route[0])
            if s.hungry > self.w * self.h and self.escapes(sim, others, s.grow + left):
                return self.dir_to(s, route[0])     # going round in circles: a bolder test
        options = []
        for d, cell in self.neighbours(s.head):
            if cell in blocked:
                continue
            sim = deque(body)
            sim.appendleft(cell)
            if not s.transit:
                sim.pop()
            tail_ok = self.path(cell, {sim[-1]}, set(list(sim)[1:-1]) | others) is not None
            far = len(self.path(cell, wanted, set(list(sim)[:-1]) | others) or []) if wanted else 0
            clear = cell not in near
            options.append((tail_ok and clear, tail_ok, clear, far, d))
        if not options:
            return s.dir
        options.sort(key=lambda o: o[:4], reverse=True)
        return options[0][4]

    def escapes(self, sim, others, hold=0):
        """Whether a snake whose cells are `sim` can follow its body out: each of its cells is free
        once the tail has passed it, `hold` steps later if the tail waits (growing, or coming out of
        a portal). Kinder than asking for a way to the tail with the body standing still, which a
        long snake can fail for ever when its body would briefly close the only gap, and goes round
        in circles; but bolder, so it is only asked once the snake has gone that long unfed."""
        n = len(sim)
        free_at = {c: n - k + hold for k, c in enumerate(sim)}
        dist, queue = {sim[0]: 0}, deque([sim[0]])
        while queue:
            cur = queue.popleft()
            for _, nxt in self.neighbours(cur):
                if nxt in dist or nxt in others:
                    continue
                if nxt in free_at:
                    if free_at[nxt] <= dist[cur] + 1:
                        return True     # it gets there after the tail has left: on round its own trail
                    continue
                dist[nxt] = dist[cur] + 1
                queue.append(nxt)
        return False

    def dir_to(self, s, cell):
        for d in DIRS.values():
            if self.next_cell(s.head, d) == cell:
                return d
        return s.dir


# -- scores --

def load_scores():
    try:
        with open(SCORES_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_scores(scores):
    try:
        os.makedirs(os.path.dirname(SCORES_PATH), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(SCORES_PATH), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(scores, f, indent=1)
        os.replace(tmp, SCORES_PATH)
    except OSError:
        pass


def save_score(game, autopilot):
    """Files a finished one-snake game (not one the autopilot played); returns its place, or None."""
    s = game.snake
    if autopilot or s.score == 0:
        return None
    scores = load_scores()
    table = scores.setdefault(game.mode, [])
    entry = {"score": s.score, "length": s.length, "apples": s.apples, "level": game.level,
             "field": f"{game.w}×{game.h}", "date": time.strftime("%Y-%m-%d %H:%M")}
    if game.room:
        entry["depth"] = game.deepest
    table.append(entry)
    table.sort(key=lambda e: (-e.get("depth", 0), -e["score"]))
    del table[10:]
    place = table.index(entry) + 1 if entry in table else None
    write_scores(scores)
    return place


def tally(mode):
    """{won, lost, drawn} against the autopilot in a mode."""
    t = load_scores().get("versus", {}).get(mode)
    return {k: (t or {}).get(k, 0) for k in ("won", "lost", "drawn")}


def file_versus(mode, result):
    scores = load_scores()
    versus = scores.setdefault("versus", {})
    versus[mode] = tally(mode) | {result: tally(mode)[result] + 1}
    write_scores(scores)


def best(mode):
    e = best_entry(mode)
    return e["score"] if e else None


def best_entry(mode):
    table = load_scores().get(mode) or []
    return table[0] if table else None


# -- the window --

class App:
    def __init__(self, stdscr, args):
        self.s = stdscr
        self.mode, self.players = args.mode, args.players
        self.args = args
        self.game = None
        self.auto = args.auto
        self.paused = False
        self.place = None
        self.result = None              # two snakes: the winner's index, None for a draw
        self.filed = False
        self.duel = [0, 0, 0]           # this session: P1's wins, P2's, draws
        self.slips = random.Random()
        self.gradients, self.heads = [], []     # per snake
        self.food_attr = {}

    def put(self, y, x, text, attr=0):
        h, w = self.s.getmaxyx()
        if y < 0 or y >= h or x < 0 or x >= w:
            return
        text = text[:max(0, w - x - (1 if y == h - 1 else 0))]
        try:
            self.s.addstr(y, x, text, attr)
        except curses.error:
            pass

    def field_size(self):
        """As many cells as the window holds beside the panel, two columns to a cell."""
        h, w = self.s.getmaxyx()
        return max(12, (w - 2 - PANEL_W) // 2), max(8, h - 2)

    def new_game(self):
        self.game = Game(self.mode, *self.field_size(), names=NAMES[self.players])
        self.paused = False
        self.place = self.result = None
        self.filed = False
        self.due = time.monotonic() + 0.6           # a moment to see where you are

    def drivers(self):
        """The snakes the autopilot steers."""
        if self.players == "duel":
            return []
        return ([0] if self.auto else []) + ([1] if self.players == "versus" else [])

    # -- drawing --

    def draw(self):
        s = self.s
        s.erase()
        h, w = s.getmaxyx()
        if w < MIN_W or h < MIN_H:
            self.put(0, 0, f"window too small — needs {MIN_W}×{MIN_H}", curses.color_pair(1))
            s.refresh()
            return
        g = self.game
        fw = g.w * 2 + 2
        if w < fw or h < g.h + 2:            # shrunk below the field mid-game: hold it there
            self.paused = True
            self.put(0, 0, f"window smaller than the field ({fw}×{g.h + 2}):", curses.color_pair(3))
            self.put(1, 0, "make it bigger, or r for a new game", curses.color_pair(3))
            s.refresh()
            return
        panel = w >= fw + PANEL_W
        x0 = max(0, (w - fw - (PANEL_W if panel else 0)) // 2)
        y0 = max(0, (h - g.h - 2) // 2)
        dim = curses.color_pair(8)
        self.put(y0, x0, "╭" + "─" * (g.w * 2) + "╮", dim)
        side = "┆" if g.mode in ("wrap", "zen") else "│"     # open edges look open
        for r in range(g.h):
            self.put(y0 + 1 + r, x0, side, dim)
            self.put(y0 + 1 + r, x0 + 1 + g.w * 2, side, dim)
        self.put(y0 + 1 + g.h, x0, "╰" + "─" * (g.w * 2) + "╯", dim)
        if g.mode in ("wrap", "zen"):
            self.put(y0, x0 + 1, "┄" * (g.w * 2), dim)
            self.put(y0 + 1 + g.h, x0 + 1, "┄" * (g.w * 2), dim)
        for y in range(g.h):
            self.put(y0 + 1 + y, x0 + 1, " ·" * g.w, curses.color_pair(8))
        for x, y in g.walls:
            self.put(y0 + 1 + y, x0 + 1 + x * 2, "▓▓", dim)
        for (x, y), i in g.skin.items():
            self.put(y0 + 1 + y, x0 + 1 + x * 2, "▒▒", self.gradients[i][-1] | curses.A_DIM)
        blink = int(time.monotonic() * 4) % 2
        for cell, p in g.portals.items():
            if cell == g.busy and g.snake.transit:
                text, attr = "()", self.gradients[0][-1] | curses.A_BOLD      # the tail still coming out
            elif g.portal_open(g.snake, p):
                text, attr = "()", curses.color_pair(6 if p.back else 5) | curses.A_BOLD
            else:
                text, attr = "[]", dim
            self.put(y0 + 1 + cell[1], x0 + 1 + cell[0] * 2, text, attr)
        if g.note and len(g.note[0]) + 2 <= g.w * 2:
            note = f" {g.note[0]} "
            self.put(y0, x0 + 1 + (g.w * 2 - len(note)) // 2, note, curses.color_pair(3) | curses.A_BOLD)
        for (x, y), (kind, left) in g.food.items():
            if left and left < 12 and blink:
                continue                        # about to go
            self.put(y0 + 1 + y, x0 + 1 + x * 2, "◖◗", self.food_attr[kind])
        for si, snake in enumerate(g.snakes):
            gradient = self.gradients[si]
            n = len(snake.body)
            for i, (x, y) in enumerate(reversed(snake.body)):
                k = n - 1 - i
                if not snake.alive:
                    attr = curses.color_pair(1) | (curses.A_BOLD if blink else 0)
                elif k == 0:
                    attr = self.heads[si] | curses.A_BOLD
                else:
                    attr = gradient[min(len(gradient) - 1, k * len(gradient) // max(8, n))]
                self.put(y0 + 1 + y, x0 + 1 + x * 2, "██", attr)
        if self.paused or g.over:
            lines = ["paused", "", "space to go on"] if self.paused else self.banner(g)
            top = y0 + 1 + (g.h - len(lines)) // 2
            for i, line in enumerate(lines):
                self.put(top + i, x0 + 1 + max(0, (g.w * 2 - len(line) - 2) // 2), f" {line} ",
                         curses.color_pair(3) | curses.A_BOLD | curses.A_REVERSE)
        if panel:
            self.draw_panel(y0, x0 + fw + 2, g)
        s.refresh()

    def banner(self, g):
        if len(g.snakes) == 1:
            points = f"{g.score:,} points" + (f" · depth {g.deepest}" if g.room else "")
            return [g.cause, points, "a new best!" if self.place == 1 else
                    f"#{self.place} of your best" if self.place else "", "", "r again · m modes"]
        r = self.result
        name = g.snakes[r].name if r is not None else None
        head = "a draw" if r is None else "you win!" if name == "you" else f"{name} wins!"
        lines = [head, ""] + [f"{s.name} {s.cause}" for s in g.snakes if not s.alive]
        lines.append(" · ".join(f"{s.name} {s.score:,}" for s in g.snakes))
        record = self.record()
        if record:
            lines.append(record)
        return lines + ["", "r again · m modes"]

    def record(self):
        """Wins and losses: against the autopilot in this mode, or between the two of you today."""
        if self.players == "versus":
            t = tally(self.mode)
            return f"you {t['won']} – {t['lost']} rival" + (f" · {t['drawn']} drawn" if t["drawn"] else "")
        if self.players == "duel":
            a, b, drawn = self.duel
            return f"P1 {a} – {b} P2" + (f" · {drawn} drawn" if drawn else "")
        return ""

    def draw_panel(self, y, x, g):
        dim = curses.color_pair(8)
        what = g.mode + (f" · level {g.level}" if g.mode == "maze" else f" · depth {g.room.depth}" if g.room else "")
        rows = [("snake", curses.color_pair(2) | curses.A_BOLD),
                (what + ("" if self.players == "solo" else f" · {self.players}"), curses.color_pair(6)), ("", 0)]
        if self.players == "solo":
            s, b = g.snake, best_entry(g.mode)
            mark = "—" if not b else f"depth {b['depth']} · {b['score']:,}" if "depth" in b else f"{b['score']:,}"
            rows += [(f"score   {s.score:,}", curses.A_BOLD), (f"length  {s.length}", 0),
                     (f"apples  {s.apples}", 0), (f"best    {mark}", dim)]
            if g.room:
                rows += self.portal_rows(g)
            if g.mode == "zen" and s.bitten:
                rows.append((f"bitten  {s.bitten}", dim))
            if g.mode == "shed" and s.shed:
                rows.append((f"shed    {s.shed}", dim))
            if s.pepper:
                rows.append((f"PEPPER ×2  {s.pepper}", curses.color_pair(3) | curses.A_BOLD))
        else:
            for i, s in enumerate(g.snakes):
                rows.append((f"██ {s.name:<6}{s.score:>8,}", self.heads[i] | curses.A_BOLD))
                extra = f" · shed {s.shed}" if g.mode == "shed" else f" · {s.apples} apples"
                rows.append((f"   length {len(s.body)}{extra}", dim))
                if s.pepper:
                    rows.append((f"   PEPPER ×2  {s.pepper}", curses.color_pair(3) | curses.A_BOLD))
            rows.append((self.record(), dim))
        if self.auto and self.players != "duel":
            rows.append(("autopilot on", curses.color_pair(6) | curses.A_BOLD))
        rows.append(("", 0))
        if not g.room or self.s.getmaxyx()[0] >= 32:   # portal mode's panel is long: the foods go first
            for kind, label in (("apple", "+1 · 10"), ("gold", "+2 · 50"), ("berry", "−3 · 5"), ("pepper", "fast, ×2")):
                rows.append((f"◖◗ {kind:<6} {label}", self.food_attr[kind]))
        steer = [("P1 wasd · P2 arrows", dim)] if self.players == "duel" else [("arrows/wasd steer", dim), ("o autopilot", dim)]
        rows += [("", 0), *steer, ("space pause", dim), ("r restart  m modes", dim), ("q quit", dim)]
        for i, (text, attr) in enumerate(rows):
            if isinstance(text, list):          # a row in several colours
                cx = x
                for part, a in text:
                    self.put(y + i, cx, part, a)
                    cx += len(part)
            else:
                self.put(y + i, x, text, attr)

    def portal_rows(self, g):
        """The room's progress, and a map: a column for each depth, the rooms found there from the
        top, the way you came lit and where you are in your own colour."""
        dim, s, room = curses.color_pair(8), g.snake, g.room
        if s.transit:
            state = (f"coming through  {s.transit}", self.gradients[0][-1])
        elif room.eaten >= ROOM_APPLES:
            state = ("the portals are open", curses.color_pair(5) | curses.A_BOLD)
        else:
            state = (f"room    {room.eaten}/{ROOM_APPLES} apples", curses.color_pair(3))
        rows = [("", 0), state, (f"rooms   {len(g.rooms)} · deepest {g.deepest}", dim), ("", 0)]
        lo = max(1, g.deepest - 9)
        columns = [[k for k in g.order if g.rooms[k].depth == d] for d in range(lo, g.deepest + 1)]
        way = {room.key[:i] for i in range(1, len(room.key) + 1) if i == len(room.key) or room.key[i] == "."}
        for r in range(min(4, max(len(c) for c in columns))):
            parts = []
            for col in columns:
                if r >= len(col):
                    parts.append(("  ", 0))
                    continue
                k = col[r]
                mark = "■ " if g.rooms[k].eaten >= ROOM_APPLES else "□ "
                attr = self.heads[0] | curses.A_BOLD if k == room.key else self.gradients[0][4] if k in way else dim
                parts.append((mark, attr))
            rows.append((parts, 0))
        rows.append(([("() ", curses.color_pair(5) | curses.A_BOLD), ("deeper  ", dim),
                      ("() ", curses.color_pair(6) | curses.A_BOLD), ("back", dim)], 0))
        return rows

    def menu(self):
        sel = MODES.index(self.mode)
        about = {"classic": "the walls and your tail are deadly", "wrap": "the edges lead round to the other side",
                 "maze": "walls inside, a new layout every ten apples",
                 "portal": f"{ROOM_APPLES} apples open a room's portals: go deeper",
                 "shed": f"your tail turns to wall every {SHED_EVERY} apples",
                 "zen": "your own tail can't kill you, a bite cuts it"}
        who = {"solo": "just you", "versus": "you against the autopilot", "duel": "two of you: wasd and the arrows"}
        self.s.timeout(-1)
        try:
            while True:
                self.s.erase()
                h, w = self.s.getmaxyx()
                gap = 2 if h >= 21 else 1
                y = max(0, (h - (8 + len(MODES) * gap)) // 2)
                title = "S N A K E"
                self.put(y, (w - len(title)) // 2, title, curses.color_pair(2) | curses.A_BOLD)
                for i in range(12):
                    self.put(y + 2, (w - 24) // 2 + i * 2, "██", self.gradients[0][i * len(self.gradients[0]) // 12])
                self.put(y + 2, (w - 24) // 2 + 26, "◖◗", self.food_attr["apple"])
                players = f"◂ {self.players} ▸  {who[self.players]}"
                self.put(y + 4, max(0, (w - len(players)) // 2), players, curses.color_pair(6) | curses.A_BOLD)
                for i, m in enumerate(MODES):
                    if m == "portal":
                        b = best_entry(m)
                        note = "on your own" if self.players != "solo" else f"deepest {b['depth']}" if b else ""
                    elif self.players == "solo":
                        b = best(m)
                        note = f"best {b:,}" if b else ""
                    elif self.players == "versus":
                        t = tally(m)
                        note = f"won {t['won']} of {sum(t.values())}" if sum(t.values()) else ""
                    else:
                        note = ""
                    line = f"  {m:<8} {about[m]:<44} {note:<14}"
                    self.put(y + 6 + i * gap, max(0, (w - 70) // 2), line, curses.A_REVERSE | curses.A_BOLD if i == sel else 0)
                self.put(y + 7 + len(MODES) * gap, max(0, (w - 48) // 2), "↑↓ mode · ←→ players · Enter play · q quit",
                         curses.color_pair(8))
                self.s.refresh()
                ch = self.s.getch()
                if ch in (curses.KEY_UP, ord("k"), ord("w")):
                    sel = (sel - 1) % len(MODES)
                elif ch in (curses.KEY_DOWN, ord("j"), ord("s")):
                    sel = (sel + 1) % len(MODES)
                elif ch in (curses.KEY_LEFT, curses.KEY_RIGHT, ord("h"), ord("l"), ord("a"), ord("d"), 9):
                    step = -1 if ch in (curses.KEY_LEFT, ord("h"), ord("a")) else 1
                    self.players = PLAYERS[(PLAYERS.index(self.players) + step) % len(PLAYERS)]
                elif ch in (10, 13, curses.KEY_ENTER, ord(" ")):
                    self.mode = MODES[sel]
                    if self.mode == "portal":
                        self.players = "solo"   # a world of rooms on one screen holds one snake
                    return True
                elif ch in (ord("q"), 27):
                    return False
        finally:
            self.s.timeout(10)

    # -- keys --

    def handle(self, ch):
        g = self.game
        if ch in (ord("q"), ord("Q")):
            return "quit"
        if ch in (ord("m"), ord("M")):
            return "menu"
        if ch in (ord("r"), ord("R")) or (g.over and ch in (10, 13)):
            self.new_game()
            return None
        if ch == curses.KEY_RESIZE and g.steps == 0:
            self.new_game()             # nothing has moved yet: fill the new window
            return None
        if ch == ord("o") and self.players != "duel":
            self.auto = not self.auto
            return None
        if ch in (ord(" "), ord("p"), 27) and not g.over:
            self.paused = not self.paused
            self.due = time.monotonic() + g.interval()
            return None
        if self.paused:
            return None
        if self.players == "duel":
            if ch in WASD:
                g.steer(WASD[ch], 0)
            elif ch in ARROWS:
                g.steer(ARROWS[ch], 1)
        elif (ch in WASD or ch in ARROWS) and not self.auto:
            g.steer(WASD.get(ch) or ARROWS[ch], 0)
        return None

    def file(self, g):
        """Puts a finished game in the scores: a solo score, or a win or loss in versus."""
        self.filed = True
        if self.players == "solo":
            self.place = save_score(g, self.auto)
            return
        self.result = g.winner()
        if self.players == "versus" and not self.auto:
            file_versus(self.mode, "drawn" if self.result is None else "won" if self.result == 0 else "lost")
        elif self.players == "duel":
            self.duel[2 if self.result is None else self.result] += 1

    def play(self):
        self.new_game()
        self.s.timeout(10)
        while True:
            g = self.game
            now = time.monotonic()
            if not self.paused and not g.over and now >= self.due:
                for i in self.drivers():
                    s = g.snakes[i]
                    careful = i == 0 or self.slips.random() >= RIVAL_SLIP
                    s.turns.clear()
                    d = g.autopilot(i, careful)
                    g.steer(next(k for k, v in DIRS.items() if v == d), i)
                g.step()
                self.due = now + g.interval()
            if g.over and not self.filed:
                self.file(g)
            self.draw()
            ch = self.s.getch()
            while ch != -1:
                result = self.handle(ch)
                if result:
                    return result
                ch = self.s.getch()


def run(stdscr, args):
    curses.curs_set(0)
    curses.use_default_colors()
    for n, colour in enumerate((curses.COLOR_RED, curses.COLOR_GREEN, curses.COLOR_YELLOW, curses.COLOR_BLUE,
                                curses.COLOR_MAGENTA, curses.COLOR_CYAN, curses.COLOR_WHITE), 1):
        curses.init_pair(n, colour, -1)
    curses.init_pair(8, 8 if curses.COLORS > 8 else curses.COLOR_WHITE, -1)
    rich = curses.COLORS >= 256
    app = App(stdscr, args)
    # (head pair, first body pair, hue, head colour, eight-colour body) — green for the first snake, blue for the second
    for head_pair, first, hue, head, plain in ((20, 21, 0.30, 154, (curses.COLOR_GREEN, curses.COLOR_CYAN)),
                                               (59, 60, 0.58, 81, (curses.COLOR_BLUE, curses.COLOR_MAGENTA))):
        curses.init_pair(head_pair, head if rich else plain[0] if first == 21 else curses.COLOR_MAGENTA, -1)
        app.heads.append(curses.color_pair(head_pair))
        gradient = []
        for k in range(12):             # from bright at the neck to darker at the tail
            if rich:
                r, g_, b = colorsys.hsv_to_rgb(hue + k * 0.018, 0.85, 1.0 - k * 0.035)
                curses.init_pair(first + k, 16 + 36 * round(r * 5) + 6 * round(g_ * 5) + round(b * 5), -1)
            else:
                curses.init_pair(first + k, plain[0] if k < 8 else plain[1], -1)
            gradient.append(curses.color_pair(first + k) | (0 if rich else curses.A_BOLD))
        app.gradients.append(gradient)
    for k, (kind, spec) in enumerate(FOODS.items()):
        curses.init_pair(40 + k, spec[3] if rich else EIGHT[kind], -1)
        app.food_attr[kind] = curses.color_pair(40 + k) | curses.A_BOLD
    stdscr.keypad(True)
    if not args.mode_given and not app.menu():
        return
    while True:
        result = app.play()
        if result == "quit" or (result == "menu" and not app.menu()):
            return


def main():
    parser = argparse.ArgumentParser(description="Snake: steer to the food, don't run into anything.")
    parser.add_argument("mode", nargs="?", choices=MODES, help="go straight into a mode, without the menu")
    who = parser.add_mutually_exclusive_group()
    who.add_argument("--versus", action="store_true", help="play against the autopilot")
    who.add_argument("--duel", action="store_true", help="two players on one keyboard: wasd and the arrows")
    parser.add_argument("--auto", action="store_true", help="start with the snake steering itself")
    parser.add_argument("--scores", action="store_true", help="print the best scores and exit")
    args = parser.parse_args()
    if args.scores:
        scores = load_scores()
        for mode in MODES:
            print(mode)
            for i, e in enumerate(scores.get(mode, []), 1):
                field = f", {e['field']} field" if "field" in e else ""
                depth = f"depth {e['depth']}, " if "depth" in e else ""
                print(f"  {i:>2}. {depth}{e['score']:,} points, length {e['length']}{field}  ({e['date']})")
            t = tally(mode)
            if sum(t.values()):
                print(f"  against the autopilot: won {t['won']}, lost {t['lost']}, drawn {t['drawn']}")
        return
    args.players = "versus" if args.versus else "duel" if args.duel else "solo"
    if args.mode == "portal" and args.players != "solo":
        parser.error("portal mode is for one snake")
    args.mode_given = args.mode is not None
    args.mode = args.mode or "classic"
    os.environ.setdefault("ESCDELAY", "25")
    locale.setlocale(locale.LC_ALL, "")
    try:
        curses.wrapper(run, args)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
