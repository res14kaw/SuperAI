"""Keyless stock, weather, and world-clock tools for SuperAI."""

import asyncio
import csv
import io
import json
import math
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime, time, timedelta, timezone, tzinfo
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

DEFAULT_WEATHER_LOCATION = "Pasig, Metro Manila, Philippines"
_OPEN_METEO = "https://open-meteo.com/en/docs"
_FORECAST = "https://api.open-meteo.com/v1/forecast"
_GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
_YAHOO_DATA = ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com")
_YAHOO_GAINS = "https://finance.yahoo.com/markets/stocks/gainers/"
_YAHOO_LOSSES = "https://finance.yahoo.com/markets/stocks/losers/"
_YAHOO_DATA_DELAYS = "https://help.yahoo.com/kb/finance/article-exchanges-data-delays-sln2310.html"
_STOOQ = "https://stooq.com/q/d/l/"
_MAX_RESPONSE_BYTES = 1024 * 1024
_QUOTES_PER_REQUEST = 8
_MAX_WINDOW_CANDIDATES = 20
_BAR_SECONDS = 300
_CLOCKS = {
    "Manila": "Asia/Manila",
    "US Eastern": "America/New_York",
    "US Central": "America/Chicago",
    "US Mountain": "America/Denver",
    "US Pacific": "America/Los_Angeles",
}
_CLOCK_ALIASES = {
    "manila": "Manila", "pasig": "Manila", "philippines": "Manila", "ph": "Manila", "pht": "Manila",
    "eastern": "US Eastern", "us eastern": "US Eastern", "new york": "US Eastern", "nyc": "US Eastern",
    "et": "US Eastern",
    "central": "US Central", "us central": "US Central", "chicago": "US Central", "ct": "US Central",
    "mountain": "US Mountain", "us mountain": "US Mountain", "denver": "US Mountain", "mt": "US Mountain",
    "pacific": "US Pacific", "us pacific": "US Pacific", "los angeles": "US Pacific",
    "san francisco": "US Pacific", "pt": "US Pacific",
    "utc": "UTC", "gmt": "UTC",
}
_FIXED_ZONE_OFFSETS = {"est": -5, "edt": -4, "cst": -6, "cdt": -5, "mst": -7, "mdt": -6, "pst": -8, "pdt": -7}
_CLOCK_ZONES = "|".join(re.escape(zone) for zone in sorted(_CLOCK_ALIASES.keys() | _FIXED_ZONE_OFFSETS.keys()
                                                        | set(_CLOCKS.values()), key=len, reverse=True))
