"""
Nexus Mutual RAMM - MCR floor monitor

Condition monitored:  Capital Pool < MCR + 5,000 ETH  (no ETH injection into RAMM)
Metric:               headroom = poolValue - MCR - 5000

Reads per cycle, all pinned to a single block for a consistent snapshot:
  Pool.getPoolValueInEth()  -> Capital Pool value (wei)
  MCR.getMCR()              -> current MCR (wei), with fallback getters
  Ramm.getReserves()        -> ethReserve, budget (symptom side: reserve < 5,000
                               with no replenishment confirms injection stopped)

Contract addresses are resolved at runtime from the NXMaster registry
(getLatestAddress), so the script survives Nexus contract upgrades.

Usage:
  pip install web3
  export RPC_URL=https://eth.llamarpc.com          # primary RPC (optional)
  export WEBHOOK_URL=https://hooks.slack...        # Slack/Discord alert (optional)
  python mcr_floor_monitor.py                      # single check
  python mcr_floor_monitor.py --loop 300           # poll every 300 s
  python mcr_floor_monitor.py --threshold 2000     # early warning below 2,000 ETH headroom
"""

import argparse
import csv
import json
import os
import sys
import time
import urllib.request
from datetime import datetime, timezone

from web3 import Web3

# ── configuration ────────────────────────────────────────────────────────────
RPC_URLS = [
    os.environ.get("RPC_URL", "https://eth.llamarpc.com"),
    "https://ethereum-rpc.publicnode.com",
    "https://rpc.ankr.com/eth",
]
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "")
CSV_LOG = "mcr_floor_log.csv"

NXMASTER = "0x01BFd82675DBCc7762C84019cA518e701C0cD07e"   # Nexus master registry
LIQ_BUFFER_ETH = 5_000                                    # MCR floor buffer
RAMM_LIQ_TARGET_ETH = 5_000
ALERT_COOLDOWN_S = 3_600                                  # min seconds between repeat alerts

# ── minimal ABIs ─────────────────────────────────────────────────────────────
MASTER_ABI = [{"inputs": [{"name": "_contractName", "type": "bytes2"}],
               "name": "getLatestAddress",
               "outputs": [{"name": "", "type": "address"}],
               "stateMutability": "view", "type": "function"}]
POOL_ABI = [{"inputs": [], "name": "getPoolValueInEth",
             "outputs": [{"name": "", "type": "uint256"}],
             "stateMutability": "view", "type": "function"}]
# Getter name differs across MCR contract versions; try in order.
MCR_ABI = [
    {"inputs": [], "name": "getMCR",
     "outputs": [{"name": "", "type": "uint256"}],
     "stateMutability": "view", "type": "function"},
    {"inputs": [], "name": "mcr",
     "outputs": [{"name": "", "type": "uint256"}],
     "stateMutability": "view", "type": "function"},
]
RAMM_ABI = [{"inputs": [], "name": "getReserves",
             "outputs": [{"name": "_ethReserve", "type": "uint256"},
                         {"name": "nxmA", "type": "uint256"},
                         {"name": "nxmB", "type": "uint256"},
                         {"name": "_budget", "type": "uint256"}],
             "stateMutability": "view", "type": "function"}]


def connect() -> Web3:
    for url in RPC_URLS:
        w3 = Web3(Web3.HTTPProvider(url, request_kwargs={"timeout": 30}))
        if w3.is_connected():
            print(f"connected: {url}")
            return w3
        print(f"unreachable, trying next: {url}")
    sys.exit("all RPC endpoints failed")


def resolve_contracts(w3: Web3) -> dict:
    """Resolve Pool / MCR / Ramm addresses from the NXMaster registry."""
    master = w3.eth.contract(address=Web3.to_checksum_address(NXMASTER), abi=MASTER_ABI)
    return {name: master.functions.getLatestAddress(code).call()
            for code, name in ((b"P1", "Pool"), (b"MC", "MCR"), (b"RA", "Ramm"))}


def read_mcr(w3: Web3, address: str, block: int) -> int:
    """Try known MCR getter names in order; contract versions differ."""
    c = w3.eth.contract(address=address, abi=MCR_ABI)
    for fn in ("getMCR", "mcr"):
        try:
            return getattr(c.functions, fn)().call(block_identifier=block)
        except Exception:
            continue
    raise RuntimeError(f"no working MCR getter on {address}; check contract on Etherscan")


