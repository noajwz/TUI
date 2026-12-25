#!/usr/bin/env python3
"""Transaction checker — paste a Bitcoin, Dogecoin or Ethereum transaction hash and see its status,
amounts, fee and confirmations. The coin is found by looking the hash up, each coin has its own tab,
and `r` checks again, so a transaction can be kept open until it has enough confirmations.

Paste an address instead to see its balance, what's pending (in the mempool, or sent from it and
not yet in a block) and its latest transactions, pending first; Enter opens one, Backspace goes back.

With --once, or when the output is piped, it prints the transaction or address and exits instead.
"""

import argparse
import curses
import datetime
import hashlib
import json
import locale
import re
import sys
import unicodedata
import urllib.error
import urllib.request

USER_AGENT = "tx-check/1.0"
TXID_RE = re.compile(r"^[0-9a-fA-F]{64}$")

COINS = {"btc": "Bitcoin", "doge": "Dogecoin", "eth": "Ethereum"}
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

MIN_W, MIN_H = 50, 10
CHROME_ROWS = 4            # tabs and a rule above the transaction, status and keys below it


def api_base(testnet):
    return "https://blockstream.info/testnet/api" if testnet else "https://blockstream.info/api"


def api_get(url, body=None):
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
        return api_get(url, body), None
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


def render_btc(tx, txid, testnet, tip_height=None):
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
                       if fee is not None and tx.get("weight") else ""))
    out.append("")

    out.append(f"{BOLD}Inputs{RESET} ({len(vin)}){'' if is_coinbase else f', total {fmt_btc(total_in)}'}")
    for i, v in enumerate(vin):
        if v.get("is_coinbase"):
            out.append(f"  [{i}] {DIM}coinbase{RESET}")
            continue
        prevout = v.get("prevout", {})
        addr = prevout.get("scriptpubkey_address", "(no address / script)")
        value = prevout.get("value")
        out.append(f"  [{i}] {addr}  {fmt_btc(value) if value is not None else ''}")
    out.append("")

    out.append(f"{BOLD}Outputs{RESET} ({len(vout)}), total {fmt_btc(total_out)}")
    for i, v in enumerate(vout):
        addr = v.get("scriptpubkey_address", "(unspendable / OP_RETURN)")
        value = v.get("value", 0)
        spent_marker = ""
        out.append(f"  [{i}] {addr}  {fmt_btc(value)}{spent_marker}")

    return "\n".join(out)


def render_doge(tx, txid):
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
        out.append(f"{BOLD}Fee:{RESET}    {fmt_doge(fee)}{rate}")
    else:
        out.append(f"{BOLD}Fee:{RESET}    unknown")
    out.append("")

    # Both lists can be cut short by the API, so the totals come from the
    # transaction itself rather than from adding up what was listed.
    n_in = tx.get("vin_sz", len(inputs))
    n_out = tx.get("vout_sz", len(outputs))
    total_in = "" if is_coinbase or fee is None else f", total {fmt_doge(total_out + fee)}"
    out.append(f"{BOLD}Inputs{RESET} ({n_in}){total_in}")
    for i, v in enumerate(inputs):
        if v.get("output_index") == -1:
            out.append(f"  [{i}] {DIM}coinbase{RESET}")
            continue
        addr = ", ".join(v.get("addresses") or []) or "(no address / script)"
        value = v.get("output_value")
        out.append(f"  [{i}] {addr}  {fmt_doge(value) if value is not None else ''}")
    if n_in > len(inputs):
        out.append(f"  {DIM}… {n_in - len(inputs)} more not shown{RESET}")
    out.append("")

    out.append(f"{BOLD}Outputs{RESET} ({n_out}), total {fmt_doge(total_out)}")
    for i, v in enumerate(outputs):
        addr = ", ".join(v.get("addresses") or []) or "(unspendable / OP_RETURN)"
        out.append(f"  [{i}] {addr}  {fmt_doge(v.get('value', 0))}")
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


