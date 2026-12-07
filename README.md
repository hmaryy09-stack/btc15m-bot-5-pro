POLYMARKET BTC 5M PRO V2.2

Archivos:
- app.py
- requirements.txt

Render:
Build Command: pip install -r requirements.txt
Start Command: gunicorn --workers 1 app:app

Disco persistente recomendado:
Mount Path: /var/data
Environment Variable:
DATA_DIR=/var/data

IMPORTANTE:
- Mantén el disco persistente para conservar polymarket_btc_5m.db.
- No elimines la base de datos anterior si necesitas conservar el historial.
- La app migra automáticamente columnas nuevas de una base V2.1.
- Los resultados solo se marcan cuando Gamma indica mercado cerrado y
  los outcomePrices muestran un ganador terminal inequívoco.
- La puntuación 60/70/80 es una puntuación técnica, no una probabilidad.
- No realiza compras automáticas.
