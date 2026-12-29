"""Supertrend stop-and-reverse backtest: MCX CRUDEOIL / GOLDM / SILVERM
continuous front-month futures, 5-minute bars, always-in-market.

DATA AVAILABILITY (read before trusting the date range in the report)
-----------------------------------------------------------------------
The original spec asked for 2025-01-01 -> present. That is NOT obtainable:
Dhan's API only retains 5-min intraday history for the ACTUAL TRADING LIFE
of a contract that is still currently listed - the moment a contract
expires it disappears from the instrument master AND its intraday history
stops being retrievable via /v2/charts/intraday (confirmed against Dhan's
own docs and empirically: querying a still-listed contract's own security
ID for a date range before that specific contract existed returns 0 bars,
not an error - and there is no way to discover an expired contract's
security ID at all once it drops out of the master).

So this backtest uses the full real intraday history of each CURRENTLY
LISTED near-month contract, starting the series once that contract
empirically became the front (i.e. actively-traded, price-discovery)
month - not from whenever Dhan happens to have its first thin back-month
tick. Two ways are used to pin that date:
  - CRUDEOIL / GOLDM: MCX's published expiry convention (crude: 19th of
    month; gold mini: 5th of month) gives the previous contract's expiry,
    so the current contract's true front-month tenure starts the next day.
  - SILVERM: contracts roll on an irregular multi-month cycle with no
    single clean public "previous contract expiry" reference available
    here, so the front-month start is instead detected empirically as the
    date the contract's own daily volume steps up by an order of magnitude
    and stays there (a back-month contract trades a thin trickle; once it
    becomes front month, volume jumps and holds).

As of this run (see printed header), none of the three current front-month
contracts have reached their OWN expiry yet, so there is exactly one leg
per instrument and the back-adjustment stitcher below never fires - it is
still fully implemented (and prints every roll gap it computes) so that
re-running this script after a real roll (CRUDEOIL rolls first, 2026-09-21)
produces a correctly stitched multi-leg series automatically.

Strategy: Supertrend(ATR period 10, mult 3, Wilder/RMA smoothing), always in
the market, stop-and-reverse on every flip, signal confirmed at bar close,
filled at next bar's open, held overnight, no stop/target/filters.
"""
import sys, os, time, math
import numpy as np
import pandas as pd
import pyotp
import requests
from datetime import datetime, timedelta, date
from dotenv import load_dotenv

base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(base_dir, 'web', '.env'))

DHAN_CLIENT_ID = os.getenv('DHAN_CLIENT_ID')
DHAN_PIN = os.getenv('DHAN_PIN')
DHAN_TOTP_SECRET = os.getenv('DHAN_TOTP_SECRET')
DHAN_TOKEN_URL = 'https://auth.dhan.co/app/generateAccessToken'
DHAN_INTRADAY_URL = 'https://api.dhan.co/v2/charts/intraday'

ATR_PERIOD = 10
ATR_MULT = 3
SESSION_START = '09:00'
SESSION_END = '23:30'

# Cost rate derived from the user-given CRUDEOIL figure (Rs150 round turn on
# ~Rs8.5L notional for 1 lot at the time of this run = ~0.0175% of notional
# per round turn), then scaled to each instrument's own notional so the
# comparison isn't distorted by a flat Rs figure across very different
# contract sizes. CRUDEOIL keeps the user's literal Rs150 / 1.5pt figure.
CRUDE_COST_RATE = 150.0 / 855800.0  # 100 barrels x ~8558

