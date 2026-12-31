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

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"
KRAKEN = "https://api.kraken.com/0/public"

NY = ZoneInfo("America/New_York")

DATA_DIR = os.getenv("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)

DB = os.path.join(DATA_DIR, "polymarket_v21.db")

LOCAL = threading.local()
START_LOCK = threading.Lock()
WORKERS_STARTED = False

# ==========================================
# BASE DE DATOS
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
            slug TEXT PRIMARY KEY,
            direction TEXT,
            score INTEGER,
            btc_entry REAL,
            market_entry REAL,
            created_at INTEGER,
            result TEXT DEFAULT 'PENDING',
            btc_close REAL,
            resolved_at INTEGER
        )
        """)

        con.execute("""
        CREATE INDEX IF NOT EXISTS idx_signals_time
        ON signals(created_at)
        """)

        con.execute("""
        CREATE TABLE IF NOT EXISTS radar_state (
            id INTEGER PRIMARY KEY,
            payload TEXT,
            updated INTEGER
        )
        """)


init_db()


def save_state(state):

    payload = json.dumps(
        state,
        allow_nan=False
    )

    with db() as con:

        con.execute("""
        INSERT INTO radar_state (
            id, payload, updated
        )
        VALUES (1, ?, ?)
        ON CONFLICT(id) DO UPDATE SET
            payload=excluded.payload,
            updated=excluded.updated
        """, (
            payload,
            int(time.time())
        ))


def load_state():

    with db() as con:

        row = con.execute("""
        SELECT payload
        FROM radar_state
        WHERE id=1
        """).fetchone()

    if not row:
        return {}

    return json.loads(row["payload"])


# ==========================================
# CONEXIONES API
# ==========================================

def api(url, params=None):

    if not hasattr(LOCAL, "session"):

        LOCAL.session = requests.Session()

        LOCAL.session.headers.update({
            "User-Agent": "BTC5M-TripleRadar/3.2",
            "Accept": "application/json"
        })

    try:

        response = LOCAL.session.get(
            url,
            params=params,
            timeout=(4, 7)
        )

        response.raise_for_status()

        return response.json()

    except Exception as e:

        print(
            "API ERROR:",
            url,
            str(e),
            flush=True
        )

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


def number(value):

    try:

        result = float(value)

        return result if math.isfinite(result) else None

    except Exception:

        return None


# ==========================================
# BITCOIN
# ==========================================

def btc_price():

    data = api(
        f"{KRAKEN}/Ticker",
        {"pair": "XBTUSD"}
    )

    try:

        value = number(
            next(iter(data["result"].values()))["c"][0]
        )

        return value if value and value > 0 else None

    except Exception:

        return None


def candles():

    data = api(
        f"{KRAKEN}/OHLC",
        {
            "pair": "XBTUSD",
            "interval": 1
        }
    )

    try:

        key = next(
            k for k in data["result"]
            if k != "last"
        )

        result = []

        for x in data["result"][key][:-1][-60:]:

            row = {
                "time": int(x[0]),
                "open": number(x[1]),
                "high": number(x[2]),
                "low": number(x[3]),
                "close": number(x[4]),
                "volume": number(x[6])
            }

            if any(v is None for v in row.values()):
                continue

            if row["close"] <= 0:
                continue

            result.append(row)

        return result

    except Exception:

        return []


# ==========================================
# POLYMARKET
# ==========================================

def current_slug():

    start = int(time.time()) // 300 * 300

    return f"btc-updown-5m-{start}"


def get_market(slug):

    market = api(
        f"{GAMMA}/markets/slug/{slug}"
    )

    if isinstance(market, dict):
        return market

    return None


def tokens(market):

    if not market:
        return {}

    outcomes = parse(market.get("outcomes"))
    ids = parse(market.get("clobTokenIds"))

    return {
        str(name).strip().lower(): str(token)
        for name, token in zip(outcomes, ids)
    }


def midpoint(token):

    if not token:
        return None

    data = api(
        f"{CLOB}/midpoint",
        {"token_id": token}
    )

    try:

        value = number(data["mid"])

        if value is not None and 0 <= value <= 1:
            return value

    except Exception:

        pass

    return None


def market_prices(market):

    if not market:
        return None, None, "SIN DATOS"

    t = tokens(market)

    with ThreadPoolExecutor(max_workers=2) as pool:

        a = pool.submit(midpoint, t.get("up"))
        b = pool.submit(midpoint, t.get("down"))

        up = a.result()
        down = b.result()

    if up is not None and down is not None:

        return up, down, "CLOB MIDPOINT"

    # Respaldo: precios publicados por Gamma.

    outcomes = parse(market.get("outcomes"))
    prices = parse(market.get("outcomePrices"))

    values = {
        str(name).strip().lower(): number(price)
        for name, price in zip(outcomes, prices)
    }

    up = values.get("up")
    down = values.get("down")

    if (
        up is not None
        and down is not None
        and 0 <= up <= 1
        and 0 <= down <= 1
    ):

        return up, down, "GAMMA REFERENCIA"

    return None, None, "SIN DATOS"


# ==========================================
# INDICADORES
# ==========================================

def ema(values, period):

    if len(values) < period:
        return None

    k = 2 / (period + 1)

    result = sum(values[:period]) / period

    for value in values[period:]:

        result = value * k + result * (1-k)

    return result


def rsi(values, period=14):

    if len(values) <= period:
        return 50

    changes = [
        values[i] - values[i-1]
        for i in range(1, len(values))
    ]

    gains = [max(x, 0) for x in changes]
    losses = [max(-x, 0) for x in changes]

    gain = sum(gains[-period:]) / period
    loss = sum(losses[-period:]) / period

    if gain == 0 and loss == 0:
        return 50

    if loss == 0:
        return 100

    return 100 - 100 / (1 + gain/loss)


def rsi_status(value):

    if value >= 70:
        return "SOBRECOMPRA"

    if value >= 60:
        return "ALCISTA FUERTE"

    if value >= 50:
        return "ALCISTA MODERADO"

    if value >= 40:
        return "BAJISTA MODERADO"

    if value >= 30:
        return "BAJISTA FUERTE"

    return "SOBREVENTA"


def intensity(value):

    strength = abs(value - 50)

    if strength < 5:
        return "DÉBIL"

    if strength < 15:
        return "MODERADA"

    if strength < 25:
        return "FUERTE"

    return "MUY FUERTE"


def trend(value):

    if value >= 55:
        return "ALCISTA"

    if value <= 45:
        return "BAJISTA"

    return "EQUILIBRADO"


# ==========================================
# RADAR 1
# ==========================================

def technical_radar(data):

    values = [x["close"] for x in data]

    if len(values) < 25:
        return None

    fast = ema(values, 5)
    slow = ema(values, 13)
    long = ema(values, 21)

    rv = rsi(values)

    momentum = (
        (values[-1] - values[-4])
        / values[-4] * 100
    )

    gap = (fast - slow) / slow * 100

    long_gap = (slow - long) / long * 100

    weighted = (
        math.tanh(gap / 0.10) * 0.35
        + math.tanh((rv-50)/18) * 0.25
        + math.tanh(momentum/0.18) * 0.25
        + math.tanh(long_gap/0.15) * 0.15
    )

    up = round(
        clamp(50 + weighted*45, 5, 95),
        1
    )

    votes = [

        "SUBE" if fast > slow else
        "BAJA" if fast < slow else "NEUTRAL",

        "SUBE" if rv > 50 else
        "BAJA" if rv < 50 else "NEUTRAL",

        "SUBE" if momentum > 0 else
        "BAJA" if momentum < 0 else "NEUTRAL"
    ]

    return {

        "up": up,
        "down": round(100-up, 1),
        "trend": trend(up),
        "intensity": intensity(up),
        "rsi": round(rv, 1),
        "rsi_status": rsi_status(rv),
        "momentum": round(momentum, 3),

        "ema": (
            "ALCISTA" if fast > slow else
            "BAJISTA" if fast < slow else "NEUTRAL"
        ),

        "votes": votes
    }


# ==========================================
# RADAR 2
# ==========================================

def pressure_radar(data):

    if len(data) < 25:
        return None

    buy = 0
    sell = 0

    for row in data[-8:]:

        spread = row["high"] - row["low"]

        position = (
            clamp(
                (row["close"]-row["low"])/spread,
                0,
                1
            )
            if spread > 0 else 0.5
        )

        buy += row["volume"] * position
        sell += row["volume"] * (1-position)

    total = buy + sell

    if total <= 0:
        return None

    up = round(buy/total*100, 1)

    values = [x["close"] for x in data]

    last_change = (
        (values[-1]-values[-2])
        / values[-2]*100
    )

    previous_change = (
        (values[-2]-values[-3])
        / values[-3]*100
    )

    acceleration = round(
        clamp(
            (last_change-previous_change)*500,
            -100,
            100
        ),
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

    volume_status = (
        "SIN DATOS" if relative is None else
        "ALTO" if relative >= 1.5 else
        "BAJO" if relative < 0.7 else "NORMAL"
    )

    rv = rsi(values)

    reversal = (
        "POSIBLE"
        if (
            rv >= 70 and acceleration < -20
            or rv <= 30 and acceleration > 20
        )
        else "NO DETECTADA"
    )

    exhaustion = (
        "POSIBLE"
        if (
            abs(up-50) > 20
            and relative is not None
            and relative < 0.7
        )
        else "NO DETECTADO"
    )

    return {

        "up": up,
        "down": round(100-up, 1),
        "trend": trend(up),
        "intensity": intensity(up),
        "acceleration": acceleration,
        "volume": relative,
        "volume_status": volume_status,
        "reversal": reversal,
        "exhaustion": exhaustion
    }


# ==========================================
# RADAR 3
# ==========================================

def polymarket_radar(up, down, source):

    if up is None or down is None:
        return None

    if up + down <= 0:
        return None

    normalized = round(
        up/(up+down)*100,
        1
    )

    return {

        "up": normalized,
        "down": round(100-normalized, 1),
        "raw_up": round(up*100, 1),
        "raw_down": round(down*100, 1),
        "trend": trend(normalized),
        "intensity": intensity(normalized),
        "source": source
    }


# ==========================================
# ANÁLISIS COMBINADO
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

    weight = sum(w for _, w in parts)

    up = round(
        sum(v*w for v, w in parts)/weight,
        1
    )

    direction = "SUBE" if up >= 50 else "BAJA"

    return {

        "direction": direction,
        "up": up,
        "down": round(100-up, 1),
        "score": round(max(up, 100-up), 1),
        "radars": len(parts)
    }


# ==========================================
# SEÑAL FIJA
# ==========================================

def save_signal(slug, direction, score, btc, price):

    with db() as con:

        con.execute("""
        INSERT OR IGNORE INTO signals (
            slug,
            direction,
            score,
            btc_entry,
            market_entry,
            created_at,
            result
        )
        VALUES (?, ?, ?, ?, ?, ?, 'PENDING')
        """, (
            slug,
            direction,
            round(score),
            btc,
            price,
            int(time.time())
        ))


def get_signal(slug):

    with db() as con:

        row = con.execute("""
        SELECT *
        FROM signals
        WHERE slug=?
        """, (slug,)).fetchone()

    return dict(row) if row else None


# ==========================================
# RESULTADOS OFICIALES
# ==========================================

def settle_market(slug):

    market = get_market(slug)

    if not market:
        return False

    if market.get("closed") is not True:
        return False

    resolution = market.get("umaResolutionStatus")

    if resolution and str(resolution).lower() != "resolved":
        return False

    outcomes = parse(market.get("outcomes"))
    prices = parse(market.get("outcomePrices"))

    if len(outcomes) != 2 or len(prices) != 2:
        return False

    prices = [number(x) for x in prices]

    if any(x is None for x in prices):
        return False

    if sorted(prices) != [0.0, 1.0]:
        return False

    actual = str(
        outcomes[prices.index(1.0)]
    ).strip().upper()

    if actual not in ("UP", "DOWN"):
        return False

    actual = "SUBE" if actual == "UP" else "BAJA"

    with db() as con:

        row = con.execute("""
        SELECT direction
        FROM signals
        WHERE slug=?
        AND result='PENDING'
        """, (slug,)).fetchone()

        if not row:
            return False

        result = (
            "WIN"
            if row["direction"] == actual
            else "LOSS"
        )

        con.execute("""
        UPDATE signals
        SET result=?, resolved_at=?
        WHERE slug=?
        AND result='PENDING'
        """, (
            result,
            int(time.time()),
            slug
        ))

    print(
        "RESULTADO:",
        slug,
        result,
        flush=True
    )

    return True


def settlement_worker():

    retry = {}

    while True:

        try:

            now = int(time.time())

            with db() as con:

                rows = con.execute("""
                SELECT slug
                FROM signals
                WHERE result='PENDING'
                ORDER BY created_at ASC
                """).fetchall()

            active = {row["slug"] for row in rows}

            retry = {
                k: v for k, v in retry.items()
                if k in active
            }

            due = []

            for row in rows:

                slug = row["slug"]

                try:

                    end = int(slug.split("-")[-1])+300

                except Exception:

                    continue

                if now < end:
                    continue

                if now < retry.get(slug, 0):
                    continue

                due.append(slug)

            for slug in due[:10]:

                if not settle_market(slug):

                    retry[slug] = int(time.time())+30

        except Exception:

            traceback.print_exc()

        time.sleep(15)


# ==========================================
# ESTADÍSTICAS
# ==========================================

def statistics():

    cutoff = int(time.time())-86400

    with db() as con:

        rows = con.execute("""
        SELECT result, COUNT(*) AS n
        FROM signals
        WHERE created_at >= ?
        GROUP BY result
        """, (cutoff,)).fetchall()

        counts = {
            x["result"]: x["n"]
            for x in rows
        }

        recent = con.execute("""
        SELECT slug, direction, score,
               result, created_at
        FROM signals
        ORDER BY created_at DESC
        LIMIT 10
        """).fetchall()

    wins = counts.get("WIN", 0)
    losses = counts.get("LOSS", 0)
    pending = counts.get("PENDING", 0)

    total = wins + losses

    accuracy = (
        round(wins/total*100, 1)
        if total else None
    )

    history = []

    for row in recent:

        item = dict(row)

        try:

            stamp = int(item["slug"].split("-")[-1])

        except Exception:

            stamp = item["created_at"]

        item["hour"] = datetime.fromtimestamp(
            stamp,
            NY
        ).strftime("%I:%M %p")

        history.append(item)

    return {

        "wins": wins,
        "losses": losses,
        "pending": pending,
        "total": total,
        "accuracy": accuracy,
        "recent": history
    }


# ==========================================
# ACTUALIZACIÓN CORREGIDA
# ==========================================

def update_state():

    slug = current_slug()

    with ThreadPoolExecutor(max_workers=3) as pool:

        btc_task = pool.submit(btc_price)
        candle_task = pool.submit(candles)
        market_task = pool.submit(get_market, slug)

        btc = btc_task.result()
        data = candle_task.result()
        market = market_task.result()

    up_price, down_price, source = market_prices(market)

    technical = technical_radar(data)
    pressure = pressure_radar(data)

    poly = polymarket_radar(
        up_price,
        down_price,
        source
    )

    analysis = analyze(
        technical,
        pressure,
        poly
    )

    if slug != current_slug():
        return

    complete = bool(
        btc is not None
        and technical
        and pressure
        and poly
        and market
        and market.get("closed") is not True
    )

    if complete and analysis:

        save_signal(
            slug,
            analysis["direction"],
            analysis["score"],
            btc,
            up_price
            if analysis["direction"] == "SUBE"
            else down_price
        )

    locked = get_signal(slug)

    direction = (
        locked["direction"]
        if locked else
        analysis["direction"]
        if analysis else None
    )

    initial_score = (
        locked["score"]
        if locked else None
    )

    confirmations = (
        technical["votes"].count(direction)
        if technical and direction else None
    )

    live_score = None

    if analysis and direction:

        live_score = (
            analysis["up"]
            if direction == "SUBE"
            else analysis["down"]
        )

    missing = []

    if btc is None:
        missing.append("PRECIO BTC")

    if not technical:
        missing.append("RADAR TÉCNICO")

    if not pressure:
        missing.append("RADAR PRESIÓN")

    if not poly:
        missing.append("POLYMARKET")

    if not market:
        missing.append("MERCADO")

    state = {

        "slug": slug,
        "btc": btc,
        "direction": direction,
        "initial_score": initial_score,
        "live_score": live_score,
        "locked": bool(locked),
        "technical": technical,
        "pressure": pressure,
        "poly": poly,
        "analysis": analysis,
        "confirmations": confirmations,
        "candles": data[-30:],
        "end": int(slug.split("-")[-1])+300,
        "updated": int(time.time()),
        "live": complete,
        "missing": missing,
        "source": source
    }

    save_state(state)

    print(
        "RADARES ACTUALIZADOS:",
        slug,
        "BTC:", btc,
        "SEÑAL:", direction,
        "FALTANTES:", missing,
        flush=True
    )


def signal_worker():

    while True:

        started = time.monotonic()

        try:

            update_state()

        except Exception:

            traceback.print_exc()

        elapsed = time.monotonic()-started

        time.sleep(max(1, 5-elapsed))


def start_workers():

    global WORKERS_STARTED

    with START_LOCK:

        if WORKERS_STARTED:
            return

        threading.Thread(
            target=signal_worker,
            daemon=True,
            name="radar-worker"
        ).start()

        threading.Thread(
            target=settlement_worker,
            daemon=True,
            name="settlement-worker"
        ).start()

        WORKERS_STARTED = True

        print(
            "TRIPLE RADAR V3.2 INICIADO",
            flush=True
        )


# ==========================================
# DISEÑO TRIPLE RADAR PRO
# ==========================================

HTML = """
<!DOCTYPE html>
<html lang="es">

