from flask import Flask, render_template_string
import requests
import json
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
app = Flask(__name__)
GAMMA_URL = "https://gamma-api.polymarket.com"
CLOB_URL = "https://clob.polymarket.com"
locked_slug = None
locked_direction = None
locked_probability = None
session = requests.Session()
def get_json(url, params=None):
    try:
        r = session.get(url, params=params, timeout=8)
        r.raise_for_status()
        return r.json()
    except Exception:
        return None
def btc_price():
    data = get_json(
        "https://api.kraken.com/0/public/Ticker",
        {"pair": "XBTUSD"}
    )
    try:
        result = next(iter(data["result"].values()))
        return float(result["c"][0])
    except Exception:
        return None
def btc_candles():
    data = get_json(
        "https://api.kraken.com/0/public/OHLC",
        {"pair": "XBTUSD", "interval": 1}
    )
    try:
        key = next(k for k in data["result"] if k != "last")
        return [
            {
                "open": float(x[1]),
                "high": float(x[2]),
                "low": float(x[3]),
                "close": float(x[4]),
                "volume": float(x[6])
            }
            for x in data["result"][key][-30:]
        ]
    except Exception:
        return []
def current_slug():
    now = int(time.time())
    start = (now // 300) * 300
    return f"btc-updown-5m-{start}"
def next_slug():
    now = int(time.time())
    start = ((now // 300) + 1) * 300
    return f"btc-updown-5m-{start}"
def get_market(slug):
    return get_json(f"{GAMMA_URL}/markets/slug/{slug}")
def parse_array(value):
    try:
        return json.loads(value) if isinstance(value, str) else value
    except Exception:
        return []
def market_data(m):
    if not m:
        return None
    outcomes = parse_array(m.get("outcomes"))
    tokens = parse_array(m.get("clobTokenIds"))
    if not outcomes or not tokens:
        return None
    result = {}
    for name, token in zip(outcomes, tokens):
        result[str(name).lower()] = str(token)
    up_token = result.get("up")
    down_token = result.get("down")
    if not up_token or not down_token:
        return None
    return {
        "up": up_token,
        "down": down_token
    }
def clob_price(token):
    data = get_json(
        f"{CLOB_URL}/price",
        {"token_id": token, "side": "BUY"}
    )
    try:
        return float(data["price"])
    except Exception:
        return None
def market_prices(m):
    tokens = market_data(m)
    if not tokens:
        return None, None
    up = clob_price(tokens["up"])
    down = clob_price(tokens["down"])
    return up, down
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
    gains = []
    losses = []
    for i in range(1, len(values)):
        change = values[i] - values[i - 1]
        gains.append(max(change, 0))
        losses.append(max(-change, 0))
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))
def analyze(candles):
    if len(candles) < 15:
        return "ESPERAR", 50, 0
    closes = [x["close"] for x in candles]
    fast = ema(closes, 5)
    slow = ema(closes, 13)
    momentum = (
        (closes[-1] - closes[-4]) /
        closes[-4] * 100
    )
    strength = 0
    if fast is not None and slow is not None:
        if fast > slow:
            strength += 1
        elif fast < slow:
            strength -= 1
    if momentum > 0.015:
        strength += 1
    elif momentum < -0.015:
        strength -= 1
    rv = rsi(closes)
    if rv > 55:
        strength += 1
    elif rv < 45:
        strength -= 1
    if strength >= 2:
        direction = "SUBE"
    elif strength <= -2:
        direction = "BAJA"
    else:
        direction = "ESPERAR"
    probability = 50 + abs(strength) * 8
    probability = max(50, min(74, probability))
    return direction, probability, strength
def fixed_signal(slug, candles):
    global locked_slug
    global locked_direction
    global locked_probability
    direction, probability, strength = analyze(candles)
    if slug != locked_slug:
        locked_slug = slug
        locked_direction = direction
        locked_probability = probability
    return locked_direction, locked_probability, strength
def countdown():
    remaining = 300 - (int(time.time()) % 300)
    return remaining
def fmt_time(seconds):
    return f"{seconds // 60:02d}:{seconds % 60:02d}"
def money(value):
    if value is None:
        return "—"
    return f"${value:,.2f}"
def clamp(value, minimum, maximum):
    return max(minimum, min(maximum, value))
HTML = """
<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="10">
<title>POLYMARKET BTC 5M</title>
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
.head,.card {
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
font-weight:950;
font-size:19px;
}
.small {
color:var(--muted);
font-size:11px;
}
.live {
color:var(--g);
font-weight:900;
font-size:12px;
text-align:right;
}
.label {
font-size:11px;
font-weight:900;
letter-spacing:1px;
color:#bfb6df;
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
font-size:37px;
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
<div class="head">
<div>
<div class="brand">₿ BTC • 5 MIN</div>
<div class="small">POLYMARKET • PREDICTOR</div>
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
<div class="small">🔒 Señal fija durante el mercado</div>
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
<div class="small">CIERRE DEL MERCADO</div>
<div class="value">{{close}}</div>
</div>
</div>
<div class="metric">
<div class="small">CONFIRMACIÓN • {{conf}}/3</div>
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
Dirección del mercado: <b>{{market_direction}}</b>
</div>
</div>
<div class="card">
<div class="label">RADAR DE INDICADORES</div>
<div class="radar">
<div class="r">
<span class="small">EMA 5 / EMA 13</span>
<b>{{ema_status}}</b>
</div>
<div class="r">
<span class="small">RSI</span>
<b>{{rsi_value}}</b>
</div>
<div class="r">
<span class="small">MOMENTUM</span>
<b>{{momentum}}</b>
</div>
<div class="r">
<span class="small">FUERZA</span>
<b>{{strength}}</b>
</div>
</div>
</div>
<div class="card">
<div class="label">PRÓXIMO MERCADO</div>
<div class="grid">
<div class="metric">
<div class="small">ESTADO</div>
<div class="value">5 MIN</div>
</div>
<div class="metric">
<div class="small">PRÓXIMO INTERVALO</div>
<div class="value">{{next_time}}</div>
</div>
</div>
</div>
<div class="footer">
POLYMARKET BTC 5M<br>
SOLO SEÑALES • SIN COMPRAS AUTOMÁTICAS<br>
Las probabilidades son estimaciones experimentales, no garantías.
</div>
</div>
</body>
</html>
"""
@app.route("/")
def home():
    b = btc_price()
    candles = btc_candles()
    slug = current_slug()
    market = get_market(slug)
    up_price, down_price = market_prices(market)
    d, p, strength = fixed_signal(slug, candles)
    rem = countdown()
    up = 50 if up_price is None else up_price * 100
    down = 50 if down_price is None else down_price * 100
    market_direction = (
        "UP" if up > down else "DOWN"
    )
    closes = [x["close"] for x in candles]
    fast = ema(closes, 5) if len(closes) >= 5 else None
    slow = ema(closes, 13) if len(closes) >= 13 else None
    rv = rsi(closes) if len(closes) > 14 else 50
    mom = 0
    if len(closes) >= 4:
        mom = (
            (closes[-1] - closes[-4]) /
            closes[-4] * 100
        )
    ema_status = (
        "ALCISTA" if fast and slow and fast > slow
        else "BAJISTA" if fast and slow and fast < slow
        else "NEUTRAL"
    )
    confirmations = 0
    if fast and slow:
        if (d == "SUBE" and fast > slow) or (
            d == "BAJA" and fast < slow
        ):
            confirmations += 1
    if (d == "SUBE" and rv > 50) or (
        d == "BAJA" and rv < 50
    ):
        confirmations += 1
    if (d == "SUBE" and mom > 0) or (
        d == "BAJA" and mom < 0
    ):
        confirmations += 1
    msg = (
        "Esperando confirmaciones de los indicadores."
        if d == "ESPERAR"
        else "Señal técnica activa. Verificar el precio de Polymarket."
    )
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
        up=round(up, 1),
        down=round(down, 1),
        market_direction=market_direction,
        conf=confirmations,
        msg=msg,
        ema_status=ema_status,
        rsi_value=round(rv, 1),
        momentum=f"{mom:+.3f}%",
        strength=str(strength),
        next_time=next_time
    )
@app.route("/health")
def health():
    return {
        "status": "ok",
        "service": "polymarket-btc-5m",
        "timeframe": "5m"
    }
if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=10000
    )
