"""Pocasi: chyba Open-Meteo se zaloguje se skutecnym duvodem a model dostane neutralni nasobek (2.12.2026)."""

from datetime import datetime

from tipsbot import context


class _R:
    def __init__(self, data, status=200):
        self._d, self.status_code, self.text = data, status, str(data)

    def json(self):
        return self._d


def test_weather_error_reason_is_logged(monkeypatch, caplog):
    answers = iter([_R({"results": [{"latitude": 51.5, "longitude": -0.1}]}),
                    _R({"error": True, "reason": "Too many concurrent requests"}, 429)])
    monkeypatch.setattr(context.requests, "get", lambda *a, **k: next(answers))
    assert context.fetch_weather("London", datetime(2026, 12, 3, 20), effect=0.05) == (None, 1.0)
    assert "HTTP 429: Too many concurrent requests" in caplog.text


def test_weather_unknown_city_is_explained(monkeypatch, caplog):
    monkeypatch.setattr(context.requests, "get", lambda *a, **k: _R({"generationtime_ms": 0.1}))
    assert context.fetch_weather("Rio Mayor", datetime(2026, 12, 3, 20)) is None
    assert "město nenalezeno" in caplog.text


def test_city_alias_used_for_geocoding(monkeypatch):
    asked = []

    def get(url, params=None, **k):
        asked.append(params.get("name"))
        if "geocoding" in url:
            return _R({"results": [{"latitude": 39.3, "longitude": -8.9}]})
        return _R({"hourly": {"time": ["2026-12-03T20:00"], "temperature_2m": [9], "precipitation": [0],
                              "precipitation_probability": [5], "wind_speed_10m": [10]}})

    monkeypatch.setattr(context.requests, "get", get)
    assert context.fetch_weather("Rio Mayor", datetime(2026, 12, 3, 20)).startswith("9 °C")
    assert asked[0] == "Rio Maior"
