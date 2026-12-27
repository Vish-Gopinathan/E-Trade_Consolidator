"""Regressions from the December 2026 audit. Each produced a wrong figure quietly."""

import datetime

import pandas as pd
import pytest

from portfolio import analytics, build, etrade, history, periods, schema, splits
from portfolio.storage import cache, ledger, prices, snapshot


@pytest.fixture(autouse=True)
def temporary_ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, 'DB_PATH', tmp_path / 'ledger.db')
    monkeypatch.setattr(cache, 'CACHE_FILE', tmp_path / 'cache.json')
    monkeypatch.setattr(snapshot, 'SNAPSHOT_FILE', tmp_path / 'snapshot.json')


def _row(date, amount, kind='Transfer', name='ACH DEPOSIT REFID:1;', txn_id=None, **extra):
    return {'Date': date, 'Security Name': name, 'Symbol': None, 'Quantity': None,
            'Price': None, 'Total Value': amount, 'Transaction Type': kind,
            'Account': 'Brokerage', 'Transaction ID': txn_id, **extra}


def _holding(symbol='VUG', name='VANGUARD INDEX FDS GROWTH ETF', quantity=60.0):
    return pd.DataFrame([{'Symbol': symbol, 'Symbol Description': name, 'Quantity': quantity,
                          'Current Price': 80.0, 'Total Cost': 4000.0,
                          'Market Value': quantity * 80.0, 'Total Gain': 0.0, 'Total Gain %': 0.0,
                          'Percent of Portfolio': 100.0}])


# ── Returns ───────────────────────────────────────────────────────────────────

def test_returns_are_measured_to_the_valuation_not_to_today():
    flows = pd.DataFrame([{'Date': pd.Timestamp('2020-01-01'), 'Total Value': 1000.0,
                           'Category': 'Deposit'},
                          {'Date': pd.Timestamp('2021-01-01'), 'Total Value': 1000.0,
                           'Category': 'Deposit'}])
    holdings = _holding(quantity=30.0)
    result = analytics.PortfolioAnalytics(
        holdings, cash_flows_df=flows, as_of='2022-01-01T10:00:00').performance()
    # $400 gain on $1,000 for two years and $1,000 for one: average $1,500 invested.
    assert result[schema.DEPOSIT_ADJUSTED_RETURN_PCT] == pytest.approx(400 / 1500 * 100, abs=0.1)
    assert result[schema.ANNUALISED_RETURN_PCT] == pytest.approx(13.0, abs=0.5)


def test_a_rebuild_passes_the_stored_fetch_date_through():
    transactions = pd.DataFrame([_row(pd.Timestamp('2020-01-01'), 4000.0)])
    then = build.build_portfolio(_holding(), transactions, fetched_at='2022-01-01T00:00:00')
    report = then['analytics_report'][schema.PERFORMANCE]
    assert report[schema.ANNUALISED_RETURN_PCT] == pytest.approx(9.5, abs=0.1)


def test_a_month_is_measured_from_the_same_day_last_month():
    starts = dict(periods.trailing_windows(datetime.date(2026, 8, 14)))
    days = pd.date_range('2026-07-01', '2026-08-14', freq='B')
    values = pd.Series(range(100, 100 + len(days)), index=days, dtype=float)
    result = periods.window_return(values, pd.Series(dtype=float), '1 month', starts['1 month'])
    assert result.base_date == datetime.date(2026, 7, 14)
    assert starts['Year to date'] == datetime.date(2026, 1, 1)


# ── Splits ────────────────────────────────────────────────────────────────────

SPLIT = _row('2026-04-22', 0.0, 'Stock Split', 'VANGUARD GROWTH ETF SPLIT RATIO 6:1')
BUY = _row('2025-01-02', 4000.0, 'Bought', 'VANGUARD MORNINGSTAR GRWTH ETF UNSOLICITED TRADE',
           Symbol='VUG', Quantity=10.0)