_TIME_CONVERSION = re.compile(
    rf"\b(?P<hour>\d{{1,2}})(?::(?P<minute>\d{{2}}))?\s*(?P<period>am|pm)?\s*(?:from\s+)?"
    rf"(?P<source>{_CLOCK_ZONES})\s+(?:to|in|into)\s+(?P<target>{_CLOCK_ZONES})(?:\s+time)?"
    r"(?:\s+on\s+(?P<date>\d{4}-\d{2}-\d{2}))?(?=\b)",
    re.IGNORECASE,
)
_WEATHER_LOCATION = re.compile(
    r"\b(?:weather|forecast|rain|temperature|wind)\b[^\r\n?!]*?\b(?:in|for|at|near|around)\s+([^?\r\n!,;]+(?:,[^?\r\n!,;]+){0,2})",
    re.IGNORECASE,
)
_WEATHER_TIME_SUFFIX = re.compile(
    r"\s+(?:right now|now|today|tomorrow|tonight|this (?:week|weekend|morning|afternoon|evening)|next \d+ days|please)\s*$",
    re.IGNORECASE,
)
_PHILIPPINES = frozenset({"philippines", "the philippines", "ph", "pinas"})
_PASIG = frozenset({"pasig", "pasig city", DEFAULT_WEATHER_LOCATION.casefold(), "pasig, philippines"})
_KNOWN_WEATHER_LOCATIONS = {
    **dict.fromkeys(_PASIG, (14.5764, 121.0851, DEFAULT_WEATHER_LOCATION)),
    "metro manila": (14.5995, 120.9842, "Manila, Metro Manila, Philippines"),
    "manila": (14.5995, 120.9842, "Manila, Metro Manila, Philippines"),
    "manila, philippines": (14.5995, 120.9842, "Manila, Metro Manila, Philippines"),
}
_WMO = {
    0: "Clear", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Freezing fog", 51: "Light drizzle", 53: "Drizzle", 55: "Heavy drizzle",
    56: "Freezing drizzle", 57: "Freezing drizzle", 61: "Light rain", 63: "Rain", 65: "Heavy rain",
    66: "Freezing rain", 67: "Freezing rain", 71: "Light snow", 73: "Snow", 75: "Heavy snow",
    77: "Snow grains", 80: "Light rain showers", 81: "Rain showers", 82: "Heavy rain showers",
    85: "Snow showers", 86: "Heavy snow showers", 95: "Thunderstorms", 96: "Thunderstorms and hail",
    99: "Thunderstorms and hail",
}
_TICKER = r"(?:\^[A-Z]{2,8}|[A-Z]{1,6}(?:[.-][A-Z0-9]{1,5})?|\d{3,5}\.[A-Z]{1,4})"
_TICKERS = re.compile(rf"(?<![\w@./-])(\$?)({_TICKER})(?![\w@/-]|\.[A-Za-z])")
_TICKER_FORMAT = re.compile(_TICKER)
_TICKER_STOP_WORDS = frozenset({
    "A", "ABOUT", "ALL", "AN", "AND", "ARE", "AS", "AT", "BY", "CAN", "CHECK", "CLOSE", "CRYPTO", "DAY",
    "DOWN", "FOR", "FROM", "GAIN", "GIVE", "HIGH", "HOW", "IN", "IS", "LAST", "LIVE", "LOW", "ME", "NOW",
    "OF", "ON", "OR", "PRICE", "QUOTE", "SHOW", "STOCK", "STOCKS", "THE", "TO", "TODAY", "TOP", "UP",
    "US", "USA", "USD", "VS", "WAS", "WHAT", "WHICH", "WITH",
})
_CRYPTO_SYMBOLS = {"BTC": "BTC-USD", "ETH": "ETH-USD", "SOL": "SOL-USD", "XRP": "XRP-USD"}
_PERCENT = re.compile(r"\b(\d{1,3}(?:\.\d{1,2})?)\s*(?:%|percent\b)", re.IGNORECASE)
_WINDOW = re.compile(r"\b(?:last|past|previous|over|within|in)\s+(\d{1,3})\s*(?:-| )?(?:hours?\b|hrs?\b|h\b)", re.IGNORECASE)
_LOSS = re.compile(r"\b(?:losers?|down|dropp(?:ed|ing)|declin(?:es?|ed|ing)|fall(?:en|ing))\b", re.IGNORECASE)


class DataUnavailable(Exception):
    """A provider did not return supported public data."""


@dataclass(frozen=True, slots=True)
class StockQuery:
    symbols: tuple[str, ...]
    percentage: float | None
    hours: int | None
    losers: bool


@dataclass(frozen=True, slots=True)
class MarketQuote:
    symbol: str
    currency: str
    price: float
    change: float | None
    volume: int | None
    timestamp: datetime
    delay: int | None = None
    state: str | None = None
    source: str = "Yahoo Finance"
    baseline_at: datetime | None = None


def _number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return float(value) if math.isfinite(value) else None
        except OverflowError:
            return None
    return None


def _unix_date(value: object) -> datetime | None:
    stamp = _number(value)
    if stamp is None or not 0 <= stamp < 4_102_444_800:
        return None
    return datetime.fromtimestamp(stamp, UTC)


def _quantity(value: object) -> int | None:
    number = _number(value)
    return int(number) if number is not None and number >= 0 else None


def _safe_text(value: object, *, limit: int = 100) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(character for character in value[:limit]
                   if character.isalnum() or character in " ,./:+-'()").strip()


def _display(value: object, unit: str, *, digits: int = 0) -> str:
    number = _number(value)
    return f"{number:.{digits}f}{unit}" if number is not None else "—"


def _conditions(code: object) -> str:
    number = _quantity(code)
    return _WMO.get(number, "Conditions unavailable") if number is not None else "Conditions unavailable"


