"""Sanity checks and repairs for daily OHLCV series.

Why this exists
---------------
Data providers (Yahoo especially) sometimes hand back series whose
split/bonus/consolidation adjustment is inconsistent:

* MELSTAR: Yahoo dated a 50:1 consolidation on 2024-08-30, multiplied every
  bar before that by 50 (~4.17 -> 208.5), but the stock was suspended until
  2026-11-04, and the suspension bars kept the *unadjusted* 4.25. The 6M
  return then read 334 / 4.25 = +7758%.
* GPIL / CGCL / MOTILALOFS: Yahoo's own "adjusted" history has an unadjusted
  break at 2024-01-01 (a vendor boundary), years away from the split date.
* ADANIPOWER / TATAINVEST: already-adjusted bars got appended to unadjusted
  history after a sync gap, so the DB had a 5x / 10x one-day "crash".
* One-bar bad ticks: 717.5 -> 14.35 -> 762.5.

NSE price bands make a genuine single-day close move of more than ~2x
practically impossible (relisting after a long suspension is the main
exception), so a jump that large is a data problem until proven otherwise.

What it does
------------
1. Drops isolated one-bar spikes (bar disagrees wildly with both neighbours,
   neighbours agree with each other).
2. For each remaining suspicious jump, tries to explain it with a
   corporate-action factor the provider itself reported (split factors and
   their products). If one fits, every bar *before* the jump is rescaled so
   the series is continuous. Factors are never guessed: a real crash is
   never "repaired" into a fake split.
3. Anything still implausible is reported as an *unexplained break*.
   Return metrics must not be computed across such a break (see
   `window_has_break`): showing "-" beats showing a garbage number.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from itertools import combinations
from typing import Iterable, Sequence

import pandas as pd

# A close-to-close ratio outside [1/SUSPECT, SUSPECT] is a candidate for repair.
SUSPECT_RATIO = 1.8
# After applying a corporate-action factor, the residual day move must be
# within this ratio for the factor to count as the explanation...
EXPLAINED_RATIO = 1.25
# ...or within this wider ratio when the bar before the jump ends a long
# suspension (flat, zero-volume stretch): relisting days can move a lot.
EXPLAINED_RATIO_AFTER_SUSPENSION = 2.0
SUSPENSION_MIN_STALE_BARS = 20
# A provider split only counts as an explanation for a break dated within
# this many days of it (providers misdate, and vendor boundaries leave
# unadjusted stretches, but not by years) - or, for a break that ends a
# suspension, any split dated during that suspension. This stops a genuine
# crash (e.g. a demerger ex-date) being "repaired" by a 1:2 split from 2005.
SPLIT_MAX_DISTANCE_DAYS = 400
# A close-to-close ratio outside [1/BREAK, BREAK] that survived repair makes
# any return computed across it meaningless.
BREAK_RATIO = 3.0
# Spike: the two neighbours of a bad tick must agree within this ratio.
SPIKE_NEIGHBOUR_RATIO = 1.5

PRICE_COLS = ('Open', 'High', 'Low', 'Close')


@dataclass
class SanityReport:
    spikes_dropped: list = field(default_factory=list)        # [date]
    rescaled: list = field(default_factory=list)              # [(date, multiplier applied to earlier bars)]
    unexplained: list = field(default_factory=list)           # [(date, prev_close, close)]

    @property
    def changed(self) -> bool:
        return bool(self.spikes_dropped or self.rescaled)

    def summary(self) -> str:
        parts = []
        if self.spikes_dropped:
            parts.append(f"dropped {len(self.spikes_dropped)} bad tick(s) {[str(d) for d in self.spikes_dropped]}")
        for d, m in self.rescaled:
            parts.append(f"rescaled bars before {d} x{m:g}")
        for d, p, c in self.unexplained:
            parts.append(f"UNEXPLAINED jump on {d}: {p:g} -> {c:g}")
        return "; ".join(parts) or "clean"


def _abs_log(x: float) -> float:
    return abs(math.log(x)) if x and x > 0 else math.inf


def _is_suspect(ratio: float, limit: float = SUSPECT_RATIO) -> bool:
    return _abs_log(ratio) > math.log(limit)


def candidate_multipliers(split_factors: Iterable[float]) -> list[float]:
    """Multipliers that could explain a break: each provider split factor,
    products of several (two unadjusted splits in one gap), and inverses."""
    # Keep duplicates: two separate 1:2 splits can explain a 4x break.
    factors = [float(f) for f in split_factors if f and f > 0 and not math.isclose(f, 1.0)]
    factors = factors[-8:]  # keep combinatorics bounded (most recent actions)
    products = set()
    for n in range(1, min(len(factors), 3) + 1):
        for combo in combinations(factors, n):
            products.add(round(math.prod(combo), 10))
    out = set()
    for p in products:
        out.add(p)
        out.add(1.0 / p)
    return sorted(out)


def normalize_split_events(split_events) -> list[tuple[date, float]]:
    """Accept a pandas Series (index = dates, e.g. yfinance `.splits` or the
    'Stock Splits' column) or an iterable of (date, factor) pairs; return
    [(date, factor)] with no-op factors removed."""
    if split_events is None:
        return []
    items = split_events.items() if hasattr(split_events, 'items') else split_events
    out = []
    for d, f in items:
        try:
            f = float(f)
        except (TypeError, ValueError):
            continue
        if f > 0 and not math.isclose(f, 1.0):
            out.append((pd.Timestamp(d).date(), round(f, 8)))
    # The same event can arrive twice (fetch window + full list): count it once.
    return sorted(set(out))


def _stale_run_before(closes: Sequence[float], volumes: Sequence[float] | None, i: int) -> int:
    """Number of consecutive flat, zero-volume bars ending at index i-1."""
    if volumes is None:
        return 0
    n, j = 0, i - 1
    while j >= 0 and (volumes[j] or 0) == 0 and closes[j] == closes[i - 1]:
        n += 1
        j -= 1
    return n


def _drop_spikes(df: pd.DataFrame, report: SanityReport) -> pd.DataFrame:
    for _ in range(50):  # bounded; each pass drops at most the worst spike
        c = df['Close'].to_numpy(dtype=float)
        worst, worst_i = 0.0, None
        for i in range(1, len(c) - 1):
            r_in, r_out, r_span = c[i] / c[i - 1], c[i + 1] / c[i], c[i + 1] / c[i - 1]
            if (_is_suspect(r_in) and _is_suspect(r_out)
                    and (r_in > 1) != (r_out > 1)
                    and not _is_suspect(r_span, SPIKE_NEIGHBOUR_RATIO)):
                severity = _abs_log(r_in) + _abs_log(r_out)
                if severity > worst:
                    worst, worst_i = severity, i
        if worst_i is None:
            return df
        report.spikes_dropped.append(df.index[worst_i])
        df = df.drop(df.index[worst_i])
    return df


def sanitize_ohlcv(df: pd.DataFrame, split_events=()) -> tuple[pd.DataFrame, SanityReport]:
    """Return a cleaned copy of a date-indexed OHLCV frame (Open/High/Low/Close/Volume)
    plus a report of what was changed or is still suspicious.

    `split_events` are the provider's corporate actions for this symbol as
    (date, ratio) pairs or a date-indexed Series (Yahoo 'Stock Splits': 5.0 for
    a 1:5 split, 0.02 for a 50:1 consolidation). Without them only bad ticks
    are fixed; breaks are reported.
    """
    report = SanityReport()
    if df is None or df.empty or 'Close' not in df.columns:
        return df, report

    df = df.sort_index().copy()
    df = df[df['Close'].notna() & (df['Close'] > 0)]
    if len(df) < 2:
        return df, report

    df = _drop_spikes(df, report)

    closes = df['Close'].to_numpy(dtype=float)
    volumes = df['Volume'].to_numpy(dtype=float) if 'Volume' in df.columns else None
    events = normalize_split_events(split_events)
    dates = [pd.Timestamp(d).date() for d in df.index]

    # multiplier[i] applies to bar i; a fix at break t scales all bars < t.
    # Ratios at other breaks are unaffected by that (both sides scale), so
    # every break can be judged on the raw ratios.
    mult = [1.0] * len(closes)
    for i in range(len(closes) - 1, 0, -1):
        r = closes[i] / closes[i - 1]
        if not _is_suspect(r):
            continue
        stale_bars = _stale_run_before(closes, volumes, i)
        stale = stale_bars >= SUSPENSION_MIN_STALE_BARS
        tol = math.log(EXPLAINED_RATIO_AFTER_SUSPENSION if stale else EXPLAINED_RATIO)
        brk = dates[i]
        if stale:
            # If the flat stretch runs back to the start of the frame (an
            # incremental fetch window), the suspension may have begun earlier.
            earliest = date.min if i - stale_bars == 0 else dates[i - stale_bars] - timedelta(days=30)
            near = [f for d, f in events if earliest <= d <= brk + timedelta(days=SPLIT_MAX_DISTANCE_DAYS)]
        else:
            near = [f for d, f in events if abs((d - brk).days) <= SPLIT_MAX_DISTANCE_DAYS]
        candidates = candidate_multipliers(near)
        best = None
        for m in candidates:
            resid = _abs_log(r / m)
            if resid <= tol and resid < _abs_log(r) and (best is None or resid < best[0]):
                best = (resid, m)
        if best is None:
            if _is_suspect(r, BREAK_RATIO):
                report.unexplained.append((df.index[i], float(closes[i - 1]), float(closes[i])))
            continue
        m = best[1]
        report.rescaled.append((df.index[i], m))
        for j in range(i):
            mult[j] *= m

    if report.rescaled:
        mult_s = pd.Series(mult, index=df.index)
        for col in PRICE_COLS:
            if col in df.columns:
                df[col] = df[col] * mult_s
        if 'Volume' in df.columns:
            df['Volume'] = (df['Volume'] / mult_s).round()

    return df, report


def break_dates(dates: Sequence[date], closes: Sequence[float], ratio: float = BREAK_RATIO) -> list:
    """Dates whose close jumped beyond `ratio` vs the previous close."""
    out = []
    for i in range(1, len(closes)):
        p, c = closes[i - 1], closes[i]
        if p and c and p > 0 and c > 0 and _is_suspect(c / p, ratio):
            out.append(dates[i])
    return out


def window_has_break(breaks: Sequence, start_exclusive, end_inclusive) -> bool:
    """True if a break falls inside (start, end]: a return measured from the
    close on `start` to the close on `end` would straddle it."""
    return any(start_exclusive < d <= end_inclusive for d in breaks)
