"""Optional US equity research data. Current disclosures only, never backtest inputs."""

import os
import re
from decimal import Decimal

import requests
from pydantic import BaseModel, ConfigDict, Field, StrictBool


class TreasuryError(RuntimeError):
    """A snapshot could not be retrieved or verified."""


class TreasurySnapshot(BaseModel):
    """Latest disclosed crypto position. The update time is not a filing date."""

    model_config = ConfigDict(str_strip_whitespace=True, allow_inf_nan=False)

    coin_symbol: str = Field(min_length=1)
    coin_hold_num: Decimal = Field(ge=0)
    coin_hold_value: Decimal | None = None
    is_mining: StrictBool | None = None
    data_update_time: str | None = None
    source_link: str | None = None


def get_treasury_snapshot(ticker: str) -> TreasurySnapshot | None:
    """Fetch one US issuer's latest disclosure. Only an explicit null means no data."""
    match = re.fullmatch(r"([A-Za-z0-9]+(?:-[A-Za-z0-9]+)?)(?:\.[Uu][Ss])?", ticker.strip())
    if not match:
        raise ValueError("Expected a US ticker such as MSTR or MSTR.US")
    symbol = match[1].upper()
    key = os.getenv("SOSO_API_KEY", "").strip()
    if not key or not key.isascii() or not key.isprintable():
        raise TreasuryError("Set a valid SOSO_API_KEY for treasury snapshots")

    # Keep the key separate from the fund's authenticated Financial Datasets session.
    try:
        response = requests.get(
            f"https://openapi.sosovalue.com/openapi/v3/instruments/{symbol}.US/treasury",
            headers={"x-soso-api-key": key},
            params={"limit": 1},  # Only the snapshot is needed, not the lot history.
            timeout=10,
            allow_redirects=False,
        )
    except requests.RequestException:
        raise TreasuryError("Treasury request failed") from None

    if response.status_code != 200:
        raise TreasuryError(f"Treasury request returned HTTP {response.status_code}")

    try:
        body = response.json()
        if str(body["code"]) != "0":
            raise TreasuryError("Treasury API reported an error")
        row = body["data"]["treasury"]
        return None if row is None else TreasurySnapshot.model_validate(row)
    except (KeyError, TypeError, ValueError):
        # Do not echo the response, which can contain credentials or private data.
        raise TreasuryError("Invalid treasury response") from None