async def _get(client: httpx.AsyncClient, url: str, params: dict[str, str], *, limit: int = _MAX_RESPONSE_BYTES) -> bytes:
    try:
        async with asyncio.timeout(7):
            async with client.stream("GET", url, params=params) as response:
                response.raise_for_status()
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > limit:
                        raise DataUnavailable("The provider response was too large.")
                    content.extend(chunk)
                return bytes(content)
    except (TimeoutError, httpx.HTTPError) as exc:
        raise DataUnavailable("The provider could not be reached.") from exc


async def _json(client: httpx.AsyncClient, url: str, params: dict[str, str], *, limit: int = _MAX_RESPONSE_BYTES) -> dict:
    try:
        payload = json.loads(await _get(client, url, params, limit=limit))
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise DataUnavailable("The provider did not return a data response.") from exc
    if not isinstance(payload, dict):
        raise DataUnavailable("The provider returned an unexpected data response.")
    return payload


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        trust_env=False, follow_redirects=False, timeout=httpx.Timeout(6, connect=4),
        headers={"User-Agent": "SuperAI/2.1 (personal desktop market and weather data)", "Accept": "application/json,text/csv"},
    )


def weather_location(query: str, fallback: str = DEFAULT_WEATHER_LOCATION) -> str:
    match = _WEATHER_LOCATION.search(query[:600])
    location = match[1].strip().rstrip(".") if match else ""
    location = re.sub(r"^(?:the city of|the city|the region of|the country of)\s+", "", location, flags=re.IGNORECASE)
    location = _WEATHER_TIME_SUFFIX.sub("", location)
    philippines_named = re.search(r"\b(?:philippines|pinas)\b", query[:600], re.IGNORECASE)
    if location.casefold() in _PHILIPPINES or (not location and philippines_named):
        return fallback if any(part.strip().casefold() in _PHILIPPINES for part in fallback.split(",")) else DEFAULT_WEATHER_LOCATION
    return location or fallback


async def _coordinates(client: httpx.AsyncClient, location: str) -> tuple[float, float, str]:
    known = _KNOWN_WEATHER_LOCATIONS.get(location.strip().casefold())
    if known is not None:
        return known
    text = " ".join(location.split())
    if not 2 <= len(text) <= 96 or not all(character.isalpha() or character in " ,.'-" for character in text):
        raise DataUnavailable("Use a city or region name for weather, such as Pasig or London, United Kingdom.")
    params = {"name": text, "count": "5", "language": "en", "format": "json"}
    places = (await _json(client, _GEOCODE, params, limit=32_768)).get("results")
    if not isinstance(places, list):
        raise DataUnavailable("Open-Meteo could not find that place. Use a city and country name.")
    for place in places[:5]:
        if not isinstance(place, dict):
            continue
        lat, lon = _number(place.get("latitude")), _number(place.get("longitude"))
        label = ", ".join(dict.fromkeys(filter(None, (_safe_text(place.get(field))
                                                          for field in ("name", "admin1", "country")))))
        if lat is not None and -90 <= lat <= 90 and lon is not None and -180 <= lon <= 180 and label:
            return lat, lon, label
    raise DataUnavailable("Open-Meteo could not identify valid coordinates for that place.")