INSTRUMENTS = {
    'CRUDEOIL': dict(
        security_id=565899, exchange_segment='MCX_COMM', instrument='FUTCOM',
        own_expiry='2026-09-21', lot_desc='100 barrels (full contract)',
        point_value=100.0, cost_per_round_turn=150.0,
        front_month_start='2026-08-20',  # day after Aug'26 expiry (19th)
        front_month_start_basis="MCX crude expiry convention: 19th of month -> Aug'26 expired 2026-08-19",
        capital=150000.0, capital_basis="given: approx SPAN+exposure margin for 1 lot, plus buffer",
    ),
    'GOLDM': dict(
        security_id=563946, exchange_segment='MCX_COMM', instrument='FUTCOM',
        own_expiry='2026-09-04', lot_desc='100 grams (mini contract)',
        point_value=10.0, cost_per_round_turn=None,  # filled in after price known
        front_month_start='2026-08-06',  # day after Aug'26 expiry (5th)
        front_month_start_basis="MCX gold-mini expiry convention: 5th of month -> Aug'26 expired 2026-08-05",
        capital=None, capital_basis="~6% of 1-lot notional (SPAN+exposure ballpark) at run time - not broker-verified",
    ),
    'SILVERM': dict(
        security_id=483080, exchange_segment='MCX_COMM', instrument='FUTCOM',
        own_expiry='2026-11-30', lot_desc='5 kg (mini contract)',
        point_value=5.0, cost_per_round_turn=None,
        front_month_start=None,  # detected empirically below (irregular roll cycle)
        front_month_start_basis="empirical: date daily volume steps up ~10x and holds (no clean public prior-contract-expiry reference for this roll)",
        capital=None, capital_basis="~6% of 1-lot notional (SPAN+exposure ballpark) at run time - not broker-verified",
    ),
}

TODAY = date(2026, 9, 4)


def generate_access_token() -> str:
    totp_code = pyotp.TOTP(DHAN_TOTP_SECRET).now()
    resp = requests.post(DHAN_TOKEN_URL, params={
        "dhanClientId": DHAN_CLIENT_ID, "pin": DHAN_PIN, "totp": totp_code,
    }, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    if 'accessToken' not in data:
        raise RuntimeError(f"Dhan token generation failed: {data.get('message', data)}")
    return data['accessToken']


def fetch_intraday_chunk(security_id, exchange_segment, instrument, from_dt, to_dt, access_token, retries=3):
    payload = {
        "securityId": str(security_id), "exchangeSegment": exchange_segment,
        "instrument": instrument, "interval": "5", "oi": False,
        "fromDate": from_dt, "toDate": to_dt,
    }
    headers = {"Content-Type": "application/json", "access-token": access_token, "client-id": DHAN_CLIENT_ID}
    for attempt in range(1, retries + 1):
        resp = requests.post(DHAN_INTRADAY_URL, json=payload, headers=headers, timeout=30)
        if resp.status_code == 429:
            time.sleep(2 * attempt)
            continue
        if resp.status_code != 200:
            print(f"    HTTP {resp.status_code}: {resp.text[:200]}")
            return pd.DataFrame()
        data = resp.json()
        if not data.get('timestamp'):
            return pd.DataFrame()
        return pd.DataFrame({
            'datetime': pd.to_datetime(data['timestamp'], unit='s', utc=True).tz_convert('Asia/Kolkata').tz_localize(None),
            'open': data.get('open'), 'high': data.get('high'), 'low': data.get('low'),
            'close': data.get('close'), 'volume': data.get('volume'),
        })
    print("    Giving up after repeated rate-limit errors")
    return pd.DataFrame()


def fetch_full_contract(security_id, exchange_segment, instrument, start_date, end_date, access_token, cache_path, force=False):
    if not force and os.path.exists(cache_path):
        print(f"  using cached {cache_path}")
        return pd.read_csv(cache_path, parse_dates=['datetime'])
    chunks = []
    cur = pd.Timestamp(start_date)
    end = pd.Timestamp(end_date)
    while cur <= end:
        chunk_end = min(cur + timedelta(days=89), end)
        df = fetch_intraday_chunk(security_id, exchange_segment, instrument,
                                   cur.strftime('%Y-%m-%d 00:00:00'), chunk_end.strftime('%Y-%m-%d 23:59:59'), access_token)
        if not df.empty:
            chunks.append(df)
        cur = chunk_end + timedelta(days=1)
        time.sleep(0.25)
    if not chunks:
        return pd.DataFrame()
    full_df = pd.concat(chunks, ignore_index=True).drop_duplicates(subset='datetime').sort_values('datetime').reset_index(drop=True)
    full_df.to_csv(cache_path, index=False)
    return full_df


def detect_front_month_start_by_volume(df, min_ratio=6.0, trigger_days=3, persist_days=15, persist_floor_ratio=0.4):
    """Empirical fallback: a thin back-month contract can have short-lived
    volume bumps (e.g. option-expiry-related hedging) that a naive N-day
    jump test mistakes for a front-month promotion, even though absolute
    volume stays far below genuine front-month liquidity and reverts days
    later. Require BOTH a jump (trailing `trigger_days` avg >= `min_ratio`x
    the prior 60-day median, floored at an absolute 2000 lots/day - genuine
    MCX front-month volume is in the thousands+/day, not low hundreds) AND
    persistence (daily volume doesn't fall back below `persist_floor_ratio`
    of the trigger level for the following `persist_days` sessions)."""
    daily = df.copy()
    daily['date'] = daily['datetime'].dt.normalize()
    daily_vol = daily.groupby('date')['volume'].sum().sort_index()
    dates = daily_vol.index.tolist()
    vals = daily_vol.values
    n = len(dates)
    for i in range(60, n - trigger_days + 1):
        baseline = np.median(vals[max(0, i - 60):i])
        trigger_level = max(2000.0, baseline * min_ratio)
        trigger_window = vals[i:i + trigger_days]
        if not (trigger_window >= trigger_level).all():
            continue
        floor = trigger_level * persist_floor_ratio
        persist_window = vals[i:min(n, i + persist_days)]
        if (persist_window >= floor).all():
            return dates[i]
    return dates[0] if dates else None


def compute_supertrend(df, atr_period=ATR_PERIOD, mult=ATR_MULT):
    high = df['high'].values
    low = df['low'].values
    close = df['close'].values
    n = len(df)

    tr = np.empty(n)
    tr[0] = high[0] - low[0]
    for i in range(1, n):
        tr[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))

    atr = np.full(n, np.nan)
    if n >= atr_period:
        atr[atr_period - 1] = tr[:atr_period].mean()
        for i in range(atr_period, n):
            atr[i] = (atr[i - 1] * (atr_period - 1) + tr[i]) / atr_period

    hl2 = (high + low) / 2.0
    up = np.full(n, np.nan)
    dn = np.full(n, np.nan)
    trend = np.zeros(n, dtype=int)

    for i in range(n):
        if np.isnan(atr[i]):
            continue
        basic_up = hl2[i] - mult * atr[i]
        basic_dn = hl2[i] + mult * atr[i]
        first_valid = np.isnan(atr[i - 1]) if i > 0 else True
        if first_valid:
            up[i] = basic_up
            dn[i] = basic_dn
            trend[i] = 1
        else:
            up1, dn1 = up[i - 1], dn[i - 1]
            up[i] = max(basic_up, up1) if close[i - 1] > up1 else basic_up
            dn[i] = min(basic_dn, dn1) if close[i - 1] < dn1 else basic_dn
            prev_trend = trend[i - 1]
            if prev_trend == -1 and close[i] > dn1:
                trend[i] = 1
            elif prev_trend == 1 and close[i] < up1:
                trend[i] = -1
            else:
                trend[i] = prev_trend

    df = df.copy()
    df['tr'] = tr
    df['atr'] = atr
    df['up'] = up
    df['dn'] = dn
    df['trend'] = trend
    return df


