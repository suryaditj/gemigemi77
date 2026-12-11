import json
import os
import time
from pathlib import Path

import requests

TD_KEY = os.environ["TWELVEDATA_API_KEY"].strip()
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"].strip()
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"].strip()
AI_KEY = (os.environ.get("GATEWAY_API_KEY") or "").strip()
AI_URL = (os.environ.get("GATEWAY_URL") or "https://garinc.my.id").strip()
AI_MODEL = (os.environ.get("GATEWAY_MODEL") or "gpt-6-luna").strip()
MAX_MENIT = int(os.environ.get("MAX_MINUTES", "340"))

STATE = Path("state.json")
PAIRS = ["XAU/USD", "BTC/USD"]
COOLDOWN = 3600  # jeda minimal antar sinyal per pair (detik)


def candles(symbol, tf, n):
    r = requests.get(
        "https://api.twelvedata.com/time_series",
        params={
            "symbol": symbol,
            "interval": tf,
            "outputsize": n,
            "order": "ASC",
            "apikey": TD_KEY,
        },
        timeout=20,
    )
    r.raise_for_status()
    d = r.json()
    if "values" not in d:
        raise RuntimeError(f"{symbol} {tf}: {d}")
    # buang candle terakhir (masih berjalan)
    return [
        {
            "t": x["datetime"],
            "o": float(x["open"]),
            "h": float(x["high"]),
            "l": float(x["low"]),
            "c": float(x["close"]),
        }
        for x in d["values"][:-1]
    ]


