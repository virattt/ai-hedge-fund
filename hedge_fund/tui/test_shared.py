"""Validation shared by the backtest date inputs."""

import pytest

from hedge_fund.tui.shared import valid_date


@pytest.mark.parametrize("value", ["20250102", "2025-W01-4", "2025-02-29"])
def test_backtest_dates_require_calendar_dates_in_sortable_form(value):
    assert valid_date(value) == "Use YYYY-MM-DD."


def test_backtest_dates_accept_a_valid_leap_day():
    assert valid_date(" 2024-02-29 ") is True