def render_eth(tx, txid, testnet):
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
    out.append(f"{BOLD}Value:{RESET}  {fmt_eth(tx.get('value') or 0)}")
    if tx.get("method"):
        out.append(f"{BOLD}Method:{RESET} {clean(tx['method'])}")
    out.append("")

    fee = tx.get("fee") or {}
    if fee.get("value") is not None:
        upto = "up to " if fee.get("type") == "maximum" else ""
        out.append(f"{BOLD}Fee:{RESET}    {upto}{fmt_eth(fee['value'])}")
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
        out.append(f"{DIM}Blockscout gave no answer, so this came straight from a node: no token "
                   f"transfers or names. Try again in a few minutes for those.{RESET}")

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
    """One answer from the chain: the rendered transaction and what a refresh is compared on."""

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
        return Check(render_eth(tx, txid, testnet), tx.get("block_number") is not None,
                     tx.get("confirmations")), None
    if coin == "doge":
        tx, error = fetch_doge(txid)
        if error:
            return None, error
        return Check(render_doge(tx, txid), (tx.get("block_height") or -1) >= 0, tx.get("confirmations")), None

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
    return Check(render_btc(tx, txid, testnet, tip_height), mined, confirmations), None


def parse_hash(text):
    """(64 hex digits, whether 0x came before them), or (None, False) if it isn't a hash."""
    text = text.strip().lower()
    has_prefix = text.startswith("0x")
    digits = text[2:] if has_prefix else text
    return (digits, has_prefix) if TXID_RE.match(digits) else (None, False)


def chain_id(coin, digits):
    return "0x" + digits if coin == "eth" else digits


def coins_for(testnet):
    return [c for c in COINS if not (testnet and c == "doge")]


def find(digits, has_prefix, first, testnet, progress=lambda coin: None):
    """Look a hash up chain by chain, `first` first. Returns (coin, Check, None) or (None, None, error).

    Bitcoin and Dogecoin hashes look identical, so which chain knows the hash is the only way to
    tell them apart. 0x settles it without asking the others.
    """
    if has_prefix:
        coins = ["eth"]
    else:
        coins = sorted(coins_for(testnet), key=lambda c: c != first)
    missing, failed = [], []
    for coin in coins:
        progress(coin)
        result, error = check(coin, chain_id(coin, digits), testnet)
        if result:
            return coin, result, None
        if error == "not found":
            missing.append(COINS[coin])
        else:
            failed.append(f"{COINS[coin]}: {error}")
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


class Listing:
    """An address: what it holds and what's pending (rendered), and its transactions, pending ones
    first and then newest first. Each item: txid, mined, confirmations, when, net (what it did to
    this address's balance) and double_spend. `cursor` fetches the next page, None at the end."""

    def __init__(self, coin, address, testnet, summary, items, cursor, note=""):
        self.coin, self.address, self.testnet = coin, address, testnet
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


def render_btc_address(info, address, testnet):
    chain, pool = info.get("chain_stats") or {}, info.get("mempool_stats") or {}
    held = chain.get("funded_txo_sum", 0) - chain.get("spent_txo_sum", 0)
    coming = pool.get("funded_txo_sum", 0) - pool.get("spent_txo_sum", 0)
    out = [f"{BOLD}{CYAN}Address {address}{RESET}",
           f"{DIM}Bitcoin {'testnet' if testnet else 'mainnet'} · "
           f"https://blockstream.info/{'testnet/' if testnet else ''}address/{address}{RESET}",
           "=" * min(78, len(address) + 8), "",
           f"{BOLD}Balance:{RESET}  {amount('btc', held)}"]
    out += pending_lines("btc", pool.get("tx_count", 0), coming, held)
    out.append(f"{BOLD}Received:{RESET} {amount('btc', chain.get('funded_txo_sum', 0))}    "
               f"{BOLD}Sent:{RESET} {amount('btc', chain.get('spent_txo_sum', 0))}")
    out.append(f"{BOLD}Transactions:{RESET} {chain.get('tx_count', 0) + pool.get('tx_count', 0):,}")
    return "\n".join(out)


def pending_lines(coin, count, change, held):
    if not count:
        return [f"{DIM}Nothing pending{RESET}"]
    return [f"{YELLOW}{BOLD}⧗ Pending:{RESET} {amount(coin, change, signed=True).strip()} in "
            f"{plural(count, 'unconfirmed transaction')}, {amount(coin, held + change)} once confirmed"]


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


