#!/usr/bin/env python3
"""
Local test script — probe different sources for upcoming earnings dates.
Run this locally to find which source works before updating the main sync script.

Usage:
    python scripts/test_earnings_sources.py
"""

import os
import time
import json
from datetime import date, timedelta

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

for candidate in ['web/.env', '.env']:
    if os.path.exists(candidate):
        load_dotenv(candidate)
        break

UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
      'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36')

today = date.today()
to90  = today + timedelta(days=90)


# ── helpers ──────────────────────────────────────────────────────────────────

def fmt_nse(d): return d.strftime('%d-%m-%Y')
def fmt_bse(d): return d.strftime('%d%m%Y')


def show(label, rows):
    print(f'\n{"="*60}')
    print(f'{label}  →  {len(rows)} rows')
    if rows:
        print(f'Keys : {list(rows[0].keys())}')
        print(f'Row 0: {json.dumps(rows[0], default=str)[:400]}')
    print('='*60)


# ── Source 1: NSE board meetings ──────────────────────────────────────────────

def test_nse():
    print('\n--- Testing NSE ---')
    s = requests.Session()
    s.headers.update({'User-Agent': UA, 'Accept-Language': 'en-US,en;q=0.5'})
    r = s.get('https://www.nseindia.com', timeout=15)
    print(f'NSE homepage: HTTP {r.status_code}')
    time.sleep(1)

    url = (f'https://www.nseindia.com/api/corporate-board-meetings'
           f'?index=equities&from_date={fmt_nse(today)}&to_date={fmt_nse(to90)}')
    r = s.get(url, headers={
        'Accept': 'application/json',
        'Referer': 'https://www.nseindia.com/companies-listing/corporate-filings-board-meetings',
    }, timeout=20)
    print(f'NSE API: HTTP {r.status_code}')
    if r.ok:
        data = r.json()
        rows = data if isinstance(data, list) else []
        show('NSE board-meetings API', rows)
        return rows
    return []


# ── Source 2: Screener.in results calendar ────────────────────────────────────

def screener_login():
    username = os.environ.get('SCREENER_USERNAME')
    password = os.environ.get('SCREENER_PASSWORD')
    if not username or not password:
        print('SCREENER_USERNAME / SCREENER_PASSWORD not set — skipping')
        return None

    s = requests.Session()
    s.headers.update({'User-Agent': UA})
    r = s.get('https://www.screener.in/login/', timeout=15)
    soup = BeautifulSoup(r.text, 'html.parser')
    csrf = soup.find('input', {'name': 'csrfmiddlewaretoken'})
    if not csrf:
        print('Could not find CSRF token on Screener login page')
        return None

    r = s.post('https://www.screener.in/login/', data={
        'csrfmiddlewaretoken': csrf['value'],
        'username': username,
        'password': password,
        'next': '/',
    }, headers={'Referer': 'https://www.screener.in/login/'}, timeout=15, allow_redirects=True)

    if '/login/' in r.url:
        print('Screener login failed')
        return None

    print(f'Screener login OK — landed at: {r.url}')
    return s


def test_screener_results(session):
    print('\n--- Testing Screener.in results calendar ---')

    # Try different Screener endpoints for the results calendar
    urls = [
        'https://www.screener.in/api/results/',
        f'https://www.screener.in/api/results/?from={today}&to={to90}',
        'https://www.screener.in/results/',
        f'https://www.screener.in/results/?start={today}',
    ]

    for url in urls:
        r = session.get(url, timeout=15)
        ct = r.headers.get('content-type', '')
        print(f'\nGET {url}')
        print(f'  HTTP {r.status_code}  content-type: {ct}')
        if 'json' in ct and r.ok:
            data = r.json()
            rows = data if isinstance(data, list) else data.get('results', data.get('data', []))
            show(url, rows if isinstance(rows, list) else [])
        elif 'html' in ct and r.ok:
            soup = BeautifulSoup(r.text, 'html.parser')
            # Look for result dates in the HTML
            tables = soup.find_all('table')
            print(f'  HTML tables found: {len(tables)}')
            # Look for any JSON embedded in script tags
            for script in soup.find_all('script'):
                if 'result' in (script.string or '').lower()[:200]:
                    print(f'  Script with "result": {(script.string or "")[:300]}')
                    break
            print(f'  Page title: {soup.title.string if soup.title else "none"}')
        else:
            print(f'  Body (first 200): {r.text[:200]}')


# ── main ──────────────────────────────────────────────────────────────────────

if __name__ == '__main__':
    print(f'Testing earnings calendar sources for {today} → {to90}\n')

    # Test NSE
    nse_rows = test_nse()
    if nse_rows:
        print(f'\n✓ NSE works locally ({len(nse_rows)} rows) — but blocked in GitHub Actions')

    # Test Screener.in
    session = screener_login()
    if session:
        test_screener_results(session)
