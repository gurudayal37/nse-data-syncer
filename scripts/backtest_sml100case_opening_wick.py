"""Backtest: fade the SML100CASE opening wick.

Idea: SML100CASE (Zerodha Nifty Smallcap 100 ETF) frequently prints a large
5-min candle right at the open (09:15-09:20) and fades for the rest of the
day. Strategy: rest a sell (short) limit order, priced some % above
yesterday's official close, that "fills" only if the opening candle's wick
reaches it; cover 5 minutes later.

Two phases:
  1. fetch_intraday() - pulls 5-min candles from Dhan's /v2/charts/intraday
     (max 90 days per request, chunked here), caches to a local CSV so
     re-running the backtest with different parameters doesn't re-hit the
     API.
  2. run_backtest() - simulates the fills day-by-day using daily close
     prices already in our `etf_daily_prices` table (yfinance-sourced) as
     "yesterday's close", against the cached Dhan intraday candles.

Fill logic per day, per threshold:
  entry_price = prev_close * (1 + threshold)
  - if first candle's open >= entry_price: filled at the open (gapped past
    the limit, so you'd have actually gotten the better, higher price)
  - elif first candle's high >= entry_price: filled at entry_price
  - else: no trade that day
Exit: close of the very next 5-min candle (i.e. ~5 min after the fill).
No stop loss - exits strictly on time, by design (v1 of the idea).

Costs: a flat ROUND_TRIP_COST_PCT is subtracted from every trade's gross
return to approximate STT (intraday, sell side, ~0.025%) + brokerage +
exchange/SEBI charges + GST + stamp duty + execution slippage. This is a
deliberately simple placeholder - tune it to your actual broker/plan.

Requires DHAN_CLIENT_ID, DHAN_PIN, DHAN_TOTP_SECRET, DATABASE_URL in
web/.env (same Dhan account already used by sync_dhan_indices.py etc).
"""
import sys, os, time, json
import pandas as pd
import pyotp
import requests
from datetime import datetime, timedelta
from dotenv import load_dotenv

base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(base_dir, 'web', '.env'))
sys.path.append(base_dir)
from app.database import DatabaseManager

DHAN_CLIENT_ID = os.getenv('DHAN_CLIENT_ID')
DHAN_PIN = os.getenv('DHAN_PIN')
DHAN_TOTP_SECRET = os.getenv('DHAN_TOTP_SECRET')
DHAN_TOKEN_URL = 'https://auth.dhan.co/app/generateAccessToken'
DHAN_INTRADAY_URL = 'https://api.dhan.co/v2/charts/intraday'

SYMBOL = 'SML100CASE'
SECURITY_ID = 758955  # NSE_EQ, from Dhan's instrument master (ZERODHAAMC - SML100CASE)
INTERVAL = '5'
CACHE_PATH = os.path.join(base_dir, 'data', f'{SYMBOL.lower()}_5min_dhan.csv')

THRESHOLDS = [0.0025, 0.005, 0.0075, 0.01, 0.015]  # 0.25% / 0.5% / 0.75% / 1% / 1.5%
ROUND_TRIP_COST_PCT = 0.10  # flat estimate: STT + brokerage + exchange/SEBI + GST + stamp duty + slippage


def generate_access_token() -> str:
    totp_code = pyotp.TOTP(DHAN_TOTP_SECRET).now()
    resp = requests.post(
        DHAN_TOKEN_URL,
        params={"dhanClientId": DHAN_CLIENT_ID, "pin": DHAN_PIN, "totp": totp_code},
        timeout=30,
    )
    resp.raise_for_status()
    data = resp.json()
    if 'accessToken' not in data:
        raise RuntimeError(f"Dhan token generation failed: {data.get('message', data)}")
    return data['accessToken']


