---
paths:
  - "pwgen_tui.py"
---

# pwgen_tui.py

Passwords and passphrases, from `secrets` only (never `random`). `m` switches between the two.

- **Passwords contain every chosen kind of character.** `generate_password()` draws from the
  combined set and rejects results missing a kind, which keeps it uniform over all valid
  passwords (a fix-up that swaps one character in would not be). `password_bits()` counts those
  passwords exactly by inclusion-exclusion, so the bits shown are true, not `length × log2(pool)`.
- **Passphrases** are 4–6 letter lower-case words from `/usr/share/dict/words` (about 28,000,
  14.8 bits each). It's an old full dictionary, so many words are obscure; there is no curated
  list in the stdlib. Capitalising every word adds no bits; the optional digit adds
  `log2(10 × words)`.
- **The clipboard is wiped `CLEAR_SECONDS` after a copy** by a detached child process
  (`CLEAR_CHILD`, `start_new_session=True`), so it still happens after the TUI quits. The child
  gets the password on stdin, never as an argument (which `ps` would show), and only clears the
  clipboard if it still holds that password.

Testing: never press `c` against the real clipboard. Put stand-in `pbcopy`/`pbpaste` scripts that
write to a temp file first on `PATH`, set `CLEAR_SECONDS` low, and check the wipe and the
"something else was copied since" case. Check `password_bits()` against brute force on tiny sets.
