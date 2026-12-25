#!/usr/bin/env python3
"""Crypto — live prices and charts for Bitcoin, Ethereum, Dogecoin and Monero, their transactions,
and the addresses you keep an eye on, in three views.

Prices has a table, a chart over a day to a year and a crosshair to read past prices off it.

Transactions takes a pasted transaction hash or address (not Monero's, whose blockchain hides both).
A hash shows its status, amounts, fee and confirmations; the coin is found by looking it up. An
address shows its balance, what's pending and its latest transactions, and Enter opens one. Each
coin has its own tab, and `r` checks again. Amounts are shown with what they are worth now.

Saved lists the addresses you saved with s in Transactions, by name, with what each holds, what's
pending and the total, which Prices shows as well. Names and addresses are kept in
~/.local/state/crypto_tui/addresses.json, balances aren't.

Enter on a coin's price goes to its transactions and p goes back. With --once, or when the output
is piped, it prints the prices, or the transaction or address given, and exits instead.
"""

import argparse
import curses
import datetime
import hashlib
import json
import locale
import os
import re
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.coingecko.com/api/v3"
USER_AGENT = "crypto-tui/1.0"

COINS = [("bitcoin", "BTC", "Bitcoin"), ("ethereum", "ETH", "Ethereum"), ("dogecoin", "DOGE", "Dogecoin"),
         ("monero", "XMR", "Monero")]
COIN_IDS = {sym.lower(): cid for cid, sym, _ in COINS}
CURRENCIES = ["usd", "eur"]                    # `c` cycles these; --currency accepts any vs_currency
SYMBOLS = {"eur": "€", "usd": "$", "gbp": "£", "jpy": "¥", "btc": "₿"}

# (key, label, days, x-axis label format, seconds a fetched chart is kept)
RANGES = [
    ("1", "1D", 1, "%H:%M", 300),
    ("2", "7D", 7, "%a %d", 900),
    ("3", "30D", 30, "%d %b", 1800),
    ("4", "90D", 90, "%d %b", 3600),
    ("5", "1Y", 365, "%b '%y", 3600),
]
DEFAULT_RANGE = 1                              # 7D

REFRESH_SECONDS = 60                           # market data; the free API allows a few calls a minute
WORTH_SECONDS = 300                            # the same, while they only value transactions
BOOK_SECONDS = 300                             # saved addresses' balances
RETRY_SECONDS = 30                             # after a failed chart fetch, so a 429 isn't prolonged
BOOK_PATH = os.path.expanduser("~/.local/state/crypto_tui/addresses.json")
NAME_LEN = 24
TICK_MS = 1000                                 # how long to wait for a key
PASTE_LEN = 25                                 # characters at once in Prices that are a pasted hash or address
MIN_W, MIN_H = 60, 20
VOLUME_ROWS = 2
Y_LABEL_W = 11

BARS = " ▁▂▃▄▅▆▇█"
# Braille dot bits by [row][column] inside a 2×4 cell.
DOTS = [[0x01, 0x08], [0x02, 0x10], [0x04, 0x20], [0x40, 0x80]]


def api_get(path, params):
    url = f"{API}{path}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.load(resp), None
    except urllib.error.HTTPError as e:
        if e.code == 429:
            return None, "rate limited by CoinGecko, try again in a minute"
        return None, f"HTTP {e.code}"
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return None, f"network error: {getattr(e, 'reason', e)}"
    except json.JSONDecodeError:
        return None, "bad JSON from CoinGecko"


def fetch_markets(currency):
    data, err = api_get("/coins/markets", {
        "vs_currency": currency,
        "ids": ",".join(cid for cid, _, _ in COINS),
        "sparkline": "true",
        "price_change_percentage": "1h,24h,7d,30d,1y",
    })
    if err:
        return None, err
    if not isinstance(data, list):
        return None, "unexpected reply from CoinGecko"
    return {m["id"]: m for m in data if isinstance(m, dict) and "id" in m}, None


def fetch_chart(coin_id, currency, days):
    """Returns ([(t, price)], [(t, volume)]) with t in seconds."""
    data, err = api_get(f"/coins/{coin_id}/market_chart", {"vs_currency": currency, "days": days})
    if err:
        return None, err
    try:
        prices = [(t / 1000, p) for t, p in data["prices"] if p is not None]
        volumes = [(t / 1000, v) for t, v in data["total_volumes"] if v is not None]
    except (KeyError, TypeError, ValueError):
        return None, "unexpected chart data from CoinGecko"
    if len(prices) < 2:
        return None, "not enough chart data"
    return (prices, volumes), None


def sparkline_chart(market):
    """The hourly 7-day sparkline that comes with the market data, as a chart without volumes —
    shown for 7D until (or if never) its own chart arrives, since it costs no extra API call."""
    prices = ((market or {}).get("sparkline_in_7d") or {}).get("price") or []
    if len(prices) < 2:
        return None
    try:
        end = datetime.datetime.fromisoformat(market["last_updated"].replace("Z", "+00:00")).timestamp()
    except (KeyError, AttributeError, ValueError):
        end = time.time()
    n = len(prices)
    return [(end - (n - 1 - i) * 3600, p) for i, p in enumerate(prices)], []


# ---------------------------------------------------------------- formatting


def symbol(currency):
    return SYMBOLS.get(currency, currency.upper() + " ")


def fmt_price(value, currency):
    if value is None:
        return "—"
    if value < 0:
        return "−" + fmt_price(-value, currency)
    if abs(value) >= 1000:
        text = f"{value:,.0f}" if abs(value) >= 100_000 else f"{value:,.2f}"
    elif abs(value) >= 1:
        text = f"{value:,.2f}"
    else:
        text = f"{value:.8f}" if value < 0.001 else f"{value:.6f}" if currency == "btc" else f"{value:.4f}"
    return symbol(currency) + text


def money_of(markets, coin, value):
    """An amount of a coin (in its smallest unit) in money at the price now, or None without a price."""
    price = ((markets or {}).get(COIN_IDS[coin]) or {}).get("current_price")
    return None if price is None or value is None else int(value) / 10 ** UNITS[coin][0] * price


def fmt_money(money, currency):
    if currency in COIN_IDS:
        return fmt_price(money, currency)
    if 0 < money < 0.005:
        return f"<{symbol(currency)}0.01"
    return f"{symbol(currency)}{money:,.0f}" if money >= 100_000 else f"{symbol(currency)}{money:,.2f}"


def worth_text(markets, currency, coin, value):
    """What an amount is worth at the price now, or "" without one."""
    money = money_of(markets, coin, value)
    if money is None or currency == coin:
        return ""
    text = fmt_money(abs(money), currency)
    return text.replace("<", "< ") if text.startswith("<") else f"≈ {text}"


def fmt_big(value, currency=None):
    if value is None:
        return "—"
    for size, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(value) >= size:
            text = f"{value / size:.2f}{suffix}"
            break
    else:
        text = f"{value:.2f}"
    return symbol(currency) + text if currency else text


def fmt_pct(value):
    if value is None:
        return "—"
    return f"{'+' if value >= 0 else '−'}{abs(value):.2f}%"


def fmt_axis(value, currency):
    """A short price for the y axis, at most Y_LABEL_W - 2 columns."""
    if abs(value) >= 10_000:
        return f"{value:,.0f}"
    if abs(value) >= 100:
        return f"{value:,.1f}"
    if abs(value) >= 1:
        return f"{value:.2f}"
    return f"{value:.5f}" if abs(value) >= 0.001 else f"{value:.2e}"


# ---------------------------------------------------------------- charts


def resample(points, n, start, end):
    """Bucket (t, v) points into n equal time slots from start to end; the last value of each
    slot wins and empty slots carry the previous value forward."""
    if n <= 0 or not points:
        return []
    span = (end - start) or 1
    out = [None] * n
    for t, v in points:
        i = min(n - 1, max(0, int((t - start) / span * n)))
        out[i] = v
    prev = next((v for v in out if v is not None), points[0][1])
    for i, v in enumerate(out):
        if v is None:
            out[i] = prev
        prev = out[i]
    return out


def bucket_means(points, n, start, end):
    """Like resample(), but averages each slot. Used for volumes, which CoinGecko gives as a
    rolling 24h figure rather than per interval, so averaging is right and summing is not."""
    if n <= 0 or not points:
        return []
    span = (end - start) or 1
    sums, counts = [0.0] * n, [0] * n
    for t, v in points:
        i = min(n - 1, max(0, int((t - start) / span * n)))
        sums[i] += v
        counts[i] += 1
    return [s / c if c else 0.0 for s, c in zip(sums, counts)]