def fetch_intraday_chunk(from_dt: str, to_dt: str, access_token: str, retries: int = 3) -> pd.DataFrame:
    payload = {
        "securityId": str(SECURITY_ID),
        "exchangeSegment": "NSE_EQ",
        "instrument": "EQUITY",
        "interval": INTERVAL,
        "oi": False,
        "fromDate": from_dt,
        "toDate": to_dt,
    }
    headers = {
        "Content-Type": "application/json",
        "access-token": access_token,
        "client-id": DHAN_CLIENT_ID,
    }
    for attempt in range(1, retries + 1):
        resp = requests.post(DHAN_INTRADAY_URL, json=payload, headers=headers, timeout=30)
        if resp.status_code == 429:
            time.sleep(2 * attempt)
            continue
        if resp.status_code != 200:
            print(f"    HTTP {resp.status_code}: {resp.text[:300]}")
            return pd.DataFrame()
        data = resp.json()
        if not data.get('timestamp'):
            return pd.DataFrame()
        df = pd.DataFrame({
            'datetime': pd.to_datetime(data['timestamp'], unit='s', utc=True).tz_convert('Asia/Kolkata').tz_localize(None),
            'open': data.get('open'),
            'high': data.get('high'),
            'low': data.get('low'),
            'close': data.get('close'),
            'volume': data.get('volume'),
        })
        return df
    print("    Giving up after repeated rate-limit errors")
    return pd.DataFrame()


def fetch_intraday(list_date: str, force: bool = False) -> pd.DataFrame:
    """Fetches full 5-min history since listing, chunked into <=90-day windows
    (Dhan's per-request limit), with a local CSV cache."""
    if not force and os.path.exists(CACHE_PATH):
        print(f"Using cached intraday data: {CACHE_PATH}")
        return pd.read_csv(CACHE_PATH, parse_dates=['datetime'])

    print("Fetching fresh 5-min intraday data from Dhan...")
    access_token = generate_access_token()

    start = pd.Timestamp(list_date)
    end = pd.Timestamp.now()
    chunks = []
    cur = start
    while cur < end:
        chunk_end = min(cur + timedelta(days=89), end)
        from_dt = cur.strftime('%Y-%m-%d 00:00:00')
        to_dt = chunk_end.strftime('%Y-%m-%d 23:59:59')
        print(f"  {from_dt} -> {to_dt}")
        df = fetch_intraday_chunk(from_dt, to_dt, access_token)
        if not df.empty:
            chunks.append(df)
            print(f"    {len(df)} candles")
        else:
            print("    (no data)")
        cur = chunk_end + timedelta(days=1)
        time.sleep(0.5)

    if not chunks:
        raise RuntimeError("No intraday data fetched from Dhan")

    full_df = pd.concat(chunks, ignore_index=True).drop_duplicates(subset='datetime').sort_values('datetime')
    full_df.to_csv(CACHE_PATH, index=False)
    print(f"Cached {len(full_df)} candles -> {CACHE_PATH}")
    return full_df


def load_daily_closes() -> pd.DataFrame:
    db = DatabaseManager()
    session = db.Session()
    try:
        from sqlalchemy import text
        rows = session.execute(text("""
            SELECT dp.date, dp.close_price
            FROM etf_daily_prices dp
            JOIN etfs e ON e.id = dp.etf_id
            WHERE e.symbol = :sym
            ORDER BY dp.date
        """), {'sym': SYMBOL}).fetchall()
    finally:
        session.close()
    df = pd.DataFrame(rows, columns=['date', 'close'])
    df['date'] = pd.to_datetime(df['date']).dt.normalize()
    return df


def run_backtest(intraday: pd.DataFrame, daily: pd.DataFrame) -> dict:
    intraday = intraday.copy()
    intraday['date'] = intraday['datetime'].dt.normalize()
    intraday = intraday.sort_values('datetime')

    daily = daily.sort_values('date').reset_index(drop=True)
    prev_close_by_date = {}
    for i in range(1, len(daily)):
        prev_close_by_date[daily.loc[i, 'date']] = daily.loc[i - 1, 'close']

    results = {t: [] for t in THRESHOLDS}
    trading_days = sorted(intraday['date'].unique())

    for day in trading_days:
        if day not in prev_close_by_date:
            continue
        prev_close = prev_close_by_date[day]
        day_candles = intraday[intraday['date'] == day].sort_values('datetime').reset_index(drop=True)
        if len(day_candles) < 2:
            continue

        first = day_candles.iloc[0]
        second = day_candles.iloc[1]

        for t in THRESHOLDS:
            entry_price = prev_close * (1 + t)
            if first['open'] >= entry_price:
                fill_price = first['open']
            elif first['high'] >= entry_price:
                fill_price = entry_price
            else:
                results[t].append({'date': day, 'filled': False})
                continue

            exit_price = second['close']
            gross_pct = (fill_price - exit_price) / fill_price * 100
            net_pct = gross_pct - ROUND_TRIP_COST_PCT
            results[t].append({
                'date': day, 'filled': True,
                'prev_close': prev_close, 'fill_price': fill_price, 'exit_price': exit_price,
                'gross_pct': gross_pct, 'net_pct': net_pct,
            })

    return results


