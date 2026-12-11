"""OpenBB-backed DataClient — a community/no-API-key alternative to Financial Datasets.

OpenBB (https://openbb.co) is an aggregator: one Python SDK in front of many
upstream providers (Yahoo Finance, SEC EDGAR, FMP, Polygon, ...). This class
satisfies `hedge_fund.data.protocol.DataClient` structurally (see that module
for the full contract every provider must honor), so a mandate can point at
it instead of Financial Datasets. Nothing in the engine imports this module —
pass an instance wherever a `DataClient` is expected:

    from hedge_fund.data.openbb_client import OpenBBClient
    from hedge_fund.data.cached import CachedDataClient

    fd = CachedDataClient(OpenBBClient())
    result = backtest_fund(fund, start, end, fd, universe)

Install: ``pip install openbb openbb-equity openbb-yfinance`` into this
project's own virtualenv (not a Poetry extra — OpenBB's metapackage hard-
pulls ``openbb-devtools``, which needs ``pytest>=9``, head-on into this
project's own ``pytest ^7.4`` dev pin; a plain pip install sidesteps that
without forcing a project-wide pytest major bump for an optional client
nobody has to install). Needs Python <3.15 for now: ``openbb-yfinance``
depends on ``pywry``, which doesn't yet have a 3.15-compatible release.
Requires OpenBB >=5.0 specifically: the 4.x line is AGPL-3.0, a poor fit to
pull into an MIT project; 5.0 relicensed to Apache-2.0 and, as part of the
same rewrite, split `equity`/provider packages out of the base install.

What this gets you for free (provider="yfinance" / "sec", no key needed):
- `get_prices`, `get_snapshot` — daily OHLCV and a live quote.
- `get_news` — Yahoo's live feed (via yfinance) ignores the requested date
  range server-side and always returns today's current headlines; this
  client re-filters the result against [start_date, end_date] itself, so
  a backtest gets an honest empty list for any past date rather than
  today's news mislabeled as history. In practice this makes `get_news`
  usable only for "what's out right now" (a live/paper fund), not for
  retrieving real historical news coverage in a backtest.
- `get_insider_trades` (provider="sec") — real SEC Form 4 filings read
  straight from EDGAR, with a genuine filing_date/transaction_date.
- `get_company_facts` — profile metadata. `cik`/`sic_*` are always None;
  Yahoo's profile doesn't carry them.

What is structurally degraded here, and why — read before backtesting:

- `get_financial_metrics` / `get_market_cap` / `get_earnings*`: Yahoo's
  `fundamental.metrics` returns only the CURRENT snapshot, never history —
  it cannot answer "what was known as of this past date" at all, so this
  client refuses provider="yfinance" for these methods outright rather than
  silently leaking today's numbers into a backtest. The default provider
  for them is "fmp" instead, which needs its own key (OPENBB_FMP_API_KEY).
  Even "fmp" only gives a fiscal *period end*, never the SEC filing's real
  public date — there is no `filing_date` equivalent to read. Fabricating
  one would corrupt `hedge_fund/signals/pead.py`, which times its drift
  window off a real filing_date, and the LLM agents' size-breakpoint
  lookup in `hedge_fund/features/snapshot.py`. So `filing_date` is always
  None here, and every row is additionally dropped unless its period end
  is more than `filing_lag_days` (default 95 — longer than any 10-K/10-Q's
  statutory deadline) before the requested date, as a conservative stand-in
  for the point-in-time filter Financial Datasets does exactly with the
  real filing_date. An analyst that requires filing_date will correctly
  abstain on every row rather than trade off fabricated timing — that is
  the project's existing "insufficient data" contract doing its job, not a
  bug here.
  `get_market_cap` is derived from `get_prices`' close on `end_date` (which
  *is* point-in-time) times the provider's *current* shares outstanding —
  an approximation: share counts drift slowly, but this will not track a
  secondary offering or a large buyback precisely as of a past date.
- `screen` / `screener_fields`: not implemented; both raise
  `NotImplementedError`. Financial Datasets' screener answers "which
  companies passed this filter as of a past date" from each company's
  filing history (see `hedge_fund/data/screener.py`); nothing in OpenBB,
  including yfinance's own screener, can answer that — only "right now".
  Implementing it would mean quietly running every backtest's screen on
  today's numbers, exactly the look-ahead the FD screener module refuses.
"""

