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
    # Recalcular en cada actualizaciÃ³n. Antes se congelaba la seÃ±al
    # durante los 5 minutos completos, aunque los indicadores cambiaran.
    return make_signal(candles, indicators, doji_info)


# ==========================================================
# POLYMARKET: MERCADO BTC UP/DOWN 5M
# El slug se forma con el inicio de la ventana UTC de 5 minutos.
# ==========================================================
def get_polymarket_market():
    """Obtiene el mercado BTC Up/Down de 5m y cotizaciones reales del libro."""
    now = int(time.time())
    window_start = (now // WINDOW_SECONDS) * WINDOW_SECONDS
    slug = f"btc-updown-5m-{window_start}"

    def book_quote(token_id):
        r = session.get(
            f"{CLOB_URL}/book",
            params={"token_id": token_id},
            timeout=REQUEST_TIMEOUT,
        )
        r.raise_for_status()
        book = r.json()
        bids = [safe_float(x.get("price"), None) for x in book.get("bids", [])]
        asks = [safe_float(x.get("price"), None) for x in book.get("asks", [])]
        bids = [x for x in bids if x is not None and 0 <= x <= 1]
        asks = [x for x in asks if x is not None and 0 <= x <= 1]
        best_bid = max(bids) if bids else None
        best_ask = min(asks) if asks else None

        # No presentar precios cruzados como si fueran una cotizaciÃ³n vÃ¡lida.
        if best_bid is not None and best_ask is not None and best_bid <= best_ask:
            mark = (best_bid + best_ask) / 2
            quote_status = "OK"
        elif best_ask is not None and best_bid is None:
            mark, quote_status = best_ask, "SOLO ASK"
        elif best_bid is not None and best_ask is None:
            mark, quote_status = best_bid, "SOLO BID"
        elif best_bid is not None and best_ask is not None:
            mark, quote_status = None, "SPREAD INCONSISTENTE"
        else:
            mark, quote_status = None, "SIN LIQUIDEZ"

        return {
            "bid": best_bid,
            "ask": best_ask,
            "mark": mark,
            "quote_status": quote_status,
        }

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
                "connected": False, "slug": slug,
                "question": "Mercado de 5 minutos no encontrado",
                "up": None, "down": None,
                "up_bid": None, "up_ask": None,
                "down_bid": None, "down_ask": None,
                "status": "NO DISPONIBLE",
                "error": "Gamma no devolviÃ³ el mercado de esta ventana.",
            }

        market = markets[0]
        outcomes = parse_json_list(market.get("outcomes"))
        token_ids = parse_json_list(market.get("clobTokenIds"))
        normalized = [str(x).strip().lower() for x in outcomes]
        try:
            up_index = normalized.index("up")
            down_index = normalized.index("down")
        except ValueError:
            raise RuntimeError(f"Resultados inesperados en el mercado: {outcomes}")

        if len(token_ids) <= max(up_index, down_index):
            raise RuntimeError("El mercado no contiene los token IDs de Up y Down.")

        up_book = book_quote(str(token_ids[up_index]))
        down_book = book_quote(str(token_ids[down_index]))

        active = bool(market.get("active")) and not bool(market.get("closed"))
        quote_statuses = {up_book["quote_status"], down_book["quote_status"]}
        if "SPREAD INCONSISTENTE" in quote_statuses:
            status = "COTIZACIÃN INCONSISTENTE"
        elif "SIN LIQUIDEZ" in quote_statuses:
            status = "LIQUIDEZ INSUFICIENTE"
        else:
            status = "ABIERTO" if active else "NO ACTIVO"

        def cents(value):
            return round(value * 100, 2) if value is not None else None

        return {
            "connected": True,
            "slug": slug,
            "question": market.get("question") or event.get("title") or "Bitcoin Up or Down - 5m",
            # Precio de referencia = punto medio bid/ask cuando existe un spread vÃ¡lido.
            "up": cents(up_book["mark"]),
            "down": cents(down_book["mark"]),
            "up_bid": cents(up_book["bid"]),
            "up_ask": cents(up_book["ask"]),
            "down_bid": cents(down_book["bid"]),
            "down_ask": cents(down_book["ask"]),
            "up_quote_status": up_book["quote_status"],
            "down_quote_status": down_book["quote_status"],
            "status": status,
            "end_date": market.get("endDate"),
            "error": None,
        }

    except Exception as exc:
        print("ERROR POLYMARKET:", repr(exc))
        return {
            "connected": False, "slug": slug,
            "question": "No se pudo consultar el mercado",
            "up": None, "down": None,
            "up_bid": None, "up_ask": None,
            "down_bid": None, "down_ask": None,
            "status": "ERROR", "error": str(exc),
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
    current_price = candles[-1]["close"]
    # Niveles cercanos al precio actual, ordenados correctamente:
    # R1/R2 por encima y S1/S2 por debajo.
    lows = sorted({round(c["low"], 2) for c in recent if c["low"] < current_price})
    highs = sorted({round(c["high"], 2) for c in recent if c["high"] > current_price})
    supports = sorted(lows, reverse=True)
    resistances = sorted(highs)
    support1 = supports[0] if supports else None
    support2 = supports[1] if len(supports) > 1 else support1
    resistance1 = resistances[0] if resistances else None
    resistance2 = resistances[1] if len(resistances) > 1 else resistance1

    ranges = [c["high"] - c["low"] for c in closed[-15:]]
    avg_range = sum(ranges) / len(ranges) if ranges else 0
    direction = 1 if signal["direction"] == "SUBE" else -1 if signal["direction"] == "BAJA" else (1 if indicator_data["momentum"] >= 0 else -1)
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
            "support1": support1,
            "support2": support2,
            "resistance1": resistance1,
            "resistance2": resistance2,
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
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#050812">
<title>Polymarket BTC 5 Min Bot PRO</title>
<script src="https://unpkg.com/lightweight-charts@4.2.2/dist/lightweight-charts.standalone.production.js"></script>
<style>
:root{--bg:#050812;--panel:#0d1729;--panel2:#14223a;--line:#263c5c;--text:#f4f7ff;--muted:#91a7c6;--green:#00efa0;--red:#ff526b;--yellow:#ffd34e;--blue:#28baff;--purple:#a65cff}
*{box-sizing:border-box}html,body{width:100%;max-width:100%;overflow-x:hidden}body{margin:0;padding:12px;background:radial-gradient(ellipse at top,#101b35 0,#050812 55%);color:var(--text);font-family:Arial,Helvetica,sans-serif}
.container{max-width:1500px;margin:auto}.panel{background:linear-gradient(145deg,rgba(18,30,52,.98),rgba(8,15,28,.98));border:1px solid var(--line);border-radius:17px;padding:15px;margin-bottom:12px;box-shadow:0 5px 22px #0007,inset 0 1px #ffffff08;min-width:0}
.header{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}.brand{font-size:clamp(20px,3vw,30px);font-weight:900;color:var(--blue);letter-spacing:.3px}.subtitle{color:var(--muted);font-size:13px;margin-top:5px}.live{color:var(--green);font-weight:800;border:1px solid #00efa077;border-radius:30px;padding:8px 12px;white-space:nowrap}
.topgrid{display:grid;grid-template-columns:1fr 1.25fr .8fr;gap:12px}.main-grid{display:grid;grid-template-columns:minmax(0,1.8fr) minmax(260px,.8fr);gap:12px}.panel-title{font-weight:900;font-size:17px;margin-bottom:12px;letter-spacing:.2px}.muted{color:var(--muted)}.big-price{font-size:clamp(25px,4vw,36px);font-weight:900;margin-top:7px}.up{color:var(--green)}.down{color:var(--red)}.wait{color:var(--yellow)}
.outcomes{display:grid;grid-template-columns:1fr 1fr;gap:9px}.outcome{border-radius:13px;padding:13px 8px;text-align:center;font-weight:900;font-size:clamp(17px,2vw,23px)}.yes{background:linear-gradient(145deg,#073c2d,#071c1a);border:1px solid var(--green);color:var(--green);box-shadow:0 0 15px #00efa022}.no{background:linear-gradient(145deg,#451624,#21101a);border:1px solid var(--red);color:var(--red);box-shadow:0 0 15px #ff526b22}.outcome small{display:block;font-size:12px;margin-top:5px;color:#e5eaf5}
.countdown{text-align:center;font-size:clamp(28px,4vw,38px);font-weight:900;margin:8px 0}.bar{height:10px;background:#28344c;border-radius:20px;overflow:hidden}.bar span{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--purple),#e13cff);border-radius:20px;transition:width .4s}
#chart{height:340px;width:100%}.chart-legend{font-size:12px;color:var(--muted);margin:0 0 8px}.side-stack{display:grid;gap:12px;align-content:start}.signal-card{text-align:center}.signal-word{font-size:clamp(38px,5vw,56px);font-weight:1000;margin:8px 0}.prob{font-size:18px;font-weight:900;border:1px solid currentColor;border-radius:30px;padding:8px}.strength-value{font-size:24px;font-weight:900}.meter{display:flex;gap:5px;margin-top:9px}.meter i{height:12px;flex:1;background:#26364d;border-radius:5px}.meter i.active{background:var(--green);box-shadow:0 0 8px #00efa055}.metric-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:9px}.metric{background:var(--panel2);border:1px solid #2b4263;border-radius:12px;padding:12px;min-width:0}.metric span{display:block;color:var(--muted);font-size:12px}.metric strong{display:block;font-size:clamp(16px,2vw,21px);margin-top:7px;overflow-wrap:anywhere}.mini-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:9px}.tf{border-radius:12px;padding:12px;text-align:center;background:#14223a;border:1px solid #2b4263}.tf strong{display:block;font-size:20px;margin-top:6px}.row{display:flex;justify-content:space-between;gap:12px;padding:9px 0;border-bottom:1px solid #2a3a53}.row:last-child{border-bottom:0}.row b{text-align:right;overflow-wrap:anywhere}.statusbox{border:1px solid var(--yellow);border-radius:12px;padding:12px;color:var(--yellow);background:#342b0c33}.conclusion{border-color:var(--green);box-shadow:0 0 16px #00efa033}.final{display:flex;justify-content:center;align-items:center;gap:12px;flex-wrap:wrap;text-align:center;font-size:clamp(19px,3vw,28px);font-weight:900}.final-badge{padding:8px 22px;border-radius:12px;border:1px solid currentColor;font-size:clamp(23px,4vw,36px)}.footer{text-align:center;color:var(--muted);font-size:12px;line-height:1.7;padding:15px}.connection{font-size:12px;color:var(--green);margin-top:6px;overflow-wrap:anywhere}
@media(max-width:900px){.topgrid{grid-template-columns:1fr 1fr}.topgrid .market-card{grid-column:1/-1;grid-row:2}.main-grid{grid-template-columns:1fr}.side-stack{grid-template-columns:1fr 1fr}.side-stack .signal-card{grid-column:1/-1}.metric-grid{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:520px){body{padding:7px}.panel{padding:12px;border-radius:14px}.topgrid{grid-template-columns:1fr 1fr;gap:8px}.topgrid .market-card{grid-column:1/-1;grid-row:auto}.side-stack{grid-template-columns:1fr 1fr}.side-stack .signal-card{grid-column:1/-1}#chart{height:285px}.metric-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.mini-grid{grid-template-columns:repeat(3,minmax(0,1fr))}.panel-title{font-size:15px}.row{font-size:14px}}
</style>
</head>
<body>
<main class="container">
<section class="panel header">
 <div><div class="brand">â POLYMARKET BTC 5 MIN BOT PRO</div><div class="subtitle">AnÃ¡lisis tÃ©cnico en tiempo real â¢ Mercado Polymarket UP / DOWN (5 min)</div></div>
 <div><div class="live">â EN VIVO</div><div class="connection" id="connection">Conectando a Kraken...</div></div>
</section>

<section class="topgrid">
 <div class="panel"><div class="panel-title">â¿ BTC/USD</div><div class="big-price" id="price">--</div><div id="price-change" class="muted">Precio de Kraken</div></div>
 <div class="panel market-card"><div class="panel-title">â MERCADO POLYMARKET (5 MIN)</div><div class="muted" id="pm-question">Buscando mercado activo...</div><div class="outcomes" style="margin-top:10px"><div class="outcome yes">â² UP / SUBE<strong id="pm-up">--</strong><small id="pm-upbid">Bid: -- â¢ Ask: --</small></div><div class="outcome no">â¼ DOWN / BAJA<strong id="pm-down">--</strong><small id="pm-downbid">Bid: -- â¢ Ask: --</small></div></div><div class="connection" id="pm-connection">Conectando a Polymarket...</div></div>
 <div class="panel"><div class="panel-title">â· PRÃXIMA VELA (5 MIN)</div><div class="countdown" id="remaining">--:--</div><div class="bar"><span id="timerbar"></span></div><div class="subtitle" id="marketstatus">Ventana de 5 minutos</div></div>
</section>

<section class="main-grid">
 <div class="panel"><div class="panel-title">BTC/USD â VELAS DE 5 MINUTOS</div><div class="chart-legend">ââ EMA 5 <span style="color:#ffc857">ââ EMA 13</span> <span style="color:#ff526b">ââ EMA 21</span></div><div id="chart"></div></div>
 <div class="side-stack">
  <div class="panel signal-card"><div class="panel-title">SEÃAL ACTUAL (5 MIN)</div><div id="direction" class="signal-word wait">ESPERAR</div><div id="probability" class="prob wait">Puntaje: 50%</div><div class="connection" id="reason">Analizando indicadores...</div></div>
  <div class="panel"><div class="panel-title">FUERZA TÃCNICA</div><div class="strength-value" id="strength">--</div><div class="meter" id="strength-meter"><i></i><i></i><i></i><i></i><i></i><i></i></div></div>
  <div class="panel"><div class="panel-title">TENDENCIA GENERAL</div><strong id="trend-general" class="wait">--</strong></div>
  <div class="panel"><div class="panel-title">PATRÃN DE VELA</div><strong id="pattern">--</strong><div class="subtitle" id="pattern-direction">--</div></div>
 </div>
</section>

<section class="panel"><div class="metric-grid">
 <div class="metric"><span>RSI (14)</span><strong id="rsi">--</strong></div><div class="metric"><span>MACD</span><strong id="macd">--</strong></div><div class="metric"><span>MOMENTUM</span><strong id="momentum">--</strong></div><div class="metric"><span>VOLUMEN</span><strong id="volume">--</strong></div>
 <div class="metric"><span>EMA 5</span><strong id="ema5">--</strong></div><div class="metric"><span>EMA 13</span><strong id="ema13">--</strong></div><div class="metric"><span>EMA 21</span><strong id="ema21">--</strong></div><div class="metric"><span>FUERZA</span><strong id="strength2">--</strong></div>
</div></section>

<section class="main-grid">
 <div class="panel"><div class="panel-title">ANÃLISIS MULTI-TIEMPO</div><div class="mini-grid"><div class="tf"><span class="muted">1 MIN</span><strong id="tf1">--</strong></div><div class="tf"><span class="muted">5 MIN</span><strong id="tf5">--</strong></div><div class="tf"><span class="muted">15 MIN</span><strong id="tf15">--</strong></div></div><div class="panel-title" style="margin-top:18px">ANÃLISIS DE DOJI</div><div id="doji-status" class="wait">--</div><div id="doji-box" class="statusbox" style="margin-top:8px">Esperando patrÃ³n...</div></div>
 <div class="panel"><div class="panel-title">SOPORTES Y RESISTENCIAS</div><div class="row"><span>Resistencia 2</span><b id="resistance2">--</b></div><div class="row"><span>Resistencia 1</span><b id="resistance1">--</b></div><div class="row"><span>Soporte 1</span><b id="support1">--</b></div><div class="row"><span>Soporte 2</span><b id="support2">--</b></div></div>
</section>

<section class="main-grid">
 <div class="panel"><div class="panel-title">PROYECCIÃN TÃCNICA (NO GARANTIZADA)</div><div class="metric-grid"><div class="metric"><span>Conservadora</span><strong id="conservative">--</strong></div><div class="metric"><span>Promedio</span><strong id="average">--</strong></div><div class="metric"><span>Amplia</span><strong id="optimistic">--</strong></div><div class="metric"><span>Precio actual</span><strong id="estimated">--</strong></div></div></div>
 <div class="panel"><div class="panel-title">OHLC â VELA EN FORMACIÃN</div><div class="metric-grid"><div class="metric"><span>OPEN</span><strong id="open">--</strong></div><div class="metric"><span>HIGH</span><strong id="high">--</strong></div><div class="metric"><span>LOW</span><strong id="low">--</strong></div><div class="metric"><span>CLOSE</span><strong id="close">--</strong></div></div></div>
</section>

<section class="panel conclusion"><div class="panel-title">CONCLUSIÃN DEL ANÃLISIS</div><strong id="conclusion">Analizando...</strong></section>
<section class="panel final">ð¯ SEÃAL FINAL (5 MIN): <span id="finaldirection" class="final-badge wait">ESPERAR</span><span> Puntaje: <b id="finalprob">50%</b></span></section>
<footer class="footer"><span id="connection-footer">Kraken y Polymarket</span><br>SOLO SEÃALES â¢ SIN COMPRAS NI VENTAS AUTOMÃTICAS<br>El porcentaje de seÃ±al es un puntaje tÃ©cnico heurÃ­stico, no una probabilidad estadÃ­stica validada. Los precios UP/DOWN son cotizaciones del mercado y pueden cambiar rÃ¡pidamente.<br><span id="updated"></span></footer>
</main>
<script>
const el=id=>document.getElementById(id);
const set=(id,v)=>{if(el(id))el(id).textContent=(v===null||v===undefined)?"--":v;};
const money=v=>(v===null||v===undefined)?"--":"$"+Number(v).toLocaleString("en-US",{minimumFractionDigits:2,maximumFractionDigits:2});
const tone=d=>(d==="SUBE"||d==="ALCISTA")?"up":(d==="BAJA"||d==="BAJISTA")?"down":"wait";
const chart=LightweightCharts.createChart(el("chart"),{width:el("chart").clientWidth,height:340,layout:{background:{color:"#0d1729"},textColor:"#91a7c6"},grid:{vertLines:{color:"#1e304b"},horzLines:{color:"#1e304b"}},timeScale:{timeVisible:true,secondsVisible:false},rightPriceScale:{borderColor:"#263c5c"}});
const candleSeries=chart.addCandlestickSeries({upColor:"#00efa0",downColor:"#ff526b",borderUpColor:"#00efa0",borderDownColor:"#ff526b",wickUpColor:"#00efa0",wickDownColor:"#ff526b"});
const ema5Series=chart.addLineSeries({color:"#28baff",lineWidth:2});
const ema13Series=chart.addLineSeries({color:"#ffc857",lineWidth:2});
const ema21Series=chart.addLineSeries({color:"#ff526b",lineWidth:2});
window.addEventListener("resize",()=>chart.applyOptions({width:el("chart").clientWidth}));
function lineData(candles,values){return candles.map((c,i)=>(values[i]===null||values[i]===undefined)?null:{time:c.time,value:values[i]}).filter(Boolean);}
function setTrend(id,value){set(id,value);el(id).className=tone(value);}
async function refresh(){
 try{
  const response=await fetch("/api/data",{cache:"no-store"});if(!response.ok)throw Error("HTTP "+response.status);const d=await response.json();if(d.error)throw Error(d.error);
  const s=d.signal,ind=d.indicators,pm=d.polymarket;
  set("connection","â CONECTADO A KRAKEN");set("connection-footer","â Kraken conectado â¢ "+(pm&&pm.connected?"â Polymarket conectado":"Polymarket sin conexiÃ³n"));
  set("price",money(d.price));set("price-change","BTC/USD â¢ Datos de Kraken");set("remaining",d.remaining);
  const secs=Number(d.remaining.split(":")[0])*60+Number(d.remaining.split(":")[1]);set("timerbar","");el("timerbar").style.width=((300-secs)/300*100)+"%";
  set("direction",s.direction);el("direction").className="signal-word "+tone(s.direction);set("probability","Puntaje: "+s.probability+"%");el("probability").className="prob "+tone(s.direction);set("reason",s.reason);
  set("strength",d.strength+"%");set("strength2",d.strength+"%");const bars=el("strength-meter").querySelectorAll("i");bars.forEach((b,i)=>b.classList.toggle("active",i<Math.round(d.strength/100*6)));
  set("trend-general",d.timeframes["5M"]);el("trend-general").className=tone(d.timeframes["5M"]);
  set("pattern",d.pattern.name);set("pattern-direction",d.pattern.direction);
  set("rsi",ind.rsi);set("macd",ind.macd);set("momentum",ind.momentum+"%");set("volume",ind.volume);
  ["ema5","ema13","ema21"].forEach(k=>set(k,money(ind[k])));
  setTrend("tf1",d.timeframes["1M"]);setTrend("tf5",d.timeframes["5M"]);setTrend("tf15",d.timeframes["15M"]);
  set("doji-status",d.doji.status);el("doji-status").className=tone(d.doji.direction);set("doji-box",d.doji.description);
  ["support1","support2","resistance1","resistance2"].forEach(k=>set(k,money(d.levels[k])));
  ["conservative","average","optimistic"].forEach(k=>set(k,money(d.projections[k])));set("estimated",money(d.price));
  ["open","high","low","close"].forEach(k=>set(k,money(d.ohlc[k])));
  set("conclusion",s.reason);set("finaldirection",s.direction);el("finaldirection").className="final-badge "+tone(s.direction);set("finalprob",s.probability+"%");
  candleSeries.setData(d.candles.map(c=>({time:c.time,open:c.open,high:c.high,low:c.low,close:c.close})));
  ema5Series.setData(lineData(d.candles,d.ema5_series));ema13Series.setData(lineData(d.candles,d.ema13_series));ema21Series.setData(lineData(d.candles,d.ema21_series));
  if(!window.chartLoaded){chart.timeScale().fitContent();window.chartLoaded=true;}
  if(pm&&pm.connected){set("pm-connection","â CONECTADO A POLYMARKET");set("pm-question",pm.question);set("pm-up",pm.up===null?"SIN COTIZACIÃN":pm.up.toFixed(1)+"Â¢");set("pm-down",pm.down===null?"SIN COTIZACIÃN":pm.down.toFixed(1)+"Â¢");set("pm-upbid","Bid: "+(pm.up_bid===null?"--":pm.up_bid.toFixed(1)+"Â¢")+" â¢ Ask: "+(pm.up_ask===null?"--":pm.up_ask.toFixed(1)+"Â¢"));set("pm-downbid","Bid: "+(pm.down_bid===null?"--":pm.down_bid.toFixed(1)+"Â¢")+" â¢ Ask: "+(pm.down_ask===null?"--":pm.down_ask.toFixed(1)+"Â¢"));set("marketstatus",pm.status+" â¢ "+pm.slug);el("pm-connection").style.color="var(--green)";}
  else{set("pm-connection","â POLYMARKET NO DISPONIBLE: "+((pm&&pm.error)||"sin datos"));set("pm-question",(pm&&pm.question)||"Mercado no encontrado");set("pm-up","--");set("pm-down","--");set("pm-upbid","Bid: --");set("pm-downbid","Bid: --");set("marketstatus","Reintentando conexiÃ³n...");el("pm-connection").style.color="var(--red)";}
  set("updated","Ãltima actualizaciÃ³n: "+d.updated);
 }catch(err){console.error(err);set("connection","â ERROR: "+err.message);}
}
refresh();setInterval(refresh,10000);
</script>
</body>
</html>
"""


# ==========================================================
# RUTAS FLASK
# ==========================================================
@app.after_request
def set_utf8_charset(response):
    if response.mimetype == "text/html":
        response.headers["Content-Type"] = "text/html; charset=utf-8"
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response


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
