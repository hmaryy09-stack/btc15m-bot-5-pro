import os
import time
import math
import json
import threading
from datetime import datetime, timezone

import requests
from flask import Flask, jsonify, render_template_string

app = Flask(__name__)

# ==========================================================
# CONFIGURACION
# ==========================================================
KRAKEN_URL = "https://api.kraken.com/0/public/OHLC"
PAIR = "XBTUSD"

GAMMA_URL = "https://gamma-api.polymarket.com"
CLOB_URL = "https://clob.polymarket.com"

REQUEST_TIMEOUT = 12
WINDOW_SECONDS = 300                 # 5 minutos
REFRESH_CACHE_SECONDS = 5

session = requests.Session()
session.headers.update({"User-Agent": "BTC-5M-Signal-Dashboard/1.0"})

_cache = {"data": None, "updated": 0}
_cache_lock = threading.Lock()
_signal_state = {"bucket": None, "signal": None}
_signal_lock = threading.Lock()


def safe_float(value, default=0.0):
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def parse_json_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except (ValueError, TypeError):
            return []
    return []


# ==========================================================
# KRAKEN: VELAS DE 5 MINUTOS
# ==========================================================
def get_candles(interval=5):
    try:
        response = session.get(
            KRAKEN_URL,
            params={"pair": PAIR, "interval": interval},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()

        if payload.get("error"):
            raise RuntimeError(str(payload["error"]))

        result = payload.get("result", {})
        pair_key = next((key for key in result if key != "last"), None)
        if not pair_key:
            raise RuntimeError("Kraken no devolviÃ³ velas BTC.")

        candles = []
        for row in result[pair_key]:
            candles.append({
                "time": int(row[0]),
                "open": safe_float(row[1]),
                "high": safe_float(row[2]),
                "low": safe_float(row[3]),
                "close": safe_float(row[4]),
                "volume": safe_float(row[6]),
            })
        return candles

    except Exception as exc:
        print("ERROR KRAKEN:", repr(exc))
        return []


def ema(values, period):
    if len(values) < period:
        return []
    multiplier = 2 / (period + 1)
    current = sum(values[:period]) / period
    output = [None] * (period - 1) + [current]
    for value in values[period:]:
        current = value * multiplier + current * (1 - multiplier)
        output.append(current)
    return output


def rsi(values, period=14):
    if len(values) <= period:
        return None
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(change, 0) for change in changes]
    losses = [max(-change, 0) for change in changes]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(changes)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0 if avg_gain else 50.0
    return round(100 - 100 / (1 + avg_gain / avg_loss), 2)


def macd(values):
    if len(values) < 35:
        return None
    fast = ema(values, 12)
    slow = ema(values, 26)
    series = [
        a - b for a, b in zip(fast, slow)
        if a is not None and b is not None
    ]
    if len(series) < 9:
        return None
    signal_line = ema(series, 9)
    return round(series[-1] - signal_line[-1], 4)


def candle_shape(candle):
    body = abs(candle["close"] - candle["open"])
    full_range = candle["high"] - candle["low"]
    upper = candle["high"] - max(candle["open"], candle["close"])
    lower = min(candle["open"], candle["close"]) - candle["low"]
    ratio = body / full_range if full_range > 0 else 1
    return body, full_range, upper, lower, ratio


# ==========================================================
# DOJI Y PATRONES
# ==========================================================
def analyze_doji(candles):
    if len(candles) < 3:
        return {
            "detected": False, "direction": "NEUTRAL",
            "status": "ESPERANDO DATOS",
            "description": "Datos insuficientes"
        }

    # candles[-1] es la vela en formaciÃ³n; se analizan velas cerradas.
    doji = candles[-3]
    confirmation = candles[-2]
    _, candle_range, upper, lower, body_ratio = candle_shape(doji)

    if candle_range <= 0 or body_ratio > 0.10:
        return {
            "detected": False, "direction": "NEUTRAL",
            "status": "SIN DOJI",
            "description": "No se detecta DOJI en la Ãºltima vela cerrada."
        }

    if confirmation["close"] > doji["high"]:
        direction, status = "ALCISTA", "DOJI ALCISTA CONFIRMADO"
        description = "La vela siguiente cerrÃ³ por encima del mÃ¡ximo del DOJI."
    elif confirmation["close"] < doji["low"]:
        direction, status = "BAJISTA", "DOJI BAJISTA CONFIRMADO"
        description = "La vela siguiente cerrÃ³ por debajo del mÃ­nimo del DOJI."
    else:
        direction, status = "NEUTRAL", "DOJI: ESPERAR"
        description = "Esperar ruptura del mÃ¡ximo o mÃ­nimo del DOJI."

    return {
        "detected": True, "direction": direction, "status": status,
        "description": description,
        "high": round(doji["high"], 2),
        "low": round(doji["low"], 2),
        "upper_wick": round(upper, 2),
        "lower_wick": round(lower, 2),
    }


