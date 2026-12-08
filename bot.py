import json
import os
import time
import ccxt
import pandas as pd
import requests

# ==========================================
# CONFIGURATION & ENVIRONMENT VARIABLES
# ==========================================
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "YOUR_BOT_TOKEN")
CHAT_ID = os.getenv("CHAT_ID", "YOUR_CHAT_ID")
MAX_RUNTIME_SECONDS = int(os.getenv("MAX_RUNTIME_SECONDS", "21000"))

STATE_FILE = "alert_state.json"

# শুধু 1h, 4h, 1d টাইমফ্রেম ব্যবহৃত হবে
TIMEFRAMES = ["1h", "4h", "1d"]

# ফিল্টার ও থ্রেশহোল্ড
MIN_CONFIRMATION_PCT = 70.0      # মোট কনফার্মেশন পার্সেন্টেজ থ্রেশহোল্ড
MIN_STRONG_COUNT = 2             # Strong গ্রুপ থেকে ন্যূনতম ২টি মিলতেই হবে
MIN_SECONDARY_COUNT = 2          # Secondary গ্রুপ থেকে ন্যূনতম ২টি মিলতেই হবে
COOLDOWN_SECONDS = 10800         # একই কয়েনে ৩ ঘণ্টায় সর্বোচ্চ ১বার অ্যালার্ট
MIN_24H_QUOTE_VOL = 2_000_000    # ন্যূনতম $2M 24h ভলিউম
BATCH_SIZE_PER_CYCLE = 25
CYCLE_SLEEP_SECONDS = 300

# SMC / Swing / Retest প্যারামিটার
SWING_LOOKBACK = 80
SWING_PIVOT_LEFT = 3
SWING_PIVOT_RIGHT = 3
EQL_TOLERANCE_PCT = 0.004        # ০.৪% এর মধ্যে থাকলে Equal Low (EQL)
RETEST_TOLERANCE_PCT = 0.015     # ১.৫% tolerance ধরে retest যাচাই
FIB_RETEST_TOLERANCE_PCT = 0.01  # ১.০% tolerance ধরে Fib retest যাচাই
MAX_RECENT_PUMP_PCT = 10.0       # সাম্প্রতিক ক্যান্ডেলগুলোতে ১০%+ পাম্প হয়ে গেলে বাদ
MAX_BTC_DROP_24H_PCT = -3.5      # BTC ২৪ ঘণ্টায় -৩.৫% এর নিচে নামলে গার্ড

exchanges = {
    "BINANCE": ccxt.binance({"enableRateLimit": True, "options": {"defaultType": "spot"}}),
    "KUCOIN": ccxt.kucoin({"enableRateLimit": True}),
}

EXCLUDED_BASES = {
    "USDT", "USDC", "FDUSD", "TUSD", "BUSD", "DAI", "USDP",
    "EUR", "GBP", "TRY", "BRL", "ARS", "AEUR", "EURI"
}


# ==========================================
# STATE & TELEGRAM HELPERS
# ==========================================
def load_alert_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_alert_state(state: dict):
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f)
    except Exception as e:
        print("State save error:", e)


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


# ==========================================
# MARKET & DATA HELPERS
# ==========================================
def load_all_coins() -> list[tuple[str, str]]:
    coin_list = []
    seen_symbols = set()

    for ex_name in ["BINANCE", "KUCOIN"]:
        ex = exchanges[ex_name]
        try:
            markets = ex.load_markets()
            tickers = {}
            try:
                tickers = ex.fetch_tickers()
            except Exception as te:
                print(f"[{ex_name}] fetch_tickers সতর্কতা: {te}")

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

                if tickers and symbol in tickers:
                    quote_vol = tickers[symbol].get("quoteVolume") or 0
                    if quote_vol < MIN_24H_QUOTE_VOL:
                        continue

                seen_symbols.add(symbol)
                coin_list.append((ex_name, symbol))
                added_count += 1

            print(f"[{ex_name}] {added_count}টি কয়েন লোড হয়েছে।")
        except Exception as e:
            print(f"[{ex_name}] মার্কেট লোড করতে সমস্যা: {e}")

    print(f"মোট কয়েন: {len(coin_list)}")
    return coin_list


