"""
Generate next-month stock picks for active strategies.

Reads current momentum ratios from stock_performance (already computed by
app/momentum.py after each daily sync), re-normalises z-scores within each
strategy's universe (market_cap >= MIN_MARKET_CAP_CR, and for Simple Momentum
(Nifty) also Nifty Total Market membership), and writes the top-15 selections to
web/src/data/strategy_picks.json.

It also refreshes the dated Nifty Total Market snapshot (app/nifty_universe.py),
so the Simple Momentum (Nifty) backtests use the list in force each month.
The current list also goes to web/src/data/nifty_total_market.json for the
Nifty Total Market filter on /stocks.

Run this AFTER the momentum calculation step every day.  On the evening of
the last trading day of the month the file will contain the exact stocks that
each strategy will hold next month, so picks are visible before the first
trading day's market open.
"""

import json
import os
import sys
import numpy as np
import pandas as pd
from datetime import datetime
from sqlalchemy import text
from dotenv import load_dotenv

base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# DATABASE_URL and MIN_MARKET_CAP_CR come from the environment (GitHub secrets / repo variable
# in CI, web/.env locally). The universe cutoff is the same MIN_MARKET_CAP_CR the backtest
# scripts read, so the picks always match the stocks the strategies actually hold.
load_dotenv(os.path.join(base_dir, 'web', '.env'))

sys.path.append(base_dir)
from app.database import DatabaseManager
from app.price_bands import latest_band_map, stop_pct_for_band
from app.nifty_universe import refresh_snapshot, symbols_for as nifty_symbols_for, source_for as nifty_source_for, write_web_list

def get_min_market_cap_cr() -> float:
    val = os.getenv('MIN_MARKET_CAP_CR')
    if not val:
        raise SystemExit('MIN_MARKET_CAP_CR is not set (GitHub repo variable in CI, web/.env locally).')
    return float(val)


def zscore_col(series: pd.Series) -> pd.Series:
    std = series.std()
    if std == 0 or pd.isna(std):
        return pd.Series(0.0, index=series.index)
    return (series - series.mean()) / std


def pick_top_n(df: pd.DataFrame, z_cols: list[str], n: int = 15) -> pd.DataFrame:
    """Re-normalise z-scores within df and return top-n rows."""
    for col in z_cols:
        df[f'z_{col}_local'] = zscore_col(df[col])
    df['weighted_z'] = df[[f'z_{col}_local' for col in z_cols]].mean(axis=1)
    return (
        df.nlargest(n, 'weighted_z')
        .reset_index(drop=True)
        .assign(rank=lambda d: d.index + 1)
    )


def _num(v, digits=4):
    return round(float(v), digits) if pd.notna(v) else None


def format_picks(df: pd.DataFrame, bands: dict, last_close: dict) -> list[dict]:
    rows = []
    for _, r in df.iterrows():
        vol = r.get('volatility')
        band = bands.get(r['nse_symbol'])
        stop_pct = stop_pct_for_band(band)
        close = last_close.get(int(r['stock_id']))
        rows.append({
            'rank':    int(r['rank']),
            'symbol':  r['nse_symbol'],
            'name':    r.get('name') or r['nse_symbol'],
            'market_cap_cr': int(round(r['market_cap'] / 1e7)) if r['market_cap'] else None,
            'weighted_z':    round(float(r['weighted_z']), 4),
            # mr_* = return / annualised volatility (the momentum ratio the score uses);
            # ret_* = the plain price return over the period (mr x volatility).
            'mr_1m':   _num(r.get('mr_1m')),
            'mr_3m':   _num(r.get('mr_3m')),
            'mr_6m':   _num(r.get('mr_6m')),
            'mr_1y':   _num(r.get('mr_1y')),
            'ret_1m':  _num(r.get('mr_1m') * vol) if pd.notna(vol) and pd.notna(r.get('mr_1m')) else None,
            'ret_3m':  _num(r.get('mr_3m') * vol) if pd.notna(vol) and pd.notna(r.get('mr_3m')) else None,
            'ret_6m':  _num(r.get('mr_6m') * vol) if pd.notna(vol) and pd.notna(r.get('mr_6m')) else None,
            'ret_1y':  _num(r.get('mr_1y') * vol) if pd.notna(vol) and pd.notna(r.get('mr_1y')) else None,
            # GTT stop just inside the circuit limit (app/price_bands.py). The real stop price is
            # buy price x (1 - stop_pct/100); stop_price_at_close uses the latest close as a guide.
            'band':     band,
            'stop_pct': stop_pct,
            'last_close': round(close, 2) if close else None,
            'stop_price_at_close': round(close * (1 - stop_pct / 100), 2) if close else None,
        })
    return rows


