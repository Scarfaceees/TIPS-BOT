"""Cas vykopu u tiketu, souhrn Moje tikety a mesicni report (30.11.2026)."""

import json
from datetime import date, datetime

import pytest
from sqlalchemy import select

from tipsbot import kickoffs, monthly, ticketstats
from tipsbot.storage import Ledger, Ticket, make_session_factory
from tipsbot.web import create_app

D = date(2026, 11, 28)


@pytest.fixture
def led():
    s = make_session_factory("sqlite://")()
    led = Ledger(s)
    led.deposit(1000)
    return led


def _combo(led, legs, odds, stake=20):
    return led.add_combo_ticket(bookmaker="tipsport", odds=odds, stake=stake, legs=[
        {"match_name": n, "match_day": D, "market": "1X2", "selection": "1", "odds": o} for n, o in legs])


def test_index_matches_teams_and_neighbour_day():
    idx = kickoffs.Index()
    idx.add("Leeds - Coventry", "2026-11-28T15:00:00")
    idx.add("Carolina Hurricanes - Ottawa Senators", "2026-11-29T00:10:00")  # 01:10 cesky cas, dalsi den
    assert idx.find("Leeds - Coventry", D) == datetime(2026, 11, 28, 15)
    assert idx.find("Carolina Hurricanes - Ottawa Senators", D) == datetime(2026, 11, 29, 0, 10)
    assert idx.find("Coventry - Leeds", D) is None  # prohozene strany nejsou stejny zapas
    assert idx.find("Leeds - Coventry", date(2026, 11, 20)) is None
    assert kickoffs.hhmm(datetime(2026, 11, 28, 15)) == "16:00"


def test_fill_sets_leg_and_ticket_kickoff_from_known_matches(led, monkeypatch):
    t = _combo(led, [("Leeds - Coventry", 1.5), ("Unknown FC - Nobody", 1.4)], 2.1)
    idx = kickoffs.Index()
    idx.add("Leeds - Coventry", "2026-11-28T15:00:00")
    monkeypatch.setattr(kickoffs, "build", lambda *a, **k: idx)
    monkeypatch.setattr(kickoffs, "date", type("D", (), {"today": staticmethod(lambda: D)}))
    assert kickoffs.fill(led.s, picks=[]) == 1
    legs = led.ticket_legs(t.id)
    assert legs[0].kickoff == datetime(2026, 11, 28, 15) and legs[1].kickoff is None
    assert t.kickoff is None  # AKU ma cas, az kdyz je znamy u vsech noh


def test_ticket_summary_ok_ko_units_and_combo_errors(led):
    a = _combo(led, [("A - B", 1.5), ("C - D", 1.4)], 2.1)  # vyhra
    b = _combo(led, [("E - F", 1.5), ("G - H", 1.4)], 2.1)  # prohra o 1 zapas
    c = _combo(led, [("I - J", 1.5), ("K - L", 1.4), ("M - N", 1.3)], 2.73)  # prohra o 2 zapasy
    single = led.add_ticket(bookmaker="tipsport", odds=3.0, stake=10, match_id="x", market="1X2", selection="1",
                            match_day=D, match_name="O - P")
    test = led.add_ticket(bookmaker="tipsport", odds=5.0, stake=10, match_id="y", market="1X2", selection="1",
                          match_day=D, match_name="Q - R", test=True)
    for leg in led.ticket_legs(a.id):
        led.settle_leg(leg.id, "won")
    lb = led.ticket_legs(b.id)
    led.settle_leg(lb[0].id, "won")
    led.settle_leg(lb[1].id, "lost")
    for leg, r in zip(led.ticket_legs(c.id), ("lost", "lost", "won")):
        led.settle_leg(leg.id, r)
    led.settle_ticket(single.id, "won")
    led.settle_ticket(test.id, "won")
    tickets = list(led.s.scalars(select(Ticket)))
    legs = {t.id: led.ticket_legs(t.id) for t in tickets if led.ticket_legs(t.id)}
    st = ticketstats.summary(tickets, legs)
    assert (st["n"], st["ok"], st["ko"]) == (4, 2, 2)  # testovaci tiket se nepocita
    assert st["errors"] == {"0": 1, "1": 1, "2+": 1} and st["one_off"] == 1
    assert st["profit"] == pytest.approx(22 + 20 - 20 - 20)
    assert st["units"] == pytest.approx(1.1 + 2.0 - 1 - 1)
    assert st["avg_odds"] == pytest.approx((2.1 + 2.1 + 2.73 + 3.0) / 4)
    assert st["roi"] == pytest.approx(2 / 70)
    assert "<svg" in ticketstats.curve_svg(st["curve"])


