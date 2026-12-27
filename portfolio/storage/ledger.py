"""
The accumulating transaction ledger.

Every other store in this package is a *snapshot* — written whole, read whole,
overwritten on the next refresh. That is correct for holdings, which only ever
describe today. It was quietly wrong for transactions.

E*TRADE serves roughly two years of history, and the window slides forward with
today's date. Because :mod:`portfolio.storage.cache` overwrites, a deposit made
25 months ago was in yesterday's total and gone from today's — the reported
"Total Deposited" fell with no withdrawal behind it. On a real account a large
share of all deposits sat within six months of that edge, with the oldest
already past it, so the figure eroded a little at a time.

So transactions accumulate here instead. The ledger only ever grows: each
refresh unions its rows in, and history that E*TRADE has stopped serving stays
because we already saw it. That also repairs a second failure — pass 2 pairs
transfer legs by REFID, so when one leg aged out of the window the survivor fell
through to "external" and an internal transfer became a phantom deposit. Both
legs now stay present.

**A database, not JSON.** ``ON CONFLICT ... DO NOTHING`` against a ``UNIQUE``
dedup key makes a re-merge idempotent at the storage layer rather than in
pandas; manual backfill rows need stable ids to be editable and a ``source``
column to stay honest about provenance; and typed columns remove the
``'1607'`` -> ``1607.0`` coercion that :mod:`portfolio.storage.cache` carries
``_TEXT_COLUMNS`` to defend against.

Local SQLite by default, Postgres when one is configured — see
:mod:`portfolio.storage.db`. Neither is world-readable: ``data/`` is gitignored
and the connection string lives only in secrets.
"""

import datetime
import json
import logging

import pandas as pd

from portfolio import paths
from portfolio.storage import db

LOGGER = logging.getLogger(__name__)

DB_PATH = paths.DATA_DIR / 'ledger.db'

#: Rows the app fetched from E*TRADE.
SOURCE_ETRADE = 'etrade'
#: Rows typed in by hand to cover history the API will not serve.
SOURCE_MANUAL = 'manual'
#: Rows imported from an E*TRADE CSV download.
SOURCE_CSV = 'csv'

#: Account label for money whose destination account cannot be established —
#: an account since closed, or one under a name it no longer carries. Honest
#: about the gap and reassignable later. The portfolio-level identity only needs
#: to know a dollar was external and not already counted, not where it landed.
UNATTRIBUTED = 'Unattributed'

#: DataFrame column order the rest of the app expects from a transaction frame.
FRAME_COLUMNS = [
    'Date', 'Security Name', 'Symbol', 'Quantity', 'Price', 'Total Value',
    'Transaction Type', 'Category', 'Account', 'Ref ID', 'Counterparty',
    'Transaction ID', 'Account ID Key', 'Account Last4', 'Source', 'Note',
]


#: Maps a ledger column onto the DataFrame column the app uses.
_COLUMN_MAP = {
    'date': 'Date', 'security_name': 'Security Name', 'symbol': 'Symbol',
    'quantity': 'Quantity', 'price': 'Price', 'total_value': 'Total Value',
    'txn_type': 'Transaction Type', 'category': 'Category',
    'account_name': 'Account', 'ref_id': 'Ref ID', 'counterparty': 'Counterparty',
    'txn_id': 'Transaction ID', 'account_id_key': 'Account ID Key',
    'account_last4': 'Account Last4', 'source': 'Source', 'note': 'Note',
}


# ── Connection ────────────────────────────────────────────────────────────────

#: Targets whose schema has already been created, so the check is paid once
#: rather than on every read — against a remote database it is a round trip.
#: Keyed by target rather than a single flag: tests point DB_PATH at a fresh
#: file per case, and a global flag left every one of them without tables.
_schema_ready = set()


