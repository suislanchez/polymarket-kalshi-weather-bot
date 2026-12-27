"""Weather data fetcher using Open-Meteo Ensemble API and NWS observations."""
import httpx
import logging
from dataclasses import dataclass, field
from datetime import datetime, date, timedelta, timezone
from typing import Dict, List, Optional
import re
import statistics
import time

logger = logging.getLogger("trading_bot")

# City configurations with per-venue settlement stations and day boundaries.
# Kalshi settles on The Weather Company report for the named NWS Climate Report
# station, whose climate day is local standard time year-round (Etc/GMT offsets).
# Polymarket settles on the station's local calendar day, including DST.
CITY_CONFIG: Dict[str, dict] = {
    "nyc": {
        "name": "New York City",
        "stations": {
            "kalshi": {
                "station": "KNYC",
                "lat": 40.7789,
                "lon": -73.9692,
                "timezone": "Etc/GMT+5",
                "nws_office": "OKX",
                "nws_gridpoint": "OKX/33,37",
            },
            "polymarket": {
                "station": "KLGA",
                "lat": 40.7769,
                "lon": -73.8740,
                "timezone": "America/New_York",
            },
        },
    },
    "chicago": {
        "name": "Chicago",
        "stations": {
            "kalshi": {
                "station": "KMDW",
                "lat": 41.7868,
                "lon": -87.7522,
                "timezone": "Etc/GMT+6",
                "nws_office": "LOT",
                "nws_gridpoint": "LOT/75,72",
            },
            "polymarket": {
                "station": "KORD",
                "lat": 41.9742,
                "lon": -87.9073,
                "timezone": "America/Chicago",
            },
        },
    },
    "miami": {
        "name": "Miami",
        "stations": {
            "kalshi": {
                "station": "KMIA",
                "lat": 25.7932,
                "lon": -80.2906,
                "timezone": "Etc/GMT+5",
                "nws_office": "MFL",
                "nws_gridpoint": "MFL/75,53",
            },
            "polymarket": {
                "station": "KMIA",
                "lat": 25.7932,
                "lon": -80.2906,
                "timezone": "America/New_York",
            },
        },
    },
    "los_angeles": {
        "name": "Los Angeles",
        "stations": {
            "kalshi": {
                "station": "KLAX",
                "lat": 33.9425,
                "lon": -118.4081,
                "timezone": "Etc/GMT+8",
                "nws_office": "LOX",
                "nws_gridpoint": "LOX/154,44",
            },
            "polymarket": {
                "station": "KLAX",
                "lat": 33.9425,
                "lon": -118.4081,
                "timezone": "America/Los_Angeles",
            },
        },
    },
    "denver": {
        "name": "Denver",
        "stations": {
            "kalshi": {
                "station": "KDEN",
                "lat": 39.8561,
                "lon": -104.6737,
                "timezone": "Etc/GMT+7",
                "nws_office": "BOU",
                "nws_gridpoint": "BOU/62,60",
            },
            "polymarket": {
                "station": "KDEN",
                "lat": 39.8561,
                "lon": -104.6737,
                "timezone": "America/Denver",
            },
        },
    },
}

DEFAULT_PLATFORM = "kalshi"


def _station_config(city_key: str, platform: Optional[str] = None) -> dict:
    """Return the settlement station config for a city and venue."""
    stations = CITY_CONFIG[city_key]["stations"]
    return stations.get((platform or DEFAULT_PLATFORM).lower(), stations[DEFAULT_PLATFORM])