def render_doge_address(d, address):
    held, coming = d.get("balance", 0), d.get("unconfirmed_balance", 0)
    out = [f"{BOLD}{CYAN}Address {address}{RESET}",
           f"{DIM}Dogecoin mainnet · https://live.blockcypher.com/doge/address/{address}/{RESET}",
           "=" * min(78, len(address) + 8), "",
           f"{BOLD}Balance:{RESET}  {amount('doge', held)}"]
    out += pending_lines("doge", d.get("unconfirmed_n_tx", 0), coming, held)
    out.append(f"{BOLD}Received:{RESET} {amount('doge', d.get('total_received', 0))}    "
               f"{BOLD}Sent:{RESET} {amount('doge', d.get('total_sent', 0))}")
    out.append(f"{BOLD}Transactions:{RESET} {d.get('final_n_tx', d.get('n_tx', 0)):,}")
    return "\n".join(out)


def render_eth_address(address, testnet, held, waiting, nonce, cypher):
    out = [f"{BOLD}{CYAN}Address {address}{RESET}",
           f"{DIM}Ethereum {'Sepolia testnet' if testnet else 'mainnet'} · {eth_base(testnet)}/address/{address}{RESET}",
           "=" * min(78, len(address) + 8), "",
           f"{BOLD}Balance:{RESET}  {amount('eth', held) if held is not None else 'unknown'}"]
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