def _connect():
    """
    Open the ledger, creating the schema on first use.

    Delegates to :mod:`portfolio.storage.db`, which decides between the local
    file and Postgres.
    """
    target = 'remote' if db.is_remote() else str(DB_PATH)
    if not db.is_remote():
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    if target not in _schema_ready:
        db.ensure_schema(DB_PATH)
        _schema_ready.add(target)
    return db.connect(DB_PATH)


# ── Dedup identity ────────────────────────────────────────────────────────────

def dedup_key(row: dict) -> str:
    """
    Stable identity for one transaction.

    ``Ref ID`` cannot serve here despite looking like an id: only 55 of 346 rows
    on this account carry one, and it identifies a *transfer pair* rather than a
    row — 37 distinct values across those 55 rows, by design, because both legs
    share it.

    E*TRADE's own ``transactionId`` is the real key. Rows that predate its
    capture — anything seeded from the old JSON cache — and every hand-entered
    row fall back to a composite of the fields that identify a transaction
    economically.

    **The two keys never collide, which is a trap.** A transaction seeded from
    the old cache keys on the composite; the *same* transaction fetched later
    keys on ``etrade:{id}``. Nothing stops both landing, and on the first real
    refresh after the ledger shipped that doubled the reported deposits.
    :func:`_insert` closes it: a row arriving with a transaction id first
    looks for an existing id-less row describing the same event and claims it.
    """
    txn_id = _clean_text(row.get('Transaction ID'))
    if txn_id:
        return f'etrade:{txn_id}'

    date = _iso_date(row.get('Date'))
    parts = [
        _clean_text(row.get('Account')),
        date,
        _clean_text(row.get('Transaction Type')),
        _number_key(row.get('Total Value')),
        _clean_text(row.get('Symbol')),
        _number_key(row.get('Quantity')),
        _clean_text(row.get('Security Name')),
    ]
    return 'composite:' + '|'.join(parts)


def _clean_text(value) -> str:
    """Normalise a value to comparable text, treating NaN and None as empty."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ''
    return str(value).strip()


def _number_key(value) -> str:
    """Round a number to cents so float noise cannot split one row into two."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return ''
    return '' if pd.isna(number) else f'{number:.2f}'


def _iso_date(value) -> str:
    """Date as ``YYYY-MM-DD``. Times are dropped: they vary between the list and
    detail endpoints for the same transaction, which would defeat deduping."""
    timestamp = pd.to_datetime(value, errors='coerce')
    return '' if pd.isna(timestamp) else timestamp.strftime('%Y-%m-%d')


# ── Reading ───────────────────────────────────────────────────────────────────

def load(seed: bool = True, include_excluded: bool = False) -> pd.DataFrame:
    """
    Every transaction the ledger holds, newest first.

    On first call the table is seeded from the existing JSON stores — see
    :func:`seed_from_stores`. That is not a convenience: those files are the only
    surviving copy of the rows that have already aged out of E*TRADE's window,
    and a refresh that merged before seeding would lose them permanently.

    Rows marked with :func:`exclude` are left out unless ``include_excluded``.
    """
    if seed:
        seed_from_stores()
    with _connect() as connection:
        rows = connection.execute(
            'SELECT * FROM transactions ORDER BY date DESC'
        ).fetchall()
        excluded = set() if include_excluded else set(_read_excluded(connection))
    if excluded:
        rows = [row for row in rows if row['txn_id'] not in excluded]
    return _rows_to_frame(rows)


def _rows_to_frame(rows) -> pd.DataFrame:
    """Turn ledger rows into the transaction frame the rest of the app expects."""
    if not rows:
        return pd.DataFrame(columns=FRAME_COLUMNS)

    frame = pd.DataFrame([dict(row) for row in rows])
    frame = frame.rename(columns=_COLUMN_MAP)
    frame['Date'] = pd.to_datetime(frame['Date'], errors='coerce')
    frame['Ledger ID'] = frame['id']

    for column in FRAME_COLUMNS:
        if column not in frame.columns:
            frame[column] = None
    # Counterparty and account digits must stay text; '1607' read back as 1607.0
    # breaks every counterparty lookup in classify.
    for column in ('Ref ID', 'Counterparty', 'Account Last4', 'Transaction ID'):
        frame[column] = frame[column].apply(_clean_text).replace('', None)

    return frame[FRAME_COLUMNS + ['Ledger ID']].reset_index(drop=True)


