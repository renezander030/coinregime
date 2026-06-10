#!/usr/bin/env python3
"""coinregime -- is the crypto market bull, chop, or bear? One command, no API keys.

Two answers, computed from public daily klines (Binance, Gate.io fallback):

  market label    bull | chop | bear -- BTC vs its 100d/200d SMA plus watchlist
                  breadth (how many coins sit above their own 30d SMA). Conservative:
                  "bull" needs BTC above BOTH long SMAs AND half the watchlist above
                  its 30d SMA; "bear" needs BTC below the 200d SMA AND breadth <= 1/3.

  per-coin RUN    a coin is "running" when >= 3 of 4 INDEPENDENT strength signs agree
                  (confluence, never a single indicator):
                    1. price above its 30d SMA
                    2. 30d return >= +25%
                    3. fresh 30d high within the last 3 days
                    4. higher lows: the 7d low sits above the prior 7d low

Output is JSON by default (pipe to jq, feed a bot); -H/--human prints a table.
Fails safe: any fetch error -> that coin is "not running", market may be "unknown".
Results are cached (default 6h) so repeated calls don't hammer public APIs.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

__version__ = "0.1.0"

DEFAULT_COINS = "BTC,ETH,SOL,BNB,XRP,ADA,DOGE,LINK"
KLINE_DAYS = 220          # covers the 200d SMA
UA = "Mozilla/5.0 (X11; Linux x86_64) coinregime/" + __version__


def _get_json(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _binance_closes(coin, days=KLINE_DAYS):
    body = _get_json("https://api.binance.com/api/v3/klines"
                     f"?symbol={coin}USDT&interval=1d&limit={days}")
    if not isinstance(body, list) or not body:
        raise RuntimeError(f"binance klines {coin}: unexpected response")
    return [float(k[4]) for k in body]


def _gate_closes(coin, days=KLINE_DAYS):
    body = _get_json("https://api.gateio.ws/api/v4/spot/candlesticks"
                     f"?currency_pair={coin}_USDT&interval=1d&limit={days}")
    if not isinstance(body, list) or not body:
        raise RuntimeError(f"gate candlesticks {coin}: unexpected response")
    return [float(k[2]) for k in body]   # [ts, quote_vol, close, high, low, open, ...]


def fetch_closes(coin, days=KLINE_DAYS):
    """Daily close series for COIN/USDT. Binance first, Gate.io fallback
    (covers Binance geo-blocks and unlisted pairs)."""
    try:
        return _binance_closes(coin, days)
    except (urllib.error.URLError, RuntimeError, ValueError, json.JSONDecodeError):
        return _gate_closes(coin, days)


def _sma(vals):
    return sum(vals) / len(vals)


def running_from_series(closes, min_signals=3, ret30_min=25.0, ppd=1):
    """(running, signals) for a close series. ppd = points per day (1 = daily
    klines, 24 = hourly). Needs >= 30 days of history, else not running."""
    ppd = max(1, int(ppd))
    w30, w14, w7, w3 = 30 * ppd, 14 * ppd, 7 * ppd, 3 * ppd
    if len(closes) < w30 + 1:
        return False, {"insufficient_history": True}
    px = closes[-1]
    win30 = closes[-w30:]
    sig = {
        "above_sma30": px > _sma(win30),
        "ret30_strong": (px / closes[-w30] - 1) * 100 >= ret30_min,
        "fresh_30d_high": max(closes[-w3:]) >= max(win30) * 0.999,
        "higher_lows": (len(closes) >= w14
                        and min(closes[-w7:]) > min(closes[-w14:-w7])),
    }
    return sum(sig.values()) >= min_signals, sig


def market_label(btc_closes, breadth, n_coins):
    """bull | chop | bear from BTC trend + breadth."""
    if len(btc_closes) < 200:
        return "unknown"
    px = btc_closes[-1]
    sma100, sma200 = _sma(btc_closes[-100:]), _sma(btc_closes[-200:])
    if px > sma100 and px > sma200 and breadth * 2 >= n_coins:
        return "bull"
    if px < sma200 and breadth * 3 <= n_coins:
        return "bear"
    return "chop"


def compute(coins, min_signals=3, ret30_min=25.0):
    out, above30, btc_closes = {}, 0, None
    for coin in coins:
        try:
            closes = fetch_closes(coin)
            if coin == "BTC":
                btc_closes = closes
            running, sig = running_from_series(closes, min_signals, ret30_min)
            out[coin] = {"running": running, "signals": sig,
                         "px": closes[-1],
                         "sma30": round(_sma(closes[-30:]), 8) if len(closes) >= 30 else None}
            if len(closes) >= 30 and closes[-1] > _sma(closes[-30:]):
                above30 += 1
        except Exception as e:  # fail safe: not running
            out[coin] = {"running": False, "error": str(e)}
    try:
        if btc_closes is None:
            btc_closes = fetch_closes("BTC")
        label = market_label(btc_closes, above30, len(out))
        btc_info = {"px": btc_closes[-1],
                    "sma100": round(_sma(btc_closes[-100:]), 2),
                    "sma200": round(_sma(btc_closes[-200:]), 2)}
    except Exception as e:
        label, btc_info = "unknown", {"error": str(e)}
    return {"epoch": int(time.time()), "market": label, "btc": btc_info,
            "breadth_above_sma30": f"{above30}/{len(out)}", "coins": out}


def _cache_path():
    base = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache"))
    return base / "coinregime" / "state.json"


def get_regime(coins, min_signals=3, ret30_min=25.0, ttl_h=6.0, force=False):
    """Cached regime (ttl_h hours). The cache is keyed to the coin list, so
    changing --coins recomputes instead of returning a stale watchlist."""
    cache = _cache_path()
    key = ",".join(coins)
    if not force and cache.exists():
        try:
            cached = json.loads(cache.read_text())
            if (cached.get("_coins") == key
                    and time.time() - cached.get("epoch", 0) < ttl_h * 3600):
                cached.pop("_coins", None)
                return cached
        except (json.JSONDecodeError, OSError):
            pass
    reg = compute(coins, min_signals, ret30_min)
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(".tmp")
        tmp.write_text(json.dumps({**reg, "_coins": key}, indent=2))
        os.replace(tmp, cache)
    except OSError as e:
        print(f"WARN: could not cache state: {e}", file=sys.stderr)
    return reg


def _print_human(reg):
    b = reg.get("btc", {})
    print(f"market: {reg['market'].upper()}  (BTC ${b.get('px', '?')} vs "
          f"SMA100 ${b.get('sma100', '?')} / SMA200 ${b.get('sma200', '?')}; "
          f"breadth {reg['breadth_above_sma30']} above 30d SMA)")
    for sym, c in sorted(reg["coins"].items()):
        if c.get("error"):
            print(f"  {sym:5} ERROR {c['error']}")
            continue
        hits = [k for k, v in c["signals"].items() if v is True]
        print(f"  {sym:5} {'RUN ' if c['running'] else '----'} "
              f"{len(hits)}/4 [{', '.join(hits) or '-'}]")


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="coinregime",
        description="Is the crypto market bull, chop, or bear? "
                    "Market label + per-coin RUN gate from public daily klines.")
    p.add_argument("--coins", default=os.environ.get("COINREGIME_COINS", DEFAULT_COINS),
                   help=f"comma-separated watchlist (default: {DEFAULT_COINS})")
    p.add_argument("--min-signals", type=int,
                   default=int(os.environ.get("COINREGIME_MIN_SIGNALS", "3")),
                   help="strength signs required for RUN, out of 4 (default: 3)")
    p.add_argument("--ret30", type=float,
                   default=float(os.environ.get("COINREGIME_RET30_MIN", "25")),
                   help="30d return %% threshold for the ret30_strong sign (default: 25)")
    p.add_argument("--ttl", type=float,
                   default=float(os.environ.get("COINREGIME_TTL_H", "6")),
                   help="cache TTL in hours (default: 6)")
    p.add_argument("--force", action="store_true", help="ignore cache, refetch now")
    p.add_argument("-H", "--human", action="store_true",
                   help="compact table instead of JSON")
    p.add_argument("--version", action="version", version=__version__)
    a = p.parse_args(argv)

    coins = [c.strip().upper() for c in a.coins.split(",") if c.strip()]
    if not coins:
        p.error("--coins resolved to an empty list")
    reg = get_regime(coins, a.min_signals, a.ret30, a.ttl, a.force)
    if a.human:
        _print_human(reg)
    else:
        print(json.dumps(reg, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