async def weather_agent(query: str, *, location: str = DEFAULT_WEATHER_LOCATION) -> str:
    """Read current model conditions and exactly seven local calendar days."""
    location = weather_location(query, location)
    daily_fields = ("temperature_2m_min", "temperature_2m_max", "precipitation_probability_max",
                    "wind_speed_10m_max", "weather_code")
    try:
        async with _client() as client:
            latitude, longitude, label = await _coordinates(client, location)
            data = await _json(client, _FORECAST, {
                "latitude": str(latitude), "longitude": str(longitude), "timezone": "auto", "forecast_days": "7",
                "current": "temperature_2m,apparent_temperature,precipitation_probability,wind_speed_10m,weather_code",
                "daily": ",".join(daily_fields),
            }, limit=65_536)
        current, daily = data.get("current"), data.get("daily")
        if not isinstance(current, dict) or not isinstance(daily, dict):
            raise DataUnavailable("Open-Meteo did not return a complete local forecast.")
        dates = daily.get("time")
        if not isinstance(dates, list) or len(dates) != 7:
            raise DataUnavailable("Open-Meteo did not return the expected seven-day forecast.")
        if not all(isinstance(daily.get(field), list) and len(daily[field]) == 7 for field in daily_fields):
            raise DataUnavailable("Open-Meteo returned incomplete forecast measurements.")
    except DataUnavailable as exc:
        return f"Weather is unavailable. {exc}"

    timezone_label = _safe_text(data.get("timezone")) or "local time"
    timestamp = _safe_text(current.get("time")).replace("T", " ")
    rows = [
        f"**Weather in {label}**",
        (f"{_conditions(current.get('weather_code'))}, **{_display(current.get('temperature_2m'), '°C', digits=1)}**"
         f" · feels like {_display(current.get('apparent_temperature'), '°C', digits=1)}"
         f" · wind {_display(current.get('wind_speed_10m'), ' km/h')}"
         f" · precipitation chance {_display(current.get('precipitation_probability'), '%')}"),
        f"Model conditions at {timestamp or 'an unspecified time'} ({timezone_label}).",
        "\n**7-day forecast**",
    ]
    for position, date in enumerate(dates):
        fields = [daily[field][position] for field in daily_fields]
        low, high, chance, wind, code = fields
        label_date = _safe_text(date, limit=10)
        rows.append(f"- {label_date} · {_conditions(code)} · {_display(low, '°C')} to {_display(high, '°C')}"
                    f" · max precipitation chance {_display(chance, '%')} · max wind {_display(wind, ' km/h')}")
    rows.append(f"\nSource: [Open-Meteo]({_OPEN_METEO})")
    return "\n".join(rows)


def _clock_zone(name: str) -> tuple[str, tzinfo]:
    text = name.lower()
    if text in _FIXED_ZONE_OFFSETS:
        return text.upper(), timezone(timedelta(hours=_FIXED_ZONE_OFFSETS[text]), text.upper())
    canonical = next((zone for zone in _CLOCKS.values() if zone.lower() == text), None)
    label = _CLOCK_ALIASES.get(text, canonical or "UTC")
    return label, ZoneInfo(_CLOCKS.get(label, label))


def _clock_value(value: datetime) -> str:
    offset = value.strftime("%z")
    abbreviation = "PHT" if getattr(value.tzinfo, "key", "") == "Asia/Manila" else value.strftime("%Z")
    return f"{value:%a, %Y-%m-%d %I:%M:%S %p} {abbreviation} (UTC{offset[:3]}:{offset[3:]})"


def _convert_clock(match: re.Match[str], now: datetime) -> str:
    source_label, source_zone = _clock_zone(match["source"])
    target_label, target_zone = _clock_zone(match["target"])
    hour, minute = int(match["hour"]), int(match["minute"] or 0)
    if match["period"]:
        if not 1 <= hour <= 12:
            return "Enter a valid 12-hour time, such as 9:30 AM."
        hour = hour % 12 + (12 if match["period"].casefold() == "pm" else 0)
    try:
        date = datetime.strptime(match["date"], "%Y-%m-%d").date() if match["date"] else now.astimezone(source_zone).date()
        local = datetime.combine(date, time(hour, minute))
    except ValueError:
        return "Enter a valid time and date, such as 9:30 AM Manila to US Eastern on 2026-12-06."
    candidates = {local.replace(tzinfo=source_zone, fold=fold).astimezone(UTC) for fold in (0, 1)}
    valid = sorted(instant for instant in candidates if instant.astimezone(source_zone).replace(tzinfo=None) == local)
    if not valid:
        return "That local time does not occur because of a daylight-saving change. Choose a nearby time."
    if len(valid) == 2:
        conversions = "\n".join(f"- {_clock_value(instant.astimezone(source_zone))} → {_clock_value(instant.astimezone(target_zone))}"
                                for instant in valid)
        return f"**{source_label} → {target_label}**\nThat clock time occurs twice because daylight saving ends.\n{conversions}"
    instant = valid[0]
    return (f"**{source_label} → {target_label}**\n"
            f"{_clock_value(instant.astimezone(source_zone))} → {_clock_value(instant.astimezone(target_zone))}")


