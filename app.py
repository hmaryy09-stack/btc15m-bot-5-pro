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
DB_PATH = os.path.join(DATA_DIR, "polymarket_v21.db")

HTTP = requests.Session()
HTTP.headers.update({"User-Agent": "PolymarketBTC5M/2.2"})
REQUEST_TIMEOUT = 8
SETTLEMENT_CHECK_INTERVAL = 30
MAX_PENDING_TO_CHECK = 30

# Evita consultar Gamma para la misma señal cada 5 segundos.
_last_settlement_check = {}


# ============================================================
# UTILIDADES Y BASE DE DATOS
# ============================================================

def request_json(url, params=None):
    try:
        response = HTTP.get(url, params=params, timeout=REQUEST_TIMEOUT)
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError):
        return None


def parse_json(value, default=None):
    if default is None:
        default = []
    if isinstance(value, list):
        return value
    if not isinstance(value, str):
        return default
    try:
        parsed = json.loads(value)
        return parsed if isinstance(parsed, list) else default
    except (ValueError, TypeError):
        return default


def db_connect():
    con = sqlite3.connect(DB_PATH, timeout=20)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db_connect() as con:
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

        # Migración compatible con la base de datos V2.1.
        existing = {
            row["name"]
            for row in con.execute("PRAGMA table_info(signals)").fetchall()
        }
        migrations = {
            "entry_confirmations": "INTEGER DEFAULT 0",
            "entry_ema": "TEXT",
            "entry_rsi": "REAL",
            "entry_momentum": "REAL",
            "resolution_outcome": "TEXT",
        }
        for column, definition in migrations.items():
            if column not in existing:
                con.execute(
                    f"ALTER TABLE signals ADD COLUMN {column} {definition}"
                )


init_db()


# ============================================================
# MERCADO BTC Y DATOS DE PRECIO
# ============================================================

def btc_price():
    data = request_json(
        "https://api.kraken.com/0/public/Ticker",
        {"pair": "XBTUSD"}
    )
    try:
        ticker = next(iter(data["result"].values()))
        return float(ticker["c"][0])
    except (TypeError, KeyError, StopIteration, ValueError):
        return None


def btc_candles():
    data = request_json(
        "https://api.kraken.com/0/public/OHLC",
        {"pair": "XBTUSD", "interval": 1}
    )
    try:
        key = next(k for k in data["result"] if k != "last")
        rows = data["result"][key]

        # La última fila es la vela minuto que todavía está abierta.
        rows = rows[:-1]
        return [
            {
                "time": int(row[0]),
                "close": float(row[4]),
                "volume": float(row[6])
            }
            for row in rows[-60:]
        ]
    except (TypeError, KeyError, StopIteration, ValueError):
        return []


# ============================================================
# POLYMARKET: SLUG, GAMMA Y CLOB
# ============================================================

