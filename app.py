from flask import Flask, render_template_string
import requests
import sqlite3
import json
import os
import time
import math
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

app = Flask(__name__)

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"

DATA_DIR = os.getenv("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)

DB = os.path.join(DATA_DIR, "polymarket_v21.db")

NY = ZoneInfo("America/New_York")

session = requests.Session()
session.headers.update({
    "User-Agent": "PolymarketBTC5M/3.0"
})

LOCK = threading.Lock()
STATE = {}
LAST_UPDATE = 0
LAST_SETTLE = 0


# ==========================================
# BASE DE DATOS
# ==========================================

def db():
    con = sqlite3.connect(DB, timeout=20)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db() as con:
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


init_db()


# ==========================================
# API
# ==========================================

def api(url, params=None):
    try:
        r = session.get(
            url,
            params=params,
            timeout=5
        )
        r.raise_for_status()
        return r.json()
    except Exception:
        return None


def btc_price():
    data = api(
        "https://api.kraken.com/0/public/Ticker",
        {"pair": "XBTUSD"}
    )

    try:
        return float(
            next(iter(data["result"].values()))["c"][0]
        )
    except Exception:
        return None


def candles():
    data = api(
        "https://api.kraken.com/0/public/OHLC",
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

        return [
            {
                "time": int(x[0]),
                "open": float(x[1]),
                "high": float(x[2]),
                "low": float(x[3]),
                "close": float(x[4]),
                "volume": float(x[6])
            }
            for x in data["result"][key][:-1][-60:]
        ]

    except Exception:
        return []


# ==========================================
# POLYMARKET
# ==========================================

def current_slug():
    start = (int(time.time()) // 300) * 300
    return f"btc-updown-5m-{start}"


def get_market(slug):
    return api(f"{GAMMA}/markets/slug/{slug}")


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


def tokens(m):
    if not m:
        return {}

    outcomes = parse(m.get("outcomes"))
    ids = parse(m.get("clobTokenIds"))

    return {
        str(name).lower(): str(token)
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
        value = float(data["mid"])

        return value if 0 <= value <= 1 else None

    except Exception:
        return None


def market_prices(m):
    t = tokens(m)

    return (
        midpoint(t.get("up")),
        midpoint(t.get("down"))
    )


# ==========================================
# INDICADORES TÉCNICOS
# ==========================================

def ema(values, period):
    if len(values) < period:
        return None

    k = 2 / (period + 1)
    result = sum(values[:period]) / period

    for value in values[period:]:
        result = value * k + result * (1 - k)

    return result


def rsi(values, period=14):
    if len(values) <= period:
        return 50

    changes = [
        values[i] - values[i - 1]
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

    return 100 - (100 / (1 + gain / loss))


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


# ==========================================
# RADAR DINÁMICO
# ==========================================

def analyze(data, up, down):

    values = [x["close"] for x in data]

    market_up = None

    if up is not None and down is not None:
        if up + down > 0:
            market_up = up / (up + down) * 100

    if len(values) < 20:

        radar_up = (
            market_up
            if market_up is not None
            else 50
        )

        return {
            "direction": (
                "SUBE" if radar_up >= 50 else "BAJA"
            ),
            "up": round(radar_up, 1),
            "down": round(100 - radar_up, 1),
            "rsi": 50,
            "momentum": 0,
            "ema": "SIN DATOS",
            "votes": [],
            "valid": False
        }

    fast = ema(values, 5)
    slow = ema(values, 13)
    rv = rsi(values)

    momentum = (
        (values[-1] - values[-4])
        / values[-4] * 100
    )

    ema_gap = (fast - slow) / slow * 100

    ema_score = math.tanh(ema_gap / 0.12)
    rsi_score = math.tanh((rv - 50) / 18)
    mom_score = math.tanh(momentum / 0.20)

    technical = (
        ema_score * 0.40
        + rsi_score * 0.30
        + mom_score * 0.30
    )

    technical_up = 50 + technical * 40

    if market_up is not None:

        radar_up = (
            technical_up * 0.70
            + market_up * 0.30
        )

    else:
        radar_up = technical_up

    radar_up = max(5, min(95, radar_up))
    radar_up = round(radar_up, 1)

    votes = [
        "SUBE" if fast > slow else "BAJA"
        if fast < slow else "NEUTRAL",

        "SUBE" if rv > 50 else "BAJA"
        if rv < 50 else "NEUTRAL",

        "SUBE" if momentum > 0 else "BAJA"
        if momentum < 0 else "NEUTRAL"
    ]

    return {
        "direction": (
            "SUBE" if radar_up >= 50 else "BAJA"
        ),
        "up": radar_up,
        "down": round(100 - radar_up, 1),
        "rsi": round(rv, 1),
        "momentum": round(momentum, 3),
        "ema": (
            "ALCISTA" if fast > slow
            else "BAJISTA" if fast < slow
            else "NEUTRAL"
        ),
        "votes": votes,
        "valid": True
    }


# ==========================================
# SEÑAL FIJA DURANTE 5 MINUTOS
# ==========================================

def save_signal(slug, direction, score, btc, price):

    if direction not in ("SUBE", "BAJA"):
        return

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
            score,
            btc,
            price,
            int(time.time())
        ))


def get_locked_signal(slug):

    with db() as con:

        row = con.execute("""
        SELECT * FROM signals
        WHERE slug=?
        """, (slug,)).fetchone()

        return dict(row) if row else None


# ==========================================
# VERIFICAR RESULTADOS OFICIALES
# ==========================================

def settle_market(slug):

    market = get_market(slug)

    if not market:
        return

    if market.get("closed") is not True:
        return

    outcomes = parse(market.get("outcomes"))
    prices = parse(market.get("outcomePrices"))

    if len(outcomes) != 2 or len(prices) != 2:
        return

    try:
        prices = [float(x) for x in prices]
    except Exception:
        return

    # Solo aceptar resultado final 1 / 0
    if sorted(prices) != [0.0, 1.0]:
        return

    actual = str(
        outcomes[prices.index(1.0)]
    ).upper()

    if actual not in ("UP", "DOWN"):
        return

    actual = "SUBE" if actual == "UP" else "BAJA"

    with db() as con:

        row = con.execute("""
        SELECT direction, result
        FROM signals
        WHERE slug=?
        """, (slug,)).fetchone()

        if not row or row["result"] != "PENDING":
            return

        result = (
            "WIN"
            if row["direction"] == actual
            else "LOSS"
        )

        con.execute("""
        UPDATE signals
        SET result=?, resolved_at=?
        WHERE slug=? AND result='PENDING'
        """, (
            result,
            int(time.time()),
            slug
        ))


def settle_pending():

    now = int(time.time())

    with db() as con:

        rows = con.execute("""
        SELECT slug
        FROM signals
        WHERE result='PENDING'
        AND created_at < ?
        ORDER BY COALESCE(resolved_at, 0), created_at
        LIMIT 100
        """, (now - 300,)).fetchall()

    for row in rows:

        slug = row["slug"]

        try:
            end = int(slug.split("-")[-1]) + 300
        except Exception:
            continue

        if now >= end:

            settle_market(slug)


# ==========================================
# ESTADÍSTICAS REALES DE 24 HORAS
# ==========================================

def statistics():

    cutoff = int(time.time()) - 86400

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

        wins = counts.get("WIN", 0)
        losses = counts.get("LOSS", 0)
        pending = counts.get("PENDING", 0)

        total = wins + losses

        accuracy = (
            round(wins / total * 100, 1)
            if total else None
        )

        recent = con.execute("""
        SELECT direction, score,
               result, created_at
        FROM signals
        WHERE direction IS NOT NULL
        ORDER BY created_at DESC
        LIMIT 10
        """).fetchall()

    history = []

    for row in recent:

        item = dict(row)

        item["hour"] = datetime.fromtimestamp(
            item["created_at"], NY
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
# GRÁFICA DE VELAS
# ==========================================

def chart_data(data):

    rows = data[-30:]

    if not rows:
        return []

    low = min(x["low"] for x in rows)
    high = max(x["high"] for x in rows)

    spread = max(high - low, 0.01)

    def y(price):
        return round(
            12 + (high - price) / spread * 145,
            2
        )

    result = []

    for i, row in enumerate(rows):

        op = y(row["open"])
        cl = y(row["close"])

        result.append({
            "x": 12 + i * 11,
            "high": y(row["high"]),
            "low": y(row["low"]),
            "top": min(op, cl),
            "height": max(abs(op - cl), 2),
            "color": (
                "#22ff9a"
                if row["close"] >= row["open"]
                else "#ff315d"
            )
        })

    return result


# ==========================================
# ACTUALIZACIÓN DE DATOS
# ==========================================

def refresh_state():

    global STATE, LAST_UPDATE

    with LOCK:

        if (
            STATE
            and time.time() - LAST_UPDATE < 5
            and STATE.get("slug") == current_slug()
        ):
            return STATE.copy()

        slug = current_slug()

        btc = btc_price()
        data = candles()
        market = get_market(slug)

        up_price, down_price = market_prices(market)

        radar = analyze(
            data,
            up_price,
            down_price
        )

        direction = radar["direction"]

        score = (
            radar["up"]
            if direction == "SUBE"
            else radar["down"]
        )

        if (
            market
            and btc is not None
            and radar["valid"]
            and slug == current_slug()
            and market.get("closed") is not True
        ):

            save_signal(
                slug,
                direction,
                round(score),
                btc,
                up_price if direction == "SUBE"
                else down_price
            )

        locked = get_locked_signal(slug)

        if locked:

            direction = locked["direction"]

            lock_text = "🔒 SEÑAL BLOQUEADA"

        else:

            lock_text = "ESTIMACIÓN NO REGISTRADA"

        conf = radar["votes"].count(direction)

        strength = {
            0: "DÉBIL",
            1: "DÉBIL",
            2: "MODERADA",
            3: "FUERTE"
        }[conf]

        live_score = (
            radar["up"]
            if direction == "SUBE"
            else radar["down"]
        )

        STATE = {
            "slug": slug,
            "d": direction,
            "score": live_score,
            "radar_up": radar["up"],
            "radar_down": radar["down"],
            "radar_direction": radar["direction"],
            "conf": conf,
            "strength": strength,
            "lock_text": lock_text,
            "btc": (
                f"${btc:,.2f}"
                if btc is not None else "—"
            ),
            "up": (
                round(up_price * 100, 1)
                if up_price is not None else None
            ),
            "down": (
                round(down_price * 100, 1)
                if down_price is not None else None
            ),
            "ema": radar["ema"],
            "rsi": radar["rsi"],
            "rsi_label": rsi_status(radar["rsi"]),
            "mom": f'{radar["momentum"]:+.3f}',
            "chart": chart_data(data),
            "live": (
                btc is not None
                and radar["valid"]
                and market is not None
                and up_price is not None
                and down_price is not None
            ),
            "end": int(slug.split("-")[-1]) + 300
        }

        LAST_UPDATE = time.time()

        return STATE.copy()


# ==========================================
# DISEÑO PRO V3.0
# ==========================================

HTML = """
<!DOCTYPE html>
<html lang="es">
<head>

<meta charset="UTF-8">
<meta name="viewport"
content="width=device-width,initial-scale=1">

<meta http-equiv="refresh" content="5">

<title>BTC 5M PRO V3.0</title>

<style>

:root{
--green:#22ff9a;
--red:#ff315d;
--purple:#ad55ff;
--muted:#b9afce;
--bg:#05030d;
}

*{box-sizing:border-box}

body{
margin:0;
color:#fff;
font-family:Arial,sans-serif;
background:
radial-gradient(
ellipse at top,
#241044,
#05030d 60%
);
}

.wrap{
width:min(950px,calc(100% - 16px));
margin:auto;
padding:12px 0 25px;
}

.card{
background:linear-gradient(
145deg,#130b28,#080612
);
border:1px solid #9651ef;
border-radius:15px;
padding:15px;
margin-bottom:12px;
box-shadow:
0 0 13px #8d35ff33,
inset 0 0 15px #7837ce12;
}

.head{
display:flex;
align-items:center;
justify-content:space-between;
gap:8px;
}

.brand{
font-size:26px;
font-weight:950;
}

.bitcoin{color:#ffb52c}

.small{
font-size:11px;
color:var(--muted);
}

.label{
font-size:13px;
font-weight:900;
letter-spacing:.6px;
margin-bottom:12px;
}

.up{color:var(--green)}
.down{color:var(--red)}
.yellow{color:#ffdc45}
.purple{color:var(--purple)}

.live{
font-size:12px;
font-weight:900;
text-align:right;
}

.hero{
display:grid;
grid-template-columns:1.3fr 1fr 110px;
align-items:center;
gap:10px;
}

.direction{
font-size:52px;
font-weight:950;
text-shadow:0 0 20px currentColor;
}

.prob{
font-size:44px;
font-weight:950;
}

.center{text-align:center}

.ring{
width:108px;
height:108px;
border-radius:50%;
display:grid;
place-items:center;
position:relative;
background:conic-gradient(
var(--green) 0% var(--up),
var(--red) var(--up) 100%
);
box-shadow:0 0 20px #9d55ff44;
}

.ring:before{
content:"";
position:absolute;
inset:11px;
border-radius:50%;
background:#0b0818;
border:1px solid #69459e;
}

.ringtext{
position:relative;
text-align:center;
font-size:12px;
font-weight:900;
}

.ringtext strong{
display:block;
font-size:25px;
}

.grid2{
display:grid;
grid-template-columns:1fr 1fr;
gap:9px;
}

.grid3{
display:grid;
grid-template-columns:repeat(3,1fr);
gap:9px;
}

.grid4{
display:grid;
grid-template-columns:repeat(4,1fr);
gap:8px;
}

.metric{
background:#090615;
border:1px solid #49316d;
border-radius:12px;
padding:12px;
min-width:0;
}

.value{
font-size:23px;
font-weight:950;
margin-top:7px;
}

.bars{
display:flex;
gap:5px;
margin-top:9px;
}

.bar{
height:8px;
flex:1;
border-radius:6px;
background:#30273f;
}

.on{
background:var(--green);
box-shadow:0 0 8px #22ff9a66;
}

.alert{
margin-top:12px;
padding:12px;
border:1px solid currentColor;
border-radius:10px;
font-size:16px;
font-weight:900;
background:#080812;
}

.kbar{
height:14px;
border-radius:10px;
overflow:hidden;
display:flex;
background:#332840;
margin:12px 0;
}

.kg{
background:linear-gradient(
90deg,#00b76a,#22ff9a
);
}

.kr{
background:linear-gradient(
90deg,#ff315d,#c90048
);
}

.split{
display:flex;
justify-content:space-between;
font-weight:900;
gap:8px;
}

.indicator{
background:#090615;
border:1px solid #51317c;
border-radius:9px;
padding:10px;
}

.indicator b{
display:block;
margin-top:6px;
font-size:15px;
}

.stat{
text-align:center;
}

.stat .value{
font-size:30px;
}

table{
width:100%;
border-collapse:collapse;
font-size:12px;
}

td,th{
padding:12px 5px;
border-bottom:1px solid #332448;
text-align:left;
}

th{
color:var(--muted);
font-size:10px;
}

.footer{
text-align:center;
font-size:10px;
line-height:1.7;
color:#a69abf;
}

.chart{
width:100%;
background:#080613;
border-radius:10px;
}

@media(max-width:600px){

.brand{font-size:19px}

.hero{
grid-template-columns:1fr 1fr 85px;
gap:6px;
}

.direction{font-size:34px}

.prob{font-size:31px}

.ring{
width:80px;
height:80px;
}

.ring:before{inset:8px}

.ringtext strong{font-size:20px}

.grid4{
grid-template-columns:1fr 1fr;
}

.value{font-size:18px}

.metric{padding:10px}

.chartgrid{
grid-template-columns:1fr;
}

}

</style>
</head>

<body>

<div class="wrap">

<!-- ENCABEZADO -->

<div class="card head">

<div>
<div class="brand">
<span class="bitcoin">₿</span>
BTC • 5 MIN PRO
</div>

<div class="small purple">
POLYMARKET • V3.0 RADAR PRO
</div>
</div>

<div class="live {{'up' if live else 'yellow'}}">

{{'● EN VIVO' if live else '● DATOS INCOMPLETOS'}}

<br>

<span class="small">{{ny}}</span>

</div>
</div>


<!-- SEÑAL PRINCIPAL -->

<div class="card">

<div class="label">
SEÑAL PRINCIPAL • 5 MINUTOS
</div>

<div class="hero">

<div>

<div class="direction {{'up' if d=='SUBE' else 'down'}}">

{{'▲' if d=='SUBE' else '▼'}} {{d}}

</div>

<div class="small">
{{lock_text}}
</div>

</div>

<div class="center">

<div class="small">
PUNTUACIÓN EN VIVO
</div>

<div class="prob {{'up' if d=='SUBE' else 'down'}}">
{{score}}%
</div>

</div>

<div class="ring"
style="--up:{{radar_up}}%">

<div class="ringtext">

FUERZA

<strong>{{conf}}/3</strong>

{{strength}}

</div>
</div>

</div>

</div>


<!-- PRECIO Y TEMPORIZADOR -->

<div class="grid3">

<div class="card metric">

<div class="small">BTC ACTUAL</div>

<div class="value">{{btc}}</div>

</div>

<div class="card metric">

<div class="small">
CIERRE DEL INTERVALO
</div>

<div class="value purple" id="timer">
00:00
</div>

</div>

<div class="card metric">

<div class="small">
CONFIRMACIONES
</div>

<div class="value">{{conf}}/3</div>

<div class="bars">

<div class="bar {{'on' if conf>=1 else ''}}"></div>

<div class="bar {{'on' if conf>=2 else ''}}"></div>

<div class="bar {{'on' if conf>=3 else ''}}"></div>

</div>
</div>

</div>


<div class="card alert {{'up' if d=='SUBE' else 'down'}}">

◎ {{d}} • {{strength}}

<div class="small" style="margin-top:6px">

{% if radar_direction != d %}

El radar actual contradice la señal fija.

{% else %}

Radar actual alineado con la señal principal.

{% endif %}

</div>

</div>


<!-- GRÁFICA E INDICADORES -->

<div class="grid2 chartgrid">

<div class="card">

<div class="label">
GRÁFICA BTC/USD
</div>

<svg class="chart"
viewBox="0 0 350 175">

{% for y in [20,55,90,125,160] %}

<line x1="0" y1="{{y}}"
x2="350" y2="{{y}}"
stroke="#332448"
stroke-width=".5"/>

{% endfor %}

{% for c in chart %}

<line
x1="{{c.x}}"
y1="{{c.high}}"
x2="{{c.x}}"
y2="{{c.low}}"
stroke="{{c.color}}"
stroke-width="1.3"/>

<rect
x="{{c.x-3.5}}"
y="{{c.top}}"
width="7"
height="{{c.height}}"
fill="{{c.color}}"
rx="1"/>

{% endfor %}

</svg>

<div class="small">
Kraken • Velas cerradas de 1 minuto
</div>

</div>


<div class="card">

<div class="label">
RADAR DE INDICADORES
</div>

<div class="grid2">

<div class="indicator">

<span class="small">
EMA 5 / EMA 13
</span>

<b class="{{'up' if ema=='ALCISTA' else 'down' if ema=='BAJISTA' else 'purple'}}">

{{ema}}

</b>
</div>

<div class="indicator">

<span class="small">RSI (14)</span>

<b>{{rsi}}</b>

<span class="small">{{rsi_label}}</span>

</div>

<div class="indicator">

<span class="small">MOMENTUM</span>

<b>{{mom}}%</b>

</div>

<div class="indicator">

<span class="small">FUERZA</span>

<b>{{conf}}/3</b>

<span class="small">{{strength}}</span>

</div>

</div>
</div>

</div>


<!-- RADAR DINÁMICO -->

<div class="card">

<div class="label">
RADAR DINÁMICO • SUBE / BAJA
</div>

<div class="grid3">

<div class="metric center">

<div class="small">▲ SUBE</div>

<div class="value up">
{{radar_up}}%
</div>

</div>

<div class="center"
style="display:grid;place-items:center">

<div class="ring"
style="--up:{{radar_up}}%">

<div class="ringtext">

{{radar_direction}}

<strong>

{{radar_up if radar_direction=='SUBE' else radar_down}}%

</strong>

</div>
</div>

</div>

<div class="metric center">

<div class="small">▼ BAJA</div>

<div class="value down">
{{radar_down}}%
</div>

</div>
</div>

<div class="kbar">

<div class="kg"
style="width:{{radar_up}}%"></div>

<div class="kr"
style="width:{{radar_down}}%"></div>

</div>

<div class="small">
Estimación experimental • No es una
probabilidad calibrada de acierto.
</div>

</div>


<!-- POLYMARKET EN VIVO -->

<div class="card">

<div class="label">
POLYMARKET EN VIVO • 5M
</div>

<div class="split">

<span class="up">
UP {{up if up is not none else '—'}}%
</span>

<span class="down">
DOWN {{down if down is not none else '—'}}%
</span>

</div>

{% if up is not none and down is not none
and up + down > 0 %}

<div class="kbar">

<div class="kg"
style="width:{{up/(up+down)*100}}%">
</div>

<div class="kr"
style="width:{{down/(up+down)*100}}%">
</div>

</div>

{% endif %}

<div class="small">
Precios medios de los contratos.
</div>

</div>


<!-- RESULTADOS DE 24 HORAS -->

<div class="card">

<div class="label">
RESULTADOS • ÚLTIMAS 24 HORAS
</div>

<div class="grid4">

<div class="metric stat">

<div class="small up">
✓ ACERTADAS
</div>

<div class="value up">{{wins}}</div>

</div>

<div class="metric stat">

<div class="small down">
✕ FALLIDAS
</div>

<div class="value down">{{losses}}</div>

</div>

<div class="metric stat">

<div class="small yellow">
◷ PENDIENTES
</div>

<div class="value yellow">{{pending}}</div>

</div>

<div class="metric stat">

<div class="small purple">
◎ EFECTIVIDAD
</div>

<div class="value purple">

{{accuracy|string + '%' if accuracy is not none else '—'}}

</div>

</div>

</div>

<div class="small" style="margin-top:12px">

Total verificadas: {{total}}

• Aciertos / señales resueltas

</div>

</div>


<!-- HISTORIAL -->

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

<tbody>

{% for x in recent %}

<tr>

<td>{{x.hour}}</td>

<td class="{{'up' if x.direction=='SUBE' else 'down'}}">

{{'▲' if x.direction=='SUBE' else '▼'}}

{{x.direction}}

</td>

<td>{{x.score}}</td>

<td class="{{'up' if x.result=='WIN' else 'down' if x.result=='LOSS' else 'yellow'}}">

{{'ACERTADA' if x.result=='WIN'
else 'FALLIDA' if x.result=='LOSS'
else 'PENDIENTE'}}

</td>

</tr>

{% else %}

<tr>
<td colspan="4">
Sin señales registradas todavía.
</td>
</tr>

{% endfor %}

</tbody>
</table>

</div>


<div class="footer">

POLYMARKET BTC 5M PRO V3.0
<br>

RADAR PRO • SOLO SEÑALES

<br>

SIN COMPRAS AUTOMÁTICAS

<br>

Las estimaciones no garantizan resultados.

</div>

</div>


<script>

const end = {{end}} * 1000;

function countdown(){

    const remaining = Math.max(
        0,
        Math.ceil((end-Date.now())/1000)
    );

    const minutes = String(
        Math.floor(remaining/60)
    ).padStart(2,'0');

    const seconds = String(
        remaining%60
    ).padStart(2,'0');

    document.getElementById(
        'timer'
    ).textContent = minutes+':'+seconds;

}

countdown();

setInterval(countdown,1000);

</script>

</body>
</html>
"""


# ==========================================
# ACTUALIZACIÓN EN SEGUNDO PLANO
# ==========================================

def signal_worker():

    while True:

        try:
            refresh_state()
        except Exception as e:
            print("Signal error:", e, flush=True)

        time.sleep(5)


def settlement_worker():

    while True:

        try:
            settle_pending()
        except Exception as e:
            print("Settlement error:", e, flush=True)

        time.sleep(30)


threading.Thread(
    target=signal_worker,
    daemon=True
).start()

threading.Thread(
    target=settlement_worker,
    daemon=True
).start()


# ==========================================
# PANEL PRINCIPAL
# ==========================================

@app.route("/")
def home():

    state = refresh_state()

    stats = statistics()

    state.update(stats)

    state["ny"] = datetime.now(NY).strftime(
        "%I:%M:%S %p"
    )

    return render_template_string(
        HTML,
        **state
    )


# ==========================================
# HEALTH CHECK
# ==========================================

@app.route("/health")
def health():

    return {
        "status": "ok",
        "service": "polymarket-btc-5m-pro-v30",
        "database": os.path.exists(DB),
        "last_update": LAST_UPDATE
    }


if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", 10000)),
        use_reloader=False
    )
