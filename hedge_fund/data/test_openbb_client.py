"""OpenBBClient tests — a fake `obb` object, no network and no OpenBB install required.

Pins the behaviors the module docstring promises:

1. yfinance is refused for fundamentals (it only exposes a current snapshot,
   never history — it cannot honor a point-in-time end_date).
2. get_financial_metrics drops any period whose end is not safely older than
   `filing_lag_days`, and never claims to know the real filing_date.
3. get_news re-filters results against [start_date, end_date] itself, since
   Yahoo's own feed ignores that window and always returns today's news.
4. get_insider_trades derives shares-owned-before from the real SEC fields.
5. screen/screener_fields raise NotImplementedError rather than quietly
   running on today's numbers.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace

import pytest

from hedge_fund.data.openbb_client import DEFAULT_FILING_LAG_DAYS, OpenBBClient


class _Result:
    """Stands in for OpenBB's OBBject: `.results` is all this client reads."""

    def __init__(self, results):
        self.results = results


class FakeOBB:
    """A fake `openbb.obb`: each endpoint returns a canned `_Result`, and
    records the kwargs it was called with for assertions."""

    def __init__(self):
        self.calls: dict[str, dict] = {}
        self._historical = []
        self._quote = []
        self._profile = []
        self._metrics = []
        self._ratios = []
        self._historical_eps = []
        self._insider = []
        self._news = []

        def record(name, rows):
            def fn(*args, **kwargs):
                self.calls[name] = {"args": args, "kwargs": kwargs}
                return _Result(rows)

            return fn

        equity = SimpleNamespace(
            price=SimpleNamespace(
                historical=record("price.historical", self._historical),
                quote=record("price.quote", self._quote),
            ),
            profile=record("profile", self._profile),
            fundamental=SimpleNamespace(
                metrics=record("fundamental.metrics", self._metrics),
                ratios=record("fundamental.ratios", self._ratios),
                historical_eps=record("fundamental.historical_eps", self._historical_eps),
            ),
            ownership=SimpleNamespace(insider_trading=record("ownership.insider_trading", self._insider)),
        )
        self.equity = equity
        self.news = SimpleNamespace(company=record("news.company", self._news))

    # The fakes above close over the *lists*, not their contents at
    # construction time, so mutating these in place after __init__ is what
    # a test actually sets up its canned rows with.
    def set_results(self, name: str, rows: list) -> None:
        getattr(self, f"_{name}")[:] = rows


@pytest.fixture
def obb():
    return FakeOBB()


def row(**fields):
    return SimpleNamespace(**fields)


# ---------------------------------------------------------------------------
# Constructor
# ---------------------------------------------------------------------------


def test_rejects_yfinance_for_fundamentals(obb):
    with pytest.raises(ValueError, match="yfinance"):
        OpenBBClient(obb=obb, fundamentals_provider="yfinance")


# ---------------------------------------------------------------------------
# Prices
# ---------------------------------------------------------------------------


def test_get_prices_maps_daily_bars(obb):
    obb.set_results("historical", [row(date=date(2025, 1, 2), open=1.0, high=2.0, low=0.5, close=1.5, volume=100)])
    client = OpenBBClient(obb=obb)

    prices = client.get_prices("AAPL", "2025-01-01", "2025-01-10")

    assert len(prices) == 1
    assert prices[0].time == "2025-01-02T00:00:00Z"
    assert prices[0].close == 1.5 and prices[0].volume == 100
    assert obb.calls["price.historical"]["kwargs"]["provider"] == "yfinance"
    assert "interval" not in obb.calls["price.historical"]["kwargs"]


def test_get_prices_translates_minute_interval(obb):
    obb.set_results("historical", [])
    client = OpenBBClient(obb=obb)

    client.get_prices("AAPL", "2025-01-01", "2025-01-01", interval="minute", interval_multiplier=5)

    assert obb.calls["price.historical"]["kwargs"]["interval"] == "5m"


def test_get_prices_rejects_unsupported_interval(obb):
    client = OpenBBClient(obb=obb)
    with pytest.raises(ValueError, match="week"):
        client.get_prices("AAPL", "2025-01-01", "2025-01-10", interval="week")


def test_get_snapshot_computes_day_change_from_prev_close(obb):
    obb.set_results("quote", [row(last_price=105.0, prev_close=100.0)])
    client = OpenBBClient(obb=obb)

    snap = client.get_snapshot("AAPL")

    assert snap.price == 105.0
    assert snap.day_change == 5.0
    assert snap.day_change_percent == 0.05
    assert snap.time.endswith("Z")
    datetime.fromisoformat(snap.time.replace("Z", "+00:00"))  # parses