def coverage() -> dict:
    """
    What the ledger actually holds, for labelling totals honestly.

    A "Total Deposited" with no stated window is the bug this whole module
    exists to fix, so every figure derived from the ledger should be able to say
    what it covers.
    """
    with _connect() as connection:
        row = connection.execute(
            'SELECT COUNT(*) AS rows, MIN(date) AS start, MAX(date) AS end FROM transactions'
        ).fetchone()
        by_source = connection.execute(
            'SELECT source, COUNT(*) AS n FROM transactions GROUP BY source'
        ).fetchall()

    counts = {r['source']: r['n'] for r in by_source}
    return {
        'rows': row['rows'] or 0,
        'start': row['start'],
        'end': row['end'],
        'by_source': counts,
        'manual_rows': counts.get(SOURCE_MANUAL, 0) + counts.get(SOURCE_CSV, 0),
    }


# ── Writing ───────────────────────────────────────────────────────────────────

def merge(new_rows, source: str = SOURCE_ETRADE) -> pd.DataFrame:
    """
    Union a freshly fetched frame into the ledger and return everything held.

    Idempotent: re-merging the same fetch inserts nothing, because the unique
    dedup key rejects it. Rows already in the ledger but missing from ``new_rows``
    are untouched — that asymmetry *is* the fix. A narrower fetch window must
    never be able to delete history.

    Seeding runs first and must: it only fires on an empty table, so a refresh
    that inserted before seeding would leave the ledger permanently non-empty
    and the pre-window rows in the old JSON stores would never be picked up.
    """
    seed_from_stores()
    inserted = _insert(new_rows, source=source, is_fetch=source == SOURCE_ETRADE)
    if inserted:
        LOGGER.info('ledger: %d new row(s) from %s', inserted, source)
    return load(seed=False)


def add_manual(rows, source: str = SOURCE_MANUAL) -> int:
    """
    Add hand-entered or imported rows. Returns how many were actually stored.

    A row identical to one E*TRADE already reported collides on the composite
    dedup key and is skipped rather than doubling the money — which is the whole
    risk of manual backfill.
    """
    if source not in (SOURCE_MANUAL, SOURCE_CSV):
        raise ValueError(f'source must be {SOURCE_MANUAL!r} or {SOURCE_CSV!r}, got {source!r}')
    return _insert([_with_trade_sign(r) for r in _to_records(rows)], source=source)


def _with_trade_sign(row: dict) -> dict:
    """
    Give a hand-entered or imported trade the ledger's sign convention.

    E*TRADE trades are stored as quantity x price, with sells negative, so a buy
    is *positive*. A CSV export records the cash effect instead: a buy is money
    out, so negative. Stored as exported, a buy added cash to the rebuilt history.
    """
    sign = {'bought': 1, 'sold': -1}.get(_clean_text(row.get('Transaction Type')).lower())
    if sign is None:
        return row
    row = dict(row)
    for column in ('Quantity', 'Total Value'):
        number = _as_float(row.get(column))
        if number is not None:
            row[column] = sign * abs(number)
    return row


# ── Rows E*TRADE sent twice ───────────────────────────────────────────────────

#: Transaction ids left out of every figure, held in the ``meta`` table. The rows
#: themselves stay: deleting one would only let the next refresh add it back.
_META_EXCLUDED = 'excluded_transaction_ids'


def excluded_ids() -> list:
    """Transaction ids the owner has marked as duplicates."""
    with _connect() as connection:
        return _read_excluded(connection)


def _read_excluded(connection) -> list:
    row = connection.execute(
        db.q('SELECT value FROM meta WHERE key = ?'), (_META_EXCLUDED,)).fetchone()
    return list(json.loads(row['value']) or ()) if row else []


