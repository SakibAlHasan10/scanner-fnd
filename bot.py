import os
import time
import ccxt
import pandas as pd
import requests

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "YOUR_BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID", "YOUR_CHAT_ID")

# GitHub Actions-এর জন্য রানটাইম লিমিট (ডিফল্ট ৫ ঘণ্টা ৫০ মিনিট)
MAX_RUNTIME_SECONDS = int(os.getenv("MAX_RUNTIME_SECONDS", "21000"))

TIMEFRAMES = ["15m", "1h", "4h", "1d"]

# হায়ার টাইমফ্রেম কনফার্ম করার জন্য লোয়ার টাইমফ্রেম ম্যাপ
LTF_CONFIRM_MAP = {
    "1d": "4h",
    "4h": "1h",
    "1h": "15m",
    "15m": "5m",
}

MIN_CONFIRMATION_PCT = 70.0     # ৭০% বা তার বেশি কনফার্মেশন পেলেই অ্যালার্ট
COOLDOWN_SECONDS = 3600         # একই কয়েন + TF + Direction-এ ১ ঘণ্টায় একবার অ্যালার্ট
MIN_24H_QUOTE_VOL = 1_500_000   # ন্যূনতম $1.5M 24h ভলিউম (ডেড/ফেক কয়েন ফিল্টার করতে)
BATCH_SIZE_PER_CYCLE = 25       # প্রতি ৫ মিনিটের সাইকেলে ২৫টি করে কয়েন স্ক্যান করবে

exchanges = {
    "BINANCE": ccxt.binance({"enableRateLimit": True, "options": {"defaultType": "spot"}}),
    "KUCOIN": ccxt.kucoin({"enableRateLimit": True}),
}

last_alert_time = {}

# স্টেবলকয়েন বা ফিয়াট পেয়ার বাদ দেওয়ার লিস্ট
EXCLUDED_BASES = {
    "USDT", "USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDP", "EUR", "GBP", "TRY", "BRL", "ARS", "AEUR", "EURI"
}


def send_telegram(msg: str):
    if not TELEGRAM_TOKEN or not CHAT_ID or "YOUR_BOT_TOKEN" in TELEGRAM_TOKEN or "YOUR_CHAT_ID" in CHAT_ID:
        print("Telegram token/chat_id সেট করা নেই; কনসোলেই প্রিন্ট হচ্ছে।")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={"chat_id": CHAT_ID, "text": msg, "parse_mode": "Markdown"},
            timeout=10,
        )
        if resp.status_code != 200:
            print("Telegram API warning:", resp.text)
    except Exception as e:
        print("Telegram error:", e)


def load_all_coins() -> list[tuple[str, str]]:
    """
    Binance এবং KuCoin-এর সব অ্যাক্টিভ USDT স্পট পেয়ার লোড করে।
    ডুপ্লিকেট এড়াতে Binance-এ থাকা কয়েন Binance থেকে নেওয়া হয়, আর বাকিগুলো KuCoin থেকে।
    Returns: list of (exchange_name, symbol)
    """
    coin_list = []
    seen_symbols = set()

    for ex_name in ["BINANCE", "KUCOIN"]:
        ex = exchanges[ex_name]
        try:
            markets = ex.load_markets()
            tickers = ex.fetch_tickers()
            added_count = 0

            for symbol, market in markets.items():
                if not market.get("active", True):
                    continue
                if market.get("spot") is False:
                    continue
                if market.get("quote") != "USDT":
                    continue

                base = market.get("base", "")
                if base in EXCLUDED_BASES or any(tag in base for tag in ["UP", "DOWN", "BULL", "BEAR", "3L", "3S"]):
                    continue

                if symbol in seen_symbols:
                    continue

                ticker = tickers.get(symbol, {})
                quote_vol = ticker.get("quoteVolume") or 0
                if quote_vol < MIN_24H_QUOTE_VOL:
                    continue

                seen_symbols.add(symbol)
                coin_list.append((ex_name, symbol))
                added_count += 1

            print(f"{ex_name}: {added_count}টি সক্রিয় USDT কয়েন লোড হয়েছে।")
        except Exception as e:
            print(f"{ex_name} মার্কেট লোড করতে সমস্যা:", e)

    print(f"মোট ইউনিক কয়েন স্ক্যানের জন্য প্রস্তুত: {len(coin_list)}টি")
    return coin_list


