"""
NSE circuit limits (price bands) per stock, and the GTT stop that sits just inside them.

Source: NSE's daily security list (sec_list_DDMMYYYY.csv), which gives each symbol's band:
2, 5, 10, 20 or 40 (%), or "No Band" for F&O stocks (they have no fixed circuit).
Dated files exist from 2020-01-01; earlier dates fall back to that first file.

Stop rule (one place, used by the backtest and the daily picks):
  banded stock   -> stop = band - 0.5 point, capped at 10%   (5% -> 4.5%, 10% -> 9.5%, 20%/40% -> 10%)
  "No Band"/F&O  -> stop = 10%
  band not found -> stop = 10% (band reported as None)
"""
import csv
import io
import os
import time
import urllib.request
from datetime import date, datetime, timedelta

DATED_URL = 'https://nsearchives.nseindia.com/content/equities/sec_list_{:%d%m%Y}.csv'
LATEST_URL = 'https://nsearchives.nseindia.com/content/equities/sec_list.csv'
EARLIEST_FILE_DATE = date(2020, 1, 1)
STOP_BUFFER_PCT = 0.5
MAX_STOP_PCT = 10.0
NO_BAND_STOP_PCT = 10.0
NO_BAND = 'No Band'
_SERIES_RANK = {'EQ': 0, 'BE': 1, 'BZ': 2, 'SM': 3, 'ST': 4}

_base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(_base_dir, 'data', 'nse_price_bands')
_memo = {}


def _download(url):
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'text/csv,*/*'})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read().decode('utf-8', errors='replace')
            return body if body.lstrip().startswith('Symbol') else None
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
        except Exception:
            pass
        time.sleep(1.5 * (attempt + 1))
    return None


def _parse(body):
    """symbol -> band string ('20', '5', 'No Band', ...); EQ series preferred."""
    best = {}
    for row in csv.DictReader(io.StringIO(body)):
        sym = (row.get('Symbol') or '').strip()
        series = (row.get('Series') or '').strip()
        band = (row.get('Band') or '').strip()
        if not sym or not band:
            continue
        rank = _SERIES_RANK.get(series, 9)
        if sym not in best or rank < best[sym][0]:
            best[sym] = (rank, band)
    return {s: b for s, (_, b) in best.items()}


def _load_dated(d):
    if d in _memo:
        return _memo[d]
    path = os.path.join(CACHE_DIR, f'sec_list_{d:%Y%m%d}.csv')
    body = None
    if os.path.exists(path):
        with open(path) as f:
            body = f.read()
    else:
        body = _download(DATED_URL.format(d))
        if body:
            os.makedirs(CACHE_DIR, exist_ok=True)
            with open(path, 'w') as f:
                f.write(body)
    _memo[d] = _parse(body) if body else None
    return _memo[d]


def band_map_for(on_date):
    """Bands in force on on_date (the latest file on or up to 7 days before it).
    Returns (symbol->band dict, file date) or (None, None) if NSE could not be reached."""
    if isinstance(on_date, datetime):
        on_date = on_date.date()
    if on_date < EARLIEST_FILE_DATE:
        on_date = EARLIEST_FILE_DATE
    for back in range(8):
        d = on_date - timedelta(days=back)
        if d.weekday() >= 5 and d != EARLIEST_FILE_DATE:
            continue
        m = _load_dated(d)
        if m:
            return m, d
    return None, None


def latest_band_map():
    """Today's bands (NSE's undated sec_list.csv). Returns dict or None."""
    body = _download(LATEST_URL)
    return _parse(body) if body else None


def band_pct(band):
    """'20' -> 20.0; 'No Band' or None -> None."""
    try:
        return float(band)
    except (TypeError, ValueError):
        return None


def stop_pct_for_band(band):
    """Stop distance below the entry price, in % (positive number)."""
    pct = band_pct(band)
    if pct is None:
        return NO_BAND_STOP_PCT
    return min(max(pct - STOP_BUFFER_PCT, 0.5), MAX_STOP_PCT)