def _local_day_bounds_utc(target_date: date, tz_name: str) -> tuple:
    """Convert a station-local calendar day into naive UTC start/end bounds."""
    offset_match = re.match(r"^Etc/GMT([+-])(\d+)$", tz_name)
    if offset_match:
        sign, hours = offset_match.groups()
        offset = timedelta(hours=int(hours) * (-1 if sign == "+" else 1))
        start = datetime.combine(target_date, datetime.min.time()) - offset
        end = datetime.combine(target_date + timedelta(days=1), datetime.min.time()) - offset
        return start, end

    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo(tz_name)
        start = datetime.combine(target_date, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
        end = datetime.combine(target_date + timedelta(days=1), datetime.min.time(), tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
        return start, end
    except Exception:
        start = datetime.combine(target_date, datetime.min.time())
        end = datetime.combine(target_date + timedelta(days=1), datetime.min.time())
        return start, end


@dataclass
class EnsembleForecast:
    """Ensemble weather forecast with per-member data."""
    city_key: str
    city_name: str
    target_date: date
    member_highs: List[float]  # Daily max temps (F) per ensemble member
    member_lows: List[float]   # Daily min temps (F) per ensemble member
    mean_high: float = 0.0
    std_high: float = 0.0
    mean_low: float = 0.0
    std_low: float = 0.0
    num_members: int = 0
    fetched_at: datetime = field(default_factory=datetime.utcnow)

    def __post_init__(self):
        if self.member_highs:
            self.mean_high = statistics.mean(self.member_highs)
            self.std_high = statistics.stdev(self.member_highs) if len(self.member_highs) > 1 else 0.0
            self.num_members = len(self.member_highs)
        if self.member_lows:
            self.mean_low = statistics.mean(self.member_lows)
            self.std_low = statistics.stdev(self.member_lows) if len(self.member_lows) > 1 else 0.0

    def probability_high_above(self, threshold_f: float) -> float:
        """Fraction of ensemble members with daily high above threshold."""
        if not self.member_highs:
            return 0.5
        count = sum(1 for h in self.member_highs if h > threshold_f)
        return count / len(self.member_highs)

    def probability_high_below(self, threshold_f: float) -> float:
        """Fraction of ensemble members with daily high below threshold."""
        return 1.0 - self.probability_high_above(threshold_f)

    def probability_low_above(self, threshold_f: float) -> float:
        """Fraction of ensemble members with daily low above threshold."""
        if not self.member_lows:
            return 0.5
        count = sum(1 for l in self.member_lows if l > threshold_f)
        return count / len(self.member_lows)

    def probability_low_below(self, threshold_f: float) -> float:
        """Fraction of ensemble members with daily low below threshold."""
        return 1.0 - self.probability_low_above(threshold_f)

    @property
    def ensemble_agreement(self) -> float:
        """How one-sided the ensemble is (0.5 = split, 1.0 = unanimous)."""
        if not self.member_highs:
            return 0.5
        median = statistics.median(self.member_highs)
        above = sum(1 for h in self.member_highs if h > median)
        frac = above / len(self.member_highs)
        return max(frac, 1 - frac)


# Simple cache: (city_key, target_date_str) -> (timestamp, EnsembleForecast)
_forecast_cache: Dict[str, tuple] = {}
_CACHE_TTL = 900  # 15 minutes


def _celsius_to_fahrenheit(c: float) -> float:
    return c * 9.0 / 5.0 + 32.0


async def fetch_ensemble_forecast(
    city_key: str,
    target_date: Optional[date] = None,
    platform: Optional[str] = None,
) -> Optional[EnsembleForecast]:
    """
    Fetch ensemble forecast from Open-Meteo Ensemble API (free, 31-member GFS).
    Returns per-member daily max/min temperatures in Fahrenheit, aggregated over
    the settlement station's climate day for the requested venue.
    """
    if city_key not in CITY_CONFIG:
        logger.warning(f"Unknown city key: {city_key}")
        return None

    if target_date is None:
        target_date = date.today()

    venue = (platform or DEFAULT_PLATFORM).lower()
    cache_key = f"{city_key}_{venue}_{target_date.isoformat()}"
    now = time.time()
    if cache_key in _forecast_cache:
        cached_time, cached_forecast = _forecast_cache[cache_key]
        if now - cached_time < _CACHE_TTL:
            return cached_forecast

    city = CITY_CONFIG[city_key]
    station = _station_config(city_key, venue)

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            # Open-Meteo Ensemble API — GFS ensemble with 31 members
            params = {
                "latitude": station["lat"],
                "longitude": station["lon"],
                "daily": "temperature_2m_max,temperature_2m_min",
                "temperature_unit": "fahrenheit",
                "timezone": station["timezone"],
                "start_date": target_date.isoformat(),
                "end_date": target_date.isoformat(),
                "models": "gfs_seamless",
            }

            response = await client.get(
                "https://ensemble-api.open-meteo.com/v1/ensemble",
                params=params,
            )
            response.raise_for_status()
            data = response.json()

            daily = data.get("daily", {})

            # Open-Meteo returns each ensemble member as a separate key:
            #   temperature_2m_max (control), temperature_2m_max_member01, ..., _member30
            # Collect all member values for highs and lows
            member_highs = []
            member_lows = []

            for key, values in daily.items():
                if not isinstance(values, list) or not values:
                    continue
                val = values[0]
                if val is None:
                    continue
                if "temperature_2m_max" in key:
                    member_highs.append(float(val))
                elif "temperature_2m_min" in key:
                    member_lows.append(float(val))

            if not member_highs:
                logger.warning(f"No ensemble data for {city_key} on {target_date}")
                return None

            forecast = EnsembleForecast(
                city_key=city_key,
                city_name=city["name"],
                target_date=target_date,
                member_highs=member_highs,
                member_lows=member_lows,
            )

            _forecast_cache[cache_key] = (now, forecast)
            logger.info(f"Ensemble forecast for {city['name']} on {target_date}: "
                        f"High {forecast.mean_high:.1f}F +/- {forecast.std_high:.1f}F "
                        f"({forecast.num_members} members)")

            return forecast

    except Exception as e:
        logger.warning(f"Failed to fetch ensemble forecast for {city_key}: {e}")
        return None


async def fetch_nws_observed_temperature(
    city_key: str,
    target_date: Optional[date] = None,
    platform: Optional[str] = None,
) -> Optional[Dict[str, float]]:
    """
    Fetch observed temperature from NWS API for settlement.
    Returns dict with 'high' and 'low' in Fahrenheit, or None if not available.
    """
    if city_key not in CITY_CONFIG:
        return None

    if target_date is None:
        target_date = date.today()

    station_config = _station_config(city_key, platform)

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            # NWS observations endpoint
            station = station_config["station"]
            url = f"https://api.weather.gov/stations/{station}/observations"
            headers = {"User-Agent": "(trading-bot, contact@example.com)"}

            # Get observations for the station-local target date
            start_dt, end_dt = _local_day_bounds_utc(target_date, station_config["timezone"])
            start = start_dt.isoformat() + "Z"
            end = end_dt.isoformat() + "Z"

            response = await client.get(url, params={"start": start, "end": end}, headers=headers)
            response.raise_for_status()
            data = response.json()

            features = data.get("features", [])
            if not features:
                return None

            temps = []
            for obs in features:
                props = obs.get("properties", {})
                temp_c = props.get("temperature", {}).get("value")
                if temp_c is not None:
                    temps.append(_celsius_to_fahrenheit(temp_c))

            if not temps:
                return None

            return {
                "high": max(temps),
                "low": min(temps),
            }

    except Exception as e:
        logger.warning(f"Failed to fetch NWS observations for {city_key}: {e}")
        return None