<head>

<meta charset="UTF-8">

<meta name="viewport"
content="width=device-width,initial-scale=1">

<title>BTC 5M TRIPLE RADAR PRO</title>

<style>

:root{
--green:#22ff9a;
--red:#ff416d;
--purple:#a85cff;
--yellow:#ffcf65;
--muted:#a8a2c4;
}

*{box-sizing:border-box}

body{
margin:0;
color:white;
font-family:Arial,sans-serif;
background:radial-gradient(
ellipse at top,#241044,#05030d 65%
);
}

.wrap{
width:min(950px,calc(100% - 16px));
margin:auto;
padding:12px 0 25px;
}

.card{
background:linear-gradient(145deg,#130c29,#090714);
border:1px solid #8b4ae0;
border-radius:15px;
padding:15px;
margin-bottom:12px;
box-shadow:0 0 15px #8b4ae025;
}

.head{
display:flex;
justify-content:space-between;
align-items:center;
gap:8px;
}

.brand{
font-size:23px;
font-weight:950;
}

.small{
font-size:11px;
color:var(--muted);
}

.label{
font-size:13px;
font-weight:900;
letter-spacing:.7px;
margin-bottom:13px;
}

.up{color:var(--green)}
.down{color:var(--red)}
.yellow{color:var(--yellow)}
.purple{color:var(--purple)}

.center{text-align:center}

.hero,.grid2,.grid3,.grid4{
display:grid;
gap:9px;
}

.hero,.grid2{
grid-template-columns:1fr 1fr;
}

.grid3{
grid-template-columns:repeat(3,1fr);
}

.grid4{
grid-template-columns:repeat(4,1fr);
}

.direction{
font-size:44px;
font-weight:950;
text-shadow:0 0 20px currentColor;
}

.prob{
font-size:38px;
font-weight:950;
}

.metric{
background:#090716;
border:1px solid #49316d;
border-radius:11px;
padding:12px;
min-width:0;
}

.value{
font-size:23px;
font-weight:950;
margin-top:7px;
overflow-wrap:anywhere;
}

.alert{
border:1px solid #6742a0;
background:#0a0918;
padding:12px;
border-radius:11px;
margin-top:10px;
font-size:13px;
line-height:1.5;
}

.kbar{
height:12px;
display:flex;
overflow:hidden;
border-radius:20px;
background:#322741;
margin:13px 0;
}

.kg{
background:linear-gradient(90deg,#008b64,#22ff9a);
transition:width .7s;
}

.kr{
background:linear-gradient(90deg,#9c2448,#ff416d);
transition:width .7s;
}

.split{
display:flex;
justify-content:space-between;
gap:8px;
}

.percent{
font-size:30px;
font-weight:950;
margin-top:8px;
}

.radar{
width:220px;
height:220px;
margin:18px auto;
position:relative;
overflow:hidden;
border-radius:50%;
border:1px solid #7c59c5;
background:radial-gradient(
circle,#11152a,#070c19 70%
);
box-shadow:0 0 35px #7042db35,
inset 0 0 25px #7344c322;
}

.radar-grid{
position:absolute;
inset:0;
border-radius:50%;
background:repeating-radial-gradient(
circle,
transparent 0px,
transparent 25px,
#7666ba44 26px,
transparent 27px
);
}

.radar-grid:before{
content:"";
position:absolute;
left:50%;
top:0;
width:1px;
height:100%;
background:#8170c94d;
}

.radar-grid:after{
content:"";
position:absolute;
top:50%;
left:0;
height:1px;
width:100%;
background:#8170c94d;
}

.sweep{
position:absolute;
inset:0;
border-radius:50%;
background:conic-gradient(
transparent 0deg,
transparent 290deg,
#9569ff05 300deg,
#9569ff55 355deg,
#b993ff99 360deg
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
top:24%;
left:65%;
background:var(--red);
color:var(--red);
}

.dot2{
top:70%;
left:30%;
background:var(--green);
color:var(--green);
}

.dot3{
top:77%;
left:55%;
background:var(--red);
color:var(--red);
}

.dot4{
top:30%;
left:19%;
background:var(--purple);
color:var(--purple);
}

@keyframes pulse{
from{opacity:.35}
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
box-shadow:0 0 15px #7a48c344;
}

.radar-number{
font-size:29px;
font-weight:950;
}

.radar-status{
font-size:10px;
margin-top:6px;
color:var(--muted);
}

.radar-title{
font-size:16px;
font-weight:950;
text-align:center;
}

.radar-sub{
font-size:10px;
text-align:center;
color:var(--muted);
margin-top:5px;
}

.radar-card{
background:radial-gradient(
ellipse at center,#16142d,#090714 75%
);
}

.radar-metrics{
display:grid;
grid-template-columns:1fr 1fr;
gap:8px;
}

.radar-metrics .value{
font-size:17px;
}

.stat{text-align:center}

.stat .value{font-size:30px}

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
font-size:10px;
line-height:1.8;
text-align:center;
color:var(--muted);
}

@media(max-width:600px){

.brand{font-size:19px}
.direction{font-size:35px}
.prob{font-size:32px}
.value{font-size:18px}
.metric{padding:10px}

.grid4{
grid-template-columns:1fr 1fr;
}

.radar{
width:205px;
height:205px;
}

}

@media(prefers-reduced-motion:reduce){
.sweep,.dot{animation:none}
}

</style>

</head>

<body>

<div class="wrap">

<div class="card head">

<div>

<div class="brand">
<span class="yellow">₿</span>
BTC • 5 MIN PRO
</div>

<div class="small purple">
POLYMARKET • V3.2 TRIPLE RADAR
</div>

</div>

<div class="center">

<b id="status" class="yellow">
CONECTANDO
</b>

<div id="clock" class="small">—</div>

</div>

</div>

<div class="card">

<div class="label">
SEÑAL PRINCIPAL • 5 MINUTOS
</div>

<div class="hero">

<div>

<div id="direction" class="direction">—</div>
<div id="lock" class="small">—</div>

</div>

<div class="center">

<div class="small">PUNTUACIÓN INICIAL</div>
<div id="score" class="prob">—</div>

</div>

</div>

<div class="grid3" style="margin-top:15px">

<div class="metric">

<div class="small">BTC ACTUAL</div>
<div id="btc" class="value">—</div>

</div>

<div class="metric">

<div class="small">CIERRE</div>
<div id="timer" class="value purple">—:—</div>

</div>

<div class="metric">

<div class="small">CONFIRMACIONES</div>
<div id="conf" class="value">—</div>

</div>

</div>

<div id="message" class="alert">
Conectando con los datos...
</div>

<div id="diagnostic" class="small"
style="margin-top:10px"></div>

</div>

<div class="card">

<div class="label">GRÁFICA BTC/USD</div>

<svg id="chart" class="chart"
viewBox="0 0 400 190"></svg>

<div class="small">
Kraken • Velas cerradas de 1 minuto
</div>

</div>

<div id="radars"></div>

<div class="card">

<div class="label">ANÁLISIS COMBINADO</div>

<div class="grid2">

<div class="metric center">

<div class="small">SUBE</div>
<div id="combined-up" class="value up">—</div>

</div>

<div class="metric center">

<div class="small">BAJA</div>
<div id="combined-down" class="value down">—</div>

</div>

</div>

<div class="kbar">

<div id="combined-g" class="kg"></div>
<div id="combined-r" class="kr"></div>

</div>

<div class="small">
Puntuación experimental, no probabilidad
calibrada de acierto.
</div>

</div>

<div class="card">

<div class="label">
RESULTADOS • ÚLTIMAS 24 HORAS
</div>

<div class="grid4">

<div class="metric stat">

<div class="small up">✓ ACERTADAS</div>
<div id="wins" class="value up">0</div>

</div>

<div class="metric stat">

<div class="small down">✕ FALLIDAS</div>
<div id="losses" class="value down">0</div>

</div>

<div class="metric stat">

<div class="small yellow">◷ PENDIENTES</div>
<div id="pending" class="value yellow">0</div>

</div>

<div class="metric stat">

<div class="small purple">◎ EFECTIVIDAD</div>
<div id="accuracy" class="value purple">—</div>

</div>

</div>

<div class="small" style="margin-top:12px">

Total verificadas:
<b id="total">0</b>

</div>

</div>

<div class="card">

<div class="label">
HISTORIAL • ÚLTIMAS 10 SEÑALES
</div>

<table>

<thead>

<tr>

<th>HORA NY</th>
<th>SEÑAL</th>
<th>PUNTOS</th>
<th>RESULTADO</th>

</tr>

</thead>

<tbody id="history"></tbody>

</table>

</div>

<div class="footer">

POLYMARKET BTC 5M PRO V3.2

<br>

TRIPLE RADAR • SOLO SEÑALES

<br>

SIN COMPRAS AUTOMÁTICAS

<br>

Los puntos luminosos son decorativos.

<br>

Las estimaciones no garantizan resultados.

</div>

</div>

<script>

const el = id => document.getElementById(id);

function metric(id,label,extra=''){

return `
<div class="metric">
<div class="small">${label}</div>
<div id="${id}" class="value">—</div>
${extra}
</div>`;

}

function makeRadar(
prefix,title,subtitle,left,right,metrics,note=''
){

return `
<div class="card radar-card">

<div class="radar-title">${title}</div>
<div class="radar-sub">${subtitle}</div>

<div class="radar">

<div class="radar-grid"></div>
<div class="sweep"></div>

<i class="dot dot1"></i>
<i class="dot dot2"></i>
<i class="dot dot3"></i>
<i class="dot dot4"></i>

<div class="radar-core">

<div id="${prefix}-main" class="radar-number">—</div>
<div id="${prefix}-trend" class="radar-status">—</div>

</div>

</div>

<div class="split">

<div class="center">

<div class="small">${left}</div>
<div id="${prefix}-up" class="percent up">—</div>

</div>

<div class="center">

<div class="small">${right}</div>
<div id="${prefix}-down" class="percent down">—</div>

</div>

</div>

<div class="kbar">

<div id="${prefix}-g" class="kg"></div>
<div id="${prefix}-r" class="kr"></div>

</div>

<div class="radar-metrics">

${metric(prefix+'-direction','TENDENCIA')}
${metric(prefix+'-intensity','INTENSIDAD')}
${metrics}

</div>

<div class="small" style="margin-top:12px">
${note}
</div>

</div>`;

}

el('radars').innerHTML =

makeRadar(

't',

'📡 RADAR 1 • FUERZA TÉCNICA',

'EMA • RSI • MOMENTUM',

'ALCISTA','BAJISTA',

metric('ema','EMA 5 / EMA 13')+
metric('rsi','RSI 14',
'<div id="rsi-status" class="small">—</div>')+
metric('mom','MOMENTUM')+
metric('technical-conf','FUERZA TÉCNICA')

)+

makeRadar(

'p',

'📡 RADAR 2 • PRESIÓN DEL MERCADO',

'VOLUMEN • ACELERACIÓN • REVERSIÓN',

'COMPRADORA EST.','VENDEDORA EST.',

metric('acceleration','ACELERACIÓN')+
metric('volume','VOLUMEN RELATIVO',
'<div id="volume-status" class="small">—</div>')+
metric('reversal','POSIBLE REVERSIÓN')+
metric('exhaustion','POSIBLE AGOTAMIENTO'),

'Presión estimada mediante precio y volumen. No mide órdenes reales.'

)+

makeRadar(

'm',

'📡 RADAR 3 • POLYMARKET',

'PRECIOS DE LOS CONTRATOS • BTC 5M',

'UP','DOWN',

metric('raw-up','PRECIO UP')+
metric('raw-down','PRECIO DOWN')+
metric('agreement','COINCIDENCIA')+
metric('difference','DIFERENCIA TÉCNICA'),

'<span id="market-source">—</span>'

);

let marketEnd = 0;
let serverOffset = 0;
let updating = false;

function text(id,value){

const node = el(id);

if(!node)return;

node.textContent =
value===null || value===undefined
? '—' : value;

}

function pct(value){

return value===null || value===undefined
? '—'
: Number(value).toFixed(1)+'%';

}

function color(id,value){

el(id).style.color =

value==='ALCISTA' || value==='SUBE'
? '#22ff9a'

: value==='BAJISTA' || value==='BAJA'
? '#ff416d'

: '#ffcf65';

}

function radar(prefix,data){

const up = data ? data.up : null;
const down = data ? data.down : null;

text(prefix+'-up',pct(up));
text(prefix+'-down',pct(down));

text(
prefix+'-main',
data ? pct(Math.max(up,down)) : '—'
);

text(
prefix+'-trend',
data ? data.trend : 'SIN DATOS'
);

text(
prefix+'-direction',
data ? data.trend : 'SIN DATOS'
);

text(
prefix+'-intensity',
data ? data.intensity : '—'
);

color(prefix+'-main',data?.trend);
color(prefix+'-direction',data?.trend);

el(prefix+'-g').style.width = (up??0)+'%';
el(prefix+'-r').style.width = (down??0)+'%';

}

function chart(rows){

const svg = el('chart');

if(!rows || !rows.length){

svg.innerHTML =
'<text x="20" y="90" fill="#aaa">Sin datos</text>';

return;

}

const high = Math.max(...rows.map(x=>x.high));
const low = Math.min(...rows.map(x=>x.low));

const spread = Math.max(high-low,.01);

const y = p => 10+(high-p)/spread*145;

const step = 330/rows.length;

let html = '';

for(let i=0;i<5;i++){

const yy = 10+i*36.25;
const price = high-i*spread/4;

html += `
<line x1="0" y1="${yy}"
x2="330" y2="${yy}"
stroke="#302743" stroke-width=".6"/>

<text x="335" y="${yy+4}"
font-size="8" fill="#aaa">
${price.toFixed(0)}
</text>`;

}

rows.forEach((r,i)=>{

const x = i*step+step/2;

const c = r.close>=r.open
? '#22ff9a' : '#ff416d';

html += `
<line x1="${x}"
y1="${y(r.high)}"
x2="${x}"
y2="${y(r.low)}"
stroke="${c}"/>

<rect
x="${x-step*.3}"
y="${Math.min(y(r.open),y(r.close))}"
width="${step*.6}"
height="${Math.max(1,Math.abs(y(r.open)-y(r.close)))}"
fill="${c}"
rx="1"/>`;

if(i%10===0){

const hour = new Date(r.time*1000)
.toLocaleTimeString('en-US',{

hour:'numeric',
minute:'2-digit',
timeZone:'America/New_York'

});

html += `
<text x="${x}" y="180"
font-size="8" fill="#aaa">
${hour}
</text>`;

}

});

svg.innerHTML = html;

}

function history(rows){

const tbody = el('history');

tbody.replaceChildren();

for(const row of rows || []){

const tr = document.createElement('tr');

const result =

row.result==='WIN' ? 'ACERTADA' :

row.result==='LOSS' ? 'FALLIDA' :

'PENDIENTE';

const values = [
row.hour,
row.direction,
row.score,
result
];

values.forEach((value,index)=>{

const td = document.createElement('td');

td.textContent = value;

if(index===1){

td.className =
row.direction==='SUBE' ? 'up':'down';

}

if(index===3){

td.className =

row.result==='WIN' ? 'up' :

row.result==='LOSS' ? 'down' :

'yellow';

}

tr.appendChild(td);

});

tbody.appendChild(tr);

}

}

async function update(){

if(updating)return;

updating=true;

try{

const response = await fetch(
'/api/state',
{cache:'no-store'}
);

if(!response.ok)throw Error('API');

const s = await response.json();

serverOffset =
s.server_time*1000-Date.now();

marketEnd = s.end || 0;

const fresh =

s.updated &&
s.server_time-s.updated<45 &&
s.server_time<marketEnd;

const live = fresh && s.live;

text(

'status',

live ? '● EN VIVO' :

fresh ? '● DATOS PARCIALES' :

'● ACTUALIZANDO'

);

el('status').className =
live ? 'up':'yellow';

text('clock',s.ny);

const direction = fresh ? s.direction : null;

text(

'direction',

direction
? (direction==='SUBE'?'▲ ':'▼ ')+direction
: '—'

);

color('direction',direction);
color('score',direction);

text(
'score',
fresh ? pct(s.initial_score) : '—'
);

text(

'lock',

fresh && s.locked
? '🔒 SEÑAL BLOQUEADA'
: 'ESTIMACIÓN NO REGISTRADA'

);

text(

'btc',

fresh && s.btc!=null

? '$'+Number(s.btc).toLocaleString(
'en-US',
{
minimumFractionDigits:2,
maximumFractionDigits:2
})

: '—'

);

const conf =

fresh && s.confirmations!=null

? s.confirmations+'/3'

: '—';

text('conf',conf);
text('technical-conf',conf);

let message = 'Obteniendo datos del mercado.';

if(fresh && s.analysis && direction){

message =

(s.locked
? 'Apoyo actual a la señal fija: '
: 'Estimación provisional: ')

+pct(s.live_score)+'. ';

message +=

s.analysis.direction===direction

? 'Radar alineado.'

: 'Radar contrario a la señal fija.';

}

text('message',message);

text(

'diagnostic',

s.missing?.length

? 'Fuentes pendientes: '+s.missing.join(' • ')

: fresh

? 'Datos actualizados'

: 'Esperando actualización del servidor'

);

const t = fresh ? s.technical : null;
const p = fresh ? s.pressure : null;
const m = fresh ? s.poly : null;

radar('t',t);
radar('p',p);
radar('m',m);

text('ema',t?.ema);
color('ema',t?.ema);

text('rsi',t?.rsi);
text('rsi-status',t?.rsi_status);
text('mom',pct(t?.momentum));

text('acceleration',p?.acceleration);

text(

'volume',

p?.volume!=null ? p.volume+'x':'—'

);

text('volume-status',p?.volume_status);
text('reversal',p?.reversal);
text('exhaustion',p?.exhaustion);

text('raw-up',pct(m?.raw_up));
text('raw-down',pct(m?.raw_down));

text('market-source',m?.source);

text(

'agreement',

m && direction

? ((m.up>=50?'SUBE':'BAJA')===direction
? 'ALINEADO':'CONTRARIO')

: '—'

);

text(

'difference',

m && t

? Math.abs(m.up-t.up).toFixed(1)+' pp'

: '—'

);

const a = fresh ? s.analysis : null;

text('combined-up',pct(a?.up));
text('combined-down',pct(a?.down));

el('combined-g').style.width =
(a?.up??0)+'%';

el('combined-r').style.width =
(a?.down??0)+'%';

text('wins',s.wins);
text('losses',s.losses);
text('pending',s.pending);
text('total',s.total);
text('accuracy',pct(s.accuracy));

chart(fresh ? s.candles : []);
history(s.recent);

}catch(e){

text('status','● SIN CONEXIÓN');

el('status').className='yellow';

console.error(e);

}finally{

updating=false;

}

}

function countdown(){

if(!marketEnd)return;

const seconds = Math.max(

0,

Math.ceil(

(marketEnd*1000-Date.now()-serverOffset)/1000

)

);

text(

'timer',

String(Math.floor(seconds/60)).padStart(2,'0')

+':'+

String(seconds%60).padStart(2,'0')

);

if(seconds===0){

text('status','● NUEVO INTERVALO');

el('status').className='yellow';

text('direction','—');
text('score','—');
text('lock','ACTUALIZANDO INTERVALO');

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
# RUTAS CORREGIDAS
# ==========================================

@app.before_request
def initialize_workers():

    start_workers()


@app.route("/")
def home():

    return render_template_string(HTML)


@app.route("/api/state")
def state_api():

    state = load_state()

    slug = current_slug()

    if state.get("slug") != slug:

        state = {

            "slug": slug,
            "end": int(slug.split("-")[-1])+300,
            "updated": 0,
            "live": False,
            "missing": ["ACTUALIZACIÓN DEL MERCADO"]
        }

    state.update(statistics())

    state["server_time"] = int(time.time())

    state["ny"] = datetime.now(NY).strftime(
        "%I:%M:%S %p"
    )

    response = jsonify(state)

    response.headers["Cache-Control"] = (
        "no-store, no-cache, must-revalidate"
    )

    return response


@app.route("/health")
def health():

    state = load_state()

    return jsonify({

        "status": "ok",
        "service": "BTC5M-TRIPLE-RADAR-V32",
        "database": os.path.exists(DB),
        "workers_started": WORKERS_STARTED,
        "last_update": state.get("updated",0),
        "slug": state.get("slug"),
        "missing": state.get("missing",[]),
        "live": state.get("live",False)
    })


if __name__ == "__main__":

    start_workers()

    app.run(

        host="0.0.0.0",
        port=int(os.getenv("PORT",10000)),
        use_reloader=False,
        threaded=True

    )