def interval_start(ts=None):
    ts = int(ts or time.time())
    return (ts // 300) * 300


def current_slug():
    return f"btc-updown-5m-{interval_start()}"


def market_start_from_slug(slug):
    try:
        return int(slug.rsplit("-", 1)[1])
    except (ValueError, IndexError, AttributeError):
        return None


def get_market(slug, include_closed=True):
    # El endpoint /markets/slug/{slug} permite consultar también
    # mercados cerrados y sus datos de resolución.
    market = request_json(f"{GAMMA}/markets/slug/{slug}")
    if isinstance(market, dict):
        return market

    # Fallback documentado: GET /markets?slug=...
    rows = request_json(
        f"{GAMMA}/markets",
        {"slug": slug, "closed": "any" if include_closed else "false", "limit": 1}
    )
    if isinstance(rows, list) and rows:
        return rows[0]
    return None


def market_tokens(market):
    if not market:
        return {}
    outcomes = parse_json(market.get("outcomes"))
    token_ids = parse_json(market.get("clobTokenIds"))
    result = {}
    for outcome, token_id in zip(outcomes, token_ids):
        result[str(outcome).strip().lower()] = str(token_id)
    return result


def clob_midpoint(token_id):
    if not token_id:
        return None
    data = request_json(
        f"{CLOB}/midpoint",
        {"token_id": token_id}
    )
    try:
        value = float(data["mid"])
        if 0 <= value <= 1:
            return value
    except (TypeError, KeyError, ValueError):
        pass
    return None


def market_prices(market):
    token_map = market_tokens(market)
    up_token = token_map.get("up")
    down_token = token_map.get("down")
    if not up_token or not down_token:
        return None, None
    return clob_midpoint(up_token), clob_midpoint(down_token)


# ============================================================
# INDICADORES
# ============================================================

def ema(values, period):
    if len(values) < period:
        return None
    multiplier = 2 / (period + 1)
    result = sum(values[:period]) / period
    for value in values[period:]:
        result = value * multiplier + result * (1 - multiplier)
    return result


def calculate_rsi(values, period=14):
    if len(values) <= period:
        return None
    changes = [
        values[i] - values[i - 1]
        for i in range(1, len(values))
    ]
    gains = [max(change, 0) for change in changes]
    losses = [max(-change, 0) for change in changes]
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def analyze(candle_data, up_price, down_price):
    """
    Retorna dirección candidata, puntuación técnica, confirmaciones,
    RSI, momentum y estado EMA. La puntuación NO es probabilidad.
    """
    if len(candle_data) < 20 or up_price is None or down_price is None:
        return {
            "direction": "ESPERAR",
            "score": 0,
            "confirmations": 0,
            "rsi": None,
            "momentum": None,
            "ema": "SIN DATOS",
            "data_ok": False,
        }

    closes = [item["close"] for item in candle_data]
    fast = ema(closes, 5)
    slow = ema(closes, 13)
    rsi_value = calculate_rsi(closes, 14)

    if fast is None or slow is None or rsi_value is None or closes[-4] == 0:
        return {
            "direction": "ESPERAR",
            "score": 0,
            "confirmations": 0,
            "rsi": rsi_value,
            "momentum": None,
            "ema": "SIN DATOS",
            "data_ok": False,
        }

    momentum = (closes[-1] - closes[-4]) / closes[-4] * 100
    ema_status = "ALCISTA" if fast > slow else "BAJISTA" if fast < slow else "NEUTRAL"

    votes = []

    # EMA: una confirmación direccional.
    if fast > slow:
        votes.append("SUBE")
    elif fast < slow:
        votes.append("BAJA")
    else:
        votes.append(None)

    # RSI: evita comprar una señal alcista muy sobreextendida.
    if 55 <= rsi_value <= 70:
        votes.append("SUBE")
    elif 30 <= rsi_value <= 45:
        votes.append("BAJA")
    else:
        votes.append(None)

    # Momentum.
    if momentum >= 0.015:
        votes.append("SUBE")
    elif momentum <= -0.015:
        votes.append("BAJA")
    else:
        votes.append(None)

    up_count = votes.count("SUBE")
    down_count = votes.count("BAJA")

    direction = "ESPERAR"
    confirmations = max(up_count, down_count)

    # Exigir dos votos técnicos alineados y que Polymarket acompañe.
    if up_count >= 2 and up_count > down_count and up_price >= 0.55:
        direction = "SUBE"
    elif down_count >= 2 and down_count > up_count and down_price >= 0.55:
        direction = "BAJA"

    score = 50 + confirmations * 10 if direction != "ESPERAR" else 0

    return {
        "direction": direction,
        "score": score,
        "confirmations": confirmations,
        "rsi": rsi_value,
        "momentum": momentum,
        "ema": ema_status,
        "data_ok": True,
    }


# ============================================================
# SEÑALES: REGISTRO ÚNICO Y BLOQUEO POR MERCADO
# ============================================================

def save_signal(slug, analysis, btc, up_price, down_price):
    direction = analysis["direction"]
    if direction not in ("SUBE", "BAJA") or btc is None:
        return

    market_entry = up_price if direction == "SUBE" else down_price
    if market_entry is None:
        return

    now = int(time.time())

    with db_connect() as con:
        # No reemplazar una señal ya creada para ese intervalo.
        con.execute("""
            INSERT OR IGNORE INTO signals (
                slug, direction, score, btc_entry, market_entry,
                created_at, result, entry_confirmations,
                entry_ema, entry_rsi, entry_momentum
            )
            VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?)
        """, (
            slug,
            direction,
            int(analysis["score"]),
            float(btc),
            float(market_entry),
            now,
            int(analysis["confirmations"]),
            analysis["ema"],
            analysis["rsi"],
            analysis["momentum"],
        ))


def get_signal(slug):
    with db_connect() as con:
        row = con.execute(
            "SELECT * FROM signals WHERE slug=?",
            (slug,)
        ).fetchone()
        return dict(row) if row else None


# ============================================================
# RESOLUCIÓN: SOLO RESULTADOS DEFINITIVOS DE GAMMA
# ============================================================

def definitive_winner(market):
    """
    No resuelve por movimiento de Kraken ni por precio intramercado.
    Requiere mercado cerrado y precios terminales inequívocos.
    """
    if not market or market.get("closed") is not True:
        return None

    resolution_status = str(market.get("resolutionStatus") or "").lower()
    uma_status = str(market.get("umaResolutionStatus") or "").lower()

    # Si el mercado publica un estado de resolución, debe ser resuelto.
    if resolution_status and resolution_status != "resolved":
        return None
    if uma_status and not any(word in uma_status for word in ("resolved", "settled")):
        return None

    outcomes = parse_json(market.get("outcomes"))
    prices = parse_json(market.get("outcomePrices"))

    if len(outcomes) != 2 or len(prices) != 2:
        return None

    normalized = {}
    for name, raw_price in zip(outcomes, prices):
        try:
            normalized[str(name).strip().upper()] = float(raw_price)
        except (TypeError, ValueError):
            return None

    if "UP" not in normalized or "DOWN" not in normalized:
        return None

    up = normalized["UP"]
    down = normalized["DOWN"]

    # Exigir un resultado terminal: ganador >= .99 y perdedor <= .01.
    if up >= 0.99 and down <= 0.01:
        return "SUBE"
    if down >= 0.99 and up <= 0.01:
        return "BAJA"

    return None


def settle_one(slug):
    market = get_market(slug, include_closed=True)
    winner = definitive_winner(market)
    if winner is None:
        return False

    with db_connect() as con:
        row = con.execute("""
            SELECT direction, result
            FROM signals
            WHERE slug=?
        """, (slug,)).fetchone()

        if not row or row["result"] != "PENDING":
            return False

        result = "WIN" if row["direction"] == winner else "LOSS"

        con.execute("""
            UPDATE signals
            SET result=?,
                resolution_outcome=?,
                resolved_at=?
            WHERE slug=? AND result='PENDING'
        """, (result, winner, int(time.time()), slug))

    return True


def settle_pending():
    now = int(time.time())

    with db_connect() as con:
        rows = con.execute("""
            SELECT slug, created_at
            FROM signals
            WHERE result='PENDING'
              AND direction IN ('SUBE','BAJA')
            ORDER BY created_at ASC
            LIMIT ?
        """, (MAX_PENDING_TO_CHECK,)).fetchall()

    for row in rows:
        slug = row["slug"]
        start = market_start_from_slug(slug)

        if start is None or now < start + 300:
            continue

        last_checked = _last_settlement_check.get(slug, 0)
        if now - last_checked < SETTLEMENT_CHECK_INTERVAL:
            continue

        _last_settlement_check[slug] = now

        try:
            settle_one(slug)
        except Exception:
            # Mantener PENDING si Gamma no responde o los datos no son definitivos.
            continue


# ============================================================
# ESTADÍSTICAS E HISTORIAL
# ============================================================

def statistics():
    with db_connect() as con:
        total = con.execute("""
            SELECT COUNT(*) FROM signals
            WHERE result IN ('WIN','LOSS')
        """).fetchone()[0]

        wins = con.execute("""
            SELECT COUNT(*) FROM signals WHERE result='WIN'
        """).fetchone()[0]

        losses = con.execute("""
            SELECT COUNT(*) FROM signals WHERE result='LOSS'
        """).fetchone()[0]

        pending = con.execute("""
            SELECT COUNT(*) FROM signals
            WHERE result='PENDING'
              AND direction IN ('SUBE','BAJA')
        """).fetchone()[0]

        recent_rows = con.execute("""
            SELECT slug, direction, score, result, created_at,
                   entry_confirmations, entry_ema, entry_rsi,
                   entry_momentum, resolution_outcome
            FROM signals
            WHERE direction IN ('SUBE','BAJA')
            ORDER BY created_at DESC
            LIMIT 20
        """).fetchall()

    accuracy = round((wins / total) * 100, 1) if total else 0.0

    return {
        "total": total,
        "wins": wins,
        "losses": losses,
        "pending": pending,
        "accuracy": accuracy,
        "recent": [dict(row) for row in recent_rows],
    }


# ============================================================
# PRESENTACIÓN
# ============================================================

HTML = r"""
<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="10">
<title>POLYMARKET BTC 5M PRO V2.2</title>
<style>
:root{--bg:#05030d;--card:#0b0820;--line:#38256d;--txt:#f8f7ff;--muted:#a8a1c5;--g:#22ff9a;--r:#ff3f78;--p:#9d5cff}
*{box-sizing:border-box}
body{margin:0;background:radial-gradient(circle at 50% 0,#21104b,#05030d 65%);color:var(--txt);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif}
.wrap{width:min(700px,calc(100% - 14px));margin:auto;padding:12px 0 25px}
.card{background:linear-gradient(145deg,#100b26,#080615);border:1px solid var(--line);border-radius:17px;padding:15px;margin-bottom:10px}
.head{display:flex;justify-content:space-between;align-items:center}
.brand{font-size:19px;font-weight:950}
.small{color:var(--muted);font-size:11px}
.live{color:var(--g);font-weight:900;text-align:right}
.label{font-size:11px;font-weight:900;color:#bfb6df;letter-spacing:1px}
.main{background:#0b0820;border:1px solid #4a2b91;border-radius:15px;padding:17px;margin-top:12px}
.signal{display:flex;justify-content:space-between;align-items:center;gap:8px}
.dir,.prob{font-size:36px;font-weight:950}
.up{color:var(--g)}.down{color:var(--r)}.purple{color:var(--p)}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:9px}
.metric{background:#090718;border:1px solid #2c2250;border-radius:12px;padding:12px;margin-top:10px}
.value{font-size:22px;font-weight:900;margin-top:5px;overflow-wrap:anywhere}
.bars{display:grid;grid-template-columns:repeat(3,1fr);gap:6px;margin:10px 0}
.bar{height:8px;border-radius:10px;background:#29233c}
.on{background:var(--g);box-shadow:0 0 10px #22ff9a66}
.alert{padding:12px;border-radius:12px;background:#0b1820;border:1px solid #1d9d7a;font-size:12px;margin-top:10px}
.bad{background:#210a18;border-color:#a52d55}
.kbar{height:12px;background:#29233c;border-radius:10px;display:flex;overflow:hidden;margin:12px 0}
.kg{background:var(--g)}.kr{background:var(--r)}
.kl{display:flex;justify-content:space-between;font-weight:900;font-size:13px;gap:8px}
.radar{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px}
.r{padding:12px;background:#090718;border:1px solid #2b2150;border-radius:11px;min-width:0}
.r b{display:block;margin-top:5px;overflow-wrap:anywhere}
.stat{text-align:center}.stat .value{font-size:27px}
table{width:100%;border-collapse:collapse;font-size:11px;margin-top:12px}
td,th{padding:10px 5px;border-bottom:1px solid #292044;text-align:left}
th{color:var(--muted)}
.win{color:var(--g);font-weight:bold}.loss{color:var(--r);font-weight:bold}.pending{color:#ffc857;font-weight:bold}
.footer{text-align:center;font-size:10px;color:#70698b;margin-top:15px;line-height:1.6}
@media(max-width:450px){.dir,.prob{font-size:29px}.value{font-size:19px}}
</style>
</head>
<body>
<div class="wrap">

<div class="card head">
  <div>
    <div class="brand">₿ BTC • 5 MIN PRO</div>
    <div class="small">POLYMARKET • V2.2</div>
  </div>
  <div class="live">🟢 EN VIVO<br>{{ ny }}</div>
</div>

<div class="card">
  <div class="label">SEÑAL PRINCIPAL</div>
  <div class="main">
    <div class="signal">
      <div>
        <div class="dir {{ 'up' if direction=='SUBE' else 'down' if direction=='BAJA' else 'purple' }}">{{ direction }}</div>
        <div class="small">{{ lock_text }}</div>
      </div>
      <div class="prob {{ 'up' if direction=='SUBE' else 'down' if direction=='BAJA' else 'purple' }}">{{ score }}%</div>
    </div>

    <div class="grid">
      <div class="metric">
        <div class="small">BTC ACTUAL</div>
        <div class="value">{{ btc }}</div>
      </div>
      <div class="metric">
        <div class="small">CIERRE</div>
        <div class="value">{{ close }}</div>
      </div>
    </div>

    <div class="metric">
      <div class="small">CONFIRMACIONES AL ACTIVAR • {{ entry_conf }}/3</div>
      <div class="bars">
        <i class="bar {{ 'on' if entry_conf>=1 else '' }}"></i>
        <i class="bar {{ 'on' if entry_conf>=2 else '' }}"></i>
        <i class="bar {{ 'on' if entry_conf>=3 else '' }}"></i>
      </div>
      <div class="small">Confirmaciones actuales: <b>{{ current_conf }}/3</b></div>
    </div>

    <div class="alert {{ 'bad' if direction=='ESPERAR' or not market_ok else '' }}">
      <b>{{ alert_title }}</b><br>{{ message }}
    </div>
  </div>
</div>

<div class="card">
  <div class="label">POLYMARKET EN VIVO</div>
  <div class="kl">
    <span class="up">UP {{ up_text }}</span>
    <span class="down">DOWN {{ down_text }}</span>
  </div>
  <div class="kbar">
    <div class="kg" style="width:{{ up_width }}%"></div>
    <div class="kr" style="width:{{ down_width }}%"></div>
  </div>
  <div class="small">Dirección del mercado: <b>{{ market_direction }}</b></div>
</div>

<div class="card">
  <div class="label">RADAR DE INDICADORES ACTUALES</div>
  <div class="radar">
    <div class="r"><span class="small">EMA 5 / EMA 13</span><b>{{ ema }}</b></div>
    <div class="r"><span class="small">RSI</span><b>{{ rsi }}</b></div>
    <div class="r"><span class="small">MOMENTUM</span><b>{{ momentum }}</b></div>
    <div class="r"><span class="small">FUERZA ACTUAL</span><b>{{ current_conf }}/3</b></div>
  </div>
</div>

<div class="card">
  <div class="label">ESTADÍSTICAS REALES</div>
  <div class="grid">
    <div class="metric stat"><div class="small">SEÑALES CERRADAS</div><div class="value">{{ total }}</div></div>
    <div class="metric stat"><div class="small">PRECISIÓN</div><div class="value up">{{ accuracy }}%</div></div>
    <div class="metric stat"><div class="small">ACERTADAS</div><div class="value up">{{ wins }}</div></div>
    <div class="metric stat"><div class="small">FALLIDAS</div><div class="value down">{{ losses }}</div></div>
  </div>
  <div class="metric"><div class="small">SEÑALES PENDIENTES</div><div class="value">{{ pending }}</div></div>
</div>

<div class="card">
  <div class="label">HISTORIAL DE SEÑALES • ÚLTIMAS 20</div>
  <table>
    <thead><tr><th>DIRECCIÓN</th><th>PUNTUACIÓN</th><th>CONF.</th><th>RESULTADO</th></tr></thead>
    <tbody>
    {% for item in recent %}
      <tr>
        <td>{{ item.direction }}</td>
        <td>{{ item.score }}%</td>
        <td>{{ item.entry_confirmations or 0 }}/3</td>
        <td class="{{ 'win' if item.result=='WIN' else 'loss' if item.result=='LOSS' else 'pending' }}">
          {{ 'ACERTADA' if item.result=='WIN' else 'FALLIDA' if item.result=='LOSS' else 'PENDIENTE' }}
        </td>
      </tr>
    {% else %}
      <tr><td colspan="4">Todavía no hay señales registradas.</td></tr>
    {% endfor %}
    </tbody>
  </table>
</div>

<div class="card">
  <div class="label">ESTADO DEL SISTEMA</div>
  <div class="grid">
    <div class="metric"><div class="small">MERCADO</div><div class="value">BTC 5M</div></div>
    <div class="metric"><div class="small">PRÓXIMO INTERVALO</div><div class="value">{{ next_interval }}</div></div>
  </div>
  <div class="small" style="margin-top:10px">Datos del mercado: {{ data_status }}</div>
</div>

<div class="footer">
  POLYMARKET BTC 5M PRO V2.2<br>
  SOLO SEÑALES • SIN COMPRAS AUTOMÁTICAS<br>
  La puntuación es técnica, no una probabilidad de acierto.
</div>
</div>
</body>
</html>
"""


# ============================================================
# RUTA PRINCIPAL
# ============================================================

@app.route("/")
def home():
    now = int(time.time())

    # Resolver pendientes aunque los datos del mercado actual fallen.
    settle_pending()

    btc = btc_price()
    candle_data = btc_candles()
    slug = current_slug()
    market = get_market(slug)

    up_price, down_price = market_prices(market) if market else (None, None)

    analysis = analyze(candle_data, up_price, down_price)

    # Solo guardar cuando TODOS los datos necesarios estén disponibles
    # y exista una señal candidata confirmada.
    if (
        market is not None
        and btc is not None
        and up_price is not None
        and down_price is not None
        and analysis["data_ok"]
    ):
        save_signal(slug, analysis, btc, up_price, down_price)

    # Una señal existente para el slug actual permanece fija.
    locked = get_signal(slug)

    if locked and locked.get("direction") in ("SUBE", "BAJA"):
        direction = locked["direction"]
        score = int(locked["score"] or 0)
        entry_conf = int(locked.get("entry_confirmations") or 0)
        lock_text = "🔒 SEÑAL BLOQUEADA DURANTE ESTE MERCADO"
    else:
        direction = "ESPERAR"
        score = 0
        entry_conf = 0
        lock_text = "⏳ ESPERANDO CONFIRMACIONES"

    current_conf = int(analysis["confirmations"])
    market_ok = up_price is not None and down_price is not None

    if direction == "ESPERAR":
        alert_title = "⚠️ SIN CONFIRMACIÓN"
        message = (
            "Faltan datos de BTC/Polymarket."
            if not market_ok or not analysis["data_ok"]
            else "Esperando que los indicadores y Polymarket coincidan."
        )
    else:
        alert_title = f"🎯 {direction} ACTIVA"
        message = "La señal se conserva fija hasta terminar este intervalo."

    if up_price is None or down_price is None:
        up_text = "—"
        down_text = "—"
        up_width = 0
        down_width = 0
        market_direction = "SIN DATOS"
    else:
        up_width = round(up_price * 100, 1)
        down_width = round(down_price * 100, 1)
        up_text = f"{up_width:.1f}%"
        down_text = f"{down_width:.1f}%"
        market_direction = (
            "UP" if up_price > down_price
            else "DOWN" if down_price > up_price
            else "NEUTRAL"
        )

    ema_status = analysis["ema"]
    rsi_value = "—" if analysis["rsi"] is None else f"{analysis['rsi']:.1f}"
    momentum_value = (
        "—" if analysis["momentum"] is None
        else f"{analysis['momentum']:+.3f}%"
    )

    stats = statistics()
    remaining = 300 - (now % 300)

    ny = datetime.now(
        ZoneInfo("America/New_York")
    ).strftime("%I:%M:%S %p").lstrip("0")

    next_interval = datetime.fromtimestamp(
        ((now // 300) + 1) * 300,
        timezone.utc
    ).astimezone(
        ZoneInfo("America/New_York")
    ).strftime("%I:%M %p")

    data_status = (
        "CONECTADO"
        if btc is not None and market is not None
        and up_price is not None and down_price is not None
        and analysis["data_ok"]
        else "DATOS INCOMPLETOS — NO SE GENERAN SEÑALES NUEVAS"
    )

    return render_template_string(
        HTML,
        ny=ny,
        direction=direction,
        score=score,
        lock_text=lock_text,
        btc=f"${btc:,.2f}" if btc is not None else "—",
        close=f"{remaining // 60:02d}:{remaining % 60:02d}",
        entry_conf=entry_conf,
        current_conf=current_conf,
        alert_title=alert_title,
        message=message,
        market_ok=market_ok,
        up_text=up_text,
        down_text=down_text,
        up_width=up_width,
        down_width=down_width,
        market_direction=market_direction,
        ema=ema_status,
        rsi=rsi_value,
        momentum=momentum_value,
        total=stats["total"],
        accuracy=stats["accuracy"],
        wins=stats["wins"],
        losses=stats["losses"],
        pending=stats["pending"],
        recent=stats["recent"],
        next_interval=next_interval,
        data_status=data_status,
    )


@app.route("/health")
def health():
    return {
        "status": "ok",
        "service": "polymarket-btc-5m-pro-v22",
        "database": os.path.exists(DB_PATH),
        "timeframe_seconds": 300,
    }


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "10000")))