def fetch_df(ex_name: str, symbol: str, tf: str, limit: int = 160) -> pd.DataFrame:
    ex = exchanges[ex_name]
    bars = ex.fetch_ohlcv(symbol, timeframe=tf, limit=limit)
    return pd.DataFrame(bars, columns=["ts", "open", "high", "low", "close", "volume"])


def get_btc_24h_change() -> float:
    df_btc = fetch_df("BINANCE", "BTC/USDT", "1h", limit=30)
    return float(((df_btc["close"].iloc[-2] - df_btc["close"].iloc[-26]) / max(df_btc["close"].iloc[-26], 1e-9)) * 100)


# ==========================================
# INDICATORS, SWINGS & SMC STRUCTURE
# ==========================================
def calc_rsi_series(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    rs = gain / loss.replace(0, 1e-9)
    return 100 - (100 / (1 + rs))


def find_swings(df_closed: pd.DataFrame, lookback: int = SWING_LOOKBACK) -> tuple[list[tuple[int, float]], list[tuple[int, float]]]:
    sub = df_closed.tail(lookback).reset_index(drop=True)
    highs = sub["high"].values
    lows = sub["low"].values

    swing_highs = []
    swing_lows = []

    for i in range(SWING_PIVOT_LEFT, len(sub) - SWING_PIVOT_RIGHT):
        h_val = float(highs[i])
        if all(h_val >= float(highs[j]) for j in range(i - SWING_PIVOT_LEFT, i + SWING_PIVOT_RIGHT + 1) if j != i):
            swing_highs.append((i, h_val))

        l_val = float(lows[i])
        if all(l_val <= float(lows[j]) for j in range(i - SWING_PIVOT_LEFT, i + SWING_PIVOT_RIGHT + 1) if j != i):
            swing_lows.append((i, l_val))

    return swing_highs, swing_lows


def check_eql_and_sweep(df_closed: pd.DataFrame, swing_lows: list[tuple[int, float]]) -> tuple[bool, str]:
    """
    সর্বশেষ ক্লোজড ক্যান্ডেলের ভিত্তিতে Equal Lows (EQL) / Swing Low ও Liquidity Sweep যাচাই করে।
    """
    last_c = df_closed.iloc[-1]
    close_p = float(last_c["close"])
    open_p = float(last_c["open"])
    low_p = float(last_c["low"])

    eql_found = False
    eql_level = None

    for idx in range(len(swing_lows) - 1):
        _, l1 = swing_lows[idx]
        _, l2 = swing_lows[idx + 1]
        if abs(l1 - l2) / max(l2, 1e-9) <= EQL_TOLERANCE_PCT:
            eql_found = True
            eql_level = min(l1, l2)

    sweep_ok = False
    if eql_level is not None:
        swept = (low_p < eql_level) and (close_p > eql_level) and (close_p >= open_p)
        near_eql = abs(close_p - eql_level) / max(close_p, 1e-9) <= RETEST_TOLERANCE_PCT
        sweep_ok = swept or near_eql
    elif swing_lows:
        last_sl = swing_lows[-1][1]
        swept = (low_p < last_sl) and (close_p > last_sl) and (close_p >= open_p)
        near_sl = abs(close_p - last_sl) / max(close_p, 1e-9) <= RETEST_TOLERANCE_PCT
        sweep_ok = swept or near_sl

    ok = (eql_found or bool(swing_lows)) and sweep_ok
    if eql_found and eql_level is not None:
        desc = f"EQL ~{eql_level:.4f} (Sweep: {'Yes' if sweep_ok else 'No'})"
    elif swing_lows:
        desc = f"Swing Low ~{swing_lows[-1][1]:.4f} (Sweep: {'Yes' if sweep_ok else 'No'})"
    else:
        desc = "No Swing/EQL"

    return ok, desc


def check_discount_zone(df_closed: pd.DataFrame, price: float, swing_highs: list, swing_lows: list) -> tuple[bool, str, float]:
    """
    SMC Discount Zone: সাম্প্রতিক রেঞ্জের নিচের অংশ (<= 45% of range / 0.5 equilibrium-এর নিচে)।
    """
    sub = df_closed.tail(SWING_LOOKBACK)
    range_high = max([float(sub["high"].max())] + [v for _, v in swing_highs])
    range_low = min([float(sub["low"].min())] + [v for _, v in swing_lows])
    rng = max(range_high - range_low, 1e-9)

    pos_pct = ((price - range_low) / rng) * 100.0
    in_discount = pos_pct <= 45.0
    desc = f"Discount {pos_pct:.0f}% ({range_low:.4f} - {range_high:.4f})"
    return in_discount, desc, range_low


def is_retesting(low_p: float, high_p: float, close_p: float, zone_low: float, zone_high: float, tol: float) -> bool:
    z_min = min(zone_low, zone_high) * (1.0 - tol)
    z_max = max(zone_low, zone_high) * (1.0 + tol)
    touched = (low_p <= z_max) and (high_p >= z_min)
    inside_close = z_min <= close_p <= z_max
    return touched or inside_close


def check_retested_zones_and_fib(df_closed: pd.DataFrame, swing_highs: list, swing_lows: list) -> tuple[bool, bool, list[str], list[str]]:
    """
    শুধুমাত্র যে জোন/লেভেলে retest হয়েছে তা কাউন্ট করে:
    - Zones: Bullish OB, Bullish FVG, Support Zone, Bullish Trendline
    - Fib: 0.5, 0.618, 0.786
    """
    last_c = df_closed.iloc[-1]
    low_p = float(last_c["low"])
    high_p = float(last_c["high"])
    close_p = float(last_c["close"])

    matched_zones = []
    matched_fibs = []

    # 1) Bullish OB Retest
    avg_body = (df_closed["close"] - df_closed["open"]).abs().rolling(20).mean()
    for i in range(len(df_closed) - 2, max(2, len(df_closed) - 60), -1):
        impulse = float(df_closed.loc[i + 1, "close"]) - float(df_closed.loc[i + 1, "open"])
        base = avg_body.iloc[i]
        if pd.notna(base) and impulse > float(base) * 1.8:
            if float(df_closed.loc[i, "close"]) < float(df_closed.loc[i, "open"]):
                ob_low, ob_high = float(df_closed.loc[i, "low"]), float(df_closed.loc[i, "high"])
                if is_retesting(low_p, high_p, close_p, ob_low, ob_high, RETEST_TOLERANCE_PCT):
                    matched_zones.append(f"OB ({ob_low:.4f}-{ob_high:.4f})")
                    break

    # 2) Bullish FVG Retest
    for i in range(len(df_closed) - 1, max(2, len(df_closed) - 60), -1):
        if float(df_closed.loc[i, "low"]) > float(df_closed.loc[i - 2, "high"]):
            fvg_low, fvg_high = float(df_closed.loc[i - 2, "high"]), float(df_closed.loc[i, "low"])
            if is_retesting(low_p, high_p, close_p, fvg_low, fvg_high, RETEST_TOLERANCE_PCT):
                matched_zones.append(f"FVG ({fvg_low:.4f}-{fvg_high:.4f})")
                break

    # 3) Support Zone Retest
    if swing_lows:
        recent_sl = swing_lows[-1][1]
        if is_retesting(low_p, high_p, close_p, recent_sl, recent_sl, RETEST_TOLERANCE_PCT):
            matched_zones.append(f"Support (~{recent_sl:.4f})")

    # 4) Bullish Trendline Retest
    if len(swing_lows) >= 2:
        (i1, p1), (i2, p2) = swing_lows[-2], swing_lows[-1]
        if i2 > i1:
            sub_len = len(df_closed.tail(SWING_LOOKBACK))
            slope = (p2 - p1) / max(1, (i2 - i1))
            tl_val = float(p2 + slope * ((sub_len - 1) - i2))
            if tl_val > 0 and is_retesting(low_p, high_p, close_p, tl_val, tl_val, RETEST_TOLERANCE_PCT):
                matched_zones.append(f"Trendline (~{tl_val:.4f})")

    # 5) Fibonacci Retest (0.5, 0.618, 0.786)
    if swing_highs and swing_lows:
        last_sh = swing_highs[-1][1]
        last_sl = swing_lows[-1][1]
        if last_sh > last_sl:
            diff = last_sh - last_sl
            fib_levels = {
                "Fib 0.5": last_sh - 0.5 * diff,
                "Fib 0.618": last_sh - 0.618 * diff,
                "Fib 0.786": last_sh - 0.786 * diff,
            }
            for label, lvl in fib_levels.items():
                if is_retesting(low_p, high_p, close_p, lvl, lvl, FIB_RETEST_TOLERANCE_PCT):
                    matched_fibs.append(f"{label} (~{lvl:.4f})")

    return len(matched_zones) > 0, len(matched_fibs) > 0, matched_zones, matched_fibs


# ==========================================
# MANDATORY 12 BULLISH CANDLESTICK PATTERNS
# (সর্বশেষ ক্লোজ হওয়া ক্যান্ডেল df_closed.iloc[-1] ভিত্তিক)
# ==========================================
def detect_closed_bullish_patterns(df_closed: pd.DataFrame) -> list[str]:
    """
    সবসময় সর্বশেষ ক্লোজ হওয়া ক্যান্ডেল (df_closed.iloc[-1]) এবং তার আগের ক্লোজড ক্যান্ডেলগুলো
    দিয়ে ১২টি বুলিশ ক্যান্ডেলস্টিক প্যাটার্নের যেকোনো ১টি শনাক্ত করে।
    """
    if len(df_closed) < 3:
        return []

    found = []
    c0 = df_closed.iloc[-1]
    c1 = df_closed.iloc[-2]
    c2 = df_closed.iloc[-3]

    def props(row):
        o = float(row["open"])
        h = float(row["high"])
        l = float(row["low"])
        c = float(row["close"])
        rng = max(h - l, 1e-9)
        body = abs(c - o)
        upper_wick = h - max(o, c)
        lower_wick = min(o, c) - l
        bull = c > o
        bear = c < o
        return o, h, l, c, rng, body, upper_wick, lower_wick, bull, bear

    o0, h0, l0, c0_p, rng0, body0, uw0, lw0, bull0, bear0 = props(c0)
    o1, h1, l1, c1_p, rng1, body1, uw1, lw1, bull1, bear1 = props(c1)
    o2, h2, l2, c2_p, rng2, body2, uw2, lw2, bull2, bear2 = props(c2)

    # 1. Hammer
    if lw0 >= body0 * 2.0 and uw0 <= body0 * 0.5 and body0 > 0:
        found.append("Hammer")

    # 2. Inverted Hammer
    if uw0 >= body0 * 2.0 and lw0 <= body0 * 0.5 and body0 > 0:
        found.append("Inverted Hammer")

    # 3. Dragonfly Doji
    if body0 <= rng0 * 0.1 and lw0 >= rng0 * 0.65 and uw0 <= rng0 * 0.15:
        found.append("Dragonfly Doji")

    # 4. Bullish Marubozu
    if bull0 and body0 >= rng0 * 0.85 and uw0 <= rng0 * 0.08 and lw0 <= rng0 * 0.08:
        found.append("Bullish Marubozu")

    # 5. Spinning Top
    if body0 <= rng0 * 0.35 and uw0 >= body0 * 0.8 and lw0 >= body0 * 0.8:
        found.append("Spinning Top")

    # 6. Bullish Harami
    if bear1 and bull0 and body1 > 0:
        if max(o0, c0_p) <= max(o1, c1_p) and min(o0, c0_p) >= min(o1, c1_p):
            found.append("Bullish Harami")

    # 7. Bullish Engulfing
    if bear1 and bull0:
        if c0_p >= max(o1, c1_p) and o0 <= min(o1, c1_p):
            found.append("Bullish Engulfing")

    # 8. Tweezer Bottom
    if abs(l1 - l0) / max(l0, 1e-9) <= 0.002 and bull0 and (bear1 or abs(c1_p - o1) <= rng1 * 0.2):
        found.append("Tweezer Bottom")

    # 9. Morning Star
    mid2 = (o2 + c2_p) / 2.0
    if bear2 and (body1 <= rng1 * 0.35) and bull0 and (c0_p > mid2):
        found.append("Morning Star")

    # 10. Three White Soldiers
    if bull2 and bull1 and bull0 and (c1_p > c2_p) and (c0_p > c1_p) and (body2 >= rng2 * 0.55) and (body1 >= rng1 * 0.55) and (body0 >= rng0 * 0.55):
        found.append("Three White Soldiers")

    # 11. Morning Doji Star
    if bear2 and (body1 <= rng1 * 0.12) and bull0 and (c0_p > mid2):
        found.append("Morning Doji Star")

    # 12. Three Inside Up
    if bear2 and bull1 and (max(o1, c1_p) <= o2) and (min(o1, c1_p) >= c2_p) and bull0 and (c0_p > h2):
        found.append("Three Inside Up")

    return found


# ==========================================
# VOLUME, RSI & HTF BIAS CHECKS
# ==========================================
def check_volume_spike(df_closed: pd.DataFrame) -> tuple[bool, float, str]:
    last_vol = float(df_closed["volume"].iloc[-1])
    prev_vol = float(df_closed["volume"].iloc[-2])
    avg_vol_20 = float(df_closed["volume"].tail(21).iloc[:-1].mean())
    mult = last_vol / max(avg_vol_20, 1e-9)
    spike_ok = (mult >= 1.25) and (last_vol >= prev_vol * 0.9)
    desc = f"Vol {mult:.2f}x ({'Spike' if spike_ok else 'Normal'})"
    return spike_ok, mult, desc


def get_htf_bias(df_4h_closed: pd.DataFrame | None, df_1d_closed: pd.DataFrame | None) -> tuple[bool, str]:
    votes = []
    bull_count = 0
    for label, d in [("4h", df_4h_closed), ("1d", df_1d_closed)]:
        if d is not None and len(d) >= 50:
            ema50 = float(d["close"].ewm(span=50, adjust=False).mean().iloc[-1])
            close_p = float(d["close"].iloc[-1])
            is_b = close_p >= ema50
            if is_b:
                bull_count += 1
            votes.append(f"{label}:{'BULL' if is_b else 'BEAR'}")
    if not votes:
        return True, "N/A"
    return bull_count >= 1, " | ".join(votes)


# ==========================================
# SETUP EVALUATION & PERCENTAGE SCORING
# ==========================================
def evaluate_tf_setup(
    symbol: str,
    tf: str,
    df: pd.DataFrame,
    btc_chg_24h: float,
    htf_ok: bool,
    htf_bias_str: str,
) -> dict:
    # সর্বশেষ চলমান (running) ক্যান্ডেল বাদ দিয়ে সর্বশেষ ক্লোজড ক্যান্ডেলের ওপর ভিত্তি করে বিশ্লেষণ
    df_closed = df.iloc[:-1].reset_index(drop=True)
    last_closed = df_closed.iloc[-1]
    price = float(last_closed["close"])

    # Pump guard
    base_price = float(df_closed["close"].iloc[-4]) if len(df_closed) >= 4 else float(last_closed["open"])
    recent_gain_pct = ((price - base_price) / max(base_price, 1e-9)) * 100.0
    pumped = recent_gain_pct >= MAX_RECENT_PUMP_PCT

    # Mandatory Candle Confirmation (12 bullish patterns on closed candle)
    patterns = detect_closed_bullish_patterns(df_closed)
    candle_ok = len(patterns) > 0

    # Swings & SMC
    swing_highs, swing_lows = find_swings(df_closed, SWING_LOOKBACK)
    discount_ok, discount_desc, range_low = check_discount_zone(df_closed, price, swing_highs, swing_lows)
    zone_retest_ok, fib_retest_ok, matched_zones, matched_fibs = check_retested_zones_and_fib(df_closed, swing_highs, swing_lows)
    vol_ok, vol_mult, vol_desc = check_volume_spike(df_closed)

    sweep_ok, swing_desc = check_eql_and_sweep(df_closed, swing_lows)

    rsi_series = calc_rsi_series(df_closed["close"], 14)
    rsi_now = float(rsi_series.iloc[-1])
    rsi_prev = float(rsi_series.iloc[-2]) if len(rsi_series) >= 2 else rsi_now
    rsi_up_ok = (rsi_now <= 58.0) and (rsi_now > rsi_prev)

    btc_ok = btc_chg_24h > MAX_BTC_DROP_24H_PCT
    htf_btc_ok = htf_ok and btc_ok

    # Strong Points (অন্তত ২টি মিলতেই হবে) -> মোট 55% ওয়েটেজ
    strong_items = [
        ("Retested Zone", zone_retest_ok, 15, f"Retested: {', '.join(matched_zones)}" if zone_retest_ok else "No Retested OB/FVG/Sup/TL"),
        ("Retested Fib", fib_retest_ok, 15, f"Fib: {', '.join(matched_fibs)}" if fib_retest_ok else "No Retested Fib (0.5/0.618/0.786)"),
        ("SMC Discount", discount_ok, 15, discount_desc),
        ("Volume Spike", vol_ok, 10, vol_desc),
    ]

    # Secondary Points (অন্তত ২টি মিলতেই হবে) -> মোট 30% ওয়েটেজ
    secondary_items = [
        ("Swing/EQL Sweep", sweep_ok, 10, swing_desc),
        ("Bottom RSI Up", rsi_up_ok, 10, f"RSI {rsi_prev:.1f}->{rsi_now:.1f}"),
        ("HTF & BTC Guard", htf_btc_ok, 10, f"HTF {htf_bias_str} | BTC {btc_chg_24h:+.2f}%"),
    ]

    # Mandatory Candle Confirmation -> 15% ওয়েটেজ (সবসময় থাকতে হবে)
    candle_pts = 15 if candle_ok else 0

    strong_count = sum(1 for _, ok, _, _ in strong_items if ok)
    secondary_count = sum(1 for _, ok, _, _ in secondary_items if ok)

    total_pct = float(candle_pts)
    met = []
    unmet = []

    if candle_ok:
        met.append(f"✅ [MANDATORY] Candle: {', '.join(patterns)} (+15%)")
    else:
        unmet.append("⬜ [MANDATORY] No closed bullish pattern (0%)")

    for name, ok, pts, detail in strong_items:
        if ok:
            total_pct += pts
            met.append(f"✅ [STRONG] {name}: {detail} (+{pts}%)")
        else:
            unmet.append(f"⬜ [STRONG] {name}: {detail}")

    for name, ok, pts, detail in secondary_items:
        if ok:
            total_pct += pts
            met.append(f"✅ [SEC] {name}: {detail} (+{pts}%)")
        else:
            unmet.append(f"⬜ [SEC] {name}: {detail}")

    if pumped:
        total_pct = max(0.0, total_pct - 35.0)
        unmet.append(f"⛔ Pumped ({recent_gain_pct:+.1f}%) penalty applied")

    structure_eligible = (
        candle_ok
        and (not pumped)
        and (strong_count >= MIN_STRONG_COUNT)
        and (secondary_count >= MIN_SECONDARY_COUNT)
    )

    entry = price
    sl_ref = min(range_low, float(last_closed["low"]))
    sl = min(sl_ref * 0.99, entry * 0.96)
    risk_amt = max(entry - sl, entry * 0.01)
    tp1 = entry + 2 * risk_amt
    tp2 = entry + 3 * risk_amt
    est_risk_pct = (abs(entry - sl) / max(entry, 1e-9)) * 100

    return {
        "tf": tf,
        "conf_pct": total_pct,
        "eligible": structure_eligible,
        "candle_ok": candle_ok,
        "strong_count": strong_count,
        "secondary_count": secondary_count,
        "pumped": pumped,
        "recent_gain_pct": recent_gain_pct,
        "entry": entry,
        "sl": sl,
        "tp1": tp1,
        "tp2": tp2,
        "est_risk_pct": est_risk_pct,
        "patterns_str": ", ".join(patterns) if patterns else "None",
        "zones_str": ", ".join(matched_zones) if matched_zones else "None",
        "fibs_str": ", ".join(matched_fibs) if matched_fibs else "None",
        "discount_desc": discount_desc,
        "swing_desc": swing_desc,
        "vol_desc": vol_desc,
        "rsi_now": rsi_now,
        "rsi_prev": rsi_prev,
        "htf_bias": htf_bias_str,
        "met": met,
        "unmet": unmet,
    }


def format_alert(ex_name: str, symbol: str, best: dict, all_scores: dict) -> str:
    clean_sym = symbol.replace("/", "")
    tf_line = " | ".join([f"{t}: {s:.0f}%" for t, s in all_scores.items()])
    met_text = "\n".join(best["met"])
    unmet_text = "\n".join(best["unmet"]) if best["unmet"] else "None"

    return (
        f"🟢 *SMC BOTTOM REVERSAL ALERT*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🏦 Exchange: *{ex_name}*\n"
        f"🪙 Coin: `{clean_sym}`\n"
        f"🕒 TF (Closed Candle): *{best['tf']}*\n"
        f"📊 Total Score: *{best['conf_pct']:.0f}%*\n"
        f"🧩 Counts: *Strong {best['strong_count']}/4 | Sec {best['secondary_count']}/3*\n"
        f"🧭 All TFs: `{tf_line}`\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 Ref Entry: `{best['entry']:.6f}`\n"
        f"🛑 Ref SL: `{best['sl']:.6f}`\n"
        f"🏁 TP1 (2R): `{best['tp1']:.6f}`\n"
        f"🏆 TP2 (3R): `{best['tp2']:.6f}`\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🛡️ Est. Risk: *{best['est_risk_pct']:.2f}%*\n"
        f"🕯️ Closed Pattern: `{best['patterns_str']}`\n"
        f"📉 SMC Zone: `{best['discount_desc']}`\n"
        f"🎯 Retested Zone: `{best['zones_str']}`\n"
        f"📐 Fib Retest: `{best['fibs_str']}`\n"
        f"🔎 Swing/Sweep: `{best['swing_desc']}`\n"
        f"📈 RSI/Vol: `{best['rsi_prev']:.1f}->{best['rsi_now']:.1f}` | {best['vol_desc']}\n\n"
        f"*Matched Checks:*\n"
        f"{met_text}\n\n"
        f"*Other / Unmet Checks:*\n"
        f"{unmet_text}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ *CLOSED-CANDLE BOTTOM WATCH — VERIFY ON CHART.*"
    )


# ==========================================
# MAIN SCANNER LOOP
# ==========================================
def main():
    start_time = time.time()
    last_alert_time = load_alert_state()
    all_coins = load_all_coins()

    if not all_coins:
        print("কোনো কয়েন লোড করা যায়নি।")
        return

    cursor = 0
    while True:
        if time.time() - start_time >= MAX_RUNTIME_SECONDS:
            print("MAX_RUNTIME_SECONDS পূর্ণ হয়েছে। বের হচ্ছি...")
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

        for ex_name, symbol in batch:
            if time.time() - start_time >= MAX_RUNTIME_SECONDS:
                break
            try:
                dfs = {}
                for tf in TIMEFRAMES:
                    dfs[tf] = fetch_df(ex_name, symbol, tf, limit=160)

                df_4h_closed = dfs["4h"].iloc[:-1] if "4h" in dfs and len(dfs["4h"]) > 1 else None
                df_1d_closed = dfs["1d"].iloc[:-1] if "1d" in dfs and len(dfs["1d"]) > 1 else None
                htf_ok, htf_bias_str = get_htf_bias(df_4h_closed, df_1d_closed)

                results = []
                all_scores = {}
                for tf in TIMEFRAMES:
                    res = evaluate_tf_setup(symbol, tf, dfs[tf], btc_chg, htf_ok, htf_bias_str)
                    results.append(res)
                    all_scores[tf] = res["conf_pct"]

                tf_priority = {"1d": 3, "4h": 2, "1h": 1}
                best = max(results, key=lambda x: (x["eligible"], x["conf_pct"], tf_priority.get(x["tf"], 0)))

                now = time.time()
                last_sent = last_alert_time.get(symbol, 0)

                if (
                    best["eligible"]
                    and best["conf_pct"] >= MIN_CONFIRMATION_PCT
                    and (now - last_sent >= COOLDOWN_SECONDS)
                ):
                    msg = format_alert(ex_name, symbol, best, all_scores)
                    print("\n" + msg)
                    send_telegram(msg)
                    last_alert_time[symbol] = now
                    save_alert_state(last_alert_time)
                else:
                    print(
                        f"[{ex_name}] {symbol} -> {best['tf']} ({best['conf_pct']:.0f}%) "
                        f"[Eligible={best['eligible']} | S={best['strong_count']} | Sec={best['secondary_count']} | {best['patterns_str']}]"
                    )
            except Exception as e:
                print(f"[{ex_name}] {symbol} error:", e)

        elapsed = time.time() - cycle_start
        sleep_time = max(10, CYCLE_SLEEP_SECONDS - elapsed)
        time.sleep(sleep_time)


if __name__ == "__main__":
    main()