from __future__ import annotations

from datetime import date as _date
from datetime import datetime, timedelta, timezone
from typing import Any

from hedge_fund.data.models import (
    CompanyFacts,
    CompanyNews,
    Earnings,
    EarningsData,
    EarningsRecord,
    FinancialMetrics,
    InsiderTrade,
    Price,
    PriceSnapshot,
)
from hedge_fund.data.screener import OrderBy, ScreenerFields, ScreenFilter, ScreenRow

INSTALL_HINT = "OpenBB is not installed: pip install openbb openbb-equity openbb-yfinance"
DEFAULT_FILING_LAG_DAYS = 95
_INTERVAL_UNITS = {"minute": "m", "hour": "h"}


class OpenBBClient:
    """A `DataClient` backed by the OpenBB SDK. See the module docstring for
    which methods are free/complete and which are degraded by design.

    *obb* is injectable for tests; leave it None to lazily import the real
    `openbb` package on first use (so importing this module, or
    constructing a client that is never called, never pays OpenBB's own
    (substantial) import cost).
    """

    def __init__(
        self,
        *,
        price_provider: str = "yfinance",
        news_provider: str = "yfinance",
        insider_provider: str = "sec",
        fundamentals_provider: str = "fmp",
        filing_lag_days: int = DEFAULT_FILING_LAG_DAYS,
        obb: Any = None,
    ) -> None:
        if fundamentals_provider == "yfinance":
            raise ValueError("fundamentals_provider='yfinance' cannot honor point-in-time requests " "(it only exposes the current snapshot, never history); pass 'fmp' " "(needs OPENBB_FMP_API_KEY) or another provider that serves real history.")
        self._price_provider = price_provider
        self._news_provider = news_provider
        self._insider_provider = insider_provider
        self._fundamentals_provider = fundamentals_provider
        self._filing_lag_days = filing_lag_days
        self._obb = obb

    @property
    def _client(self) -> Any:
        if self._obb is None:
            try:
                from openbb import obb
            except ImportError as exc:
                raise ImportError(INSTALL_HINT) from exc
            self._obb = obb
        return self._obb

    # ------------------------------------------------------------------
    # Prices
    # ------------------------------------------------------------------

    def get_prices(
        self,
        ticker: str,
        start_date: str,
        end_date: str,
        interval: str = "day",
        interval_multiplier: int = 1,
    ) -> list[Price]:
        kwargs: dict = {}
        if interval == "day":
            pass
        elif interval in _INTERVAL_UNITS:
            # Yahoo's own intraday history is short (roughly 1-2 months for
            # minute/hour bars) — fine for a live/paper fund, not a deep
            # backtest. OpenBB surfaces whatever Yahoo refuses to serve as
            # an empty result, not an error.
            kwargs["interval"] = f"{interval_multiplier}{_INTERVAL_UNITS[interval]}"
        else:
            raise ValueError(f"OpenBBClient does not support interval={interval!r}; " "yfinance only serves 'day', 'minute', or 'hour' bars")
        rows = self._results(
            self._client.equity.price.historical,
            ticker,
            start_date=start_date,
            end_date=end_date,
            provider=self._price_provider,
            **kwargs,
        )
        return [
            Price(
                open=float(row.open),
                close=float(row.close),
                high=float(row.high),
                low=float(row.low),
                volume=int(row.volume or 0),
                time=_bar_time(row.date),
            )
            for row in rows
        ]

    def get_snapshot(self, ticker: str) -> PriceSnapshot | None:
        rows = self._results(self._client.equity.price.quote, ticker, provider=self._price_provider)
        if not rows:
            return None
        row = rows[0]
        price = getattr(row, "last_price", None)
        if price is None:
            return None
        prev_close = getattr(row, "prev_close", None)
        day_change = (price - prev_close) if prev_close else None
        day_change_percent = (day_change / prev_close) if day_change and prev_close else None
        return PriceSnapshot(
            ticker=ticker,
            price=float(price),
            # Not the server's trade timestamp (quote() doesn't carry one) —
            # this is "now", the moment the quote was fetched.
            time=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            day_change=day_change,
            day_change_percent=day_change_percent,
        )

    # ------------------------------------------------------------------
    # Financial Metrics — see the module docstring: degraded by design.
    # ------------------------------------------------------------------

    def get_financial_metrics(
        self,
        ticker: str,
        end_date: str,
        period: str = "ttm",
        limit: int = 10,
    ) -> list[FinancialMetrics]:
        cutoff = _date.fromisoformat(end_date) - timedelta(days=self._filing_lag_days)
        # FMP's own default (ttm="only") returns a single current TTM blob —
        # the same problem as yfinance. ttm="exclude" asks for the real
        # per-period history instead; these two kwargs are FMP-specific, so
        # only sent when that's the provider in use.
        fmp_kwargs = {"ttm": "exclude", "period": "quarter" if period in ("ttm", "quarterly") else "annual"} if self._fundamentals_provider == "fmp" else {}
        request_limit = max(limit * 4, 20)
        metrics_rows = {
            row.period_ending: row
            for row in self._results(
                self._client.equity.fundamental.metrics,
                ticker,
                limit=request_limit,
                provider=self._fundamentals_provider,
                **fmp_kwargs,
            )
            if getattr(row, "period_ending", None) is not None
        }
        ratios_rows = {
            row.period_ending: row
            for row in self._results(
                self._client.equity.fundamental.ratios,
                ticker,
                limit=request_limit,
                provider=self._fundamentals_provider,
                **fmp_kwargs,
            )
            if getattr(row, "period_ending", None) is not None
        }
        out: list[FinancialMetrics] = []
        for period_end in sorted(set(metrics_rows) | set(ratios_rows), reverse=True):
            if period_end > cutoff:
                continue  # not safely public yet as of end_date (conservative filing lag)
            out.append(_to_financial_metrics(ticker, period_end, period, metrics_rows.get(period_end), ratios_rows.get(period_end)))
            if len(out) >= limit:
                break
        return out

    def get_market_cap(self, ticker: str, end_date: str) -> float | None:
        prices = self.get_prices(ticker, end_date, end_date)
        if not prices:
            return None
        rows = self._results(self._client.equity.profile, ticker, provider="yfinance")
        shares = getattr(rows[0], "shares_outstanding", None) if rows else None
        if shares is None:
            return None
        return prices[-1].close * shares

    # ------------------------------------------------------------------
    # News
    # ------------------------------------------------------------------

    def get_news(
        self,
        ticker: str,
        end_date: str,
        start_date: str | None = None,
        limit: int = 1000,
    ) -> list[CompanyNews]:
        rows = self._results(
            self._client.news.company,
            symbol=ticker,
            end_date=end_date,
            start_date=start_date,
            limit=limit,
            provider=self._news_provider,
        )
        # Yahoo's feed (via yfinance) ignores start_date/end_date server-side
        # and always hands back its current live headlines, dated today —
        # confirmed by requesting a 1990 window and getting today's news
        # back unfiltered. Re-filtering here is what keeps a backtest from
        # silently mistaking today's news for some past date's: it turns
        # that failure into an honest empty result instead.
        out = []
        for row in rows:
            date = _iso(getattr(row, "date", None))
            if date is None or date > end_date or (start_date is not None and date < start_date):
                continue
            out.append(
                CompanyNews(
                    ticker=ticker,
                    title=row.title,
                    source=row.source or self._news_provider,
                    date=date,
                    url=row.url,
                )
            )
        return out

    # ------------------------------------------------------------------
    # Insider Trades — real filing dates via SEC EDGAR (provider="sec")
    # ------------------------------------------------------------------

    def get_insider_trades(
        self,
        ticker: str,
        end_date: str,
        start_date: str | None = None,
        limit: int = 1000,
    ) -> list[InsiderTrade]:
        rows = self._results(
            self._client.equity.ownership.insider_trading,
            ticker,
            limit=limit,
            provider=self._insider_provider,
        )
        out = []
        for row in rows:
            filing_date = _iso(getattr(row, "filing_date", None))
            if filing_date is None or filing_date > end_date:
                continue
            if start_date is not None and filing_date < start_date:
                continue
            owned_after = getattr(row, "securities_owned", None)
            transacted = getattr(row, "securities_transacted", None)
            disposed = str(getattr(row, "acquisition_or_disposition", "")).lower().startswith("d")
            owned_before = None
            if owned_after is not None and transacted is not None:
                owned_before = owned_after + transacted if disposed else owned_after - transacted
            price = getattr(row, "transaction_price", None)
            out.append(
                InsiderTrade(
                    ticker=ticker,
                    name=getattr(row, "owner_name", None) or "",
                    filing_date=filing_date,
                    is_board_director=bool(getattr(row, "director", False)),
                    issuer=getattr(row, "company_name", None),
                    title=getattr(row, "owner_title", None),
                    transaction_date=_iso(getattr(row, "transaction_date", None)),
                    transaction_type="disposition" if disposed else "acquisition",
                    transaction_shares=transacted,
                    transaction_price_per_share=price,
                    transaction_value=(transacted * price) if transacted is not None and price is not None else None,
                    shares_owned_before_transaction=owned_before,
                    shares_owned_after_transaction=owned_after,
                    security_title=getattr(row, "security_type", None),
                )
            )
            if len(out) >= limit:
                break
        return out

    # ------------------------------------------------------------------
    # Company Facts
    # ------------------------------------------------------------------

    def get_company_facts(self, ticker: str) -> CompanyFacts | None:
        rows = self._results(self._client.equity.profile, ticker, provider="yfinance")
        if not rows:
            return None
        row = rows[0]
        city, state, country = (getattr(row, a, None) for a in ("hq_address_city", "hq_state", "hq_country"))
        location = ", ".join(part for part in (city, state, country) if part) or None
        return CompanyFacts(
            ticker=ticker,
            name=getattr(row, "name", None),
            sector=getattr(row, "sector", None),
            industry=getattr(row, "industry_category", None),
            exchange=getattr(row, "stock_exchange", None),
            location=location,
            # Yahoo's profile carries none of these:
            cik=None,
            category=None,
            sec_filings_url=None,
            sic_code=None,
            sic_industry=None,
            sic_sector=None,
        )

    # ------------------------------------------------------------------
    # Earnings — same point-in-time limits as get_financial_metrics
    # ------------------------------------------------------------------

    def get_earnings(self, ticker: str) -> Earnings | None:
        history = self.get_earnings_history(ticker, limit=1)
        if not history:
            return None
        record = history[0]
        return Earnings(
            ticker=ticker,
            report_period=record.report_period,
            fiscal_period=record.fiscal_period,
            currency=record.currency,
            quarterly=record.quarterly,
        )

    def get_earnings_history(self, ticker: str, limit: int = 12) -> list[EarningsRecord]:
        rows = self._results(
            self._client.equity.fundamental.historical_eps,
            ticker,
            limit=limit,
            provider=self._fundamentals_provider,
        )
        out = []
        for row in rows[:limit]:
            report_period = _iso(getattr(row, "date", None))
            if report_period is None:
                continue
            out.append(
                EarningsRecord(
                    ticker=ticker,
                    report_period=report_period,
                    source_type="eps",
                    # Unknown here — see the module docstring; PEAD and anything
                    # else keyed on filing_date will correctly abstain on these.
                    filing_date=None,
                    filing_datetime=None,
                    quarterly=EarningsData(
                        revenue=getattr(row, "revenue_actual", None),
                        estimated_revenue=getattr(row, "revenue_estimated", None),
                        earnings_per_share=getattr(row, "eps_actual", None),
                        estimated_earnings_per_share=getattr(row, "eps_estimated", None),
                    ),
                )
            )
        return out

    # ------------------------------------------------------------------
    # Screener — not implemented; see the module docstring.
    # ------------------------------------------------------------------

    def screen(
        self,
        as_of: str,
        filters: list[ScreenFilter],
        *,
        order_by: OrderBy | None = None,
        limit: int = 0,
    ) -> list[ScreenRow]:
        raise NotImplementedError("OpenBBClient has no point-in-time screener: no provider behind OpenBB " "(including yfinance's own screener) can answer 'which companies passed " "this filter as of a past date' — only 'right now'. Use FDClient for " "screen(), or filter a fixed universe yourself.")

    def screener_fields(self) -> ScreenerFields:
        raise NotImplementedError("OpenBBClient has no point-in-time screener; see screen().")

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _results(self, fn, *args, **kwargs) -> list:
        return fn(*args, **kwargs).results


