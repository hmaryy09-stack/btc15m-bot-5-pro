from flask import Flask, render_template_string
import requests
import sqlite3
import json
import os
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

app = Flask(__name__)

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"

DATA_DIR = os.getenv("DATA_DIR", ".")
os.makedirs(DATA_DIR, exist_ok=True)

DB = os.path.join(DATA_DIR, "polymarket_v21.db")

session = requests.Session()
session.headers.update({
    "User-Agent": "PolymarketBTC5M/2.1"
})


# ==========================================
# BASE DE DATOS
# ==========================================

def db():
    con = sqlite3.connect(DB, timeout=15)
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


init_db()


# ==========================================
# API
# ==========================================

def api(url, params=None):
    try:
        r = session.get(
            url,
            params=params,
            timeout=8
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

        rows = data["result"][key]

        # Excluir vela todavía abierta
        rows = rows[:-1]

        return [
            {
                "close": float(x[4]),
                "volume": float(x[6])
            }
            for x in rows[-50:]
        ]

    except Exception:
        return []


# ==========================================
# MERCADOS POLYMARKET
# ==========================================

def current_slug():
    start = (int(time.time()) // 300) * 300
    return f"btc-updown-5m-{start}"


def previous_slug():
    start = ((int(time.time()) // 300) - 1) * 300
    return f"btc-updown-5m-{start}"


def get_market(slug):
    return api(f"{GAMMA}/markets/slug/{slug}")


def parse(value):
    try:
        return json.loads(value) if isinstance(value, str) else value
    except Exception:
        return []


def tokens(m):
    if not m:
        return {}

    outcomes = parse(m.get("outcomes"))
    ids = parse(m.get("clobTokenIds"))

    result = {}

    for name, token in zip(outcomes, ids):
        result[str(name).lower()] = str(token)

    return result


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

    up_token = t.get("up")
    down_token = t.get("down")

    if not up_token or not down_token:
        return None, None

    return (
        midpoint(up_token),
        midpoint(down_token)
    )


# ==========================================
# INDICADORES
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

    if loss == 0:
        return 100

    rs = gain / loss

    return 100 - (100 / (1 + rs))


# ==========================================
# CLASIFICACIÓN RSI
# ==========================================

def rsi_status(value):

    if value >= 70:
        return "SOBRECOMPRA"

    elif value >= 60:
        return "ALCISTA FUERTE"

    elif value >= 50:
        return "ALCISTA MODERADO"

    elif value >= 40:
        return "BAJISTA MODERADO"

    elif value >= 30:
        return "BAJISTA FUERTE"

    else:
        return "SOBREVENTA"


# ==========================================
# ANÁLISIS PRINCIPAL
# SIEMPRE ELIGE SUBE O BAJA
# ==========================================

def analyze(data, up, down):

    values = [x["close"] for x in data]

    if len(values) < 20:

        if up is not None and down is not None:
            direction = "SUBE" if up >= down else "BAJA"
        else:
            direction = "SUBE"

        return direction, 50, 1, 50, 0

    fast = ema(values, 5)
    slow = ema(values, 13)

    rv = rsi(values)

    momentum = (
        (values[-1] - values[-4])
        / values[-4] * 100
    )

    up_count = 0
    down_count = 0

    # EMA
    if fast > slow:
        up_count += 1
    elif fast < slow:
        down_count += 1

    # RSI
    if rv >= 50:
        up_count += 1
    else:
        down_count += 1

    # MOMENTUM
    if momentum >= 0:
        up_count += 1
    else:
        down_count += 1

    strength = max(up_count, down_count)

    # Dirección técnica
    if up_count > down_count:
        direction = "SUBE"

    elif down_count > up_count:
        direction = "BAJA"

    else:
        # Desempate por momentum
        if momentum > 0:
            direction = "SUBE"

        elif momentum < 0:
            direction = "BAJA"

        # Segundo desempate por EMA
        elif fast >= slow:
            direction = "SUBE"

        else:
            direction = "BAJA"

    # Polymarket como desempate adicional
    if up_count == down_count:

        if up is not None and down is not None:
            direction = (
                "SUBE" if up >= down else "BAJA"
            )

    # Puntuación técnica, NO probabilidad real
    score = 50 + strength * 10

    if direction == "SUBE" and up_count == 3:
        score = 85

    elif direction == "BAJA" and down_count == 3:
        score = 85

    return (
        direction,
        score,
        strength,
        rv,
        momentum
    )


# ==========================================
# BLOQUEO DE SEÑALES
# ==========================================

def save_signal(
    slug,
    direction,
    score,
    btc,
    market_price
):

    with db() as con:

        row = con.execute(
            "SELECT direction FROM signals WHERE slug=?",
            (slug,)
        ).fetchone()

        if row and row["direction"]:
            return

        if direction not in ("SUBE", "BAJA"):
            return

        con.execute("""
        INSERT INTO signals (
            slug,
            direction,
            score,
            btc_entry,
            market_entry,
            created_at,
            result
        )
        VALUES (?, ?, ?, ?, ?, ?, 'PENDING')

        ON CONFLICT(slug) DO UPDATE SET
            direction=excluded.direction,
            score=excluded.score,
            btc_entry=excluded.btc_entry,
            market_entry=excluded.market_entry,
            created_at=excluded.created_at
        """, (
            slug,
            direction,
            score,
            btc,
            market_price,
            int(time.time())
        ))


def get_locked_signal(slug):

    with db() as con:

        row = con.execute(
            "SELECT * FROM signals WHERE slug=?",
            (slug,)
        ).fetchone()

        return dict(row) if row else None


# ==========================================
# VERIFICACIÓN DE RESULTADOS
# ==========================================

def settle_market(slug, btc_close):

    market = get_market(slug)

    if not market:
        return

    if not market.get("closed"):
        return

    outcomes = parse(market.get("outcomes"))
    prices = parse(market.get("outcomePrices"))

    if not outcomes or not prices:
        return

    result = None

    for name, price in zip(outcomes, prices):

        try:
            price = float(price)
        except Exception:
            continue

        name = str(name).upper()

        if price >= 0.99:
            result = name
            break

    if result not in ("UP", "DOWN"):
        return

    with db() as con:

        row = con.execute(
            "SELECT * FROM signals WHERE slug=?",
            (slug,)
        ).fetchone()

        if not row or row["result"] != "PENDING":
            return

        actual = (
            "SUBE" if result == "UP"
            else "BAJA"
        )

        outcome = (
            "WIN" if row["direction"] == actual
            else "LOSS"
        )

        con.execute("""
        UPDATE signals
        SET result=?,
            btc_close=?,
            resolved_at=?
        WHERE slug=?
        """, (
            outcome,
            btc_close,
            int(time.time()),
            slug
        ))


# ==========================================
# ESTADÍSTICAS
# ==========================================

def statistics():

    with db() as con:

        total = con.execute("""
        SELECT COUNT(*) FROM signals
        WHERE result IN ('WIN','LOSS')
        """).fetchone()[0]

        wins = con.execute("""
        SELECT COUNT(*) FROM signals
        WHERE result='WIN'
        """).fetchone()[0]

        losses = con.execute("""
        SELECT COUNT(*) FROM signals
        WHERE result='LOSS'
        """).fetchone()[0]

        pending = con.execute("""
        SELECT COUNT(*) FROM signals
        WHERE result='PENDING'
        AND direction IS NOT NULL
        """).fetchone()[0]

        accuracy = (
            wins / total * 100
            if total else 0
        )

        recent = con.execute("""
        SELECT slug, direction, score,
               result, created_at
        FROM signals
        WHERE direction IS NOT NULL
        ORDER BY created_at DESC
        LIMIT 10
        """).fetchall()

        return {
            "total": total,
            "wins": wins,
            "losses": losses,
            "pending": pending,
            "accuracy": round(accuracy, 1),
            "recent": [dict(x) for x in recent]
        }


# ==========================================
# INTERFAZ
# ==========================================

HTML = """
<!DOCTYPE html>
<html lang="es">

<head>
<meta charset="UTF-8">

<meta name="viewport"
content="width=device-width,initial-scale=1">

<meta http-equiv="refresh" content="5">

<title>POLYMARKET BTC 5M PRO V2.1</title>

<style>

:root {
--bg:#05030d;
--card:#0b0820;
--line:#38256d;
--txt:#f8f7ff;
--muted:#a8a1c5;
--g:#22ff9a;
--r:#ff3f78;
--p:#9d5cff;
}

* {box-sizing:border-box}

body {
margin:0;
background:radial-gradient(circle at 50% 0,#21104b,#05030d 65%);
color:var(--txt);
font-family:Arial,sans-serif;
}

.wrap {
width:min(700px,calc(100% - 14px));
margin:auto;
padding:12px 0 25px;
}

.card {
background:linear-gradient(145deg,#100b26,#080615);
border:1px solid var(--line);
border-radius:17px;
padding:15px;
margin-bottom:10px;
}

.head {
display:flex;
justify-content:space-between;
align-items:center;
}

.brand {
font-size:19px;
font-weight:950;
}

.small {
color:var(--muted);
font-size:11px;
}

.live {
color:var(--g);
font-weight:900;
text-align:right;
}

.label {
font-size:11px;
font-weight:900;
color:#bfb6df;
letter-spacing:1px;
}

.main {
background:#0b0820;
border:1px solid #4a2b91;
border-radius:15px;
padding:17px;
margin-top:12px;
}

.signal {
display:flex;
justify-content:space-between;
align-items:center;
}

.dir,.prob {
font-size:36px;
font-weight:950;
}

.up {color:var(--g)}
.down {color:var(--r)}
.purple {color:var(--p)}

.grid {
display:grid;
grid-template-columns:1fr 1fr;
gap:9px;
}

.metric {
background:#090718;
border:1px solid #2c2250;
border-radius:12px;
padding:12px;
margin-top:10px;
}

.value {
font-size:22px;
font-weight:900;
margin-top:5px;
}

.bars {
display:grid;
grid-template-columns:repeat(3,1fr);
gap:6px;
margin:10px 0;
}

.bar {
height:8px;
border-radius:10px;
background:#29233c;
}

.on {
background:var(--g);
box-shadow:0 0 10px #22ff9a66;
}

.alert {
padding:12px;
border-radius:12px;
background:#0b1820;
border:1px solid #1d9d7a;
font-size:12px;
margin-top:10px;
}

.kbar {
height:12px;
background:#29233c;
border-radius:10px;
display:flex;
overflow:hidden;
margin:12px 0;
}

.kg {background:var(--g)}
.kr {background:var(--r)}

.kl {
display:flex;
justify-content:space-between;
font-weight:900;
font-size:13px;
}

.radar {
display:grid;
grid-template-columns:1fr 1fr;
gap:8px;
margin-top:10px;
}

.r {
padding:12px;
background:#090718;
border:1px solid #2b2150;
border-radius:11px;
}

.r b {
display:block;
margin-top:5px;
}

.rsi-up {color:var(--g)}
.rsi-down {color:var(--r)}
.rsi-neutral {color:var(--p)}

.stat {
text-align:center;
}

.stat .value {
font-size:27px;
}

table {
width:100%;
border-collapse:collapse;
font-size:11px;
margin-top:12px;
}

td,th {
padding:10px 5px;
border-bottom:1px solid #292044;
text-align:left;
}

th {color:var(--muted)}

.win {color:var(--g);font-weight:bold}
.loss {color:var(--r);font-weight:bold}
.pending {color:#ffc857;font-weight:bold}

.footer {
text-align:center;
font-size:10px;
color:#70698b;
margin-top:15px;
}

@media(max-width:450px) {
.dir,.prob {font-size:29px}
}

</style>
</head>

<body>

<div class="wrap">

<div class="card head">

<div>
<div class="brand">₿ BTC • 5 MIN PRO</div>
<div class="small">POLYMARKET • V2.1</div>
</div>

<div class="live">
🟢 EN VIVO<br>{{ny}}
</div>

</div>


<div class="card">

<div class="label">SEÑAL PRINCIPAL</div>

<div class="main">

<div class="signal">

<div>

<div class="dir {{'up' if d=='SUBE' else 'down'}}">
{{d}}
</div>

<div class="small">
{{lock_text}}
</div>

</div>

<div class="prob {{'up' if d=='SUBE' else 'down'}}">
{{score}}%
</div>

</div>


<div class="grid">

<div class="metric">
<div class="small">BTC ACTUAL</div>
<div class="value">{{btc}}</div>
</div>

<div class="metric">
<div class="small">CIERRE</div>
<div class="value">{{close}}</div>
</div>

</div>


<div class="metric">

<div class="small">
CONFIRMACIONES TÉCNICAS • {{conf}}/3
</div>

<div class="bars">

<i class="bar {{'on' if conf>=1 else ''}}"></i>
<i class="bar {{'on' if conf>=2 else ''}}"></i>
<i class="bar {{'on' if conf>=3 else ''}}"></i>

</div>

</div>


<div class="alert">

<b>🎯 {{d}} ACTIVA</b>

<br>{{msg}}

</div>

</div>
</div>


<div class="card">

<div class="label">POLYMARKET EN VIVO</div>

<div class="kl">

<span class="up">UP {{up}}%</span>

<span class="down">DOWN {{down}}%</span>

</div>

<div class="kbar">

<div class="kg" style="width:{{up}}%"></div>

<div class="kr" style="width:{{down}}%"></div>

</div>

<div class="small">
Dirección del mercado: <b>{{md}}</b>
</div>

</div>


<div class="card">

<div class="label">RADAR DE INDICADORES</div>

<div class="radar">

<div class="r">
<span class="small">EMA 5 / EMA 13</span>
<b>{{ema}}</b>
</div>

<div class="r">

<span class="small">RSI</span>

<b>{{rsi}}</b>

<b class="{{rsi_class}}">
{{rsi_label}}
</b>

</div>

<div class="r">
<span class="small">MOMENTUM</span>
<b>{{mom}}%</b>
</div>

<div class="r">
<span class="small">FUERZA</span>
<b>{{conf}}/3</b>
</div>

</div>
</div>


<div class="card">

<div class="label">ESTADÍSTICAS REALES</div>

<div class="grid">

<div class="metric stat">
<div class="small">SEÑALES CERRADAS</div>
<div class="value">{{total}}</div>
</div>

<div class="metric stat">
<div class="small">PRECISIÓN</div>
<div class="value up">{{accuracy}}%</div>
</div>

<div class="metric stat">
<div class="small">ACERTADAS</div>
<div class="value up">{{wins}}</div>
</div>

<div class="metric stat">
<div class="small">FALLIDAS</div>
<div class="value down">{{losses}}</div>
</div>

</div>

<div class="metric">
<div class="small">SEÑALES PENDIENTES</div>
<div class="value">{{pending}}</div>
</div>

</div>


<div class="card">

<div class="label">HISTORIAL DE SEÑALES</div>

<table>

<thead>
<tr>
<th>DIRECCIÓN</th>
<th>PUNTUACIÓN</th>
<th>RESULTADO</th>
</tr>
</thead>

<tbody>

{% for x in recent %}

<tr>

<td>{{x.direction}}</td>

<td>{{x.score}}%</td>

<td class="{{'win' if x.result=='WIN' else 'loss' if x.result=='LOSS' else 'pending'}}">

{{'ACERTADA' if x.result=='WIN' else 'FALLIDA' if x.result=='LOSS' else 'PENDIENTE'}}

</td>

</tr>

{% else %}

<tr>
<td colspan="3">Todavía no hay señales registradas.</td>
</tr>

{% endfor %}

</tbody>
</table>

</div>


<div class="card">

<div class="label">ESTADO DEL SISTEMA</div>

<div class="grid">

<div class="metric">
<div class="small">MERCADO</div>
<div class="value">BTC 5M</div>
</div>

<div class="metric">
<div class="small">PRÓXIMO INTERVALO</div>
<div class="value">{{next}}</div>
</div>

</div>

</div>


<div class="footer">

POLYMARKET BTC 5M PRO V2.1<br>

SOLO SEÑALES • SIN COMPRAS AUTOMÁTICAS<br>

Puntuación experimental, no probabilidad garantizada.

</div>

</div>

</body>
</html>
"""


# ==========================================
# PANEL PRINCIPAL
# ==========================================

@app.route("/")
def home():

    now = int(time.time())

    b = btc_price()

    data = candles()

    slug = current_slug()

    market = get_market(slug)

    up_price, down_price = market_prices(market)

    d, score, strength, rv, mom = analyze(
        data,
        up_price,
        down_price
    )

    # Registrar primera señal del intervalo
    if market and b is not None:

        market_entry = (
            up_price if d == "SUBE"
            else down_price
        )

        save_signal(
            slug,
            d,
            score,
            b,
            market_entry
        )

    # Recuperar señal bloqueada
    locked = get_locked_signal(slug)

    if locked and locked["direction"]:

        d = locked["direction"]

        score = locked["score"]

        lock_text = "🔒 SEÑAL BLOQUEADA"

    else:

        lock_text = "📡 SEÑAL EN VIVO"

    # Comprobar mercado anterior
    old_slug = previous_slug()

    if b is not None:
        settle_market(old_slug, b)

    # Estadísticas
    stats = statistics()

    # Indicadores
    closes = [x["close"] for x in data]

    fast = ema(closes, 5) if len(closes) >= 5 else None

    slow = ema(closes, 13) if len(closes) >= 13 else None

    ema_status = (
        "ALCISTA"
        if fast is not None and slow is not None and fast > slow
        else "BAJISTA"
        if fast is not None and slow is not None and fast < slow
        else "NEUTRAL"
    )

    confirmations = strength

    # Clasificación RSI
    rv_label = rsi_status(rv)

    if rv_label in ("ALCISTA FUERTE", "ALCISTA MODERADO"):
        rsi_class = "rsi-up"

    elif rv_label in ("BAJISTA FUERTE", "BAJISTA MODERADO"):
        rsi_class = "rsi-down"

    else:
        rsi_class = "rsi-neutral"

    # Mercado
    up = 50 if up_price is None else up_price * 100

    down = 50 if down_price is None else down_price * 100

    md = (
        "UP" if up > down
        else "DOWN" if down > up
        else "NEUTRAL"
    )

    msg = (
        "Dirección calculada mediante indicadores técnicos."
    )

    remaining = 300 - (now % 300)

    ny = datetime.now(
        ZoneInfo("America/New_York")
    ).strftime("%I:%M:%S %p").lstrip("0")

    next_time = datetime.fromtimestamp(
        ((now // 300) + 1) * 300,
        timezone.utc
    ).astimezone(
        ZoneInfo("America/New_York")
    ).strftime("%I:%M %p")

    return render_template_string(
        HTML,

        ny=ny,

        d=d,

        score=score,

        lock_text=lock_text,

        btc=f"${b:,.2f}" if b else "—",

        close=f"{remaining//60:02d}:{remaining%60:02d}",

        up=round(up, 1),

        down=round(down, 1),

        md=md,

        conf=confirmations,

        msg=msg,

        ema=ema_status,

        rsi=round(rv, 1),

        rsi_label=rv_label,

        rsi_class=rsi_class,

        mom=f"{mom:+.3f}",

        total=stats["total"],

        accuracy=stats["accuracy"],

        wins=stats["wins"],

        losses=stats["losses"],

        pending=stats["pending"],

        recent=stats["recent"],

        next=next_time
    )


# ==========================================
# HEALTH CHECK
# ==========================================

@app.route("/health")
def health():

    return {
        "status": "ok",
        "service": "polymarket-btc-5m-pro-v21",
        "database": os.path.exists(DB)
    }


if __name__ == "__main__":

    app.run(
        host="0.0.0.0",
        port=10000
    )