def main():
    db = DatabaseManager()
    session = db.Session()

    min_mcap_cr = get_min_market_cap_cr()
    min_mcap    = min_mcap_cr * 1e7

    print(f"Fetching High Cap stocks (market_cap >= {min_mcap_cr} Cr)...")

    rows = session.execute(text("""
        SELECT
            s.id        AS stock_id,
            s.nse_symbol,
            s.name,
            s.market_cap,
            sp.volatility,
            sp.mr_1m,
            sp.mr_3m,
            sp.mr_6m,
            sp.mr_1y,
            sp.updated_at
        FROM stocks s
        JOIN stock_performance sp ON sp.stock_id = s.id
        WHERE s.is_active = true
          AND s.market_cap >= :min_mcap
          AND sp.mr_3m IS NOT NULL
          AND sp.mr_6m IS NOT NULL
          AND sp.mr_1y IS NOT NULL
    """), {'min_mcap': min_mcap}).fetchall()

    last_close = {int(r.stock_id): float(r.close_price) for r in session.execute(text("""
        SELECT DISTINCT ON (stock_id) stock_id, close_price
        FROM daily_prices
        WHERE stock_id = ANY(:ids) AND close_price IS NOT NULL
        ORDER BY stock_id, date DESC
    """), {'ids': [int(r.stock_id) for r in rows]}).fetchall()} if rows else {}

    session.close()

    df = pd.DataFrame(rows, columns=[
        'stock_id', 'nse_symbol', 'name', 'market_cap',
        'volatility', 'mr_1m', 'mr_3m', 'mr_6m', 'mr_1y', 'updated_at'
    ])

    print(f"  {len(df)} eligible stocks found.")

    if df.empty:
        print("No data — exiting.")
        return

    # Infer the data-as-of date from the most common updated_at value
    try:
        as_of = pd.to_datetime(df['updated_at']).dt.date.mode()[0].isoformat()
    except Exception:
        as_of = datetime.now().date().isoformat()

    # Circuit limits: today's NSE list; if NSE can't be reached keep the bands from the last run
    out_path = os.path.join(base_dir, 'web', 'src', 'data', 'strategy_picks.json')
    bands = latest_band_map()
    bands_source = 'nse_sec_list'
    if bands is None:
        print("  Warning: NSE band list unavailable; reusing bands from the previous strategy_picks.json")
        bands, bands_source = {}, 'previous_run'
        try:
            with open(out_path) as f:
                prev = json.load(f)
            for pk in prev.get('picks', {}).values():
                for st in pk.get('stocks', []):
                    if 'band' in st:
                        bands[st['symbol']] = st['band']
        except Exception:
            pass

    # Nifty Total Market list: save today's NSE list if it changed, then use the list in force today
    nifty_status = refresh_snapshot()
    today = datetime.now().date()
    nifty_symbols = nifty_symbols_for(today)
    nifty_source = nifty_source_for(today)
    print(f"  Nifty Total Market list: {nifty_status} ({nifty_source}, {len(nifty_symbols)} symbols)")
    write_web_list(today)
    df_nifty = df[df['nse_symbol'].isin(nifty_symbols)]
    df_quick = df[df['mr_1m'].notna()]

    # ── Strategy 1: Momentum (3M + 6M + 1Y) ─────────────────────────────────
    # Used by: Momentum Strategy, Momentum + 10% Stop
    mom_picks = pick_top_n(df.copy(), ['mr_3m', 'mr_6m', 'mr_1y'])

    # ── Strategy 2: Simple Momentum (6M + 1Y only) ───────────────────────────
    # Used by: Simple Momentum (High Cap), Simple Momentum (High Cap) + 10% Stop
    simple_picks = pick_top_n(df.copy(), ['mr_6m', 'mr_1y'])

    # ── Strategy 3: Simple Momentum (Nifty): 6M + 1Y within Nifty Total Market ─
    # Used by: Simple Momentum (Nifty), Simple Momentum (Nifty) + 10% Stop
    simple_nifty_picks = pick_top_n(df_nifty.copy(), ['mr_6m', 'mr_1y'])

    # ── Strategy 3b: Momentum (Nifty): 3M + 6M + 1Y within Nifty Total Market ─
    # Used by: Momentum (Nifty), Momentum (Nifty) + 10% Stop
    mom_nifty_picks = pick_top_n(df_nifty.copy(), ['mr_3m', 'mr_6m', 'mr_1y'])

    # ── Strategy 4: Quick Momentum (1M + 3M + 6M + 1Y) ───────────────────────
    # Used by: Quick Momentum, Quick Momentum + 10% Stop
    quick_picks = pick_top_n(df_quick.copy(), ['mr_1m', 'mr_3m', 'mr_6m', 'mr_1y'])

    output = {
        'generated_at': datetime.now().isoformat(timespec='seconds'),
        'as_of_date':   as_of,
        'universe':     f'High Cap (market_cap >= {min_mcap_cr:g} Cr)',
        'min_market_cap_cr': min_mcap_cr,
        'universe_size': int(len(df)),
        'bands_source': bands_source,
        'picks': {
            'momentum': {
                'description': 'Top 15 by 3M + 6M + 1Y momentum (equal weight)',
                'lookbacks': ['3m', '6m', '1y'],
                'universe': f'High Cap (market_cap >= {min_mcap_cr:g} Cr)',
                'universe_size': int(len(df)),
                'used_by': [
                    'Momentum Strategy',
                    'Momentum + Circuit Stop',
                ],
                'stocks': format_picks(mom_picks, bands, last_close),
            },
            'simple_momentum_high_cap': {
                'description': 'Top 15 by 6M + 1Y momentum (equal weight)',
                'lookbacks': ['6m', '1y'],
                'universe': f'High Cap (market_cap >= {min_mcap_cr:g} Cr)',
                'universe_size': int(len(df)),
                'used_by': [
                    'Simple Momentum (High Cap)',
                    'Simple Momentum (High Cap) + 10% Stop',
                ],
                'stocks': format_picks(simple_picks, bands, last_close),
            },
            'simple_momentum_nifty': {
                'description': 'Top 15 Nifty Total Market stocks by 6M + 1Y momentum (equal weight)',
                'lookbacks': ['6m', '1y'],
                'universe': f'Nifty Total Market with market_cap >= {min_mcap_cr:g} Cr',
                'universe_size': int(len(df_nifty)),
                'nifty_list': nifty_source,
                'used_by': [
                    'Simple Momentum (Nifty)',
                    'Simple Momentum (Nifty) + 10% Stop',
                ],
                'stocks': format_picks(simple_nifty_picks, bands, last_close),
            },
            'momentum_nifty': {
                'description': 'Top 15 Nifty Total Market stocks by 3M + 6M + 1Y momentum (equal weight)',
                'lookbacks': ['3m', '6m', '1y'],
                'universe': f'Nifty Total Market with market_cap >= {min_mcap_cr:g} Cr',
                'universe_size': int(len(df_nifty)),
                'nifty_list': nifty_source,
                'used_by': [
                    'Momentum (Nifty)',
                    'Momentum (Nifty) + 10% Stop',
                ],
                'stocks': format_picks(mom_nifty_picks, bands, last_close),
            },
            'quick_momentum': {
                'description': 'Top 15 by 1M + 3M + 6M + 1Y momentum (equal weight)',
                'lookbacks': ['1m', '3m', '6m', '1y'],
                'universe': f'High Cap (market_cap >= {min_mcap_cr:g} Cr)',
                'universe_size': int(len(df_quick)),
                'used_by': [
                    'Quick Momentum',
                    'Quick Momentum + 10% Stop',
                ],
                'stocks': format_picks(quick_picks, bands, last_close),
            },
        },
    }

    with open(out_path, 'w') as f:
        json.dump(output, f, indent=2)

    print(f"\nPicks written to {out_path}")

    print(f"  As-of date : {as_of}")
    print(f"  Universe   : {len(df)} stocks")
    print(f"\nMomentum (3M+6M+1Y) — Top 15:")
    for s in output['picks']['momentum']['stocks']:
        print(f"  {s['rank']:>2}. {s['symbol']:<14}  z={s['weighted_z']:+.3f}  band={s['band']}  stop=-{s['stop_pct']:g}%")
    for key, label in [('simple_momentum_high_cap', 'Simple Momentum High Cap (6M+1Y)'),
                       ('simple_momentum_nifty', 'Simple Momentum Nifty (6M+1Y)'),
                       ('momentum_nifty', 'Momentum Nifty (3M+6M+1Y)'),
                       ('quick_momentum', 'Quick Momentum (1M+3M+6M+1Y)')]:
        pk = output['picks'][key]
        print(f"\n{label} — Top 15 of {pk['universe_size']}:")
        for s in pk['stocks']:
            print(f"  {s['rank']:>2}. {s['symbol']:<14}  z={s['weighted_z']:+.3f}")


if __name__ == '__main__':
    main()