def candle_pattern(candles):
    if len(candles) < 2:
        return "INDEFINIDO", "NEUTRAL"

    candle = candles[-2]
    body, full_range, upper, lower, ratio = candle_shape(candle)
    if full_range <= 0:
        return "INDEFINIDO", "NEUTRAL"
    if ratio <= 0.10:
        return "DOJI", "NEUTRAL"
    if lower >= body * 2 and upper <= body * 0.7 and candle["close"] > candle["open"]:
        return "MARTILLO", "ALCISTA"
    if upper >= body * 2 and lower <= body * 0.7 and candle["close"] < candle["open"]:
        return "ESTRELLA FUGAZ", "BAJISTA"
    if candle["close"] > candle["open"]:
        return "VELA ALCISTA", "ALCISTA"
    if candle["close"] < candle["open"]:
        return "VELA BAJISTA", "BAJISTA"
    return "INDEFINIDO", "NEUTRAL"


# ==========================================================
# TENDENCIA MULTI-TIEMPO
# ==========================================================
def trend_for(interval):
    candles = get_candles(interval)
    closes = [c["close"] for c in candles[:-1]] if len(candles) > 1 else []
    e5, e13, e21 = ema(closes, 5), ema(closes, 13), ema(closes, 21)
    if not e5 or not e13 or not e21:
        return "SIN DATOS"
    if e5[-1] > e13[-1] > e21[-1]:
        return "SUBE"
    if e5[-1] < e13[-1] < e21[-1]:
        return "BAJA"
    return "NEUTRAL"


# ==========================================================
# MOTOR DE SEÃALES
# Nota: porcentaje heurÃ­stico, NO es probabilidad validada.
# ==========================================================
def make_signal(candles, indicators, doji_info):
    if len(candles) < 35:
        return {"direction": "ESPERAR", "probability": 50,
                "reason": "Esperando suficientes velas."}

    score = 0
    e5, e13, e21 = indicators["ema5"], indicators["ema13"], indicators["ema21"]

    if e5 is not None and e13 is not None:
        score += 1 if e5 > e13 else -1 if e5 < e13 else 0
    if e13 is not None and e21 is not None:
        score += 1 if e13 > e21 else -1 if e13 < e21 else 0

    value_rsi = indicators["rsi"]
    if value_rsi is not None:
        score += 1 if value_rsi >= 55 else -1 if value_rsi <= 45 else 0

    value_macd = indicators["macd"]
    if value_macd is not None:
        score += 1 if value_macd > 0 else -1 if value_macd < 0 else 0

    closed = [c["close"] for c in candles[:-1]]
    if len(closed) > 5:
        change = closed[-1] - closed[-6]
        score += 1 if change > 0 else -1 if change < 0 else 0

    if doji_info["detected"]:
        if doji_info["direction"] == "NEUTRAL":
            return {"direction": "ESPERAR", "probability": 50,
                    "reason": "DOJI detectado: esperar confirmaciÃ³n."}
        score += 1 if doji_info["direction"] == "ALCISTA" else -1

    if score >= 3:
        return {"direction": "SUBE", "probability": min(80, 55 + score * 4),
                "reason": "Indicadores con inclinaciÃ³n alcista."}
    if score <= -3:
        return {"direction": "BAJA", "probability": min(80, 55 + abs(score) * 4),
                "reason": "Indicadores con inclinaciÃ³n bajista."}
    return {"direction": "ESPERAR", "probability": 50,
            "reason": "SeÃ±ales mixtas; esperar confirmaciÃ³n."}


