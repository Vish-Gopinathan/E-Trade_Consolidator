# CLAUDE.md

Guidance for AI agents working in this repository. User-facing documentation is
[README.md](README.md) and [docs/GUIDE.md](docs/GUIDE.md) — read the guide's
"How money is classified" and "What each metric means" sections before changing
anything in `portfolio/`.

## What this is

A private Streamlit dashboard over one person's real E\*TRADE accounts. The
numbers on screen are used to make actual financial decisions, so a metric that is
subtly wrong is worse than one that is absent. When a figure cannot be computed
honestly, the app shows nothing and says why — it does not approximate silently.

## Layout

```
app.py         Dashboard entry point: auth, sidebar, st.navigation
cli.py         Batch Excel export
demo.py        Same pages, fictional data
portfolio/     Data and logic
ui/            Streamlit pages, chrome, chart theme
config/        sectors.json — user-editable
data/          Runtime state. Gitignored. Real financial data.
               Includes ledger.db — the local transaction store (see rule 3).
tests/         pytest
```

`archive/` and `.claude/worktrees/` are not live code. Everything that runs is in
the tree above.

## Rules

### 1. `portfolio/` must not import streamlit

`portfolio/` is the logic layer; `ui/` renders and may import `portfolio/`. This
keeps the logic testable without a Streamlit runtime. The one exception is a
`try: import streamlit` inside a function to read secrets or session state, which
must degrade cleanly when there is no runtime.

### 2. Report keys are declared once, in `portfolio/schema.py`

Never write a report key as a string literal. `tests/test_schema.py` fails the
build if a key escapes the contract.

This rule exists because it was broken: the pages read `'Simple Return (%)'` while
analytics emitted `'Total Return (%)'`. Every lookup missed, nothing raised, and
the whole Performance page rendered em dashes — while demo mode looked correct,
because the demo fixtures happened to use the page's spelling. Demo data now runs
through the real engine for the same reason.

### 3. Never write portfolio data anywhere world-readable

The GitHub repository is **public**. An earlier version pushed snapshots, the
earnings store and the price store there through the Contents API, which bypasses
`.gitignore`. Holdings, cost basis and full transaction history would have been
world-readable.

That is the rule, and it is about *readability by strangers*, not about the data
leaving the machine. A **credentialed database is permitted** for the two stores
that cannot be rebuilt — the transaction ledger and the holdings snapshot — with
the connection string in `.env` or Streamlit secrets and never in the repo. See
`portfolio/storage/db.py`; no credentials configured means local SQLite, and the
test suite runs that way.

This was forced by hosting: a container gets a fresh filesystem on every restart,
`data/` is gitignored, and the ledger holds transactions E*TRADE will not serve
again. A store that dies with the container is not a store.

The price and earnings stores stay local. They are bulky, refetchable, and Yahoo
serves them without authentication, so they buy nothing by travelling.

`tests/conftest.py` pins every test to local SQLite. Without it, `etrade.py`'s
import-time `load_dotenv()` put a real connection string in the environment and a
test run wrote fixture rows into the live database.

### 4. Do not swallow exceptions

`except Exception: pass` around cache and snapshot writes made a failed save look
identical to a successful one, so data vanished on restart. Log it and surface it.

### 5. Transactions accumulate; they are never replaced

`portfolio/storage/ledger.py` is the only transaction
store that matters. Every other store is a snapshot written whole — correct for
holdings, which describe today. It was wrong for transactions.

E\*TRADE serves ~2 years and **the window slides forward with today's date**, so
each refresh returns less old history than the last. Because the cache
overwrote, the reported total deposited fell between two sessions with no
withdrawal behind it — and a large share of all deposits sat within six months
of the edge, so the figure was eroding steadily rather than once.

- `merge()` unions and dedupes; it can add history but never remove it. A
  narrower fetch window must never delete rows. `tests/test_ledger.py` guards
  exactly this.
- `merge()` seeds first, and seeding only fires on an empty table. Insert before
  seeding and the pre-window rows in the old JSON stores are lost for good.