def test_a_sale_after_a_split_uses_the_split_from_the_ledger():
    sale = _row('2026-05-01', -4800.0, 'Sold', BUY['Security Name'], Symbol='VUG', Quantity=-60.0)
    frame = pd.DataFrame([BUY, SPLIT, sale])
    frame['Date'] = pd.to_datetime(frame['Date'])
    report = build.build_portfolio(_holding(), frame)['analytics_report'][schema.RECONCILIATION]
    assert report[schema.REALIZED_NET] == pytest.approx(800.0)
    assert report[schema.UNMATCHED_SELL_COUNT] == 0


def test_the_ledger_split_takes_effect_the_business_day_before_it_posts():
    found, unplaced = splits.collect(pd.DataFrame([BUY, SPLIT]), _holding())
    assert found == {'VUG': {'2026-04-21': 6.0}} and not unplaced


def test_a_split_known_to_both_sources_is_counted_once():
    found, _ = splits.collect(pd.DataFrame([BUY, SPLIT]), _holding(),
                              {'VUG': {'2026-04-21': 6.0}, 'ZZZ': {'2026-04-21': 6.0}})
    assert found == {'VUG': {'2026-04-21': 6.0}}


def test_a_split_that_cannot_be_placed_is_reported():
    other = _row('2026-04-22', 0.0, 'Stock Split', 'UNRELATED WIDGETS SPLIT RATIO 2:1')
    frame = pd.DataFrame([BUY, other])
    frame['Date'] = pd.to_datetime(frame['Date'])
    report = build.build_portfolio(_holding(), frame)['analytics_report'][schema.RECONCILIATION]
    assert 'UNRELATED WIDGETS' in report[schema.REALIZED_BASIS]


# ── Failed fetches ────────────────────────────────────────────────────────────

class FlakyAccounts:
    def __init__(self, failures):
        self.failures = failures

    def list_transactions(self, *args, **kwargs):
        if self.failures:
            self.failures -= 1
            raise RuntimeError('HTTP 500')
        return {}


@pytest.mark.parametrize('errors, expected', [(1, 0), (2, 1)])
def test_a_failed_window_is_retried_then_reported(errors, expected):
    failures = []
    etrade.get_consolidated_transactions(
        FlakyAccounts(errors), 'key', datetime.date(2026, 1, 1), datetime.date(2026, 2, 1),
        account_label='IRA', failures=failures)
    assert len(failures) == expected
    if expected:
        assert 'IRA, 2026-01-01 to 2026-02-01' in failures[0]


def test_an_outage_does_not_stop_prices_updating(monkeypatch):
    day = datetime.date.today()
    prices.save({'prices': {'AAA': {'2026-01-02': 1.0}}, 'splits': {}, 'meta': {}, 'unavailable': {}})
    monkeypatch.setattr(prices.yf, 'download', lambda **k: pd.DataFrame())
    store = prices.ensure(['AAA'], datetime.date(2026, 1, 2), day)
    assert store['fetch_failed'] == ['AAA'] and store['unavailable'] == {}

    monkeypatch.setattr(prices.yf, 'download', lambda **k: pd.DataFrame(
        {('AAA', 'Close'): [2.0]}, index=pd.DatetimeIndex([day])))
    store = prices.ensure(['AAA'], datetime.date(2026, 1, 2), day)
    assert store['prices']['AAA'][day.isoformat()] == 2.0 and not store['fetch_failed']


def test_a_symbol_the_source_does_not_know_is_still_remembered(monkeypatch):
    monkeypatch.setattr(prices.yf, 'download', lambda **k: pd.DataFrame(
        {('AAA', 'Close'): [2.0]}, index=pd.DatetimeIndex(['2026-01-02'])))
    store = prices.ensure(['AAA', 'NOPE'], datetime.date(2026, 1, 2), datetime.date(2026, 1, 2))
    assert list(store['unavailable']) == ['NOPE']