async def world_clock_agent(query: str, *, now: datetime | None = None) -> str:
    """Return exact wall-clock times from one UTC instant, or convert a supplied local time."""
    instant = now or datetime.now(UTC)
    try:
        if match := _TIME_CONVERSION.search(query[:600]):
            return _convert_clock(match, instant)
        return "**World clock**\n" + "\n".join(
            f"- **{name}** · {_clock_value(instant.astimezone(ZoneInfo(zone)))}" for name, zone in _CLOCKS.items()
        )
    except ZoneInfoNotFoundError:
        return "World clock needs the Python tzdata time zone database."


def parse_stock_query(query: str) -> StockQuery:
    query = query[:600]
    symbols = dict.fromkeys(match[2] for match in _TICKERS.finditer(query)
                            if match[1] or match[2] not in _TICKER_STOP_WORDS)
    if not symbols:
        explicit = re.fullmatch(r"(?:check|quote|look up|price for|stock price for)\s+([a-z][a-z0-9.,$^ \-]{0,95})[?!]?",
                                query.strip(), re.IGNORECASE)
        if explicit:
            words = re.split(r"\s*,\s*|\s+and\s+|\s+", explicit[1], flags=re.IGNORECASE)
            symbols.update(dict.fromkeys(symbol for item in words if (symbol := item.strip("$").upper())
                                          and _TICKER_FORMAT.fullmatch(symbol) and symbol not in _TICKER_STOP_WORDS))
    if not symbols and re.search(r"\b(?:crypto|bitcoin|ethereum)\b", query, re.IGNORECASE):
        symbols.update(dict.fromkeys(["BTC", "ETH"]))
    symbol_tuple = tuple(dict.fromkeys(_CRYPTO_SYMBOLS.get(symbol, symbol) for symbol in symbols))[:_QUOTES_PER_REQUEST]
    percentage = _PERCENT.search(query)
    window = _WINDOW.search(query)
    return StockQuery(symbol_tuple, float(percentage[1]) if percentage else None,
                      int(window[1]) if window else None, bool(_LOSS.search(query)))


def _read_quote(row: dict, *, delay_field: bool = False) -> MarketQuote | None:
    symbol, currency = row.get("symbol"), row.get("currency")
    price, timestamp = _number(row.get("regularMarketPrice")), _unix_date(row.get("regularMarketTime"))
    if not isinstance(symbol, str) or not _TICKER_FORMAT.fullmatch(symbol) or price is None or price <= 0 or timestamp is None:
        return None
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        currency = ""
    delay = _quantity(row.get("exchangeDataDelayedBy")) if delay_field else None
    state = row.get("marketState")
    if state not in ("REGULAR", "PRE", "PREPRE", "POST", "POSTPOST", "CLOSED"):
        state = None
    return MarketQuote(symbol, currency, price, _number(row.get("regularMarketChangePercent")),
                       _quantity(row.get("regularMarketVolume")), timestamp, delay, state)


def _chart(row: dict, symbol: str) -> tuple[MarketQuote, list[tuple[datetime, float, int | None]]]:
    meta = row.get("meta")
    if not isinstance(meta, dict) or (result := _read_quote(meta)) is None or result.symbol != symbol:
        raise DataUnavailable("Yahoo Finance did not return a matching market quote.")
    previous_close = _number(meta.get("previousClose"))
    if result.change is None and previous_close is not None and previous_close > 0:
        result = replace(result, change=(result.price / previous_close - 1) * 100)
    indicators, times = row.get("indicators"), row.get("timestamp")
    series = indicators.get("quote") if isinstance(indicators, dict) else None
    if not isinstance(times, list) or not isinstance(series, list) or not series or not isinstance(series[0], dict):
        return result, []
    closes, volumes = series[0].get("close"), series[0].get("volume")
    if not isinstance(closes, list) or not isinstance(volumes, list):
        return result, []
    bars = []
    for raw_stamp, raw_price, volume in zip(times[:1_500], closes, volumes, strict=False):
        stamp, price = _unix_date(raw_stamp), _number(raw_price)
        if stamp is not None and price is not None and price > 0:
            bars.append((stamp + timedelta(seconds=_BAR_SECONDS), price, _quantity(volume)))
    return result, sorted(bars)