def test_get_snapshot_none_without_a_last_price(obb):
    obb.set_results("quote", [row(last_price=None, prev_close=100.0)])
    assert OpenBBClient(obb=obb).get_snapshot("AAPL") is None


def test_get_snapshot_none_with_no_results(obb):
    obb.set_results("quote", [])
    assert OpenBBClient(obb=obb).get_snapshot("AAPL") is None


# ---------------------------------------------------------------------------
# Financial metrics: the conservative point-in-time filter
# ---------------------------------------------------------------------------


def test_financial_metrics_drops_periods_inside_the_filing_lag(obb):
    end_date = "2025-06-30"
    safe = date(2025, 1, 31)  # well past the default 95-day lag
    too_recent = date(2025, 5, 31)  # under 95 days before end_date
    obb.set_results(
        "metrics",
        [
            row(period_ending=safe, fiscal_period="quarter", currency="USD", market_cap=1e9, enterprise_value=None, return_on_equity=None, return_on_assets=None, return_on_invested_capital=None, free_cash_flow_yield=None, ev_to_ebitda=None, ev_to_sales=None, days_of_sales_outstanding=None, operating_cycle=None),
            row(period_ending=too_recent, fiscal_period="quarter", currency="USD", market_cap=2e9, enterprise_value=None, return_on_equity=None, return_on_assets=None, return_on_invested_capital=None, free_cash_flow_yield=None, ev_to_ebitda=None, ev_to_sales=None, days_of_sales_outstanding=None, operating_cycle=None),
        ],
    )
    obb.set_results("ratios", [])
    client = OpenBBClient(obb=obb)

    metrics = client.get_financial_metrics("AAPL", end_date)

    assert [m.report_period for m in metrics] == [safe.isoformat()]
    assert metrics[0].market_cap == 1e9


def test_financial_metrics_never_claims_a_real_filing_date(obb):
    safe = date(2025, 1, 1)
    obb.set_results("metrics", [row(period_ending=safe, fiscal_period="annual", currency=None, market_cap=None, enterprise_value=None, return_on_equity=None, return_on_assets=None, return_on_invested_capital=None, free_cash_flow_yield=None, ev_to_ebitda=None, ev_to_sales=None, days_of_sales_outstanding=None, operating_cycle=None)])
    obb.set_results("ratios", [])
    client = OpenBBClient(obb=obb)

    metrics = client.get_financial_metrics("AAPL", "2025-12-01")

    assert metrics[0].filing_date is None and metrics[0].filing_datetime is None


def test_financial_metrics_sends_fmp_specific_kwargs_only_for_fmp(obb):
    obb.set_results("metrics", [])
    obb.set_results("ratios", [])
    OpenBBClient(obb=obb, fundamentals_provider="fmp").get_financial_metrics("AAPL", "2025-06-30", period="quarterly")
    assert obb.calls["fundamental.metrics"]["kwargs"]["ttm"] == "exclude"
    assert obb.calls["fundamental.metrics"]["kwargs"]["period"] == "quarter"

    obb2 = FakeOBB()
    obb2.set_results("metrics", [])
    obb2.set_results("ratios", [])
    OpenBBClient(obb=obb2, fundamentals_provider="intrinio").get_financial_metrics("AAPL", "2025-06-30")
    assert "ttm" not in obb2.calls["fundamental.metrics"]["kwargs"]


def test_get_market_cap_uses_point_in_time_price_times_current_shares(obb):
    obb.set_results("historical", [row(date=date(2025, 1, 10), open=1, high=1, low=1, close=10.0, volume=1)])
    obb.set_results("profile", [row(shares_outstanding=1_000_000)])
    client = OpenBBClient(obb=obb)

    assert client.get_market_cap("AAPL", "2025-01-10") == 10_000_000.0


# ---------------------------------------------------------------------------
# News: re-filtered against the requested window
# ---------------------------------------------------------------------------


def test_get_news_drops_rows_outside_the_requested_window(obb):
    obb.set_results(
        "news",
        [
            row(title="today's news", source="Yahoo", date=datetime(2026, 12, 11, tzinfo=timezone.utc), url="https://x"),
            row(title="old news", source="Yahoo", date=datetime(2025, 5, 15, tzinfo=timezone.utc), url="https://y"),
        ],
    )
    client = OpenBBClient(obb=obb)

    news = client.get_news("AAPL", end_date="2025-06-01", start_date="2025-05-01")

    assert [n.title for n in news] == ["old news"]


# ---------------------------------------------------------------------------
# Insider trades: real SEC filing dates, derived before/after share counts
# ---------------------------------------------------------------------------