def _write_excluded(connection, txn_ids) -> None:
    connection.execute(
        db.q('INSERT INTO meta (key, value) VALUES (?,?) '
             'ON CONFLICT(key) DO UPDATE SET value = excluded.value'),
        (_META_EXCLUDED, json.dumps(sorted(txn_ids))),
    )


def exclude(txn_id: str) -> None:
    """Leave one transaction out of every figure, without deleting it."""
    set_meta(_META_EXCLUDED, sorted({*excluded_ids(), str(txn_id)}))


def restore(txn_id: str) -> None:
    """Count an excluded transaction again."""
    set_meta(_META_EXCLUDED, [i for i in excluded_ids() if i != str(txn_id)])


def suspected_duplicates(frame: pd.DataFrame) -> pd.DataFrame:
    """
    Rows identical in everything but E*TRADE's transaction id.

    Reported rather than removed: buying the same thing twice in a day is
    ordinary, and only the owner can tell that from one trade sent twice.
    """
    if frame.empty:
        return frame
    columns = ['Date', 'Account', 'Transaction Type', 'Symbol', 'Quantity',
               'Total Value', 'Security Name']
    amounts = pd.to_numeric(frame['Total Value'], errors='coerce').fillna(0)
    candidates = frame[frame['Transaction ID'].notna() & (amounts != 0)]
    return candidates[candidates.duplicated(columns, keep=False)].sort_values(columns[:4])


