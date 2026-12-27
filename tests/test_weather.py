"""Tests for weather forecast station/timezone handling."""
import unittest
from datetime import date
from unittest.mock import AsyncMock, patch

from backend.data import weather
from backend.data.weather import CITY_CONFIG, EnsembleForecast, fetch_ensemble_forecast


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _FakeAsyncClient:
    requests = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None, **kwargs):
        type(self).requests.append((url, params))
        high = params["latitude"]
        return _FakeResponse({
            "daily": {
                "temperature_2m_max": [high],
                "temperature_2m_max_member01": [high + 1.0],
                "temperature_2m_min": [high - 10.0],
            }
        })


class WeatherStationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        weather._forecast_cache.clear()
        _FakeAsyncClient.requests = []
        patcher = patch.object(weather.httpx, "AsyncClient", _FakeAsyncClient)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_settlement_stations_per_venue(self):
        expected = {
            "nyc": ("KNYC", "KLGA"),
            "chicago": ("KMDW", "KORD"),
            "miami": ("KMIA", "KMIA"),
            "los_angeles": ("KLAX", "KLAX"),
            "denver": ("KDEN", "KDEN"),
        }
        for city_key, (kalshi_station, polymarket_station) in expected.items():
            stations = CITY_CONFIG[city_key]["stations"]
            self.assertEqual(stations["kalshi"]["station"], kalshi_station)
            self.assertEqual(stations["polymarket"]["station"], polymarket_station)

    async def test_kalshi_forecast_requests_midway_on_climate_standard_day(self):
        await fetch_ensemble_forecast("chicago", date(2026, 7, 4), platform="kalshi")

        _, params = _FakeAsyncClient.requests[-1]
        self.assertEqual(params["latitude"], 41.7868)
        self.assertEqual(params["longitude"], -87.7522)
        self.assertEqual(params["timezone"], "Etc/GMT+6")

    async def test_polymarket_forecast_requests_ohare_on_local_calendar_day(self):
        await fetch_ensemble_forecast("chicago", date(2026, 7, 4), platform="polymarket")

        _, params = _FakeAsyncClient.requests[-1]
        self.assertEqual(params["latitude"], 41.9742)
        self.assertEqual(params["longitude"], -87.9073)
        self.assertEqual(params["timezone"], "America/Chicago")

    async def test_forecast_cache_is_per_venue(self):
        target = date(2026, 7, 4)
        kalshi = await fetch_ensemble_forecast("nyc", target, platform="kalshi")
        poly = await fetch_ensemble_forecast("nyc", target, platform="polymarket")
        cached_poly = await fetch_ensemble_forecast("nyc", target, platform="polymarket")

        self.assertEqual(len(_FakeAsyncClient.requests), 2)
        self.assertIsNot(kalshi, poly)
        self.assertIs(poly, cached_poly)
        self.assertAlmostEqual(kalshi.mean_high, 41.2789, places=4)
        self.assertAlmostEqual(poly.mean_high, 41.2769, places=4)

    async def test_forecast_defaults_to_kalshi_station(self):
        await fetch_ensemble_forecast("nyc", date(2026, 7, 4))

        _, params = _FakeAsyncClient.requests[-1]
        self.assertEqual(params["latitude"], 40.7789)
        self.assertEqual(params["longitude"], -73.9692)
        self.assertEqual(params["timezone"], "Etc/GMT+5")

    def test_local_day_bounds_use_standard_offset(self):
        start, end = weather._local_day_bounds_utc(date(2026, 7, 4), "Etc/GMT+6")
        self.assertEqual(start.isoformat(), "2026-07-04T06:00:00")
        self.assertEqual(end.isoformat(), "2026-07-05T06:00:00")

    async def test_signal_generation_passes_market_platform(self):
        from backend.core import weather_signals
        from backend.data.weather_markets import WeatherMarket

        target = date(2026, 7, 4)
        forecast = EnsembleForecast(
            city_key="chicago",
            city_name="Chicago",
            target_date=target,
            member_highs=[90.0] * 10,
            member_lows=[70.0] * 10,
        )
        market = WeatherMarket(
            slug="KXHIGHCHI-26JUL04-B89.5",
            market_id="KXHIGHCHI-26JUL04-B89.5",
            platform="kalshi",
            title="Will the high temperature in Chicago be above 89.5F on July 4?",
            city_key="chicago",
            city_name="Chicago",
            target_date=target,
            threshold_f=89.5,
            metric="high",
            direction="above",
            yes_price=0.5,
            no_price=0.5,
        )

        with patch.object(
            weather_signals, "fetch_ensemble_forecast", new=AsyncMock(return_value=forecast)
        ) as fetch:
            signal = await weather_signals.generate_weather_signal(market)

        fetch.assert_awaited_once_with("chicago", target, platform="kalshi")
        self.assertIsNotNone(signal)
        self.assertEqual(signal.model_probability, 0.95)


if __name__ == "__main__":
    unittest.main()
