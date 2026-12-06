"""Market, weather, and world-clock behavior without external calls."""

import unittest
from datetime import UTC, datetime
from unittest.mock import patch

import httpx

from live_data_agents import (
    DEFAULT_WEATHER_LOCATION,
    StockQuery,
    parse_stock_query,
    stock_market_agent,
    weather_agent,
    weather_location,
    world_clock_agent,
)


def market_row(symbol, timestamp, *, price=100, percent=10, current=False):
    item = {
        "symbol": symbol, "currency": "USD", "regularMarketTime": timestamp,
        "regularMarketPrice": price, "regularMarketChangePercent": percent, "regularMarketVolume": 12345,
    }
    if current:
        item.update(marketState="CLOSED", exchangeDataDelayedBy=15)
    return item


class LiveDataTests(unittest.IsolatedAsyncioTestCase):
    def provider(self, action):
        return patch("live_data_agents._client", side_effect=lambda: httpx.AsyncClient(
            transport=httpx.MockTransport(action), trust_env=False, follow_redirects=False
        ))

    def test_stock_query_extracts_tickers_percentage_direction_and_window(self):
        self.assertEqual(parse_stock_query("what stocks have been up 5% in the last 12 hours?"),
                         StockQuery((), 5.0, 12, False))
        self.assertEqual(parse_stock_query("check NVDA and AAPL"), StockQuery(("NVDA", "AAPL"), None, None, False))
        self.assertEqual(parse_stock_query("check nvda and aapl"), StockQuery(("NVDA", "AAPL"), None, None, False))
        self.assertEqual(parse_stock_query("stocks down 3.5% over 12 hrs"), StockQuery((), 3.5, 12, True))
        self.assertEqual(parse_stock_query("crypto prices").symbols, ("BTC-USD", "ETH-USD"))
        self.assertEqual(parse_stock_query("check BTC-USD and BRK-B").symbols, ("BTC-USD", "BRK-B"))
        self.assertEqual(parse_stock_query("stock email AAPL@NVDA.com doesn't look like a ticker").symbols, ())

    def test_weather_prompt_uses_default_and_explicit_location(self):
        self.assertEqual(weather_location("will it rain today?"), DEFAULT_WEATHER_LOCATION)
        self.assertEqual(weather_location("what is the weather in the Philippines?", "London, United Kingdom"),
                         DEFAULT_WEATHER_LOCATION)
        self.assertEqual(weather_location("Philippines weather this week", "Cebu, Philippines"), "Cebu, Philippines")
        self.assertEqual(weather_location("will it rain in Cebu, Philippines today?", "London"), "Cebu, Philippines")
        self.assertEqual(weather_location("forecast for London, United Kingdom tonight"), "London, United Kingdom")

    async def test_philippines_weather_returns_open_meteo_current_and_seven_days(self):
        requests = []

        def upstream(request):
            requests.append(request)
            return httpx.Response(200, json=self.forecast())

        with self.provider(upstream):
            result = await weather_agent("What's the weather in the Philippines?")
        self.assertEqual(len(requests), 1)
        url = requests[0].url
        self.assertEqual(url.host, "api.open-meteo.com")
        self.assertEqual(url.path, "/v1/forecast")
        self.assertEqual(url.params["latitude"], "14.5764")
        self.assertEqual(url.params["longitude"], "121.0851")
        self.assertEqual(url.params["forecast_days"], "7")
        self.assertIn("precipitation_probability", url.params["current"])
        self.assertIn(DEFAULT_WEATHER_LOCATION, result)
        self.assertIn("29.5°C", result)
        self.assertIn("precipitation chance 55%", result)
        self.assertIn("Asia/Manila", result)
        self.assertIn("2026-12-12", result)
        self.assertEqual(sum(line.startswith("- ") for line in result.splitlines()), 7)

    async def test_global_weather_sends_only_a_bounded_city_to_geocoding(self):
        seen = []

        def upstream(request):
            seen.append(request)
            if request.url.host == "geocoding-api.open-meteo.com":
                return httpx.Response(200, json={"results": [
                    {"name": "Malformed", "latitude": -123, "longitude": -0.1},
                    {"name": "London", "admin1": "England", "country": "United Kingdom",
                     "latitude": 51.5, "longitude": -0.1},
                ]})
            return httpx.Response(200, json=self.forecast(zone="Europe/London"))

        with self.provider(upstream):
            result = await weather_agent("Weather in London, United Kingdom today?")
            invalid = await weather_agent("Weather in 5555 Example Avenue?")
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0].url.params["name"], "London, United Kingdom")
        self.assertEqual(seen[1].url.params["latitude"], "51.5")
        self.assertIn("London, England, United Kingdom", result)
        self.assertIn("Europe/London", result)
        self.assertIn("Use a city", invalid)

    async def test_world_clock_uses_a_single_instant_and_daylight_saving(self):
        winter = datetime(2026, 12, 6, 3, 0, 1, tzinfo=UTC)
        summer = datetime(2026, 7, 1, 3, 0, 1, tzinfo=UTC)
        winter_clocks = await world_clock_agent("what time is it in America?", now=winter)
        summer_clocks = await world_clock_agent("world clock", now=summer)
        self.assertIn("Sun, 2026-12-06 11:00:01 AM PHT (UTC+08:00)", winter_clocks)
        self.assertIn("Sat, 2026-12-05 10:00:01 PM EST (UTC-05:00)", winter_clocks)
        self.assertIn("Sat, 2026-12-05 09:00:01 PM CST (UTC-06:00)", winter_clocks)
        self.assertIn("Sat, 2026-12-05 08:00:01 PM MST (UTC-07:00)", winter_clocks)
        self.assertIn("Sat, 2026-12-05 07:00:01 PM PST (UTC-08:00)", winter_clocks)
        self.assertIn("Tue, 2026-06-30 11:00:01 PM EDT (UTC-04:00)", summer_clocks)

    async def test_world_clock_converts_date_and_flags_daylight_transition_edges(self):
        now = datetime(2026, 12, 6, 2, tzinfo=UTC)
        converted = await world_clock_agent("convert 9:30 AM Manila to US Eastern on 2026-12-06", now=now)
        gap = await world_clock_agent("2:30 AM New York to Manila on 2026-03-08", now=now)
        repeated = await world_clock_agent("1:30 AM New York to Manila on 2026-11-01", now=now)
        self.assertIn("Sun, 2026-12-06 09:30:00 AM PHT", converted)
        self.assertIn("Sat, 2026-12-05 08:30:00 PM EST", converted)
        self.assertIn("does not occur", gap)
        self.assertIn("occurs twice", repeated)
        self.assertIn("01:30:00 PM PHT", repeated)
        self.assertIn("02:30:00 PM PHT", repeated)

    async def test_screener_filters_and_labels_regular_session_prices(self):
        seen = []
        session = datetime(2026, 12, 4, 21, tzinfo=UTC)
        timestamp = int(session.timestamp())

        def upstream(request):
            seen.append(request)
            rows = [
                market_row("NVDA", timestamp, price=110, percent=5, current=True),
                market_row("AAPL", timestamp, price=210, percent=4, current=True),
                market_row("DOCU", timestamp, price=50, percent=8, current=True),
            ]
            return httpx.Response(200, json={"finance": {"result": [{"quotes": rows}]}})

        with self.provider(upstream):
            result = await stock_market_agent("what stocks are up 5% today?", now=session)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].url.params["scrIds"], "day_gainers")
        self.assertIn("2026-12-04 21:00 UTC", result)
        self.assertIn("closed session", result)
        self.assertIn("15-minute feed delay", result)
        self.assertIn("volume 12,345", result)
        self.assertIn("**NVDA**", result)
        self.assertNotIn("**AAPL**", result)
        self.assertLess(result.index("**DOCU**"), result.index("**NVDA**"))

    async def test_rolling_screen_uses_5_minute_bars_without_relabeling_daily_change(self):
        now = datetime(2026, 12, 4, 21, tzinfo=UTC)
        timestamp = int(now.timestamp())

        def upstream(request):
            base = market_row("NVDA", timestamp, percent=25)
            if "screener" in request.url.path:
                return httpx.Response(200, json={"finance": {"result": [{"quotes": [base]}]}})
            return httpx.Response(200, json={"chart": {"result": [{
                "meta": base,
                "timestamp": [timestamp - 43_200 - 7_500, timestamp - 600, timestamp + 300],
                "indicators": {"quote": [{"close": [100, 105, 999], "volume": [400, 500, 900]}]},
            }]}})

        with self.provider(upstream):
            gain = await stock_market_agent("stocks up 5% in the last 12 hours", now=now)
            closed = await stock_market_agent("stocks up 5% in the last 12 hours",
                                              now=datetime(2026, 12, 6, 9, tzinfo=UTC))
        self.assertIn("last 12 h", gain)
        self.assertIn("+5.00%", gain)
        self.assertIn("volume 500", gain)
        self.assertIn("reference 2026-12-04 07:00 UTC", gain)
        self.assertNotIn("25.00%", gain)
        self.assertIn("No supported intraday comparison", closed)
        self.assertNotIn("**NVDA**", closed)

    async def test_stooq_is_a_dated_daily_fallback_for_named_us_equities(self):
        requests = []

        def upstream(request):
            requests.append(request)
            if request.url.host.endswith("finance.yahoo.com"):
                return httpx.Response(503)
            return httpx.Response(200, text="Date,Close,Volume\n2026-12-03,100,3000\n2026-12-04,105,4000\n")

        with self.provider(upstream):
            result = await stock_market_agent("check AAPL", now=datetime(2026, 12, 6, 9, tzinfo=UTC))
        self.assertEqual([item.url.host for item in requests],
                         ["query1.finance.yahoo.com", "query2.finance.yahoo.com", "stooq.com"])
        self.assertEqual(requests[-1].url.params["s"], "aapl.us")
        self.assertIn("+5.00%", result)
        self.assertIn("2026-12-04 daily close · Stooq", result)

    @staticmethod
    def forecast(zone="Asia/Manila"):
        return {
            "timezone": zone,
            "current": {"time": "2026-12-06T09:00", "temperature_2m": 29.5, "apparent_temperature": 31.3,
                        "precipitation_probability": 55, "wind_speed_10m": 13, "weather_code": 80},
            "daily": {
                "time": [f"2026-12-{day:02d}" for day in range(6, 13)],
                "temperature_2m_min": [25] * 7,
                "temperature_2m_max": [32] * 7,
                "precipitation_probability_max": [75] * 7,
                "wind_speed_10m_max": [20] * 7,
                "weather_code": [80] * 7,
            },
        }
