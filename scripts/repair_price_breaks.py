"""Find and repair split/bonus/consolidation breaks already stored in
daily_prices (mainboard), then recompute returns. For sme_daily_prices it only
reports and recomputes returns (see the note in main()).

Background: see app/price_sanity.py. The daily sync now sanitizes new data
on the way in; this script cleans up history that was stored before that,
or that slipped through anyway. Safe to re-run: a repaired series has no
suspicious jumps left, so it is not picked up again.

Usage:
    python scripts/repair_price_breaks.py                 # dry run, report only
    python scripts/repair_price_breaks.py --apply         # write repairs
    python scripts/repair_price_breaks.py --symbols MELSTAR,GPIL --apply
    python scripts/repair_price_breaks.py --board sme --apply
"""
import argparse
import os
import sys

import pandas as pd
from dotenv import load_dotenv
from sqlalchemy import text

base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(base_dir, 'web', '.env'))
sys.path.append(base_dir)

from app.database import DatabaseManager  # noqa: E402
from app.fetcher import fetch_split_factors  # noqa: E402
from app.price_sanity import SUSPECT_RATIO, sanitize_ohlcv  # noqa: E402

BOARDS = {
    'main': dict(prices='daily_prices', fk='stock_id', stocks='stocks', sym='nse_symbol'),
    'sme': dict(prices='sme_daily_prices', fk='sme_stock_id', stocks='sme_stocks', sym='symbol'),
}


def find_suspects(conn, b, symbols=None):
    """(stock_id, symbol) pairs that have at least one suspicious close-to-close jump."""
    sql = f"""
        WITH p AS (
            SELECT {b['fk']} AS sid, close_price AS c,
                   LAG(close_price) OVER (PARTITION BY {b['fk']} ORDER BY date) AS pc
            FROM {b['prices']}
        )
        SELECT DISTINCT s.id, s.{b['sym']}
        FROM p JOIN {b['stocks']} s ON s.id = p.sid
        WHERE p.pc > 0 AND p.c > 0
          AND (p.c / p.pc > :hi OR p.c / p.pc < :lo)
          {"AND s." + b['sym'] + " = ANY(:syms)" if symbols else ""}
        ORDER BY s.{b['sym']}
    """
    params = {'hi': SUSPECT_RATIO, 'lo': 1 / SUSPECT_RATIO}
    if symbols:
        params['syms'] = symbols
    return conn.execute(text(sql), params).fetchall()


def load_series(conn, b, sid) -> pd.DataFrame:
    rows = conn.execute(text(f"""
        SELECT id, date, open_price, high_price, low_price, close_price, volume
        FROM {b['prices']} WHERE {b['fk']} = :sid AND close_price IS NOT NULL
        ORDER BY date
    """), {'sid': sid}).fetchall()
    df = pd.DataFrame(rows, columns=['row_id', 'Date', 'Open', 'High', 'Low', 'Close', 'Volume'])
    df['Date'] = pd.to_datetime(df['Date']).dt.date
    return df.set_index('Date')


def write_repair(conn, b, original: pd.DataFrame, clean: pd.DataFrame):
    dropped = original.index.difference(clean.index)
    if len(dropped):
        conn.execute(text(f"DELETE FROM {b['prices']} WHERE id = ANY(:ids)"),
                     {'ids': [int(x) for x in original.loc[dropped, 'row_id']]})
    changed = clean[(clean['Close'] - original.loc[clean.index, 'Close']).abs() > 1e-9]
    if len(changed):
        conn.execute(text(f"""
            UPDATE {b['prices']} SET open_price = :o, high_price = :h, low_price = :l,
                   close_price = :c, volume = :v
            WHERE id = :id
        """), [
            {'id': int(r.row_id), 'o': float(r.Open), 'h': float(r.High), 'l': float(r.Low),
             'c': float(r.Close), 'v': None if pd.isna(r.Volume) else int(r.Volume)}
            for r in changed.itertuples()
        ])
    return len(dropped), len(changed)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--apply', action='store_true', help='Write repairs (default: dry run)')
    ap.add_argument('--board', choices=['main', 'sme', 'all'], default='all')
    ap.add_argument('--symbols', type=str, help='Comma-separated symbols to limit to')
    args = ap.parse_args()
    symbols = [s.strip().upper() for s in args.symbols.split(',')] if args.symbols else None

    db = DatabaseManager()
    boards = ['main', 'sme'] if args.board == 'all' else [args.board]
    totals = {'repaired': 0, 'unexplained': 0}

    for board in boards:
        b = BOARDS[board]
        with db.engine.connect() as conn:
            suspects = find_suspects(conn, b, symbols)
        print(f"\n=== {board}: {len(suspects)} stock(s) with suspicious jumps "
              f"({'APPLY' if args.apply else 'dry run'})")

        for sid, sym in suspects:
            with db.engine.connect() as conn:
                original = load_series(conn, b, sid)
            splits = fetch_split_factors(sym)
            clean, report = sanitize_ohlcv(original, splits)
            tag = 'FIX ' if report.changed else ('BAD ' if report.unexplained else 'ok  ')
            print(f"  {tag}{sym:<14} splits={[f'{d}:{f:g}' for d, f in splits] or '-'}  {report.summary()}")
            if report.unexplained:
                totals['unexplained'] += 1
            # SME prices are re-upserted from Dhan's unadjusted feed over a
            # 90-day window every day, which would partly undo a rescale and
            # leave a new seam. For SME we only refresh returns (the break
            # guard nulls the ones that straddle a jump).
            if board == 'sme' or not report.changed or not args.apply:
                continue

            with db.engine.begin() as conn:
                n_del, n_upd = write_repair(conn, b, original, clean)
            totals['repaired'] += 1
            print(f"        wrote: {n_del} deleted, {n_upd} updated")

        # Refresh returns for every suspect: repaired ones get correct numbers,
        # and unexplained breaks now null out the returns that straddle them.
        if args.apply:
            for sid, sym in suspects:
                if board == 'main':
                    db.update_performance_metrics(sid)
                else:
                    from scripts.sync_sme_stocks import compute_performance
                    with db.Session() as session:
                        compute_performance(session, sid)

    print(f"\nDone. repaired={totals['repaired']}  still-unexplained={totals['unexplained']}"
          + ("" if args.apply else "  (dry run: nothing written)"))


if __name__ == '__main__':
    main()
