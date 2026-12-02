"""Zmeny po rozboru listopadu (2.12.2026): Profil 4 kurz do 4,99 a 1 schvalena sazka na zapas, Profil 2 bez
under 3,5, kombi zapas nejvys ve 3 tiketech, zaviraci kurz (CLV) u Sledovani a AKU tiketu."""

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from test_kombi import NOW, _view
from tipsbot import combo, kombi, paper, pipeline, profile2
from tipsbot.profil4 import decision
from tipsbot.profil4.config import P4
from tipsbot.storage import Ledger, TicketLeg, make_session_factory
from tipsbot.tips import Candidate, Offer


def _c(fid, ev, dec=decision.APPROVED):
    return SimpleNamespace(fixture_id=fid, ev_c=ev, decision=dec, reasons=["ok"])


def test_p4_one_approved_bet_per_match_keeps_highest_ev():
    cands = [_c(1, 0.05), _c(1, 0.12), _c(1, 0.08), _c(2, 0.04), _c(3, 0.2, decision.WATCH)]
    decision.limit_per_match(cands, P4.decision)
    assert [c.decision for c in cands] == [decision.WATCH, decision.APPROVED, decision.WATCH, decision.APPROVED,
                                           decision.WATCH]
    assert decision.PER_MATCH in cands[0].reasons[0]


def test_p4_odds_five_is_no_longer_approvable():
    assert P4.decision.max_odds < 5.0 and P4.decision.max_approved_per_match == 1


def test_p4_selection_of_real_analysis_has_at_most_one_approved_per_match():
    import test_profil4_flow as t
    from tipsbot.profil4 import hunter

    prov, _, _, _ = t.make()
    an = hunter.analyze_fixture(prov, t.FID, t.NOW, P4, simulations=2_000)
    assert len(an.selection.approved) <= 1


def test_profile2_never_recommends_under_3_5():
    from dataclasses import replace

    entries = [profile2.OddsEntry("tipsport", "1X2", (2.5, 3.2, 2.9)),
               profile2.OddsEntry("tipsport", "OU_3.5", (2.9, 1.40)),
               profile2.OddsEntry("tipsport", "OU_2.5", (1.9, 1.9))]
    picks = lambda cfg: [(x.offer.market, x.offer.selection) for x in  # noqa: E731
                         profile2.analyse("A - B", entries, (0.8, 0.7), "test", cfg=cfg).picks]
    assert ("OU_3.5", "under") in picks(replace(profile2.P2, excluded=()))  # bez pravidla by byl nejrozumnejsi
    assert picks(profile2.P2) == [("OU_2.5", "under")]


def test_kombi_records_same_match_in_at_most_three_tickets():
    led = Ledger(make_session_factory("sqlite://")())
    names = ["Arsenal - Chelsea", "Leeds - Fulham", "Spurs - Wolves", "Everton - Burnley", "Bournemouth - Brentford"]
    views = [_view(n, 1.6 + i / 100, 0.70 - i / 100) for i, n in enumerate(names)]
    legs = combo.candidate_legs(views)
    first = next(lg for lg in legs if lg.match == "Arsenal - Chelsea")
    pairs = [c for c in (combo._combo((first, lg), 10000, 0.0, combo.SETTINGS) for lg in legs if lg is not first) if c]
    assert len(pairs) == 4  # zapas je navrzeny ve 4 dvojicich
    kombi.record(led, pairs, NOW, {v.name: v.league for v in views})
    ks = [p for p in paper.load(led) if p.profile == "kombi"]
    assert sum(any(x["name"] == "Arsenal - Chelsea" for x in p.legs) for p in ks) == kombi.MAX_TICKETS_PER_MATCH


def _cand(mid, name, market, sel, p_market, ko=datetime(2026, 12, 5, 15, 0)):
    return Candidate(match_id=mid, league="ENG1", match_name=name, kickoff=ko, market=market, selection=sel,
                     p_model=p_market, p_market=p_market, offers=(Offer("pinnacle", 1 / p_market),))


def test_closing_odds_for_paper_picks_and_aku_tickets():
    led = Ledger(make_session_factory("sqlite://")())
    pk = paper.Pick(id="x1", league="ENG1", match_id="m1", name="Arsenal - Chelsea", day="2026-12-05",
                    kickoff="2026-12-05T15:00:00", market="1X2", selection="1", odds=2.2, book="pinnacle",
                    p_model=0.5, source="model", created=NOW.isoformat())
    paper.save(led, [pk])
    t = led.add_combo_ticket(bookmaker="tipsport", odds=4.4, stake=100, test=True, legs=[
        {"match_name": "Arsenal FC - Chelsea", "match_day": date(2026, 12, 5), "market": "1X2", "selection": "1",
         "odds": 2.2},
        {"match_name": "Leeds - Fulham", "match_day": date(2026, 12, 6), "market": "OU_2.5", "selection": "over",
         "odds": 2.0}])
    cands = {"m1": [_cand("m1", "Arsenal - Chelsea", "1X2", "1", 0.5)]}
    pipeline.update_closing(led, cands)
    got = paper.load(led)[0]
    assert got.meta["closing_odds"] == pytest.approx(2.0) and got.meta["clv"] == pytest.approx(0.10)
    assert t.closing_odds is None  # druha noha zatim bez zaviraciho kurzu
    cands["m2"] = [_cand("m2", "Leeds - Fulham", "OU_2.5", "over", 0.5, datetime(2026, 12, 6, 15, 0))]
    pipeline.update_closing(led, cands)
    legs = list(led.s.query(TicketLeg).filter_by(ticket_id=t.id))
    assert all(lg.closing_odds == pytest.approx(2.0) for lg in legs)
    assert t.closing_odds == pytest.approx(4.0) and t.clv_pct == pytest.approx(10.0)


def test_p4_limit_holds_across_scans():
    import test_profil4_flow as t
    from tipsbot.profil4 import hunter

    prov, store, _, _ = t.make()
    store.execute("INSERT INTO tips(fixture_id, match, market, selection, probs, odds, bookmaker, odds_source, decision, "
                  "predicted_at, model_version, config_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                  (t.FID, "x", "OU_2.5", "over", "{}", 2.0, "pinnacle", "api", decision.APPROVED, "2026-01-01T00:00:00",
                   "test", "test"))
    an = hunter.analyze_fixture(prov, t.FID, t.NOW, P4, simulations=2_000)
    rows = store.query("SELECT market, selection, decision FROM tips WHERE fixture_id=? AND market='1X2'", (t.FID,))
    assert rows and all(r["decision"] == decision.WATCH for r in rows)  # bez drivejsi sazky by byla schvalena
    assert any("už je dřív schválená" in r for c in an.selection.approved for r in c.reasons)