def _insert(rows, source: str, is_fetch: bool = False) -> int:
    """
    Insert rows, skipping anything already accounted for.

    Reads the existing table **once** and does all matching in memory. The
    obvious shape — a lookup per incoming row — costs two queries per row, which
    is unnoticeable against a local file and roughly fifteen minutes against a
    database across the network. Migrating 466 rows timed out that way.

    Rows accepted during this call join the in-memory set immediately, so a
    batch containing its own duplicates behaves exactly as if the rows had
    arrived one at a time.

    ``is_fetch`` says these rows are what E*TRADE returns now, which makes an id
    *missing* from them meaningful — see :func:`_superseded`.
    """
    records = _to_records(rows)
    if not records:
        return 0

    now = datetime.datetime.now().isoformat(timespec='seconds')

    # No bare except around the write: a save that fails silently is how data
    # vanished on restart before, so a failure here must reach the caller.
    with _connect() as connection:
        existing = [
            dict(r) for r in connection.execute(
                'SELECT id, txn_id, dedup_key, account_name, date, symbol, '
                'quantity, total_value, account_id_key, txn_type, source, created_at '
                'FROM transactions'
            ).fetchall()
        ]
        known_ids = {r['txn_id'] for r in existing if r['txn_id']}
        keyless = {r['txn_id']: r['id'] for r in existing
                   if r['txn_id'] and not r['account_id_key']}
        known_keys = {r['dedup_key'] for r in existing}

        payload, adoptions, account_keys = [], [], []
        excluded = set(_read_excluded(connection))
        returned = {_clean_text(r.get('Transaction ID')) for r in records} if is_fetch else set()
        provisional = [
            r for r in existing
            if is_fetch and r['txn_id'] not in returned | excluded and _is_provisional(r)
        ]
        for row in records:
            key = dedup_key(row)
            txn_id = _clean_text(row.get('Transaction ID')) or None

            account_key = _clean_text(row.get('Account ID Key')) or None

            if txn_id:
                if account_key and txn_id in keyless:
                    # Stored before the account's permanent id was captured.
                    account_keys.append((account_key, keyless.pop(txn_id)))
                if txn_id in known_ids:
                    continue                      # already here under its own id
                twin = (_match(existing, row, id_less_only=True)
                        or _superseded(provisional, row))
                if twin is not None:
                    # Claim the id-less row rather than adding a second copy of
                    # the same money, and stop it being claimed twice.
                    adoptions.append((txn_id, f'etrade:{txn_id}', twin['id']))
                    known_ids.discard(twin['txn_id'])
                    provisional = [r for r in provisional if r is not twin]
                    twin['txn_id'] = txn_id
                    if account_key and twin['id'] is not None and not twin['account_id_key']:
                        account_keys.append((account_key, twin['id']))
                    known_ids.add(txn_id)
                    continue
            else:
                if key in known_keys or _match(existing, row, id_less_only=False):
                    continue

            values = (
                key, txn_id, _iso_date(row.get('Date')),
                _clean_text(row.get('Security Name')) or None,
                _clean_text(row.get('Symbol')) or None,
                _as_float(row.get('Quantity')),
                _as_float(row.get('Price')),
                _as_float(row.get('Total Value')),
                _clean_text(row.get('Transaction Type')) or None,
                _clean_text(row.get('Category')) or None,
                _clean_text(row.get('Account')) or None,
                account_key,
                _clean_text(row.get('Account Last4')) or None,
                _clean_text(row.get('Ref ID')) or None,
                _clean_text(row.get('Counterparty')) or None,
                row.get('Source') or source,
                _clean_text(row.get('Note')) or None,
                now,
            )
            payload.append(values)
            known_keys.add(key)
            if txn_id:
                known_ids.add(txn_id)
            # Visible to the rest of this batch, exactly as a committed row.
            existing.append({
                'id': None, 'txn_id': txn_id, 'dedup_key': key,
                'account_name': values[10], 'date': values[2], 'symbol': values[4],
                'quantity': values[5], 'total_value': values[7],
                'account_id_key': account_key, 'txn_type': values[8],
                'source': values[15], 'created_at': now,
            })

        # Both copies already stored, from before the swap above existed. Leave the
        # temporary one out, unless the owner has already left out the other.
        stale = []
        for row in records if provisional else ():
            txn_id = _clean_text(row.get('Transaction ID'))
            if any(txn_id == new_id for new_id, _, _ in adoptions) or txn_id in excluded:
                continue
            twin = _superseded(provisional, row)
            if twin is not None:
                provisional = [r for r in provisional if r is not twin]
                stale.append(twin['txn_id'])
        if stale:
            LOGGER.info('ledger: leaving out temporary id(s) %s', ', '.join(stale))
            _write_excluded(connection, excluded | set(stale))

        if adoptions:
            db.executemany(
                connection,
                db.q('UPDATE transactions SET txn_id = ?, dedup_key = ? WHERE id = ?'),
                adoptions,
            )
        if account_keys:
            db.executemany(
                connection,
                db.q('UPDATE transactions SET account_id_key = ? WHERE id = ?'),
                account_keys,
            )
        if payload:
            # ON CONFLICT DO NOTHING rather than SQLite's INSERT OR IGNORE: both
            # accept it, and it is the last line of defence if two rows in one
            # batch share a key.
            db.executemany(
                connection,
                db.q("""
                INSERT INTO transactions (
                    dedup_key, txn_id, date, security_name, symbol, quantity, price,
                    total_value, txn_type, category, account_name, account_id_key,
                    account_last4, ref_id, counterparty, source, note, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (dedup_key) DO NOTHING
                """),
                payload,
            )
    return len(payload)


def _is_provisional(stored) -> bool:
    """
    Whether a row was stored so soon after it happened that its id may change.

    E*TRADE appears to give a transaction a temporary id on the day it happens
    and a final one overnight. One day of slack because a host's clock runs on
    UTC, where an evening refresh is already tomorrow.
    """
    if stored['source'] != SOURCE_ETRADE or not stored['txn_id']:
        return False
    age = pd.Timestamp(stored['created_at'][:10]) - pd.Timestamp(stored['date'])
    return age.days <= 1


