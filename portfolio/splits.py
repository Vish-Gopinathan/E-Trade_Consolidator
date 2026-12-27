"""
Which stocks split, and when, for matching sales to purchases.

Two sources, because neither is enough alone. The price store has exact dates
from Yahoo, but it is a local file that a hosted container loses on restart. The
ledger always has the row E*TRADE posts when a *held* stock splits, but that row
names the company rather than the ticker:

    VANGUARD GROWTH ETF SPLIT RATIO 6:1

A split only affects realised P&L when shares were held through it: if they were
all sold beforehand, both sides of the match scale alike and cancel. So the
ledger's rows cover every split that matters, and need no network.

A row that cannot be tied to one ticker is returned rather than guessed at.
"""

import re

import pandas as pd

from portfolio import symbols

_SPLIT_RE = re.compile(r'^(.*?)\s+SPLIT\s+RATIO\s+([\d.]+)\s*:\s*([\d.]+)', re.I)

#: How far apart two records of one split may sit. E*TRADE posts it on the
#: business day after it takes effect; a holiday can stretch that.
_SAME_SPLIT_DAYS = 7


def collect(transactions, holdings, stored=None) -> tuple:
    """
    Every known split for the traded symbols.

    Args:
        transactions: Classified transactions, including the split rows.
        holdings: Current holdings, whose descriptions help name a split row.
        stored: ``{symbol: {iso_date: ratio}}`` from the price store.

    Returns:
        ``(splits, unplaced)``: ``{symbol: {iso_date: ratio}}``, and descriptions
        of split rows that could not be matched to a symbol.
    """
    if transactions is None or transactions.empty or 'Symbol' not in transactions.columns:
        return {}, []

    named = transactions[transactions['Symbol'].fillna('') != '']
    traded = set(named['Symbol'])
    splits = {s: dict(by_day) for s, by_day in (stored or {}).items() if s in traded}

    index = symbols.build_holdings_index(holdings)
    for description, symbol in zip(named['Security Name'].fillna(''), named['Symbol']):
        index.setdefault(symbols.normalise(description), symbol)
    index.pop('', None)

    unplaced = []
    for description, posted in zip(transactions['Security Name'].fillna(''),
                                   pd.to_datetime(transactions['Date'], errors='coerce')):
        match = _SPLIT_RE.match(description)
        if not match or pd.isna(posted) or not float(match.group(3)):
            continue
        ratio = float(match.group(2)) / float(match.group(3))
        symbol = _recorded(splits, posted, ratio) or _by_name(match.group(1), index)
        if symbol is None:
            if description not in unplaced:
                unplaced.append(description)
            continue
        known = splits.setdefault(symbol, {})
        if not any(_near(day, posted) for day in known):
            # Trades on the effective day are already at the new price, so the
            # date has to be that day and not the posting day after it.
            effective = posted.normalize() - pd.offsets.BDay(1)
            known[effective.date().isoformat()] = ratio
    return splits, unplaced


def _near(day, posted) -> bool:
    return abs((pd.Timestamp(day) - posted).days) <= _SAME_SPLIT_DAYS


def _recorded(splits, posted, ratio):
    """The one traded symbol already known to have had this split, if any."""
    matches = [
        symbol for symbol, by_day in splits.items()
        if any(_near(day, posted) and abs(known - ratio) < 1e-6
               for day, known in by_day.items())
    ]
    return matches[0] if len(matches) == 1 else None


def _by_name(name, index):
    key = symbols.normalise(name)
    return index.get(key) or symbols._token_match(key, index)
