---
paths:
  - "tx_check.py"
---

# tx_check.py

Bitcoin, Dogecoin and Ethereum transactions by hash, and addresses. It was `btc_tx_check.py`, a
Bitcoin-only CLI script, until it became a curses TUI. All APIs are keyless: Blockstream (BTC),
BlockCypher (DOGE, and ETH address lists; rate limited), Blockscout plus a publicnode JSON-RPC node
(ETH).

- **Recognising the coin**: `0x` means Ethereum and goes nowhere else. BTC and DOGE hashes are
  indistinguishable, so `find()` asks the chains in turn, the open tab's first. `--coin` pins one
  chain, for when the hash shouldn't be sent to the others. A chain that errors is reported as
  such, never folded into "not found".
- **One tab per coin**, each keeping its own transaction. A found hash switches to its coin's tab.
- **No key may use 0-9, a-f, t or m**: those start the prompt, which is what makes pasting work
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

## Addresses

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
  refreshes the first page (saying what's new or now in a block). The chosen row stays in view; the
  time column goes first in a narrow window, then the hash is cut in the middle.

Testing: real addresses from the chain (bc1p, bc1q, 1, 3) must all parse and each with one
character changed must not; EIP-55's own examples, Keccak of "" and "abc"; a pending address from
`/mempool/recent` (mainnet and testnet, including an n… one pasted in tmux); "load more" with no
transaction twice; `--once` with each coin and the refusals.