def braille_chart(values, width, height, lo, hi):
    """A line through `values` (2 per cell column) drawn in braille, `height` rows tall."""
    dots_h = height * 4
    grid = [[0] * width for _ in range(height)]
    span = (hi - lo) or 1

    def dot(x, y):
        grid[y // 4][x // 2] |= DOTS[y % 4][x % 2]

    prev = None
    for x, v in enumerate(values[: width * 2]):
        y = min(dots_h - 1, max(0, round((hi - v) / span * (dots_h - 1))))
        if prev is None:
            dot(x, y)
        else:
            # A jump is drawn half in the previous column and half in this one, so it stays joined.
            mid = (prev + y) // 2
            for yy in range(min(prev, mid), max(prev, mid) + 1):
                dot(x - 1, yy)
            for yy in range(min(mid, y), max(mid, y) + 1):
                dot(x, yy)
        prev = y
    return ["".join(chr(0x2800 + c) if c else " " for c in row) for row in grid]


def bar_rows(values, height):
    """Vertical bars with eighth-block resolution, from just under the smallest value to the
    largest — a rolling 24h volume barely moves, and bars from zero would all look the same."""
    peak = max(values, default=0)
    base = min(values, default=0)
    base -= (peak - base) * 0.1 or peak * 0.1
    span = (peak - base) or 1
    rows = []
    for r in range(height):
        floor = (height - 1 - r) * 8
        line = []
        for v in values:
            eighths = round((v - base) / span * height * 8)
            line.append(BARS[max(0, min(8, eighths - floor))])
        rows.append("".join(line))
    return rows


def sparkline(values, width):
    if not values or width <= 0:
        return ""
    cols = resample(list(enumerate(values)), width, 0, len(values))
    lo, hi = min(cols), max(cols)
    span = (hi - lo) or 1
    return "".join(BARS[1 + round((v - lo) / span * 7)] for v in cols)


def nice_ticks(lo, hi, count):
    """Evenly spaced y-axis values between lo and hi, top first."""
    if count < 2 or hi <= lo:
        return [hi]
    return [hi - (hi - lo) * i / (count - 1) for i in range(count)]


# ---------------------------------------------------------------- transactions


TXID_RE = re.compile(r"^[0-9a-fA-F]{64}$")

CHAINS = {"btc": "Bitcoin", "eth": "Ethereum", "doge": "Dogecoin"}   # Monero's hides addresses and amounts
CYPHER_API = "https://api.blockcypher.com/v1"
DOGE_API = f"{CYPHER_API}/doge/main"
DOGE_LIST_LIMIT = 50  # inputs/outputs asked for per transaction; the API defaults to 20
ADDRESS_LIMIT = 50    # BlockCypher entries asked for per page of an address
UNITS = {"btc": (8, "BTC"), "doge": (8, "DOGE"), "eth": (18, "ETH")}

BOLD = "\033[1m"
DIM = "\033[2m"
CYAN = "\033[36m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
RED = "\033[31m"
RESET = "\033[0m"
ANSI_RE = re.compile(r"\033\[(\d+)m")

TX_MIN_W, TX_MIN_H = 50, 11
TX_TOP = 3                 # rows above the transaction: the views, the coins and a rule
CHROME_ROWS = TX_TOP + 2   # and below it the status and the keys


def api_base(testnet):
    return "https://blockstream.info/testnet/api" if testnet else "https://blockstream.info/api"


def tx_get(url, body=None):
    headers = {"User-Agent": USER_AGENT}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.load(resp)


def fetch_json(url, body=None):
    try:
        return tx_get(url, body), None
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, "not found"
        if e.code == 429:
            return None, "rate limited by the API, try again later"
        return None, f"HTTP {e.code} {e.reason}"
    except urllib.error.URLError as e:
        return None, f"network error: {e.reason}"
    except (json.JSONDecodeError, TimeoutError, OSError) as e:
        return None, str(e)


def fetch_btc(txid, testnet):
    return fetch_json(f"{api_base(testnet)}/tx/{txid}")


def fetch_doge(txid):
    return fetch_json(f"{DOGE_API}/txs/{txid}?limit={DOGE_LIST_LIMIT}")


def eth_base(testnet):
    return "https://eth-sepolia.blockscout.com" if testnet else "https://eth.blockscout.com"


def fetch_eth(txid, testnet):
    """Blockscout, or a plain node when it has no answer.

    Blockscout knows token names and keeps all history, but can say 404 for minutes about a
    transaction that is already mined, so its "not found" is never taken on its own.
    """
    tx, error = fetch_json(f"{eth_base(testnet)}/api/v2/transactions/{txid}")
    if not error:
        return tx, None
    tx, node_error = fetch_eth_node(txid, testnet)
    if tx:
        return tx, None
    if error == "not found" and node_error:
        return None, f"not on Blockscout, and the fallback node failed: {node_error}"
    return None, error


def eth_rpc(method, params, testnet):
    url = "https://ethereum-sepolia-rpc.publicnode.com" if testnet else "https://ethereum-rpc.publicnode.com"
    reply, error = fetch_json(url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    if error:
        return None, error
    if reply.get("error"):
        return None, clean(reply["error"].get("message", "RPC error"))
    return reply.get("result"), None


def fetch_eth_node(txid, testnet):
    """The same transaction from a node, reshaped to the Blockscout fields render_eth reads."""
    raw, error = eth_rpc("eth_getTransactionByHash", [txid], testnet)
    if error or not raw:
        return None, error

    def num(source, key):
        return int(source[key], 16) if source.get(key) else None

    tx = {
        "from": {"hash": raw.get("from")},
        "to": {"hash": raw["to"]} if raw.get("to") else None,
        "value": num(raw, "value"),
        "nonce": num(raw, "nonce"),
        "gas_limit": num(raw, "gas"),
        "gas_price": num(raw, "gasPrice"),
        "block_number": num(raw, "blockNumber"),
        "from_node": True,
    }
    if tx["block_number"] is None:
        # A pending fee is only a ceiling, which is what Blockscout calls "maximum".
        price = num(raw, "maxFeePerGas") or tx["gas_price"]
        if price is not None and tx["gas_limit"] is not None:
            tx["gas_price"] = price
            tx["fee"] = {"type": "maximum", "value": price * tx["gas_limit"]}
        return tx, None

    stamp = num(raw, "blockTimestamp")
    if stamp:
        tx["timestamp"] = datetime.datetime.fromtimestamp(stamp, tz=datetime.timezone.utc).isoformat()
    receipt, error = eth_rpc("eth_getTransactionReceipt", [txid], testnet)
    if error or not receipt:
        # Without a receipt there is no telling success from failure, so don't claim either.
        return None, error or "no receipt yet"
    tx["status"] = "error" if receipt.get("status") == "0x0" else "ok"
    tx["gas_used"] = num(receipt, "gasUsed")
    tx["gas_price"] = num(receipt, "effectiveGasPrice") or tx["gas_price"]
    if receipt.get("contractAddress"):
        tx["created_contract"] = {"hash": receipt["contractAddress"]}
    if tx["gas_used"] is not None and tx["gas_price"] is not None:
        # A blob transaction pays for its blobs on top of the gas.
        blob = (num(receipt, "blobGasUsed") or 0) * (num(receipt, "blobGasPrice") or 0)
        tx["fee"] = {"type": "actual", "value": tx["gas_used"] * tx["gas_price"] + blob}
    tip, _ = eth_rpc("eth_blockNumber", [], testnet)
    if tip:
        tx["confirmations"] = max(0, int(tip, 16) - tx["block_number"] + 1)
    return tx, None


def fetch_tip_height(testnet):
    url = f"{api_base(testnet)}/blocks/tip/height"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return int(resp.read().decode().strip())


def sats_to_btc(sats):
    return sats / 1e8


def fmt_btc(sats):
    return f"{sats_to_btc(sats):,.8f} BTC"


def fmt_units(value, decimals, trim=True):
    """Exact decimal string for an integer amount; floats lose digits at wei/koinu sizes."""
    value = int(value)
    whole, frac = divmod(abs(value), 10 ** decimals)
    frac = str(frac).zfill(decimals) if decimals else ""
    if trim:
        frac = frac.rstrip("0")
    return f"{'-' if value < 0 else ''}{whole:,}{'.' + frac if frac else ''}"


def fmt_doge(koinu):
    return f"{fmt_units(koinu, 8, trim=False)} DOGE"


def fmt_eth(wei):
    return f"{fmt_units(wei, 18)} ETH"


def fmt_gwei(wei):
    return f"{fmt_units(wei, 9)} gwei"


def fmt_iso(stamp):
    return f"{stamp[:19].replace('T', ' ')} UTC"


def fmt_confirmations(count):
    if count is None:
        return "confirmations unknown"
    return f"{count:,} confirmation{'' if count == 1 else 's'}"


def clean(text):
    """Token names and contract text are chosen by strangers; keep escape codes off the terminal."""
    return "".join(c for c in str(text) if c.isprintable())


def fmt_time(ts):
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def no_worth(coin, value):
    return ""


def and_worth(worth, coin, value):
    """What an amount is worth, to go after it, when there is a price for it."""
    text = worth(coin, value) if value is not None else ""
    return f"  {DIM}{text}{RESET}" if text else ""


def render_btc(tx, txid, testnet, tip_height=None, worth=no_worth):
    out = []
    out.append(f"{BOLD}{CYAN}Transaction {txid}{RESET}")
    net = "testnet" if testnet else "mainnet"
    out.append(f"{DIM}{net} · https://blockstream.info/{'testnet/' if testnet else ''}tx/{txid}{RESET}")
    out.append("=" * min(78, max(10, len(txid))))
    out.append("")

    status = tx.get("status", {})
    confirmed = status.get("confirmed", False)
    if confirmed:
        height = status.get("block_height")
        block_time = status.get("block_time")
        confirmations = tip_height - height + 1 if tip_height is not None and height is not None else None
        conf_str = f"{confirmations:,} confirmation{'s' if confirmations != 1 else ''}" if confirmations is not None else "confirmations unknown"
        out.append(f"{GREEN}{BOLD}✔ Confirmed{RESET} in block {height}  ({conf_str})")
        if block_time:
            out.append(f"  {fmt_time(block_time)}")
    else:
        out.append(f"{YELLOW}{BOLD}⧗ Unconfirmed{RESET} (in mempool)")
    out.append("")

    is_coinbase = any(v.get("is_coinbase") for v in tx.get("vin", []))
    vin = tx.get("vin", [])
    vout = tx.get("vout", [])
    total_in = sum(v.get("prevout", {}).get("value", 0) or 0 for v in vin) if not is_coinbase else 0
    total_out = sum(v.get("value", 0) or 0 for v in vout)
    fee = tx.get("fee")

    out.append(f"{BOLD}Size:{RESET}   {tx.get('size', '?')} bytes    "
               f"{BOLD}Weight:{RESET} {tx.get('weight', '?')} WU    "
               f"{BOLD}vsize:{RESET} {tx.get('weight', 0) // 4 if tx.get('weight') else '?'} vB")
    if is_coinbase:
        out.append(f"{BOLD}Type:{RESET}   coinbase (newly generated coins)")
    else:
        out.append(f"{BOLD}Fee:{RESET}    {fmt_btc(fee) if fee is not None else 'unknown'}"
                    + (f"  ({fee / (tx.get('weight', 1) / 4):.1f} sat/vB)"
                       if fee is not None and tx.get("weight") else "") + and_worth(worth, "btc", fee))
    out.append("")

    out.append(f"{BOLD}Inputs{RESET} ({len(vin)}){'' if is_coinbase else f', total {fmt_btc(total_in)}{and_worth(worth, "btc", total_in)}'}")
    for i, v in enumerate(vin):
        if v.get("is_coinbase"):
            out.append(f"  [{i}] {DIM}coinbase{RESET}")
            continue
        prevout = v.get("prevout", {})
        addr = prevout.get("scriptpubkey_address", "(no address / script)")
        value = prevout.get("value")
        out.append(f"  [{i}] {addr}  {fmt_btc(value) if value is not None else ''}{and_worth(worth, 'btc', value)}")
    out.append("")

    out.append(f"{BOLD}Outputs{RESET} ({len(vout)}), total {fmt_btc(total_out)}{and_worth(worth, 'btc', total_out)}")
    for i, v in enumerate(vout):
        addr = v.get("scriptpubkey_address", "(unspendable / OP_RETURN)")
        value = v.get("value", 0)
        out.append(f"  [{i}] {addr}  {fmt_btc(value)}{and_worth(worth, 'btc', value)}")

    return "\n".join(out)


def render_doge(tx, txid, worth=no_worth):
    out = []
    out.append(f"{BOLD}{CYAN}Transaction {txid}{RESET}")
    out.append(f"{DIM}Dogecoin mainnet · https://live.blockcypher.com/doge/tx/{txid}/{RESET}")
    out.append("=" * min(78, len(txid)))
    out.append("")

    height = tx.get("block_height", -1)
    if height is not None and height >= 0:
        out.append(f"{GREEN}{BOLD}✔ Confirmed{RESET} in block {height}  "
                   f"({fmt_confirmations(tx.get('confirmations'))})")
        if tx.get("confirmed"):
            out.append(f"  {fmt_iso(tx['confirmed'])}")
    else:
        out.append(f"{YELLOW}{BOLD}⧗ Unconfirmed{RESET} (in mempool)")
        if tx.get("received"):
            out.append(f"  first seen {fmt_iso(tx['received'])}")
    if tx.get("double_spend"):
        out.append(f"{RED}{BOLD}! Double spend{RESET} (another transaction spends the same coins)")
    out.append("")

    inputs = tx.get("inputs") or []
    outputs = tx.get("outputs") or []
    is_coinbase = any(v.get("output_index") == -1 for v in inputs)
    total_out = tx.get("total", 0)
    fee = tx.get("fees")
    size = tx.get("size")

    out.append(f"{BOLD}Size:{RESET}   {size or '?'} bytes")
    if is_coinbase:
        out.append(f"{BOLD}Type:{RESET}   coinbase (newly generated coins)")
    elif fee is not None:
        rate = f"  ({fmt_units(fee * 1000 // size, 8)} DOGE/kB)" if size else ""
        out.append(f"{BOLD}Fee:{RESET}    {fmt_doge(fee)}{rate}{and_worth(worth, 'doge', fee)}")
    else:
        out.append(f"{BOLD}Fee:{RESET}    unknown")
    out.append("")

    # Both lists can be cut short by the API, so the totals come from the
    # transaction itself rather than from adding up what was listed.
    n_in = tx.get("vin_sz", len(inputs))
    n_out = tx.get("vout_sz", len(outputs))
    total_in = "" if is_coinbase or fee is None else f", total {fmt_doge(total_out + fee)}{and_worth(worth, 'doge', total_out + fee)}"
    out.append(f"{BOLD}Inputs{RESET} ({n_in}){total_in}")
    for i, v in enumerate(inputs):
        if v.get("output_index") == -1:
            out.append(f"  [{i}] {DIM}coinbase{RESET}")
            continue
        addr = ", ".join(v.get("addresses") or []) or "(no address / script)"
        value = v.get("output_value")
        out.append(f"  [{i}] {addr}  {fmt_doge(value) if value is not None else ''}{and_worth(worth, 'doge', value)}")
    if n_in > len(inputs):
        out.append(f"  {DIM}… {n_in - len(inputs)} more not shown{RESET}")
    out.append("")

    out.append(f"{BOLD}Outputs{RESET} ({n_out}), total {fmt_doge(total_out)}{and_worth(worth, 'doge', total_out)}")
    for i, v in enumerate(outputs):
        addr = ", ".join(v.get("addresses") or []) or "(unspendable / OP_RETURN)"
        out.append(f"  [{i}] {addr}  {fmt_doge(v.get('value', 0))}{and_worth(worth, 'doge', v.get('value', 0))}")
    if n_out > len(outputs):
        out.append(f"  {DIM}… {n_out - len(outputs)} more not shown{RESET}")

    return "\n".join(out)


def eth_address(party):
    """An address, followed by its ENS or contract name when it has one."""
    if not party:
        return "(none)"
    name = party.get("ens_domain_name") or party.get("name")
    return party.get("hash", "?") + (f"  {DIM}{clean(name)}{RESET}" if name else "")


def eth_token_amount(transfer):
    token = transfer.get("token") or {}
    total = transfer.get("total") or {}
    symbol = clean(token.get("symbol") or token.get("name") or "unknown token")
    token_id = total.get("token_id")
    value = total.get("value")
    if token_id is not None:
        count = f"{value} × " if value not in (None, "1") else ""
        return f"{count}{symbol} #{token_id}"
    if value is None:
        return symbol
    decimals = total.get("decimals") or token.get("decimals") or 0
    return f"{fmt_units(value, int(decimals))} {symbol}"


def render_eth(tx, txid, testnet, worth=no_worth):
    out = []
    out.append(f"{BOLD}{CYAN}Transaction {txid}{RESET}")
    net = "Sepolia testnet" if testnet else "mainnet"
    out.append(f"{DIM}Ethereum {net} · {eth_base(testnet)}/tx/{txid}{RESET}")
    out.append("=" * min(78, len(txid)))
    out.append("")

    block = tx.get("block_number")
    result = str(tx.get("result") or "")
    if block is None and "dropped" in result:
        out.append(f"{RED}{BOLD}✘ Dropped{RESET} (never included, or replaced by another transaction)")
    elif block is None:
        out.append(f"{YELLOW}{BOLD}⧗ Pending{RESET} (not in a block yet)")
    else:
        where = f"in block {block}  ({fmt_confirmations(tx.get('confirmations'))})"
        if tx.get("status") == "error":
            # A failed transaction is still mined and still pays its fee, but moves nothing.
            out.append(f"{RED}{BOLD}✘ Failed{RESET} {where}")
            if result and not result.startswith("awaiting"):
                out.append(f"  {clean(result)}")
        else:
            out.append(f"{GREEN}{BOLD}✔ Confirmed{RESET} {where}")
        if tx.get("timestamp"):
            out.append(f"  {fmt_iso(tx['timestamp'])}")
    out.append("")

    out.append(f"{BOLD}From:{RESET}   {eth_address(tx.get('from'))}")
    if tx.get("to"):
        out.append(f"{BOLD}To:{RESET}     {eth_address(tx['to'])}")
    else:
        out.append(f"{BOLD}To:{RESET}     contract creation → {eth_address(tx.get('created_contract'))}")
    out.append(f"{BOLD}Value:{RESET}  {fmt_eth(tx.get('value') or 0)}{and_worth(worth, 'eth', tx.get('value') or 0)}")
    if tx.get("method"):
        out.append(f"{BOLD}Method:{RESET} {clean(tx['method'])}")
    out.append("")

    fee = tx.get("fee") or {}
    if fee.get("value") is not None:
        upto = "up to " if fee.get("type") == "maximum" else ""
        out.append(f"{BOLD}Fee:{RESET}    {upto}{fmt_eth(fee['value'])}{and_worth(worth, 'eth', fee['value'])}")
    else:
        out.append(f"{BOLD}Fee:{RESET}    unknown")
    used, limit = tx.get("gas_used"), tx.get("gas_limit")
    gas = f"{int(used):,} used of " if used is not None else "limit "
    gas += f"{int(limit):,}" if limit is not None else "?"
    if tx.get("gas_price") is not None:
        gas += f"  at {fmt_gwei(tx['gas_price'])}"
    out.append(f"{BOLD}Gas:{RESET}    {gas}")
    out.append(f"{BOLD}Nonce:{RESET}  {tx.get('nonce', '?')}")

    if tx.get("from_node"):
        out.append("")
        out.append(f"{DIM}Blockscout gave no answer, so this came straight from a node, which "
                   f"doesn't list token transfers or names.{RESET}")

    transfers = tx.get("token_transfers") or []
    if transfers:
        out.append("")
        more = "+" if tx.get("token_transfers_overflow") else ""
        out.append(f"{BOLD}Token transfers{RESET} ({len(transfers)}{more})")
        for i, t in enumerate(transfers):
            # Symbols are free text and easily faked, so the contract is always shown.
            contract = (t.get("token") or {}).get("address_hash", "?")
            out.append(f"  [{i}] {eth_token_amount(t)}  {DIM}contract {contract}{RESET}")
            out.append(f"      {eth_address(t.get('from'))}")
            out.append(f"      → {eth_address(t.get('to'))}")
        if more:
            out.append(f"  {DIM}… more not shown{RESET}")

    return "\n".join(out)


# -- looking up --

class Check:
    """One answer from the chain: `text(worth)` renders it, at the prices of that moment, and the
    rest is what a refresh is compared on."""

    def __init__(self, text, mined, confirmations):
        self.text = text
        self.mined = mined
        self.confirmations = confirmations
        self.at = datetime.datetime.now()


def check(coin, txid, testnet):
    """Look `txid` up on one chain. Returns (Check, None) or (None, error)."""
    if coin == "eth":
        tx, error = fetch_eth(txid, testnet)
        if error:
            return None, error
        return Check(lambda worth: render_eth(tx, txid, testnet, worth), tx.get("block_number") is not None,
                     tx.get("confirmations")), None
    if coin == "doge":
        tx, error = fetch_doge(txid)
        if error:
            return None, error
        return Check(lambda worth: render_doge(tx, txid, worth), (tx.get("block_height") or -1) >= 0,
                     tx.get("confirmations")), None

    tx, error = fetch_btc(txid, testnet)
    if error:
        return None, error
    status = tx.get("status", {})
    mined = status.get("confirmed", False)
    tip_height, confirmations = None, None
    if mined:
        try:
            tip_height = fetch_tip_height(testnet)
        except (urllib.error.URLError, ValueError, TimeoutError, OSError):
            tip_height = None
        if tip_height is not None and status.get("block_height") is not None:
            # The tip can come from a server one block behind the one that gave the transaction.
            tip_height = max(tip_height, status["block_height"])
            confirmations = tip_height - status["block_height"] + 1
    return Check(lambda worth: render_btc(tx, txid, testnet, tip_height, worth), mined, confirmations), None


def parse_hash(text):
    """(64 hex digits, whether 0x came before them), or (None, False) if it isn't a hash."""
    text = text.strip().lower()
    has_prefix = text.startswith("0x")
    digits = text[2:] if has_prefix else text
    return (digits, has_prefix) if TXID_RE.match(digits) else (None, False)


def chain_id(coin, digits):
    return "0x" + digits if coin == "eth" else digits


def coins_for(testnet):
    return [c for c in CHAINS if not (testnet and c == "doge")]


def find(digits, has_prefix, first, testnet, progress=lambda coin: None):
    """Look a hash up chain by chain, `first` first. Returns (coin, Check, None) or (None, None, error).

    Bitcoin and Dogecoin hashes look identical, so which chain knows the hash is the only way to
    tell them apart. 0x settles it without asking the others.
    """
    if has_prefix:
        coins = ["eth"]
    else:
        coins = sorted(coins_for(testnet), key=lambda c: (c != first, c == "eth"))    # its hashes nearly always have 0x
    missing, failed = [], []
    for coin in coins:
        progress(coin)
        result, error = check(coin, chain_id(coin, digits), testnet)
        if result:
            return coin, result, None
        if error == "not found":
            missing.append(CHAINS[coin])
        else:
            failed.append(f"{CHAINS[coin]}: {error}")
    parts = [f"not found on {', '.join(missing)}"] if missing else []
    return None, None, "; ".join(parts + failed)      # a chain that didn't answer isn't a "not found"


# -- addresses --

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
B58_VERSIONS = {0x00: ("btc", False), 0x05: ("btc", False), 0x6F: ("btc", True), 0xC4: ("btc", True),
                0x1E: ("doge", False), 0x16: ("doge", False)}
BECH32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
ETH_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
KECCAK_RC = (0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000,
             0x000000000000808B, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
             0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
             0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003,
             0x8000000000008002, 0x8000000000000080, 0x000000000000800A, 0x800000008000000A,
             0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008)
KECCAK_ROT = ((0, 36, 3, 41, 18), (1, 44, 10, 45, 2), (62, 6, 43, 15, 61), (28, 55, 25, 21, 56), (27, 20, 39, 8, 14))
MASK64 = (1 << 64) - 1


def base58check(text):
    """The payload of a Base58Check string, or None if a character or the checksum is wrong."""
    n = 0
    for c in text:
        if c not in B58:
            return None
        n = n * 58 + B58.index(c)
    raw = b"\0" * (len(text) - len(text.lstrip("1"))) + n.to_bytes((n.bit_length() + 7) // 8, "big")
    if len(raw) < 5:
        return None
    body = raw[:-4]
    return body if hashlib.sha256(hashlib.sha256(body).digest()).digest()[:4] == raw[-4:] else None


def bech32_polymod(values):
    chk = 1
    for v in values:
        top = chk >> 25
        chk = (chk & 0x1FFFFFF) << 5 ^ v
        for i, g in enumerate((0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)):
            if top >> i & 1:
                chk ^= g
    return chk


def segwit(text):
    """(network prefix, witness version) of a valid bc1… or tb1… address, or None (BIP 173 and 350)."""
    if text not in (text.lower(), text.upper()):
        return None
    text = text.lower()
    pos = text.rfind("1")
    hrp, data = text[:pos], [BECH32.find(c) for c in text[pos + 1:]]
    if hrp not in ("bc", "tb") or len(text) > 90 or len(data) < 7 or -1 in data or data[0] > 16:
        return None
    expanded = [ord(c) >> 5 for c in hrp] + [0] + [ord(c) & 31 for c in hrp]
    if bech32_polymod(expanded + data) != (1 if data[0] == 0 else 0x2BC830A3):
        return None
    acc, bits, program = 0, 0, []
    for v in data[1:-6]:
        acc, bits = acc << 5 | v, bits + 5
        while bits >= 8:
            bits -= 8
            program.append(acc >> bits & 0xFF)
    if bits >= 5 or acc & ((1 << bits) - 1):
        return None
    if not 2 <= len(program) <= 40 or (data[0] == 0 and len(program) not in (20, 32)):
        return None
    return hrp, data[0]


def keccak256(data):
    """Ethereum's hash: the original Keccak, which hashlib's sha3_256 is not (it pads differently)."""
    def rol(v, n):
        return (v << n | v >> (64 - n)) & MASK64 if n else v

    rate = 136
    block = bytearray(data) + b"\x01"
    block += b"\0" * (-len(block) % rate)
    block[-1] |= 0x80
    a = [0] * 25
    for off in range(0, len(block), rate):
        for i in range(rate // 8):
            a[i] ^= int.from_bytes(block[off + 8 * i:off + 8 * i + 8], "little")
        for rc in KECCAK_RC:
            c = [a[x] ^ a[x + 5] ^ a[x + 10] ^ a[x + 15] ^ a[x + 20] for x in range(5)]
            d = [c[(x - 1) % 5] ^ rol(c[(x + 1) % 5], 1) for x in range(5)]
            a = [a[i] ^ d[i % 5] for i in range(25)]
            b = [0] * 25
            for x in range(5):
                for y in range(5):
                    b[y + 5 * ((2 * x + 3 * y) % 5)] = rol(a[x + 5 * y], KECCAK_ROT[x][y])
            a = [(b[i] ^ (~b[(i + 1) % 5 + 5 * (i // 5)] & b[(i + 2) % 5 + 5 * (i // 5)])) & MASK64 for i in range(25)]
            a[0] ^= rc
    return b"".join(v.to_bytes(8, "little") for v in a[:4])


def eip55(digits):
    """The 40 hex digits of an Ethereum address in their checksum capitals (EIP-55)."""
    digits = digits.lower()
    mix = keccak256(digits.encode()).hex()
    return "".join(c.upper() if int(mix[i], 16) >= 8 else c for i, c in enumerate(digits))


def parse_address(text):
    """(coin, testnet, address) for an address (testnet None when it can't tell, as on Ethereum),
    (None, None, why) for one with a mistake in it, or None if it doesn't look like an address."""
    text = text.strip()
    if ETH_ADDRESS_RE.match(text):
        digits = text[2:]
        if digits not in (digits.lower(), digits.upper()) and eip55(digits) != digits:
            return None, None, "that Ethereum address's capitals don't match its checksum: is there a typo?"
        return "eth", None, "0x" + digits.lower()
    if text.lower().startswith(("bc1", "tb1")):
        found = segwit(text)
        if not found:
            return None, None, "not a valid Bitcoin address: its checksum doesn't match, is there a typo?"
        return "btc", found[0] == "tb", text.lower()
    if 25 <= len(text) <= 35 and all(c in B58 for c in text):
        body = base58check(text)
        if body is None or len(body) != 21:
            return None, None, "not a valid address: its checksum doesn't match, is there a typo?"
        if body[0] not in B58_VERSIONS:
            return None, None, "an address of a coin this doesn't cover"
        return (*B58_VERSIONS[body[0]], text)
    return None


def amount(coin, value, signed=False):
    """An exact amount in a coin, with + or − in front when `signed`."""
    decimals, unit = UNITS[coin]
    sign = ("+" if value > 0 else "−" if value < 0 else " ") if signed else ("-" if value < 0 else "")
    return f"{sign}{fmt_units(abs(value), decimals, trim=coin == 'eth')} {unit}"


def plural(n, word):
    return f"{n:,} {word}{'' if n == 1 else 's'}"


class Holding:
    """What an address holds, the change waiting in the mempool, and in how many transactions."""

    def __init__(self, held, change=0, pending=0):
        self.held, self.change, self.pending = held, change, pending


def btc_holding(info):
    chain, pool = info.get("chain_stats") or {}, info.get("mempool_stats") or {}
    held, change = (part.get("funded_txo_sum", 0) - part.get("spent_txo_sum", 0) for part in (chain, pool))
    return Holding(held, change, pool.get("tx_count", 0))


def doge_holding(d):
    return Holding(d.get("balance", 0), d.get("unconfirmed_balance", 0), d.get("unconfirmed_n_tx", 0))


class Listing:
    """An address: what it holds and what's pending (`summary(worth)`), and its transactions, pending ones
    first and then newest first. Each item: txid, mined, confirmations, when, net (what it did to
    this address's balance) and double_spend. `cursor` fetches the next page, None at the end."""

    def __init__(self, coin, address, testnet, holding, summary, items, cursor, note=""):
        self.coin, self.address, self.testnet, self.holding = coin, address, testnet, holding
        self.summary, self.items, self.cursor, self.note = summary, items, cursor, note
        self.at = datetime.datetime.now()

    @property
    def pending(self):
        return [i for i in self.items if not i["mined"]]

    def add(self, items):
        seen = {i["txid"] for i in self.items}
        self.items += [i for i in items if i["txid"] not in seen]


def btc_items(txs, address, tip):
    items = []
    for tx in txs:
        st = tx.get("status") or {}
        height = st.get("block_height")
        mined = bool(st.get("confirmed"))
        got = sum(v.get("value") or 0 for v in tx.get("vout", []) if v.get("scriptpubkey_address") == address)
        paid = sum((v.get("prevout") or {}).get("value") or 0 for v in tx.get("vin", [])
                   if (v.get("prevout") or {}).get("scriptpubkey_address") == address)
        items.append({"txid": tx["txid"], "mined": mined, "double_spend": False,
                      "confirmations": max(1, tip - height + 1) if mined and tip and height else None,
                      "when": fmt_time(st["block_time"])[:16] if st.get("block_time") else "", "net": got - paid})
    return items


def btc_page(address, testnet, cursor=None):
    """(address stats or None, items, next cursor), or an error. Blockstream lists the mempool's
    transactions and then the chain's 25 at a time; a page after the first goes on from a txid."""
    base = f"{api_base(testnet)}/address/{address}"
    info = None
    if cursor:
        txs, error = fetch_json(f"{base}/txs/chain/{cursor}")
    else:
        info, error = fetch_json(base)
        if not error:
            txs, error = fetch_json(f"{base}/txs")
    if error:
        return None, error
    try:
        tip = fetch_tip_height(testnet)
    except (urllib.error.URLError, ValueError, TimeoutError, OSError):
        tip = None
    items = btc_items(txs, address, tip)
    mined = [i for i in items if i["mined"]]
    return (info, items, mined[-1]["txid"] if len(mined) >= 25 else None), None


def render_btc_address(info, address, testnet, worth=no_worth):
    chain, pool = info.get("chain_stats") or {}, info.get("mempool_stats") or {}
    held = chain.get("funded_txo_sum", 0) - chain.get("spent_txo_sum", 0)
    coming = pool.get("funded_txo_sum", 0) - pool.get("spent_txo_sum", 0)
    out = [f"{BOLD}{CYAN}Address {address}{RESET}",
           f"{DIM}Bitcoin {'testnet' if testnet else 'mainnet'} · "
           f"https://blockstream.info/{'testnet/' if testnet else ''}address/{address}{RESET}",
           "=" * min(78, len(address) + 8), "",
           f"{BOLD}Balance:{RESET}  {amount('btc', held)}{and_worth(worth, 'btc', held)}"]
    out += pending_lines("btc", pool.get("tx_count", 0), coming, held, worth)
    out.append(f"{BOLD}Received:{RESET} {amount('btc', chain.get('funded_txo_sum', 0))}    "
               f"{BOLD}Sent:{RESET} {amount('btc', chain.get('spent_txo_sum', 0))}")
    out.append(f"{BOLD}Transactions:{RESET} {chain.get('tx_count', 0) + pool.get('tx_count', 0):,}")
    return "\n".join(out)


def pending_lines(coin, count, change, held, worth):
    if not count:
        return [f"{DIM}Nothing pending{RESET}"]
    return [f"{YELLOW}{BOLD}⧗ Pending:{RESET} {amount(coin, change, signed=True).strip()} in "
            f"{plural(count, 'unconfirmed transaction')}, {amount(coin, held + change)} once confirmed"
            f"{and_worth(worth, coin, held + change)}"]


def cypher_items(refs, prefix=""):
    """BlockCypher lists an address's inputs and outputs, not transactions: add them up per transaction."""
    out = {}
    for r in refs:
        txid = prefix + r["tx_hash"]
        stamp = r.get("confirmed") or r.get("received")
        item = out.setdefault(txid, {"txid": txid, "mined": (r.get("block_height") or -1) >= 0,
                                     "height": r.get("block_height"), "confirmations": r.get("confirmations"),
                                     "when": fmt_iso(stamp)[:16] if stamp else "", "net": 0,
                                     "double_spend": False})
        value = int(r.get("value") or 0)
        item["net"] += value if r.get("tx_input_n", -1) == -1 else -value      # an output to it, or an input from it
        item["double_spend"] |= bool(r.get("double_spend"))
    return list(out.values())


def cypher_page(chain, address, cursor=None, prefix=""):
    """(the address record, items, next cursor), or an error. Pages go back by block height; a block
    cut in two by the page's end is dropped here and asked for whole next time."""
    url = f"{CYPHER_API}/{chain}/main/addrs/{address}?limit={ADDRESS_LIMIT}" + (f"&before={cursor}" if cursor else "")
    d, error = fetch_json(url)
    if error:
        return None, error
    items = cypher_items(d.get("unconfirmed_txrefs") or [], prefix) + cypher_items(d.get("txrefs") or [], prefix)
    nxt = None
    heights = [i["height"] for i in items if i["mined"]]
    if d.get("hasMore") and heights:
        low = min(heights)
        if any(h > low for h in heights):
            items = [i for i in items if not i["mined"] or i["height"] > low]
            nxt = low + 1
        else:
            nxt = low
    return (d, items, nxt), None


def render_doge_address(d, address, worth=no_worth):
    held, coming = d.get("balance", 0), d.get("unconfirmed_balance", 0)
    out = [f"{BOLD}{CYAN}Address {address}{RESET}",
           f"{DIM}Dogecoin mainnet · https://live.blockcypher.com/doge/address/{address}/{RESET}",
           "=" * min(78, len(address) + 8), "",
           f"{BOLD}Balance:{RESET}  {amount('doge', held)}{and_worth(worth, 'doge', held)}"]
    out += pending_lines("doge", d.get("unconfirmed_n_tx", 0), coming, held, worth)
    out.append(f"{BOLD}Received:{RESET} {amount('doge', d.get('total_received', 0))}    "
               f"{BOLD}Sent:{RESET} {amount('doge', d.get('total_sent', 0))}")
    out.append(f"{BOLD}Transactions:{RESET} {d.get('final_n_tx', d.get('n_tx', 0)):,}")
    return "\n".join(out)


def render_eth_address(address, testnet, held, waiting, nonce, cypher, worth=no_worth):
    out = [f"{BOLD}{CYAN}Address {address}{RESET}",
           f"{DIM}Ethereum {'Sepolia testnet' if testnet else 'mainnet'} · {eth_base(testnet)}/address/{address}{RESET}",
           "=" * min(78, len(address) + 8), "",
           f"{BOLD}Balance:{RESET}  {amount('eth', held) if held is not None else 'unknown'}{and_worth(worth, 'eth', held)}"]
    listed = (cypher or {}).get("unconfirmed_n_tx", 0)
    if waiting:
        # The node only knows what this address sent: each one waiting takes the next nonce.
        out.append(f"{YELLOW}{BOLD}⧗ Pending:{RESET} {plural(waiting, 'sent transaction')} not in a block yet "
                   f"(nonces {nonce:,}–{nonce + waiting - 1:,})")
    if listed:
        out.append(f"{YELLOW}{BOLD}⧗ Pending:{RESET} {plural(listed, 'transaction')} in BlockCypher's mempool, "
                   f"{amount('eth', cypher.get('unconfirmed_balance', 0), signed=True).strip()}")
    if not waiting and not listed:
        out.append(f"{DIM}Nothing pending{RESET}")
    if nonce is not None:
        out.append(f"{BOLD}Sent:{RESET}     {plural(nonce, 'transaction')} so far (its nonce)")
    if cypher:
        out.append(f"{BOLD}Transactions:{RESET} {cypher.get('final_n_tx', cypher.get('n_tx', 0)):,}")
    return "\n".join(out)


def eth_number(method, address, testnet, tag):
    value, error = eth_rpc(method, [address, tag], testnet)
    return (int(value, 16) if value else None), error


def eth_state(address, testnet):
    """(balance, nonce, how many it sent that aren't in a block yet, error) from the node."""
    held, error = eth_number("eth_getBalance", address, testnet, "latest")
    nonce, _ = eth_number("eth_getTransactionCount", address, testnet, "latest")
    queued, _ = eth_number("eth_getTransactionCount", address, testnet, "pending")
    waiting = max(0, queued - nonce) if queued is not None and nonce is not None else 0
    return held, nonce, waiting, error


def fetch_holding(coin, address):
    """Just what an address holds, with as few requests as that takes: (Holding, None) or (None, error)."""
    if coin == "eth":
        held, _, waiting, error = eth_state(address, False)
        return (None, error or "no balance") if held is None else (Holding(held, 0, waiting), None)
    url = f"{api_base(False)}/address/{address}" if coin == "btc" else f"{DOGE_API}/addrs/{address}/balance"
    d, error = fetch_json(url)
    return (None, error) if error else ((btc_holding if coin == "btc" else doge_holding)(d), None)


def check_address(coin, address, testnet):
    """An address's balance, what's pending and its latest transactions: (Listing, None) or (None, error)."""
    if coin == "btc":
        page, error = btc_page(address, testnet)
        if error:
            return None, error
        info, items, cursor = page
        return Listing(coin, address, testnet, btc_holding(info),
                       lambda worth: render_btc_address(info, address, testnet, worth), items, cursor), None
    if coin == "doge":
        page, error = cypher_page("doge", address)
        if error:
            return None, error
        d, items, cursor = page
        return Listing(coin, address, testnet, doge_holding(d),
                       lambda worth: render_doge_address(d, address, worth), items, cursor), None

    held, nonce, waiting, node_error = eth_state(address, testnet)
    cypher, items, cursor, note = None, [], None, ""
    if testnet:
        note = "No list of transactions on Sepolia: BlockCypher, where it comes from, has no Sepolia."
    else:
        page, error = cypher_page("eth", address[2:], prefix="0x")
        if error and node_error:
            return None, f"the node: {node_error}; BlockCypher: {error}"
        if error:
            note = f"No list of transactions: BlockCypher, where it comes from, said {error}."
        else:
            cypher, items, cursor = page
            note = ("Transactions from BlockCypher: the ether each moved, without fees, tokens or "
                    "contract calls that moved none. Enter shows one in full.")
            if held is None:
                held = cypher.get("final_balance")
    pool = cypher or {}
    holding = Holding(held, pool.get("unconfirmed_balance", 0), max(waiting, pool.get("unconfirmed_n_tx", 0)))
    return Listing(coin, address, testnet, holding if held is not None else None,
                   lambda worth: render_eth_address(address, testnet, held, waiting, nonce, cypher, worth),
                   items, cursor, note), None


def more_of(listing):
    """Adds the next page of an address's transactions. Returns an error, or None."""
    if listing.coin == "btc":
        page, error = btc_page(listing.address, listing.testnet, listing.cursor)
    else:
        page, error = cypher_page(listing.coin, listing.address.removeprefix("0x"), listing.cursor,
                                  "0x" if listing.coin == "eth" else "")
    if error:
        return error
    _, items, listing.cursor = page
    listing.add(items)
    return None


def shorten(text, room):
    """Text cut in the middle to fit `room` characters."""
    if len(text) <= room:
        return text
    if room < 3:
        return text[:max(0, room)]
    head = room // 2
    tail = room - 1 - head
    return text[:head] + "…" + text[len(text) - tail:]


def render_rows(listing, width=None, worth=no_worth):
    """One line for each transaction: status, time, what it did to the balance, what that is worth,
    and the hash. In a narrow window the hash is cut in the middle, then the time goes, then the worth."""
    amounts = [amount(listing.coin, i["net"], signed=True) for i in listing.items]
    worths = [worth(listing.coin, i["net"]) if i["net"] else "" for i in listing.items]
    room = max([10] + [len(a) for a in amounts])
    worth_w = max([0] + [len(v) + 2 for v in worths if v])
    least = 15 + room + 2 + 12                  # status, amount and enough of the hash to know it by
    if width and least + worth_w > width:
        worth_w = 0
    dated = not width or least + worth_w + 17 <= width
    lines = []
    for item, value, money in zip(listing.items, amounts, worths):
        if item["double_spend"] and not item["mined"]:      # once in a block it's the one that counts
            status = f"{RED}{'! double spend':<14}{RESET}"
        elif not item["mined"]:
            status = f"{YELLOW}{BOLD}{'⧗ pending':<14}{RESET}"
        elif item["confirmations"] is None:
            status = f"{GREEN}{'✔ in a block':<14}{RESET}"
        else:
            status = f"{GREEN}✔{RESET} {item['confirmations']:<12,}"
        colour = GREEN if item["net"] > 0 else ""
        when = f"{item['when']:<16} " if dated else ""
        money = f"{money:>{worth_w}}" if worth_w else ""
        prefix = 15 + len(when) + room + worth_w + 2
        txid = shorten(item["txid"], width - prefix) if width else item["txid"]
        lines.append(f"{status} {when}{colour}{value:>{room}}{RESET if colour else ''}{money}  {DIM}{txid}{RESET}")
    return lines


def render_listing(listing, width=None, worth=no_worth):
    """The whole address as text, for --once and the screen."""
    out = [listing.summary(worth)]
    if listing.note:
        out += ["", f"{DIM}{listing.note}{RESET}"]
    out += ["", f"{BOLD}Latest transactions{RESET} ({len(listing.items)}{'+' if listing.cursor else ''}), "
                f"pending first"]
    if not listing.items:
        out.append(f"  {DIM}none{RESET}")
    return "\n".join(out), render_rows(listing, width, worth)


# -- full screen --

def cwidth(text):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 0 if unicodedata.combining(c) else 1
               for c in text)


def styled(line):
    """Split a rendered line into (character, ANSI codes in force) pairs."""
    out, codes = [], frozenset()
    for i, part in enumerate(ANSI_RE.split(line)):
        if i % 2:
            codes = frozenset() if part == "0" else codes | {part}
        else:
            out += [(c, codes) for c in part if c.isprintable()]
    return out


def wrap(text, width):
    """Rendered text as screen rows of (character, codes) pairs; continuation rows are indented."""
    rows = []
    for line in text.split("\n"):
        cells = styled(line)
        if line and not line.strip("="):
            rows.append(cells[:width])
            continue
        row, used, indent = [], 0, 0
        for c, codes in cells:
            size = cwidth(c)
            if used + size > width:
                # Break at the last space when there is one past the indent, so that an address
                # or an amount isn't split unless it is wider than the window by itself.
                cut = next((i for i in range(len(row) - 1, indent, -1) if row[i][0] == " "), None)
                if c == " ":
                    rest = []
                elif cut is None or cut < width // 4:
                    rest = []
                else:
                    rest, row = row[cut + 1:], row[:cut]
                rows.append(row)
                indent = 6
                row = [(" ", frozenset())] * indent + rest
                used = cwidth("".join(x for x, _ in row))
                if c == " ":
                    continue
            row.append((c, codes))
            used += size
        rows.append(row)
    return rows


def short_count(check_):
    if not check_.mined:
        return "⧗"
    if check_.confirmations is None:
        return "✔"
    return "999+" if check_.confirmations > 999 else str(check_.confirmations)


def describe_change(old, new):
    count = fmt_confirmations(new.confirmations)
    if not new.mined:
        return "was in a block, now unconfirmed again" if old.mined else "still unconfirmed"
    if not old.mined:
        return f"now in a block, {count}"
    if old.confirmations is None or new.confirmations is None:
        return count
    gained = new.confirmations - old.confirmations
    return f"{count} ({gained:+,})" if gained else f"still {count}"


def describe_listing(old, new):
    """What changed at an address since the last look, and whether it's news."""
    before = {i["txid"]: i for i in old.items}
    fresh = [i for i in new.items if i["txid"] not in before]
    landed = [i for i in new.items if i["mined"] and i["txid"] in before and not before[i["txid"]]["mined"]]
    parts = ([plural(len(fresh), "new transaction")] if fresh else []) + ([f"{len(landed)} now in a block"] if landed else [])
    if parts:
        return ", ".join(parts), True
    return ("still " + plural(len(new.pending), "pending") if new.pending else "nothing new"), False


class Tab:
    """A coin's tab: a transaction, an address, or an address and one of its transactions."""

    def __init__(self, coin):
        self.coin = coin
        self.txid = None
        self.check = None
        self.top = 0
        self.listing = None
        self.sel = 0                    # the transaction chosen in the address's list
        self.view = "tx"                # or "address"


class TxView:
    def __init__(self, stdscr, testnet, prices, book):
        self.stdscr = stdscr
        self.testnet = testnet
        self.prices = prices
        self.book = book
        self.tabs = [Tab(c) for c in coins_for(testnet)]
        self.current = 0
        self.message = ""
        self.style = "dim"
        self.styles = {"36": curses.color_pair(1), "32": curses.color_pair(2), "33": curses.color_pair(3),
                       "31": curses.color_pair(4), "2": curses.color_pair(5), "1": curses.A_BOLD}
        self.styles.update(dim=self.styles["2"], good=self.styles["32"], bad=self.styles["31"])

    def worth(self, coin, value):
        return "" if self.testnet else self.prices.worth(coin, value)      # test coins are worth nothing

    def saved_name(self):
        """The name the address in this tab is saved under, or None."""
        listing = self.tab.listing
        return self.book.name(listing.address) if listing and not self.testnet else None

    def select(self, coin):
        """Opens a coin's tab, if it has one here."""
        self.current = next((i for i, t in enumerate(self.tabs) if t.coin == coin), self.current)

    @property
    def tab(self):
        return self.tabs[self.current]

    def say(self, message, style="dim"):
        self.message, self.style = message, style

    # -- drawing --

    def put(self, y, x, text, attr=0):
        h, w = self.stdscr.getmaxyx()
        if not 0 <= y < h or x >= w:
            return
        while cwidth(text) > w - x:
            text = text[:-1]
        try:
            self.stdscr.addstr(y, x, text, attr)
        except curses.error:                   # the bottom-right cell raises, which is harmless
            pass

    def rows(self):
        tab, width = self.tab, self.stdscr.getmaxyx()[1] - 2
        if tab.view == "address":
            head, lines = render_listing(tab.listing, width, self.worth)
            name = self.saved_name()
            if name:
                head = f"{BOLD}{YELLOW}★ {name}{RESET}\n{head}"
            rows = wrap(head, width)
            self.first_item = len(rows)
            rows += [styled(line) for line in lines]
            if tab.listing.cursor:
                rows.append(styled(f"  {DIM}↓ past the last one loads more{RESET}"))
            return rows
        return wrap(tab.check.text(self.worth), width) if tab.check else []

    def page(self):
        return max(1, self.stdscr.getmaxyx()[0] - CHROME_ROWS)

    def draw(self):
        self.stdscr.erase()
        h, w = self.stdscr.getmaxyx()
        if w < TX_MIN_W or h < TX_MIN_H:
            self.put(0, 0, f"Window too small, needs {TX_MIN_W}×{TX_MIN_H}")
            self.stdscr.refresh()
            return
        x = 1
        for i, tab in enumerate(self.tabs):
            if tab.view == "address":
                waiting = len(tab.listing.pending)
                mark = " @" + (f" ⧗{waiting}" if waiting else "")
            else:
                mark = " " + short_count(tab.check) if tab.check else ""
            label = f" {CHAINS[tab.coin]}{mark} "
            self.put(1, x, label, curses.A_REVERSE | curses.A_BOLD if i == self.current else 0)
            x += cwidth(label) + 1
        if self.testnet:
            draw_views(self.stdscr, "tx", "testnet", w, self.styles["33"])
        else:
            draw_views(self.stdscr, "tx", self.prices.loading or self.prices.age(), w)
        self.put(2, 0, "─" * w, self.styles["dim"])

        tab = self.tab
        rows, page = self.rows(), self.page()
        chosen = None
        if tab.view == "address" and tab.listing.items:
            tab.sel = max(0, min(tab.sel, len(tab.listing.items) - 1))
            chosen = self.first_item + tab.sel
            if tab.sel == 0 and chosen < page:
                tab.top = 0                     # the balance in view with the newest, if both fit
            elif chosen < tab.top:
                tab.top = chosen
            elif chosen >= tab.top + page:
                tab.top = chosen - page + 1
        tab.top = max(0, min(tab.top, len(rows) - page))
        for y, row in enumerate(rows[tab.top:tab.top + page]):
            x = 1
            mark = curses.A_REVERSE if tab.top + y == chosen else 0
            for c, codes in row:
                attr = mark
                for code in codes:
                    attr |= self.styles.get(code, 0)
                self.put(TX_TOP + y, x, c, attr)
                x += cwidth(c)
        if not tab.check and tab.view == "tx":
            self.put(4, 2, f"No {CHAINS[tab.coin]} transaction or address open.")
            self.put(6, 2, "Paste a transaction hash or an address and press Enter.", self.styles["dim"])
            self.put(7, 2, "It opens in the tab of the coin it belongs to.", self.styles["dim"])

        more = ""
        if len(rows) > page:
            more = f"{tab.top + 1}-{min(len(rows), tab.top + page)}/{len(rows)}"
        shown = tab.listing if tab.view == "address" else tab.check
        checked = f"checked {shown.at:%H:%M:%S}" if shown else ""
        right = "  ".join(t for t in (checked, more) if t)
        message = self.message if len(self.message) <= w - 2 else self.message[:w - 3] + "…"
        self.put(h - 2, 1, message, self.styles[self.style])
        if len(message) + len(right) + 4 <= w:
            self.put(h - 2, w - len(right) - 1, right, self.styles["dim"])
        other = "" if self.testnet else f"$ {self.prices.next_currency().upper()}  "
        if tab.view == "address":
            save = "" if self.testnet else "s rename  " if self.saved_name() else "s save  "
            keys = [f"↑↓ choose  ⏎ open  {save}r refresh  ←→ coin  {other}paste or n new  p prices  q quit",
                    f"↑↓ ⏎ open  {save}r refresh  ←→ coin  {other}n new  p prices  q quit",
                    f"↑↓ ⏎ open  {save}r refresh  ←→ coin  n new  p prices",
                    f"↑↓ ⏎ open  {save}r refresh  n new  p prices"]
        elif tab.listing:
            keys = [f"⌫ back to the address  r refresh  ←→ coin  ↑↓ scroll  {other}n new  p prices  q quit",
                    f"⌫ back  r refresh  ←→ coin  ↑↓ scroll  {other}p prices  q quit"]
            keys.append("⌫ back  r refresh  ←→ coin  p prices  q quit")
        else:
            keys = [f"paste or n new hash or address  r refresh  ←→ coin  {other}p prices  q quit",
                    f"n new  r refresh  ←→ coin  {other}p prices  q quit"]
            keys.append("n new  r refresh  ←→ coin  p prices  q quit")
        keys = next((k for k in keys if cwidth(k) + 2 <= w), keys[-1])
        self.put(h - 1, 1, keys, self.styles["dim"])
        self.stdscr.refresh()

    # -- actions --

    def busy(self, message):
        self.say(message)
        self.draw()

    def open(self, text, only=None):
        """Look a hash or an address up and show it in its coin's tab; `only` limits it to one chain."""
        digits, has_prefix = parse_hash(text)
        if digits is None:
            address = parse_address(text)
            if address:
                self.open_address(address, only)
                return
            self.say("Not a transaction hash or an address: a hash is 64 hex characters, after 0x on Ethereum", "bad")
            return
        if has_prefix and only not in (None, "eth"):
            self.say(f"{CHAINS[only]} hashes don't start with 0x", "bad")
            return
        if only:
            self.busy(f"Looking on {CHAINS[only]}…")
            coin = only
            result, error = check(only, chain_id(only, digits), self.testnet)
            error = f"{CHAINS[only]}: {error}" if error else None
        else:
            coin, result, error = find(digits, has_prefix, self.tab.coin, self.testnet,
                                       lambda c: self.busy(f"Looking on {CHAINS[c]}…"))
        curses.flushinp()
        if error:
            self.say(error, "bad")
            return
        self.current = next(i for i, t in enumerate(self.tabs) if t.coin == coin)
        self.tab.txid, self.tab.check, self.tab.top, self.tab.view = chain_id(coin, digits), result, 0, "tx"
        self.say(f"Found on {CHAINS[coin]}", "good")

    def open_address(self, parsed, only=None):
        coin, testnet, address = parsed
        problem = address_problem(parsed, only, self.testnet)
        if problem:
            self.say(problem, "bad")
            return
        self.busy(f"Looking up the address on {CHAINS[coin]}…")
        listing, error = check_address(coin, address, self.testnet)
        curses.flushinp()
        if error:
            self.say(f"{CHAINS[coin]}: {error}", "bad")
            return
        self.current = next(i for i, t in enumerate(self.tabs) if t.coin == coin)
        tab = self.tab
        tab.listing, tab.view, tab.sel, tab.top, tab.check, tab.txid = listing, "address", 0, 0, None, None
        self.book.note(address, listing.holding)
        waiting = len(listing.pending)
        self.say(f"{plural(len(listing.items), 'transaction')} listed" + (f", {waiting} pending" if waiting else ""),
                 "good")

    def open_chosen(self):
        tab = self.tab
        if not tab.listing.items:
            self.say("No transactions to open")
            return
        txid = tab.listing.items[tab.sel]["txid"]
        self.busy("Looking the transaction up…")
        result, error = check(tab.coin, txid, self.testnet)
        curses.flushinp()
        if error:
            self.say(f"{CHAINS[tab.coin]}: {error}", "bad")
            return
        tab.txid, tab.check, tab.view, tab.top = txid, result, "tx", 0
        self.say("Backspace goes back to the address")

    def more(self):
        tab = self.tab
        self.busy("Loading more…")
        n = len(tab.listing.items)
        error = more_of(tab.listing)
        curses.flushinp()
        if error:
            self.say(f"Couldn't load more: {error}", "bad")
        else:
            tab.sel = min(n, len(tab.listing.items) - 1)
            self.say(f"{len(tab.listing.items) - n} more" if len(tab.listing.items) > n else "That's all of them")

    def refresh_address(self):
        tab = self.tab
        old = tab.listing
        self.busy("Refreshing…")
        listing, error = check_address(old.coin, old.address, self.testnet)
        curses.flushinp()
        if error:
            self.say(f"Refresh failed, showing the last answer: {error}", "bad")
            return
        chosen = old.items[tab.sel]["txid"] if old.items else None
        change, news = describe_listing(old, listing)
        tab.listing = listing
        self.book.note(old.address, listing.holding)
        tab.sel = next((k for k, i in enumerate(listing.items) if i["txid"] == chosen), 0)
        self.say(change[0].upper() + change[1:], "good" if news else "dim")

    def refresh(self):
        tab = self.tab
        if tab.view == "address":
            self.refresh_address()
            return
        if not tab.check:
            self.say("Nothing to refresh in this tab yet")
            return
        self.busy("Refreshing…")
        result, error = check(tab.coin, tab.txid, self.testnet)
        curses.flushinp()                      # impatient extra presses would only hit the rate limit
        if error == "not found" and not tab.check.mined:
            self.say("No longer found: it may have been dropped or replaced (showing the last answer)", "bad")
        elif error:
            self.say(f"Refresh failed, showing the last answer: {error}", "bad")
        else:
            change = describe_change(tab.check, result)
            better = result.mined and (result.confirmations or 0) > (tab.check.confirmations or 0)
            tab.check = result
            self.say(change[0].upper() + change[1:], "good" if better else "dim")

    def save_address(self):
        """Asks for a name and saves the address in this tab, or gives a saved one another name."""
        listing = self.tab.listing
        if self.testnet:
            self.say("Testnet addresses aren't saved: their coins are worth nothing")
            return
        if self.tab.view != "address":
            self.say("Open an address to save it")
            return
        said = ask_name(self, self.book, listing.coin, listing.address, self.draw)
        self.say(said, "bad" if said.startswith("Couldn't") else "good")

    def prompt(self, label, initial="", draw=None, limit=None):
        """A line of text typed on the status row of the view `draw` draws, or None on Esc."""
        buf = list(initial)
        curses.curs_set(1)
        try:
            while True:
                (draw or self.draw)()
                h, w = self.stdscr.getmaxyx()
                room = max(1, w - len(label) - 3)
                text = label + "".join(buf)[-room:]
                self.put(h - 2, 0, " " * w)
                self.put(h - 2, 1, text, self.styles["36"])
                try:
                    self.stdscr.move(h - 2, min(w - 1, 1 + cwidth(text)))
                except curses.error:
                    pass
                self.stdscr.refresh()
                try:
                    key = self.stdscr.get_wch()
                except curses.error:
                    continue
                if key in ("\n", "\r", curses.KEY_ENTER):
                    return "".join(buf)
                if key == "\x1b":
                    return None
                if key in ("\x7f", "\b", curses.KEY_BACKSPACE, curses.KEY_DC):
                    if buf:
                        buf.pop()
                elif key == "\x15":            # Ctrl-U
                    buf.clear()
                elif isinstance(key, str) and key.isprintable() and (limit is None or len(buf) < limit):
                    buf.append(key)
        finally:
            curses.curs_set(0)

    def ask_hash(self, initial=""):
        text = self.prompt("Hash or address: ", initial)
        if text and text.strip():
            self.open(text)

    def pasted_after_n(self):
        """Whether the n just pressed began a pasted testnet address (n…), not the n key: a paste
        arrives all at once, so another character is already waiting."""
        self.stdscr.nodelay(True)
        try:
            nxt = self.stdscr.getch()
        finally:
            self.stdscr.timeout(TICK_MS)
        if nxt == -1:
            return None
        if 0 <= nxt < 128 and chr(nxt) in B58:
            return "n" + chr(nxt)
        curses.ungetch(nxt)
        return None

    def handle(self, ch):
        """Returns False to quit. No command here may use 0-9, a-f, m or t: those start a pasted hash
        or address (t and m begin testnet ones, and so does n, which pasted_after_n tells apart)."""
        if ch == curses.KEY_RESIZE:
            return True
        self.say("")
        tab = self.tab
        if ch in (ord("q"), ord("Q")):
            return False
        if 0 <= ch < 128 and chr(ch) in "0123456789abcdefABCDEFtm":
            self.ask_hash(chr(ch))
        elif ch == ord("n"):
            self.ask_hash(self.pasted_after_n() or "")
        elif ch in (ord("s"), ord("S")):
            self.save_address()
        elif tab.view == "address" and ch in (curses.KEY_ENTER, 10, 13):
            self.open_chosen()
        elif ch in (ord("N"), ord("/"), curses.KEY_ENTER, 10, 13):
            self.ask_hash()
        elif tab.listing and tab.view == "tx" and ch in (curses.KEY_BACKSPACE, 127, 8, 27):
            tab.view = "address"
        elif tab.view == "address" and ch in (curses.KEY_DOWN, ord("j"), curses.KEY_NPAGE, ord(" ")):
            step = 1 if ch in (curses.KEY_DOWN, ord("j")) else self.page()
            last = len(tab.listing.items) - 1
            if tab.sel >= last and tab.listing.cursor:
                self.more()
            else:
                tab.sel = min(max(0, last), tab.sel + step)
        elif tab.view == "address" and ch in (curses.KEY_UP, ord("k"), curses.KEY_PPAGE):
            tab.sel = max(0, tab.sel - (1 if ch in (curses.KEY_UP, ord("k")) else self.page()))
        elif tab.view == "address" and ch in (curses.KEY_HOME, ord("g")):
            tab.sel = 0
        elif tab.view == "address" and ch in (curses.KEY_END, ord("G")):
            tab.sel = len(tab.listing.items) - 1
        elif ch in (ord("r"), ord("R")):
            self.refresh()
        elif ch in (curses.KEY_RIGHT, ord("\t"), ord("l")):
            self.current = (self.current + 1) % len(self.tabs)
        elif ch in (curses.KEY_LEFT, curses.KEY_BTAB, ord("h")):
            self.current = (self.current - 1) % len(self.tabs)
        elif ch in (curses.KEY_DOWN, ord("j")):
            self.tab.top += 1                  # draw() keeps it within the text
        elif ch in (curses.KEY_UP, ord("k")):
            self.tab.top -= 1
        elif ch in (curses.KEY_NPAGE, ord(" ")):
            self.tab.top += self.page()
        elif ch == curses.KEY_PPAGE:
            self.tab.top -= self.page()
        elif ch in (curses.KEY_HOME, ord("g")):
            self.tab.top = 0
        elif ch in (curses.KEY_END, ord("G")):
            self.tab.top = len(self.rows())
        return True


def ask_name(tx, book, coin, address, draw):
    """Asks what to call an address and saves it. Returns what to say about it."""
    old = book.name(address)
    name = tx.prompt("New name: " if old else "Save it as: ", old or "", draw, NAME_LEN)
    if name is None:
        return "Not saved" if not old else "Name kept"
    name = clean(name).strip() or old or f"My {CHAINS[coin]}"
    error = book.save(coin, address, name)
    if error:
        return error[0].upper() + error[1:]
    return f"Now called {name}" if old else f"Saved as {name}: F3 lists your addresses"


def address_problem(parsed, only, testnet):
    """Why an address can't be looked up here, or None: a mistake in it, the wrong network or coin."""
    coin, its_testnet, why = parsed
    if coin is None:
        return why[0].upper() + why[1:]
    if only and coin != only:
        return f"That's a {CHAINS[coin]} address, not {CHAINS[only]}"
    if its_testnet is not None and its_testnet != testnet:
        return "That's a testnet address: run with --testnet" if its_testnet else "That's a mainnet address: run without --testnet"
    return None


# ---------------------------------------------------------------- saved addresses


def read_book():
    """The saved addresses as [{name, coin, address}], and whether anything in the file was unusable."""
    try:
        with open(BOOK_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return [], False
    except (OSError, ValueError):
        return [], True
    out, bad = [], not isinstance(data, list)
    for e in [] if bad else data:
        parsed = parse_address(e["address"]) if isinstance(e, dict) and isinstance(e.get("address"), str) else None
        if not parsed or parsed[0] is None or parsed[1]:
            bad = True
        elif not any(o["address"] == parsed[2] for o in out):
            name = clean(e.get("name") or "").strip()[:NAME_LEN] or shorten(parsed[2], 12)
            out.append({"name": name, "coin": parsed[0], "address": parsed[2]})
    return out, bad


class Book:
    """The saved addresses and what they hold. Balances are fetched on a thread, one address after
    another, so the screen never waits for them, and only kept in memory."""

    def __init__(self):
        self.entries, _ = read_book()
        self.holdings = {}           # address -> Holding, the last one that came
        self.errors = {}             # address -> why the last try failed
        self.tried = {}              # address -> monotonic time of the last try
        self.checked = {}            # address -> time of the last answer
        self.thread = None

    def name(self, address):
        return next((e["name"] for e in self.entries if e["address"] == address), None)

    def change(self, edit):
        """Applies `edit` to the list as it is on disk now, since another window may have changed it,
        and saves it. Returns an error, or None. A file with something unusable in it is kept as .bad."""
        entries, bad = read_book()
        edit(entries)
        tmp = None
        try:
            os.makedirs(os.path.dirname(BOOK_PATH), exist_ok=True)
            if bad:
                os.replace(BOOK_PATH, BOOK_PATH + ".bad")
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(BOOK_PATH), suffix=".tmp")    # readable by you alone
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(entries, f, indent=1, ensure_ascii=False)
            os.replace(tmp, BOOK_PATH)
        except OSError as e:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)
            return f"couldn't save: {e.strerror or e}"
        self.entries = entries
        return None

    def save(self, coin, address, name):
        def edit(entries):
            for e in entries:
                if e["address"] == address:
                    e["name"] = name
                    return
            entries.append({"name": name, "coin": coin, "address": address})
        return self.change(edit)

    def forget(self, address):
        def edit(entries):
            entries[:] = [e for e in entries if e["address"] != address]
        return self.change(edit)

    @property
    def busy(self):
        return self.thread is not None and self.thread.is_alive()

    def note(self, address, holding, error=None):
        """Keeps an answer about an address, wherever it came from."""
        self.tried[address] = time.monotonic()
        if holding:
            self.holdings[address], self.checked[address] = holding, datetime.datetime.now()
            self.errors.pop(address, None)
        elif error:
            self.errors[address] = error                # the last balance stays

    def refresh(self, force=False):
        """Starts fetching the balances that are due, unless that is going on already."""
        now = time.monotonic()
        due = [e for e in self.entries if force or now - self.tried.get(e["address"], -BOOK_SECONDS) >= BOOK_SECONDS]
        if not due or self.busy:
            return
        self.thread = threading.Thread(target=self.fetch, args=(due,), daemon=True)
        self.thread.start()

    def fetch(self, entries):
        for i, e in enumerate(entries):
            if i:
                time.sleep(0.4)                         # BlockCypher takes three requests a second
            try:
                holding, error = fetch_holding(e["coin"], e["address"])
            except Exception as x:                      # an answer of another shape: that address's problem only
                holding, error = None, f"unexpected reply ({type(x).__name__})"
            self.note(e["address"], holding, error)

    def total(self, markets):
        """(money, how many addresses it leaves out, {coin: held}, pending transactions, their change in money)."""
        money = change = 0
        unknown = pending = 0
        coins = {}
        for e in self.entries:
            holding = self.holdings.get(e["address"])
            value = money_of(markets, e["coin"], holding.held) if holding else None
            if value is None:
                unknown += 1
            else:
                money += value
            if holding:
                coins[e["coin"]] = coins.get(e["coin"], 0) + holding.held
                pending += holding.pending
                change += money_of(markets, e["coin"], holding.change) or 0
        return money, unknown, coins, pending, change


def short_amount(coin, value):
    """An amount without its unit, to at most 8 decimals."""
    decimals = UNITS[coin][0]
    cut = 10 ** (decimals - 8)
    return fmt_units(-(-value // cut) if value < 0 else value // cut, 8)


def pending_text(coin, holding, markets, currency):
    """What's pending at an address, in words."""
    text = plural(holding.pending, "transaction") + " pending"
    if holding.change:
        text += f": {amount(coin, holding.change, signed=True)} {worth_text(markets, currency, coin, holding.change)}"
    return text.rstrip()


def pad(text, width):
    """Text cut or filled to exactly `width` columns; names can have wide characters."""
    if cwidth(text) > width:
        while text and cwidth(text) > width - 1:
            text = text[:-1]
        text += "…"
    return text + " " * (width - cwidth(text))


# ---------------------------------------------------------------- prices, full screen


def change_attr(value):
    if value is None:
        return curses.color_pair(5)
    return curses.color_pair(2 if value >= 0 else 4)


def put(stdscr, y, x, text, w, attr=0):
    h, _ = stdscr.getmaxyx()
    if y < 0 or y >= h or x >= w or x < 0:
        return
    text = text[: w - x - (1 if y == h - 1 else 0)]
    try:
        stdscr.addstr(y, x, text, attr)
    except curses.error:
        pass


def put_runs(stdscr, y, x, runs, w):
    """Draws runs left to right, stopping at the first one that doesn't fit whole."""
    for text, attr in runs:
        if x + len(text) > w - 1:
            return
        put(stdscr, y, x, text, w, attr)
        x += len(text)


class PriceView:
    def __init__(self, currency, paint, book):
        self.book = book
        self.paint = paint           # draws whichever view is open, to show that something is loading
        self.currencies = CURRENCIES if currency in CURRENCIES else [currency] + CURRENCIES
        self.currency = currency
        self.selected = 0
        self.range_i = DEFAULT_RANGE
        self.markets = {}            # currency -> {coin_id: market}
        self.markets_at = {}         # currency -> time of the last fetch, failed or not
        self.updated = {}            # currency -> time of the last successful fetch
        self.charts = {}             # (coin_id, currency, days) -> (fetched_at, (prices, volumes))
        self.failed = {}             # same key -> (time of the failed fetch, error)
        self.cursor = None           # column index of the crosshair, or None
        self.message = ""
        self.note = ""               # said once, until the next key
        self.loading = ""

    @property
    def coin(self):
        return COINS[self.selected]

    @property
    def range(self):
        return RANGES[self.range_i]

    def market(self, coin_id=None):
        return self.markets.get(self.currency, {}).get(coin_id or self.coin[0])

    def worth(self, coin, value):
        return worth_text(self.markets.get(self.currency), self.currency, coin, value)

    def age(self):
        """Which prices the transactions are valued at."""
        at = self.updated.get(self.currency)
        if not at:
            return f"no {self.currency.upper()} prices"
        return f"{self.currency.upper()} prices of {datetime.datetime.fromtimestamp(at):%H:%M}"

    def next_currency(self):
        return self.currencies[(self.currencies.index(self.currency) + 1) % len(self.currencies)]

    def chart(self):
        entry = self.charts.get((self.coin[0], self.currency, self.range[2]))
        if entry:
            return entry[1]
        if self.range[2] == 7:
            return sparkline_chart(self.market())
        return None

    def refresh_markets(self, force=False, every=REFRESH_SECONDS):
        at = self.markets_at.get(self.currency, 0)
        if not force and time.time() - at < (every if self.currency in self.markets else REFRESH_SECONDS):
            return
        self.paint_loading("prices")
        data, err = fetch_markets(self.currency)
        self.markets_at[self.currency] = time.time()   # also on failure, so errors don't hammer
        if err:
            self.message = err
        else:
            self.markets[self.currency] = data
            self.updated[self.currency] = time.time()
            self.message = ""

    def refresh_chart(self, force=False):
        key = (self.coin[0], self.currency, self.range[2])
        entry = self.charts.get(key)
        if not force and entry and time.time() - entry[0] < self.range[4]:
            return
        if not force and key in self.failed and time.time() - self.failed[key][0] < RETRY_SECONDS:
            return
        self.paint_loading(f"{self.coin[1]} {self.range[1]} chart")
        data, err = fetch_chart(*key)
        if err:
            self.message = err
            self.failed[key] = (time.time(), err)     # an older chart, if any, stays on screen
        else:
            self.charts[key] = (time.time(), data)
            self.failed.pop(key, None)
            self.message = ""

    def paint_loading(self, what):
        self.loading = f"loading {what}…"
        self.paint()
        self.loading = ""

    # ------------------------------------------------------------ drawing

    def draw(self, stdscr):
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        if h < MIN_H or w < MIN_W:
            put(stdscr, 0, 0, f"Window too small ({w}×{h}), need {MIN_W}×{MIN_H}.", w)
            return
        cur = self.currency
        row = 0

        at = self.updated.get(cur)
        status = self.loading or (f"updated {datetime.datetime.fromtimestamp(at):%H:%M:%S}" if at else "")
        draw_views(stdscr, "prices", status, w)
        row += 1

        # Coin table.
        periods = ["1h", "24h", "7d"] if w >= 66 else ["24h", "7d"]
        spark_w = max(0, w - 36 - 10 * len(periods))
        header = f"   {'coin':<15}{'price':>14}" + "".join(f"{p:>10}" for p in periods)
        if spark_w >= 6:
            header += "   " + "7 days".ljust(spark_w)
        put(stdscr, row + 1, 0, header, w, curses.color_pair(5))
        row += 2
        for i, (cid, sym, name) in enumerate(COINS):
            m = self.markets.get(cur, {}).get(cid)
            sel = i == self.selected
            attr = curses.A_BOLD if sel else curses.A_NORMAL
            put(stdscr, row, 0, (" ▶ " if sel else "   ") + f"{sym:<5}{name:<10}", w,
                curses.color_pair(1) | attr if sel else attr)
            if m:
                put(stdscr, row, 18, f"{fmt_price(m.get('current_price'), cur):>14}", w, attr)
                col = 32
                for key in periods:
                    pct = m.get(f"price_change_percentage_{key}_in_currency")
                    put(stdscr, row, col, f"{fmt_pct(pct):>10}", w, change_attr(pct))
                    col += 10
                spark = (m.get("sparkline_in_7d") or {}).get("price") or []
                if spark_w >= 6 and spark:
                    first, last = spark[0], spark[-1]
                    put(stdscr, row, col + 3, sparkline(spark, spark_w), w,
                        change_attr(last - first))
            else:
                put(stdscr, row, 18, f"{'—':>14}", w, curses.color_pair(5))
            row += 1
        if self.book.entries:
            put_runs(stdscr, row, 0, self.holding_runs(), w)
        row += 1
        put(stdscr, row, 0, "─" * w, w, curses.color_pair(5))
        row += 1

        # Chart heading: coin, range tabs, and the change over the range.
        cid, sym, name = self.coin
        put(stdscr, row, 1, f"{name} ({sym}/{cur.upper()})", w, curses.A_BOLD)
        col = len(name) + len(sym) + len(cur) + 7
        for i, (_, label, *_rest) in enumerate(RANGES):
            text = f" {label} "
            put(stdscr, row, col, text, w, curses.A_REVERSE if i == self.range_i else curses.color_pair(5))
            col += len(text) + 1
        chart = self.chart()

        footer_rows = 4                               # crosshair, stats ×2, keys
        chart_h = h - row - 1 - 1 - footer_rows       # minus heading row and x axis
        show_volume = chart_h - VOLUME_ROWS >= 5 and bool(chart and chart[1])
        if show_volume:
            chart_h -= VOLUME_ROWS
        plot_w = w - Y_LABEL_W - 2
        row += 1

        if not chart:
            failed = self.failed.get((cid, cur, self.range[2]))
            text = "no chart data yet"
            if failed:
                wait = max(0, round(RETRY_SECONDS - (time.time() - failed[0])))
                text = f"chart unavailable: {failed[1]} — retrying in {wait}s"
            put(stdscr, row + chart_h // 2, Y_LABEL_W, text, w, curses.color_pair(5))
        else:
            row = self.draw_chart(stdscr, chart, row, chart_h, plot_w, show_volume, w)
        row = h - footer_rows
        self.draw_stats(stdscr, row, w, chart)
        if self.note:
            put(stdscr, h - 1, 1, self.note, w, curses.color_pair(3))
        elif self.message:
            put_runs(stdscr, h - 1, 0, [(f" {self.message} ", curses.color_pair(4) | curses.A_REVERSE),
                                        ("  r retry  q quit", curses.color_pair(5))], w)
        else:
            other = self.next_currency().upper()
            keys = ["↑↓ coin", "⏎ transactions", "s saved", "1-5 range", "←→ inspect", "space hide", f"c {other}",
                    "r refresh", "q quit"]
            for spare in ("space hide", "r refresh", "←→ inspect", "q quit"):
                if sum(len(k) + 2 for k in keys) >= w:
                    keys.remove(spare)
            put_runs(stdscr, h - 1, 0, [(f" {k} ", curses.color_pair(5)) for k in keys], w)

    def holding_runs(self):
        """The line on the saved addresses: their total, what's pending, and each coin's part."""
        dim, cur, markets = curses.color_pair(5), self.currency, self.markets.get(self.currency)
        money, unknown, coins, pending, change = self.book.total(markets)
        if unknown == len(self.book.entries):
            text = "loading…" if self.book.busy else "unknown for now" if markets else "no prices to value it"
            return [("   you hold  ", dim), (text, dim)]
        runs = [("   you hold  ", dim), (fmt_money(money, cur), curses.A_BOLD)]
        if unknown:
            runs.append((f" + {unknown} unknown", dim))
        if pending:
            sign = "+" if change > 0 else "−" if change < 0 else ""
            runs.append((f"   ⧗ {pending} pending" + (f" {sign}{fmt_money(abs(change), cur)}" if change else ""),
                         curses.color_pair(3)))
        for coin in CHAINS:
            if coin in coins:
                runs += [(f"   {coin.upper()} ", dim), (short_amount(coin, coins[coin]), curses.A_NORMAL)]
        return runs

    def draw_chart(self, stdscr, chart, row, chart_h, plot_w, show_volume, w):
        prices, volumes = chart
        cur = self.currency
        start, end = prices[0][0], prices[-1][0]
        cols = resample(prices, plot_w * 2, start, end)
        lo, hi = min(cols), max(cols)
        pad = (hi - lo) * 0.04 or hi * 0.01 or 1
        lo_ax, hi_ax = lo - pad, hi + pad
        up = cols[-1] >= cols[0]
        line_attr = curses.color_pair(2 if up else 4)

        lines = braille_chart(cols, plot_w, chart_h, lo_ax, hi_ax)
        tick_step = max(2, chart_h // 4)
        tick_rows = set(range(0, chart_h, tick_step))
        for r, text in enumerate(lines):
            y = row + r
            if r in tick_rows:
                value = hi_ax - (hi_ax - lo_ax) * (r * 4 + 1.5) / (chart_h * 4 - 1)   # cell middle
                put(stdscr, y, 0, f"{fmt_axis(value, cur):>{Y_LABEL_W - 2}} ┤", w, curses.color_pair(5))
            else:
                put(stdscr, y, Y_LABEL_W - 1, "│", w, curses.color_pair(5))
            put(stdscr, y, Y_LABEL_W + 1, text, w, line_attr)

        cursor = None if self.cursor is None else min(self.cursor, plot_w - 1)
        if cursor is not None:
            cx = Y_LABEL_W + 1 + cursor
            for r in range(chart_h):
                ch = lines[r][cursor]
                put(stdscr, row + r, cx, "│" if ch == " " else ch, w,
                    curses.color_pair(3) | (curses.A_REVERSE if ch != " " else 0))
        row += chart_h

        # X axis with time labels.
        put(stdscr, row, Y_LABEL_W - 1, "└" + "─" * (plot_w + 1), w, curses.color_pair(5))
        fmt = self.range[3]
        label_w = len(datetime.datetime.fromtimestamp(end).strftime(fmt))
        step = max(label_w + 4, 14)
        x = 0
        while x + label_w <= plot_w:
            t = start + (end - start) * (x + label_w / 2) / plot_w
            put(stdscr, row, Y_LABEL_W + 1 + x, f" {datetime.datetime.fromtimestamp(t).strftime(fmt)} ", w,
                curses.color_pair(5))
            x += step
        row += 1

        if show_volume:
            vols = bucket_means(volumes, plot_w, start, end)
            bars = bar_rows(vols, VOLUME_ROWS)
            put(stdscr, row, 0, f"{'24h vol':>{Y_LABEL_W - 2}}", w, curses.color_pair(5))
            for r, text in enumerate(bars):
                put(stdscr, row + r, Y_LABEL_W + 1, text, w, curses.color_pair(6))
                if cursor is not None:
                    put(stdscr, row + r, Y_LABEL_W + 1 + cursor, text[cursor], w, curses.color_pair(3))
            row += VOLUME_ROWS
        return row

    def draw_stats(self, stdscr, row, w, chart):
        cur = self.currency
        m = self.market()
        dim = curses.color_pair(5)
        if chart:
            prices, _ = chart
            first, last = prices[0][1], prices[-1][1]
            hi = max(p for _, p in prices)
            lo = min(p for _, p in prices)
            plot_w = w - Y_LABEL_W - 2
            if self.cursor is not None:
                start, end = prices[0][0], prices[-1][0]
                c = min(self.cursor, plot_w - 1)
                t = start + (end - start) * (c + 0.5) / plot_w
                vals = resample(prices, plot_w, start, end)
                v = vals[c]
                line = [(f" {datetime.datetime.fromtimestamp(t):%a %d %b %Y %H:%M}  ", curses.color_pair(3)),
                        (fmt_price(v, cur), curses.A_BOLD),
                        (f"  {fmt_pct((v / first - 1) * 100)} from start of range", change_attr(v - first)),
                        (f"   {fmt_pct((last / v - 1) * 100)} since", change_attr(last - v))]
            else:
                line = [(f" {self.range[1]} change ", dim),
                        (fmt_pct((last / first - 1) * 100), change_attr(last - first) | curses.A_BOLD),
                        (f" ({fmt_price(last - first, cur)})", change_attr(last - first)),
                        ("   high ", dim), (fmt_price(hi, cur), curses.A_NORMAL),
                        ("   low ", dim), (fmt_price(lo, cur), curses.A_NORMAL)]
            put_runs(stdscr, row, 0, line, w)
        if m:
            ath = m.get("ath")
            ath_date = (m.get("ath_date") or "")[:10]
            supply = m.get("circulating_supply")
            max_supply = m.get("max_supply")
            runs = [(" rank ", dim), (f"#{m.get('market_cap_rank') or '—'}", curses.A_NORMAL),
                    ("   mcap ", dim), (fmt_big(m.get("market_cap"), cur), curses.A_NORMAL),
                    ("   24h vol ", dim), (fmt_big(m.get("total_volume"), cur), curses.A_NORMAL),
                    ("   supply ", dim), (fmt_big(supply), curses.A_NORMAL),
                    (f" / {fmt_big(max_supply)}" if max_supply else " (no cap)", dim)]
            put_runs(stdscr, row + 1, 0, runs, w)
            runs = [(" ATH ", dim), (fmt_price(ath, cur), curses.A_NORMAL),
                    (f" {fmt_pct(m.get('ath_change_percentage'))} ({ath_date})", dim)]
            for key in ("30d", "1y"):
                pct = m.get(f"price_change_percentage_{key}_in_currency")
                runs += [(f"   {key} ", dim), (fmt_pct(pct), change_attr(pct))]
            put_runs(stdscr, row + 2, 0, runs, w)

    def handle(self, key, stdscr):
        """Returns False to quit."""
        if key in (ord("q"), ord("Q")):
            return False
        if key in (curses.KEY_UP, ord("k")):
            self.selected = (self.selected - 1) % len(COINS)
        elif key in (curses.KEY_DOWN, ord("j")):
            self.selected = (self.selected + 1) % len(COINS)
        elif key in (ord("\t"), ord("]")):
            self.range_i = (self.range_i + 1) % len(RANGES)
        elif key in (curses.KEY_BTAB, ord("[")):
            self.range_i = (self.range_i - 1) % len(RANGES)
        elif key in (ord(r[0]) for r in RANGES):
            self.range_i = next(i for i, r in enumerate(RANGES) if ord(r[0]) == key)
        elif key in (curses.KEY_LEFT, ord("h"), curses.KEY_RIGHT, ord("l")):
            plot_w = stdscr.getmaxyx()[1] - Y_LABEL_W - 2
            step = -1 if key in (curses.KEY_LEFT, ord("h")) else 1
            if self.cursor is None:
                self.cursor = plot_w - 1
            else:
                self.cursor = max(0, min(plot_w - 1, self.cursor + step))
        elif key in (curses.KEY_SLEFT, ord("H")):
            if self.cursor is not None:
                self.cursor = max(0, self.cursor - 10)
        elif key in (curses.KEY_SRIGHT, ord("L")):
            if self.cursor is not None:
                self.cursor = min(stdscr.getmaxyx()[1] - Y_LABEL_W - 3, self.cursor + 10)
        elif key == ord(" "):
            self.cursor = None
        elif key == ord("c"):
            self.currency = self.next_currency()
        elif key == ord("r"):
            self.message = ""
            self.refresh_markets(force=True)
            self.refresh_chart(force=True)
        return True


# ---------------------------------------------------------------- saved, full screen


class SavedView:
    """The saved addresses: name, balance, worth and what's pending, with a total."""

    def __init__(self, app):
        self.app, self.stdscr, self.book, self.prices = app, app.stdscr, app.book, app.prices
        self.sel = self.top = 0
        self.message = ""
        self.asking = None           # the address to forget, once y is pressed

    @property
    def entry(self):
        entries = self.book.entries
        self.sel = max(0, min(self.sel, len(entries) - 1))
        return entries[self.sel] if entries else None

    def draw(self):
        scr, dim = self.stdscr, curses.color_pair(5)
        scr.erase()
        h, w = scr.getmaxyx()
        if h < MIN_H or w < MIN_W:
            put(scr, 0, 0, f"Window too small ({w}×{h}), need {MIN_W}×{MIN_H}.", w)
            scr.refresh()
            return
        cur, markets = self.prices.currency, self.prices.markets.get(self.prices.currency)
        state = self.prices.loading or ("loading balances…" if self.book.busy else self.prices.age())
        draw_views(scr, "saved", state, w)
        chosen, entries = self.entry, self.book.entries
        if not entries:
            for y, text in ((3, "No addresses saved yet."), (5, "Paste one here to open it, then press s to save it under a name."),
                            (6, "Its balance then shows here and in Prices."),
                            (8, "Saved balances are asked for again every 5 minutes: Bitcoin's from"),
                            (9, "Blockstream, Dogecoin's from BlockCypher, Ethereum's from a public node.")):
                put(scr, y, 2, text, w, 0 if y == 3 else dim)
        else:
            self.draw_list(h, w, chosen, entries, markets, cur)
        put(scr, h - 2, 1, self.message, w, curses.color_pair(3))
        keys = [f"↑↓ choose  ⏎ open  e rename  x forget  r refresh  $ {self.prices.next_currency().upper()}  n new  p prices  q quit",
                "↑↓ ⏎ open  e rename  x forget  r refresh  n new  p prices"]
        if not entries:
            keys = ["paste or n new address  p prices  q quit"]
        put(scr, h - 1, 1, next((k for k in keys if cwidth(k) + 2 <= w), keys[-1]), w, dim)
        scr.refresh()

    def draw_list(self, h, w, chosen, entries, markets, cur):
        scr, dim = self.stdscr, curses.color_pair(5)
        cells = []
        for e in entries:
            holding = self.book.holdings.get(e["address"])
            money = money_of(markets, e["coin"], holding.held) if holding else None
            waiting = "?" if e["address"] in self.book.errors else "…" if self.book.busy else "?"
            cells.append((short_amount(e["coin"], holding.held) if holding else waiting,
                          fmt_money(money, cur) if money is not None else "—", holding))
        money, unknown, _, pending, _ = self.book.total(markets)
        total = fmt_money(money, cur) if unknown < len(entries) else "—"
        bal_w = max(12, *(len(c[0]) for c in cells))
        val_w = max(10, len(total), *(len(c[1]) for c in cells))
        name_w = max(8, min(NAME_LEN + 1, w - (3 + 2 + 5 + 1 + bal_w + 2 + val_w + 1)))
        put(scr, 2, 0, f"   {'  name':<{name_w + 2}}{'coin':<5} {'balance':>{bal_w}}  {'worth':>{val_w}}", w, dim)
        page = h - 3 - 8                    # a rule and the total, the address and two lines on it, message, keys
        self.top = max(self.sel - page + 1, min(self.top, self.sel))
        self.top = max(0, min(self.top, len(entries) - page))
        for y, (e, (balance, worth, holding)) in enumerate(list(zip(entries, cells))[self.top:self.top + page], 3):
            here = e is chosen
            attr = curses.A_BOLD | curses.color_pair(1) if here else 0
            put(scr, y, 0, " ▶ " if here else "   ", w, attr)
            if holding and holding.pending:
                put(scr, y, 3, "⧗", w, curses.color_pair(3) | curses.A_BOLD)
            put(scr, y, 5, f"{pad(e['name'], name_w)}{e['coin'].upper():<5} ", w, attr)
            x = 5 + name_w + 6
            stale = e["address"] in self.book.errors
            put(scr, y, x, f"{balance:>{bal_w}}  {worth:>{val_w}}", w,
                dim if stale or not holding else curses.A_BOLD if here else 0)
        y = 3 + min(page, len(entries))
        end = 5 + name_w + 6 + bal_w + 2 + val_w
        put(scr, y, 5, "─" * (end - 5), w, dim)
        room, label = end - 5 - len(total) - 1, "total"
        shown = f"  ({self.top + 1}–{self.top + page} of {len(entries)} shown)" if len(entries) > page else ""
        for part in (f", without {unknown} unknown" if unknown else "", f", {pending} pending" if pending else "", shown):
            if len(label + part) <= room:
                label += part
        put(scr, y + 1, 5, label, w, dim)
        put(scr, y + 1, end - len(total), total, w, curses.A_BOLD)

        address, holding = chosen["address"], self.book.holdings.get(chosen["address"])
        put(scr, h - 5, 1, address, w, curses.color_pair(1))
        if holding:
            text = f"{amount(chosen['coin'], holding.held)}, checked {self.book.checked[address]:%H:%M}"
            put(scr, h - 4, 1, text, w, dim)
            if holding.pending:
                put(scr, h - 3, 1, "⧗ " + pending_text(chosen["coin"], holding, markets, cur), w, curses.color_pair(3))
            else:
                put(scr, h - 3, 1, "nothing pending", w, dim)
        if address in self.book.errors:
            put(scr, h - 4, 1, pad(f"last check failed: {self.book.errors[address]}", w - 3), w, curses.color_pair(4))

    def handle(self, key):
        """Returns False to quit."""
        asked, self.asking, self.message = self.asking, None, ""
        entry = self.entry
        if asked:
            if key in (ord("y"), ord("Y")):
                name = self.book.name(asked)
                error = self.book.forget(asked)
                self.message = f"Not forgotten: {error}" if error else f"Forgot {name}"
            else:
                self.message = "Kept"
            return True
        if key in (ord("q"), ord("Q")):
            return False
        if key in (ord("n"), ord("N"), ord("/")):
            self.app.show("tx")
            self.app.tx.ask_hash()
        elif not entry:
            pass
        elif key in (curses.KEY_UP, ord("k")):
            self.sel -= 1
        elif key in (curses.KEY_DOWN, ord("j")):
            self.sel += 1
        elif key in (curses.KEY_HOME, ord("g")):
            self.sel = 0
        elif key in (curses.KEY_END, ord("G")):
            self.sel = len(self.book.entries) - 1
        elif key in (curses.KEY_ENTER, 10, 13):
            self.app.show("tx")
            self.app.tx.open_address((entry["coin"], None, entry["address"]))
        elif key == ord("e"):
            self.message = ask_name(self.app.tx, self.book, entry["coin"], entry["address"], self.draw)
        elif key == ord("x"):
            self.asking = entry["address"]
            self.message = f"Forget {entry['name']}? y to forget it, any other key to keep it"
        elif key == ord("r"):
            self.book.refresh(force=True)
        return True


# ---------------------------------------------------------------- app


def draw_views(stdscr, current, status, w, attr=None):
    """The first row of every view: which there are, and what state the prices are in."""
    x = 1
    for key, name in (("prices", "Prices"), ("tx", "Transactions"), ("saved", "Saved")):
        text = f" {name} "
        put(stdscr, 0, x, text, w, curses.color_pair(1) | curses.A_BOLD | (curses.A_REVERSE if key == current else 0))
        x += len(text) + 1
    if x + len(status) + 1 < w:
        put(stdscr, 0, w - len(status) - 1, status, w, curses.color_pair(5) if attr is None else attr)


class App:
    """The three views, and going from one to another."""

    def __init__(self, stdscr, args):
        self.stdscr = stdscr
        self.view = "prices"
        self.book = Book()
        self.prices = PriceView(args.currency, self.draw, self.book)
        self.tx = TxView(stdscr, args.testnet, self.prices, self.book)
        self.saved = SavedView(self)

    def draw(self):
        if self.view == "prices":
            self.prices.draw(self.stdscr)
            self.stdscr.refresh()
        else:
            (self.tx if self.view == "tx" else self.saved).draw()

    def refresh(self):
        """Fetches what the open view shows and is due. The saved addresses are only sent out while
        their balances are on screen."""
        if self.view == "prices":
            self.prices.refresh_markets()
            self.prices.refresh_chart()
        elif not self.tx.testnet:
            self.prices.refresh_markets(every=WORTH_SECONDS)
        if self.view != "tx":
            self.book.refresh()

    def show(self, view):
        """Opens a view on the coin the other one was on."""
        if view == self.view:
            return
        self.saved.asking = None
        if self.view == "prices":
            coin = self.prices.coin[1].lower()
        elif self.view == "tx":
            coin = self.tx.tab.coin
        else:
            coin = self.saved.entry["coin"] if self.saved.entry else None
        if view == "saved":
            if self.tx.testnet:
                self.tx.say("Saved addresses are on the main networks: run without --testnet for them")
                self.prices.note = self.tx.message
                return
            self.saved.message = ""
        elif view == "tx" and coin:
            self.tx.select(coin)
        elif view == "prices" and coin:
            self.prices.selected = next(i for i, c in enumerate(COINS) if c[1].lower() == coin)
        self.view = view

    def pasted(self, key):
        """The text, if a hash or address was pasted into Prices or Saved, where its characters are all keys
        (the q in bc1q… would quit). A paste arrives at once, so the rest is already waiting;
        anything shorter goes back to be read as keys."""
        def letter(k):
            return 0 <= k < 128 and chr(k).isalnum()

        if not letter(key):
            return None
        got = [key]
        self.stdscr.nodelay(True)
        try:
            while len(got) < 100:
                k = self.stdscr.getch()
                if not letter(k):
                    if k != -1:
                        curses.ungetch(k)
                    break
                got.append(k)
        finally:
            self.stdscr.timeout(TICK_MS)
        if len(got) >= PASTE_LEN and len(set(got)) > 5:        # not a key held down
            return "".join(map(chr, got))
        for k in reversed(got[1:]):
            curses.ungetch(k)
        return None

    def handle(self, key):
        """Returns False to quit."""
        if key == curses.KEY_F1:
            self.show("prices")
        elif key == curses.KEY_F2:
            self.show("tx")
        elif key == curses.KEY_F3:
            self.show("saved")
        elif key == ord("$"):
            self.prices.currency = self.prices.next_currency()
        elif self.view != "prices" and key in (ord("p"), ord("P")) and not self.saved.asking:
            self.show("prices")
        elif self.view == "tx":
            tab = self.tx.tab
            if tab.view == "address" and key in (curses.KEY_BACKSPACE, 127, 8, 27) and self.tx.saved_name():
                self.saved.sel = next(i for i, e in enumerate(self.book.entries) if e["address"] == tab.listing.address)
                self.show("saved")
            else:
                return self.tx.handle(key)
        else:
            self.prices.note = ""
            text = None if self.saved.asking else self.pasted(key)
            if text:
                self.show("tx")
                self.tx.ask_hash(text)
            elif self.view == "saved":
                return self.saved.handle(key)
            elif key in (ord("s"), ord("S")):
                self.show("saved")
            elif key in (curses.KEY_ENTER, 10, 13):
                if self.prices.coin[1].lower() in CHAINS:
                    self.show("tx")
                else:
                    self.prices.note = f"{self.prices.coin[2]}'s blockchain hides its transactions"
            else:
                return self.prices.handle(key, self.stdscr)
        return True


def run(stdscr, args):
    curses.curs_set(0)
    curses.start_color()
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_CYAN, -1)     # views, selection
    curses.init_pair(2, curses.COLOR_GREEN, -1)    # up, confirmed
    curses.init_pair(3, curses.COLOR_YELLOW, -1)   # crosshair, pending
    curses.init_pair(4, curses.COLOR_RED, -1)      # down, errors
    curses.init_pair(5, 8 if curses.COLORS > 8 else curses.COLOR_WHITE, -1)   # dim
    curses.init_pair(6, curses.COLOR_BLUE, -1)     # volume
    stdscr.timeout(TICK_MS)

    app = App(stdscr, args)
    app.prices.range_i = next(i for i, r in enumerate(RANGES) if r[1].lower() == args.range.lower())
    app.prices.selected = next(i for i, c in enumerate(COINS) if c[1] == (args.coin or "BTC"))
    if args.saved:
        app.show("saved")
    if args.tx or args.testnet or args.what:
        app.show("tx")
    if args.what:
        app.tx.open(args.what, only=args.coin and args.coin.lower())

    while True:
        app.refresh()
        app.draw()
        key = stdscr.getch()
        if key != -1 and not app.handle(key):
            return


def print_prices(currency):
    bold, dim, green, red, reset = (BOLD, DIM, GREEN, RED, RESET) if sys.stdout.isatty() else ("",) * 5
    markets, err = fetch_markets(currency)
    if err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    print(f"{dim}{'coin':<16}{'price':>14}{'1h':>10}{'24h':>10}{'7d':>10}   7 days{reset}")
    for cid, sym, name in COINS:
        m = markets.get(cid)
        if not m:
            print(f"{sym:<5}{name:<11}{'—':>14}")
            continue
        cells = []
        for key in ("1h", "24h", "7d"):
            pct = m.get(f"price_change_percentage_{key}_in_currency")
            color = dim if pct is None else green if pct >= 0 else red
            cells.append(f"{color}{fmt_pct(pct):>10}{reset}")
        spark = (m.get("sparkline_in_7d") or {}).get("price") or []
        color = green if spark and spark[-1] >= spark[0] else red
        print(f"{bold}{sym:<5}{reset}{name:<11}{bold}{fmt_price(m.get('current_price'), currency):>14}"
              f"{reset}{''.join(cells)}   {color}{sparkline(spark, 28)}{reset}")
    return 0


def print_saved(currency):
    """Prints the saved addresses with their balances, asked for one after another."""
    book = Book()
    if not book.entries:
        print("No addresses saved: open one in the full screen and press s.", file=sys.stderr)
        return 1
    markets, err = fetch_markets(currency)
    if err:
        print(f"No values in {currency.upper()}: {err}", file=sys.stderr)
    book.fetch(book.entries)
    name_w = max(cwidth(e["name"]) for e in book.entries)
    for e in book.entries:
        holding = book.holdings.get(e["address"])
        if holding:
            money = money_of(markets, e["coin"], holding.held)
            text = f"{amount(e['coin'], holding.held):>28}  {fmt_money(money, currency) if money is not None else '—':>14}"
        else:
            text = f"{'?':>28}  {'—':>14}"
        print(f"{pad(e['name'], name_w)}  {text}  {e['address']}")
        if holding and holding.pending:
            print(f"{'':{name_w}}  ⧗ {pending_text(e['coin'], holding, markets, currency)}")
        if e["address"] in book.errors:
            print(f"{e['name']}: {book.errors[e['address']]}", file=sys.stderr)
    money, unknown, *_ = book.total(markets)
    if unknown < len(book.entries):
        print(f"{pad('total', max(5, name_w))}  {'':>28}  {fmt_money(money, currency):>14}"
              + (f"  without {unknown} unknown" if unknown else ""))
    return 1 if book.errors else 0


def print_tx(text, coin, testnet, currency):
    """Prints a transaction or an address, at the prices now; returns the exit status."""
    tty = sys.stdout.isatty(), sys.stderr.isatty()

    def fail(message):
        print(f"{RED}{message}{RESET}" if tty[1] else message, file=sys.stderr)
        return 1

    def valued():
        """What amounts are worth, asked for only once there is something to value."""
        if testnet:
            return no_worth
        markets, err = fetch_markets(currency)
        if err:
            print(f"No values in {currency.upper()}: {err}", file=sys.stderr)
        return lambda coin, value: worth_text(markets, currency, coin, value)

    digits, has_prefix = parse_hash(text)
    address = None if digits else parse_address(text)
    if address:
        problem = address_problem(address, coin, testnet)
        if problem:
            return fail(problem if problem.endswith(("?", ".")) else f"{problem}.")
        listing, error = check_address(address[0], address[2], testnet)
        if error:
            return fail(f"Error: {CHAINS[address[0]]}: {error}")
        head, lines = render_listing(listing, worth=valued())
        text = "\n".join([head, *lines] + ([f"{DIM}… more in the full screen: ↓ past the last one{RESET}"]
                                           if listing.cursor else []))
        print(text if tty[0] else ANSI_RE.sub("", text))
        return 0
    if digits is None:
        return fail("Not a transaction hash or an address: a hash is 64 hex characters, after 0x for Ethereum.")
    if has_prefix and coin not in (None, "eth"):
        return fail(f"Invalid transaction hash: {CHAINS[coin]} hashes don't start with 0x.")
    if coin:
        result, error = check(coin, chain_id(coin, digits), testnet)
        error = f"{CHAINS[coin]}: {error}" if error else None
    else:
        coin, result, error = find(digits, has_prefix, "btc", testnet)
    if error:
        return fail(f"Error: {error}")
    text = result.text(valued())
    print(text if tty[0] else ANSI_RE.sub("", text))
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Live BTC, ETH, DOGE and XMR prices and charts, and the transactions of the first three.",
        epilog="A hash is looked up on each chain in turn unless --coin names one; one starting with 0x only on "
               "Ethereum. An address says which coin it is.")
    parser.add_argument("what", nargs="?", metavar="hash-or-address",
                        help="open a transaction hash (64 hex characters, after 0x for Ethereum) or an address")
    parser.add_argument("--tx", action="store_true", help="start in Transactions")
    parser.add_argument("--saved", action="store_true", help="start in Saved, or with --once print it")
    parser.add_argument("--currency", default=CURRENCIES[0], type=str.lower,
                        help=f"quote currency, e.g. usd, eur, gbp (default {CURRENCIES[0]})")
    parser.add_argument("-c", "--coin", choices=[c[1] for c in COINS], type=str.upper,
                        help="coin selected at start (default BTC); with a hash, look on its chain only")
    parser.add_argument("--range", default=RANGES[DEFAULT_RANGE][1],
                        choices=[r[1] for r in RANGES], type=str.upper, help="chart range at start")
    parser.add_argument("--testnet", action="store_true",
                        help="transactions of the test network (Sepolia for Ethereum; not for Dogecoin)")
    parser.add_argument("--once", action="store_true",
                        help="print the prices, or the transaction or address given, and exit")
    args = parser.parse_args()
    if args.saved and (args.what or args.tx or args.testnet):
        parser.error("--saved goes with neither a hash or address, --tx nor --testnet")
    if args.coin == "XMR" and (args.what or args.tx or args.testnet):
        parser.error("Monero has prices only: its blockchain hides addresses and amounts")
    if args.testnet and args.coin == "DOGE":
        parser.error("--testnet is not available for Dogecoin")
    if args.once or not (sys.stdin.isatty() and sys.stdout.isatty()):
        if args.what:
            raise SystemExit(print_tx(args.what, args.coin and args.coin.lower(), args.testnet, args.currency))
        if args.tx or args.testnet:
            parser.error("give a transaction hash or an address to print")
        raise SystemExit((print_saved if args.saved else print_prices)(args.currency))
    locale.setlocale(locale.LC_ALL, "")
    curses.set_escdelay(25)
    try:
        curses.wrapper(run, args)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