def summarize(results: dict) -> pd.DataFrame:
    rows = []
    for t, trades in results.items():
        total_days = len(trades)
        filled = [x for x in trades if x['filled']]
        n_fill = len(filled)
        if n_fill == 0:
            rows.append({
                'threshold_pct': t * 100, 'total_days': total_days, 'fills': 0,
                'fill_rate_pct': 0, 'win_rate_pct': None, 'avg_gross_pct': None,
                'avg_net_pct': None, 'sum_net_pct': None, 'worst_trade_pct': None,
                'max_drawdown_pct': None,
            })
            continue

        net = [x['net_pct'] for x in filled]
        gross = [x['gross_pct'] for x in filled]
        wins = sum(1 for x in net if x > 0)

        cum = 0.0
        peak = 0.0
        max_dd = 0.0
        for v in net:
            cum += v
            peak = max(peak, cum)
            max_dd = min(max_dd, cum - peak)

        rows.append({
            'threshold_pct': round(t * 100, 2),
            'total_days': total_days,
            'fills': n_fill,
            'fill_rate_pct': round(n_fill / total_days * 100, 1),
            'win_rate_pct': round(wins / n_fill * 100, 1),
            'avg_gross_pct': round(sum(gross) / n_fill, 3),
            'avg_net_pct': round(sum(net) / n_fill, 3),
            'sum_net_pct': round(sum(net), 2),
            'worst_trade_pct': round(min(net), 3),
            'max_drawdown_pct': round(max_dd, 2),
        })
    return pd.DataFrame(rows)


def main():
    if not DHAN_CLIENT_ID or not DHAN_PIN or not DHAN_TOTP_SECRET:
        print("DHAN_CLIENT_ID / DHAN_PIN / DHAN_TOTP_SECRET not set in web/.env")
        sys.exit(1)

    daily = load_daily_closes()
    if daily.empty:
        raise RuntimeError(f"No daily price history found for {SYMBOL} in etf_daily_prices")
    list_date = daily['date'].min().strftime('%Y-%m-%d')
    print(f"{SYMBOL} daily history: {list_date} -> {daily['date'].max().date()} ({len(daily)} days)")

    intraday = fetch_intraday(list_date)
    print(f"Intraday candles: {len(intraday)}, {intraday['datetime'].min()} -> {intraday['datetime'].max()}")

    results = run_backtest(intraday, daily)
    summary = summarize(results)

    print("\n" + "=" * 100)
    print(f"{SYMBOL} opening-wick fade backtest (entry: pre-open sell limit above prev close; "
          f"exit: close of next 5-min candle; cost: {ROUND_TRIP_COST_PCT}% round trip)")
    print("=" * 100)
    print(summary.to_string(index=False))

    # Dump per-trade detail for every threshold (equity curves, monthly trend, etc.)
    for t in THRESHOLDS:
        detail_path = os.path.join(base_dir, 'data', f'{SYMBOL.lower()}_wick_fade_trades_{t}.csv')
        pd.DataFrame(results[t]).to_csv(detail_path, index=False)
    print(f"\nPer-trade detail for all thresholds -> data/{SYMBOL.lower()}_wick_fade_trades_<threshold>.csv")

    summary_path = os.path.join(base_dir, 'data', f'{SYMBOL.lower()}_wick_fade_summary.csv')
    summary.to_csv(summary_path, index=False)
    print(f"Summary -> {summary_path}")


if __name__ == '__main__':
    main()
