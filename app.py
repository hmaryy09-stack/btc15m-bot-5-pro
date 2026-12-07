from flask import Flask, render_template_string
import requests
import json
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

app = Flask(__name__)

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"

session = requests.Session()

locked_slug = None
locked_direction = None
locked_probability = None


def api(url, params=None):
    try:
        r = session.get(url, params=params, timeout=8)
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
        return float(next(iter(data["result"].values()))["c"][0])
    except Exception:
        return None


def candles():
    data = api(
        "https://api.kraken.com/0/public/OHLC",
        {"pair": "XBTUSD", "interval": 1}
    )

    try:
        key = next(k for k in data["result"] if k != "last")

        return [
            {
                "close": float(x[4]),
                "volume": float(x[6])
            }
            for x in data["result"][key][-40:]
        ]
    except Exception:
        return []


def market_slug():
    start = (int(time.time()) // 300) * 300
    return f"btc-updown-5m-{start}"


def get_market(slug):
    return api(f"{GAMMA}/markets/slug/{slug}")


def parse(value):
    try:
        return json.loads(value) if isinstance(value, str) else value
    except Exception:
        return []


def get_tokens(m):
    if not m:
        return None

    outcomes = parse(m.get("outcomes"))
    ids = parse(m.get("clobTokenIds"))

    if not outcomes or not ids:
        return None

    result = {}

    for name, token in zip(outcomes, ids):
        result[name.lower()] = str(token)

    if "up" not in result or "down" not in result:
        return None

    return result


def midpoint(token):
    data = api(
        f"{CLOB}/midpoint",
        {"token_id": token}
    )

    try:
        return float(data["mid"])
    except Exception:
        return None


def market_odds(m):
    tokens = get_tokens(m)

    if not tokens:
        return None, None

    up = midpoint(tokens["up"])
    down = midpoint(tokens["down"])

    return up, down


def ema(values, period):
    if len(values) < period:
        return None

    k = 2 / (period + 1)

    result = sum(values[:period]) / period

    for v in values[period:]:
        result = v * k + result * (1-k)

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

    if loss == 0:
        return 100

    return 100 - (100 / (1 + gain/loss))


def analyze(data, up, down):

    if len(data) < 20:
        return "ESPERAR", 50, 0, 0, "DATOS INSUFICIENTES"

    values = [x["close"] for x in data]

    fast = ema(values, 5)
    slow = ema(values, 13)

    rv = rsi(values)

    momentum = (
        (values[-1] - values[-4])
        / values[-4] * 100
    )

    signals = []

    # EMA
    if fast > slow:
        signals.append("SUBE")
    elif fast < slow:
        signals.append("BAJA")
    else:
        signals.append(None)

    # RSI
    if rv >= 55:
        signals.append("SUBE")
    elif rv <= 45:
        signals.append("BAJA")
    else:
        signals.append(None)

    # MOMENTUM
    if momentum >= 0.015:
        signals.append("SUBE")
    elif momentum <= -0.015:
        signals.append("BAJA")
    else:
        signals.append(None)

    up_count = signals.count("SUBE")
    down_count = signals.count("BAJA")

    direction = "ESPERAR"
    strength = max(up_count, down_count)

    # Confirmación del mercado
    market_ok = False

    if up is not None and down is not None:

        if up_count >= 2:
            market_ok = up >= 0.52

        elif down_count >= 2:
            market_ok = down >= 0.52

    # Activación selectiva
    if up_count >= 2 and market_ok:
        direction = "SUBE"

    elif down_count >= 2 and market_ok:
        direction = "BAJA"

    # Puntuación orientativa, no probabilidad estadística
    score = 50 + strength * 10

    if direction == "ESPERAR":
        score = 50

    return (
        direction,
        score,
        strength,
        rv,
        momentum
    )


def fixed_signal(slug, data, up, down):

    global locked_slug
    global locked_direction
    global locked_probability

    if slug != locked_slug:

        locked_slug = slug
        locked_direction = None
        locked_probability = None

    direction, score, strength, rv, mom = analyze(
        data, up, down
    )

    # No bloquear ESPERAR
    if locked_direction is None:

        if direction in ("SUBE", "BAJA"):

            locked_direction = direction
            locked_probability = score

    if locked_direction is None:
        return "ESPERAR", 50, strength, rv, mom

    return (
        locked_direction,
        locked_probability,
        strength,
        rv,
        mom
    )


def countdown():
    return 300 - (int(time.time()) % 300)


def fmt_time(sec):
    return f"{sec//60:02d}:{sec%60:02d}"


def money(v):
    return "—" if v is None else f"${v:,.2f}"


HTML = """
<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="5">

<title>POLYMARKET BTC 5M PRO</title>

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

*{box-sizing:border-box}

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

.up{color:var(--g)}
.down{color:var(--r)}
.purple{color:var(--p)}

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

.bad {
background:#210a18;
border-color:#a52d55;
}

.kbar {
height:12px;
background:#29233c;
border-radius:10px;
display:flex;
overflow:hidden;
margin:12px 0;
}

.kg{background:var(--g)}
.kr{background:var(--r)}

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

.footer {
text-align:center;
font-size:10px;
color:#70698b;
margin-top:15px;
}

@media(max-width:450px) {
.dir,.prob{font-size:29px}
}

</style>
</head>

<body>
<div class="wrap">

<div class="card head">

<div>
<div class="brand">₿ BTC • 5 MIN PRO</div>
<div class="small">POLYMARKET • V2.0</div>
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
<div class="dir {{'up' if d=='SUBE' else 'down' if d=='BAJA' else 'purple'}}">
{{d}}
</div>

<div class="small">
{{'🔒 SEÑAL BLOQUEADA' if locked else '⏳ ESPERANDO CONFIRMACIONES'}}
</div>
</div>

<div class="prob {{'up' if d=='SUBE' else 'down' if d=='BAJA' else 'purple'}}">
{{p}}%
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

<div class="small">CONFIRMACIONES TÉCNICAS • {{conf}}/3</div>

<div class="bars">
<i class="bar {{'on' if conf>=1 else ''}}"></i>
<i class="bar {{'on' if conf>=2 else ''}}"></i>
<i class="bar {{'on' if conf>=3 else ''}}"></i>
</div>

</div>

<div class="alert {{'bad' if d=='ESPERAR' else ''}}">
<b>{{'⚠️ SIN CONFIRMACIÓN' if d=='ESPERAR' else '🎯 '+d+' ACTIVA'}}</b>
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
</div>

<div class="r">
<span class="small">MOMENTUM</span>
<b>{{mom}}%</b>
</div>

<div class="r">
<span class="small">FUERZA</span>
<b>{{strength}}/3</b>
</div>

</div>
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
POLYMARKET BTC 5M PRO V2.0<br>
SOLO SEÑALES • SIN COMPRAS AUTOMÁTICAS<br>
Puntuación experimental, no probabilidad validada.
</div>

</div>
</body>
</html>
"""


@app.route("/")
def home():

    b = btc_price()
    data = candles()

    slug = market_slug()
    market = get_market(slug)

    up_price, down_price = market_odds(market)

    d, p, strength, rv, mom = fixed_signal(
        slug, data, up_price, down_price
    )

    rem = countdown()

    up = 50 if up_price is None else up_price * 100
    down = 50 if down_price is None else down_price * 100

    closes = [x["close"] for x in data]

    fast = ema(closes, 5) if len(closes) >= 5 else None
    slow = ema(closes, 13) if len(closes) >= 13 else None

    ema_status = (
        "ALCISTA" if fast and slow and fast > slow
        else "BAJISTA" if fast and slow and fast < slow
        else "NEUTRAL"
    )

    md = (
        "UP" if up > down
        else "DOWN" if down > up
        else "NEUTRAL"
    )

    if d == "ESPERAR":
        msg = "Esperando coincidencia de indicadores y mercado."

    elif locked_direction:
        msg = "Señal confirmada y bloqueada hasta el cierre."

    else:
        msg = "Analizando mercado."

    ny = datetime.now(
        ZoneInfo("America/New_York")
    ).strftime("%I:%M:%S %p").lstrip("0")

    next_time = datetime.fromtimestamp(
        ((int(time.time()) // 300) + 1) * 300,
        timezone.utc
    ).astimezone(
        ZoneInfo("America/New_York")
    ).strftime("%I:%M %p")

    return render_template_string(
        HTML,

        ny=ny,
        d=d,
        p=round(p),

        btc=money(b),
        close=fmt_time(rem),

        up=round(up,1),
        down=round(down,1),

        md=md,

        conf=strength,
        locked=locked_direction is not None,

        msg=msg,

        ema=ema_status,
        rsi=round(rv,1),
        mom=f"{mom:+.3f}",
        strength=strength,

        next=next_time
    )


@app.route("/health")
def health():
    return {
        "status": "ok",
        "service": "polymarket-btc-5m-pro-v2"
    }


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=10000)