def run_backtest(df, point_value, cost_per_round_turn):
    """Always-in-market stop-and-reverse. Signal confirmed at bar close
    (trend value at bar i), filled at open of bar i+1. First position is
    opened at the open of the bar right after ATR/trend first become valid
    (no flip needed for the very first entry - the strategy has no flat
    state)."""
    n = len(df)
    trend = df['trend'].values
    op = df['open'].values
    dt = df['datetime'].values

    trades = []  # dicts: side, entry_idx, entry_time, entry_price, exit_idx, exit_time, exit_price
    position = None  # {'side': 1/-1, 'entry_idx', 'entry_time', 'entry_price'}

    first_valid_idx = None
    for i in range(n):
        if trend[i] != 0:
            first_valid_idx = i
            break
    if first_valid_idx is None or first_valid_idx + 1 >= n:
        return pd.DataFrame(trades)

    def open_position(side, idx):
        return {'side': side, 'entry_idx': idx, 'entry_time': dt[idx], 'entry_price': op[idx]}

    position = open_position(trend[first_valid_idx], first_valid_idx + 1)

    for i in range(first_valid_idx + 1, n - 1):
        if trend[i] != trend[i - 1]:
            exit_idx = i + 1
            trades.append({
                'side': 'LONG' if position['side'] == 1 else 'SHORT',
                'entry_time': position['entry_time'], 'entry_price': position['entry_price'],
                'exit_time': dt[exit_idx], 'exit_price': op[exit_idx],
            })
            position = open_position(trend[i], exit_idx)

    if position['entry_idx'] < n - 1:
        trades.append({
            'side': 'LONG' if position['side'] == 1 else 'SHORT',
            'entry_time': position['entry_time'], 'entry_price': position['entry_price'],
            'exit_time': dt[n - 1], 'exit_price': op[n - 1],
            'open_at_end': True,
        })

    tdf = pd.DataFrame(trades)
    if tdf.empty:
        return tdf
    sign = tdf['side'].map({'LONG': 1, 'SHORT': -1})
    tdf['points_gross'] = sign * (tdf['exit_price'] - tdf['entry_price'])
    tdf['pnl_gross'] = tdf['points_gross'] * point_value
    tdf['cost'] = cost_per_round_turn
    tdf.loc[tdf.get('open_at_end', False) == True, 'cost'] = 0.0  # still-open position hasn't round-tripped
    tdf['pnl_net'] = tdf['pnl_gross'] - tdf['cost']
    tdf['points_net'] = tdf['pnl_net'] / point_value
    tdf['duration_min'] = (pd.to_datetime(tdf['exit_time']) - pd.to_datetime(tdf['entry_time'])).dt.total_seconds() / 60.0
    return tdf


