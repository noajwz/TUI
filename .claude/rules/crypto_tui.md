---
paths:
  - "crypto_tui.py"
---

# crypto_tui.py

Three views in one window (`App`): **Prices** (`PriceView`), **Transactions** (`TxView`, which was
`tx_check.py`) and **Saved** (`SavedView`, addresses by name). They share the first row (`draw_views()`), the colour pairs and the loop in `run()`.

- **Going between them** keeps the coin (`App.show()`): Enter on a price, `p` back, or F1/F2/F3. XMR
  has prices only, since its blockchain hides addresses and amounts; Enter there says so, and that
  note goes before an error on the last row.
- **Keys belong to a view**: the digits and `c` are Prices keys, but start a pasted hash in
  Transactions, so `$` is what changes the currency in both.
- **A paste into Prices or Saved goes to Transactions** (`App.pasted()`): its characters are all keys there,
  and the q of a bc1q… address would quit. 25 or more letters and digits already waiting are a paste,
  unless it's a key held down; fewer go back with `ungetch`.
- **Amounts are valued at the price now**, not the day's, and the first row says which prices
  (`PriceView.age()`). `Check.text` and `Listing.summary` are functions of `worth(coin, amount)`,
  called on every draw, so the values follow the price and the currency. They cost no calls of their
  own: Transactions uses the markets already loaded, refetched every `WORTH_SECONDS` (5 minutes).
  Without prices the values are left out. Test coins and lifetime totals aren't valued.
- The loop waits `TICK_MS` for a key; anything that uses `nodelay` must set `timeout(TICK_MS)` again.
- `--coin` picks the coin at the start, and with a hash the only chain to ask.

## Prices

BTC, ETH, DOGE and XMR (`COINS`), from CoinGecko's keyless public API. One `/coins/markets` call
covers the whole table for all four coins — prices, 1h/24h/7d/30d/1y changes, ATH, supply and an
hourly 7-day sparkline — and is refetched every `REFRESH_SECONDS`. The big chart is
`/coins/{id}/market_chart`, cached per `(coin, currency, days)` for the TTL in `RANGES`.

- **The rate limit is the constraint that shapes it.** The free tier gives 429s after a handful of
  calls in quick succession. A failed chart fetch is not retried for `RETRY_SECONDS` (retrying
  every tick of the 1 s event loop is what keeps a 429 going), and 7D falls back to the
  markets sparkline (`sparkline_chart()`), so the default view costs no call of its own. Test
  sparingly against the live API, or monkeypatch `fetch_markets`/`fetch_chart`.
- **`total_volumes` is a rolling 24h figure**, not volume per interval, so the bars are averaged
  per column (`bucket_means()`, never summed) and scaled from just under the window's minimum —
  from zero they would be a flat block. The strip is labelled `24h vol` for that reason.
- The chart is braille, two data points per cell column and four per row (`braille_chart()`); a
  jump is split between two columns so the line stays joined. `resample()`, `braille_chart()`,
  `bar_rows()` and the `fmt_*` helpers are pure.

Testing the curses half: a tmux pane plus `capture-pane -p`, at 60×20 (the minimum, where the 1h
column is dropped) and 80×24. A few live runs in a row are enough for a 429, so go between the views
with `fetch_markets`/`fetch_chart` replaced, once with prices and once always failing.

## Transactions

Bitcoin, Dogecoin and Ethereum transactions by hash, and addresses. All APIs are keyless: Blockstream (BTC),
BlockCypher (DOGE, and ETH address lists; rate limited), Blockscout plus a publicnode JSON-RPC node
(ETH).

- **Recognising the coin**: `0x` means Ethereum and goes nowhere else. BTC and DOGE hashes are
  indistinguishable, so `find()` asks the chains in turn, the open tab's first and ETH last. `--coin` pins one
  chain, for when the hash shouldn't be sent to the others. A chain that errors is reported as
  such, never folded into "not found".
- **One tab per coin**, each keeping its own transaction. A found hash switches to its coin's tab.
- **No key in this view may use 0-9, a-f, t or m**: those start the prompt, which is what makes pasting work
  (t and m begin testnet addresses). A testnet address can also begin with n, the "new" key:
  `pasted_after_n()` tells a paste from the key by a character already waiting after it.
- **Refreshing is manual** (`r`) and keeps the last answer on screen when it fails.
- **The `render_*` functions return ANSI text** used by both modes: printed as is by `--once` (or
  without colours when piped) and turned into curses attributes by `styled()`.
- **Blockscout's 404 is not trusted.** It can say "not found" for minutes about a mined
  transaction. `fetch_eth` then asks a node, reshaped to the Blockscout fields `render_eth`
  reads. Without a receipt that fallback reports an error rather than guess success or failure.
