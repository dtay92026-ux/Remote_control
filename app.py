import hmac
import os
import re
import threading
import time
from datetime import datetime, timezone

import requests
from flask import Flask, abort, jsonify, redirect, render_template, request, session, url_for

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-me-please")

PAIR_CODE = os.environ.get("PAIR_CODE", "DTAY89")
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

EA_TIMEOUT_SECONDS = 35  # EA heartbeats every 10 s, so 35 s of silence means offline
MAX_ACTIVITY = 100
SYMBOL_RE = re.compile(r"^[A-Za-z0-9._#-]{1,20}$")

lock = threading.Lock()

# Starts PAUSED after every boot, so a restart on Render never trades by itself.
config = {
    "enabled": False,
    "symbol": "XAUUSD",
    "lot_size": 0.01,
    "max_trades": 1,
    "direction": "BOTH",
}
ea = {
    "last_seen": 0.0,
    "enabled": False,
    "symbol": "",
    "buy_positions": 0,
    "sell_positions": 0,
}
activity = []  # newest first


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def add_activity(kind, text):
    with lock:
        activity.insert(0, {"time": utc_now(), "kind": kind, "text": text})
        del activity[MAX_ACTIVITY:]


def _send_telegram(text):
    try:
        requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage",
            json={"chat_id": TG_CHAT_ID, "text": text},
            timeout=5,
        )
    except requests.RequestException:
        pass


def notify(text):
    # Sent in a background thread so the EA's web request never waits on Telegram.
    if TG_TOKEN and TG_CHAT_ID:
        threading.Thread(target=_send_telegram, args=(text,), daemon=True).start()


def ea_online():
    with lock:
        last = ea["last_seen"]
    return last > 0 and (time.time() - last) < EA_TIMEOUT_SECONDS


def same_secret(given, expected):
    return bool(expected) and hmac.compare_digest(str(given).encode(), expected.encode())


def check_pair(code):
    if not same_secret(code, PAIR_CODE):
        abort(403)


def to_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def logged_in():
    return session.get("ok") is True


@app.get("/")
def index():
    return render_template(
        "index.html",
        authed=logged_in(),
        no_password=not DASHBOARD_PASSWORD,
        error=request.args.get("error"),
    )


@app.post("/login")
def login():
    if same_secret(request.form.get("password", ""), DASHBOARD_PASSWORD):
        session["ok"] = True
        return redirect(url_for("index"))
    return redirect(url_for("index", error=1))


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


# ---------- EA endpoints (the EA calls these) ----------

@app.get("/api/ea/config")
def ea_config():
    check_pair(request.args.get("pair_code", ""))
    with lock:
        return jsonify(config)


@app.post("/api/ea/heartbeat")
def ea_heartbeat():
    data = request.get_json(force=True, silent=True) or {}
    check_pair(data.get("pair_code", ""))
    was_online = ea_online()
    with lock:
        ea["last_seen"] = time.time()
        ea["enabled"] = bool(data.get("enabled"))
        ea["symbol"] = str(data.get("symbol", ""))[:20]
        ea["buy_positions"] = to_int(data.get("buy_positions"))
        ea["sell_positions"] = to_int(data.get("sell_positions"))
    if not was_online:
        add_activity("ea", "EA connected")
    return jsonify(ok=True)


@app.post("/api/ea/trade")
def ea_trade():
    data = request.get_json(force=True, silent=True) or {}
    check_pair(data.get("pair_code", ""))
    text = (
        f"{data.get('side', '?')} {data.get('symbol', '?')} {data.get('lots', '?')} lots "
        f"at {data.get('price', '?')}  |  SL {data.get('sl', '?')}  |  TP {data.get('tp', '?')}"
    )[:200]
    add_activity("trade", text)
    notify("Trade executed\n" + text)
    return jsonify(ok=True)


# ---------- Dashboard endpoints (the phone page calls these) ----------

@app.get("/api/status")
def status():
    if not logged_in():
        abort(401)
    online = ea_online()
    with lock:
        return jsonify({
            "config": dict(config),
            "ea_online": online,
            "ea": {k: v for k, v in ea.items() if k != "last_seen"},
            "activity": activity[:50],
        })


@app.post("/api/control")
def control():
    if not logged_in():
        abort(401)
    data = request.get_json(force=True, silent=True) or {}
    with lock:
        new = dict(config)
        try:
            if "enabled" in data:
                new["enabled"] = bool(data["enabled"])
            if "symbol" in data:
                sym = str(data["symbol"]).strip()
                if not SYMBOL_RE.match(sym):
                    raise ValueError("Symbol: letters, digits and . _ # - only (max 20)")
                new["symbol"] = sym
            if "lot_size" in data:
                lot = round(float(data["lot_size"]), 2)
                if not 0.01 <= lot <= 10:
                    raise ValueError("Lot size must be between 0.01 and 10")
                new["lot_size"] = lot
            if "max_trades" in data:
                n = int(data["max_trades"])
                if not 1 <= n <= 10:
                    raise ValueError("Max trades must be between 1 and 10")
                new["max_trades"] = n
            if "direction" in data:
                d = str(data["direction"]).upper()
                if d not in ("BUY", "SELL", "BOTH"):
                    raise ValueError("Direction must be BUY, SELL or BOTH")
                new["direction"] = d
        except (TypeError, ValueError) as err:
            return jsonify(error=str(err)), 400
        changes = [(k, config[k], new[k]) for k in new if new[k] != config[k]]
        config.update(new)
        snapshot = dict(config)

    for key, old, value in changes:
        if key == "enabled":
            word = "START" if value else "STOP"
            add_activity("control", f"Engine {word}")
            notify(f"Engine {word} pressed on the SMC M15 panel")
        else:
            add_activity("control", f"{key}: {old} -> {value}")
    return jsonify(ok=True, config=snapshot)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
