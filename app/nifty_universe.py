"""
Nifty Total Market constituents, kept as dated snapshots so each month uses the list in force then.

NSE publishes only the current list (ind_niftytotalmarket_list.csv); there is no dated archive.
refresh_snapshot() downloads it (run daily in CI by scripts/generate_strategy_picks.py) and saves
data/nifty_total_market/ind_niftytotalmarket_list_YYYYMMDD.csv whenever the constituents change.

symbols_for(day) returns the list in force on that day: the newest snapshot dated on or before it.
Days before the first snapshot use data/ind_niftytotalmarket_list.csv (the list saved on
19 Nov 2025), which is what every month up to Dec 2026 was built on.
"""
import csv
import io
import json
import os
import time
import urllib.request
from datetime import date, datetime

URL = 'https://nsearchives.nseindia.com/content/indices/ind_niftytotalmarket_list.csv'
MIN_ROWS = 500   # the index has ~750 stocks; anything much smaller is a bad download

_base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SNAPSHOT_DIR = os.path.join(_base_dir, 'data', 'nifty_total_market')
BASELINE_FILE = os.path.join(_base_dir, 'data', 'ind_niftytotalmarket_list.csv')
_PREFIX = 'ind_niftytotalmarket_list_'
# Current list for the web app (the Nifty Total Market filter on /stocks)
WEB_FILE = os.path.join(_base_dir, 'web', 'src', 'data', 'nifty_total_market.json')


def _symbols(text):
    return {(r.get('Symbol') or '').strip() for r in csv.DictReader(io.StringIO(text))} - {''}


def _read(path):
    with open(path, encoding='utf-8-sig') as f:
        return _symbols(f.read())


def _snapshots():
    """[(date, path)] oldest first."""
    if not os.path.isdir(SNAPSHOT_DIR):
        return []
    out = []
    for name in os.listdir(SNAPSHOT_DIR):
        if name.startswith(_PREFIX) and name.endswith('.csv'):
            try:
                out.append((datetime.strptime(name[len(_PREFIX):-4], '%Y%m%d').date(), os.path.join(SNAPSHOT_DIR, name)))
            except ValueError:
                pass
    return sorted(out)


def _download():
    req = urllib.request.Request(URL, headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'text/csv,*/*'})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read().decode('utf-8-sig', errors='replace')
            if body.lstrip().startswith('Company Name') and len(_symbols(body)) >= MIN_ROWS:
                return body
            return None
        except Exception:
            time.sleep(1.5 * (attempt + 1))
    return None


def refresh_snapshot(today=None):
    """Download NSE's current list; save a dated snapshot if it differs from the newest one.
    Returns 'saved', 'unchanged' or 'failed'."""
    today = today or date.today()
    body = _download()
    if body is None:
        return 'failed'
    snaps = _snapshots()
    latest = _read(snaps[-1][1]) if snaps else _read(BASELINE_FILE)
    if _symbols(body) == latest:
        return 'unchanged'
    os.makedirs(SNAPSHOT_DIR, exist_ok=True)
    with open(os.path.join(SNAPSHOT_DIR, f'{_PREFIX}{today:%Y%m%d}.csv'), 'w', encoding='utf-8') as f:
        f.write(body)
    return 'saved'


def symbols_for(day):
    """Nifty Total Market symbols in force on `day` (date or datetime)."""
    if isinstance(day, datetime):
        day = day.date()
    path = BASELINE_FILE
    for snap_date, snap_path in _snapshots():
        if snap_date <= day:
            path = snap_path
    return _read(path)


def source_for(day):
    """File name of the list symbols_for(day) uses, for logs and the picks file."""
    if isinstance(day, datetime):
        day = day.date()
    name = os.path.basename(BASELINE_FILE)
    for snap_date, snap_path in _snapshots():
        if snap_date <= day:
            name = os.path.basename(snap_path)
    return name


def write_web_list(day=None):
    """Write the list in force on `day` (default today) to WEB_FILE for the web app.
    Has no timestamp, so the file only changes when the constituents do."""
    day = day or date.today()
    with open(WEB_FILE, 'w', encoding='utf-8') as f:
        json.dump({'source': source_for(day), 'symbols': sorted(symbols_for(day))}, f, indent=2)
        f.write('\n')