def ema(vals, p):
    k = 2 / (p + 1)
    out = [sum(vals[:p]) / p]
    for v in vals[p:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def atr(cs, p=14):
    tr = [
        max(
            cs[i]["h"] - cs[i]["l"],
            abs(cs[i]["h"] - cs[i - 1]["c"]),
            abs(cs[i]["l"] - cs[i - 1]["c"]),
        )
        for i in range(1, len(cs))
    ]
    a = sum(tr[:p]) / p
    for x in tr[p:]:
        a = (a * (p - 1) + x) / p
    return a


def arah_m30(m30):
    c = [x["c"] for x in m30]
    e20 = ema(c, 20)[-1]
    e50 = ema(c, 50)[-1]
    if c[-1] > e50 and e20 > e50:
        return "BUY"
    if c[-1] < e50 and e20 < e50:
        return "SELL"
    return "NETRAL"


def cari_zona(h1, m5, arah):
    a = atr(h1)
    price = m5[-1]["c"]
    recent = m5[-6:]
    zonas = []
    for i in range(3, len(h1) - 3):
        w = h1[i - 3:i + 4]
        if arah == "BUY" and h1[i]["l"] == min(x["l"] for x in w):
            zonas.append((h1[i]["l"], h1[i]["l"] + a * 0.5))
        if arah == "SELL" and h1[i]["h"] == max(x["h"] for x in w):
            zonas.append((h1[i]["h"] - a * 0.5, h1[i]["h"]))

    for zlo, zhi in reversed(zonas):  # dari zona terbaru
        if arah == "BUY":
            if min(x["l"] for x in recent) <= zhi and price > zlo and zlo < price:
                return zlo, zhi
        else:
            if max(x["h"] for x in recent) >= zlo and price < zhi and zhi > price:
                return zlo, zhi
    return None


def ai_notes(symbol, arah, zona, price):
    if not AI_KEY:
        return ""
    prompt = (
        f"{symbol}: sinyal {arah}. Arah M30 {arah}, harga menyentuh zona H1 "
        f"{zona[0]:.2f}-{zona[1]:.2f}, lalu candle M5 close di {price:.2f} "
        "menembus candle sebelumnya sebagai konfirmasi. Jelaskan alasan "
        "dalam maksimal 3 kalimat, bahasa Indonesia sederhana untuk trader "
        "pemula. Jangan menambah atau mengubah angka."
    )
    u = AI_URL.rstrip("/")
    if not u.endswith("/chat/completions"):
        if not u.endswith("/v1"):
            u += "/v1"
        u += "/chat/completions"
    try:
        r = requests.post(
            u,
            headers={"Authorization": f"Bearer {AI_KEY}"},
            json={
                "model": AI_MODEL,
                "messages": [{"role": "user", "content": prompt}],
            },
            timeout=60,
        )
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"].strip()
    except Exception as e:
        print("AI gagal:", e)
        return ""


def send(text):
    r = requests.post(
        f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
        json={"chat_id": CHAT_ID, "text": text},
        timeout=20,
    )
    r.raise_for_status()


def proses(symbol, s):
    m5 = candles(symbol, "5min", 60)
    if len(m5) < 30:
        return
    last, prev = m5[-1], m5[-2]

    if last["t"] == s.get("m5"):
        return  # candle M5 ini sudah diproses
    s["m5"] = last["t"]

    if time.time() - s.get("alert_ts", 0) < COOLDOWN:
        return

    # 1) konfirmasi M5
    if last["c"] > last["o"] and last["c"] > prev["h"]:
        arah = "BUY"
    elif last["c"] < last["o"] and last["c"] < prev["l"]:
        arah = "SELL"
    else:
        return

    # 2) arah M30
    m30 = candles(symbol, "30min", 80)
    if len(m30) < 60 or arah_m30(m30) != arah:
        return

    # 3) zona H1
    h1 = candles(symbol, "1h", 120)
    if len(h1) < 40:
        return
    zona = cari_zona(h1, m5, arah)
    if not zona:
        return
    zlo, zhi = zona

    price = last["c"]
    a5 = atr(m5)
    recent = m5[-6:]
    if arah == "BUY":
        sl = min(zlo, min(x["l"] for x in recent)) - a5 * 0.5
        d = 1
    else:
        sl = max(zhi, max(x["h"] for x in recent)) + a5 * 0.5
        d = -1
    risk = abs(price - sl)
    if risk <= 0:
        return
    tp = [price + d * risk * n for n in (1, 2, 3)]

    emoji = "🟢" if arah == "BUY" else "🔴"
    nama_zona = "DEMAND" if arah == "BUY" else "SUPPLY"
    catatan = ai_notes(symbol, arah, zona, price)
    pesan = (
        f"📊 {symbol} — H1 zona • M30 arah • M5 entry\n"
        f"🛜 SINYAL: {emoji} {arah}\n\n"
        f"🎯 Entry: {price:.2f}\n"
        f"🛑 SL: {sl:.2f}\n"
        f"🏆 TP1: {tp[0]:.2f}\n"
        f"🏆 TP2: {tp[1]:.2f}\n"
        f"🏆 TP3: {tp[2]:.2f}\n\n"
        f"📍 Zona H1 ({nama_zona}): {zlo:.2f} - {zhi:.2f}\n"
        f"🧭 Arah M30: {arah}\n"
        f"✅ Konfirmasi M5: candle close menembus candle sebelumnya\n"
    )
    if catatan:
        pesan += f"\n📌 Alasan:\n{catatan}\n"
    pesan += "\n⚠️ Hanya analisa, bukan akurasi pasti."
    send(pesan)
    s["alert_ts"] = time.time()


def main():
    try:
        state = json.loads(STATE.read_text()) if STATE.exists() else {}
    except json.JSONDecodeError:
        state = {}

    deadline = time.time() + MAX_MENIT * 60
    while True:
        for symbol in PAIRS:
            try:
                proses(symbol, state.setdefault(symbol, {}))
            except Exception as e:
                print(f"Error {symbol}:", e)
        STATE.write_text(json.dumps(state, indent=2))

        nxt = (int(time.time() // 300) + 1) * 300 + 20  # tiap 5 menit
        if nxt > deadline:
            break
        time.sleep(max(0, nxt - time.time()))

    print("Selesai sesuai batas durasi.")


if __name__ == "__main__":
    main()