def fetch_df(ex_name: str, symbol: str, tf: str, limit: int = 150) -> pd.DataFrame:
    ex = exchanges[ex_name]
    bars = ex.fetch_ohlcv(symbol, timeframe=tf, limit=limit)
    return pd.DataFrame(bars, columns=["ts", "open", "high", "low", "close", "volume"])


def calc_rsi(series: pd.Series, period: int = 14) -> float:
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, 1e-9)
    return float((100 - (100 / (1 + rs))).iloc[-1])


def find_zone_ob_fvg(df: pd.DataFrame, price: float, direction: str) -> tuple[bool, str]:
    # ১) FVG চেক
    for i in range(len(df) - 2, 1, -1):
        if direction == "BULLISH":
            if df.loc[i, "low"] > df.loc[i - 2, "high"]:
                low_z, high_z = float(df.loc[i - 2, "high"]), float(df.loc[i, "low"])
                if low_z * 0.99 <= price <= high_z * 1.015:
                    return True, f"Bullish FVG ({low_z:.4f} - {high_z:.4f})"
        else:
            if df.loc[i, "high"] < df.loc[i - 2, "low"]:
                low_z, high_z = float(df.loc[i, "high"]), float(df.loc[i - 2, "low"])
                if low_z * 0.985 <= price <= high_z * 1.01:
                    return True, f"Bearish FVG ({low_z:.4f} - {high_z:.4f})"

    # ২) Order Block চেক
    avg_body = (df["close"] - df["open"]).abs().rolling(20).mean()
    for i in range(len(df) - 3, 2, -1):
        impulse = abs(float(df.loc[i + 1, "close"]) - float(df.loc[i + 1, "open"]))
        base = avg_body.iloc[i]
        if pd.notna(base) and impulse > float(base) * 1.8:
            is_bull_impulse = float(df.loc[i + 1, "close"]) > float(df.loc[i + 1, "open"])
            is_bear_impulse = float(df.loc[i + 1, "close"]) < float(df.loc[i + 1, "open"])
            ob_low, ob_high = float(df.loc[i, "low"]), float(df.loc[i, "high"])

            if direction == "BULLISH" and is_bull_impulse and float(df.loc[i, "close"]) < float(df.loc[i, "open"]):
                if ob_low * 0.99 <= price <= ob_high * 1.015:
                    return True, f"Bullish OB ({ob_low:.4f} - {ob_high:.4f})"

            if direction == "BEARISH" and is_bear_impulse and float(df.loc[i, "close"]) > float(df.loc[i, "open"]):
                if ob_low * 0.985 <= price <= ob_high * 1.01:
                    return True, f"Bearish OB ({ob_low:.4f} - {ob_high:.4f})"

    return False, f"No {direction.title()} OB/FVG"


def find_trendline_signal(df: pd.DataFrame, price: float, direction: str) -> tuple[bool, str, float | None]:
    lows = df["low"].values
    pivots = [
        i for i in range(2, len(lows) - 2)
        if lows[i] < lows[i - 1] and lows[i] < lows[i - 2] and lows[i] < lows[i + 1] and lows[i] < lows[i + 2]
    ]
    if len(pivots) >= 2:
        i1, i2 = pivots[-2], pivots[-1]
        p1, p2 = float(lows[i1]), float(lows[i2])
        slope = (p2 - p1) / max(1, (i2 - i1))
        projected = float(p2 + slope * ((len(df) - 1) - i2))

        if direction == "BULLISH":
            near_tl = abs(price - projected) / max(price, 1e-9) <= 0.015
            if near_tl and price >= projected * 0.995:
                return True, f"Bullish TL (~{projected:.4f})", projected
            return False, f"Ref TL (~{projected:.4f})", projected
        else:
            if price <= projected * 1.005:
                return True, f"Breakdown TL (~{projected:.4f})", projected
            return False, f"Ref TL (~{projected:.4f})", projected

    return False, "No Clear Trendline", None