def read_state(w3: Web3, addr: dict) -> dict:
    # Pin all reads to one block so the snapshot is internally consistent.
    block = w3.eth.block_number
    pool = w3.eth.contract(address=addr["Pool"], abi=POOL_ABI)
    ramm = w3.eth.contract(address=addr["Ramm"], abi=RAMM_ABI)

    pool_value = pool.functions.getPoolValueInEth().call(block_identifier=block) / 1e18
    mcr_value = read_mcr(w3, addr["MCR"], block) / 1e18
    eth_reserve, _, _, budget = ramm.functions.getReserves().call(block_identifier=block)

    headroom = pool_value - mcr_value - LIQ_BUFFER_ETH
    return {
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "block": block,
        "pool_value_eth": round(pool_value, 2),
        "mcr_eth": round(mcr_value, 2),
        "headroom_eth": round(headroom, 2),
        "ramm_eth_reserve": round(eth_reserve / 1e18, 2),
        "ramm_budget": round(budget / 1e18, 2),
        "floor_triggered": headroom < 0,
    }


def last_logged_headroom() -> float | None:
    if not os.path.exists(CSV_LOG):
        return None
    try:
        with open(CSV_LOG) as f:
            rows = list(csv.DictReader(f))
        return float(rows[-1]["headroom_eth"]) if rows else None
    except Exception:
        return None


def log_csv(row: dict) -> None:
    new_file = not os.path.exists(CSV_LOG)
    with open(CSV_LOG, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=row.keys())
        if new_file:
            writer.writeheader()
        writer.writerow(row)


_last_alert_ts = 0.0


def alert(msg: str) -> None:
    global _last_alert_ts
    now = time.time()
    if now - _last_alert_ts < ALERT_COOLDOWN_S:
        return  # suppress repeats inside the cooldown window
    _last_alert_ts = now
    print(f"ALERT: {msg}")
    if WEBHOOK_URL:
        payload = json.dumps({"content": msg, "text": msg}).encode()
        req = urllib.request.Request(WEBHOOK_URL, data=payload,
                                     headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=10)
        except Exception as e:
            print(f"webhook failed: {e}")


def check_once(w3: Web3, addr: dict, threshold: float) -> dict:
    prev = last_logged_headroom()
    s = read_state(w3, addr)
    trend = "" if prev is None else f" | d_headroom {s['headroom_eth'] - prev:+,.0f}"
    print(
        f"[{s['ts']}] block {s['block']}  "
        f"pool {s['pool_value_eth']:,.0f} | MCR {s['mcr_eth']:,.0f} | "
        f"headroom {s['headroom_eth']:,.0f} ETH{trend} | "
        f"reserve {s['ramm_eth_reserve']:,.0f}/{RAMM_LIQ_TARGET_ETH} | "
        f"budget {s['ramm_budget']:,.0f}"
    )
    log_csv(s)

    if s["floor_triggered"]:
        alert(f"MCR FLOOR TRIGGERED: Capital Pool {s['pool_value_eth']:,.0f} ETH "
              f"< MCR + 5,000 ({s['mcr_eth'] + LIQ_BUFFER_ETH:,.0f} ETH). "
              f"ETH injection into RAMM halted. Review LP range exposure.")
    elif s["headroom_eth"] < threshold:
        alert(f"MCR floor headroom low: {s['headroom_eth']:,.0f} ETH "
              f"(early-warning threshold {threshold:,.0f}).")
    return s


def main() -> None:
    ap = argparse.ArgumentParser(description="Nexus Mutual MCR floor monitor")
    ap.add_argument("--loop", type=int, default=0, metavar="SECONDS",
                    help="poll interval; 0 = single check")
    ap.add_argument("--threshold", type=float, default=2_000,
                    help="early-warning headroom threshold in ETH (default 2000)")
    args = ap.parse_args()

    w3 = connect()
    addr = resolve_contracts(w3)
    print(f"resolved: Pool {addr['Pool']} | MCR {addr['MCR']} | Ramm {addr['Ramm']}")

    if args.loop <= 0:
        check_once(w3, addr, args.threshold)
        return

    while True:
        try:
            check_once(w3, addr, args.threshold)
        except Exception as e:
            print(f"read failed: {e}")
            try:
                w3 = connect()  # rotate RPC on persistent failure
            except SystemExit:
                pass
        time.sleep(args.loop)


if __name__ == "__main__":
    main()