def _superseded(provisional, row):
    """
    The temporary copy that ``row`` is the final version of, or None.

    ``provisional`` holds only rows E*TRADE has *stopped returning*. That is what
    separates one trade under a new id from two identical orders: both of those
    are still returned. Everything but the id must match, including the date.
    """
    candidates = [
        r for r in provisional
        if r['date'] == _iso_date(row.get('Date'))
        and _clean_text(r['txn_type']) == _clean_text(row.get('Transaction Type'))
    ]
    return _match(candidates, row, id_less_only=False)


def _match(existing, row, id_less_only: bool):
    """
    The stored row describing the same event as ``row``, or None.

    Matching is tolerant on date and amount, which legitimately drift between a
    statement, a hand-typed note and the API, but strict on account, symbol,
    quantity and direction.

    **Zero-dollar rows are never matched.** An in-kind transfer and an IRA
    tax-year marker both post $0.00 with no symbol and no quantity, so only the
    description separates them, which the composite key already covers.
    """
    account_key = _clean_text(row.get('Account ID Key'))
    account, date, symbol, quantity, amount = _row_identity(row)
    if abs(amount or 0.0) < 0.005:
        return None
    low, high = _date_window(date)
    for candidate in existing:
        if id_less_only and candidate['txn_id']:
            continue
        same_key = account_key and candidate['account_id_key'] == account_key
        if not same_key and (candidate['account_name'] or '') != (account or ''):
            continue
        if not (low <= (candidate['date'] or '') <= high):
            continue
        if _same_event(candidate, symbol, quantity, amount):
            return candidate
    return None


def _same_event(candidate, symbol, quantity, amount) -> bool:
    """Whether a stored row and these fields describe one transaction."""
    if _clean_text(candidate['symbol']) != _clean_text(symbol):
        return False
    theirs = candidate['quantity']
    if (quantity is None) != (theirs is None):
        return False
    if quantity is not None and abs(abs(quantity) - abs(theirs)) > 1e-6:
        return False
    # Opposite directions are two events: a deposit and an equal withdrawal days
    # apart, or a same-price round trip. Ignoring the sign dropped the second.
    # A trade's direction is its quantity's: old rows carry either sign of amount.
    ours, other = ((amount or 0.0, candidate['total_value'] or 0.0)
                   if quantity is None else (quantity, theirs))
    if ours * other < 0:
        return False
    return abs(abs(amount or 0.0) - abs(candidate['total_value'] or 0.0)) <= _AMOUNT_SLACK


#: How far a hand-entered date may sit from the broker's posting date and still
#: describe the same event. Deposit notes record the day money was *sent*;
#: E*TRADE records the day it posted, which is often the next business day.
_DATE_SLACK_DAYS = 3

#: Amounts are compared with a tolerance rather than as a rounded key. The same
#: transaction can differ in the last cent between sources — a statement records
#: the settled amount while the API recomputes quantity x price — and a value
#: that round-tripped through JSON can differ from a freshly fetched one in the
#: final float bit, which is enough to make two identical numbers round apart.
_AMOUNT_SLACK = 0.011


def _date_window(date: str) -> tuple:
    """
    The inclusive date range a match may fall in, as plain strings.

    Computed here rather than in SQL because SQLite spells it ``date(?, '-3
    days')`` and Postgres ``?::date - interval '3 days'``. Doing the arithmetic
    in Python leaves no dialect-specific expression in the query at all.
    """
    anchor = pd.Timestamp(date)
    slack = pd.Timedelta(days=_DATE_SLACK_DAYS)
    return (anchor - slack).strftime('%Y-%m-%d'), (anchor + slack).strftime('%Y-%m-%d')


def _row_identity(row: dict) -> tuple:
    """The fields :func:`_match` compares, pulled off an incoming row."""
    return (
        _clean_text(row.get('Account')),
        _iso_date(row.get('Date')),
        _clean_text(row.get('Symbol')),
        _as_float(row.get('Quantity')),
        _as_float(row.get('Total Value')) or 0.0,
    )