def check_ltf_confirmation(ex_name: str, symbol: str, tf: str, direction: str) -> tuple[bool, str, float]:
    ltf = LTF_CONFIRM_MAP.get(tf)
    if not ltf:
        return True, "No LTF required", 1.0

    df_ltf = fetch_df(ex_name, symbol, ltf, limit=40)
    last_ltf = df_ltf.iloc[-1]
    prev_ltf = df_ltf.iloc[-2]

    ltf_open = float(last_ltf["open"])
    ltf_close = float(last_ltf["close"])
    ltf_low = float(last_ltf["low"])
    ltf_high = float(last_ltf["high"])
    prev_low = float(prev_ltf["low"])
    prev_high = float(prev_ltf["high"])

    vol_avg = float(df_ltf["volume"].tail(21).iloc[:-1].mean())
    vol_mult = float(last_ltf["volume"]) / max(vol_avg, 1e-9)

    if direction == "BULLISH":
        candle_ok = (ltf_close > ltf_open) and (ltf_close >= prev_high * 0.998 or ltf_low >= prev_low)
        detail = f"{ltf} Bullish Candle (Vol {vol_mult:.2f}x)"
    else:
        candle_ok = (ltf_close < ltf_open) and (ltf_close <= prev_low * 1.002 or ltf_high <= prev_high)
        detail = f"{ltf} Bearish Candle (Vol {vol_mult:.2f}x)"

    return candle_ok, detail, vol_mult