# ── Ledger ────────────────────────────────────────────────────────────────────

def test_an_imported_buy_takes_cash_out():
    ledger.add_manual([
        _row('2023-06-01', -1000.0, 'Bought', 'AAA', Symbol='AAA', Quantity=10),
        _row('2023-06-08', 1200.0, 'Sold', 'AAA', Symbol='AAA', Quantity=10),
    ], source=ledger.SOURCE_CSV)
    frame = ledger.load(seed=False).assign(Category='Trade')
    cash = history.daily_cash_flow(frame, pd.date_range('2023-06-01', '2023-06-08'))
    assert (cash['2023-06-01'], cash['2023-06-08']) == (-1000.0, 1200.0)


@pytest.mark.parametrize('txn_id', [None, '777'])
def test_a_withdrawal_is_not_a_duplicate_of_an_equal_deposit(txn_id):
    ledger.add_manual([_row('2023-01-02', 500.0)])
    ledger._insert([_row('2023-01-04', -500.0, name='ACH WITHDRAWAL', txn_id=txn_id)], 'etrade')
    assert sorted(ledger.load(seed=False)['Total Value']) == [-500.0, 500.0]


def test_an_excluded_row_stays_out_after_a_refresh():
    twice = [_row('2026-03-02', 50.0, 'Bought', 'AAA', txn_id=i, Symbol='AAA', Quantity=2.5)
             for i in ('1', '2')]
    assert len(ledger.merge(twice)) == 2, 'two equal orders are never merged automatically'
    assert len(ledger.suspected_duplicates(ledger.load())) == 2
    ledger.exclude('2')
    assert ledger.merge(twice)['Transaction ID'].tolist() == ['1']
    ledger.restore('2')
    assert len(ledger.load()) == 2


def test_a_renamed_account_keeps_one_history():
    ledger.merge([_row('2025-01-02', 100.0, txn_id='1')])               # stored before keys
    fresh = [_row('2025-01-02', 100.0, txn_id='1', **{'Account ID Key': 'k', 'Account': 'New'}),
             _row('2025-02-02', 200.0, txn_id='2', **{'Account ID Key': 'k', 'Account': 'New'})]
    ledger.remember_accounts([{'account_id_key': 'k', 'account_id': '1234', 'account_name': 'New'}])
    portfolio = build.build_portfolio(_holding(), ledger.merge(fresh))
    assert portfolio['transactions']['Account'].tolist() == ['New', 'New']


# ── Temporary ids ─────────────────────────────────────────────────────────────

TODAY = datetime.date.today()


def _buy(txn_id, day=TODAY, amount=50.0):
    return _row(day.isoformat(), amount, 'Bought', 'AAA', txn_id=txn_id, Symbol='AAA',
                Quantity=2.5)


def _ids():
    return sorted(ledger.load()['Transaction ID'])


def test_a_same_day_trade_takes_its_final_id():
    ledger.merge([_buy('temporary')])
    ledger.merge([_buy('final')])
    assert _ids() == ['final'] and ledger.coverage()['rows'] == 1


def test_two_real_orders_are_both_kept():
    ledger.merge([_buy('a')])
    ledger.merge([_buy('a'), _buy('b')])        # still returned, so a second order
    assert _ids() == ['a', 'b']


def test_two_same_day_orders_each_take_a_final_id():
    ledger.merge([_buy('t1'), _buy('t2')])
    ledger.merge([_buy('f1'), _buy('f2')])
    assert _ids() == ['f1', 'f2']


def test_a_second_order_after_the_first_fetch_is_kept():
    ledger.merge([_buy('t1')])
    ledger.merge([_buy('f1'), _buy('f2')])
    assert _ids() == ['f1', 'f2']


def test_an_older_trade_missing_from_a_fetch_is_not_replaced():
    settled = TODAY - datetime.timedelta(days=30)
    ledger.merge([_buy('old', settled)])
    ledger.merge([_buy('new', settled)])
    assert _ids() == ['new', 'old']