def _to_records(rows) -> list:
    """Accept a DataFrame or a list of dicts; drop rows with no usable date."""
    if isinstance(rows, pd.DataFrame):
        if rows.empty:
            return []
        records = rows.to_dict('records')
    else:
        records = list(rows or [])
    return [r for r in records if _iso_date(r.get('Date'))]


def _as_float(value):
    """Numeric or None — never NaN, which SQLite would store as a real NaN."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if pd.isna(number) else number


def reconcile_duplicates(dry_run: bool = True) -> dict:
    """
    Collapse id-less rows that a later fetch has since supplied with an id.

    Repairs ledgers written before :func:`_insert` claimed id-less rows, when a seeded
    row and its freshly fetched twin keyed differently and both survived. Safe to
    re-run: once a pair is collapsed there is nothing left to match.

    Rows with **no** fresh twin are kept, and that is the important half. A
    deposit that has already fallen out of E*TRADE's two-year window exists only
    as an id-less row, and deleting it would undo the very thing this module was
    built to prevent.

    Args:
        dry_run: Report what would be removed without touching anything.

    Returns:
        ``{'removed': n, 'kept': n, 'rows': [...]}`` — ``rows`` describes each
        id-less row and whether a twin was found, so the caller can show its
        working before committing.
    """
    with _connect() as connection:
        legacy = connection.execute(
            'SELECT * FROM transactions WHERE txn_id IS NULL ORDER BY date'
        ).fetchall()

        removed, kept, report = 0, 0, []
        for row in legacy:
            twin = _find_fresh_twin(connection, row)
            entry = {
                'id': row['id'], 'date': row['date'], 'account': row['account_name'],
                'type': row['txn_type'], 'amount': row['total_value'],
                'symbol': row['symbol'], 'source': row['source'],
                'twin': twin['id'] if twin else None,
            }
            report.append(entry)
            if twin is None:
                kept += 1
                continue
            removed += 1
            if not dry_run:
                connection.execute(
                    db.q('DELETE FROM transactions WHERE id = ?'), (row['id'],))

    return {'removed': removed, 'kept': kept, 'rows': report}


def _find_fresh_twin(connection, row):
    """The id-carrying row describing the same event as ``row``, if any."""
    candidates = connection.execute(
        db.q("""
        SELECT id, total_value, quantity, symbol FROM transactions
        WHERE txn_id IS NOT NULL
          AND account_name IS ?
          AND date BETWEEN ? AND ?
        """),
        (row['account_name'], *_date_window(row['date'])),
    ).fetchall()

    for candidate in candidates:
        if _same_event(candidate, row['symbol'], row['quantity'], row['total_value']):
            return candidate
    return None


def update_row(ledger_id: int, **fields) -> None:
    """
    Edit one hand-entered row. Broker rows are immutable.

    Letting a correction rewrite what E*TRADE reported would leave the ledger
    disagreeing with the source with no record of who changed it.
    """
    reverse = {v: k for k, v in _COLUMN_MAP.items()}
    updates = {reverse[k]: v for k, v in fields.items() if k in reverse}
    if not updates:
        return

    assignments = ', '.join(f'{column} = ?' for column in updates)
    with _connect() as connection:
        row = connection.execute(
            db.q('SELECT source FROM transactions WHERE id = ?'), (ledger_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f'no ledger row with id {ledger_id}')
        if row['source'] == SOURCE_ETRADE:
            raise ValueError('E*TRADE rows are immutable; only manual rows can be edited')
        connection.execute(
            db.q(f'UPDATE transactions SET {assignments} WHERE id = ?'),
            (*updates.values(), ledger_id),
        )


def delete_row(ledger_id: int) -> None:
    """Remove one hand-entered row. Broker rows cannot be deleted."""
    with _connect() as connection:
        row = connection.execute(
            db.q('SELECT source FROM transactions WHERE id = ?'), (ledger_id,)
        ).fetchone()
        if row is None:
            return
        if row['source'] == SOURCE_ETRADE:
            raise ValueError('E*TRADE rows are immutable; only manual rows can be deleted')
        connection.execute(
            db.q('DELETE FROM transactions WHERE id = ?'), (ledger_id,))


# ── Account identity ──────────────────────────────────────────────────────────

def remember_accounts(accounts: list) -> None:
    """
    Record ``account_id_key -> (last 4, display name)``.

    The ``Account`` column is ``accountName`` as it read at fetch time, and these
    accounts have been renamed more than once. In a frame rebuilt every refresh
    that is harmless. In a ledger that accumulates it is not: rows written before
    a rename keep the old label while new rows get the new one, so one account
    silently splits into two and every per-account total is wrong.

    Storing the opaque key alongside each row keeps identity stable, and keeping
    the map here means a closed account stays resolvable after E*TRADE drops it
    from the accounts list.
    """
    if not accounts:
        return
    now = datetime.datetime.now().isoformat(timespec='seconds')
    with _connect() as connection:
        db.executemany(
            connection,
            db.q("""
            INSERT INTO accounts (account_id_key, account_last4, account_name, updated_at)
            VALUES (?,?,?,?)
            ON CONFLICT (account_id_key) DO UPDATE SET
                account_last4 = COALESCE(excluded.account_last4, accounts.account_last4),
                account_name  = COALESCE(excluded.account_name, accounts.account_name),
                updated_at    = excluded.updated_at
            """),
            [
                (
                    _clean_text(a.get('account_id_key')),
                    _clean_text(a.get('account_id'))[-4:] or None,
                    _clean_text(a.get('account_name')) or None,
                    now,
                )
                for a in accounts if _clean_text(a.get('account_id_key'))
            ],
        )


def known_accounts() -> dict:
    """``{account_id_key: {'last4', 'name'}}`` for every account ever seen."""
    with _connect() as connection:
        rows = connection.execute('SELECT * FROM accounts').fetchall()
    return {
        r['account_id_key']: {'last4': r['account_last4'], 'name': r['account_name']}
        for r in rows
    }


# ── Metadata ──────────────────────────────────────────────────────────────────

def get_meta(key: str, default=None):
    """Read one metadata value."""
    with _connect() as connection:
        row = connection.execute(
            db.q('SELECT value FROM meta WHERE key = ?'), (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row['value'])
    except (json.JSONDecodeError, TypeError):
        return row['value']


def set_meta(key: str, value) -> None:
    """Write one metadata value."""
    with _connect() as connection:
        connection.execute(
            db.q('INSERT INTO meta (key, value) VALUES (?,?) '
                 'ON CONFLICT(key) DO UPDATE SET value = excluded.value'),
            (key, json.dumps(value)),
        )


# ── Seeding ───────────────────────────────────────────────────────────────────

def seed_from_stores() -> int:
    """
    Populate an empty ledger from the JSON stores written before it existed.

    Runs once, and only when the table is empty. ``data/portfolio_cache.json``
    and ``data/month_end_snapshot.json`` between them still hold the June and
    July 2024 rows that E*TRADE has already stopped serving; if a refresh merged
    before this ran, those rows would be gone for good.
    """
    with _connect() as connection:
        already = connection.execute('SELECT COUNT(*) AS n FROM transactions').fetchone()['n']
    if already:
        return 0

    from portfolio.storage import cache, snapshot

    total = 0
    for label, loader in (('cache', cache.load_portfolio), ('snapshot', snapshot.load)):
        try:
            portfolio = loader()
        except Exception as exc:
            LOGGER.warning('ledger seed: could not read %s (%s)', label, exc)
            continue
        if not portfolio:
            continue
        transactions = portfolio.get('transactions')
        if transactions is None or (hasattr(transactions, 'empty') and transactions.empty):
            continue
        added = _insert(transactions, source=SOURCE_ETRADE)
        total += added
        LOGGER.info('ledger seed: %d row(s) from %s', added, label)

    if total:
        set_meta('seeded_at', datetime.datetime.now().isoformat(timespec='seconds'))
    return total
