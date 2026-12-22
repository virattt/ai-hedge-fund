"""The saved-results index under research/."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

import pytest

from hedge_fund import paths
from hedge_fund.backtesting import performance_metrics, research
from hedge_fund.backtesting.fund import FundBacktestResult
from hedge_fund.tui.fixtures import make_cycle, make_session, make_signal


@pytest.fixture
def research_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "RESEARCH_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def freeze_research_clock(monkeypatch):
    """Pin research's module clock to one instant, so every stamp collides."""
    class Clock:
        @staticmethod
        def now():
            return datetime(2026, 11, 13, 12, 0, 0)

    monkeypatch.setattr(research, "datetime", Clock)


def _backtest_result(universe: list[str]) -> FundBacktestResult:
    record = make_cycle(make_signal())
    dates = ["2025-01-01", "2025-02-01"]
    nav, benchmark_nav = [100000, 110000], [100000, 101000]
    sessions = [make_session(dates[0]), make_session(dates[1], executed=record, nav=110000)]
    return FundBacktestResult(
        fund="alpha", start=dates[0], end=dates[-1], rebalance="weekly", benchmark="SPY",
        universe=universe, capital=100000, dates=dates, nav=nav, benchmark_nav=benchmark_nav,
        records=sessions, metrics=performance_metrics(100000, dates, nav, benchmark_nav, [record]))


def test_research_history_is_matched_on_the_fund_field_not_the_filename_prefix(research_dir):
    """`alpha` must not pick up `alpha-2`'s backtests: names can be prefixes."""
    receipt = {"fund": "alpha-2", "start": "2025-01-01", "end": "2025-02-01", "benchmark": "SPY",
               "metrics": {"total_return_pct": .5, "annualized_return_pct": .5, "sharpe_ratio": 2,
                           "max_drawdown_pct": .1, "benchmark_return_pct": .1, "excess_return_pct": .4, "n_cycles": 5}}
    (research_dir / "alpha-2-2025-01-01-2025-02-01-x.json").write_text(json.dumps(receipt))
    assert research.receipts("alpha") == []
    assert len(research.receipts("alpha-2")) == 1
    assert research.last_score("alpha") is None


def test_save_result_same_second_keeps_both_receipts(research_dir, freeze_research_clock):
    """Two saves inside one second must not overwrite the earlier result."""
    first = research.save_result(_backtest_result(["AAPL"]))
    second = research.save_result(_backtest_result(["MSFT"]))

    assert first != second
    assert first.exists() and second.exists()
    assert json.loads(first.read_text())["universe"] == ["AAPL"]
    assert json.loads(second.read_text())["universe"] == ["MSFT"]
    assert set(research.receipts("alpha")) == {first, second}
    assert first.name.startswith("alpha-2025-01-01-2025-02-01-20261113-120000")
    assert second.name.startswith("alpha-2025-01-01-2025-02-01-20261113-120000")


def test_save_result_concurrent_same_second_never_overwrites(research_dir, freeze_research_clock):
    """Concurrent saves in the same second each keep their own bytes."""
    with ThreadPoolExecutor(max_workers=4) as pool:
        paths = list(pool.map(
            research.save_result,
            [_backtest_result([f"T{i}"]) for i in range(4)],
        ))

    assert len(set(paths)) == 4
    assert set(research.receipts("alpha")) == set(paths)
    for i, path in enumerate(paths):
        assert json.loads(path.read_text())["universe"] == [f"T{i}"]