def test_monthly_build_and_due(led, monkeypatch):
    t = _combo(led, [("A - B", 1.5), ("C - D", 1.4)], 2.1)
    for leg in led.ticket_legs(t.id):
        led.settle_leg(leg.id, "won")
    rep = monthly.build(led.s, [], "2026-11", now=datetime(2026, 11, 30, 22, 30))
    assert rep["label"] == "listopad 2026" and rep["tickets"]["n"] == 1 and rep["tickets"]["profit"] == pytest.approx(22)
    assert rep["tickets"]["by_type"][0]["key"] == "AKU 2 zápasy"
    json.dumps(rep)
    assert monthly.due_month(led, datetime(2026, 11, 30, 21, 0)) is None  # 22:00 cesky – jeste ne
    assert monthly.due_month(led, datetime(2026, 11, 30, 22, 30)) == "2026-11"  # 23:30 cesky
    assert monthly.due_month(led, datetime(2026, 12, 1, 8, 30)) == "2026-11|final"  # 9:30 cesky
    assert monthly.due_month(led, datetime(2026, 12, 15, 12)) is None
    led._set(monthly.KEY + "2026-11", json.dumps({**rep, "stage": "final"}))
    assert monthly.due_month(led, datetime(2026, 11, 30, 22, 30)) is None
    assert monthly.due_month(led, datetime(2026, 12, 1, 8, 30)) is None
    assert "2026-11" in monthly.saved(led)
    assert "<svg" in monthly.gauge_svg(0.5, 0.4) and "<svg" in monthly.bars_svg([{"day": "28.11.", "pl": 3.0}])


def test_monthly_run_saves_once(tmp_path):
    url = f"sqlite:///{tmp_path / 'm.db'}"
    f = make_session_factory(url)
    assert monthly.run(f, picks_loader=lambda led: [], now=datetime(2026, 11, 30, 22, 30))
    assert monthly.run(f, picks_loader=lambda led: [], now=datetime(2026, 11, 30, 22, 45)) == []
    with f() as s:
        assert monthly.saved(Ledger(s))["2026-11"]["stage"] == "last_day"


def test_panel_ticket_stats_monthly_tab_and_report_file(tmp_path):
    url = f"sqlite:///{tmp_path / 'w.db'}"
    app = create_app(url)
    app.testing = True
    c = app.test_client()
    c.post("/deposit", data={"amount": "1000"})
    with make_session_factory(url)() as s:
        led = Ledger(s)
        t = _combo(led, [("A - B", 1.5), ("C - D", 1.4)], 2.1)
        for leg in led.ticket_legs(t.id):
            led.settle_leg(leg.id, "won")
        s.commit()
    html = c.get("/?tab=tikety").get_data(as_text=True)
    assert "Čistý zisk" in html and "OK / KO" in html and "AKU tikety – chyby" in html and "Výkop" in html
    html = c.get("/?tab=mesic").get_data(as_text=True)
    assert "Měsíční report" in html and "Profily bota" in html
    assert c.get("/report/2026-11-analyza.html").status_code == 200
    assert c.get("/report/neexistuje.html").status_code == 404
