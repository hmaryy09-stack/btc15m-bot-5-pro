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

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
KRAKEN = "https://api.kraken.com/0/public"
COINBASE = "https://api.exchange.coinbase.com"
KALSHI = "https://external-api.kalshi.com/trade-api/v2"

NY = ZoneInfo("America/New_York")

DATA_DIR = os.getenv("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)

DB = os.path.join(DATA_DIR, "dual_market_pro_v1.db")

LOCAL = threading.local()
START_LOCK = threading.Lock()
STATE_LOCK = threading.Lock()
CATALOG_LOCK = threading.Lock()

STARTED = False
STATES = {}
CATALOG = []
CATALOG_TIME = 0

MARKETS = [
    ("BTC", "Bitcoin"),
    ("ETH", "Ethereum"),
    ("GOLD", "Gold"),
    ("SOL", "Solana"),
    ("XRP", "XRP"),
    ("DOGE", "Dogecoin"),
    ("ADA", "Cardano"),
    ("BNB", "BNB"),
    ("SILVER", "Silver"),
    ("OIL", "WTI Crude Oil")
]

ALIASES = {
    "BTC": ["BITCOIN", "BTC"],
    "ETH": ["ETHEREUM", "ETH"],
    "GOLD": ["GOLD", "XAU"],
    "SOL": ["SOLANA", "SOL"],
    "XRP": ["XRP"],
    "DOGE": ["DOGECOIN", "DOGE"],
    "ADA": ["CARDANO", "ADA"],
    "BNB": ["BNB"],
    "SILVER": ["SILVER", "XAG"],
    "OIL": ["WTI", "CRUDE OIL"]
}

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
            platform TEXT NOT NULL,
            asset TEXT NOT NULL,
            ticker TEXT,
            direction TEXT NOT NULL,
            score REAL,
            entry REAL,
            target REAL,
            start INTEGER,
            end INTEGER,
            created INTEGER,
            result TEXT DEFAULT 'PENDING',
            resolved INTEGER
        )
        """)

        con.execute("""
        CREATE INDEX IF NOT EXISTS idx_market
        ON signals(platform, asset, created)
        """)

        con.execute("""
        CREATE INDEX IF NOT EXISTS idx_pending
        ON signals(result, end)
        """)


init_db()


def save_signal(
    platform, asset, ticker, direction,
    score, entry, target, start, end
):

    key = f"{platform}:{ticker}"

    with db() as con:

        con.execute("""
        INSERT OR IGNORE INTO signals (
            id, platform, asset, ticker,
            direction, score, entry, target,
            start, end, created, result
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')
        """, (
            key, platform, asset, ticker,
            direction, score, entry, target,
            start, end, int(time.time())
        ))

    return get_signal(platform, ticker)


def get_signal(platform, ticker):

    with db() as con:

        row = con.execute("""
        SELECT * FROM signals WHERE id=?
        """, (f"{platform}:{ticker}",)).fetchone()

    return dict(row) if row else None


# ==========================================
# API CONNECTIONS
# ==========================================

def api(url, params=None):

    if not hasattr(LOCAL, "session"):

        LOCAL.session = requests.Session()

        LOCAL.session.headers.update({
            "User-Agent": "DualMarketPro/1.0",
            "Accept": "application/json",
            "Cache-Control": "no-cache"
        })

    try:

        response = LOCAL.session.get(
            url,
            params=params,
            timeout=(4, 8)
        )

        response.raise_for_status()

        return response.json()

    except Exception as e:

        print("API ERROR:", url, str(e), flush=True)

        return None


def number(value):

    try:

        value = float(value)

        return value if math.isfinite(value) else None

    except Exception:

        return None


def parse(value):

    try:

        result = (
            json.loads(value)
            if isinstance(value, str)
            else value
        )

        return result if isinstance(result, list) else []

    except Exception:

        return []


def clamp(value, low, high):

    return max(low, min(high, value))


def timestamp(value):

    try:

        return int(
            datetime.fromisoformat(
                value.replace("Z", "+00:00")
            ).timestamp()
        )

    except Exception:

        return 0


# ==========================================
# CRYPTO PRICE AND CANDLES
# ==========================================

def crypto_data(asset):

    pair = "XBTUSD" if asset == "BTC" else asset + "USD"

    raw = api(
        f"{KRAKEN}/OHLC",
        {"pair": pair, "interval": 1}
    )

    data = []

    try:

        key = next(
            k for k in raw["result"]
            if k != "last"
        )

        for x in raw["result"][key][:-1][-100:]:

            data.append({
                "time": int(x[0]),
                "open": float(x[1]),
                "high": float(x[2]),
                "low": float(x[3]),
                "close": float(x[4]),
                "volume": float(x[6])
            })

    except Exception:

        data = []

    if valid_candles(data):

        ticker = api(
            f"{KRAKEN}/Ticker",
            {"pair": pair}
        )

        try:

            price = float(
                next(iter(ticker["result"].values()))["c"][0]
            )

        except Exception:

            price = None

        return price, data, "Kraken"

    # Coinbase backup

    raw = api(
        f"{COINBASE}/products/{asset}-USD/candles",
        {"granularity": 60}
    )

    data = []

    if isinstance(raw, list):

        for x in raw:

            try:

                if int(x[0]) + 60 > time.time():
                    continue

                data.append({
                    "time": int(x[0]),
                    "low": float(x[1]),
                    "high": float(x[2]),
                    "open": float(x[3]),
                    "close": float(x[4]),
                    "volume": float(x[5])
                })

            except Exception:

                continue

    data.sort(key=lambda x: x["time"])
    data = data[-100:]

    if valid_candles(data):

        ticker = api(
            f"{COINBASE}/products/{asset}-USD/ticker"
        )

        price = number(
            (ticker or {}).get("price")
        )

        return price, data, "Coinbase"

    # Binance backup

    for base in [
        "https://api.binance.us",
        "https://api.binance.com"
    ]:

        raw = api(
            f"{base}/api/v3/klines",
            {
                "symbol": asset + "USDT",
                "interval": "1m",
                "limit": 101
            }
        )

        data = []

        if isinstance(raw, list):

            for x in raw:

                try:

                    if int(x[6]) >= time.time()*1000:
                        continue

                    data.append({
                        "time": int(x[0])//1000,
                        "open": float(x[1]),
                        "high": float(x[2]),
                        "low": float(x[3]),
                        "close": float(x[4]),
                        "volume": float(x[5])
                    })

                except Exception:

                    continue

        if valid_candles(data):

            ticker = api(
                f"{base}/api/v3/ticker/price",
                {"symbol": asset+"USDT"}
            )

            price = number(
                (ticker or {}).get("price")
            )

            return price, data, "Binance USDT"

    return None, [], "Unavailable"


def valid_candles(data):

    if len(data) < 25:
        return False

    if time.time() - data[-1]["time"] > 180:
        return False

    for row in data:

        if not all(
            math.isfinite(v)
            for v in row.values()
        ):
            return False

        if row["close"] <= 0:
            return False

    return True


# ==========================================
# INDICATORS
# ==========================================

def ema(values, period):

    if len(values) < period:
        return None

    k = 2/(period+1)

    result = sum(values[:period])/period

    for value in values[period:]:

        result = value*k + result*(1-k)

    return result


def rsi(values, period=14):

    if len(values) <= period:
        return 50

    changes = [
        values[i]-values[i-1]
        for i in range(1, len(values))
    ]

    gains = [max(x, 0) for x in changes]
    losses = [max(-x, 0) for x in changes]

    gain = sum(gains[-period:])/period
    loss = sum(losses[-period:])/period

    if gain == 0 and loss == 0:
        return 50

    if loss == 0:
        return 100

    return 100-100/(1+gain/loss)


def trend(value):

    if value >= 55:
        return "BULLISH"

    if value <= 45:
        return "BEARISH"

    return "NEUTRAL"


def intensity(value):

    strength = abs(value-50)

    if strength < 5:
        return "WEAK"

    if strength < 15:
        return "MODERATE"

    if strength < 25:
        return "STRONG"

    return "VERY STRONG"


# ==========================================
# RADAR 1 - TECHNICAL STRENGTH
# ==========================================

def technical_radar(data):

    if not valid_candles(data):
        return None

    values = [x["close"] for x in data]

    fast = ema(values, 5)
    slow = ema(values, 13)
    long = ema(values, 21)

    rv = rsi(values)

    momentum = (
        (values[-1]-values[-4])
        / values[-4]*100
    )

    gap = (fast-slow)/slow*100
    long_gap = (slow-long)/long*100

    weighted = (
        math.tanh(gap/0.10)*0.35
        + math.tanh((rv-50)/18)*0.25
        + math.tanh(momentum/0.18)*0.25
        + math.tanh(long_gap/0.15)*0.15
    )

    up = round(
        clamp(50+weighted*45, 5, 95),
        1
    )

    votes = [
        "UP" if fast > slow else
        "DOWN" if fast < slow else "NEUTRAL",

        "UP" if rv > 50 else
        "DOWN" if rv < 50 else "NEUTRAL",

        "UP" if momentum > 0 else
        "DOWN" if momentum < 0 else "NEUTRAL"
    ]

    return {
        "up": up,
        "down": round(100-up, 1),
        "trend": trend(up),
        "intensity": intensity(up),
        "rsi": round(rv, 1),
        "momentum": round(momentum, 3),
        "ema": (
            "BULLISH" if fast > slow else
            "BEARISH" if fast < slow else "NEUTRAL"
        ),
        "votes": votes
    }


# ==========================================
# RADAR 2 - MARKET PRESSURE
# ==========================================

def pressure_radar(data):

    if not valid_candles(data):
        return None

    buy = 0
    sell = 0

    for row in data[-8:]:

        spread = row["high"]-row["low"]

        position = (
            clamp(
                (row["close"]-row["low"])/spread,
                0, 1
            )
            if spread > 0 else 0.5
        )

        buy += row["volume"]*position
        sell += row["volume"]*(1-position)

    total = buy+sell

    if total <= 0:
        return None

    up = round(buy/total*100, 1)

    values = [x["close"] for x in data]

    last = (
        (values[-1]-values[-2])
        / values[-2]*100
    )

    previous = (
        (values[-2]-values[-3])
        / values[-3]*100
    )

    acceleration = round(
        clamp((last-previous)*500, -100, 100),
        1
    )

    volumes = [
        x["volume"]
        for x in data[-21:-1]
    ]

    average = sum(volumes)/len(volumes)

    relative = (
        round(data[-1]["volume"]/average, 2)
        if average > 0 else None
    )

    return {
        "up": up,
        "down": round(100-up, 1),
        "trend": trend(up),
        "intensity": intensity(up),
        "acceleration": acceleration,
        "volume": relative,
        "volume_status": (
            "UNAVAILABLE" if relative is None else
            "HIGH" if relative >= 1.5 else
            "LOW" if relative < 0.7 else "NORMAL"
        )
    }


# ==========================================
# RADAR 3 - MARKET SENTIMENT
# ==========================================

def sentiment_radar(up, down, source):

    if up is None or down is None:
        return None

    if up < 0 or down < 0 or up+down <= 0:
        return None

    value = round(up/(up+down)*100, 1)

    return {
        "up": value,
        "down": round(100-value, 1),
        "raw_up": round(up*100, 1),
        "raw_down": round(down*100, 1),
        "trend": trend(value),
        "intensity": intensity(value),
        "source": source
    }


# ==========================================
# SMART DOJI DETECTOR
# ==========================================

def detect_doji(data, technical):

    if not data:
        return {"name": "NO DATA", "color": "yellow"}

    row = data[-1]

    spread = row["high"]-row["low"]

    if spread <= 0:

        return {
            "name": "FLAT CANDLE",
            "color": "yellow"
        }

    body = abs(row["close"]-row["open"])

    upper = row["high"]-max(
        row["open"], row["close"]
    )

    lower = min(
        row["open"], row["close"]
    )-row["low"]

    if body/spread > 0.12:

        return {
            "name": "NO DOJI DETECTED",
            "color": "muted"
        }

    tech = technical["up"] if technical else 50

    if lower/spread >= 0.65:

        return {
            "name": "DRAGONFLY DOJI",
            "color": "up" if tech >= 55 else "yellow"
        }

    if upper/spread >= 0.65:

        return {
            "name": "GRAVESTONE DOJI",
            "color": "down" if tech <= 45 else "yellow"
        }

    return {
        "name": "CLASSIC DOJI",
        "color": "yellow"
    }


# ==========================================
# COMBINED ANALYSIS
# ==========================================

def analyze(technical, pressure, market):

    parts = []

    if technical:
        parts.append((technical["up"], 0.45))

    if pressure:
        parts.append((pressure["up"], 0.25))

    if market:
        parts.append((market["up"], 0.30))

    if not parts:
        return None

    total = sum(w for _, w in parts)

    raw = sum(v*w for v, w in parts)/total

    up = round(raw, 1)

    direction = (
        "UP" if raw > 50 else
        "DOWN" if raw < 50 else None
    )

    return {
        "direction": direction,
        "up": up,
        "down": round(100-up, 1),
        "score": round(max(up, 100-up), 1),
        "radars": len(parts)
    }


# ==========================================
# POLYMARKET BTC 5M
# ==========================================

def poly_slug():

    start = int(time.time())//300*300

    return f"btc-updown-5m-{start}"


def poly_market(slug):

    data = api(f"{GAMMA}/markets/slug/{slug}")

    return data if isinstance(data, dict) else None


def midpoint(token):

    if not token:
        return None

    data = api(
        f"{CLOB}/midpoint",
        {"token_id": token}
    )

    value = number((data or {}).get("mid"))

    if value is not None and 0 <= value <= 1:
        return value

    return None


def poly_prices(market):

    if not market:
        return None, None, "Unavailable"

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

    if up is not None and down is not None:

        return up, down, "CLOB Midpoint"

    prices = parse(market.get("outcomePrices"))

    values = {
        str(name).lower(): number(price)
        for name, price in zip(outcomes, prices)
    }

    return (
        values.get("up"),
        values.get("down"),
        "Gamma Reference"
    )


# ==========================================
# KALSHI SERIES DISCOVERY
# ==========================================

def series_catalog():

    global CATALOG, CATALOG_TIME

    with CATALOG_LOCK:

        if CATALOG and time.time()-CATALOG_TIME < 600:
            return CATALOG

        items = []
        cursor = None

        for _ in range(40):

            params = {"limit": 200}

            if cursor:
                params["cursor"] = cursor

            data = api(f"{KALSHI}/series", params)

            if not isinstance(data, dict):
                break

            items.extend(data.get("series", []))

            cursor = data.get("cursor")

            if not cursor:
                break

        if items:

            CATALOG = items
            CATALOG_TIME = time.time()

        return CATALOG


def discover_series(asset):

    override = os.getenv(
        f"KALSHI_{asset}_SERIES"
    )

    if override:
        return [override]

    candidates = []

    if asset == "BTC":
        candidates.append("KXBTC15M")

    for row in series_catalog():

        ticker = str(row.get("ticker", ""))

        title = str(row.get("title", ""))

        frequency = str(row.get("frequency", ""))

        text = (
            ticker+" "+title+" "+frequency
        ).upper()

        compact = "".join(
            c for c in text if c.isalnum()
        )

        if "15MIN" not in compact and "15M" not in compact:
            continue

        matches = any(
            alias in text
            for alias in ALIASES[asset]
        )

        if matches and ticker not in candidates:
            candidates.append(ticker)

    return candidates


def active_kalshi_market(asset):

    now = int(time.time())

    for series in discover_series(asset):

        data = api(
            f"{KALSHI}/markets",
            {
                "series_ticker": series,
                "status": "open",
                "limit": 100
            }
        )

        if not isinstance(data, dict):
            continue

        markets = []

        for row in data.get("markets", []):

            end = timestamp(row.get("close_time", ""))
            opened = timestamp(row.get("open_time", ""))

            start = max(opened, end-900)

            if start <= now < end:

                markets.append((end, row))

        if markets:

            markets.sort(key=lambda x: x[0])

            return markets[0][1]

    return None


def kalshi_prices(market):

    if not market:
        return None, None

    bid = number(market.get("yes_bid_dollars"))
    ask = number(market.get("yes_ask_dollars"))

    if bid is None:

        old = number(market.get("yes_bid"))
        bid = old/100 if old is not None else None

    if ask is None:

        old = number(market.get("yes_ask"))
        ask = old/100 if old is not None else None

    if (
        bid is not None and ask is not None
        and 0 <= bid <= ask <= 1
    ):

        up = (bid+ask)/2

    else:

        up = number(market.get("last_price_dollars"))

        if up is None:

            old = number(market.get("last_price"))

            up = old/100 if old is not None else None

    if up is None or not 0 <= up <= 1:

        return None, None

    return up, 1-up


def kalshi_target(market):

    if not market:
        return None

    return number(market.get("floor_strike"))


# ==========================================
# STATE MANAGEMENT
# ==========================================

def publish(key, state):

    state["updated"] = int(time.time())

    with STATE_LOCK:

        STATES[key] = state


def create_state(
    platform, asset, title, ticker,
    start, end, price, target,
    data, source, market_radar,
    official, can_lock
):

    technical = technical_radar(data)
    pressure = pressure_radar(data)

    analysis = analyze(
        technical,
        pressure,
        market_radar
    )

    locked = get_signal(platform, ticker)

    if (
        can_lock
        and analysis
        and analysis["direction"]
        and start <= time.time() < end
        and not locked
    ):

        locked = save_signal(
            platform,
            asset,
            ticker,
            analysis["direction"],
            analysis["score"],
            price,
            target,
            start,
            end
        )

    direction = locked["direction"] if locked else None

    confirmations = (
        technical["votes"].count(direction)
        if technical and direction else None
    )

    live_score = None

    if analysis and direction:

        live_score = (
            analysis["up"]
            if direction == "UP"
            else analysis["down"]
        )

    return {
        "platform": platform,
        "asset": asset,
        "title": title,
        "ticker": ticker,
        "start": start,
        "end": end,
        "price": price,
        "target": target,
        "difference": (
            round(price-target, 4)
            if price is not None and target is not None
            else None
        ),
        "direction": direction,
        "score": locked["score"] if locked else None,
        "locked": bool(locked),
        "live_score": live_score,
        "technical": technical,
        "pressure": pressure,
        "market": market_radar,
        "analysis": analysis,
        "confirmations": confirmations,
        "candles": data[-40:],
        "doji": detect_doji(data, technical),
        "source": source,
        "official": official,
        "live": bool(can_lock)
    }


# ==========================================
# POLYMARKET WORKER
# ==========================================

def update_poly():

    slug = poly_slug()

    start = int(slug.split("-")[-1])
    end = start+300

    with ThreadPoolExecutor(max_workers=2) as pool:

        a = pool.submit(crypto_data, "BTC")
        b = pool.submit(poly_market, slug)

        price, data, source = a.result()
        market = b.result()

    up, down, market_source = poly_prices(market)

    radar = sentiment_radar(
        up, down, market_source
    )

    if slug != poly_slug():
        return

    complete = bool(
        price is not None
        and valid_candles(data)
        and pressure_radar(data)
        and radar
        and market
        and market.get("closed") is not True
        and market.get("active") is not False
        and market.get("acceptingOrders") is not False
    )

    state = create_state(
        "POLYMARKET",
        "BTC",
        (market or {}).get(
            "question",
            "Bitcoin Up or Down"
        ),
        slug,
        start,
        end,
        price,
        None,
        data,
        source,
        radar,
        True,
        complete
    )

    publish("POLY", state)


# ==========================================
# KALSHI WORKERS
# ==========================================

def update_kalshi(asset, name):

    market = active_kalshi_market(asset)

    price = None
    data = []
    source = "Kalshi"

    if asset not in ("GOLD", "SILVER", "OIL"):

        price, data, source = crypto_data(asset)

    if market:

        ticker = market["ticker"]

        end = timestamp(market.get("close_time", ""))

        start = max(
            timestamp(market.get("open_time", "")),
            end-900
        )

        up, down = kalshi_prices(market)

        radar = sentiment_radar(
            up, down, "Kalshi Contract Price"
        )

        target = kalshi_target(market)

        if asset in ("GOLD", "SILVER", "OIL"):

            complete = bool(radar)

        else:

            complete = bool(
                radar
                and valid_candles(data)
                and pressure_radar(data)
            )

        state = create_state(
            "KALSHI",
            asset,
            market.get("title", name),
            ticker,
            start,
            end,
            price,
            target,
            data,
            source,
            radar,
            True,
            complete
        )

        state["name"] = name

        state["mode"] = (
            "MARKET SENTIMENT"
            if asset in ("GOLD", "SILVER", "OIL")
            else "OFFICIAL CONTRACT"
        )

    elif asset not in ("GOLD", "SILVER", "OIL", "BTC"):

        start = int(time.time())//900*900
        end = start+900

        ticker = f"TECH-{asset}-{start}"

        state = create_state(
            "TECHNICAL",
            asset,
            name,
            ticker,
            start,
            end,
            price,
            None,
            data,
            source,
            None,
            False,
            bool(
                price is not None
                and valid_candles(data)
                and pressure_radar(data)
            )
        )

        state["name"] = name
        state["mode"] = "TECHNICAL ONLY"

    else:

        state = {
            "asset": asset,
            "name": name,
            "title": name,
            "direction": None,
            "locked": False,
            "official": False,
            "live": False,
            "mode": "CONTRACT UNAVAILABLE",
            "end": 0
        }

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

    data = api(f"{KALSHI}/markets/{ticker}")

    if not isinstance(data, dict):
        return None

    market = data.get("market", {})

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

            active = {row["id"] for row in rows}

            retry = {
                k: v for k, v in retry.items()
                if k in active
            }

            due = [
                row for row in rows
                if retry.get(row["id"], 0) <= now
            ]

            for row in due[:20]:

                if row["platform"] == "POLYMARKET":

                    actual = settle_poly(row["ticker"])

                elif row["platform"] == "KALSHI":

                    actual = settle_kalshi(row["ticker"])

                else:

                    with db() as con:

                        con.execute("""
                        UPDATE signals
                        SET result='UNVERIFIED', resolved=?
                        WHERE id=? AND result='PENDING'
                        """, (now, row["id"]))

                    continue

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

                    retry[row["id"]] = int(time.time())+45

        except Exception:

            traceback.print_exc()

        time.sleep(15)


# ==========================================
# STATISTICS
# ==========================================

def statistics(platform, asset="BTC"):

    cutoff = int(time.time())-86400

    with db() as con:

        rows = con.execute("""
        SELECT result, COUNT(*) AS n
        FROM signals
        WHERE platform=? AND asset=?
        AND created>=?
        GROUP BY result
        """, (platform, asset, cutoff)).fetchall()

        recent = con.execute("""
        SELECT direction, score, result, start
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

    total = wins+losses

    history = []

    for row in recent:

        item = dict(row)

        item["hour"] = datetime.fromtimestamp(
            item["start"], NY
        ).strftime("%I:%M %p")

        history.append(item)

    return {
        "wins": wins,
        "losses": losses,
        "pending": pending,
        "total": total,
        "accuracy": (
            round(wins/total*100, 1)
            if total else None
        ),
        "recent": history
    }


# ==========================================
# BACKGROUND WORKERS
# ==========================================

def loop_worker(function, interval, *args):

    while True:

        started = time.monotonic()

        try:

            function(*args)

        except Exception:

            traceback.print_exc()

        elapsed = time.monotonic()-started

        time.sleep(max(1, interval-elapsed))


def start_workers():

    global STARTED

    with START_LOCK:

        if STARTED:
            return

        STARTED = True

        threading.Thread(
            target=loop_worker,
            args=(update_poly, 5),
            daemon=True
        ).start()

        for asset, name in MARKETS:

            threading.Thread(
                target=loop_worker,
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

        print("DUAL MARKET PRO V1 STARTED", flush=True)


# ==========================================
# PROFESSIONAL NEON DASHBOARD
# ==========================================

HTML = """
<!DOCTYPE html>
<html lang="en">
<head>

<meta charset="UTF-8">

<meta name="viewport"
content="width=device-width,initial-scale=1">

<title>DUAL MARKET PRO V1</title>

<style>

:root{
--green:#22ff9a;
--red:#ff416d;
--purple:#a85cff;
--blue:#38bdf8;
--yellow:#ffcf65;
--muted:#a8a2c4;
}

*{box-sizing:border-box}

body{
margin:0;
color:white;
font-family:Arial,sans-serif;
background:radial-gradient(
ellipse at top,#281044,#05030d 65%
);
}

.wrap{
width:min(1050px,calc(100% - 16px));
margin:auto;
padding:12px 0 30px;
}

.card{
background:linear-gradient(145deg,#150c2a,#090714);
border:1px solid #8145d2;
border-radius:16px;
padding:15px;
margin-bottom:12px;
box-shadow:0 0 18px #8b4ae025;
}

.header{
text-align:center;
padding:25px 10px;
}

.brand{
font-size:28px;
font-weight:950;
letter-spacing:1px;
}

.small{
font-size:11px;
color:var(--muted);
line-height:1.6;
}

.label{
font-size:13px;
font-weight:900;
letter-spacing:.7px;
margin-bottom:12px;
}

.up{color:var(--green)}
.down{color:var(--red)}
.yellow{color:var(--yellow)}
.purple{color:var(--purple)}
.blue{color:var(--blue)}
.muted{color:var(--muted)}

.center{text-align:center}

.section{
padding:18px 10px;
margin:15px 0;
border-radius:14px;
font-size:21px;
font-weight:950;
text-align:center;
}

.poly-section{
background:#09253b;
border:1px solid #38bdf8;
color:#65d8ff;
}

.kalshi-section{
background:#21103c;
border:1px solid #a85cff;
color:#c49aff;
}

.grid2,.grid3,.grid4,.markets{
display:grid;
gap:9px;
}

.grid2{
grid-template-columns:1fr 1fr;
}

.grid3,.markets{
grid-template-columns:repeat(3,1fr);
}

.grid4{
grid-template-columns:repeat(4,1fr);
}

.metric{
background:#090716;
border:1px solid #49316d;
border-radius:11px;
padding:12px;
min-width:0;
}

.value{
font-size:22px;
font-weight:950;
margin-top:7px;
overflow-wrap:anywhere;
}

.direction{
font-size:47px;
font-weight:950;
text-shadow:0 0 20px currentColor;
}

.score{
font-size:38px;
font-weight:950;
}

.alert{
background:#0a0918;
border:1px solid #6742a0;
padding:12px;
border-radius:10px;
margin-top:10px;
font-size:13px;
line-height:1.5;
}

.market-card{
padding:14px 8px;
border:1px solid #7346ac;
background:#100b20;
border-radius:12px;
text-align:center;
min-width:0;
}

.market-name{
font-size:14px;
font-weight:900;
}

.market-signal{
font-size:25px;
font-weight:950;
margin:12px 0;
text-shadow:0 0 12px currentColor;
}

.market-mode{
font-size:9px;
color:var(--muted);
min-height:20px;
}

.bar{
height:12px;
display:flex;
overflow:hidden;
border-radius:20px;
background:#30233f;
margin:14px 0;
}

.green-bar{
background:linear-gradient(90deg,#008b64,#22ff9a);
transition:width .6s;
}

.red-bar{
background:linear-gradient(90deg,#9c2448,#ff416d);
transition:width .6s;
}

.radar{
width:215px;
height:215px;
margin:18px auto;
position:relative;
overflow:hidden;
border-radius:50%;
border:1px solid #8e66dd;
background:radial-gradient(circle,#151b34,#070a18);
box-shadow:0 0 30px #7042db45;
}

.radar-grid{
position:absolute;
inset:0;
border-radius:50%;
background:repeating-radial-gradient(
circle,
transparent 0px,
transparent 24px,
#7666ba55 25px,
transparent 26px
);
}

.radar-grid:before{
content:"";
position:absolute;
left:50%;
height:100%;
width:1px;
background:#8170c955;
}

.radar-grid:after{
content:"";
position:absolute;
top:50%;
width:100%;
height:1px;
background:#8170c955;
}

.sweep{
position:absolute;
inset:0;
border-radius:50%;
background:conic-gradient(
transparent 0deg,
transparent 285deg,
#9569ff05 290deg,
#9569ff66 355deg,
#b993ffaa 360deg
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
animation:pulse 2s infinite alternate;
}

.dot1{
top:25%;left:65%;
background:var(--red);
color:var(--red);
}

.dot2{
top:70%;left:30%;
background:var(--green);
color:var(--green);
}

.dot3{
top:77%;left:55%;
background:var(--purple);
color:var(--purple);
}

@keyframes pulse{
from{opacity:.3}
to{opacity:1}
}

.radar-core{
position:absolute;
inset:27%;
border:1px solid #9271df;
border-radius:50%;
background:#0b1020;
display:flex;
flex-direction:column;
align-items:center;
justify-content:center;
}

.radar-number{
font-size:28px;
font-weight:950;
}

.radar-title{
font-size:17px;
font-weight:950;
text-align:center;
}

.chart{
width:100%;
height:auto;
background:#070612;
border-radius:10px;
}

table{
width:100%;
border-collapse:collapse;
font-size:12px;
}

th,td{
padding:11px 4px;
border-bottom:1px solid #332448;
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
padding:20px;
}

@media(max-width:600px){

.brand{font-size:23px}
.direction{font-size:36px}
.score{font-size:31px}
.value{font-size:18px}
.metric{padding:9px}
.market-name{font-size:12px}
.market-signal{font-size:21px}

.grid4{
grid-template-columns:1fr 1fr;
}

}

@media(prefers-reduced-motion:reduce){

.sweep,.dot{animation:none}

}

</style>
</head>

<body>

<div class="wrap">

<div class="card header">

<div class="brand">
<span class="purple">DUAL MARKET</span> PRO
</div>

<div class="small">
V1.0 • 11 MARKETS • 6 RADARS
</div>

<div class="small">
POLYMARKET 5M + KALSHI 15M
</div>

<br>

<b id="connection" class="yellow">
CONNECTING
</b>

<div id="clock" class="small">—</div>

</div>

<div class="section poly-section">
POLYMARKET • 5 MINUTES
</div>

<div id="poly-panel"></div>

<div class="section kalshi-section">
KALSHI • 15 MINUTES
</div>

<div class="card">

<div class="label">
MULTI MARKET SIGNALS
</div>

<div id="market-grid" class="markets"></div>

</div>

<div id="kalshi-panel"></div>

<div class="footer">

DUAL MARKET PRO V1.0

<br>

SIGNALS ONLY • NO AUTOMATIC TRADING

<br>

Technical scores are experimental and are not
calibrated probabilities of success.

<br>

Technical-only signals are not official Kalshi contracts.

<br>

Commodity signals may use contract sentiment only.

<br>

Radar lights are decorative.

</div>

</div>

<script>

const el = id => document.getElementById(id);

const names = [
["BTC","Bitcoin"],
["ETH","Ethereum"],
["GOLD","Gold"],
["SOL","Solana"],
["XRP","XRP"],
["DOGE","Dogecoin"],
["ADA","Cardano"],
["BNB","BNB"],
["SILVER","Silver"],
["OIL","WTI Crude Oil"]
];

let serverOffset = 0;
let currentStates = {};
let updating = false;

function text(id,value){

const node=el(id);

if(node){

node.textContent =
value===null || value===undefined
? "—" : value;

}

}

function pct(value){

return value===null || value===undefined
? "—" : Number(value).toFixed(1)+"%";

}

function money(value){

return value===null || value===undefined
? "—"
: "$"+Number(value).toLocaleString("en-US",{
minimumFractionDigits:2,
maximumFractionDigits:4
});

}

function signalClass(value){

return value==="UP" ? "up"
: value==="DOWN" ? "down"
: "yellow";

}

function metric(id,label){

return `
<div class="metric">
<div class="small">${label}</div>
<div id="${id}" class="value">—</div>
</div>`;

}

function radarHTML(prefix,title,subtitle){

return `
<div class="card">

<div class="radar-title">${title}</div>

<div class="small center">${subtitle}</div>

<div class="radar">

<div class="radar-grid"></div>
<div class="sweep"></div>

<i class="dot dot1"></i>
<i class="dot dot2"></i>
<i class="dot dot3"></i>

<div class="radar-core">

<div id="${prefix}-main"
class="radar-number">—</div>

<div id="${prefix}-trend"
class="small">—</div>

</div>
</div>

<div class="grid2">

<div class="metric center">
<div class="small">BULLISH / UP</div>
<div id="${prefix}-up" class="value up">—</div>
</div>

<div class="metric center">
<div class="small">BEARISH / DOWN</div>
<div id="${prefix}-down" class="value down">—</div>
</div>

</div>

<div class="bar">
<div id="${prefix}-g" class="green-bar"></div>
<div id="${prefix}-r" class="red-bar"></div>
</div>

<div class="grid2">

${metric(prefix+"-intensity","INTENSITY")}
${metric(prefix+"-extra1","INDICATOR 1")}
${metric(prefix+"-extra2","INDICATOR 2")}
${metric(prefix+"-extra3","INDICATOR 3")}

</div>

</div>`;

}

function panel(prefix,platform,minutes){

return `
<div class="card">

<div class="label">
${platform} • BITCOIN • ${minutes}M
</div>

<div id="${prefix}-title" class="small">—</div>

<br>

<div class="grid2">

<div>
<div id="${prefix}-direction"
class="direction yellow">—</div>
<div id="${prefix}-lock" class="small">—</div>
</div>

<div class="center">
<div class="small">INITIAL SCORE</div>
<div id="${prefix}-score"
class="score purple">—</div>
</div>

</div>

<br>

<div class="grid3">

${metric(prefix+"-price","LIVE BTC PRICE")}
${metric(prefix+"-timer","TIME REMAINING")}
${metric(prefix+"-conf","CONFIRMATIONS")}
${metric(prefix+"-target","PRICE TO BEAT")}
${metric(prefix+"-difference","PRICE DIFFERENCE")}
${metric(prefix+"-support","LIVE SUPPORT")}

</div>

<div id="${prefix}-message" class="alert">
Connecting to market...
</div>

</div>

<div class="card">

<div class="label">BITCOIN PRICE CHART</div>

<svg id="${prefix}-chart"
class="chart"
viewBox="0 0 400 190"></svg>

<div id="${prefix}-source" class="small">—</div>

</div>

<div class="card center">

<div class="label">SMART DOJI DETECTOR</div>

<div id="${prefix}-doji"
class="value yellow">—</div>

<div class="small">
Based on the latest closed one-minute candle.
</div>

</div>

${radarHTML(
prefix+"-t",
"RADAR 1 • TECHNICAL STRENGTH",
"EMA • RSI • MOMENTUM"
)}

${radarHTML(
prefix+"-p",
"RADAR 2 • MARKET PRESSURE",
"VOLUME • ACCELERATION"
)}

${radarHTML(
prefix+"-m",
"RADAR 3 • "+platform,
"CONTRACT MARKET SENTIMENT"
)}

<div class="card">

<div class="label">COMBINED ANALYSIS</div>

<div class="grid2">

<div class="metric center">
<div class="small">UP</div>
<div id="${prefix}-combined-up"
class="value up">—</div>
</div>

<div class="metric center">
<div class="small">DOWN</div>
<div id="${prefix}-combined-down"
class="value down">—</div>
</div>

</div>

<div class="bar">
<div id="${prefix}-combined-g"
class="green-bar"></div>
<div id="${prefix}-combined-r"
class="red-bar"></div>
</div>

</div>

<div class="card">

<div class="label">
OFFICIAL RESULTS • LAST 24 HOURS
</div>

<div class="grid4">

${metric(prefix+"-wins","WINS")}
${metric(prefix+"-losses","LOSSES")}
${metric(prefix+"-pending","PENDING")}
${metric(prefix+"-accuracy","ACCURACY")}

</div>

</div>

<div class="card">

<div class="label">
SIGNAL HISTORY • LAST 10
</div>

<table>

<thead>
<tr>
<th>TIME NY</th>
<th>SIGNAL</th>
<th>SCORE</th>
<th>RESULT</th>
</tr>
</thead>

<tbody id="${prefix}-history"></tbody>

</table>

</div>`;

}

el("poly-panel").innerHTML =
panel("poly","POLYMARKET",5);

el("kalshi-panel").innerHTML =
panel("kalshi","KALSHI",15);

el("market-grid").innerHTML =
names.map(([symbol,name])=>`

<div class="market-card">

<div class="market-name">${name}</div>

<div class="small">${symbol} • 15M</div>

<div id="mini-${symbol}"
class="market-signal yellow">—</div>

<div id="mini-score-${symbol}"
class="small">—</div>

<div id="mini-timer-${symbol}"
class="small">—:—</div>

<div id="mini-mode-${symbol}"
class="market-mode">CONNECTING</div>

</div>

`).join("");

function radar(prefix,data,type){

text(prefix+"-main",
data ? pct(Math.max(data.up,data.down)) : "—");

text(prefix+"-trend",data?.trend);
text(prefix+"-up",pct(data?.up));
text(prefix+"-down",pct(data?.down));
text(prefix+"-intensity",data?.intensity);

el(prefix+"-g").style.width =
(data?.up??0)+"%";

el(prefix+"-r").style.width =
(data?.down??0)+"%";

if(type==="technical"){

text(prefix+"-extra1",
data ? "RSI "+data.rsi : "—");

text(prefix+"-extra2",
data ? "EMA "+data.ema : "—");

text(prefix+"-extra3",
data ? "MOM "+data.momentum+"%" : "—");

}

if(type==="pressure"){

text(prefix+"-extra1",
data ? "ACC "+data.acceleration : "—");

text(prefix+"-extra2",
data?.volume!=null ? data.volume+"x" : "—");

text(prefix+"-extra3",data?.volume_status);

}

if(type==="market"){

text(prefix+"-extra1",
data ? "UP "+pct(data.raw_up) : "—");

text(prefix+"-extra2",
data ? "DOWN "+pct(data.raw_down) : "—");

text(prefix+"-extra3",data?.source);

}

}

function chart(id,rows){

const svg=el(id);

if(!rows || !rows.length){

svg.innerHTML=
'<text x="20" y="90" fill="#aaa">No live candle data</text>';

return;

}

const high=Math.max(...rows.map(x=>x.high));
const low=Math.min(...rows.map(x=>x.low));

const spread=Math.max(high-low,.000001);

const y=p=>10+(high-p)/spread*145;

const step=330/rows.length;

let html="";

for(let i=0;i<5;i++){

const yy=10+i*36.25;
const price=high-i*spread/4;

html+=`
<line x1="0" y1="${yy}"
x2="330" y2="${yy}"
stroke="#302743" stroke-width=".6"/>

<text x="335" y="${yy+4}"
font-size="8" fill="#aaa">
${price.toFixed(0)}
</text>`;

}

rows.forEach((r,i)=>{

const x=i*step+step/2;

const c=r.close>=r.open
? "#22ff9a" : "#ff416d";

html+=`
<line x1="${x}" y1="${y(r.high)}"
x2="${x}" y2="${y(r.low)}"
stroke="${c}"/>

<rect x="${x-step*.3}"
y="${Math.min(y(r.open),y(r.close))}"
width="${step*.6}"
height="${Math.max(
1,Math.abs(y(r.open)-y(r.close))
)}"
fill="${c}" rx="1"/>`;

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

function history(id,rows){

const tbody=el(id);

tbody.replaceChildren();

for(const row of rows||[]){

const tr=document.createElement("tr");

const values=[
row.hour,
row.direction,
pct(row.score),
row.result
];

values.forEach((value,index)=>{

const td=document.createElement("td");

td.textContent=value;

if(index===1){

td.className=signalClass(row.direction);

}

if(index===3){

td.className=row.result==="WIN" ? "up"
: row.result==="LOSS" ? "down"
: "yellow";

}

tr.appendChild(td);

});

tbody.appendChild(tr);

}

}

function fresh(s){

const now=(Date.now()+serverOffset)/1000;

return s && s.updated
&& now-s.updated<90
&& now<s.end;

}

function renderPanel(prefix,s,stats){

const active=fresh(s);

const direction=active ? s.direction : null;

text(prefix+"-title",s?.title);

text(prefix+"-direction",
direction==="UP" ? "▲ UP"
: direction==="DOWN" ? "▼ DOWN"
: "—");

el(prefix+"-direction").className=
"direction "+signalClass(direction);

text(prefix+"-lock",
active && s.locked
? "🔒 SIGNAL LOCKED"
: "AWAITING VALID DATA");

text(prefix+"-score",
active ? pct(s.score) : "—");

text(prefix+"-price",
active ? money(s.price) : "—");

text(prefix+"-target",
active ? money(s.target) : "—");

text(prefix+"-difference",
active ? money(s.difference) : "—");

text(prefix+"-support",
active ? pct(s.live_score) : "—");

text(prefix+"-conf",
active && s.confirmations!=null
? s.confirmations+"/3" : "—");

text(prefix+"-message",
active && s.live
? "LIVE MARKET DATA • "+(s.source||"")
: "Market data incomplete or updating.");

text(prefix+"-source",
active ? s.source : "Data unavailable");

text(prefix+"-doji",
active ? s.doji?.name : "—");

el(prefix+"-doji").className=
"value "+(active ? s.doji?.color||"yellow":"yellow");

radar(prefix+"-t",
active ? s.technical:null,
"technical");

radar(prefix+"-p",
active ? s.pressure:null,
"pressure");

radar(prefix+"-m",
active ? s.market:null,
"market");

const a=active ? s.analysis:null;

text(prefix+"-combined-up",pct(a?.up));
text(prefix+"-combined-down",pct(a?.down));

el(prefix+"-combined-g").style.width=
(a?.up??0)+"%";

el(prefix+"-combined-r").style.width=
(a?.down??0)+"%";

text(prefix+"-wins",stats?.wins??0);
text(prefix+"-losses",stats?.losses??0);
text(prefix+"-pending",stats?.pending??0);
text(prefix+"-accuracy",pct(stats?.accuracy));

el(prefix+"-wins").className="value up";
el(prefix+"-losses").className="value down";
el(prefix+"-pending").className="value yellow";
el(prefix+"-accuracy").className="value purple";

chart(prefix+"-chart",
active ? s.candles:[]);

history(prefix+"-history",stats?.recent);

}

function renderMarkets(markets){

for(const [symbol,name] of names){

const s=markets[symbol]||{};

const active=fresh(s);

const direction=active ? s.direction:null;

text("mini-"+symbol,
direction==="UP" ? "▲ UP"
: direction==="DOWN" ? "▼ DOWN"
: "—");

el("mini-"+symbol).className=
"market-signal "+signalClass(direction);

text("mini-score-"+symbol,
active ? pct(s.score):"—");

text("mini-mode-"+symbol,
s.mode||"CONNECTING");

el("mini-"+symbol).parentElement.title=
s.title||name;

}

}

function timer(end){

if(!end)return "—:—";

const seconds=Math.max(
0,
Math.ceil(
(end*1000-Date.now()-serverOffset)/1000
)
);

return String(Math.floor(seconds/60))
.padStart(2,"0")
+":"
+String(seconds%60).padStart(2,"0");

}

function countdown(){

text("poly-timer",
timer(currentStates.POLY?.end));

text("kalshi-timer",
timer(currentStates.BTC?.end));

for(const [symbol] of names){

text("mini-timer-"+symbol,
timer(currentStates[symbol]?.end));

if(!fresh(currentStates[symbol])){

text("mini-"+symbol,"—");
text("mini-score-"+symbol,"—");

}

}

for(const [prefix,key] of [
["poly","POLY"],
["kalshi","BTC"]
]){

if(!fresh(currentStates[key])){

text(prefix+"-direction","—");
text(prefix+"-score","—");
text(prefix+"-lock","UPDATING MARKET");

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

serverOffset=
data.server_time*1000-Date.now();

currentStates=data.states||{};

const live=Object.values(currentStates)
.some(s=>fresh(s)&&s.live);

text("connection",
live ? "● LIVE DATA" : "● CONNECTING");

el("connection").className=
live ? "up":"yellow";

text("clock",data.ny+" ET");

renderPanel(
"poly",
currentStates.POLY||{},
data.poly_stats
);

renderMarkets(currentStates);

renderPanel(
"kalshi",
currentStates.BTC||{},
data.kalshi_stats
);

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

    return render_template_string(HTML)


@app.route("/api/state")
def state_api():

    with STATE_LOCK:

        states = dict(STATES)

    response = jsonify({
        "states": states,
        "poly_stats": statistics("POLYMARKET"),
        "kalshi_stats": statistics("KALSHI"),
        "server_time": int(time.time()),
        "ny": datetime.now(NY).strftime("%I:%M:%S %p")
    })

    response.headers["Cache-Control"] = (
        "no-store, no-cache, must-revalidate"
    )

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
                "updated": value.get("updated"),
                "live": value.get("live"),
                "ticker": value.get("ticker"),
                "official": value.get("official")
            }
            for key, value in STATES.items()
        }

    return jsonify({
        "status": "ok",
        "service": "DUAL-MARKET-PRO-V1",
        "workers_started": STARTED,
        "database": os.path.exists(DB),
        "markets": markets
    })


if __name__ == "__main__":

    start_workers()

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT",10000)),
        use_reloader=False,
        threaded=True
    )