- Dedupe on `Transaction ID` (E\*TRADE's `transactionId`), falling back to a
  composite. **`Ref ID` is not a row id** — it identifies a transfer *pair*, so
  both legs share one and most rows have none.
- A transaction fetched the day it happens appears to carry a temporary id that
  changes overnight. `merge()` swaps in the final id, but only when the fetch
  returns the new id and *no longer returns* the old one. Otherwise never
  dedupe identical rows with different ids: two equal orders in a day are ordinary.
  `suspected_duplicates()` reports them and the owner decides on Backfill, which
  records the id via `exclude()`. The row stays, or a refresh would re-add it.
- Trades are stored as quantity × price: buys positive, sells negative. That is
  the opposite of a CSV export's cash effect. `add_manual()` normalises it.
- Rows carry `account_id_key`, not just the display name. The accounts have been
  renamed; in an accumulating store a rename splits one account into two.

### 5a. A partial fetch must say so

`get_consolidated_transactions` returns what it could fetch and lists the windows
that failed in `failures`. Pass that list and show it. `st.rerun()` erases
warnings, so the refresh keeps them in `st.session_state._refresh_problems`.

Likewise an empty Yahoo batch is an outage, not an answer: `prices.ensure` reports
it as `fetch_failed` and must not mark those symbols `unavailable`.

### 6. Classification is derived, not stored

Run `classify.classify_frame()` before `reconcile_transfers()` on anything read
from the ledger. Rows carry the verdict the rules gave when they were written, so
without re-deriving, a fix reaches only rows fetched afterwards and the same
money is classified two ways depending on download date.

### 7. Fix the data, not the metric

When a demo fixture produces a nonsense figure, the fixture is usually wrong. The
demo once claimed $1.33M of deposits against a $705k portfolio, and
deposit-adjusted return correctly reported −76%. Fixing the fixture was right;
massaging the formula would have hidden a real failure mode.

## API gotchas

### E\*TRADE (`portfolio/etrade.py`)

- `Computed.accountBalance` is a **cash-side** figure, not total account value.
  Total value is `Computed.RealTimeValues.totalAccountValue`. Conflating them made
  cash read as $0 — the residual went negative and was clamped.
- Cash is `Computed.netCash`. Never derive it by subtraction.
- `list_transactions` rejects ranges over 90 days. `_date_chunks` splits into
  89-day windows. **Every window is a round trip whether or not it holds
  anything**, so the requested range is clamped to `MAX_HISTORY_DAYS` — asking for
  2000–2026 was 108 windows per account, 99 necessarily empty.
- `MAX_HISTORY_DAYS` is deliberately generous (3 years) against a documented
  2-year limit, because this account returned 806 days. Clamping too tight
  silently drops transactions; clamping too loose costs a few empty requests.
- **`list_transactions` returns at most 50 rows and must be paged** via `marker` /
  `moreTransactions`. Not paging silently truncates busy quarters — the numbers
  just come out slightly wrong, with nothing to indicate it.
- The list response already carries a `brokerage` block with quantity, price and
  `product.symbol`. `list_transaction_details` is a **fallback**, not the primary
  source; calling it per trade added 215 round trips on a real account.
- Sells come back with negative quantity.

- The paging marker is not reliable: a live window came back with exactly 50 of 61
  rows and no error. `_fetch_window` splits any window that ends on a full page.
- Quantities can be fractional to three decimals. Never round them to cents.

### yfinance (`portfolio/storage/earnings.py`, `prices.py`, `portfolio/market.py`)

- `get_earnings_dates()` needs **lxml** and raises `ImportError` without it. That
  error was caught and every symbol stored empty earnings. The JSON endpoints
  (`earnings_history`, `calendar`) are primary; `get_earnings_dates` is enrichment.
- `earnings_history.surprisePercent` is a **fraction**: 0.0410 means +4.10%.
- `earnings_history` is indexed by fiscal **quarter end**, not announcement date —
  they can be a month apart. Rows carry `date_is_report_date`; where it is false,
  the price reaction is left blank rather than measured against the wrong day.
- `calendar['Earnings Average']` is the consensus EPS estimate. The old code
  hardcoded the estimate to `None`, so that column was always empty.
- `auto_adjust=False` returns prices adjusted for **splits but not dividends**,
  despite the flag's name. Both halves matter — see the docstring in `prices.py`.
- ETFs return 404 for fundamentals. Expected, not an error.

### Streamlit

- `st.set_page_config` belongs only in the entry script (`app.py`, `demo.py`).
- Never put `st.download_button` inside `if st.button(...)`: the next rerun
  destroys it before it can be used. Build the payload eagerly, cache it on
  `fetched_at`, render the download button unconditionally.
- `@st.cache_data` cannot hash DataFrames. Key on a scalar like `fetched_at` and
  read the frame from session state.
- Adding a symbol to a module that pages import requires a **server restart** —
  the file watcher reloads page modules but not their imports.
- `st.metric`'s delta arrow always points up for a text delta. Do not use a text
  delta to describe a negative result.

## Invariants worth preserving

**Classification** (`portfolio/classify.py`) runs two passes. Pass 1 sees one row;
pass 2 sees all accounts combined and is the only place inter-account transfers can
be recognised, because the two legs live in different accounts. `PENDING_TRANSFER`
must never survive pass 2. An unmatched counterparty defaults to **external** — if
the far side were yours, its matching leg would be in the data — and is flagged
`Needs Review` rather than assumed.

**History** (`portfolio/history.py`) walks share counts backwards from today's
holdings, so today is exact by construction and any gap in the feed surfaces as a
residual in the earliest dates. Do not switch to a forward walk: it would put the
error on the most recent, most scrutinised numbers. Everything is on today's split
basis.

**Valuation date.** Returns run to `fetched_at`, never to today. Stored holdings
are reopened for weeks, and measuring to today shrank the annual rate daily.

**Splits** (`portfolio/splits.py`) for realised P&L come from the price store plus
the ledger's own `SPLIT RATIO` rows, which survive a host losing its files.

**Period returns** (`portfolio/periods.py`) are time-weighted, and that is the
opposite choice from `returns.py` on purpose. XIRR counts *when* money was added
because the deposit timing was the owner's decision; a period return must not,
because "how did this do since January" is a question about the investments and a
February deposit is noise in it. Both belong on the page, and the page says which
is which.

The chain divides by each day's **opening** balance, so anything at or below
`DORMANT_FLOOR` is not a small denominator, it is a broken one. Leading ones are
skipped (the account had not started); the rest refuse the period. The demo makes
this concrete: it trades from 2001 with cash flows from 2010, so the backward cash
walk reconstructs a **negative** balance for nine years. Divided into naively,
every one of those years reported a confident 0.0% — indistinguishable from a year
the portfolio genuinely went nowhere. A period the data cannot reach is dropped
rather than shown short, for the same reason: "5 years" over three years of
history is a claim about a period nobody measured.

`ui/rebuild.py` exists so Value Over Time and Performance rest on one
reconstruction rather than two. When the same figure is computed twice here, the
drift is silent — see rule 2.

**Charts** (`ui/theme.py`) use one validated palette. The green/red diverging pair
measures ΔE 7.2 for protanopia, inside the band that is only permissible with a
second, non-colour encoding — so those charts must also carry position against a
zero line, direct labels, and a table of the same numbers. Categorical hues are
assigned by identity, never by position: passing a sequence shorter than the label
list makes plotly recycle, which once gave a Cash slice the same blue as the
largest holding.

## Working here

```bash
pytest                          # ~190 tests, ~5s
streamlit run demo.py           # exercise the UI without real credentials
python cli.py --help
```

Verify UI changes in demo mode rather than asking the user to log in — it needs no
credentials and covers every page.

Use real E\*TRADE description wording in classification fixtures. Every failure
this code has had came from the exact text.
