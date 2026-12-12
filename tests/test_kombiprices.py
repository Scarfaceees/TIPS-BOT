"""Kurzy kancelari ke kombi noham: ulozi se k noze (prvni a posledni snimek), stejna sazka ve vsech tiketech."""

from datetime import datetime, timedelta

from tipsbot import kombi, kombiprices, paper
from tipsbot.storage import Ledger, make_session_factory

NOW = datetime(2026, 12, 13, 9, 0)
FIX = [{"fixture": {"id": 7}, "teams": {"home": {"name": "Atletico Madrid"}, "away": {"name": "Valencia"}}},
       {"fixture": {"id": 8}, "teams": {"home": {"name": "Lazio"}, "away": {"name": "AS Roma"}}}]


def _odds(over: float, under: float) -> list[dict]:
    return [{"bookmakers": [
        {"name": "Bet365", "bets": [{"name": "Goals Over/Under", "values": [{"value": "Over 3.5", "odd": str(over)}, {"value": "Under 3.5", "odd": str(under)}]}]},
        {"name": "Betano", "bets": [{"name": "Goals Over/Under", "values": [{"value": "Under 3.5", "odd": str(under + 0.05)}]},
                                    {"name": "Double Chance", "values": [{"value": "Home/Draw", "odd": "1.20"}]}]}]}]


class FakeClient:
    def __init__(self, under=1.44):
        self.calls, self.under = [], under

    def get(self, path, **params):
        self.calls.append((path, params))
        return FIX if path == "fixtures" else _odds(2.6, self.under) if params["fixture"] == 7 else []


def _leg(name, market, sel, ko="2026-12-13T13:00:00", league="ESP1"):
    return {"name": name, "league": league, "kickoff": ko, "day": ko[:10], "market": market, "selection": sel,
            "label": f"{market} {sel}", "odds": 1.49, "book": "cíl", "p": 0.7, "target": True, "result": None, "score": ""}


def _ticket(pid, legs):
    return paper.Pick(id=pid, league="KOMBI", match_id=pid, name=" + ".join(x["name"] for x in legs), day=legs[0]["day"],
                      kickoff=legs[0]["kickoff"], market="KOMBI", selection="2 sázky", odds=2.2, book="kombinace",
                      p_model=0.5, source="model", created=NOW.isoformat(), flags=[], profile="kombi", legs=legs)


def _setup():
    led = Ledger(make_session_factory("sqlite://")())
    a = _leg("Atlético Madrid - Valencia", "OU_3.5", "under")
    paper.save(led, [_ticket("k1", [a, _leg("Lazio - AS Roma", "TTH_0.5", "over")]),
                     _ticket("k2", [dict(a), _leg("Boston Bruins - New Jersey Devils", "TTA_4.5", "under", league="NHL")])])
    return led


def test_api_value_maps_leg_markets_and_skips_unsupported():
    assert kombiprices.api_value("OU_3.5", "under") == ("Goals Over/Under", "Under 3.5")
    assert kombiprices.api_value("TTA_1.5", "over") == ("Total - Away", "Over 1.5")
    assert kombiprices.api_value("DC", "1X") == ("Double Chance", "Home/Draw")
    assert kombiprices.api_value("DNB", "away") == ("Home/Away", "Away")
    assert kombiprices.api_value("AH_+1.5", "away") is None and kombiprices.api_value("PUCKLINE_1.5", "away") is None


def test_capture_stores_book_odds_on_every_ticket_with_the_same_leg_and_skips_nhl():
    led, cl = _setup(), FakeClient()
    assert kombiprices.capture(led, NOW, cl) == 2  # Atletico (2 tikety) + Lazio; NHL ne
    legs = {(p.id, x["name"]): x for p in paper.load(led) for x in p.legs}
    for pid in ("k1", "k2"):
        x = legs[(pid, "Atlético Madrid - Valencia")]
        assert x["book_odds"] == {"Bet365": 1.44, "Betano": 1.49} and x["book_best"] == 1.49 and x["book_best_book"] == "Betano"
        assert x["book_first"] == {"at": "2026-12-13T09:00", "best": 1.49, "book": "Betano"} and x["book_fixture"] == 7
    lazio = legs[("k1", "Lazio - AS Roma")]
    assert lazio["book_at"] and "book_odds" not in lazio  # trh u kancelari neni -> jen cas pokusu
    assert "book_at" not in legs[("k2", "Boston Bruins - New Jersey Devils")]
    assert [c[0] for c in cl.calls].count("fixtures") == 1  # jeden den = jeden dotaz na zapasy
    # cilovy kurz ani vysledek se nemeni
    assert all(x["odds"] == 1.49 and x["result"] is None for x in legs.values())


def test_capture_refreshes_after_interval_and_keeps_first_snapshot():
    led = _setup()
    kombiprices.capture(led, NOW, FakeClient())
    cl = FakeClient(under=1.40)
    assert kombiprices.capture(led, NOW + timedelta(minutes=30), cl) == 0 and not cl.calls  # brzy -> bez dotazu
    assert kombiprices.capture(led, NOW + timedelta(hours=2, minutes=5), cl) == 2  # 3 h pred vykopem -> obnova
    assert ("fixtures", {"date": "2026-12-13"}) not in cl.calls  # zapas uz zname -> rovnou kurzy
    x = next(x for p in paper.load(led) for x in p.legs if x["name"].startswith("Atl"))
    assert x["book_best"] == 1.45 and x["book_first"]["best"] == 1.49
    assert kombiprices.capture(led, datetime(2026, 12, 13, 13, 1), FakeClient()) == 0  # po vykopu uz ne


def test_new_proposal_keeps_stored_book_odds():
    from test_kombi import _view
    from tipsbot import combo

    led = Ledger(make_session_factory("sqlite://")())
    t0 = datetime(2026, 11, 19, 12, 0)
    views = [_view("Arsenal - Chelsea", 1.6, 0.70), _view("Leeds - Fulham", 1.7, 0.66)]
    combos = combo.best_combos(views, 10000)
    kombi.record(led, combos, t0, {v.name: v.league for v in views})
    picks = paper.load(led)
    for p in picks:
        for x in p.legs:
            x["book_best"], x["book_at"] = 1.55, "2026-11-19T12:00"
    paper.save(led, picks)
    kombi.record(led, combos, t0 + timedelta(hours=1), {v.name: v.league for v in views})
    assert all(x["book_best"] == 1.55 for p in paper.load(led) if p.profile == "kombi" for x in p.legs)