def fixed_signal(candles, indicators, doji_info):
    bucket = int(time.time()) // WINDOW_SECONDS
    with _signal_lock:
        if _signal_state["bucket"] != bucket:
            _signal_state["bucket"] = bucket
            _signal_state["signal"] = make_signal(candles, indicators, doji_info)
        return _signal_state["signal"]


# ==========================================================
# POLYMARKET: MERCADO BTC UP/DOWN 5M
# El slug se forma con el inicio de la ventana UTC de 5 minutos.
# ==========================================================
def get_polymarket_market():
    now = int(time.time())
    window_start = (now // WINDOW_SECONDS) * WINDOW_SECONDS
    slug = f"btc-updown-5m-{window_start}"

    try:
        response = session.get(
            f"{GAMMA_URL}/events/slug/{slug}",
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        event = response.json()

        markets = event.get("markets", []) if isinstance(event, dict) else []
        if not markets:
            return {
                "connected": False, "slug": slug, "question": "Mercado no encontrado",
                "up": None, "down": None, "up_bid": None, "down_bid": None,
                "status": "NO DISPONIBLE",
                "error": "Gamma no devolviÃ³ el mercado activo."
            }

        market = markets[0]
        outcomes = parse_json_list(market.get("outcomes"))
        token_ids = parse_json_list(market.get("clobTokenIds"))

        # Polymarket suele ordenar los resultados como Up, Down.
        up_index = next((i for i, x in enumerate(outcomes) if str(x).lower() == "up"), 0)
        down_index = next((i for i, x in enumerate(outcomes) if str(x).lower() == "down"), 1)

        if len(token_ids) <= max(up_index, down_index):
            raise RuntimeError("El mercado no contiene los token IDs de Up/Down.")

        up_token = str(token_ids[up_index])
        down_token = str(token_ids[down_index])

        def clob_price(token_id, side):
            r = session.get(
                f"{CLOB_URL}/price",
                params={"token_id": token_id, "side": side},
                timeout=REQUEST_TIMEOUT,
            )
            r.raise_for_status()
            return safe_float(r.json().get("price"), None)

        # BUY representa el mejor precio de compra (ask) de cada outcome.
        # SELL representa el mejor precio de venta (bid).
        up_ask = clob_price(up_token, "BUY")
        down_ask = clob_price(down_token, "BUY")
        up_bid = clob_price(up_token, "SELL")
        down_bid = clob_price(down_token, "SELL")

        return {
            "connected": True,
            "slug": slug,
            "question": market.get("question") or event.get("title") or "Bitcoin Up or Down - 5m",
            "up": round(up_ask * 100, 2) if up_ask is not None else None,
            "down": round(down_ask * 100, 2) if down_ask is not None else None,
            "up_bid": round(up_bid * 100, 2) if up_bid is not None else None,
            "down_bid": round(down_bid * 100, 2) if down_bid is not None else None,
            "status": market.get("active") and "ABIERTO" or "NO ACTIVO",
            "end_date": market.get("endDate"),
            "error": None,
        }

    except Exception as exc:
        print("ERROR POLYMARKET:", repr(exc))
        return {
            "connected": False, "slug": slug, "question": "No se pudo consultar el mercado",
            "up": None, "down": None, "up_bid": None, "down_bid": None,
            "status": "ERROR", "error": str(exc)
        }


# ==========================================================
# CONSTRUIR DASHBOARD
# ==========================================================
def build_dashboard():
    candles = get_candles(5)
    if len(candles) < 35:
        return {"error": "Kraken no devolviÃ³ suficientes velas de 5 minutos. Intenta actualizar."}

    closed = candles[:-1]
    closes = [c["close"] for c in closed]
    e5, e13, e21 = ema(closes, 5), ema(closes, 13), ema(closes, 21)
    value_rsi = rsi(closes)
    value_macd = macd(closes)
    doji_info = analyze_doji(candles)
    pattern_name, pattern_direction = candle_pattern(candles)

    avg_vol = (
        sum(c["volume"] for c in closed[-21:-1]) / 20
        if len(closed) > 21 else 0
    )
    last_vol = closed[-1]["volume"] if closed else 0

    indicator_data = {
        "ema5": round(e5[-1], 2) if e5 else None,
        "ema13": round(e13[-1], 2) if e13 else None,
        "ema21": round(e21[-1], 2) if e21 else None,
        "rsi": value_rsi,
        "macd": value_macd,
        "momentum": round((closes[-1] - closes[-6]) / closes[-6] * 100, 5)
                    if len(closes) > 6 and closes[-6] else 0,
        "volume": "ALTO" if avg_vol and last_vol > avg_vol * 1.8
                  else "BAJO" if avg_vol and last_vol < avg_vol * 0.6
                  else "NORMAL",
    }

    signal = fixed_signal(candles, indicator_data, doji_info)
    strength = 0.0
    if e5 and e21 and e21[-1]:
        strength = round(min(abs(e5[-1] - e21[-1]) / e21[-1] * 2000, 100), 1)

    recent = closed[-60:]
    lows = sorted(c["low"] for c in recent)
    highs = sorted(c["high"] for c in recent)
    ranges = [c["high"] - c["low"] for c in closed[-15:]]
    avg_range = sum(ranges) / len(ranges) if ranges else 0
    direction = 1 if indicator_data["momentum"] >= 0 else -1
    current_price = candles[-1]["close"]
    chart_candles = candles[-100:]

    def line(series):
        return (
            [None] * max(0, len(chart_candles) - len(series[-len(chart_candles):]))
            + [round(v, 2) if v is not None else None
               for v in series[-len(chart_candles):]]
        )

    remaining = WINDOW_SECONDS - (int(time.time()) % WINDOW_SECONDS)
    pm = get_polymarket_market()

    return {
        "price": round(current_price, 2),
        "signal": signal,
        "strength": strength,
        "indicators": indicator_data,
        "doji": doji_info,
        "pattern": {"name": pattern_name, "direction": pattern_direction},
        "levels": {
            "support1": round(lows[0], 2),
            "support2": round(lows[min(3, len(lows)-1)], 2),
            "resistance1": round(highs[-1], 2),
            "resistance2": round(highs[max(0, len(highs)-4)], 2),
        },
        "projections": {
            "conservative": round(current_price + direction * avg_range * 0.5, 2),
            "average": round(current_price + direction * avg_range, 2),
            "optimistic": round(current_price + direction * avg_range * 1.5, 2),
        },
        "timeframes": {"1M": trend_for(1), "5M": trend_for(5), "15M": trend_for(15)},
        "ohlc": {key: round(candles[-1][key], 2) for key in ("open", "high", "low", "close")},
        "candles": chart_candles,
        "ema5_series": line(ema([c["close"] for c in candles], 5)),
        "ema13_series": line(ema([c["close"] for c in candles], 13)),
        "ema21_series": line(ema([c["close"] for c in candles], 21)),
        "remaining": f"{remaining // 60:02d}:{remaining % 60:02d}",
        "updated": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
        "polymarket": pm,
    }


# ==========================================================
# HTML DASHBOARD
# ==========================================================
HTML = r"""
<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Polymarket BTC 5M Signal Bot</title>
<script src="https://unpkg.com/lightweight-charts@4.2.2/dist/lightweight-charts.standalone.production.js"></script>
<style>
*{box-sizing:border-box}
body{margin:0;padding:10px;background:#050a12;color:#f4f7fb;font-family:Arial,sans-serif}
.container{max-width:1450px;margin:auto}
.panel{background:#101b2c;border:1px solid #29415d;border-radius:13px;padding:15px;margin-bottom:11px}
.header{font-size:22px;font-weight:bold;color:#45b5ff}
.sub{color:#00e6a0;font-size:13px;margin-top:8px}
.grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px}
.metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:9px}
.metric{background:#17253a;border:1px solid #263b55;border-radius:10px;padding:13px;min-width:0}
.label{color:#91a9c7;font-size:13px}
.metric strong{display:block;font-size:18px;margin-top:8px;overflow-wrap:anywhere}
.title{font-size:17px;font-weight:bold;margin-bottom:12px}
.signal{text-align:center;font-size:34px;font-weight:bold;margin:14px}
.up,.bull{color:#00efa0}.down,.bear{color:#ff526b}.wait,.neutral{color:#ffd34e}
.row{display:flex;justify-content:space-between;gap:8px;padding:8px 0;border-bottom:1px solid #26364c;overflow-wrap:anywhere}
#chart{height:330px;width:100%}
.statusbox{border:1px solid currentColor;border-radius:9px;padding:12px;margin-top:10px;font-weight:bold}
.conclusion{color:#00efa0;border-color:#00efa0;box-shadow:0 0 10px #00a96b}
.outcomes{display:grid;grid-template-columns:1fr 1fr;gap:9px;margin-top:12px}
.outcome{padding:14px;border-radius:10px;text-align:center;font-size:20px;font-weight:bold}
.yes{background:#063b2b;border:1px solid #00efa0;color:#00efa0}
.no{background:#421522;border:1px solid #ff526b;color:#ff526b}
.footer{text-align:center;color:#8499b6;font-size:12px;padding:15px}
@media(max-width:800px){.grid{grid-template-columns:1fr}.metrics{grid-template-columns:repeat(2,minmax(0,1fr))}#chart{height:290px}}
</style>
</head>
<body>
<main class="container">
<section class="panel">
<div class="header">â¿ POLYMARKET BTC 5 MIN BOT</div>
<div class="sub" id="connection">â CONECTANDO A KRAKEN...</div>
</section>

<section class="grid">
<div class="panel">
<div class="title">SEÃAL ACTUAL (5 MIN)</div>
<div class="label">DirecciÃ³n del mercado</div>
<div id="direction" class="signal wait">ESPERAR</div>
<div id="probability" class="signal">50%</div>
<div class="row"><span>Precio BTC/USD</span><b id="price">--</b></div>
<div class="row"><span>Fuerza tÃ©cnica</span><b id="strength">--</b></div>
<div class="row"><span>Tiempo restante</span><b id="remaining">--</b></div>
<p id="reason">Analizando...</p>
</div>

<div class="panel">
<div class="title">BTC/USD â VELAS DE 5 MINUTOS</div>
<div id="chart"></div>
</div>

<div class="panel">
<div class="title">ANÃLISIS DE DOJI</div>
<div id="doji-status" class="wait">ANALIZANDO</div>
<div id="doji-box" class="statusbox neutral">Esperando patrÃ³n...</div>
<div class="title" style="margin-top:18px">PATRÃN DE VELA</div>
<b id="pattern">--</b>
</div>
</section>

<section class="panel">
<div class="title">INDICADORES TÃCNICOS</div>
<div class="metrics">
<div class="metric"><span class="label">EMA 5</span><strong id="ema5">--</strong></div>
<div class="metric"><span class="label">EMA 13</span><strong id="ema13">--</strong></div>
<div class="metric"><span class="label">EMA 21</span><strong id="ema21">--</strong></div>
<div class="metric"><span class="label">RSI (14)</span><strong id="rsi">--</strong></div>
<div class="metric"><span class="label">MACD</span><strong id="macd">--</strong></div>
<div class="metric"><span class="label">MOMENTUM</span><strong id="momentum">--</strong></div>
<div class="metric"><span class="label">VOLUMEN</span><strong id="volume">--</strong></div>
<div class="metric"><span class="label">FUERZA</span><strong id="strength2">--</strong></div>
</div>
</section>

<section class="panel">
<div class="title">MERCADO POLYMARKET BTC UP / DOWN â 5M</div>
<div id="pm-connection" class="sub">â CONECTANDO A POLYMARKET...</div>
<p id="pm-question">Buscando mercado actual...</p>
<div class="outcomes">
<div class="outcome yes">â² UP / SUBE<br><span id="pm-up">--</span></div>
<div class="outcome no">â¼ DOWN / BAJA<br><span id="pm-down">--</span></div>
</div>
<div class="row"><span>UP BID</span><b id="pm-upbid">--</b></div>
<div class="row"><span>DOWN BID</span><b id="pm-downbid">--</b></div>
<div class="row"><span>Slug del mercado</span><b id="pm-slug">--</b></div>
<div class="row"><span>Estado</span><b id="pm-status">--</b></div>
</section>

<section class="panel">
<div class="title">PROYECCIÃN TÃCNICA (NO GARANTIZADA)</div>
<div class="metrics">
<div class="metric"><span class="label">CONSERVADORA</span><strong id="conservative">--</strong></div>
<div class="metric"><span class="label">PROMEDIO</span><strong id="average">--</strong></div>
<div class="metric"><span class="label">AMPLIA</span><strong id="optimistic">--</strong></div>
<div class="metric"><span class="label">PRECIO ACTUAL</span><strong id="estimated">--</strong></div>
</div>
</section>

<section class="panel">
<div class="title">OHLC â VELA EN FORMACIÃN (5M)</div>
<div class="metrics">
<div class="metric"><span class="label">OPEN</span><strong id="open">--</strong></div>
<div class="metric"><span class="label">HIGH</span><strong id="high">--</strong></div>
<div class="metric"><span class="label">LOW</span><strong id="low">--</strong></div>
<div class="metric"><span class="label">CLOSE</span><strong id="close">--</strong></div>
</div>
</section>

<section class="panel">
<div class="title">ANÃLISIS MULTI-TIEMPO</div>
<div class="metrics">
<div class="metric"><span class="label">1 MINUTO</span><strong id="tf1">--</strong></div>
<div class="metric"><span class="label">5 MINUTOS</span><strong id="tf5">--</strong></div>
<div class="metric"><span class="label">15 MINUTOS</span><strong id="tf15">--</strong></div>
</div>
</section>

<section class="panel">
<div class="title">SOPORTES Y RESISTENCIAS</div>
<div class="row"><span>Resistencia 2</span><b id="resistance2">--</b></div>
<div class="row"><span>Resistencia 1</span><b id="resistance1">--</b></div>
<div class="row"><span>Soporte 1</span><b id="support1">--</b></div>
<div class="row"><span>Soporte 2</span><b id="support2">--</b></div>
</section>

<section class="panel conclusion">
<div class="title">CONCLUSIÃN DEL ANÃLISIS</div>
<b id="conclusion">Analizando...</b>
</section>

<section class="panel" style="text-align:center;font-size:20px;font-weight:bold">
SEÃAL FINAL (5M): <span id="finaldirection" class="wait">ESPERAR</span>
â <span id="finalprob">50%</span>
</section>

<div class="footer">
DATOS DE KRAKEN + MERCADO EN VIVO DE POLYMARKET<br>
SOLO SEÃALES â¢ SIN COMPRAS NI VENTAS AUTOMÃTICAS<br>
El porcentaje de seÃ±al es un puntaje heurÃ­stico, no una probabilidad estadÃ­stica validada.
Los precios UP/DOWN son cotizaciones del mercado, no una predicciÃ³n garantizada.<br>
<span id="updated"></span>
</div>
</main>

<script>
const el = id => document.getElementById(id);
const money = value => value === null || value === undefined ? "--" :
    "$" + Number(value).toLocaleString("en-US",{minimumFractionDigits:2,maximumFractionDigits:2});
const set = (id,value) => { if(el(id)) el(id).textContent =
    value === null || value === undefined ? "--" : value; };
const cls = d => (d==="SUBE"||d==="ALCISTA") ? "up" :
    (d==="BAJA"||d==="BAJISTA") ? "down" : "wait";

const chart = LightweightCharts.createChart(el("chart"),{
    width:el("chart").clientWidth,height:330,
    layout:{background:{color:"#101b2c"},textColor:"#a9bfd9"},
    grid:{vertLines:{color:"#26384f"},horzLines:{color:"#26384f"}},
    timeScale:{timeVisible:true}
});
const candlesSeries = chart.addCandlestickSeries({
    upColor:"#00e69a",downColor:"#ff526b",
    borderUpColor:"#00e69a",borderDownColor:"#ff526b",
    wickUpColor:"#00e69a",wickDownColor:"#ff526b"
});
const l5=chart.addLineSeries({color:"#00e69a",lineWidth:1});
const l13=chart.addLineSeries({color:"#ffc857",lineWidth:1});
const l21=chart.addLineSeries({color:"#ff526b",lineWidth:1});
window.addEventListener("resize",()=>chart.applyOptions({width:el("chart").clientWidth}));

function lineData(candles,values){
    return candles.map((c,i)=>values[i]===null||values[i]===undefined?null:
        {time:c.time,value:values[i]}).filter(Boolean);
}

async function refresh(){
    try{
        const response=await fetch("/api/data",{cache:"no-store"});
        if(!response.ok) throw Error("HTTP "+response.status);
        const data=await response.json();
        if(data.error) throw Error(data.error);
        const s=data.signal,ind=data.indicators,pm=data.polymarket;

        set("connection","â CONECTADO A KRAKEN");
        el("connection").style.color="#00e6a0";
        set("direction",s.direction);el("direction").className="signal "+cls(s.direction);
        set("probability",s.probability+"%");
        set("price",money(data.price));set("strength",data.strength+"%");
        set("strength2",data.strength+"%");set("remaining",data.remaining);
        set("reason",s.reason);

        ["ema5","ema13","ema21"].forEach(k=>set(k,money(ind[k])));
        set("rsi",ind.rsi);set("macd",ind.macd);
        set("momentum",ind.momentum+"%");set("volume",ind.volume);

        set("doji-status",data.doji.status);
        el("doji-status").className=cls(data.doji.direction);
        set("doji-box",data.doji.description);
        el("doji-box").className="statusbox "+
            (data.doji.direction==="ALCISTA"?"bull":
             data.doji.direction==="BAJISTA"?"bear":"neutral");
        set("pattern",data.pattern.name);

        ["conservative","average","optimistic"].forEach(k=>set(k,money(data.projections[k])));
        set("estimated",money(data.price));
        ["open","high","low","close"].forEach(k=>set(k,money(data.ohlc[k])));
        set("tf1",data.timeframes["1M"]);set("tf5",data.timeframes["5M"]);
        set("tf15",data.timeframes["15M"]);
        ["support1","support2","resistance1","resistance2"].forEach(k=>set(k,money(data.levels[k])));
        set("conclusion",s.reason);
        set("finaldirection",s.direction);el("finaldirection").className=cls(s.direction);
        set("finalprob",s.probability+"%");

        candlesSeries.setData(data.candles.map(c=>({
            time:c.time,open:c.open,high:c.high,low:c.low,close:c.close
        })));
        l5.setData(lineData(data.candles,data.ema5_series));
        l13.setData(lineData(data.candles,data.ema13_series));
        l21.setData(lineData(data.candles,data.ema21_series));
        chart.timeScale().fitContent();

        if(pm && pm.connected){
            set("pm-connection","â CONECTADO A POLYMARKET");
            el("pm-connection").style.color="#00e6a0";
            set("pm-question",pm.question);
            set("pm-up",pm.up===null?"--":pm.up+"Â¢ / "+pm.up+"%");
            set("pm-down",pm.down===null?"--":pm.down+"Â¢ / "+pm.down+"%");
            set("pm-upbid",pm.up_bid===null?"--":pm.up_bid+"Â¢");
            set("pm-downbid",pm.down_bid===null?"--":pm.down_bid+"Â¢");
            set("pm-slug",pm.slug);set("pm-status",pm.status);
        }else{
            set("pm-connection","â POLYMARKET NO DISPONIBLE: "+(pm.error||"sin datos"));
            el("pm-connection").style.color="#ff526b";
            set("pm-question",pm.question);set("pm-up","--");set("pm-down","--");
            set("pm-upbid","--");set("pm-downbid","--");set("pm-slug",pm.slug);
            set("pm-status",pm.status);
        }
        set("updated","Ãltima actualizaciÃ³n: "+data.updated);
    }catch(error){
        console.error(error);
        set("connection","â ERROR KRAKEN: "+error.message);
        el("connection").style.color="#ff526b";
    }
}
refresh();
setInterval(refresh,10000);
</script>
</body>
</html>
"""


# ==========================================================
# RUTAS FLASK
# ==========================================================
@app.route("/")
def home():
    return render_template_string(HTML)


@app.route("/api/data")
def api_data():
    now = time.time()
    with _cache_lock:
        if _cache["data"] is not None and now - _cache["updated"] < REFRESH_CACHE_SECONDS:
            return jsonify(_cache["data"])

    data = build_dashboard()
    if "error" not in data:
        with _cache_lock:
            _cache["data"] = data
            _cache["updated"] = now
    return jsonify(data)
    
@app.route("/health")
def health():
    return jsonify({"status": "ok", "app": "POLYMARKET BTC 5M SIGNAL BOT"})


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    app.run(host="0.0.0.0", port=port)

    
