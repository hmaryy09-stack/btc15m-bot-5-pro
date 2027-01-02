from flask import Flask, render_template_string, jsonify
import requests
import os
import time
import math
import sqlite3
import threading
import re

from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor

app = Flask(__name__)

KALSHI = "https://external-api.kalshi.com/trade-api/v2"
KRAKEN = "https://api.kraken.com/0/public"
COINBASE = "https://api.exchange.coinbase.com/products"

NY = ZoneInfo("America/New_York")

DATA_DIR = os.getenv("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)

DB = os.path.join(DATA_DIR, "bot4_pro_v2.db")

LOCK = threading.Lock()
START_LOCK = threading.Lock()
CATALOG_LOCK = threading.Lock()

LOCAL = threading.local()

STATES = {}
CATALOG = []
CATALOG_TIME = 0
STARTED = False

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

ALIASES = {
    "BTC": ["BITCOIN", "BTC"],
    "ETH": ["ETHEREUM", "ETH"],
    "GOLD": ["GOLD", "XAU"],
    "SOL": ["SOLANA", "SOL"],
    "XRP": ["XRP"],
    "DOGE": ["DOGECOIN", "DOGE"],
    "ZEC": ["ZCASH", "ZEC"],
    "BNB": ["BNB"],
    "SILVER": ["SILVER", "XAG"],
    "OIL": ["WTI", "CRUDE OIL"]
}

COMMODITIES = ("GOLD", "SILVER", "OIL")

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
            ticker TEXT PRIMARY KEY,
            asset TEXT,
            direction TEXT,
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
        CREATE INDEX IF NOT EXISTS idx_signals
        ON signals(asset, created, result)
        """)


init_db()


def get_signal(ticker):

    with db() as con:

        row = con.execute("""
        SELECT * FROM signals WHERE ticker=?
        """, (ticker,)).fetchone()

    return dict(row) if row else None


def save_signal(
    ticker, asset, direction,
    score, entry, target, start, end
):

    now = int(time.time())

    if not start <= now < end:
        return None

    if direction not in ("UP", "DOWN"):
        return None

    with db() as con:

        con.execute("""
        INSERT OR IGNORE INTO signals (
            ticker, asset, direction,
            score, entry, target,
            start, end, created, result
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')
        """, (
            ticker, asset, direction,
            score, entry, target,
            start, end, now
        ))

    return get_signal(ticker)


# ==========================================
# API
# ==========================================

def api(url, params=None):

    if not hasattr(LOCAL, "session"):

        LOCAL.session = requests.Session()

        LOCAL.session.headers.update({
            "User-Agent": "Bot4Pro/2.0",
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

    except Exception as e:

        print("API ERROR:", url, str(e), flush=True)

        return None


def number(value):

    try:

        value = float(value)

        return value if math.isfinite(value) else None

    except Exception:

        return None


def clamp(value, low, high):

    return max(low, min(high, value))


def timestamp(value):

    try:

        if isinstance(value, (int, float)):
            return int(value)

        return int(
            datetime.fromisoformat(
                str(value).replace("Z", "+00:00")
            ).timestamp()
        )

    except Exception:

        return 0


# ==========================================
# CRYPTO DATA
# ==========================================

def valid_candles(rows):

    if len(rows) < 25:
        return False

    now = int(time.time())

    if now - rows[-1]["time"] > 180:
        return False

    for row in rows:

        if row["time"] + 60 > now:
            return False

        if not all(
            math.isfinite(v)
            for v in row.values()
        ):
            return False

        if min(
            row["open"],
            row["high"],
            row["low"],
            row["close"]
        ) <= 0:
            return False

        if row["volume"] < 0:
            return False

    return True


def crypto_data(asset):

    pair = "XBTUSD" if asset == "BTC" else asset+"USD"

    with ThreadPoolExecutor(max_workers=2) as pool:

        a = pool.submit(
            api,
            f"{KRAKEN}/OHLC",
            {"pair": pair, "interval": 1}
        )

        b = pool.submit(
            api,
            f"{KRAKEN}/Ticker",
            {"pair": pair}
        )

        raw = a.result()
        ticker = b.result()

    try:

        key = next(
            k for k in raw["result"]
            if k != "last"
        )

        rows = []

        for x in raw["result"][key][:-1][-80:]:

            rows.append({
                "time": int(x[0]),
                "open": float(x[1]),
                "high": float(x[2]),
                "low": float(x[3]),
                "close": float(x[4]),
                "volume": float(x[6])
            })

        price = number(
            next(iter(ticker["result"].values()))["c"][0]
        )

        if valid_candles(rows) and price and price > 0:

            return price, rows, "KRAKEN"

    except Exception:

        pass

    # COINBASE BACKUP

    with ThreadPoolExecutor(max_workers=2) as pool:

        a = pool.submit(
            api,
            f"{COINBASE}/{asset}-USD/candles",
            {"granularity": 60}
        )

        b = pool.submit(
            api,
            f"{COINBASE}/{asset}-USD/ticker"
        )

        raw = a.result()
        ticker = b.result()

    rows = []

    if isinstance(raw, list):

        for x in raw:

            try:

                if int(x[0])+60 > time.time():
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
    rows = rows[-80:]

    price = number((ticker or {}).get("price"))

    if valid_candles(rows) and price and price > 0:

        return price, rows, "COINBASE"

    return None, [], "UNAVAILABLE"


# ==========================================
# KALSHI SERIES
# ==========================================

def series_catalog():

    global CATALOG, CATALOG_TIME

    with CATALOG_LOCK:

        if time.time()-CATALOG_TIME < 600:
            return CATALOG

        data = api(f"{KALSHI}/series")

        if isinstance(data, dict):

            CATALOG = data.get("series", [])
            CATALOG_TIME = time.time()

        return CATALOG


def discover_series(asset):

    override = os.getenv(
        f"KALSHI_{asset}_SERIES"
    )

    if override:

        return [override.strip().upper()]

    if asset == "BTC":

        return ["KXBTC15M"]

    candidates = []

    for row in series_catalog():

        ticker = str(row.get("ticker", "")).upper()
        title = str(row.get("title", "")).upper()
        frequency = str(row.get("frequency", "")).upper()

        text = ticker+" "+title+" "+frequency

        compact = re.sub(r"[^A-Z0-9]", "", text)

        if "15MIN" not in compact and "15M" not in compact:
            continue

        for alias in ALIASES[asset]:

            ticker_match = ticker == "KX"+alias+"15M"

            title_match = re.search(
                r"\b"+re.escape(alias)+r"\b",
                title
            )

            if ticker_match or title_match:

                candidates.append(ticker)
                break

    return list(dict.fromkeys(candidates))


def contract_supported(market):

    # Accept only clearly identified above-price
    # contracts. Avoid assuming YES means UP
    # for unrelated contract types.

    strike_type = str(
        market.get("strike_type", "")
    ).lower()

    target = number(market.get("floor_strike"))

    if strike_type in (
        "greater",
        "greater_or_equal"
    ) and target is not None:

        return True

    return False


def market_list(asset):

    items = []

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

        for market in data.get("markets", []):

            if contract_supported(market):

                items.append(market)

    return items


def current_and_next(asset):

    now = int(time.time())

    active = []
    upcoming = []

    for market in market_list(asset):

        opened = timestamp(market.get("open_time"))
        end = timestamp(market.get("close_time"))

        if not opened or not end:
            continue

        start = max(opened, end-900)

        if start <= now < end:

            active.append((end, market))

        elif start > now:

            upcoming.append((start, market))

    active.sort(key=lambda x: x[0])
    upcoming.sort(key=lambda x: x[0])

    return (
        active[0][1] if active else None,
        upcoming[0][1] if upcoming else None
    )


def quote_field(market, field):

    value = number(
        market.get(field+"_dollars")
    )

    if value is not None:

        return value if 0 <= value <= 1 else None

    value = number(market.get(field))

    if value is not None and 0 <= value <= 100:

        return value/100

    return None


def market_quote(market):

    bid = quote_field(market, "yes_bid")
    ask = quote_field(market, "yes_ask")

    if (
        bid is not None
        and ask is not None
        and 0 <= bid <= ask <= 1
        and ask > 0
    ):

        return (bid+ask)/2, "MIDPOINT"

    last = quote_field(market, "last_price")

    return last, "LAST PRICE"


# ==========================================
# TECHNICAL INDICATORS
# ==========================================

def ema(values, period):

    result = sum(values[:period])/period

    k = 2/(period+1)

    for value in values[period:]:

        result = value*k + result*(1-k)

    return result


def rsi(values, period=14):

    changes = [
        b-a for a,b in zip(values[:-1], values[1:])
    ][-period:]

    gain = sum(max(x,0) for x in changes)/period
    loss = sum(max(-x,0) for x in changes)/period

    if gain == 0 and loss == 0:
        return 50

    if loss == 0:
        return 100

    return 100-100/(1+gain/loss)


def indicators(rows):

    if not valid_candles(rows):
        return None

    values = [x["close"] for x in rows]

    fast = ema(values, 5)
    slow = ema(values, 13)

    rv = rsi(values)

    momentum = (
        values[-1]/values[-6]-1
    )*100

    gap = (fast-slow)/slow*100

    technical = (
        math.tanh(gap/.10)*.40
        + math.tanh((rv-50)/18)*.30
        + math.tanh(momentum/.20)*.30
    )

    up = clamp(50+technical*45,5,95)

    return {
        "up": round(up,1),
        "down": round(100-up,1),
        "ema": (
            "BULLISH" if fast > slow
            else "BEARISH" if fast < slow
            else "NEUTRAL"
        ),
        "rsi": round(rv,1),
        "momentum": round(momentum,3)
    }


# ==========================================
# MODEL
# ==========================================

def model(price, target, quote, technical):

    if price is None or target is None or target <= 0:
        return None

    distance = (price-target)/target

    strike_score = (
        50+math.tanh(distance*300)*42
    )

    parts = [(strike_score,.55)]

    if technical:

        parts.append((technical["up"],.25))

    if quote is not None:

        parts.append((quote*100,.20))

    weight = sum(w for _,w in parts)

    up = sum(v*w for v,w in parts)/weight

    up = clamp(up,8,92)

    direction = (
        "UP" if up > 50
        else "DOWN" if up < 50
        else None
    )

    return {
        "direction": direction,
        "up": round(up,1),
        "down": round(100-up,1),
        "score": round(max(up,100-up),1)
    }


# ==========================================
# DOJI AND CANDLES
# ==========================================

def candle_type(row):

    spread = row["high"]-row["low"]

    body = abs(row["close"]-row["open"])

    if spread <= 0 or body/spread <= .10:
        return "DOJI"

    return (
        "BULLISH"
        if row["close"] > row["open"]
        else "BEARISH"
    )


def candle_summary(rows):

    if len(rows) < 10:
        return None

    types = [
        candle_type(row)
        for row in rows[-10:]
    ]

    last = rows[-1]

    spread = last["high"]-last["low"]

    name = "NO DOJI"

    if candle_type(last) == "DOJI":

        name = "CLASSIC DOJI"

        if spread > 0:

            upper = (
                last["high"]
                - max(last["open"],last["close"])
            )/spread

            lower = (
                min(last["open"],last["close"])
                - last["low"]
            )/spread

            if lower >= .65:

                name = "DRAGONFLY DOJI"

            elif upper >= .65:

                name = "GRAVESTONE DOJI"

    return {
        "bullish": types.count("BULLISH"),
        "bearish": types.count("BEARISH"),
        "doji": types.count("DOJI"),
        "name": name
    }


# ==========================================
# MARKET STATE
# ==========================================

def publish(asset, state):

    state["updated"] = int(time.time())

    with LOCK:

        STATES[asset] = state


def update_market(asset, name):

    market, next_market = current_and_next(asset)

    if not market:

        publish(asset, {
            "name": name,
            "status": "MARKET UNAVAILABLE",
            "direction": None,
            "live": False,
            "end": 0
        })

        return

    ticker = market["ticker"]

    end = timestamp(market.get("close_time"))

    start = max(
        timestamp(market.get("open_time")),
        end-900
    )

    target = number(market.get("floor_strike"))

    quote, quote_source = market_quote(market)

    price = None
    rows = []
    technical = None
    source = "KALSHI"

    if asset in COMMODITIES:

        analysis = None

        if quote is not None:

            up = quote*100

            analysis = {
                "direction": (
                    "UP" if up > 50
                    else "DOWN" if up < 50
                    else None
                ),
                "up": round(up,1),
                "down": round(100-up,1),
                "score": round(max(up,100-up),1)
            }

    else:

        price, rows, source = crypto_data(asset)

        technical = indicators(rows)

        analysis = model(
            price,
            target,
            quote,
            technical
        )

    if int(time.time()) >= end:
        return

    locked = get_signal(ticker)

    complete = bool(
        analysis
        and analysis["direction"]
        and quote is not None
        and (
            asset in COMMODITIES
            or (
                price is not None
                and technical is not None
            )
        )
    )

    if not locked and complete:

        locked = save_signal(
            ticker,
            asset,
            analysis["direction"],
            analysis["score"],
            price,
            target,
            start,
            end
        )

    direction = locked["direction"] if locked else None

    support = None

    if analysis and direction:

        support = (
            analysis["up"]
            if direction == "UP"
            else analysis["down"]
        )

    market_direction = None

    if quote is not None:

        market_direction = (
            "UP" if quote > .5
            else "DOWN" if quote < .5
            else "NEUTRAL"
        )

    divergence = bool(
        direction
        and market_direction in ("UP","DOWN")
        and direction != market_direction
    )

    confirmations = None

    if (
        direction
        and price is not None
        and target is not None
        and target > 0
    ):

        a = (
            price >= target
            if direction == "UP"
            else price < target
        )

        b = market_direction == direction

        c = abs(price-target)/target >= .0005

        confirmations = int(a)+int(b)+int(c)

    quality = "UNAVAILABLE"

    if confirmations is not None:

        quality = (
            "DIVERGENCE" if divergence
            else "STRONG" if confirmations == 3
            else "MODERATE" if confirmations == 2
            else "WEAK"
        )

    remaining = max(0,end-int(time.time()))

    projected = None
    rate = None
    required = None

    if (
        price is not None
        and target is not None
        and target > 0
        and len(rows) >= 6
    ):

        rate = (
            rows[-1]["close"]/rows[-6]["close"]-1
        )*100

        projected = price*(
            1+(rate/100)*(remaining/300)
        )

        required = (target-price)/price*100

    preview = None

    if next_market and price is not None:

        next_target = number(
            next_market.get("floor_strike")
        )

        next_quote,_ = market_quote(next_market)

        preview = model(
            price,
            next_target,
            next_quote,
            technical
        )

    publish(asset, {

        "name": name,
        "ticker": ticker,
        "title": market.get("title",name),

        "start": start,
        "end": end,

        "price": price,
        "target": target,

        "direction": direction,

        "score": (
            locked["score"] if locked else None
        ),

        "support": support,
        "locked": bool(locked),

        "market_up": (
            round(quote*100,1)
            if quote is not None else None
        ),

        "market_down": (
            round((1-quote)*100,1)
            if quote is not None else None
        ),

        "market_direction": market_direction,

        "quote_source": quote_source,

        "divergence": divergence,
        "confirmations": confirmations,
        "quality": quality,

        "projected": projected,
        "rate": rate,
        "required": required,

        "technical": technical,
        "analysis": analysis,

        "candles": rows[-35:],
        "candle_summary": candle_summary(rows),

        "preview": preview,
        "source": source,

        "live": complete,

        "status": (
            "MARKET SENTIMENT"
            if complete and asset in COMMODITIES
            else "LIVE CONTRACT"
            if complete
            else "UPDATING DATA"
        )

    })


# ==========================================
# OFFICIAL SETTLEMENT
# ==========================================

def settle(ticker):

    data = api(
        f"{KALSHI}/markets/{ticker}"
    )

    if not isinstance(data,dict):
        return None

    market = data.get("market",{})

    if not contract_supported(market):
        return None

    if market.get("status") not in (
        "settled","finalized"
    ):

        return None

    result = str(
        market.get("result","")
    ).lower()

    if result == "yes":
        return "UP"

    if result == "no":
        return "DOWN"

    return None


def settle_row(row):

    winner = settle(row["ticker"])

    if winner is None:
        return

    result = (
        "WIN"
        if winner == row["direction"]
        else "LOSS"
    )

    with db() as con:

        con.execute("""
        UPDATE signals
        SET result=?, resolved=?
        WHERE ticker=? AND result='PENDING'
        """,(
            result,
            int(time.time()),
            row["ticker"]
        ))


def settlement_worker():

    cursor = 0

    while True:

        try:

            with db() as con:

                rows = con.execute("""
                SELECT * FROM signals
                WHERE result='PENDING'
                AND end<=?
                ORDER BY end ASC
                """,(
                    int(time.time()),
                )).fetchall()

            if rows:

                cursor = cursor % len(rows)

                ordered = rows[cursor:]+rows[:cursor]

                batch = ordered[:20]

                with ThreadPoolExecutor(
                    max_workers=5
                ) as pool:

                    list(pool.map(
                        settle_row,
                        [dict(x) for x in batch]
                    ))

                cursor += len(batch)

        except Exception as e:

            print("SETTLEMENT:",e,flush=True)

        time.sleep(20)


# ==========================================
# STATISTICS
# ==========================================

def stats(asset="BTC"):

    cutoff = int(time.time())-86400

    with db() as con:

        rows = con.execute("""
        SELECT result,COUNT(*) AS n
        FROM signals
        WHERE asset=? AND created>=?
        GROUP BY result
        """,(asset,cutoff)).fetchall()

        recent = con.execute("""
        SELECT * FROM signals
        WHERE asset=?
        ORDER BY created DESC
        LIMIT 10
        """,(asset,)).fetchall()

    counts = {
        row["result"]:row["n"]
        for row in rows
    }

    wins = counts.get("WIN",0)
    losses = counts.get("LOSS",0)
    pending = counts.get("PENDING",0)

    total = wins+losses

    history = []

    for row in recent:

        item = dict(row)

        item["hour"] = datetime.fromtimestamp(
            item["created"],NY
        ).strftime("%I:%M %p")

        history.append(item)

    return {
        "wins": wins,
        "losses": losses,
        "pending": pending,
        "total": total,
        "accuracy": (
            round(wins/total*100,1)
            if total else None
        ),
        "history": history
    }


# ==========================================
# BACKGROUND WORKERS
# ==========================================

def worker(asset,name):

    interval = 5 if asset == "BTC" else 15

    while True:

        started = time.monotonic()

        try:

            update_market(asset,name)

        except Exception as e:

            print(asset,str(e),flush=True)

        elapsed = time.monotonic()-started

        time.sleep(max(1,interval-elapsed))


def start_workers():

    global STARTED

    with START_LOCK:

        if STARTED:
            return

        STARTED = True

        for asset,name,icon in MARKETS:

            threading.Thread(
                target=worker,
                args=(asset,name),
                daemon=True
            ).start()

        threading.Thread(
            target=settlement_worker,
            daemon=True
        ).start()

        print("BOT 4 PRO V2.0 STARTED",flush=True)


# ==========================================
# NEON DASHBOARD
# ==========================================

HTML = r"""
<!DOCTYPE html>
<html lang="en">

<head>

<meta charset="UTF-8">

<meta name="viewport"
content="width=device-width,initial-scale=1">

<title>BOT 4 PRO V2.0</title>

<style>

:root{
--g:#22ff9a;
--r:#ff3f78;
--p:#9d5cff;
--b:#36cfff;
--y:#ffd65a;
--muted:#a8a1c5;
}

*{box-sizing:border-box}

body{
margin:0;
color:#f8f7ff;
font-family:Arial,sans-serif;
background:radial-gradient(
circle at top,#24104d,#05030d 65%
);
background-attachment:fixed;
}

.wrap{
width:min(850px,calc(100% - 14px));
margin:auto;
padding:12px 0 25px;
}

.card{
background:linear-gradient(
145deg,#100a26,#080615
);
border:1px solid #543092;
border-radius:17px;
padding:14px;
margin-bottom:10px;
box-shadow:0 0 20px #6d2cff22;
min-width:0;
}

.header{
display:flex;
justify-content:space-between;
align-items:center;
gap:10px;
}

.brand{
font-size:24px;
font-weight:950;
}

.small{
font-size:11px;
color:var(--muted);
line-height:1.6;
}

.label{
font-size:12px;
font-weight:900;
color:#c9b5ef;
letter-spacing:.7px;
margin-bottom:12px;
}

.up{color:var(--g)}
.down{color:var(--r)}
.purple{color:var(--p)}
.yellow{color:var(--y)}

.center{text-align:center}

.grid2,.grid3,.grid4{
display:grid;
gap:8px;
}

.grid2{
grid-template-columns:repeat(2,minmax(0,1fr));
}

.grid3{
grid-template-columns:repeat(3,minmax(0,1fr));
}

.grid4{
grid-template-columns:repeat(4,minmax(0,1fr));
}

.market-grid{
display:grid;
grid-template-columns:repeat(3,minmax(0,1fr));
gap:8px;
margin-bottom:12px;
}

.market{
text-align:center;
background:linear-gradient(
145deg,#1a1032,#0a0718
);
border:1px solid #7545b5;
border-radius:15px;
padding:14px 4px;
min-height:165px;
box-shadow:0 0 14px #9855df22;
}

.icon{
font-size:34px;
margin-bottom:9px;
}

.market-name{
font-size:12px;
font-weight:900;
color:#d5b5ff;
}

.market-signal{
font-size:23px;
font-weight:950;
margin:12px 0 6px;
text-shadow:0 0 15px currentColor;
}

.market-score{
font-size:17px;
font-weight:900;
}

.signal{
display:flex;
justify-content:space-between;
align-items:center;
gap:8px;
}

.direction{
font-size:48px;
font-weight:950;
text-shadow:0 0 18px currentColor;
}

.score{
font-size:43px;
font-weight:950;
}

.metric{
background:#090718;
border:1px solid #392660;
border-radius:12px;
padding:11px;
min-width:0;
}

.value{
font-size:21px;
font-weight:950;
margin-top:6px;
overflow-wrap:anywhere;
}

.bars{
display:grid;
grid-template-columns:repeat(3,1fr);
gap:6px;
margin:12px 0;
}

.confirm-bar{
height:8px;
border-radius:9px;
background:#29233c;
}

.on{
background:linear-gradient(
90deg,var(--g),var(--b)
);
box-shadow:0 0 12px #22ff9a66;
}

.alert{
border:1px solid #238c71;
background:#0b1820;
border-radius:12px;
padding:12px;
font-size:12px;
line-height:1.6;
margin-top:10px;
}

.alert.bad{
background:#210a18;
border-color:#a52d55;
}

.bar{
display:flex;
height:12px;
overflow:hidden;
border-radius:15px;
background:#30233f;
margin:12px 0;
}

.greenbar{
background:var(--g);
transition:width .5s;
}

.redbar{
background:var(--r);
transition:width .5s;
}

.split{
display:flex;
justify-content:space-between;
font-weight:900;
}

.radar{
position:relative;
width:215px;
height:215px;
border-radius:50%;
overflow:hidden;
margin:18px auto;
border:1px solid #9266ed;
background:radial-gradient(
circle,#18243b,#070b18
);
box-shadow:0 0 30px #9855df55;
}

.radar-grid{
position:absolute;
inset:0;
border-radius:50%;
background:repeating-radial-gradient(
circle,
transparent 0,
transparent 24px,
#8e70c855 25px,
transparent 26px
);
}

.sweep{
position:absolute;
inset:0;
background:conic-gradient(
transparent 0deg,
transparent 280deg,
#9d5cff11 290deg,
#9d5cff77 355deg,
#d0aaff99 360deg
);
animation:scan 4s linear infinite;
}

@keyframes scan{
to{transform:rotate(360deg)}
}

.core{
position:absolute;
inset:25%;
border-radius:50%;
border:1px solid #a98bea;
background:#0c1023;
display:flex;
flex-direction:column;
justify-content:center;
align-items:center;
}

.core-number{
font-size:29px;
font-weight:950;
}

.dot{
position:absolute;
width:8px;
height:8px;
border-radius:50%;
background:currentColor;
box-shadow:0 0 12px currentColor;
}

.d1{top:23%;left:65%;color:var(--r)}
.d2{top:70%;left:25%;color:var(--g)}
.d3{top:75%;left:60%;color:var(--p)}

.chart{
width:100%;
height:auto;
background:#070611;
border-radius:10px;
}

table{
width:100%;
border-collapse:collapse;
font-size:11px;
}

th,td{
padding:11px 4px;
border-bottom:1px solid #392660;
text-align:left;
}

th{
font-size:10px;
color:var(--muted);
}

.footer{
text-align:center;
font-size:10px;
line-height:1.8;
color:var(--muted);
padding:15px;
}

@media(max-width:550px){

.brand{font-size:20px}

.direction,.score{font-size:35px}

.market-name{font-size:10px}

.market-signal{font-size:21px}

.value{font-size:17px}

.grid4{
grid-template-columns:1fr 1fr;
}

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
<span class="yellow">₿</span>
BOT 4 PRO
</div>

<div class="small purple">
V2.0 • KALSHI • 15 MIN
</div>

<div class="small">
10 MARKETS • SIGNALS ONLY
</div>

</div>

<div class="center">

<b id="connection" class="yellow">
CONNECTING
</b>

<div id="clock" class="small">—</div>

</div>

</div>

<!-- MARKETS FIRST -->

<div class="card center">

<div class="brand purple">
MULTI MARKET SIGNALS
</div>

<div class="small">
KALSHI • 15 MINUTES
</div>

</div>

<div id="markets" class="market-grid"></div>

<!-- MAIN BITCOIN SIGNAL -->

<div class="card">

<div class="label">
₿ BITCOIN • CURRENT SIGNAL
</div>

<div class="signal">

<div>

<div id="direction"
class="direction yellow">—</div>

<div id="locked" class="small">
CONNECTING
</div>

</div>

<div class="center">

<div class="small">LIVE SUPPORT</div>

<div id="support"
class="score purple">—</div>

</div>

</div>

<div class="grid2" style="margin-top:14px">

<div class="metric">
<div class="small">BTC LIVE PRICE</div>
<div id="price" class="value">—</div>
</div>

<div class="metric">
<div class="small">INITIAL SCORE</div>
<div id="initial" class="value purple">—</div>
</div>

<div class="metric">
<div class="small">KALSHI TARGET</div>
<div id="target" class="value">—</div>
</div>

<div class="metric">
<div class="small">TIME REMAINING</div>
<div id="timer" class="value yellow">—</div>
</div>

</div>

<div class="metric" style="margin-top:10px">

<div class="small">
PROGRESSIVE CONFIRMATIONS
<b id="confirmations">—</b>
</div>

<div class="bars">

<i id="bar1" class="confirm-bar"></i>
<i id="bar2" class="confirm-bar"></i>
<i id="bar3" class="confirm-bar"></i>

</div>

<div id="quality" class="small">—</div>

</div>

<div id="alert" class="alert">
Connecting to Kalshi...
</div>

</div>

<!-- CLOSING GUIDE -->

<div class="card">

<div class="label">CLOSING GUIDE</div>

<div class="grid3">

<div class="metric">

<div class="small">PROJECTED CLOSE</div>

<div id="projected" class="value">—</div>

</div>

<div class="metric">

<div class="small">5M MOMENTUM</div>

<div id="rate" class="value">—</div>

</div>

<div class="metric">

<div class="small">MOVE TO TARGET</div>

<div id="required" class="value">—</div>

</div>

</div>

<div class="small" style="margin-top:9px">
Linear projection, not a guaranteed closing price.
</div>

</div>

<!-- LIVE MARKET -->

<div class="card">

<div class="label">KALSHI LIVE MARKET</div>

<div class="split">

<span id="market-up" class="up">UP —</span>

<span id="market-down" class="down">DOWN —</span>

</div>

<div class="bar">

<div id="green" class="greenbar"></div>

<div id="red" class="redbar"></div>

</div>

<div class="small">

Market direction:

<b id="market-direction">—</b>

</div>

<div id="quote-source" class="small">—</div>

</div>

<!-- EARLY RADAR -->

<div class="card">

<div class="label center">
📡 EARLY SIGNAL RADAR
</div>

<div class="radar">

<div class="radar-grid"></div>

<div class="sweep"></div>

<i class="dot d1"></i>
<i class="dot d2"></i>
<i class="dot d3"></i>

<div class="core">

<div id="radar-score"
class="core-number">—</div>

<div id="radar-direction"
class="small">—</div>

</div>

</div>

<div class="grid2">

<div class="metric">

<div class="small">LOCKED SIGNAL</div>

<div id="radar-signal" class="value">—</div>

</div>

<div class="metric">

<div class="small">KALSHI DIRECTION</div>

<div id="radar-market" class="value">—</div>

</div>

<div class="metric">

<div class="small">DIVERGENCE</div>

<div id="divergence" class="value">—</div>

</div>

<div class="metric">

<div class="small">SIGNAL QUALITY</div>

<div id="radar-quality" class="value">—</div>

</div>

</div>

</div>

<!-- TECHNICAL RADAR -->

<div class="card">

<div class="label center">
📡 TECHNICAL RADAR
</div>

<div class="radar">

<div class="radar-grid"></div>
<div class="sweep"></div>

<i class="dot d1"></i>
<i class="dot d2"></i>
<i class="dot d3"></i>

<div class="core">

<div id="technical-score"
class="core-number">—</div>

<div id="technical-direction"
class="small">—</div>

</div>

</div>

<div class="grid3">

<div class="metric">

<div class="small">EMA 5 / 13</div>

<div id="ema" class="value">—</div>

</div>

<div class="metric">

<div class="small">RSI 14</div>

<div id="rsi" class="value">—</div>

</div>

<div class="metric">

<div class="small">MOMENTUM</div>

<div id="momentum" class="value">—</div>

</div>

</div>

</div>

<!-- BITCOIN CHART -->

<div class="card">

<div class="label">
BITCOIN • LIVE CANDLESTICK CHART
</div>

<svg id="chart"
class="chart"
viewBox="0 0 400 190"></svg>

<div id="source" class="small">—</div>

</div>

<!-- LAST 10 CANDLES -->

<div class="card">

<div class="label">LAST 10 CLOSED CANDLES</div>

<div class="grid3">

<div class="metric center up">

<div class="small">BULLISH</div>

<div id="bullish" class="value">—</div>

</div>

<div class="metric center down">

<div class="small">BEARISH</div>

<div id="bearish" class="value">—</div>

</div>

<div class="metric center yellow">

<div class="small">DOJI</div>

<div id="dojis" class="value">—</div>

</div>

</div>

</div>

<div class="card center">

<div class="label">SMART DOJI DETECTOR</div>

<div class="yellow"
style="font-size:65px;line-height:1.3">✛</div>

<div id="doji-name"
class="value yellow">—</div>

<div class="small">
Based on the last closed one-minute candle.
</div>

</div>

<!-- NEXT CANDLE -->

<div class="card">

<div class="label">NEXT INTERVAL PREVIEW</div>

<div class="grid2">

<div class="metric">

<div class="small">PREVIEW DIRECTION</div>

<div id="preview-direction"
class="value">—</div>

</div>

<div class="metric">

<div class="small">PREVIEW SCORE</div>

<div id="preview-score"
class="value purple">—</div>

</div>

</div>

<div class="small" style="margin-top:10px">
Available only when the next contract has a valid target.
</div>

</div>

<!-- BTC RESULTS -->

<div class="card">

<div class="label">
BITCOIN RESULTS • LAST 24 HOURS
</div>

<div class="grid4">

<div class="metric center up">

<div class="small">✓ WINS</div>

<div id="wins" class="value">0</div>

</div>

<div class="metric center down">

<div class="small">✕ LOSSES</div>

<div id="losses" class="value">0</div>

</div>

<div class="metric center yellow">

<div class="small">PENDING</div>

<div id="pending" class="value">0</div>

</div>

<div class="metric center purple">

<div class="small">ACCURACY</div>

<div id="accuracy" class="value">—</div>

</div>

</div>

<div class="small" style="margin-top:10px">
Officially resolved signals:
<b id="total">0</b>
</div>

</div>

<!-- MARKET RESULTS -->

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

<tbody id="market-results"></tbody>

</table>

</div>

<!-- HISTORY -->

<div class="card">

<div class="label">
BITCOIN • LAST 10 SIGNALS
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

<tbody id="history"></tbody>

</table>

</div>

<div class="footer">

BOT 4 PRO V2.0 • KALSHI 15M

<br>

SIGNALS ONLY

<br>

Scores are experimental, not calibrated probabilities.

<br>

Commodity signals reflect market sentiment.

<br>

Radar dots and the Doji icon are decorative.

<br>

NEW YORK TIME

</div>

</div>

<script>

const el=id=>document.getElementById(id);

const markets={{ markets|tojson }};

let states={};
let offset=0;
let busy=false;

function text(id,value){

const node=el(id);

if(node){

node.textContent=value??"—";

}

}

function pct(value){

return value==null
?"—"
:Number(value).toFixed(1)+"%";

}

function money(value){

return value==null
?"—"
:"$"+Number(value).toLocaleString(
"en-US",
{
minimumFractionDigits:2,
maximumFractionDigits:2
}
);

}

function tone(value){

return value==="UP"||value==="BULLISH"
?"up"
:value==="DOWN"||value==="BEARISH"
?"down"
:"yellow";

}

function color(id,value){

const node=el(id);

if(node){

node.style.color=

tone(value)==="up"?"#22ff9a":

tone(value)==="down"?"#ff3f78":

"#ffd65a";

}

}

function directionText(value){

return value==="UP"?"▲ UP":

value==="DOWN"?"▼ DOWN":"—";

}

function fresh(s){

const now=(Date.now()+offset)/1000;

return !!(
s&&s.updated&&s.end
&&now-s.updated<60
&&now<s.end
);

}

function timer(end){

if(!end)return "—:—";

const seconds=Math.max(
0,
Math.ceil(end-(Date.now()+offset)/1000)
);

return String(Math.floor(seconds/60))
.padStart(2,"0")
+":"
+String(seconds%60).padStart(2,"0");

}

el("markets").innerHTML=markets.map(
([asset,name,icon])=>`

<div class="market">

<div class="icon">${icon}</div>

<div class="market-name">${name}</div>

<div class="small">${asset} • 15M</div>

<div id="signal-${asset}"
class="market-signal yellow">—</div>

<div id="score-${asset}"
class="market-score">—</div>

<div id="timer-${asset}"
class="small">—:—</div>

<div id="status-${asset}"
class="small">CONNECTING</div>

</div>

`).join("");

function renderMarkets(){

for(const [asset] of markets){

const s=states[asset]||{};

const active=fresh(s);

const d=active?s.direction:null;

text("signal-"+asset,directionText(d));

color("signal-"+asset,d);

text(
"score-"+asset,
active?pct(s.support):"—"
);

color("score-"+asset,d);

text(
"timer-"+asset,
active?timer(s.end):"—:—"
);

text(
"status-"+asset,
active&&s.locked
?(s.status==="MARKET SENTIMENT"
?"QUOTE SIGNAL"
:"🔒 LOCKED")
:(s.status||"CONNECTING")
);

}

}

function chart(rows){

const svg=el("chart");

if(!rows||!rows.length){

svg.innerHTML=
'<text x="20" y="90" fill="#aaa">No candle data</text>';

return;

}

const high=Math.max(...rows.map(x=>x.high));

const low=Math.min(...rows.map(x=>x.low));

const range=Math.max(high-low,.01);

const y=p=>10+(high-p)/range*145;

const step=330/rows.length;

let html="";

for(let i=0;i<5;i++){

const yy=10+i*36.25;

html+=`

<line x1="0" y1="${yy}"
x2="330" y2="${yy}"
stroke="#392660" stroke-width=".6"/>

<text x="335" y="${yy+4}"
font-size="8" fill="#aaa">

${(high-i*range/4).toFixed(0)}

</text>`;

}

rows.forEach((r,i)=>{

const x=i*step+step/2;

const spread=r.high-r.low;

const body=Math.abs(r.close-r.open);

const doji=spread<=0||body/spread<=.10;

const c=doji?"#ffd65a":

r.close>=r.open?"#22ff9a":"#ff3f78";

html+=`

<line x1="${x}" y1="${y(r.high)}"
x2="${x}" y2="${y(r.low)}"
stroke="${c}"/>

<rect x="${x-step*.3}"
y="${Math.min(y(r.open),y(r.close))}"
width="${step*.6}"
height="${Math.max(
1.5,
Math.abs(y(r.open)-y(r.close))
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

function renderBTC(){

const raw=states.BTC||{};

const s=fresh(raw)?raw:{};

const d=s.direction;

text("direction",directionText(d));

color("direction",d);

text("support",pct(s.support));

color("support",d);

text(
"locked",
s.locked?"🔒 SIGNAL LOCKED":"UPDATING MARKET"
);

text("price",money(s.price));

text("initial",pct(s.score));

text("target",money(s.target));

text("timer",timer(s.end));

text(
"confirmations",
s.confirmations==null
?"—"
:s.confirmations+"/3"
);

for(let i=1;i<=3;i++){

el("bar"+i).className=

"confirm-bar "+
(s.confirmations>=i?"on":"");

}

text("quality",s.quality);

const message=s.locked

?(s.divergence

?"⚠ MARKET DIVERGENCE — Locked signal remains unchanged."

:s.live

?"✓ SIGNAL ACTIVE — Live market analysis."

:"Locked signal • Partial data.")

:(raw.status||"Connecting to market...");

text("alert",message);

el("alert").className=

s.divergence?"alert bad":"alert";

text("projected",money(s.projected));

text("rate",pct(s.rate));

text("required",pct(s.required));

text("market-up","UP "+pct(s.market_up));

text("market-down","DOWN "+pct(s.market_down));

el("green").style.width=

(s.market_up??0)+"%";

el("red").style.width=

(s.market_down??0)+"%";

text("market-direction",s.market_direction);

color("market-direction",s.market_direction);

text("quote-source",s.quote_source);

text("radar-score",pct(s.support));

color("radar-score",d);

text("radar-direction",d);

text("radar-signal",d);

color("radar-signal",d);

text("radar-market",s.market_direction);

color("radar-market",s.market_direction);

text(
"divergence",
s.locked
?(s.divergence?"ACTIVE":"NONE")
:"—"
);

text("radar-quality",s.quality);

const t=s.technical;

const td=t

?(t.up>50?"UP":t.up<50?"DOWN":"NEUTRAL")

:null;

text(
"technical-score",
t?pct(Math.max(t.up,t.down)):"—"
);

color("technical-score",td);

text("technical-direction",td);

text("ema",t?.ema);

color("ema",t?.ema);

text("rsi",t?.rsi);

text("momentum",pct(t?.momentum));

text("source",
(s.source||"NO DATA")+" • CLOSED 1M CANDLES");

chart(s.candles);

const c=s.candle_summary;

text("bullish",c?.bullish);

text("bearish",c?.bearish);

text("dojis",c?.doji);

text("doji-name",c?.name);

text(
"preview-direction",
directionText(s.preview?.direction)
);

color(
"preview-direction",
s.preview?.direction
);

text(
"preview-score",
pct(s.preview?.score)
);

}

function addRow(tbody,values,classes={}){

const tr=document.createElement("tr");

values.forEach((value,index)=>{

const td=document.createElement("td");

td.textContent=value??"—";

td.className=classes[index]||"";

tr.appendChild(td);

});

tbody.appendChild(tr);

}

function renderStats(all){

const s=all?.BTC||{};

text("wins",s.wins??0);

text("losses",s.losses??0);

text("pending",s.pending??0);

text("accuracy",pct(s.accuracy));

text("total",s.total??0);

const history=el("history");

history.replaceChildren();

for(const row of s.history||[]){

addRow(

history,

[
row.hour,
row.direction,
pct(row.score),
row.result
],

{

1:tone(row.direction),

3:row.result==="WIN"?"up":

row.result==="LOSS"?"down":"yellow"

}

);

}

const tbody=el("market-results");

tbody.replaceChildren();

for(const [asset,name] of markets){

const item=all?.[asset]||{};

addRow(

tbody,

[
name,
item.wins??0,
item.losses??0,
item.pending??0,
pct(item.accuracy)
],

{1:"up",2:"down",3:"yellow",4:"purple"}

);

}

}

async function refresh(){

if(busy)return;

busy=true;

try{

const response=await fetch(
"/api/state",
{cache:"no-store"}
);

if(!response.ok)throw Error("API");

const data=await response.json();

states=data.states||{};

offset=data.server_time*1000-Date.now();

text("clock",data.ny+" ET");

const live=Object.values(states)
.some(s=>fresh(s)&&s.live);

text(
"connection",
live?"● LIVE":"● UPDATING"
);

el("connection").className=

live?"up":"yellow";

renderMarkets();

renderBTC();

renderStats(data.statistics);

}catch(e){

text("connection","● CONNECTION LOST");

el("connection").className="yellow";

}finally{

busy=false;

}

}

function tick(){

renderMarkets();

text(
"timer",
fresh(states.BTC)
?timer(states.BTC.end)
:"—:—"
);

if(!fresh(states.BTC)){

text("direction","—");

text("support","—");

text("locked","UPDATING MARKET");

}

}

refresh();

setInterval(refresh,5000);

setInterval(tick,1000);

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

    with LOCK:

        states = dict(STATES)

    response = jsonify({

        "states": states,

        "statistics": {

            asset:stats(asset)

            for asset,name,icon in MARKETS

        },

        "server_time": int(time.time()),

        "ny": datetime.now(NY).strftime(
            "%I:%M:%S %p"
        )

    })

    response.headers["Cache-Control"] = "no-store"

    return response


@app.route("/api/series")
def series_api():

    return jsonify({

        asset:discover_series(asset)

        for asset,name,icon in MARKETS

    })


@app.route("/health")
def health():

    with LOCK:

        states = dict(STATES)

    return jsonify({

        "status":"ok",

        "service":"BOT-4-PRO-V2",

        "workers_started":STARTED,

        "database":os.path.exists(DB),

        "markets":{

            key:{

                "status":value.get("status"),

                "updated":value.get("updated"),

                "live":value.get("live",False)

            }

            for key,value in states.items()

        }

    })


if __name__ == "__main__":

    start_workers()

    app.run(

        host="0.0.0.0",

        port=int(os.getenv("PORT",10000)),

        use_reloader=False,

        threaded=True

    )