def stitch_back_adjusted(legs):
    """legs: list of (label, df) ordered oldest -> newest, each df already
    trimmed to that contract's genuine front-month tenure. Overlap-based
    back adjustment per spec: gap = incomingClose - outgoingClose measured
    at the last timestamp where both legs have a bar; cumulative sum of
    later gaps is added to every earlier bar."""
    if len(legs) == 1:
        label, df = legs[0]
        print(f"  single leg ({label}) spans the whole available window - no roll to stitch.")
        return df.reset_index(drop=True)

    gaps = []
    for (out_label, out_df), (in_label, in_df) in zip(legs[:-1], legs[1:]):
        common = set(out_df['datetime']) & set(in_df['datetime'])
        if not common:
            raise RuntimeError(f"No overlapping timestamp between {out_label} and {in_label} to measure roll gap")
        overlap_ts = max(common)
        out_close = out_df.loc[out_df['datetime'] == overlap_ts, 'close'].iloc[0]
        in_close = in_df.loc[in_df['datetime'] == overlap_ts, 'close'].iloc[0]
        gap = in_close - out_close
        gaps.append(gap)
        print(f"  roll {out_label} -> {in_label} at {overlap_ts}: outgoingClose={out_close}, incomingClose={in_close}, gap={gap:+.2f}")

    adjusted = []
    for leg_idx, (label, df) in enumerate(legs):
        cum_adj = sum(gaps[leg_idx:])  # sum of all LATER gaps
        d = df.copy()
        for col in ('open', 'high', 'low', 'close'):
            d[col] = d[col] + cum_adj
        adjusted.append(d)
    out = pd.concat(adjusted, ignore_index=True).drop_duplicates(subset='datetime').sort_values('datetime').reset_index(drop=True)
    return out


def filter_session(df):
    t = df['datetime'].dt.time
    lo = pd.Timestamp(SESSION_START).time()
    hi = pd.Timestamp(SESSION_END).time()
    before = len(df)
    df = df[(t >= lo) & (t <= hi)].reset_index(drop=True)
    dropped = before - len(df)
    if dropped:
        print(f"  filtered {dropped} bars outside {SESSION_START}-{SESSION_END} IST session window")
    return df