async def _yahoo(client: httpx.AsyncClient, route: str, params: dict[str, str], section: str) -> dict:
    for host in _YAHOO_DATA:
        try:
            raw = await _json(client, host + route, params)
        except DataUnavailable:
            continue
        data = raw.get(section)
        results = data.get("result") if isinstance(data, dict) else None
        if isinstance(results, list) and results and isinstance(results[0], dict):
            return results[0]
    raise DataUnavailable("Yahoo Finance is unavailable for this request.")


async def _stooq_quote(client: httpx.AsyncClient, symbol: str, now: datetime) -> MarketQuote:
    if not re.fullmatch(r"[A-Z]{1,6}(?:-[A-Z])?", symbol):
        raise DataUnavailable("Stooq fallback only supports US shares.")
    try:
        start = (now - timedelta(days=12)).strftime("%Y%m%d")
        data = await _get(client, _STOOQ, {"s": f"{symbol.lower()}.us", "i": "d", "d1": start,
                                          "d2": now.strftime("%Y%m%d")}, limit=32_768)
        entries = []
        for row in csv.DictReader(io.StringIO(data.decode("utf-8-sig"))):
            if not {"Date", "Close", "Volume"} <= row.keys():
                break
            date = datetime.strptime(row["Date"], "%Y-%m-%d").replace(tzinfo=UTC)
            price = _number(float(row["Close"]))
            volume = _quantity(float(row["Volume"]))
            if price is not None and price > 0 and date <= now:
                entries.append((date, price, volume))
    except (ValueError, TypeError, csv.Error) as exc:
        raise DataUnavailable("Stooq did not return daily prices.") from exc
    if not entries:
        raise DataUnavailable("Stooq did not return daily prices.")
    entries.sort()
    date, price, volume = entries[-1]
    change = (price / entries[-2][1] - 1) * 100 if len(entries) > 1 else None
    return MarketQuote(symbol, "USD", price, change, volume, date, source="Stooq daily close")


def _window_quote(result: MarketQuote, bars: list[tuple[datetime, float, int | None]],
                  cutoff: datetime, now: datetime) -> MarketQuote | None:
    opening = next(((stamp, price) for stamp, price, _ in reversed(bars) if stamp <= cutoff), None)
    # Carry forward the last known price across a closed session, with its actual timestamp.
    if opening is None or cutoff - opening[0] > timedelta(days=4):
        return None
    results = [(stamp, price, volume) for stamp, price, volume in bars if cutoff < stamp <= now]
    if not results:
        return None
    ending, price, _ = results[-1]
    volumes = [volume for _, _, volume in results if volume is not None]
    return replace(result, price=price, timestamp=ending, change=(price / opening[1] - 1) * 100,
                   volume=sum(volumes) if volumes else None, baseline_at=opening[0])


async def _symbol_quote(client: httpx.AsyncClient, symbol: str, now: datetime, hours: int | None) -> MarketQuote | None:
    try:
        row = await _yahoo(client, "/v8/finance/chart/" + quote(symbol, safe=""), {
            "range": "5d" if hours else "1d", "interval": "5m", "includePrePost": "true" if hours else "false",
        }, "chart")
        quote_data, bars = _chart(row, symbol)
        return _window_quote(quote_data, bars, now - timedelta(hours=hours), now) if hours else quote_data
    except DataUnavailable:
        if not hours:
            try:
                return await _stooq_quote(client, symbol, now)
            except DataUnavailable:
                return None
        return None


def _quote_line(result: MarketQuote, *, hours: int | None) -> str:
    decimals = 4 if result.price < 1 else 2
    currency = f" {result.currency}" if result.currency else ""
    price = f"{result.price:,.{decimals}f}{currency}"
    change = f"{result.change:+.2f}%" if result.change is not None else "change unavailable"
    volume = f"volume {result.volume:,}" if result.volume is not None else "volume unavailable"
    when = f"{result.timestamp:%Y-%m-%d %H:%M UTC}"
    delay = f"{result.delay}-minute feed delay" if result.delay else "data may be delayed"
    if result.source.startswith("Stooq"):
        detail = f"{result.timestamp:%Y-%m-%d} daily close · Stooq"
    elif hours is not None:
        baseline = f" · reference {result.baseline_at:%Y-%m-%d %H:%M UTC}" if result.baseline_at else ""
        detail = f"last completed bar {when}{baseline} · {delay}"
    else:
        state = f" · {result.state.lower()} session" if result.state else ""
        detail = f"as of {when}{state} · {delay}"
    return f"- **{result.symbol}** · {price} · {change} · {volume} · {detail}"


