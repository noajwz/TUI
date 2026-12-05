---
paths:
  - "pokemon_types_tui.py"
---

# pokemon_types_tui.py

`CHART` is the Generation 6+ chart (the one with Fairy), stored sparsely: attacker → only the
non-1× defenders. It should hold exactly 51 super-effective, 61 not-very-effective and 8 no-effect
entries; counting those is the quickest check after editing it. `multiplier()`, `defend_groups()`,
`attack_groups()` and `parse_type()` are pure. Attack mode with several types picked scores each
defender by the **best** of them (move coverage), not the product — multiplying only makes sense
for a defender's two types. Testing the curses half: a tmux pane plus `capture-pane -p`, at 80×24,
the smallest size it draws at.

**Pokémon by name** (`/`, or a name as the only argument when it isn't a type): names, types and
abilities come from PokéAPI, which needs no key. Only what's used is kept, in `CACHE_PATH`
(`$XDG_CACHE_HOME` or `~/.cache`): the name list, refreshed after `NAMES_DAYS` but still used
when stale and offline, and `{types, abilities}` per Pokémon looked up, so a full record
(100-450 kB each) is never stored. All network and cache code returns `(data, error)` and never
raises; a cache that can't be written just means fetching again. Picking or clearing types by
hand drops the Pokémon, since the picks are no longer its types.

`ABILITY_NOTES` covers the abilities that overrule the chart (Levitate, Flash Fire, Wonder Guard,
...). They're shown as "May have" under the chart and never folded into it: a Pokémon has one of
its abilities, and the chart is about types. Test with `XDG_CACHE_HOME` set to a temp folder; the
cases worth trying are `rotom-wash` (Levitate), `shedinja` (Wonder Guard), `mr. mime` (the dot
and space), and an unreachable `API` with and without a cached name list.