def test_a_different_trade_does_not_replace_a_same_day_one():
    ledger.merge([_buy('a')])
    ledger.merge([_buy('b', amount=120.0)])
    assert _ids() == ['a', 'b']


def _store_both_copies():
    ledger._insert([_buy('temporary')], 'etrade')
    ledger._insert([_buy('final')], 'etrade')


def test_a_pair_stored_earlier_is_repaired_by_the_next_refresh():
    _store_both_copies()
    ledger.merge([_buy('final')])
    assert _ids() == ['final'] and ledger.excluded_ids() == ['temporary']
    ledger.merge([_buy('final')])
    assert _ids() == ['final']


def test_the_repair_never_removes_both_copies():
    _store_both_copies()
    ledger.exclude('final')
    ledger.merge([_buy('final')])
    assert _ids() == ['temporary']


# ── Full pages with no marker ─────────────────────────────────────────────────

class CappedAccounts:
    """Returns the newest 50 rows of a window and no marker, as seen live."""

    def __init__(self, days, says_more=False):
        self.days, self.says_more = days, says_more

    def list_transactions(self, key, start, end, **kwargs):
        inside = [(i, d) for i, d in enumerate(self.days, start=1) if start <= d <= end]
        body = {'Transaction': [
            {'transactionId': i, 'transactionDate': int(pd.Timestamp(d).timestamp() * 1000),
             'transactionType': 'Dividend', 'description': 'AAA', 'amount': 1.0}
            for i, d in reversed(inside)][:50]}
        if self.says_more:
            body['moreTransactions'] = len(inside) > 50
        return {'TransactionListResponse': body}


FIRST = datetime.date(2026, 1, 1)


@pytest.mark.parametrize('says_more', [False, True])
def test_a_full_page_without_a_marker_is_split_until_complete(says_more):
    days = sorted(FIRST + datetime.timedelta(days=i % 60) for i in range(130))
    failures = []
    frame = etrade.get_consolidated_transactions(
        CappedAccounts(days, says_more), 'key', FIRST, FIRST + datetime.timedelta(days=80),
        failures=failures)
    assert len(frame) == frame['Transaction ID'].nunique() == 130 and not failures


def test_a_day_that_cannot_be_split_further_is_reported():
    failures = []
    etrade.get_consolidated_transactions(
        CappedAccounts([FIRST] * 60), 'key', FIRST, FIRST + datetime.timedelta(days=5),
        account_label='IRA', failures=failures)
    assert len(failures) == 1 and 'IRA, 2026-01-01' in failures[0]


def test_fractional_shares_are_not_rounded_to_cents():
    held = etrade.consolidate_holdings(pd.DataFrame([{
        'Symbol': 'AAA', 'Symbol Description': 'Alpha', 'Current Price': 10.0, 'Quantity': 7.123,
        'Date Acquired': pd.Timestamp('2025-01-02'), 'Total Cost': 50.0, 'Market Value': 71.23}]))
    assert held['Quantity'].iloc[0] == 7.123


@pytest.mark.parametrize('held, flagged', [(7.12, []), (6.0, ['AAA'])])
def test_a_rounding_difference_is_not_a_missing_trade(held, flagged):
    trades = pd.DataFrame([_row(pd.Timestamp('2026-01-05'), 71.23, 'Bought', 'AAA',
                                Symbol='AAA', Quantity=7.123, Category='Trade')])
    portfolio = {'holdings': _holding('AAA', 'ALPHA', held), 'transactions': trades,
                 'fetched_at': '2026-01-09'}
    result = history.reconstruct(portfolio, trades, prices.load(), datetime.date(2026, 1, 2),
                                 datetime.date(2026, 1, 9), prices)
    assert result.diagnostics['negative_share_symbols'] == flagged
