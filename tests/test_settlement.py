"""Unit tests for binary share-count PnL, multi-market event resolution, and signal calibration."""

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from backend.core import settlement


def test_calculate_pnl_scales_dollar_stake_to_binary_contract_shares():
    win_yes = SimpleNamespace(direction="yes", size=50.0, entry_price=0.20)
    loss_yes = SimpleNamespace(direction="yes", size=50.0, entry_price=0.20)
    win_no = SimpleNamespace(direction="no", size=40.0, entry_price=0.25)
    loss_no = SimpleNamespace(direction="no", size=40.0, entry_price=0.25)

    assert settlement.calculate_pnl(win_yes, 1.0) == 200.0
    assert settlement.calculate_pnl(loss_yes, 0.0) == -50.0
    assert settlement.calculate_pnl(win_no, 0.0) == 120.0
    assert settlement.calculate_pnl(loss_no, 1.0) == -40.0


def test_fetch_polymarket_resolution_matches_target_submarket_in_multi_market_event():
    class _FakeResponse:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return [
                {
                    "slug": "highest-temperature-in-nyc-on-march-5",
                    "markets": [
                        {"id": "1001", "closed": True, "outcomePrices": '["0", "1"]'},
                        {"id": "1005", "closed": True, "outcomePrices": '["1", "0"]'},
                    ],
                }
            ]

    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, params=None):
            return _FakeResponse()

    with patch.object(settlement.httpx, "AsyncClient", _FakeAsyncClient):
        resolved, val = asyncio.run(
            settlement.fetch_polymarket_resolution(
                market_id="1005",
                event_slug="highest-temperature-in-nyc-on-march-5",
            )
        )
    assert resolved is True
    assert val == 1.0


def test_settle_pending_trades_matches_yes_no_weather_signal_direction():
    trade = SimpleNamespace(
        id=7,
        market_ticker="1005",
        platform="polymarket",
        event_slug="highest-temperature-in-nyc-on-march-5",
        market_type="weather",
        direction="yes",
        entry_price=0.25,
        size=20.0,
        settled=False,
        signal_id=42,
    )
    sig = SimpleNamespace(id=42, direction="yes", actual_outcome=None, outcome_correct=None)

    class _FakeQuery:
        def __init__(self, rows):
            self._rows = rows

        def filter(self, *args, **kwargs):
            return self

        def all(self):
            return self._rows

        def first(self):
            return self._rows[0] if self._rows else None

    class _FakeDB:
        def __init__(self):
            self.committed = False

        def query(self, model):
            if model is settlement.Trade:
                return _FakeQuery([trade])
            return _FakeQuery([sig])

        def commit(self):
            self.committed = True

        def rollback(self):
            pass

    async def _fake_weather_settlement(_t):
        return True, 1.0, settlement.calculate_pnl(_t, 1.0)

    db = _FakeDB()
    with patch.object(settlement, "check_weather_settlement", _fake_weather_settlement):
        settled = asyncio.run(settlement.settle_pending_trades(db))

    assert len(settled) == 1
    assert trade.pnl == 60.0
    assert sig.actual_outcome == "yes"
    assert sig.outcome_correct is True