def score_direction(ex_name: str, symbol: str, tf: str, df: pd.DataFrame, btc_chg_24h: float, direction: str) -> dict:
    last_c = df.iloc[-1]
    prev_c = df.iloc[-2]
    price = float(last_c["close"])

    ema20 = float(df["close"].ewm(span=20).mean().iloc[-1])
    ema50 = float(df["close"].ewm(span=50).mean().iloc[-1])
    rsi = calc_rsi(df["close"], 14)

    vol_avg = float(df["volume"].tail(21).iloc[:-1].mean())
    vol_mult = float(last_c["volume"]) / max(vol_avg, 1e-9)

    lookback = min(24, len(df) - 1)
    coin_chg = ((price - float(df["close"].iloc[-1 - lookback])) / float(df["close"].iloc[-1 - lookback])) * 100
    rel_strength = coin_chg - btc_chg_24h

    zone_ok, zone_desc = find_zone_ob_fvg(df, price, direction)
    tl_ok, tl_desc, tl_val = find_trendline_signal(df, price, direction)
    ltf_ok, ltf_desc, ltf_vol_mult = check_ltf_confirmation(ex_name, symbol, tf, direction)

    if direction == "BULLISH":
        htf_candle_ok = float(last_c["close"]) > float(last_c["open"]) and (price >= float(prev_c["high"]) * 0.998 or rsi > 45)
        trend_rsi_ok = (price > ema20 and ema20 > ema50) and (40 <= rsi <= 72)
        btc_ok = btc_chg_24h > -3.0 and rel_strength >= -1.0
    else:
        htf_candle_ok = float(last_c["close"]) < float(last_c["open"]) and (price <= float(prev_c["low"]) * 1.002 or rsi < 55)
        trend_rsi_ok = (price < ema20 and ema20 < ema50) and (28 <= rsi <= 62)
        btc_ok = btc_chg_24h < 3.0 and rel_strength <= 1.0

    vol_ok = (vol_mult >= 1.20) or (ltf_vol_mult >= 1.25)

    points = 0
    met = []
    unmet = []

    if ltf_ok:
        points += 25
        met.append(f"✅ LTF Confirm: {ltf_desc}")
    else:
        unmet.append(f"⬜ LTF Confirm: {ltf_desc}")

    if zone_ok or tl_ok:
        points += 25
        met.append(f"✅ Zone/TL: {zone_desc if zone_ok else tl_desc}")
    else:
        unmet.append("⬜ OB / FVG / Trendline")

    if htf_candle_ok:
        points += 20
        met.append(f"✅ {tf} Candle Confirmed")
    else:
        unmet.append(f"⬜ {tf} Candle Not Confirmed")

    if vol_ok:
        points += 15
        met.append(f"✅ Volume ({vol_mult:.2f}x / LTF {ltf_vol_mult:.2f}x)")
    else:
        unmet.append(f"⬜ Volume Low ({vol_mult:.2f}x)")

    if trend_rsi_ok and btc_ok:
        points += 15
        met.append(f"✅ Trend + RSI ({rsi:.1f}) + BTC")
    else:
        unmet.append(f"⬜ Trend/RSI ({rsi:.1f})/BTC")

    conf_pct = float(points)

    entry = price
    if direction == "BULLISH":
        swing_low = float(df["low"].tail(40).min())
        ref_level = tl_val if (tl_val and tl_val < price) else swing_low
        sl = min(ref_level * 0.99, entry * 0.96)
        risk_amt = max(entry - sl, entry * 0.01)
        tp1 = entry + 2 * risk_amt
        tp2 = entry + 3 * risk_amt
    else:
        swing_high = float(df["high"].tail(40).max())
        ref_level = tl_val if (tl_val and tl_val > price) else swing_high
        sl = max(ref_level * 1.01, entry * 1.04)
        risk_amt = max(sl - entry, entry * 0.01)
        tp1 = max(entry - 2 * risk_amt, entry * 0.01)
        tp2 = max(entry - 3 * risk_amt, entry * 0.01)

    est_risk_pct = (abs(entry - sl) / max(entry, 1e-9)) * 100

    return {
        "tf": tf,
        "ltf": LTF_CONFIRM_MAP.get(tf, "-"),
        "direction": direction,
        "conf_pct": conf_pct,
        "price": price,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "est_risk_pct": est_risk_pct,
        "zone_desc": zone_desc,
        "tl_desc": tl_desc,
        "ltf_desc": ltf_desc,
        "rsi": rsi,
        "vol_mult": vol_mult,
        "met": met,
        "unmet": unmet,
    }


def evaluate_timeframe(ex_name: str, symbol: str, tf: str, btc_chg_24h: float) -> dict:
    df = fetch_df(ex_name, symbol, tf, limit=150)
    bull = score_direction(ex_name, symbol, tf, df, btc_chg_24h, "BULLISH")
    bear = score_direction(ex_name, symbol, tf, df, btc_chg_24h, "BEARISH")
    return bull if bull["conf_pct"] >= bear["conf_pct"] else bear


def get_btc_24h_change() -> float:
    df_btc = fetch_df("BINANCE", "BTC/USDT", "1h", limit=30)
    return float(((df_btc["close"].iloc[-1] - df_btc["close"].iloc[-25]) / df_btc["close"].iloc[-25]) * 100)