def _insider_row(**overrides):
    base = dict(
        owner_name="Jane Doe",
        filing_date=date(2026, 12, 10),
        transaction_date=date(2026, 12, 8),
        director=False,
        officer=True,
        company_name="Apple Inc.",
        owner_title="SVP",
        acquisition_or_disposition="Disposition",
        securities_owned=18006.0,
        securities_transacted=2398.0,
        transaction_price=350.37,
        security_type="Common Stock",
    )
    base.update(overrides)
    return row(**base)


def test_insider_trade_disposition_derives_shares_owned_before(obb):
    obb.set_results("insider", [_insider_row()])
    client = OpenBBClient(obb=obb)

    trade = client.get_insider_trades("AAPL", end_date="2026-12-31")[0]

    assert trade.shares_owned_after_transaction == 18006.0
    assert trade.shares_owned_before_transaction == 18006.0 + 2398.0
    assert trade.transaction_type == "disposition"
    assert trade.transaction_value == pytest.approx(2398.0 * 350.37)
    assert trade.filing_date == "2026-12-10"


def test_insider_trade_acquisition_derives_shares_owned_before(obb):
    obb.set_results("insider", [_insider_row(acquisition_or_disposition="Acquisition")])
    client = OpenBBClient(obb=obb)

    trade = client.get_insider_trades("AAPL", end_date="2026-12-31")[0]

    assert trade.shares_owned_before_transaction == 18006.0 - 2398.0
    assert trade.transaction_type == "acquisition"


def test_insider_trades_filters_by_filing_date_window(obb):
    obb.set_results(
        "insider",
        [
            _insider_row(filing_date=date(2026, 1, 1)),
            _insider_row(filing_date=date(2026, 12, 10)),
        ],
    )
    client = OpenBBClient(obb=obb)

    trades = client.get_insider_trades("AAPL", end_date="2026-06-30")

    assert [t.filing_date for t in trades] == ["2026-01-01"]


# ---------------------------------------------------------------------------
# Company facts
# ---------------------------------------------------------------------------


def test_company_facts_maps_profile_and_leaves_sec_only_fields_none(obb):
    obb.set_results(
        "profile",
        [
            row(
                name="Apple Inc.",
                sector="Technology",
                industry_category="Consumer Electronics",
                stock_exchange="NMS",
                hq_address_city="Cupertino",
                hq_state="CA",
                hq_country="United States",
            )
        ],
    )
    facts = OpenBBClient(obb=obb).get_company_facts("AAPL")

    assert facts.name == "Apple Inc." and facts.sector == "Technology"
    assert facts.location == "Cupertino, CA, United States"
    assert facts.cik is None and facts.sic_code is None


def test_company_facts_none_with_no_results(obb):
    obb.set_results("profile", [])
    assert OpenBBClient(obb=obb).get_company_facts("ZZZZ") is None


# ---------------------------------------------------------------------------
# Earnings: filing_date always unknown, so PEAD-style consumers abstain
# ---------------------------------------------------------------------------


def test_earnings_history_leaves_filing_date_none(obb):
    obb.set_results(
        "historical_eps",
        [
            row(
                date=date(2025, 3, 31),
                revenue_actual=1e9,
                revenue_estimated=9e8,
                eps_actual=1.5,
                eps_estimated=1.4,
            )
        ],
    )
    history = OpenBBClient(obb=obb).get_earnings_history("AAPL")

    assert history[0].filing_date is None
    assert history[0].quarterly.earnings_per_share == 1.5
    assert history[0].quarterly.estimated_earnings_per_share == 1.4


def test_get_earnings_returns_the_latest_history_entry(obb):
    obb.set_results("historical_eps", [row(date=date(2025, 3, 31), revenue_actual=None, revenue_estimated=None, eps_actual=1.5, eps_estimated=None)])
    earnings = OpenBBClient(obb=obb).get_earnings("AAPL")

    assert earnings.report_period == "2025-03-31"
    assert earnings.quarterly.earnings_per_share == 1.5


def test_get_earnings_none_with_no_history(obb):
    obb.set_results("historical_eps", [])
    assert OpenBBClient(obb=obb).get_earnings("AAPL") is None


# ---------------------------------------------------------------------------
# Screener: no point-in-time equivalent exists, so both raise
# ---------------------------------------------------------------------------


def test_screen_raises_not_implemented(obb):
    with pytest.raises(NotImplementedError, match="point-in-time"):
        OpenBBClient(obb=obb).screen("2026-01-01", [])


def test_screener_fields_raises_not_implemented(obb):
    with pytest.raises(NotImplementedError):
        OpenBBClient(obb=obb).screener_fields()


def test_default_filing_lag_is_conservative():
    # Longer than any 10-K/10-Q statutory deadline (90 days / 40-45 days).
    assert DEFAULT_FILING_LAG_DAYS >= 90
