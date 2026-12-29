"""Offline contract tests for the optional corporate treasury connector."""

from decimal import Decimal
from unittest.mock import Mock

import pytest
import requests

from hedge_fund.data.sosovalue import TreasuryError, get_treasury_snapshot


@pytest.fixture
def get(monkeypatch):
    monkeypatch.setenv("SOSO_API_KEY", "test-only")
    mock = Mock()
    mock.return_value.status_code = 200
    monkeypatch.setattr(requests, "get", mock)
    return mock


@pytest.mark.parametrize("ticker", ["mstr", "MSTR.US"])
def test_latest_disclosure(get, ticker):
    disclosure = {
        "coin_symbol": "BTC",
        "coin_hold_num": "1000000.123456789012",
        "coin_hold_value": "0",
        "is_mining": False,
        "data_update_time": "2026-01-02T12:00:00Z",
        "source_link": "https://example.org/disclosure",
    }
    data = {"treasury": disclosure, "lots": [{"coin_amount": "45"}]}
    get.return_value.json.return_value = {"code": 0, "data": data}
    snapshot = get_treasury_snapshot(ticker)
    get.assert_called_once_with(
        "https://openapi.sosovalue.com/openapi/v3/instruments/MSTR.US/treasury",
        headers={"x-soso-api-key": "test-only"},
        params={"limit": 1},
        timeout=10,
        allow_redirects=False,
    )
    assert snapshot.coin_symbol == "BTC"
    assert snapshot.coin_hold_num == Decimal(disclosure["coin_hold_num"])
    assert snapshot.coin_hold_value == 0
    assert snapshot.is_mining is False
    assert snapshot.data_update_time == disclosure["data_update_time"]
    assert snapshot.source_link == disclosure["source_link"]


def test_zero_unknown_and_undisclosed_are_distinct(get):
    row = {"coin_symbol": "BTC", "coin_hold_num": "0"}
    get.return_value.json.return_value = {"code": 0, "data": {"treasury": row}}
    snapshot = get_treasury_snapshot("MSTR")
    assert snapshot.coin_hold_num == 0
    assert snapshot.is_mining is None
    assert snapshot.coin_hold_value is None
    get.return_value.json.return_value = {"code": 0, "data": {"treasury": None}}
    assert get_treasury_snapshot("MSTR") is None


def test_invalid_inputs_do_not_make_requests(get, monkeypatch):
    for ticker in ("", "0700.HK", "../MSTR", "AAPL?other=1"):
        with pytest.raises(ValueError):
            get_treasury_snapshot(ticker)
    monkeypatch.delenv("SOSO_API_KEY")
    with pytest.raises(TreasuryError, match="SOSO_API_KEY"):
        get_treasury_snapshot("MSTR")
    get.assert_not_called()


@pytest.mark.parametrize("status", [302, 401, 404, 429, 503])
def test_http_failure_is_not_a_missing_disclosure(get, status):
    get.return_value.status_code = status
    with pytest.raises(TreasuryError, match=f"HTTP {status}"):
        get_treasury_snapshot("MSTR")


@pytest.mark.parametrize(
    "body",
    [
        {"code": 400101, "message": "test-only", "data": {"treasury": None}},
        {"code": 0, "data": {}},
        {"code": 0, "data": {"treasury": {"coin_symbol": "BTC", "coin_hold_num": "NaN"}}},
        {"code": 0, "data": {"treasury": "test-only"}},
    ],
)
def test_api_or_payload_failure_is_not_silenced(get, body):
    get.return_value.json.return_value = body
    with pytest.raises(TreasuryError) as exc:
        get_treasury_snapshot("MSTR")
    assert "test-only" not in str(exc.value)


def test_transport_and_json_errors_are_sanitized(get):
    get.return_value.json.side_effect = ValueError("test-only")
    with pytest.raises(TreasuryError, match="^Invalid treasury response$"):
        get_treasury_snapshot("MSTR")
    get.side_effect = requests.Timeout("test-only")
    with pytest.raises(TreasuryError, match="^Treasury request failed$"):
        get_treasury_snapshot("MSTR")
