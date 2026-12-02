"""Google News: mezipamet, rozestup a pauza po 429; druhy model u vyrazneho favorita (2.12.2026)."""

import numpy as np
import pytest

from tipsbot import context, secondopinion


class _R:
    def __init__(self, status=200, text="<rss><channel><item><title>Kane fit</title></item></channel></rss>"):
        self.status_code, self.text = status, text

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture
def news(monkeypatch):
    context._news_cache.clear()
    context._news_state.update(last=0.0, blocked_until=0.0)
    monkeypatch.setattr(context, "NEWS_GAP", 0.0)
    calls = []
    answers = []
    monkeypatch.setattr(context.requests, "get", lambda *a, **k: (calls.append(k["params"]["q"]), answers.pop(0))[1])
    yield calls, answers
    context._news_cache.clear()
    context._news_state.update(last=0.0, blocked_until=0.0)


def test_news_cached_and_paused_after_429(news, caplog):
    calls, answers = news
    answers += [_R()]
    assert context.fetch_news("Bayern") == ["Kane fit"]
    assert context.fetch_news("Bayern") == ["Kane fit"] and len(calls) == 1  # z mezipameti
    answers += [_R(429)]
    assert context.fetch_news("Leeds") == []
    assert "omezil dotazy (429)" in caplog.text
    assert context.fetch_news("Chelsea") == [] and len(calls) == 2  # behem pauzy se Google vubec nevola


def test_second_model_clips_negative_low_scores():
    from penaltyblog.models.probabilities import compute_dixon_coles_probabilities

    class DC:  # vyrazny favorit: lambda domacich ~4.5, rho -0.3 -> 1 + lambda*rho < 0
        n_teams = 2
        _params = np.array([1.2, -1.0, -1.0, 0.3, 0.3, -0.3])
        known_teams = {"Leverkusen", "Kiel"}

        def _predict(self, h, a):
            return (0, 1) if h == "Leverkusen" else (1, 0)

        def _compute_probabilities(self, *a, **k):
            raise AssertionError

        def predict(self, h, a, neutral_venue=False):
            raise ValueError("goal_matrix contains negative probabilities")

    m = np.empty(225)
    compute_dixon_coles_probabilities(1.2, -1.0, -1.0, 0.3, 0.3, -0.3, 15, m, np.empty(1), np.empty(1))
    assert (m < 0).any()  # bez opravy by knihovna zapas odmitla
    p = secondopinion.probabilities(DC(), "Leverkusen", "Kiel")
    assert p is not None and p["1X2:1"] > 0.8
    assert p["1X2:1"] + p["1X2:X"] + p["1X2:2"] == pytest.approx(1.0)