def format_alert(ex_name: str, symbol: str, best: dict, all_summary: dict) -> str:
    clean_sym = symbol.replace("/", "")
    dir_badge = "🟢 BULLISH / LONG WATCH" if best["direction"] == "BULLISH" else "🔴 BEARISH / BREAKDOWN WATCH"
    tf_line = " | ".join([f"{t}: {info['conf_pct']:.0f}% ({info['direction'][:4]})" for t, info in all_summary.items()])
    met_text = "\n".join(best["met"])
    unmet_text = "\n".join(best["unmet"]) if best["unmet"] else "None"

    return (
        f"🚨 *70%+ CONFIRMED SETUP ALERT*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🏦 Exchange: *{ex_name}*\n"
        f"🪙 Coin: `{clean_sym}`\n"
        f"📌 Bias: *{dir_badge}*\n"
        f"🕒 Main TF: *{best['tf']}* (LTF Check: *{best['ltf']}*)\n"
        f"✅ Confirmation: *{best['conf_pct']:.0f}%*\n"
        f"🧭 All TFs: `{tf_line}`\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 Ref Entry: `{best['entry']:.6f}`\n"
        f"🛑 Ref SL: `{best['sl']:.6f}`\n"
        f"🏁 TP1 (2R): `{best['tp1']:.6f}`\n"
        f"🏆 TP2 (3R): `{best['tp2']:.6f}`\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🛡️ Est. Risk: *{best['est_risk_pct']:.2f}%*\n"
        f"🧱 OB/FVG: `{best['zone_desc']}`\n"
        f"📐 Trendline: `{best['tl_desc']}`\n"
        f"🔎 LTF Candle: `{best['ltf_desc']}`\n"
        f"📊 RSI: `{best['rsi']:.1f}` | 📈 Vol: `{best['vol_mult']:.2f}x`\n\n"
        f"*Confirmed Checks:*\n"
        f"{met_text}\n\n"
        f"*Unmet Checks:*\n"
        f"{unmet_text}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ *WATCH ONLY — VERIFY ON CHART BEFORE EXECUTION.*"
    )


def main():
    start_time = time.time()
    all_coins = load_all_coins()

    if not all_coins:
        print("কোনো কয়েন লোড করা যায়নি। নেটওয়ার্ক বা এক্সচেঞ্জ API চেক করুন।")
        return

    cursor = 0
    while True:
        if time.time() - start_time >= MAX_RUNTIME_SECONDS:
            print("MAX_RUNTIME_SECONDS পূর্ণ হয়েছে। পরবর্তী শিডিউলড রানের জন্য বট বন্ধ হচ্ছে।")
            break

        cycle_start = time.time()
        try:
            btc_chg = get_btc_24h_change()
        except Exception as e:
            print("BTC ডেটা আনতে সমস্যা:", e)
            btc_chg = 0.0

        batch = []
        for _ in range(min(BATCH_SIZE_PER_CYCLE, len(all_coins))):
            batch.append(all_coins[cursor % len(all_coins)])
            cursor += 1

        print(f"\n--- নতুন সাইকেল শুরু: {len(batch)}টি কয়েন স্ক্যান হচ্ছে ---")

        for ex_name, symbol in batch:
            if time.time() - start_time >= MAX_RUNTIME_SECONDS:
                break
            try:
                results = []
                all_summary = {}
                for tf in TIMEFRAMES:
                    res = evaluate_timeframe(ex_name, symbol, tf, btc_chg)
                    results.append(res)
                    all_summary[tf] = res

                best = max(results, key=lambda x: x["conf_pct"])
                alert_key = f"{ex_name}_{symbol}_{best['tf']}_{best['direction']}"
                now = time.time()

                if best["conf_pct"] >= MIN_CONFIRMATION_PCT and (now - last_alert_time.get(alert_key, 0) >= COOLDOWN_SECONDS):
                    msg = format_alert(ex_name, symbol, best, all_summary)
                    print(msg)
                    send_telegram(msg)
                    last_alert_time[alert_key] = now
                else:
                    print(f"[{ex_name}] {symbol} -> {best['tf']} {best['direction']} ({best['conf_pct']:.0f}%)")
            except Exception as e:
                print(f"[{ex_name}] {symbol} error:", e)

        elapsed = time.time() - cycle_start
        sleep_time = max(10, 300 - elapsed)  # প্রতি ৫ মিনিটের সাইকেল বজায় রাখতে
        print(f"সাইকেল শেষ ({elapsed:.1f}s)। পরবর্তী সাইকেলের জন্য {sleep_time:.0f}s অপেক্ষা...")
        time.sleep(sleep_time)


if __name__ == "__main__":
    main()  
