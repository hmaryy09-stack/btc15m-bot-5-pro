from flask import Flask, render_template_string, jsonify
import requests
import sqlite3
import json
import os
import time
import math
import threading
import traceback

from datetime import datetime
from zoneinfo import ZoneInfo
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor

app = Flask(__name__)

# ==========================================
# CONFIGURATION
# ==========================================

KALSHI = "https://external-api.kalshi.com/trade-api/v2"
GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
KRAKEN = "https://api.kraken.com/0/public"
COINBASE = "https://api.exchange.coinbase.com"

NY = ZoneInfo("America/New_York")

DATA_DIR = os.getenv("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)

DB = os.path.join(DATA_DIR, "bot4_dual_v30.db")

MARKETS = [
    ("BTC", "Bitcoin", "₿"),
    ("ETH", "Ethereum", "◆"),
    ("GOLD", "Gold", "🟡"),
    ("SOL", "Solana", "🟣"),
    ("XRP", "XRP", "⚪"),
    ("DOGE", "Dogecoin", "🐕"),
    ("ZEC", "Zcash", "🟨"),
    ("BNB", "BNB", "🟨"),
    ("SILVER", "Silver", "⚪"),
    ("OIL", "WTI Crude Oil", "🛢️")
]

SERIES = {
    "BTC": "KXBTC15M",
    "ETH": "KXETH15M",
    "SOL": "KXSOL15M",
    "XRP": "KXXRP15M",
    "DOGE": "KXDOGE15M",
    "ZEC": "KXZEC15M",
    "BNB": "KXBNB15M",
    "GOLD": "KXGOLD15M",
    "SILVER": "KXSILVER15M",
    "OIL": "KXWTI15M"
}

LOCAL = threading.local()
STATE_LOCK = threading.Lock()
START_LOCK = threading.Lock()

STATES = {}
STARTED = False

# ==========================================
# DATABASE
# ==========================================

@contextmanager
def db():

    con = sqlite3.connect(DB, timeout=20)
    con.row_factory = sqlite3.Row

    try:
        yield con
        con.commit()

    except Exception:
        con.rollback()
        raise

    finally:
        con.close()


def init_db():

    with db() as con:

        con.execute("PRAGMA journal_mode=WAL")

        con.execute("""
        CREATE TABLE IF NOT EXISTS signals (
            id TEXT PRIMARY KEY,
            platform TEXT,
            asset TEXT,
            ticker TEXT,
            direction TEXT,
            score REAL,
            start INTEGER,
            end INTEGER,
            created INTEGER,
            result TEXT DEFAULT 'PENDING',
            resolved INTEGER
        )
        """)

        con.execute("""
        CREATE INDEX IF NOT EXISTS idx_signals
        ON signals(platform, asset, created)
        """)


init_db()


def get_signal(platform, ticker):

    with db() as con:

        row = con.execute(
            "SELECT * FROM signals WHERE id=?",
            (platform + ":" + ticker,)
        ).fetchone()

    return dict(row) if row else None


def save_signal(platform, asset, ticker,
                direction, score, start, end):

    with db() as con:

        con.execute("""
        INSERT OR IGNORE INTO signals (
            id, platform, asset, ticker,
            direction, score, start,
            end, created, result
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')
        """, (
            platform + ":" + ticker,
            platform,
            asset,
            ticker,
            direction,
            score,
            start,
            end,
            int(time.time())
        ))

    return get_signal(platform, ticker)


# ==========================================
# API HELPERS
# ==========================================

def api(url, params=None):

    if not hasattr(LOCAL, "session"):

        LOCAL.session = requests.Session()

        LOCAL.session.headers.update({
            "User-Agent": "Bot4DualPro/3.0",
            "Accept": "application/json"
        })

    try:

        response = LOCAL.session.get(
            url,
            params=params,
            timeout=(4, 8)
        )

        response.raise_for_status()

        return response.json()

    except Exception:
        return None


def number(value):

    try:

        value = float(value)

        return value if math.isfinite(value) else None

    except Exception:
        return None


def parse(value):

    try:

        result = json.loads(value) if isinstance(
            value, str
        ) else value

        return result if isinstance(result, list) else []

    except Exception:
        return []


def clamp(value, low, high):

    return max(low, min(high, value))


def timestamp(value):

    try:

        return int(datetime.fromisoformat(
            value.replace("Z", "+00:00")
        ).timestamp())

    except Exception:
        return 0


# ==========================================
# LIVE PRICE AND CANDLES
# ==========================================

def valid_candles(rows):

    return bool(
        len(rows) >= 25
        and 0 <= time.time() - rows[-1]["time"] <= 180
        and all(
            all(math.isfinite(v) for v in r.values())
            and r["close"] > 0
            and r["open"] > 0
            and r["high"] >= max(r["open"], r["close"])
            and r["low"] <= min(r["open"], r["close"])
            and r["volume"] >= 0
            for r in rows
        )
    )


def crypto_data(asset):

    pair = "XBTUSD" if asset == "BTC" else asset + "USD"

    raw = api(
        KRAKEN + "/OHLC",
        {"pair": pair, "interval": 1}
    )

    rows = []

    try:

        key = next(
            k for k in raw["result"]
            if k != "last"
        )

        for x in raw["result"][key][:-1][-100:]:

            rows.append({
                "time": int(x[0]),
                "open": float(x[1]),
                "high": float(x[2]),
                "low": float(x[3]),
                "close": float(x[4]),
                "volume": float(x[6])
            })

    except Exception:
        rows = []

    if valid_candles(rows):

        ticker = api(
            KRAKEN + "/Ticker",
            {"pair": pair}
        )

        try:

            price = float(
                next(iter(ticker["result"].values()))["c"][0]
            )

            if math.isfinite(price) and price > 0:
                return price, rows, "Kraken"

        except Exception:
            pass

    raw = api(
        COINBASE + "/products/" + asset + "-USD/candles",
        {"granularity": 60}
    )

    rows = []

    if isinstance(raw, list):

        for x in raw:

            try:

                if int(x[0]) + 60 > time.time():
                    continue

                rows.append({
                    "time": int(x[0]),
                    "low": float(x[1]),
                    "high": float(x[2]),
                    "open": float(x[3]),
                    "close": float(x[4]),
                    "volume": float(x[5])
                })

            except Exception:
                continue

    rows.sort(key=lambda x: x["time"])
    rows = rows[-100:]

    if valid_candles(rows):

        ticker = api(
            COINBASE + "/products/" + asset + "-USD/ticker"
        )

        price = number((ticker or {}).get("price"))

        if price is not None and price > 0:

            return price, rows, "Coinbase"

    return None, [], "Unavailable"


# ==========================================
# TECHNICAL INDICATORS
# ==========================================

def ema(values, period):

    result = sum(values[:period]) / period
    k = 2 / (period + 1)

    for value in values[period:]:

        result = value * k + result * (1 - k)

    return result


def rsi(values, period=14):

    changes = [
        values[i] - values[i - 1]
        for i in range(1, len(values))
    ][-period:]

    gain = sum(max(x, 0) for x in changes) / period
    loss = sum(max(-x, 0) for x in changes) / period

    if gain == 0 and loss == 0:
        return 50

    if loss == 0:
        return 100

    return 100 - 100 / (1 + gain / loss)


def direction(value):

    if value is None:
        return None

    if value > 50:
        return "UP"

    if value < 50:
        return "DOWN"

    return "NEUTRAL"


def strength(value):

    if value is None:
        return "UNAVAILABLE"

    distance = abs(value - 50)

    if distance >= 25:
        return "VERY STRONG"

    if distance >= 15:
        return "STRONG"

    if distance >= 5:
        return "MODERATE"

    return "WEAK"


# ==========================================
# RADAR 1 - TECHNICAL
# ==========================================

def technical_radar(rows):

    if not valid_candles(rows):
        return None

    values = [x["close"] for x in rows]

    fast = ema(values, 5)
    slow = ema(values, 13)
    long = ema(values, 21)

    rv = rsi(values)

    momentum = (
        (values[-1] - values[-6])
        / values[-6] * 100
    )

    gap = (fast - slow) / slow * 100
    long_gap = (slow - long) / long * 100

    weighted = (
        math.tanh(gap / 0.10) * 0.35
        + math.tanh((rv - 50) / 18) * 0.25
        + math.tanh(momentum / 0.18) * 0.25
        + math.tanh(long_gap / 0.15) * 0.15
    )

    up = round(clamp(50 + weighted * 45, 5, 95), 1)

    return {
        "up": up,
        "down": round(100 - up, 1),
        "direction": direction(up),
        "strength": strength(up),
        "ema": (
            "BULLISH" if fast > slow
            else "BEARISH" if fast < slow
            else "NEUTRAL"
        ),
        "rsi": round(rv, 1),
        "momentum": round(momentum, 3),
        "votes": [
            "UP" if fast > slow else
            "DOWN" if fast < slow else "NEUTRAL",

            "UP" if rv > 50 else
            "DOWN" if rv < 50 else "NEUTRAL",

            "UP" if momentum > 0 else
            "DOWN" if momentum < 0 else "NEUTRAL"
        ]
    }


# ==========================================
# RADAR 2 - MARKET PRESSURE
# ==========================================

def pressure_radar(rows):

    if not valid_candles(rows):
        return None

    buy = 0
    sell = 0

    for row in rows[-8:]:

        spread = row["high"] - row["low"]

        position = (
            clamp(
                (row["close"] - row["low"]) / spread,
                0, 1
            )
            if spread > 0 else 0.5
        )

        buy += row["volume"] * position
        sell += row["volume"] * (1 - position)

    total = buy + sell

    if total <= 0:
        return None

    up = round(buy / total * 100, 1)

    values = [r["close"] for r in rows]

    last = (values[-1] / values[-2] - 1) * 100
    previous = (values[-2] / values[-3] - 1) * 100

    acceleration = round(
        clamp((last - previous) * 500, -100, 100),
        1
    )

    volumes = [r["volume"] for r in rows[-21:-1]]

    average = sum(volumes) / len(volumes)

    relative = (
        round(rows[-1]["volume"] / average, 2)
        if average > 0 else None
    )

    return {
        "up": up,
        "down": round(100 - up, 1),
        "direction": direction(up),
        "strength": strength(up),
        "acceleration": acceleration,
        "volume": relative
    }


# ==========================================
# RADAR 3 - CONTRACT SENTIMENT
# ==========================================

def sentiment(up, down, source):

    if up is None or down is None:
        return None

    if not 0 <= up <= 1 or not 0 <= down <= 1:
        return None

    if up + down <= 0:
        return None

    value = round(up / (up + down) * 100, 1)

    return {
        "up": value,
        "down": round(100 - value, 1),
        "direction": direction(value),
        "strength": strength(value),
        "source": source
    }


def combined(technical, pressure, market):

    parts = []

    if technical:
        parts.append((technical["up"], 0.45))

    if pressure:
        parts.append((pressure["up"], 0.25))

    if market:
        parts.append((market["up"], 0.30))

    if not parts:
        return None

    up = round(
        sum(v * w for v, w in parts)
        / sum(w for _, w in parts),
        1
    )

    return {
        "up": up,
        "down": round(100 - up, 1),
        "direction": direction(up),
        "score": round(max(up, 100 - up), 1)
    }


# ==========================================
# DOJI AND LAST 10 CANDLES
# ==========================================

def is_doji(row):

    spread = row["high"] - row["low"]

    if spread <= 0:
        return True

    return abs(
        row["close"] - row["open"]
    ) / spread <= 0.12


def candle_counts(rows):

    result = {
        "bullish": 0,
        "bearish": 0,
        "doji": 0
    }

    for row in rows[-10:]:

        if is_doji(row):
            result["doji"] += 1

        elif row["close"] > row["open"]:
            result["bullish"] += 1

        else:
            result["bearish"] += 1

    return result


def detect_doji(rows):

    if not rows:
        return {"name": "NO DATA", "color": "yellow"}

    row = rows[-1]

    spread = row["high"] - row["low"]

    if spread <= 0:

        return {
            "name": "FLAT CANDLE",
            "color": "yellow"
        }

    body = abs(row["close"] - row["open"]) / spread

    upper = (
        row["high"] - max(row["open"], row["close"])
    ) / spread

    lower = (
        min(row["open"], row["close"]) - row["low"]
    ) / spread

    if body > 0.12:
        name = "NO DOJI"
        color = "muted"

    elif lower >= 0.65:
        name = "DRAGONFLY DOJI"
        color = "up"

    elif upper >= 0.65:
        name = "GRAVESTONE DOJI"
        color = "down"

    else:
        name = "CLASSIC DOJI"
        color = "yellow"

    return {
        "name": name,
        "color": color,
        "body": round(body * 100, 1),
        "upper": round(upper * 100, 1),
        "lower": round(lower * 100, 1)
    }


# ==========================================
# POLYMARKET BTC 5M
# ==========================================

def poly_slug():

    start = int(time.time()) // 300 * 300

    return "btc-updown-5m-" + str(start)


def poly_market(slug):

    result = api(GAMMA + "/markets/slug/" + slug)

    return result if isinstance(result, dict) else None


def midpoint(token):

    if not token:
        return None

    result = api(
        CLOB + "/midpoint",
        {"token_id": token}
    )

    return number((result or {}).get("mid"))


def poly_prices(market):

    if not market:
        return None

    outcomes = parse(market.get("outcomes"))
    ids = parse(market.get("clobTokenIds"))

    tokens = {
        str(name).lower(): str(token)
        for name, token in zip(outcomes, ids)
    }

    with ThreadPoolExecutor(max_workers=2) as pool:

        a = pool.submit(midpoint, tokens.get("up"))
        b = pool.submit(midpoint, tokens.get("down"))

        up = a.result()
        down = b.result()

    radar = sentiment(up, down, "CLOB MIDPOINT")

    if radar:
        return radar

    prices = parse(market.get("outcomePrices"))

    values = {
        str(name).lower(): number(price)
        for name, price in zip(outcomes, prices)
    }

    return sentiment(
        values.get("up"),
        values.get("down"),
        "GAMMA REFERENCE"
    )


# ==========================================
# KALSHI 15M
# ==========================================

def kalshi_target(market):

    if not market:
        return None

    return number(market.get("floor_strike"))


def valid_kalshi_contract(market):

    if not market:
        return False

    strike_type = str(
        market.get("strike_type", "")
    ).lower()

    # Only accept upward threshold contracts.
    # YES must correspond to UP.

    return (
        strike_type in ("greater", "greater_or_equal")
        and kalshi_target(market) is not None
    )


def kalshi_markets(asset):

    series = os.getenv(
        "KALSHI_" + asset + "_SERIES",
        SERIES[asset]
    )

    data = api(
        KALSHI + "/markets",
        {
            "series_ticker": series,
            "status": "open",
            "limit": 100
        }
    )

    if not isinstance(data, dict):
        return []

    return data.get("markets", [])


def active_market(asset):

    now = int(time.time())

    candidates = []

    for market in kalshi_markets(asset):

        end = timestamp(market.get("close_time", ""))
        opened = timestamp(market.get("open_time", ""))

        start = max(opened, end - 900)

        if (
            start <= now < end
            and valid_kalshi_contract(market)
        ):

            candidates.append((end, market))

    candidates.sort(key=lambda x: x[0])

    return candidates[0][1] if candidates else None


def kalshi_sentiment(market):

    if not market:
        return None

    bid = number(market.get("yes_bid_dollars"))
    ask = number(market.get("yes_ask_dollars"))

    if bid is None:

        old = number(market.get("yes_bid"))
        bid = old / 100 if old is not None else None

    if ask is None:

        old = number(market.get("yes_ask"))
        ask = old / 100 if old is not None else None

    if (
        bid is not None
        and ask is not None
        and 0 <= bid <= ask <= 1
    ):

        up = (bid + ask) / 2

        return sentiment(up, 1 - up, "MIDPOINT")

    up = number(market.get("last_price_dollars"))

    if up is None:

        old = number(market.get("last_price"))
        up = old / 100 if old is not None else None

    if up is None:
        return None

    return sentiment(up, 1 - up, "LAST PRICE")


# ==========================================
# SIGNAL MANAGEMENT
# ==========================================

def publish(key, state):

    state["updated"] = int(time.time())

    with STATE_LOCK:
        STATES[key] = state


def make_state(
    platform, asset, name, ticker,
    start, end, price, target,
    rows, source, market, available
):

    technical = technical_radar(rows)
    pressure = pressure_radar(rows)

    analysis = combined(
        technical,
        pressure,
        market
    )

    locked = get_signal(platform, ticker)

    commodity = asset in ("GOLD", "SILVER", "OIL")

    complete = bool(
        available
        and market
        and (
            commodity
            or (
                technical
                and pressure
                and price is not None
            )
        )
    )

    if (
        complete
        and analysis
        and analysis["direction"] in ("UP", "DOWN")
        and start <= time.time() < end
        and not locked
    ):

        locked = save_signal(
            platform,
            asset,
            ticker,
            analysis["direction"],
            analysis["score"],
            start,
            end
        )

    signal = locked["direction"] if locked else None

    support = None

    if analysis and signal:

        support = (
            analysis["up"]
            if signal == "UP"
            else analysis["down"]
        )

    confirmations = (
        technical["votes"].count(signal)
        if technical and signal else None
    )

    divergence = bool(
        signal
        and market
        and market["direction"] in ("UP", "DOWN")
        and market["direction"] != signal
    )

    projected = None
    move = None

    if price is not None and price > 0:

        if technical:

            remaining = max(0, end - time.time())

            projected = price * (
                1 + technical["momentum"]
                / 100 * remaining / 300
            )

        if target is not None:

            move = (target - price) / price * 100

    return {
        "platform": platform,
        "asset": asset,
        "name": name,
        "ticker": ticker,
        "start": start,
        "end": end,
        "price": price,
        "target": target,
        "direction": signal,
        "score": locked["score"] if locked else None,
        "support": support,
        "locked": bool(locked),
        "confirmations": confirmations,
        "divergence": divergence,
        "technical": technical,
        "pressure": pressure,
        "market": market,
        "analysis": analysis,
        "candles": rows[-35:],
        "counts": candle_counts(rows),
        "doji": detect_doji(rows),
        "source": source,
        "projected": projected,
        "move": move,
        "live": complete,
        "mode": (
            "MARKET SENTIMENT"
            if complete and commodity
            else "SIGNAL LOCKED"
            if locked
            else "UPDATING"
        )
    }


# ==========================================
# POLYMARKET WORKER
# ==========================================

def update_poly():

    slug = poly_slug()

    start = int(slug.split("-")[-1])
    end = start + 300

    with ThreadPoolExecutor(max_workers=2) as pool:

        a = pool.submit(crypto_data, "BTC")
        b = pool.submit(poly_market, slug)

        price, rows, source = a.result()
        market = b.result()

    radar = poly_prices(market)

    if slug != poly_slug():
        return

    available = bool(
        market
        and market.get("closed") is not True
        and market.get("active") is not False
        and market.get("acceptingOrders") is not False
    )

    state = make_state(
        "POLYMARKET",
        "BTC",
        "Bitcoin",
        slug,
        start,
        end,
        price,
        None,
        rows,
        source,
        radar,
        available
    )

    publish("POLY", state)


# ==========================================
# KALSHI WORKERS
# ==========================================

def update_kalshi(asset, name):

    market = active_market(asset)

    if not market:

        publish(asset, {
            "name": name,
            "asset": asset,
            "direction": None,
            "end": 0,
            "live": False,
            "locked": False,
            "mode": "MARKET UNAVAILABLE"
        })

        return

    commodity = asset in ("GOLD", "SILVER", "OIL")

    price, rows, source = (
        (None, [], "Kalshi")
        if commodity
        else crypto_data(asset)
    )

    end = timestamp(market.get("close_time", ""))

    start = max(
        timestamp(market.get("open_time", "")),
        end - 900
    )

    state = make_state(
        "KALSHI",
        asset,
        name,
        market["ticker"],
        start,
        end,
        price,
        kalshi_target(market),
        rows,
        source,
        kalshi_sentiment(market),
        True
    )

    publish(asset, state)


# ==========================================
# OFFICIAL RESULTS
# ==========================================

def settle_poly(ticker):

    market = poly_market(ticker)

    if not market:
        return None

    if market.get("closed") is not True:
        return None

    resolution = str(
        market.get("umaResolutionStatus") or ""
    ).lower()

    if resolution and resolution != "resolved":
        return None

    outcomes = parse(market.get("outcomes"))

    prices = [
        number(x)
        for x in parse(market.get("outcomePrices"))
    ]

    if len(outcomes) != 2 or len(prices) != 2:
        return None

    if any(x is None for x in prices):
        return None

    if sorted(prices) != [0.0, 1.0]:
        return None

    result = str(
        outcomes[prices.index(1.0)]
    ).upper()

    return result if result in ("UP", "DOWN") else None


def settle_kalshi(ticker):

    data = api(KALSHI + "/markets/" + ticker)

    if not isinstance(data, dict):
        return None

    market = data.get("market", {})

    if not valid_kalshi_contract(market):
        return None

    status = str(market.get("status", "")).lower()

    if status not in ("settled", "finalized"):
        return None

    result = str(market.get("result", "")).lower()

    if result == "yes":
        return "UP"

    if result == "no":
        return "DOWN"

    return None


def settlement_worker():

    retry = {}

    while True:

        try:

            now = int(time.time())

            with db() as con:

                rows = con.execute("""
                SELECT * FROM signals
                WHERE result='PENDING'
                AND end <= ?
                ORDER BY end ASC
                """, (now,)).fetchall()

            active = {r["id"] for r in rows}

            retry = {
                k: v for k, v in retry.items()
                if k in active
            }

            due = [
                dict(row) for row in rows
                if retry.get(row["id"], 0) <= now
            ][:30]

            def resolve(row):

                actual = (
                    settle_poly(row["ticker"])
                    if row["platform"] == "POLYMARKET"
                    else settle_kalshi(row["ticker"])
                )

                return row, actual

            with ThreadPoolExecutor(max_workers=4) as pool:

                for row, actual in pool.map(resolve, due):

                    if actual:

                        result = (
                            "WIN"
                            if actual == row["direction"]
                            else "LOSS"
                        )

                        with db() as con:

                            con.execute("""
                            UPDATE signals
                            SET result=?, resolved=?
                            WHERE id=? AND result='PENDING'
                            """, (
                                result,
                                int(time.time()),
                                row["id"]
                            ))

                    else:

                        retry[row["id"]] = int(time.time()) + 45

        except Exception:

            traceback.print_exc()

        time.sleep(15)


# ==========================================
# 24 HOUR STATISTICS
# ==========================================

def statistics(platform, asset):

    cutoff = int(time.time()) - 86400

    with db() as con:

        rows = con.execute("""
        SELECT result, COUNT(*) AS n
        FROM signals
        WHERE platform=? AND asset=?
        AND created>=?
        GROUP BY result
        """, (platform, asset, cutoff)).fetchall()

        recent = con.execute("""
        SELECT direction, score, result, created
        FROM signals
        WHERE platform=? AND asset=?
        ORDER BY created DESC
        LIMIT 10
        """, (platform, asset)).fetchall()

    counts = {
        row["result"]: row["n"]
        for row in rows
    }

    wins = counts.get("WIN", 0)
    losses = counts.get("LOSS", 0)
    pending = counts.get("PENDING", 0)

    total = wins + losses

    history = []

    for row in recent:

        item = dict(row)

        item["hour"] = datetime.fromtimestamp(
            item["created"], NY
        ).strftime("%I:%M %p")

        history.append(item)

    return {
        "wins": wins,
        "losses": losses,
        "pending": pending,
        "total": total,
        "accuracy": (
            round(wins / total * 100, 1)
            if total else None
        ),
        "recent": history
    }


# ==========================================
# BACKGROUND WORKERS
# ==========================================

def worker(function, interval, *args):

    while True:

        started = time.monotonic()

        try:
            function(*args)

        except Exception:
            traceback.print_exc()

        elapsed = time.monotonic() - started

        time.sleep(max(1, interval - elapsed))


def start_workers():

    global STARTED

    with START_LOCK:

        if STARTED:
            return

        STARTED = True

        threading.Thread(
            target=worker,
            args=(update_poly, 5),
            daemon=True
        ).start()

        for asset, name, icon in MARKETS:

            threading.Thread(
                target=worker,
                args=(
                    update_kalshi,
                    5 if asset == "BTC" else 15,
                    asset,
                    name
                ),
                daemon=True
            ).start()

        threading.Thread(
            target=settlement_worker,
            daemon=True
        ).start()

        print("BOT 4 PRO V3.0 STARTED", flush=True)


# ==========================================
# NEON DASHBOARD
# ==========================================

HTML = """
<!DOCTYPE html>
<html lang="en">

<head>

<meta charset="UTF-8">

<meta name="viewport"
content="width=device-width,initial-scale=1">

<title>BOT 4 PRO V3.0</title>

<style>

:root{
--green:#22ff9a;
--red:#ff3974;
--purple:#a15cff;
--yellow:#ffd45c;
--muted:#aaa2c7;
--blue:#35d1ff;
}

*{box-sizing:border-box}

body{
margin:0;
color:#f8f6ff;
font-family:Arial,sans-serif;
background:radial-gradient(
ellipse at top,#28104c,#05030d 70%
);
}

.wrap{
width:min(850px,calc(100% - 14px));
margin:auto;
padding:10px 0 30px;
}

.card{
background:linear-gradient(145deg,#130c28,#090715);
border:1px solid #7042ad;
border-radius:17px;
padding:15px;
margin-bottom:12px;
box-shadow:0 0 20px #8b4ae015;
}

.header{
display:flex;
justify-content:space-between;
align-items:center;
gap:10px;
}

.brand{
font-size:25px;
font-weight:950;
}

.small{
font-size:11px;
color:var(--muted);
line-height:1.6;
}

.label{
font-size:14px;
font-weight:900;
color:#cbb6ee;
letter-spacing:.7px;
margin-bottom:13px;
}

.up{color:var(--green)}
.down{color:var(--red)}
.yellow{color:var(--yellow)}
.purple{color:var(--purple)}
.blue{color:var(--blue)}
.muted{color:var(--muted)}
.center{text-align:center}

.section{
text-align:center;
font-size:22px;
font-weight:950;
padding:20px 8px;
border-radius:17px;
border:1px solid #8149cb;
background:#100a20;
margin-bottom:12px;
}

.poly-section{
border-color:#35a8dd;
color:#65d8ff;
background:linear-gradient(145deg,#09263d,#09091b);
}

.grid2,.grid3,.grid4,.markets{
display:grid;
gap:8px;
}

.grid2{grid-template-columns:1fr 1fr}

.grid3,.markets{
grid-template-columns:repeat(3,minmax(0,1fr))
}

.grid4{
grid-template-columns:repeat(4,minmax(0,1fr))
}

.metric{
background:#0a0818;
border:1px solid #49316d;
border-radius:12px;
padding:12px;
min-width:0;
}

.value{
font-size:21px;
font-weight:950;
margin-top:7px;
overflow-wrap:anywhere;
}

.direction{
font-size:43px;
font-weight:950;
text-shadow:0 0 18px currentColor;
}

.score{
font-size:37px;
font-weight:950;
}

.market-card{
text-align:center;
padding:18px 5px;
border:1px solid #8150c0;
border-radius:15px;
background:linear-gradient(145deg,#1b1130,#0b0818);
min-width:0;
}

.market-icon{
font-size:36px;
margin-bottom:12px;
}

.market-name{
font-size:13px;
font-weight:900;
color:#d5b5ff;
}

.market-signal{
font-size:26px;
font-weight:950;
margin:15px 0 7px;
text-shadow:0 0 14px currentColor;
}

.market-score{
font-size:20px;
font-weight:950;
}

.market-mode{
font-size:10px;
color:var(--muted);
margin-top:5px;
overflow-wrap:anywhere;
}

.bar{
height:12px;
display:flex;
overflow:hidden;
border-radius:20px;
background:#30233f;
margin:13px 0;
}

.green-bar{
background:linear-gradient(90deg,#00c783,#22ff9a);
transition:width .6s;
}

.red-bar{
background:linear-gradient(90deg,#b92351,#ff3974);
transition:width .6s;
}

.confirm-bars{
display:grid;
grid-template-columns:repeat(3,1fr);
gap:7px;
margin:12px 0;
}

.confirm-bars i{
height:8px;
border-radius:9px;
background:#2b2340;
}

.confirm-bars i.on{
background:linear-gradient(90deg,#22ff9a,#35d1ff);
box-shadow:0 0 12px #22ff9a66;
}

.alert{
background:#0b1b24;
border:1px solid #198a72;
border-radius:12px;
padding:13px;
font-size:12px;
margin-top:10px;
}

.alert.bad{
background:#251021;
border-color:#a93261;
}

.radar{
width:min(230px,90%);
aspect-ratio:1;
margin:20px auto;
position:relative;
overflow:hidden;
border-radius:50%;
border:1px solid #a16bff;
background:radial-gradient(circle,#172038,#090b19);
box-shadow:0 0 28px #8e50f044;
}

.radar-grid{
position:absolute;
inset:0;
border-radius:50%;
background:repeating-radial-gradient(
circle,
transparent 0,
transparent 27px,
#8870c455 28px,
transparent 29px
);
}

.sweep{
position:absolute;
inset:0;
border-radius:50%;
background:conic-gradient(
transparent 0deg,
transparent 280deg,
#9d65ff05 285deg,
#9d65ff66 355deg,
#c5a5ffaa 360deg
);
animation:scan 4s linear infinite;
}

@keyframes scan{
to{transform:rotate(360deg)}
}

.dot{
position:absolute;
width:8px;
height:8px;
border-radius:50%;
box-shadow:0 0 12px currentColor;
}

.dot1{
top:25%;left:65%;
background:var(--red);
color:var(--red);
}

.dot2{
top:70%;left:27%;
background:var(--green);
color:var(--green);
}

.dot3{
top:77%;left:60%;
background:var(--purple);
color:var(--purple);
}

.radar-core{
position:absolute;
inset:25%;
border:1px solid #b18aff;
border-radius:50%;
background:#0c1021;
display:flex;
flex-direction:column;
align-items:center;
justify-content:center;
}

.radar-number{
font-size:29px;
font-weight:950;
}

.chart{
width:100%;
height:auto;
background:#070610;
border-radius:11px;
}

table{
width:100%;
border-collapse:collapse;
font-size:12px;
}

th,td{
padding:12px 4px;
border-bottom:1px solid #392850;
text-align:left;
}

th{
font-size:10px;
color:var(--muted);
}

.footer{
font-size:11px;
line-height:1.8;
text-align:center;
color:var(--muted);
padding:20px 8px;
}

@media(max-width:600px){

.brand{font-size:21px}
.direction{font-size:35px}
.score{font-size:31px}
.value{font-size:17px}
.metric{padding:10px}
.market-name{font-size:11px}
.market-signal{font-size:21px}
.market-score{font-size:18px}
.market-icon{font-size:32px}
.grid4{grid-template-columns:1fr 1fr}

}

@media(prefers-reduced-motion:reduce){
.sweep{animation:none}
}

</style>

</head>

<body>

<div class="wrap">

<div class="card header">

<div>

<div class="brand">
<span class="yellow">₿</span> BOT 4 PRO
</div>

<div class="small purple">
V3.0 • DUAL MARKET
</div>

<div class="small">
11 MARKETS • 6 RADARS
</div>

</div>

<div class="center">

<b id="connection" class="yellow">
CONNECTING
</b>

<div id="clock" class="small">—</div>

</div>

</div>

<!-- POLYMARKET ALWAYS FIRST -->

<div class="section poly-section">

🔵 POLYMARKET

<div class="small">
BITCOIN • 5 MINUTES
</div>

</div>

<div id="poly-hero"></div>

<!-- KALSHI MARKETS SECOND -->

<div class="section purple">

MULTI MARKET SIGNALS

<div class="small">
KALSHI • 15 MINUTES
</div>

</div>

<div id="market-grid" class="markets"></div>

<br>

<div id="kalshi-hero"></div>

<!-- FULL ANALYSIS -->

<div class="section poly-section">
POLYMARKET • BTC 5M ANALYSIS
</div>

<div id="poly-details"></div>

<div class="section purple">
KALSHI • BTC 15M ANALYSIS
</div>

<div id="kalshi-details"></div>

<div class="card">

<div class="label">
ALL MARKETS • 24H RESULTS
</div>

<table>

<thead>

<tr>
<th>MARKET</th>
<th>WINS</th>
<th>LOSSES</th>
<th>PENDING</th>
<th>ACCURACY</th>
</tr>

</thead>

<tbody id="all-results"></tbody>

</table>

</div>

<div class="footer">

BOT 4 PRO V3.0 • DUAL MARKET

<br>

SIGNALS ONLY • NEW YORK TIME

<br>

Scores are experimental, not calibrated probabilities.

<br>

Wins and losses measure signal accuracy, not financial profit.

<br>

Commodity signals reflect contract sentiment.

<br>

Radar dots are decorative.

</div>

</div>

<script>

const el=id=>document.getElementById(id);

const markets={{ markets|tojson }};

let states={};
let offset=0;
let updating=false;

function text(id,value){

const node=el(id);

if(node){

node.textContent=value===null||value===undefined
?"—":value;

}

}

function pct(value){

return value===null||value===undefined
?"—":Number(value).toFixed(1)+"%";

}

function money(value){

return value===null||value===undefined
?"—":"$"+Number(value).toLocaleString("en-US",{
minimumFractionDigits:2,
maximumFractionDigits:4
});

}

function cls(value){

return value==="UP"?"up":
value==="DOWN"?"down":"yellow";

}

function arrow(value){

return value==="UP"?"▲ UP":
value==="DOWN"?"▼ DOWN":"—";

}

function metric(id,label){

return `
<div class="metric">
<div class="small">${label}</div>
<div id="${id}" class="value">—</div>
</div>`;

}

function hero(p,platform,minutes){

return `
<div class="card">

<div class="label">
₿ ${platform} • BTC ${minutes}M
</div>

<div class="grid2">

<div>

<div id="${p}-direction"
class="direction yellow">—</div>

<div id="${p}-lock" class="small">—</div>

</div>

<div class="center">

<div class="small">LIVE SUPPORT</div>

<div id="${p}-support"
class="score purple">—</div>

</div>

</div>

<br>

<div class="grid2">

${metric(p+"-price","BTC LIVE PRICE")}
${metric(p+"-score","INITIAL SCORE")}
${metric(p+"-target","PRICE TO BEAT")}
${metric(p+"-timer","TIME REMAINING")}

</div>

<br>

<div class="metric">

<div id="${p}-confirm"
class="small">PROGRESSIVE CONFIRMATIONS</div>

<div class="confirm-bars">

<i id="${p}-c1"></i>
<i id="${p}-c2"></i>
<i id="${p}-c3"></i>

</div>

<div id="${p}-quality" class="small">—</div>

</div>

<div id="${p}-alert" class="alert">
Connecting...
</div>

</div>`;

}

function radar(p,title,labels){

return `
<div class="card">

<div class="label center">📡 ${title}</div>

<div class="radar">

<div class="radar-grid"></div>
<div class="sweep"></div>

<i class="dot dot1"></i>
<i class="dot dot2"></i>
<i class="dot dot3"></i>

<div class="radar-core">

<div id="${p}-number"
class="radar-number">—</div>

<div id="${p}-direction"
class="small">—</div>

</div>

</div>

<div class="grid2">

${metric(p+"-up","UP")}
${metric(p+"-down","DOWN")}

</div>

<div class="bar">

<div id="${p}-green" class="green-bar"></div>
<div id="${p}-red" class="red-bar"></div>

</div>

<div class="grid3">

${metric(p+"-a",labels[0])}
${metric(p+"-b",labels[1])}
${metric(p+"-c",labels[2])}

</div>

</div>`;

}

function details(p,platform){

return `

<div class="card">

<div class="label">CLOSING GUIDE</div>

<div class="grid3">

${metric(p+"-projected","PROJECTED CLOSE")}
${metric(p+"-momentum","5M MOMENTUM")}
${metric(p+"-move","MOVE TO TARGET")}

</div>

<div class="small">
Linear estimate, not a guaranteed closing price.
</div>

</div>

<div class="card">

<div class="label">${platform} LIVE MARKET</div>

<div class="grid2">

<div id="${p}-market-up"
class="value up">—</div>

<div id="${p}-market-down"
class="value down"
style="text-align:right">—</div>

</div>

<div class="bar">

<div id="${p}-market-green"
class="green-bar"></div>

<div id="${p}-market-red"
class="red-bar"></div>

</div>

<div id="${p}-market-source"
class="small">—</div>

</div>

${radar(
p+"-t",
"TECHNICAL RADAR",
["EMA 5 / 13","RSI 14","MOMENTUM"]
)}

${radar(
p+"-p",
"PRESSURE RADAR",
["ACCELERATION","VOLUME RATIO","STRENGTH"]
)}

${radar(
p+"-m",
"MARKET SENTIMENT RADAR",
["LOCKED SIGNAL","DIVERGENCE","STRENGTH"]
)}

<div class="card">

<div class="label">COMBINED ANALYSIS</div>

<div class="grid2">

${metric(p+"-combined-up","UP")}
${metric(p+"-combined-down","DOWN")}

</div>

<div class="bar">

<div id="${p}-combined-green"
class="green-bar"></div>

<div id="${p}-combined-red"
class="red-bar"></div>

</div>

</div>

<div class="card">

<div class="label">
BITCOIN • LIVE CANDLESTICK CHART
</div>

<svg id="${p}-chart"
class="chart"
viewBox="0 0 400 190"></svg>

<div id="${p}-source" class="small">—</div>

</div>

<div class="card">

<div class="label">LAST 10 CLOSED CANDLES</div>

<div class="grid3 center">

${metric(p+"-bull","BULLISH")}
${metric(p+"-bear","BEARISH")}
${metric(p+"-dojis","DOJI")}

</div>

</div>

<div class="card center">

<div class="label">SMART DOJI DETECTOR</div>

<svg id="${p}-doji-icon"
width="100" height="100"
viewBox="0 0 100 100"></svg>

<div id="${p}-doji-name"
class="value yellow">—</div>

<div class="small">
Based on the last closed one-minute candle.
</div>

<br>

<div class="grid3">

${metric(p+"-body","BODY")}
${metric(p+"-upper","UPPER WICK")}
${metric(p+"-lower","LOWER WICK")}

</div>

</div>

<div class="card">

<div class="label">
${platform} • LAST 24 HOURS
</div>

<div class="grid2 center">

${metric(p+"-wins","✓ WINS")}
${metric(p+"-losses","× LOSSES")}
${metric(p+"-pending","PENDING")}
${metric(p+"-accuracy","ACCURACY")}

</div>

<br>

<div id="${p}-total" class="small">—</div>

</div>

<div class="card">

<div class="label">
${platform} • LAST 10 SIGNALS
</div>

<table>

<thead>

<tr>
<th>NY TIME</th>
<th>SIGNAL</th>
<th>SCORE</th>
<th>RESULT</th>
</tr>

</thead>

<tbody id="${p}-history"></tbody>

</table>

</div>`;

}

el("poly-hero").innerHTML=hero(
"poly","POLYMARKET",5
);

el("kalshi-hero").innerHTML=hero(
"kalshi","KALSHI",15
);

el("poly-details").innerHTML=details(
"poly","POLYMARKET"
);

el("kalshi-details").innerHTML=details(
"kalshi","KALSHI"
);

el("market-grid").innerHTML=markets.map(
([symbol,name,icon])=>`

<div class="market-card">

<div class="market-icon">${icon}</div>

<div class="market-name">${name}</div>

<div class="small">${symbol} • 15M</div>

<div id="mini-${symbol}"
class="market-signal yellow">—</div>

<div id="score-${symbol}"
class="market-score purple">—</div>

<div id="timer-${symbol}"
class="small">—:—</div>

<div id="mode-${symbol}"
class="market-mode">CONNECTING</div>

</div>

`).join("");

function fresh(s){

const now=(Date.now()+offset)/1000;

return Boolean(
s && s.updated &&
now-s.updated<90 &&
now<s.end
);

}

function setValue(id,value,color){

text(id,value);

if(el(id)){
el(id).className="value "+color;
}

}

function renderRadar(p,data,extras){

const d=data?.direction;

text(p+"-number",
data?pct(Math.max(data.up,data.down)):"—");

el(p+"-number").className=
"radar-number "+cls(d);

text(p+"-direction",d);

setValue(p+"-up",pct(data?.up),"up");
setValue(p+"-down",pct(data?.down),"down");

el(p+"-green").style.width=(data?.up??0)+"%";
el(p+"-red").style.width=(data?.down??0)+"%";

text(p+"-a",extras[0]);
text(p+"-b",extras[1]);
text(p+"-c",extras[2]);

}

function chart(id,rows){

const svg=el(id);

if(!rows||!rows.length){

svg.innerHTML=
'<text x="20" y="90" fill="#aaa">No candle data</text>';

return;

}

const high=Math.max(...rows.map(r=>r.high));
const low=Math.min(...rows.map(r=>r.low));

const spread=Math.max(high-low,.000001);

const y=p=>10+(high-p)/spread*145;

const step=330/rows.length;

let html="";

for(let i=0;i<5;i++){

const yy=10+i*36.25;

html+=`
<line x1="0" y1="${yy}"
x2="330" y2="${yy}"
stroke="#38294e" stroke-width=".7"/>

<text x="335" y="${yy+4}"
font-size="9" fill="#aaa">
${(high-i*spread/4).toFixed(0)}
</text>`;

}

rows.forEach((r,i)=>{

const x=i*step+step/2;

const range=r.high-r.low;

const doji=range<=0||
Math.abs(r.close-r.open)/range<=.12;

const color=doji?"#ffd45c":
r.close>r.open?"#22ff9a":"#ff3974";

html+=`

<line x1="${x}" y1="${y(r.high)}"
x2="${x}" y2="${y(r.low)}"
stroke="${color}"/>

<rect x="${x-step*.32}"
y="${Math.min(y(r.open),y(r.close))}"
width="${step*.64}"
height="${Math.max(1.5,
Math.abs(y(r.open)-y(r.close)))}"
fill="${color}" rx="1"/>`;

if(i%10===0){

const hour=new Date(r.time*1000)
.toLocaleTimeString("en-US",{
hour:"numeric",
minute:"2-digit",
timeZone:"America/New_York"
});

html+=`
<text x="${x}" y="180"
font-size="8" fill="#aaa">
${hour}
</text>`;

}

});

svg.innerHTML=html;

}

function drawDoji(p,d){

const svg=el(p+"-doji-icon");

if(!d||d.body==null){

svg.innerHTML="";
return;

}

const top=10;
const height=80;

const bodyTop=top+height*d.upper/100;

const bodyHeight=Math.max(
2,height*d.body/100
);

const color=d.color==="up"?"#22ff9a":
d.color==="down"?"#ff3974":
d.color==="muted"?"#aaa2c7":"#ffd45c";

svg.innerHTML=`

<line x1="50" y1="10"
x2="50" y2="90"
stroke="${color}" stroke-width="4"/>

<rect x="35" y="${bodyTop}"
width="30" height="${bodyHeight}"
fill="${color}" rx="1"/>`;

}

function history(id,rows){

const tbody=el(id);

tbody.replaceChildren();

for(const row of rows||[]){

const tr=document.createElement("tr");

[
row.hour,
row.direction,
pct(row.score),
row.result

].forEach((value,i)=>{

const td=document.createElement("td");

td.textContent=value;

if(i===1)td.className=cls(row.direction);

if(i===3){

td.className=row.result==="WIN"?"up":
row.result==="LOSS"?"down":"yellow";

}

tr.appendChild(td);

});

tbody.appendChild(tr);

}

}

function renderPanel(p,state,stats){

const active=fresh(state);

const s=active?state:{};

const d=s.direction;

text(p+"-direction",arrow(d));

el(p+"-direction").className=
"direction "+cls(d);

text(p+"-lock",
s.locked?"🔒 SIGNAL LOCKED":
"AWAITING VALID DATA");

text(p+"-support",pct(s.support));

el(p+"-support").className=
"score "+(
s.support==null?"purple":
s.support>=50?"up":"down"
);

setValue(p+"-price",money(s.price),"");
setValue(p+"-score",pct(s.score),"purple");
setValue(p+"-target",money(s.target),"");

const conf=s.confirmations;

text(p+"-confirm",
"PROGRESSIVE CONFIRMATIONS "+
(conf==null?"—":conf+"/3"));

for(let i=1;i<=3;i++){

el(p+"-c"+i).className=
conf!=null&&conf>=i?"on":"";

}

text(p+"-quality",
conf===3?"STRONG":
conf===2?"MODERATE":
conf==null?"—":"WEAK");

text(p+"-alert",
s.divergence
?"⚠ MARKET DIVERGENCE — Signal remains locked."
:s.live&&s.locked
?"✓ SIGNAL ACTIVE — Live market analysis."
:"Market data unavailable or updating.");

el(p+"-alert").className=
s.divergence?"alert bad":"alert";

text(p+"-projected",money(s.projected));
text(p+"-momentum",pct(s.technical?.momentum));
text(p+"-move",pct(s.move));

const m=s.market;

text(p+"-market-up","UP "+pct(m?.up));
text(p+"-market-down","DOWN "+pct(m?.down));

el(p+"-market-green").style.width=(m?.up??0)+"%";
el(p+"-market-red").style.width=(m?.down??0)+"%";

text(p+"-market-source",
m?"Market direction: "+m.direction+
" • "+m.source:"—");

const t=s.technical;
const pr=s.pressure;

renderRadar(p+"-t",t,[
t?.ema,
t?.rsi,
pct(t?.momentum)
]);

renderRadar(p+"-p",pr,[
pr?.acceleration,
pr?.volume!=null?pr.volume+"x":"—",
pr?.strength
]);

renderRadar(p+"-m",m,[
d,
m&&d?(s.divergence?"ACTIVE":"NONE"):"—",
m?.strength
]);

const a=s.analysis;

setValue(p+"-combined-up",pct(a?.up),"up");
setValue(p+"-combined-down",pct(a?.down),"down");

el(p+"-combined-green").style.width=(a?.up??0)+"%";
el(p+"-combined-red").style.width=(a?.down??0)+"%";

chart(p+"-chart",s.candles);

text(p+"-source",
s.source?s.source+" • CLOSED 1M CANDLES":"—");

setValue(p+"-bull",s.counts?.bullish,"up");
setValue(p+"-bear",s.counts?.bearish,"down");
setValue(p+"-dojis",s.counts?.doji,"yellow");

const dj=s.doji;

setValue(p+"-doji-name",dj?.name,dj?.color||"yellow");

drawDoji(p,dj);

text(p+"-body",pct(dj?.body));
text(p+"-upper",pct(dj?.upper));
text(p+"-lower",pct(dj?.lower));

setValue(p+"-wins",stats?.wins??0,"up");
setValue(p+"-losses",stats?.losses??0,"down");
setValue(p+"-pending",stats?.pending??0,"yellow");
setValue(p+"-accuracy",pct(stats?.accuracy),"purple");

text(p+"-total",
"Officially resolved signals: "+(stats?.total??0));

history(p+"-history",stats?.recent);

}

function renderMarkets(){

for(const [symbol,name,icon] of markets){

const s=states[symbol]||{};

const active=fresh(s);

const d=active?s.direction:null;

text("mini-"+symbol,arrow(d));

el("mini-"+symbol).className=
"market-signal "+cls(d);

text("score-"+symbol,
active?pct(s.support??s.score):"—");

el("score-"+symbol).className=
"market-score "+(
active&&s.support!=null&&s.support<50
?"down":cls(d)
);

text("mode-"+symbol,
active&&s.locked
?"🔒 LOCKED"
:s.mode||"CONNECTING");

}

}

function renderResults(all){

const tbody=el("all-results");

tbody.replaceChildren();

const entries=[
["POLY","Polymarket BTC 5M"],
...markets.map(([symbol,name])=>[symbol,name])
];

for(const [symbol,name] of entries){

const s=all[symbol]||{};

const tr=document.createElement("tr");

[
name,
s.wins??0,
s.losses??0,
s.pending??0,
pct(s.accuracy)

].forEach((value,i)=>{

const td=document.createElement("td");

td.textContent=value;

td.className=[
"",
"up",
"down",
"yellow",
"purple"
][i];

tr.appendChild(td);

});

tbody.appendChild(tr);

}

}

function timer(end){

if(!end)return "—:—";

const seconds=Math.max(
0,
Math.ceil((end*1000-Date.now()-offset)/1000)
);

return String(Math.floor(seconds/60))
.padStart(2,"0")+":"+
String(seconds%60).padStart(2,"0");

}

function countdown(){

text("poly-timer",timer(states.POLY?.end));
text("kalshi-timer",timer(states.BTC?.end));

for(const [symbol] of markets){

text("timer-"+symbol,timer(states[symbol]?.end));

if(!fresh(states[symbol])){

text("mini-"+symbol,"—");
text("score-"+symbol,"—");

}

}

for(const [p,key] of [
["poly","POLY"],
["kalshi","BTC"]
]){

if(!fresh(states[key])){

text(p+"-direction","—");
text(p+"-support","—");
text(p+"-score","—");
text(p+"-lock","UPDATING MARKET");

}

}

}

async function update(){

if(updating)return;

updating=true;

try{

const response=await fetch(
"/api/state",
{cache:"no-store"}
);

if(!response.ok)throw Error("API");

const data=await response.json();

offset=data.server_time*1000-Date.now();

states=data.states||{};

const live=Object.values(states)
.some(s=>fresh(s)&&s.live);

text("connection",
live?"● LIVE":"● CONNECTING");

el("connection").className=
live?"up":"yellow";

text("clock",data.ny+" ET");

renderPanel(
"poly",
states.POLY||{},
data.results.POLY
);

renderMarkets();

renderPanel(
"kalshi",
states.BTC||{},
data.results.BTC
);

renderResults(data.results);

countdown();

}catch(error){

text("connection","● CONNECTION LOST");

el("connection").className="yellow";

console.error(error);

}finally{

updating=false;

}

}

update();

setInterval(update,5000);
setInterval(countdown,1000);

</script>

</body>
</html>
"""


# ==========================================
# ROUTES
# ==========================================

@app.before_request
def initialize():

    start_workers()


@app.route("/")
def home():

    return render_template_string(
        HTML,
        markets=MARKETS
    )


@app.route("/api/state")
def state_api():

    with STATE_LOCK:
        states = dict(STATES)

    results = {
        "POLY": statistics("POLYMARKET", "BTC")
    }

    for asset, name, icon in MARKETS:

        results[asset] = statistics(
            "KALSHI", asset
        )

    response = jsonify({
        "states": states,
        "results": results,
        "server_time": int(time.time()),
        "ny": datetime.now(NY).strftime("%I:%M:%S %p")
    })

    response.headers["Cache-Control"] = "no-store"

    return response


@app.route("/api/markets")
def markets_api():

    with STATE_LOCK:
        return jsonify(dict(STATES))


@app.route("/health")
def health():

    with STATE_LOCK:

        markets = {
            key: {
                "live": value.get("live"),
                "ticker": value.get("ticker"),
                "updated": value.get("updated")
            }
            for key, value in STATES.items()
        }

    return jsonify({
        "status": "ok",
        "service": "BOT-4-PRO-V3-DUAL",
        "workers_started": STARTED,
        "database": os.path.exists(DB),
        "markets": markets
    })


if __name__ == "__main__":

    start_workers()

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", 10000)),
        threaded=True,
        use_reloader=False
    )
