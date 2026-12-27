"""
Pages must open when something behind them is broken.

These run the real scripts through Streamlit's test harness, because the failure
that locked the owner out was in the sidebar and no unit test went near it.
"""

import pathlib

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from portfolio import build, etrade
from portfolio.storage import cache, db, ledger, snapshot, thesis

REPO = pathlib.Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def temporary_files(tmp_path, monkeypatch):
    monkeypatch.setattr(ledger, 'DB_PATH', tmp_path / 'ledger.db')
    monkeypatch.setattr(cache, 'CACHE_FILE', tmp_path / 'cache.json')
    monkeypatch.setattr(snapshot, 'SNAPSHOT_FILE', tmp_path / 'snapshot.json')
    monkeypatch.setattr(thesis, 'THESIS_FILE', tmp_path / 'thesis.json')


def _portfolio():
    holdings = etrade.consolidate_holdings(pd.DataFrame([{
        'Symbol': 'AAA', 'Symbol Description': 'Alpha', 'Current Price': 20.0,
        'Quantity': 10.0, 'Date Acquired': pd.Timestamp('2025-01-02'),
        'Total Cost': 100.0, 'Market Value': 200.0,
    }]), cash=50.0)
    transactions = pd.DataFrame([{
        'Date': pd.Timestamp('2025-01-02'), 'Security Name': 'ACH DEPOSIT REFID:1;',
        'Symbol': None, 'Quantity': None, 'Price': None, 'Total Value': 150.0,
        'Transaction Type': 'Transfer', 'Account': 'Brokerage',
    }])
    return build.build_portfolio(holdings, transactions, cash=50.0)


def _app(role='admin', script='app.py', **state):
    app = AppTest.from_file(str(REPO / script), default_timeout=60)
    app.session_state['authenticated'] = True
    app.session_state['role'] = role
    for key, value in state.items():
        app.session_state[key] = value
    return app


def _break_the_database(monkeypatch):
    def refuse(*args, **kwargs):
        raise ConnectionError('tenant/user not found')
    monkeypatch.setattr(db, 'dsn', lambda: 'postgresql://unreachable')
    monkeypatch.setattr(db, 'connect', refuse)
    monkeypatch.setattr(ledger, '_schema_ready', set())


def test_the_app_opens_on_local_data_when_the_database_is_down(monkeypatch):
    cache.save_portfolio(_portfolio())
    _break_the_database(monkeypatch)
    app = _app().run()
    assert not app.exception
    assert app.metric[0].value == '$250'
    assert any('could not be reached' in w.value for w in app.warning)
    assert not any('Database —' in i.value for i in app.sidebar.info)


def test_the_app_opens_when_the_database_is_down_and_nothing_is_stored(monkeypatch):
    _break_the_database(monkeypatch)
    app = _app().run()
    assert not app.exception
    assert any('could not be reached' in w.value for w in app.warning)


def test_refresh_problems_are_shown_after_the_rerun():
    app = _app(portfolio=_portfolio(), _refresh_problems=['2 requests failed']).run()
    assert any('2 requests failed' in w.value for w in app.warning)


def _page(app, name):
    app.run()
    return app.switch_page(f'ui/{name}.py').run()


def test_backfill_opens_in_demo_mode():
    app = _app(portfolio=_portfolio(), _demo_mode=True)
    assert not _page(app, 'backfill').exception


def test_guests_cannot_save_thesis_notes():
    assert not [b for b in _page(_app('guest', portfolio=_portfolio()), 'thesis').button
                if b.label == 'Save']
    assert [b for b in _page(_app('admin', portfolio=_portfolio()), 'thesis').button
            if b.label == 'Save']


def test_a_duplicate_can_be_left_out_from_the_backfill_page():
    row = {'Date': '2026-03-02', 'Security Name': 'AAA', 'Symbol': 'AAA', 'Quantity': 1.0,
           'Total Value': 10.0, 'Transaction Type': 'Bought', 'Account': 'Brokerage'}
    ledger.merge([{**row, 'Transaction ID': '1'}, {**row, 'Transaction ID': '2'}])
    app = _page(_app(portfolio=_portfolio()), 'backfill')
    assert not app.exception
    app.button(key='dup_2').click().run()
    assert ledger.excluded_ids() == ['2']
    assert app.button(key='dup_2').label == 'Count it'
