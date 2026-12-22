"""Keep stocks.is_fno in step with NSE's F&O (derivatives) segment.

Source: Dhan's instrument master, the same file sync_new_listings.py /
sync_sme_stocks.py / sync_etf_daily.py already use. Dhan rebuilds it daily
from the exchange contract files. A stock is in F&O exactly when it has live
NSE stock futures (EXCH_ID=NSE, SEGMENT=D, INSTRUMENT=FUTSTK), so:

- a stock NSE adds to F&O appears here when its first contracts list, and
- a stock NSE removes drops out after its last contract expires (NSE stops
  listing new months for it, so its remaining contracts just run off).

Matching is by nse_symbol, not ISIN: the F&O underlying symbol is the current
NSE symbol, and a few renamed stocks still have a stale row under the old
symbol sharing the same ISIN (e.g. TATAMOTORS -> TMPV), which ISIN matching
would flag instead of the row the app actually shows.

No Dhan login needed - the instrument master is a public file. Needs only
DATABASE_URL (from the environment, or web/.env for manual runs).

Run: python scripts/sync_fno_stocks.py [--dry-run]
"""
import argparse
import os
import sys

import pandas as pd
from dotenv import load_dotenv
from sqlalchemy import text

base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if not os.getenv('DATABASE_URL'):
    load_dotenv(os.path.join(base_dir, 'web', '.env'))
sys.path.append(base_dir)
from app.database import DatabaseManager

DHAN_SCRIP_MASTER_URL = 'https://images.dhan.co/api-data/api-scrip-master-detailed.csv'

# NSE has had 180-230 F&O stocks for years. A much smaller set means a
# truncated or broken download, and applying it would wrongly strip the flag
# from most of the market - so refuse instead.
MIN_PLAUSIBLE_FNO_STOCKS = 150


def load_fno_universe(source: str = DHAN_SCRIP_MASTER_URL) -> pd.DataFrame:
    """Return one row per F&O stock: symbol, lot_size (nearest expiry), last_expiry."""
    df = pd.read_csv(source, low_memory=False, usecols=[
        'EXCH_ID', 'SEGMENT', 'INSTRUMENT', 'UNDERLYING_SYMBOL', 'LOT_SIZE', 'SM_EXPIRY_DATE',
    ])
    fut = df[
        (df['EXCH_ID'] == 'NSE')
        & (df['SEGMENT'] == 'D')
        & (df['INSTRUMENT'] == 'FUTSTK')
        # Exchange dummy contracts (011NSETEST ... 181NSETEST, expiring 2036)
        & (~df['UNDERLYING_SYMBOL'].astype(str).str.contains('NSETEST', na=False))
    ].dropna(subset=['UNDERLYING_SYMBOL']).copy()
    fut['SM_EXPIRY_DATE'] = pd.to_datetime(fut['SM_EXPIRY_DATE']).dt.date
    fut = fut.sort_values(['UNDERLYING_SYMBOL', 'SM_EXPIRY_DATE'])

    g = fut.groupby('UNDERLYING_SYMBOL')
    out = pd.DataFrame({
        'lot_size': g['LOT_SIZE'].first(),       # nearest expiry
        'last_expiry': g['SM_EXPIRY_DATE'].max(),
    }).reset_index().rename(columns={'UNDERLYING_SYMBOL': 'symbol'})
    out['lot_size'] = out['lot_size'].round().astype('Int64')
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true', help='print changes, write nothing')
    ap.add_argument('--source', default=DHAN_SCRIP_MASTER_URL, help='instrument master URL or local CSV path')
    args = ap.parse_args()

    fno = load_fno_universe(args.source)
    print(f"Dhan instrument master: {len(fno)} F&O stocks")
    if len(fno) < MIN_PLAUSIBLE_FNO_STOCKS:
        sys.exit(f"Refusing to sync: only {len(fno)} F&O stocks found "
                 f"(expected >= {MIN_PLAUSIBLE_FNO_STOCKS}). Download looks broken.")

    furthest = fno['last_expiry'].max()
    exiting = fno[fno['last_expiry'] < furthest].sort_values('last_expiry')

    db = DatabaseManager()
    with db.engine.begin() as conn:
        rows = conn.execute(text("SELECT nse_symbol, is_fno FROM stocks WHERE nse_symbol IS NOT NULL")).fetchall()
        currently = {r.nse_symbol for r in rows if r.is_fno}
        known = {r.nse_symbol for r in rows}

        target = set(fno['symbol'])
        missing = sorted(target - known)
        target &= known
        added = sorted(target - currently)
        removed = sorted(currently - target)

        print(f"Added to F&O ({len(added)}): {', '.join(added) or '-'}")
        print(f"Removed from F&O ({len(removed)}): {', '.join(removed) or '-'}")
        if missing:
            print(f"WARNING: F&O stocks not in stocks table, skipped ({len(missing)}): {', '.join(missing)}")
        if len(exiting):
            print(f"Leaving F&O soon (no contract beyond their last expiry; furthest is {furthest}):")
            for r in exiting.itertuples():
                print(f"  {r.symbol}: last expiry {r.last_expiry}")

        if args.dry_run:
            print("Dry run - nothing written.")
            return

        if removed:
            conn.execute(text("""
                UPDATE stocks SET is_fno = FALSE, fno_lot_size = NULL, fno_last_expiry = NULL,
                       fno_updated_at = NOW()
                WHERE nse_symbol = ANY(:syms)
            """), {'syms': removed})

        # Refresh every live F&O stock's lot size / last expiry (they change
        # with NSE's periodic lot revisions and as new months list); stamp
        # fno_updated_at only when the flag itself flips.
        params = [
            {'sym': r.symbol,
             'lot': None if pd.isna(r.lot_size) else int(r.lot_size),
             'exp': r.last_expiry}
            for r in fno.itertuples() if r.symbol in target
        ]
        conn.execute(text("""
            UPDATE stocks SET
                fno_updated_at = CASE WHEN is_fno THEN fno_updated_at ELSE NOW() END,
                is_fno = TRUE, fno_lot_size = :lot, fno_last_expiry = :exp
            WHERE nse_symbol = :sym
        """), params)

    print(f"Done: {len(target)} stocks flagged F&O.")


if __name__ == '__main__':
    main()