def check_address(coin, address, testnet):
    """An address's balance, what's pending and its latest transactions: (Listing, None) or (None, error)."""
    if coin == "btc":
        page, error = btc_page(address, testnet)
        if error:
            return None, error
        info, items, cursor = page
        return Listing(coin, address, testnet, render_btc_address(info, address, testnet), items, cursor), None
    if coin == "doge":
        page, error = cypher_page("doge", address)
        if error:
            return None, error
        d, items, cursor = page
        return Listing(coin, address, testnet, render_doge_address(d, address), items, cursor), None

    held, node_error = eth_number("eth_getBalance", address, testnet, "latest")
    nonce, _ = eth_number("eth_getTransactionCount", address, testnet, "latest")
    queued, _ = eth_number("eth_getTransactionCount", address, testnet, "pending")
    waiting = max(0, queued - nonce) if queued is not None and nonce is not None else 0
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
    return Listing(coin, address, testnet, render_eth_address(address, testnet, held, waiting, nonce, cypher),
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


def render_rows(listing, width=None):
    """One line for each transaction: status, time, what it did to the balance, and the hash (cut
    in the middle to fit `width`)."""
    amounts = [amount(listing.coin, i["net"], signed=True) for i in listing.items]
    room = max([10] + [len(a) for a in amounts])
    dated = not width or 14 + 1 + 17 + room + 2 + 20 <= width      # the time goes first in a narrow window
    lines = []
    for item, value in zip(listing.items, amounts):
        if item["double_spend"] and not item["mined"]:      # once in a block it's the one that counts
            status = f"{RED}{'! double spend':<14}{RESET}"
        elif not item["mined"]:
            status = f"{YELLOW}{BOLD}{'⧗ pending':<14}{RESET}"
        elif item["confirmations"] is None:
            status = f"{GREEN}{'✔ in a block':<14}{RESET}"
        else:
            status = f"{GREEN}✔{RESET} {item['confirmations']:<12,}"
        colour = GREEN if item["net"] > 0 else ""
        prefix = 14 + 1 + (17 if dated else 0) + room + 2
        txid = shorten(item["txid"], width - prefix) if width else item["txid"]
        when = f"{item['when']:<16} " if dated else ""
        lines.append(f"{status} {when}{colour}{value:>{room}}{RESET if colour else ''}  {DIM}{txid}{RESET}")
    return lines


def render_listing(listing, width=None):
    """The whole address as text, for --once and the screen."""
    out = [listing.summary]
    if listing.note:
        out += ["", f"{DIM}{listing.note}{RESET}"]
    out += ["", f"{BOLD}Latest transactions{RESET} ({len(listing.items)}{'+' if listing.cursor else ''}), "
                f"pending first"]
    if not listing.items:
        out.append(f"  {DIM}none{RESET}")
    return "\n".join(out), render_rows(listing, width)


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


class App:
    def __init__(self, stdscr, testnet):
        self.stdscr = stdscr
        self.testnet = testnet
        self.tabs = [Tab(c) for c in coins_for(testnet)]
        self.current = 0
        self.message = ""
        self.style = "dim"
        curses.curs_set(0)
        curses.use_default_colors()
        curses.init_pair(1, curses.COLOR_CYAN, -1)
        curses.init_pair(2, curses.COLOR_GREEN, -1)
        curses.init_pair(3, curses.COLOR_YELLOW, -1)
        curses.init_pair(4, curses.COLOR_RED, -1)
        curses.init_pair(5, 8 if curses.COLORS > 8 else curses.COLOR_WHITE, -1)
        self.styles = {"36": curses.color_pair(1), "32": curses.color_pair(2), "33": curses.color_pair(3),
                       "31": curses.color_pair(4), "2": curses.color_pair(5), "1": curses.A_BOLD}
        self.styles.update(dim=self.styles["2"], good=self.styles["32"], bad=self.styles["31"])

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
            head, lines = render_listing(tab.listing, width)
            rows = wrap(head, width)
            self.first_item = len(rows)
            rows += [styled(line) for line in lines]
            if tab.listing.cursor:
                rows.append(styled(f"  {DIM}↓ past the last one loads more{RESET}"))
            return rows
        return wrap(tab.check.text, width) if tab.check else []

    def page(self):
        return max(1, self.stdscr.getmaxyx()[0] - CHROME_ROWS)

    def draw(self):
        self.stdscr.erase()
        h, w = self.stdscr.getmaxyx()
        if w < MIN_W or h < MIN_H:
            self.put(0, 0, f"Window too small, needs {MIN_W}×{MIN_H}")
            self.stdscr.refresh()
            return
        x = 1
        for i, tab in enumerate(self.tabs):
            if tab.view == "address":
                waiting = len(tab.listing.pending)
                mark = " @" + (f" ⧗{waiting}" if waiting else "")
            else:
                mark = " " + short_count(tab.check) if tab.check else ""
            label = f" {COINS[tab.coin]}{mark} "
            self.put(0, x, label, curses.A_REVERSE | curses.A_BOLD if i == self.current else 0)
            x += cwidth(label) + 1
        if self.testnet:
            self.put(0, w - 9, "testnet", self.styles["33"])
        self.put(1, 0, "─" * w, self.styles["dim"])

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
                self.put(2 + y, x, c, attr)
                x += cwidth(c)
        if not tab.check and tab.view == "tx":
            self.put(3, 2, f"No {COINS[tab.coin]} transaction or address open.")
            self.put(5, 2, "Paste a transaction hash or an address and press Enter.", self.styles["dim"])
            self.put(6, 2, "It opens in the tab of the coin it belongs to.", self.styles["dim"])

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
        if tab.view == "address":
            keys = "↑↓ choose  ⏎ open  r refresh  ←→ coin  paste or n new  q quit"
            short = "↑↓ ⏎ open  r refresh  ←→ coin  n new  q quit"
        elif tab.listing:
            keys = "⌫ back to the address  r refresh  ←→ coin  ↑↓ scroll  n new  q quit"
            short = "⌫ back  r refresh  ←→ coin  ↑↓ scroll  q quit"
        else:
            keys = "paste or n new hash or address  r refresh  ←→ coin  ↑↓ scroll  q quit"
            short = "n new  r refresh  ←→ coin  ↑↓ scroll  q quit"
        if len(keys) + 2 > w:
            keys = short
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
            self.say(f"{COINS[only]} hashes don't start with 0x", "bad")
            return
        if only:
            self.busy(f"Looking on {COINS[only]}…")
            coin = only
            result, error = check(only, chain_id(only, digits), self.testnet)
            error = f"{COINS[only]}: {error}" if error else None
        else:
            coin, result, error = find(digits, has_prefix, self.tab.coin, self.testnet,
                                       lambda c: self.busy(f"Looking on {COINS[c]}…"))
        curses.flushinp()
        if error:
            self.say(error, "bad")
            return
        self.current = next(i for i, t in enumerate(self.tabs) if t.coin == coin)
        self.tab.txid, self.tab.check, self.tab.top, self.tab.view = chain_id(coin, digits), result, 0, "tx"
        self.say(f"Found on {COINS[coin]}", "good")

    def open_address(self, parsed, only=None):
        coin, testnet, address = parsed
        problem = address_problem(parsed, only, self.testnet)
        if problem:
            self.say(problem, "bad")
            return
        self.busy(f"Looking up the address on {COINS[coin]}…")
        listing, error = check_address(coin, address, self.testnet)
        curses.flushinp()
        if error:
            self.say(f"{COINS[coin]}: {error}", "bad")
            return
        self.current = next(i for i, t in enumerate(self.tabs) if t.coin == coin)
        tab = self.tab
        tab.listing, tab.view, tab.sel, tab.top, tab.check, tab.txid = listing, "address", 0, 0, None, None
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
            self.say(f"{COINS[tab.coin]}: {error}", "bad")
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

    def prompt(self, label, initial=""):
        """A line of text typed on the status row, or None on Esc."""
        buf = list(initial)
        curses.curs_set(1)
        try:
            while True:
                self.draw()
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
                elif isinstance(key, str) and key.isprintable():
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
            self.stdscr.nodelay(False)
        if nxt == -1:
            return None
        if 0 <= nxt < 128 and chr(nxt) in B58:
            return "n" + chr(nxt)
        curses.ungetch(nxt)
        return None

    def handle(self, ch):
        """Returns False to quit. No command may use 0-9, a-f, m or t: those start a pasted hash or
        address (t and m begin testnet ones, and so does n, which pasted_after_n tells apart)."""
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


def address_problem(parsed, only, testnet):
    """Why an address can't be looked up here, or None: a mistake in it, the wrong network or coin."""
    coin, its_testnet, why = parsed
    if coin is None:
        return why[0].upper() + why[1:]
    if only and coin != only:
        return f"That's a {COINS[coin]} address, not {COINS[only]}"
    if its_testnet is not None and its_testnet != testnet:
        return "That's a testnet address: run with --testnet" if its_testnet else "That's a mainnet address: run without --testnet"
    return None


def run(stdscr, text, coin, testnet):
    app = App(stdscr, testnet)
    if coin:
        app.current = coins_for(testnet).index(coin)
    if text:
        app.open(text, only=coin)
    while True:
        app.draw()
        if not app.handle(stdscr.getch()):
            return


def print_once(text, coin, testnet):
    if not text:
        try:
            text = input("Transaction hash or address: ")
        except (EOFError, KeyboardInterrupt):
            return 0
    tty = sys.stdout.isatty(), sys.stderr.isatty()

    def fail(message):
        print(f"{RED}{message}{RESET}" if tty[1] else message, file=sys.stderr)
        return 1

    digits, has_prefix = parse_hash(text)
    address = None if digits else parse_address(text)
    if address:
        problem = address_problem(address, coin, testnet)
        if problem:
            return fail(problem if problem.endswith(("?", ".")) else f"{problem}.")
        listing, error = check_address(address[0], address[2], testnet)
        if error:
            return fail(f"Error: {COINS[address[0]]}: {error}")
        head, lines = render_listing(listing)
        text = "\n".join([head, *lines] + ([f"{DIM}… more in the full screen: ↓ past the last one{RESET}"]
                                           if listing.cursor else []))
        print(text if tty[0] else ANSI_RE.sub("", text))
        return 0
    if digits is None:
        return fail("Not a transaction hash or an address: a hash is 64 hex characters, after 0x for Ethereum.")
    if has_prefix and coin not in (None, "eth"):
        return fail(f"Invalid transaction hash: {COINS[coin]} hashes don't start with 0x.")
    if coin:
        result, error = check(coin, chain_id(coin, digits), testnet)
        error = f"{COINS[coin]}: {error}" if error else None
    else:
        coin, result, error = find(digits, has_prefix, "btc", testnet)
    if error:
        return fail(f"Error: {error}")
    print(result.text if tty[0] else ANSI_RE.sub("", result.text))
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Check a Bitcoin, Dogecoin or Ethereum transaction by its hash, or an address: its "
                    "balance, what's pending and its latest transactions.",
        epilog="Without --coin a hash is looked up on each chain in turn; one starting with 0x only on Ethereum. "
               "An address says which coin it is.")
    parser.add_argument("txid", nargs="?", metavar="hash-or-address",
                        help="a transaction hash (64 hex characters, after 0x for Ethereum) or an address")
    parser.add_argument("-c", "--coin", choices=COINS, help="look on this chain only")
    parser.add_argument("--testnet", action="store_true",
                        help="query testnet instead of mainnet (Sepolia for Ethereum; not for Dogecoin)")
    parser.add_argument("--once", action="store_true", help="print the transaction or address and exit")
    args = parser.parse_args()
    if args.coin == "doge" and args.testnet:
        parser.error("--testnet is not available for Dogecoin")
    if args.once or not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise SystemExit(print_once(args.txid, args.coin, args.testnet))
    locale.setlocale(locale.LC_ALL, "")
    curses.set_escdelay(25)
    try:
        curses.wrapper(run, args.txid, args.coin, args.testnet)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