async def stock_market_agent(query: str, *, now: datetime | None = None) -> str:
    """Query named instruments or Yahoo's bounded gainer/loser screen without API keys."""
    instant = now or datetime.now(UTC)
    request = parse_stock_query(query)
    if request.hours is not None and not 1 <= request.hours <= 48:
        return "The rolling stock screen supports lookbacks from 1 to 48 hours."
    screened: list[MarketQuote] = []
    async with _client() as client:
        if not request.symbols:
            try:
                response = await _yahoo(client, "/v1/finance/screener/predefined/saved",
                                        {"scrIds": "day_losers" if request.losers else "day_gainers", "count": "30"}, "finance")
            except DataUnavailable:
                return "The Yahoo Finance market screener is unavailable. Try a named ticker, such as NVDA or AAPL."
            rows = response.get("quotes")
            if not isinstance(rows, list):
                return "Yahoo Finance did not return a market screen."
            screened = [item for row in rows[:30] if isinstance(row, dict) and (item := _read_quote(row, delay_field=True))]
            if not screened:
                return "Yahoo Finance did not return a valid market screen."
        symbols = request.symbols or tuple(item.symbol for item in screened[:_MAX_WINDOW_CANDIDATES])
        if request.symbols or request.hours:
            throttle = asyncio.Semaphore(6)

            async def lookup(symbol: str) -> MarketQuote | None:
                async with throttle:
                    return await _symbol_quote(client, symbol, instant, request.hours)

            requested = await asyncio.gather(*(lookup(symbol) for symbol in symbols))
            results = [item for item in requested if item is not None]
        else:
            results = screened

    direction = -1 if request.losers else 1
    if request.percentage is not None:
        filtered = [item for item in results if item.change is not None and direction * item.change + 1e-9 >= request.percentage]
    else:
        filtered = results
    if not request.symbols:
        filtered.sort(key=lambda item: direction * item.change if item.change is not None else float("-inf"), reverse=True)

    if request.hours:
        threshold = f" · {'down' if request.losers else 'up'} {request.percentage:g}%+" if request.percentage is not None else ""
        title = f"**Stock changes over the last {request.hours} h{threshold}**"
        scope = ("Coverage: requested tickers" if request.symbols
                 else f"Coverage: {len(symbols)} candidates from Yahoo’s {'losers' if request.losers else 'gainers'} screen")
        start = instant - timedelta(hours=request.hours)
        description = (f"{scope} · {start:%Y-%m-%d %H:%M UTC} to {instant:%Y-%m-%d %H:%M UTC}. "
                       "Returns use the latest completed 5-minute bar at or before the start, and the latest in the window.")
    else:
        direction_label = "declines" if request.losers else "gains"
        threshold = f" · {direction_label} of {request.percentage:g}%+" if request.percentage is not None else ""
        title = f"**{'Stock quotes' if request.symbols else 'Latest regular-session stock ' + direction_label}{threshold}**"
        description = "Change is relative to the prior close. The latest session can be closed."
    lines = [title, description]
    if not filtered:
        if request.hours and not results:
            lines.append("No supported intraday comparison is available in that window. The market may have been closed, or boundary data are unavailable.")
        elif request.percentage is not None and results:
            lines.append("None of the available quotes meets the requested threshold.")
        else:
            lines.append("No matching quotes are available.")
    lines.extend(_quote_line(item, hours=request.hours) for item in filtered[:12])
    if request.symbols:
        available = {item.symbol for item in results}
        missing = ", ".join(symbol for symbol in symbols if symbol not in available)
        if missing:
            lines.append(f"Data unavailable for: {missing}.")
    source = _YAHOO_LOSSES if request.losers and not request.symbols else _YAHOO_GAINS
    if request.symbols:
        source = "https://finance.yahoo.com/markets/"
    attribution = f"[Yahoo Finance]({source}) · [data delays]({_YAHOO_DATA_DELAYS})"
    if any(item.source.startswith("Stooq") for item in filtered):
        attribution += " · [Stooq](https://stooq.com/)"
    lines.append(f"\nSource: {attribution}")
    return "\n".join(lines)