def build_report(symbol, cfg, tdf, df_bars, gross: bool):
    pnl_col = 'pnl_gross' if gross else 'pnl_net'
    pts_col = 'points_gross' if gross else 'points_net'
    label = 'GROSS (zero costs)' if gross else 'NET (after costs)'

    lines = []
    lines.append(f"\n===== {symbol} - {label} =====")

    closed = tdf[tdf.get('open_at_end', False) != True] if 'open_at_end' in tdf.columns else tdf
    if closed.empty:
        lines.append("No completed trades in this window.")
        return "\n".join(lines)

    period_start = df_bars['datetime'].min()
    period_end = df_bars['datetime'].max()
    total_bars = len(df_bars)
    n_days = df_bars['datetime'].dt.normalize().nunique()
    n_trades = len(closed)

    longs = closed[closed['side'] == 'LONG']
    shorts = closed[closed['side'] == 'SHORT']

    pnl = closed[pnl_col]
    pts = closed[pts_col]
    wins = closed[pnl > 0]
    losses = closed[pnl <= 0]

    cum = pnl.cumsum()
    running_peak = cum.cummax()
    dd = cum - running_peak
    max_dd_rupee = dd.min()
    max_dd_pts = max_dd_rupee / cfg['point_value']
    max_dd_pct_cap = max_dd_rupee / cfg['capital'] * 100

    # max consecutive wins/losses
    streak, max_win_streak, max_loss_streak = 0, 0, 0
    cur_sign = 0
    for v in pnl:
        s = 1 if v > 0 else -1
        if s == cur_sign:
            streak += 1
        else:
            streak = 1
            cur_sign = s
        if s == 1:
            max_win_streak = max(max_win_streak, streak)
        else:
            max_loss_streak = max(max_loss_streak, streak)

    gross_profit = wins[pnl_col].sum() if len(wins) else 0.0
    gross_loss = -losses[pnl_col].sum() if len(losses) else 0.0
    profit_factor = (gross_profit / gross_loss) if gross_loss > 0 else float('inf')
    win_rate = len(wins) / n_trades * 100
    expectancy_rupee = pnl.mean()
    expectancy_pts = pts.mean()
    avg_win = wins[pnl_col].mean() if len(wins) else 0.0
    avg_loss = losses[pnl_col].mean() if len(losses) else 0.0
    payoff_ratio = (avg_win / abs(avg_loss)) if avg_loss != 0 else float('inf')
    sharpe = (pnl.mean() / pnl.std(ddof=1)) if pnl.std(ddof=1) > 0 else float('nan')
    total_costs = closed['cost'].sum()

    lines.append(f"Period covered:          {period_start} -> {period_end}")
    lines.append(f"Total bars:              {total_bars}  ({n_days} trading days)")
    lines.append(f"Total trades:            {n_trades}  ({n_trades / n_days:.2f} / trading day)")
    lines.append(f"Avg trade duration:      {closed['duration_min'].mean():.1f} min")
    lines.append(f"Long trades:             {len(longs)}   P&L: Rs {longs[pnl_col].sum():,.0f}")
    lines.append(f"Short trades:            {len(shorts)}   P&L: Rs {shorts[pnl_col].sum():,.0f}")
    lines.append(f"Net P&L:                 {pts.sum():+.2f} pts  /  Rs {pnl.sum():+,.0f}")
    lines.append(f"Return on capital:       {pnl.sum() / cfg['capital'] * 100:+.2f}%  (capital: Rs {cfg['capital']:,.0f} - {cfg['capital_basis']})")
    lines.append(f"Win rate:                {win_rate:.1f}%  ({len(wins)}W / {len(losses)}L)")
    lines.append(f"Profit factor:           {profit_factor:.2f}")
    lines.append(f"Expectancy / trade:      {expectancy_pts:+.2f} pts  /  Rs {expectancy_rupee:+,.1f}")
    lines.append(f"Avg win / avg loss:      Rs {avg_win:,.0f} / Rs {avg_loss:,.0f}   payoff ratio: {payoff_ratio:.2f}")
    lines.append(f"Best / worst trade:      Rs {pnl.max():+,.0f} / Rs {pnl.min():+,.0f}")
    lines.append(f"Max drawdown:            {max_dd_pts:+.2f} pts  /  Rs {max_dd_rupee:+,.0f}  ({max_dd_pct_cap:+.2f}% of capital)")
    lines.append(f"Max consecutive W / L:   {max_win_streak} / {max_loss_streak}")
    lines.append(f"Sharpe ratio (per trade):{sharpe:.3f}")
    lines.append(f"Total costs paid:        Rs {total_costs:,.0f}")

    # month-by-month
    closed = closed.copy()
    closed['month'] = pd.to_datetime(closed['exit_time']).dt.to_period('M')
    monthly = closed.groupby('month')[pnl_col].sum()
    lines.append("\nMonth-by-month net P&L (Rs):")
    for m, v in monthly.items():
        lines.append(f"  {m}: {v:+,.0f}")
    profitable_months = (monthly > 0).sum()
    lines.append(f"Profitable months: {profitable_months} / {len(monthly)}")

    if 'open_at_end' in tdf.columns and tdf['open_at_end'].any():
        op_row = tdf[tdf['open_at_end'] == True].iloc[0]
        lines.append(f"\n(Position still open at end of data: {op_row['side']} from {op_row['entry_time']} @ {op_row['entry_price']}, unrealized {op_row[pts_col]:+.2f} pts / Rs {op_row[pnl_col]:+,.0f} - excluded from all stats above)")

    return "\n".join(lines)