def _bar_time(value: Any) -> str:
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    # A daily bar's date, with no intraday time component to add.
    day = value.isoformat() if isinstance(value, _date) else str(value)
    return f"{day}T00:00:00Z"


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, (_date, datetime)):
        return value.isoformat()
    return str(value)


def _to_financial_metrics(
    ticker: str,
    period_end: _date,
    period: str,
    metrics_row: Any,
    ratios_row: Any,
) -> FinancialMetrics:
    def m(name: str) -> float | None:
        return getattr(metrics_row, name, None) if metrics_row is not None else None

    def r(name: str) -> float | None:
        return getattr(ratios_row, name, None) if ratios_row is not None else None

    source = metrics_row if metrics_row is not None else ratios_row
    return FinancialMetrics(
        ticker=ticker,
        report_period=period_end.isoformat(),
        period=getattr(source, "fiscal_period", None) or period,
        currency=getattr(source, "currency", None),
        filing_date=None,
        filing_datetime=None,  # see module docstring
        market_cap=m("market_cap"),
        enterprise_value=m("enterprise_value"),
        price_to_earnings_ratio=r("price_to_earnings"),
        price_to_book_ratio=r("price_to_book"),
        price_to_sales_ratio=r("price_to_sales"),
        enterprise_value_to_ebitda_ratio=m("ev_to_ebitda"),
        enterprise_value_to_revenue_ratio=m("ev_to_sales"),
        free_cash_flow_yield=m("free_cash_flow_yield"),
        peg_ratio=r("price_to_earnings_growth"),
        gross_margin=r("gross_profit_margin"),
        operating_margin=r("operating_profit_margin"),
        net_margin=r("net_profit_margin"),
        return_on_equity=m("return_on_equity"),
        return_on_assets=m("return_on_assets"),
        return_on_invested_capital=m("return_on_invested_capital"),
        asset_turnover=r("asset_turnover"),
        inventory_turnover=r("inventory_turnover"),
        receivables_turnover=r("receivables_turnover"),
        days_sales_outstanding=m("days_of_sales_outstanding"),
        operating_cycle=m("operating_cycle"),
        current_ratio=r("current_ratio"),
        quick_ratio=r("quick_ratio"),
        cash_ratio=r("cash_ratio"),
        operating_cash_flow_ratio=r("operating_cash_flow_ratio"),
        debt_to_equity=r("debt_to_equity"),
        debt_to_assets=r("debt_to_assets"),
        interest_coverage=r("interest_coverage_ratio"),
        payout_ratio=r("dividend_payout_ratio"),
        earnings_per_share=r("net_income_per_share"),
        book_value_per_share=r("book_value_per_share"),
        free_cash_flow_per_share=r("free_cash_flow_per_share"),
        # Period-over-period growth needs separate */growth endpoints this
        # client does not call (scope); left None rather than guessed.
    )