- **ETH, DOGE and token amounts are formatted from integers** (`fmt_units`); floats lose digits at
  wei size. `fmt_btc` still uses floats, which is safe at Bitcoin's supply.
- **`clean()` everything chosen by strangers** (token symbols, contract and ENS names, methods):
  they can contain terminal escape codes. Token lines always show the contract, as symbols are
  easily faked.
- DOGE totals come from `total` and `fees`, not from summing the lists, which the API truncates.
- No `--testnet` for Dogecoin; BlockCypher has none. For Ethereum it means Sepolia.

### Addresses

- **An address says its coin**, so nothing is sent to find out: `parse_address()` takes
  Base58Check (BTC 1/3 and testnet m/n/2, DOGE D/A/9 by version byte), bech32/bech32m (bc1/tb1,
  BIP 173 and 350) and 0x + 40 hex. All are checksum-checked first, so a typo is caught here
  instead of looking like an empty address; for Ethereum only a mixed-case address carries one
  (EIP-55), which needs Keccak-256, written out in `keccak256()` since hashlib's sha3_256 is a
  different hash. A wrong network or `--coin` is refused (`address_problem()`).
- **Where it comes from**: Blockstream for Bitcoin (address stats, then the mempool's transactions
  and the chain's 25 at a time, paged on from the last txid); BlockCypher for Dogecoin and for the
  Ethereum list; the publicnode node for Ethereum's balance and its pending transactions.
- **Blockscout is behind a Cloudflare challenge** (HTTP 403, "Just a moment…") for every request
  from here since at least 2026-12-25, so it isn't used for addresses, and hash lookups fall back to
  the node. Don't try to get round the challenge.
- **BlockCypher lists inputs and outputs, not transactions** (`txrefs`): `cypher_items()` adds them
  up per transaction into what it did to this address (an output to it, `tx_input_n` −1, adds; an
  input from it subtracts). Pages go back by block height with `before`; a block cut in two at the
  end of a page is dropped and asked for whole next time. Its Ethereum `ref_balance` and its
  received and sent totals are wrong (a balance of −183 ETH), so they aren't shown; its balance,
  values and confirmations matched the node. The Ethereum list is ether moved, without fees or
  tokens, and there's none for Sepolia.
- **Pending on Ethereum**: a node can't list a mempool by address, but the gap between its
  "pending" and "latest" nonce is how many transactions it sent that aren't in a block yet.
  BlockCypher's unconfirmed ones are shown as well.
- A double spend is flagged only while pending; once in a block it is the one that counts.
- **The screen**: a tab shows an address (`view = "address"`, `Listing`) or a transaction; ↑↓
  choose, Enter opens one, Backspace or Esc goes back, ↓ past the last loads the next page, and r
  refreshes the first page (saying what's new or now in a block). The chosen row stays in view. In a
  narrow window the hash is cut in the middle, then the time column goes, then the value.

Testing: real addresses from the chain (bc1p, bc1q, 1, 3) must all parse and each with one
character changed must not; EIP-55's own examples, Keccak of "" and "abc"; a pending address from
`/mempool/recent` (mainnet and testnet, including an n… one pasted in tmux); "load more" with no
transaction twice; `--once` with each coin and the refusals.

## Saved addresses

`s` in Transactions saves the open address under a name (or renames it); Saved lists them with
balance, worth, what's pending and a total, and Prices has a "you hold" line once there are any.

- **Only names and addresses are written** (`~/.local/state/crypto_tui/addresses.json`, readable by
  the user alone); balances stay in memory. An address links a person to their money: don't log
  it, and don't put real ones in the repo, tests' output or commit messages.
- **`Book.change()` reads the file again before each edit**, so two windows don't undo each other,
  and writes through a temp file. `read_book()` runs every address through `parse_address()`; when
  something in the file is unusable the old file is kept as `.bad` at the next save.
- **Balances come on a thread**, one address after another, 0.4 s apart (BlockCypher allows three
  requests a second), each at most every `BOOK_SECONDS`, and only while Prices or Saved is open.
  `fetch_holding()` is the light request; a full lookup in Transactions updates the same `Holding`.
  A failed one keeps the last balance, dimmed, and the total says how many it has to leave out.
- Mainnet only: `--testnet` has no Saved. Plain `--once` doesn't ask for balances; `--saved` does.
- Backspace on a saved address goes to Saved. Forgetting one asks first; only y does it.

Testing: always with `HOME=<scratch>`, `fetch_markets`/`fetch_chart` replaced, and `fetch_holding`
too for pending and failing ones. Check 60×20, more addresses than fit, and a name in Japanese.