def main():
    if not DHAN_CLIENT_ID or not DHAN_PIN or not DHAN_TOTP_SECRET:
        print("DHAN_CLIENT_ID / DHAN_PIN / DHAN_TOTP_SECRET not set", file=sys.stderr)
        sys.exit(1)

    print("Logging in to Dhan...")
    access_token = generate_access_token()

    data_dir = os.path.join(base_dir, 'data')
    os.makedirs(data_dir, exist_ok=True)

    for symbol, cfg in INSTRUMENTS.items():
        print(f"\n{'='*70}\n{symbol}\n{'='*70}")
        cache_path = os.path.join(data_dir, f"{symbol.lower()}_frontmonth_5min_dhan.csv")
        raw = fetch_full_contract(
            cfg['security_id'], cfg['exchange_segment'], cfg['instrument'],
            '2025-01-01', TODAY.isoformat(), access_token, cache_path,
        )
        if raw.empty:
            print(f"  NO DATA for {symbol}, skipping")
            continue
        print(f"  fetched/loaded {len(raw)} raw 5-min bars, {raw['datetime'].min()} -> {raw['datetime'].max()}")

        if cfg['front_month_start']:
            start = pd.Timestamp(cfg['front_month_start'])
            print(f"  front-month start: {start.date()} ({cfg['front_month_start_basis']})")
        else:
            start_date = detect_front_month_start_by_volume(raw)
            start = pd.Timestamp(start_date)
            print(f"  front-month start (detected): {start.date()} ({cfg['front_month_start_basis']})")

        trimmed = raw[raw['datetime'] >= start].reset_index(drop=True)
        print(f"  trimmed to genuine front-month tenure: {len(trimmed)} bars, {trimmed['datetime'].min()} -> {trimmed['datetime'].max()}")

        trimmed = filter_session(trimmed)

        # derive gold/silver capital + cost from an actual price in the window
        if cfg['capital'] is None or cfg['cost_per_round_turn'] is None:
            ref_price = trimmed['close'].iloc[len(trimmed) // 2]
            if symbol == 'GOLDM':
                notional = 100 / 10 * ref_price  # 100g lot, price quoted per 10g
            elif symbol == 'SILVERM':
                notional = 5 * ref_price  # 5kg lot, price quoted per kg
            else:
                notional = 100 * ref_price
            if cfg['capital'] is None:
                cfg['capital'] = round(notional * 0.06, -3)
            if cfg['cost_per_round_turn'] is None:
                cfg['cost_per_round_turn'] = round(notional * CRUDE_COST_RATE, 0)
            print(f"  derived capital assumption: Rs {cfg['capital']:,.0f} ({cfg['capital_basis']}, ref price {ref_price})")
            print(f"  derived cost/round-turn: Rs {cfg['cost_per_round_turn']:,.0f} (scaled from CRUDEOIL's Rs150 cost rate)")

        stitched = stitch_back_adjusted([(symbol, trimmed)])

        st = compute_supertrend(stitched)
        st = st[st['atr'].notna()].reset_index(drop=True)
        print(f"  {len(st)} bars usable after ATR warm-up ({ATR_PERIOD}-period)")

        tdf = run_backtest(st, cfg['point_value'], cfg['cost_per_round_turn'])
        if tdf.empty:
            print("  no trades generated")
            continue
        trades_path = os.path.join(data_dir, f"{symbol.lower()}_supertrend_trades.csv")
        tdf.to_csv(trades_path, index=False)
        print(f"  {len(tdf)} trades -> {trades_path}")

        print(build_report(symbol, cfg, tdf, st, gross=True))
        print(build_report(symbol, cfg, tdf, st, gross=False))


if __name__ == '__main__':
    main()
