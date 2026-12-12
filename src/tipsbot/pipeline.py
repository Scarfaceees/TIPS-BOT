"""Sken: zive kurzy -> ferova linie -> model -> tipy. Zaroven kontroluje otevrene tipy."""

from __future__ import annotations

import logging
import zlib
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from . import analysis, calibration, referees, context, cups, czechodds, detail, devig, ingestion, modelcheck, nations, nhl_api, nhl_data, oddsapi, paper, propsodds, secondopinion, teamreport
from .config import LEAGUES, SETTINGS, Settings, Sport
from .models import football, nhl, props
from .names import match_team, nhl_abbr
from .storage import Ledger, Tip, utcnow
from .tips import Candidate, Offer, Rejection, _betting_offers, best_per_match, evaluate, recheck

log = logging.getLogger(__name__)


@dataclass
class ScanReport:
    league: str
    events: int = 0
    with_fair_line: int = 0
    with_model: int = 0
    new_tips: list[Tip] = field(default_factory=list)
    cancelled: int = 0
    refreshed: int = 0
    credits_remaining: int | None = None
    notes: list[str] = field(default_factory=list)

    def summary(self) -> str:
        credit = f" | zbyva kreditu {self.credits_remaining}" if self.credits_remaining is not None else ""
        text = (
            f"{self.league}: zapasu {self.events}, s ferovou linii {self.with_fair_line}, s modelem {self.with_model} | "
            f"novych tipu {len(self.new_tips)}, zruseno {self.cancelled}, aktualizovano {self.refreshed}{credit}"
        )
        return text + "".join(f"\n  - {n}" for n in self.notes)


_ANCHOR_LINES = {"OU_4.5", "OU_5.5", "OU_6.5", "OU_7.5"}  # NHL
_FOOTBALL_ANCHOR_LINES = {f"OU_{x:g}" for x in football.OU_LINES}


def calibration_path(league: str, settings: Settings = SETTINGS):
    return settings.data_dir / "calibration" / f"{league}.json"


def apply_calibration(probs: dict[str, float], scalers) -> dict[str, float]:
    """Kalibrace 1X2 a prepocet odvozenych trhu (dvojita sance, sazka bez remizy)."""
    p1, px, p2 = calibration.apply_1x2(scalers, probs["1X2:1"], probs["1X2:X"], probs["1X2:2"])
    out = dict(probs)
    out.update({"1X2:1": p1, "1X2:X": px, "1X2:2": p2, "DC:1X": p1 + px, "DC:X2": px + p2, "DC:12": p1 + p2,
                "DNB:home": p1 / (p1 + p2), "DNB:away": p2 / (p1 + p2)})
    return out


def _total_anchor(ev: oddsapi.Event, settings: Settings, lines: set[str] = _ANCHOR_LINES) -> tuple[str, float] | None:
    """Trzni total (nejblizsi 50 %) z ferove linie ostrych kancelari - ukotveni urovne golu modelu."""
    best: tuple[str, float] | None = None
    for market in ev.markets.values():
        if market.market not in lines:  # jen pulbodove linie, ktere model pocita (cela cisla maji vraceni)
            continue
        sharp, _ = oddsapi.sharp_and_offers(market, settings)
        try:
            p_over = devig.consensus_line(sharp).probs[0]
        except devig.DevigError:
            continue
        if best is None or abs(p_over - 0.5) < abs(best[1] - 0.5):
            best = (f"{market.market}:over", p_over)
    return best


def _fit_cup_model(today: date, settings: Settings):
    """Spolecny model pohar (LM, EL, ECL): ligova data domacich lig + vsechny stazene pohary."""
    domestic = {}
    for lg in cups.DOMESTIC:
        try:
            domestic[lg] = ingestion.load_football(lg)
        except FileNotFoundError:
            continue
    if not domestic:
        raise FileNotFoundError("chybi ligova data domacich lig; spust tipsbot fetch-football")
    frames = []
    for cup in cups.CUP_API_FOOTBALL_IDS:
        try:
            frames.append(ingestion.load_football(cup))
        except FileNotFoundError:
            continue
    if not frames:
        raise FileNotFoundError("chybi data pohar; spust tipsbot fetch-cups")
    cup_df = pd.concat(frames, ignore_index=True)
    params, offsets = football.fit_joint(domestic, cup_df, today, settings.football, cup_name_map=match_team)
    all_df = pd.concat([cup_df, *domestic.values()], ignore_index=True)
    return params, all_df, offsets


class ModelProvider:
    """Modelove pravdepodobnosti pro udalost. Bez dat vraci None (pouzije se jen trh)."""

    def __init__(self, league: str, today: date, settings: Settings = SETTINGS, goalie_overrides: dict[str, str] | None = None):
        self.league = league
        self.settings = settings
        self.note: str | None = None
        self.params = None
        self.ratings = None
        self.unmatched: set[str] = set()
        self.league_offsets: dict[str, float] = {}
        self.scales: dict[str, tuple[float, float]] = {}  # match_id -> nasobky golu z kontextu (fotbal)
        self.df = None
        self.scalers = None
        self.second = None  # druhy pohled (penaltyblog), jen ligy a reprezentace
        self.goal_base: dict[str, float] | None = None  # prumery ligy, ke kterym se stahuji golove trhy
        self.props: dict[str, props.CountModel] = {}  # rohy a karty (jen ligy, kde jsou data)
        self.referees: dict[str, str | None] = {}  # match_id -> nasazeny rozhodci
        try:
            if LEAGUES[league].sport is Sport.NHL:
                try:
                    goalies = nhl_data.team_goalies(overrides=goalie_overrides)
                except ValueError as e:
                    log.warning("brankari nejsou k dispozici: %s", e)
                    goalies = {}
                self.ratings = nhl_data.NHLRatings(nhl_data.load_nhl(min_season=today.year - 2), today, settings.nhl, goalies)
            elif league == "UNL":
                cfg = replace(settings.football, xi=settings.football.national_xi,
                              max_history_seasons=settings.football.national_history_seasons)
                self.df = nations.load_international(neutral=True)
                self.params = football.fit(self.df, today, cfg=cfg)
                self.second = secondopinion.fit(self.df, today, cfg.xi, cfg.max_history_seasons)
            elif league in cups.CUP_API_FOOTBALL_IDS:
                self.params, self.df, self.league_offsets = _fit_cup_model(today, settings)
            else:
                df = self.df = ingestion.load_football(league)
                self.scalers = calibration.load_scalers(calibration_path(league, settings))
                start = date(ingestion.current_season_start_year(today), 7, 1)
                self.params = football.fit(df, today, season_start=start, cfg=settings.football)
                self.second = secondopinion.fit(df, today, settings.football.xi, settings.football.max_history_seasons)
                try:
                    self.props = props.fit_all(referees.attach(df, league), today)
                except Exception as e:  # noqa: BLE001 - rohy a karty jsou doplnek, goly bezi i bez nich
                    log.warning("model rohu a karet %s: %s", league, e)
                recent = df[(df["date"] < today) & (df["date"] >= today - timedelta(days=730))]
                if len(recent) >= 200:
                    self.goal_base = nations.goal_base_rates(recent)
        except (FileNotFoundError, ValueError) as e:
            self.note = f"model neni k dispozici ({e}); pouzita jen ferova linie trhu"

    def probabilities(self, ev: oddsapi.Event) -> dict[str, float] | None:
        if self.params is not None:
            home = match_team(ev.home, self.params.teams)
            away = match_team(ev.away, self.params.teams)
            if not home or not away:
                self.unmatched.update(n for n, m in ((ev.home, home), (ev.away, away)) if not m)
                return None
            scale = self.scales.get(ev.match_id, (1.0, 1.0))
            anchor = _total_anchor(ev, self.settings, _FOOTBALL_ANCHOR_LINES)
            if anchor is not None:  # uroven golu z ferove linie trhu (viz football.anchored_probabilities)
                probs = football.anchored_probabilities(self.params, home, away, anchor, scale)
            else:  # bez linie trhu: stazeni golovych trhu k prumeru jako drive
                probs = football.market_probabilities(self.params, home, away, scale)
                if self.league == "UNL":
                    probs = nations.shrink_goal_markets(probs, self.settings.football.national_goal_shrink)
                elif self.goal_base:
                    probs = nations.shrink_goal_markets(probs, self.settings.football.league_goal_shrink, self.goal_base)
            probs = apply_calibration(probs, self.scalers) if self.scalers else probs
            if self.props:
                if ev.match_id not in self.referees:
                    self.referees[ev.match_id] = referees.upcoming(self.league, ev.home, ev.away, ev.kickoff.date())
                probs = {**probs, **props.probabilities(self.props, home, away, self.referees[ev.match_id])}
            return probs
        if self.ratings is not None:
            home, away = nhl_abbr(ev.home), nhl_abbr(ev.away)
            ctx = self.ratings.context(home, away, ev.kickoff.date()) if home and away else None
            if ctx is None:
                self.unmatched.update((ev.home, ev.away))
                return None
            seed = zlib.crc32(ev.match_id.encode())
            return nhl.market_probabilities(
                ctx, self.settings.nhl, np.random.default_rng(seed), total_anchor=_total_anchor(ev, self.settings), seed=seed
            )
        return None


    def second_opinion(self, ev: oddsapi.Event) -> dict[str, float] | None:
        """Pravdepodobnosti druheho modelu pro stejny zapas (None, kdyz neni k dispozici)."""
        if self.second is None or self.params is None:
            return None
        home, away = match_team(ev.home, self.params.teams), match_team(ev.away, self.params.teams)
        if not home or not away:
            return None
        probs = secondopinion.probabilities(self.second, home, away)
        if probs and self.league == "UNL":  # stejne stazeni golovych trhu jako u naseho modelu
            probs = nations.shrink_goal_markets(probs, self.settings.football.national_goal_shrink)
        elif probs and self.goal_base:
            probs = nations.shrink_goal_markets(probs, self.settings.football.league_goal_shrink, self.goal_base)
        return probs

    def sections(self, ev: oddsapi.Event, probs: dict[str, float] | None) -> list[dict]:
        """Podrobny rozbor zapasu z dat modelu (prazdny, kdyz model chybi)."""
        if not probs:
            return []
        try:
            if self.params is not None and self.df is not None:
                h, a = match_team(ev.home, self.params.teams), match_team(ev.away, self.params.teams)
                out = detail.football_sections(self.params, self.df, h, a, probs)
                if self.props:
                    out.append(detail.props_section(self.props, h, a, probs, self.referees.get(ev.match_id)))
                return out
            if self.ratings is not None:
                return detail.nhl_sections(self.ratings, nhl_abbr(ev.home), nhl_abbr(ev.away), ev.kickoff.date(), probs)
        except Exception as e:  # noqa: BLE001 - rozbor nesmi shodit sken
            log.warning("rozbor %s selhal: %s", ev.name, e)
        return []


def build_candidates(
    ev: oddsapi.Event,
    model: dict[str, float] | None,
    settings: Settings = SETTINGS,
) -> tuple[list[Candidate], bool]:
    """Kandidati ze vsech povolenych trhu udalosti. Vraci i priznak, zda existuje ferova linie."""
    league = LEAGUES[ev.league]
    out: list[Candidate] = []
    has_line = False
    for market in ev.markets.values():
        if market.market not in league.markets:
            continue
        sharp, offers = oddsapi.sharp_and_offers(market, settings)
        try:
            line = devig.consensus_line(sharp)
        except devig.DevigError:
            continue
        has_line = True
        for i, sel in enumerate(market.selections):
            if not offers[sel]:
                continue
            p_market = line.probs[i]
            p_model = model.get(f"{market.market}:{sel}") if model else None
            out.append(
                Candidate(
                    match_id=ev.match_id,
                    league=ev.league,
                    match_name=ev.name,
                    kickoff=ev.kickoff,
                    market=market.market,
                    selection=sel,
                    p_model=p_model if p_model is not None else p_market,
                    p_market=p_market,
                    offers=tuple(Offer(b, o) for b, o in offers[sel]),
                )
            )
    return out, has_line


def _release(ledger: Ledger) -> None:
    """Ulozi rozpracovany zapis skenu a uvolni zamek databaze pred dalsim stahovanim ze site.

    Sken souteze stahuje zraneni, pocasi, sestavy, statistiky tymu a zpravy (s opakovanim i minuty). Kdyby po celou
    dobu drzel otevrenou zapisovou transakci, panel (zapis tiketu, vysledku) i Profil 4 by po 60 s spadly na
    "database is locked" (zjisteno v ostrem provozu 22.11.2026). Ulozene casti (cache kurzu, tipy, rozbory tymu)
    jsou samostatne platne; pri chybe pozdeji se dalsi pruchod postara o zbytek."""
    ledger.s.commit()


def scan_league(
    league: str,
    ledger: Ledger,
    now: datetime | None = None,
    settings: Settings = SETTINGS,
    events: list[oddsapi.Event] | None = None,
    provider: ModelProvider | None = None,
    force: bool = False,
    cache_only: bool = False,
) -> ScanReport:
    """Jeden pruchod jednou soutezi. `events` lze predat primo (testy, vlastni zdroj kurzu)."""
    now = now or utcnow()
    report = ScanReport(league)
    live = events is None  # doplnujici informace (zraneni, pocasi, novinky) jen pri zivem stazeni
    horizon = now + timedelta(hours=settings.timing.analysis_hours)
    if events is None:
        # Setreni kreditu: soutez bez zapasu v pristich 48 h se nestahuje.
        nxt = ledger.next_kickoff(league)
        if nxt is not None and nxt > horizon and not ledger.has_open_tips(league):
            report.notes.append(f"preskoceno, dalsi zapas {nxt:%d.%m. %H:%M} UTC")
            return report
        cached = ledger.odds_cache(league)
        if cache_only and not cached:
            report.notes.append("žádné uložené kurzy, nejdřív načti kurzy")
            return report
        if cached and not force and (cache_only or (now - cached[0]).total_seconds() < settings.odds_api.cache_seconds):
            events = oddsapi.parse_events(cached[1], league, settings)
            report.credits_remaining = cached[2]
            report.notes.append(f"kurzy z cache ({int((now - cached[0]).total_seconds() / 60)} min staré, kredity se nespotřebovaly)")
        else:
            with oddsapi.recording(ledger.log_odds_api_call):  # evidence pozadavku (Phase 3.4 / B1)
                fetched = oddsapi.fetch_events(league, settings, api_key=ledger.api_key() or None)
            events, report.credits_remaining = fetched.events, fetched.credits_remaining
            ledger.set_odds_api_quota(fetched.credits_remaining, fetched.credits_used, now)
            if fetched.payload is not None:
                ledger.set_odds_cache(league, now, fetched.payload, fetched.credits_remaining)
        upcoming = [e.kickoff for e in events if e.kickoff > now]
        ledger.set_next_kickoff(league, min(upcoming) if upcoming else now + timedelta(hours=24))
    _release(ledger)
    events = [e for e in events if now < e.kickoff <= now + timedelta(hours=settings.timing.analysis_hours)]
    report.events = len(events)
    # rohy a karty z API-Football (levne dotazy, obnovuji se nezavisle na kreditech kurzoveho API)
    report.notes.extend(propsodds.attach(events, league, ledger, now, refresh=live))
    _release(ledger)  # dal se stahuji zraneni, pocasi a stadiony – databaze nesmi byt mezitim zamcena
    czech = czechodds.load(ledger, now)
    if czech:
        report.notes.extend(czechodds.apply(events, czech))
    provider = provider or ModelProvider(league, now.date(), settings, goalie_overrides=ledger.goalie_overrides())
    if provider.note:
        report.notes.append(provider.note)

    by_id = {e.match_id: e for e in events}
    # Kontext (zraneni, pocasi) se nacita pred modelem, aby ovlivnil pravdepodobnosti.
    absences, checked = _absences(league, events, ledger, now, settings) if live else ([], False)
    is_football = LEAGUES[league].sport is Sport.FOOTBALL
    cities: dict[str, str] = {}
    if live and is_football and ledger.api_football_key():
        for day in sorted({e.kickoff.date().isoformat() for e in events}):
            cities.update(context.fetch_venue_cities(league, ingestion.current_season_start_year(now.date()), day, ledger.api_football_key()))
    weather_by_match: dict[str, str] = {}
    fcfg = settings.football
    for ev in events if is_football else []:
        city = cities.get(match_team(ev.home, cities) or "") or ""
        text, w_scale = (context.fetch_weather(city, ev.kickoff, effect=fcfg.weather_goal_factor) if city else (None, 1.0))
        weather_by_match[ev.match_id] = text or ""
        if fcfg.context_adjust and hasattr(provider, "scales"):
            outs = context.team_out_counts(context.for_match(absences, ev.home, ev.away))
            h_out = outs.get(match_team(ev.home, outs) or "", 0)
            a_out = outs.get(match_team(ev.away, outs) or "", 0)
            scale = context.football_scale(h_out, a_out, w_scale, fcfg)
            if scale != (1.0, 1.0):
                provider.scales[ev.match_id] = scale
    cands_by_match: dict[str, list[Candidate]] = {}
    models_by_match: dict[str, bool] = {}
    model_by_match: dict[str, dict | None] = {}
    second_by_match: dict[str, dict | None] = {}
    sections_by_match: dict[str, list] = {}
    for ev in events:
        model = provider.probabilities(ev)
        cands, has_line = build_candidates(ev, model, settings)
        report.with_fair_line += int(has_line)
        report.with_model += int(model is not None and has_line)
        cands_by_match[ev.match_id] = cands
        models_by_match[ev.match_id] = model is not None
        model_by_match[ev.match_id] = model
        second_by_match[ev.match_id] = provider.second_opinion(ev) if model and hasattr(provider, "second_opinion") else None
        sections_by_match[ev.match_id] = provider.sections(ev, model) if hasattr(provider, "sections") else []

    modelcheck.log_predictions(ledger, league, {m: c for m, c in cands_by_match.items() if models_by_match[m]}, now)
    if is_football or league == "NHL":
        # Vsechny profily vybiraji z ceskych kurzu; zapas bez nich dostane median zahranicnich kancelari.
        # NHL: jen profily nad modelem bota (zaklad); scenare golu, simulace a rohy/karty jsou fotbalove.
        by_ev = {ev.match_id: (ev, model_by_match.get(ev.match_id), []) for ev in events}
        for e in czech:
            hit = czechodds.find_event(e, events)
            if hit is not None:
                by_ev[hit.match_id][2].append(e)
        for ev, _, entries in by_ev.values():
            have = {e.market for e in entries}
            # bez ceskych kurzu vse z medianu; s nimi jen rohy a karty, ktere rucne zadane nejsou
            entries.extend(e for e in market_entries(ev, now)
                           if not have or (e.market.startswith(paper.PROPS) and e.market not in have))
        stamps = _odds_stamps(ledger, league)
        paper.track(ledger, league, [v for v in by_ev.values() if v[2]], now, settings,
                    extra=_sim_extra(events, now) if is_football else None, stamps=stamps)
        try:  # Profil 5 – Market Value: jen stinova evidence z uz stazenych kurzu (zadny dalsi dotaz)
            from . import profil5

            profil5.scan(ledger, league, events, now, stamps)
        except Exception as e:  # noqa: BLE001 - experiment nesmi shodit sken ani ostatni profily
            log.warning("Profil 5 (shadow) selhal: %s", e)
    update_closing(ledger, cands_by_match)  # posledni sken pred vykopem = zaviraci ferova linie pro CLV
    _release(ledger)

    if events:
        try:
            attach = _attach_team_reports if is_football else _attach_nhl_reports
            attach(league, events, ledger, now, absences, checked, live, settings, sections_by_match)
        except Exception as e:  # noqa: BLE001 - analyza tymu nesmi shodit sken
            log.warning("analyza tymu selhala: %s", e)

    # 1) kontrola otevrenych tipu teto souteze
    for tip in ledger.open_tips():
        if tip.league != league:
            continue
        cand = next(
            (c for c in cands_by_match.get(tip.match_id, []) if c.market == tip.market and c.selection == tip.selection),
            None,
        )
        if tip.match_id not in by_id and now < tip.kickoff:
            continue  # zapas v tomto behu chybi; tip nechame dobehnout platnost
        if cand is None:
            r = recheck(tip, ledger, None, now=now, settings=settings)
        else:
            bet = _betting_offers(cand.offers, settings)
            if tip.bookmaker.startswith("medián") and bet:
                current = bet[0].odds
                tip.bookmaker = bet[0].bookmaker
            else:
                current = next((o.odds for o in bet if o.bookmaker == tip.bookmaker), None)
            r = recheck(tip, ledger, current, cand.p_model, cand.p_market, now=now, settings=settings)
        report.cancelled += int(r.action == "cancel")
        report.refreshed += int(r.action == "refresh")

    # 2) nove tipy
    results: list[Tip | Rejection] = []
    for cands in cands_by_match.values():
        results.extend(evaluate(c, ledger, now=now, settings=settings) for c in cands)
    stamps_now = _odds_stamps(ledger, league)
    for tip in best_per_match(results):
        if _hard_reject_tip(ledger, tip, by_id.get(tip.match_id), now, stamps_now):
            report.notes.append(f"tip {tip.match_name} {tip.market} {tip.selection} @ {tip.raw_odds:.2f} nevydán – "
                                "bezpečnostně odmítnut kontrolou kurzu (záznam v integrity_rejections)")
            continue
        ledger.add_tip(tip)
        report.new_tips.append(tip)
    _release(ledger)  # rozbor nize stahuje zpravy (i desitky sekund) – tipy uz jsou ulozene

    # 3) rozbor vsech zapasu pro zobrazeni (vsechny trhy, doporuceni)
    views = []
    for mid, cands in cands_by_match.items():
        tips_here = [t for t in ledger.open_tips() if t.match_id == mid]
        v = analysis.build_view(cands, tips_here, models_by_match.get(mid, False), now, model=model_by_match.get(mid), settings=settings,
                                second=second_by_match.get(mid))
        if v:
            ev = by_id[mid]
            v.sections = sections_by_match.get(mid, [])
            v.absence_checked = checked
            v.absences = [a.line() for a in context.for_match(absences, ev.home, ev.away)]
            v.news = [f"{t}: {h}" for t in (ev.home, ev.away) for h in context.fetch_news(t)[:2]] if live else []
            v.weather = weather_by_match.get(mid, "")
            if mid in getattr(provider, "scales", {}):
                sh, sa = provider.scales[mid]
                v.absences.append(f"Úprava modelu z kontextu: góly domácích ×{sh:.3f}, hostů ×{sa:.3f}")
            views.append(v)
    views.sort(key=lambda v: v.kickoff)
    ledger.set_analysis(league, analysis.dumps(views), now)

    # vsechny oficialni tipy teto souteze (i zrusene a vyprsele, i ty starsi nez Sledovani) do Sledovani, at se
    # vyhodnoti skutecna uspesnost; uz sledovane mirror_tips preskoci
    from sqlalchemy import select as sa_select

    league_tips = list(ledger.s.scalars(sa_select(Tip).where(Tip.league == league)))
    paper.mirror_tips(ledger, league_tips, now)
    try:  # kazdy kombi tiket, ktery Prehled navrhuje, do Sledovani (profil Kombi)
        from . import kombi

        kombi.record_current(ledger, now)
    except Exception as e:  # noqa: BLE001 - sledovani kombi nesmi shodit sken
        log.warning("sledovani kombi tiketu selhalo: %s", e)
    if live:
        try:  # skutecne kurzy kancelari ke kombi noham (jen evidence, s vlastnim omezenim dotazu)
            from . import kombiprices

            kombiprices.capture(ledger, now)
        except Exception as e:  # noqa: BLE001 - kurzy kancelari nesmi shodit sken
            log.warning("kurzy kancelari ke kombi noham selhaly: %s", e)
    try:  # ke kazdemu vyberu ve Sledovani rozbor: proc ho profil vybral + rozbor zapasu
        from . import pickinfo

        pickinfo.enrich(ledger, views, now)
    except Exception as e:  # noqa: BLE001 - rozbor nesmi shodit sken
        log.warning("rozbor vyberu ve Sledovani selhal: %s", e)

    if provider.unmatched:
        report.notes.append("tymy bez modelu (jen trh): " + ", ".join(sorted(provider.unmatched)))
    return report


def update_closing(ledger: Ledger, cands_by_match: dict[str, list[Candidate]]) -> int:
    """Zapise aktualni ferovy kurz (1 / p trhu) jako zaviraci: otevrenym tiketum (i noham AKU), vyberum Sledovani
    a nohám kombi tiketu. Zapasy po vykopu uz ve skenu nejsou, takze posledni zapis pred vykopem zustane zaviraci
    linii. CLV = vsazeny kurz / zaviraci - 1 (u Sledovani jako podil v meta["clv"], u tiketu v procentech).
    Od 2.12.2026 i Sledovani a AKU tikety – driv mely CLV jen jednoduche tikety, ktere se skoro nepouzivaji."""
    from sqlalchemy import select

    from .kickoffs import _sides
    from .storage import COMBO, TICKET_OPEN, Ticket, TicketLeg

    def fair(cands, market, selection) -> float | None:
        c = next((c for c in cands if c.market == market and c.selection == selection), None)
        return 1.0 / c.p_market if c is not None and c.p_market > 0 else None

    def by_name(name: str, day) -> list[Candidate]:
        sides = _sides(name)
        if sides is None:
            return []
        for cands in cands_by_match.values():
            c0 = cands[0] if cands else None
            if c0 is None or abs((c0.kickoff.date() - day).days) > 1:
                continue
            cs = _sides(c0.match_name)
            if cs and match_team(sides[0], [cs[0]]) and match_team(sides[1], [cs[1]]):
                return cands
        return []

    n = 0
    for t in ledger.s.scalars(select(Ticket).where(Ticket.status == TICKET_OPEN)):
        if t.market != COMBO:
            f = fair(cands_by_match.get(t.match_id, []), t.market, t.selection)
            if f:
                ledger.set_closing(t, f)
                n += 1
            continue
        legs = list(ledger.s.scalars(select(TicketLeg).where(TicketLeg.ticket_id == t.id)))
        for lg in legs:
            f = fair(by_name(lg.match_name, lg.match_day), lg.market, lg.selection)
            if f:
                lg.closing_odds = f
                n += 1
        if legs and all(lg.closing_odds for lg in legs):
            ledger.set_closing(t, float(np.prod([lg.closing_odds for lg in legs])))

    picks = paper.load(ledger)
    changed = False
    for p in picks:
        if p.result is not None:
            continue
        if p.legs:  # kombi: zaviraci kurz kazde nohy, CLV tiketu az maji vsechny
            for x in p.legs:
                f = fair(by_name(x["name"], date.fromisoformat(x["day"])), x["market"], x["selection"])
                if f:
                    x["closing_odds"] = round(f, 4)
                    changed = True
            if all(x.get("closing_odds") for x in p.legs):
                close = float(np.prod([x["closing_odds"] for x in p.legs]))
                p.meta = {**(p.meta or {}), "closing_odds": round(close, 4), "clv": round(p.odds / close - 1.0, 4)}
            continue
        f = fair(cands_by_match.get(p.match_id, []), p.market, p.selection)
        if f:
            p.meta = {**(p.meta or {}), "closing_odds": round(f, 4), "clv": round(p.odds / f - 1.0, 4)}
            changed = True
            n += 1
    if changed:
        paper.save(ledger, picks)
    return n


def _attach_team_reports(league, events, ledger, now, absences, checked, live, settings, sections_by_match) -> None:
    """Analyza obou tymu kazdeho zapasu: ulozi se ke kazdemu tymu a prida se do rozboru zapasu."""
    df = nations.load_international(neutral=True) if league == "UNL" else teamreport.load_all_results()
    known = set(df["home"]) | set(df["away"])
    key = ledger.api_football_key()
    players_by_team: dict[str, list[dict]] = {}
    if live and key and league in context.API_FOOTBALL_LEAGUES:
        players_by_team = teamreport.fetch_top_players(league, ingestion.current_season_start_year(now.date()), key, known)
    as_of = now.date()
    lineups: dict[str, dict] = {}
    if live and key and league in context.API_FOOTBALL_LEAGUES:
        season = ingestion.current_season_start_year(as_of)
        for day in sorted({e.kickoff.date().isoformat() for e in events}):
            lineups.update(context.fetch_lineups(league, season, day, key))
    for ev in events:
        resolved = {"home": match_team(ev.home, known), "away": match_team(ev.away, known)}
        sections = sections_by_match.setdefault(ev.match_id, [])
        for side, name, opp_side in (("home", ev.home, "away"), ("away", ev.away, "home")):
            team = resolved[side]
            news, rumours = teamreport.collect_news(name) if live else ([], [])
            abs_team = context.for_match(absences, name, name)
            rep = teamreport.build_team_report(
                team or name, name, df if team else df.iloc[0:0], as_of, side, resolved[opp_side],
                abs_team, players_by_team.get(team or "", []), news, rumours, checked,
                lineups.get(match_team(name, set(lineups)) or ""),
            )
            ledger.save_team_report(name, rep)
            _release(ledger)
            sections.extend({"title": f"{name}: {s['title']}", "lines": s["lines"]} for s in rep["sections"])


def _attach_nhl_reports(league, events, ledger, now, absences, checked, live, settings, sections_by_match) -> None:
    """NHL: analyza obou tymu z oficialniho NHL API, stejne ulozeni a zobrazeni jako u fotbalu."""
    if not live:
        return
    season = nhl_data.current_goalie_season(now.date())
    clubs: dict[str, dict] = {}
    league_stats = nhl_api.fetch_league(season) if events else None
    for ev in events:
        abbrs = {"home": nhl_abbr(ev.home), "away": nhl_abbr(ev.away)}
        sections = sections_by_match.setdefault(ev.match_id, [])
        for side, name, opp_side in (("home", ev.home, "away"), ("away", ev.away, "home")):
            abbr = abbrs[side]
            if not abbr:
                continue
            if abbr not in clubs:
                clubs[abbr] = nhl_api.fetch_club(abbr, season)
            news, rumours = teamreport.collect_news(name + " NHL")
            rep = nhl_api.build_nhl_report(abbr, name, clubs[abbr], now.date(), side, abbrs[opp_side],
                                           context.for_match(absences, name, name), news, rumours, checked,
                                           league_stats)
            ledger.save_team_report(name, rep)
            _release(ledger)
            sections.extend({"title": f"{name}: {s['title']}", "lines": s["lines"]} for s in rep["sections"])


def _absences(league, events, ledger, now, settings) -> tuple[list, bool]:
    """Zraneni/absence: NHL z ESPN (bez klice), fotbal z API-Football (klic zdarma v Nastaveni)."""
    if LEAGUES[league].sport is Sport.NHL:
        got = context.fetch_nhl_injuries()
        return got, bool(got)
    key = ledger.api_football_key()
    if not key or not events:
        return [], False
    season = ingestion.current_season_start_year(now.date())
    out, ok = [], False
    for day in sorted({e.kickoff.date().isoformat() for e in events}):
        got = context.fetch_football_injuries(league, season, day, key)
        ok = ok or bool(got)
        out += got
    return out, ok


MARKET_BOOK = "zahraničí (medián)"
_EXCHANGES = ("betfair_ex_eu", "betfair_ex_uk", "matchbook")


def _hard_reject_tip(ledger: Ledger, tip, ev, now: datetime, stamps: dict) -> bool:
    """Faze 3.2.2: oficialni tip s podezrelym kurzem (spolecna Market Integrity) se nevyda; nabidka se zapise
    jako diagnosticky zaznam. EV, pravdepodobnost ani prahy se nemeni. Chyba kontroly tip nezastavi."""
    from . import marketcheck

    if ev is None:
        return False
    try:
        it = marketcheck.for_event(ev, tip.market, tip.selection, tip.raw_odds, tip.bookmaker, now, stamps)
        if not marketcheck.is_hard_reject(it):
            return False
        marketcheck.log_rejection(ledger.s, "tipy", tip.match_id, tip.match_name, tip.kickoff, it)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("kontrola kurzu tipu selhala: %s", e)
        return False


def _odds_stamps(ledger: Ledger, league: str) -> dict:
    """Casy posledni zmeny kurzu kancelari z ulozene odpovedi kurzoveho API (pro Market Integrity a Profil 5)."""
    from . import marketcheck

    try:
        cached = ledger.odds_cache(league)
        return marketcheck.stamps_from_payload(cached[1]) if cached else {}
    except Exception:  # noqa: BLE001 - bez casu kurzu je kontrola NEOVĚŘENO, sken pokracuje
        return {}


def _sim_extra(events, now: datetime) -> dict[str, list]:
    """Dalsi trhy pro simulaci trhu (Profil 3): median kancelari z API-Football, ktere stahuje Profil 4
    (dvojita sance, dalsi linie golu, goly tymu). Bez Profilu 4 se pouziji jen kurzy z kurzoveho API."""
    try:
        from .profil4.store import open_store
        from .profile2 import api_football_entries

        store = open_store()
        try:
            return {ev.match_id: api_football_entries(store, ev.home, ev.away, now) for ev in events if ev.kickoff > now}
        finally:
            store.close()
    except Exception as e:  # noqa: BLE001 - doplnek, sken nesmi spadnout
        log.warning("trhy z API-Football pro simulaci trhu nejsou k dispozici: %s", e)
        return {}


def market_entries(ev: oddsapi.Event, now: datetime) -> list[czechodds.Entry]:
    """Kurzy zapasu jako zaznamy pro Sledovani: median kancelari z kurzoveho API (burzy bez provize vynechany),
    kdyz pro zapas nejsou zadane ceske kurzy."""
    out = []
    for mkt in ev.markets.values():
        if paper.selections(mkt.market) != mkt.selections:
            continue
        rows = [b for k, b in mkt.books.items() if k not in _EXCHANGES and all(s in b for s in mkt.selections)]
        if len(rows) < 2:
            continue
        odds = tuple(round(float(np.median([b[s] for b in rows])), 2) for s in mkt.selections)
        out.append(czechodds.Entry(MARKET_BOOK, ev.home, ev.away, mkt.market, odds, now))
    return out


def scan_all(
    ledger: Ledger, leagues: list[str] | None = None, settings: Settings = SETTINGS, force: bool = False,
    cache_only: bool = False,
) -> list[ScanReport]:
    """`cache_only`: prepocet z naposledy stazenych kurzu (napr. po zadani ceskych kurzu), bez kreditu."""
    reports = []
    for league in leagues or list(settings.odds_api.sport_keys):
        try:
            reports.append(scan_league(league, ledger, settings=settings, force=force, cache_only=cache_only))
        except oddsapi.OddsApiError as e:
            rep = ScanReport(league)
            rep.notes.append(str(e))
            reports.append(rep)
        except Exception as e:  # noqa: BLE001 - chyba jedne souteze nesmi shodit ostatni
            log.exception("sken %s selhal", league)
            rep = ScanReport(league)
            rep.notes.append(oddsapi.redact(f"chyba skenu: {e!r}"))
            reports.append(rep)
    return reports


def refresh_data(ledger: Ledger) -> list[str]:
    """Stahne aktualni data pro modely (ligy, poharty, reprezentace, NHL). Chyba jednoho zdroje nevadi ostatnim."""
    notes = []
    steps = [
        ("ligy", lambda: f"{sum(len(ingestion.fetch_football(lg, seasons=1)) for lg in cups.DOMESTIC)} souborů"),
        ("poháry", lambda: "; ".join(cups.fetch_cups(ledger.api_football_key(), ledger.football_data_key(), seasons=1)) or "ok"),
        ("reprezentace", lambda: (nations.download_results(), "ok")[1]),
        ("NHL", lambda: (nhl_data.download_nhl(), "ok")[1]),
        ("brankáři NHL", lambda: (nhl_data.download_goalies(), "ok")[1]),
        ("rozhodčí", lambda: "; ".join(referees.fetch(ledger.api_football_key(), cups.DOMESTIC))),
    ]
    for name, fn in steps:
        try:
            notes.append(f"{name}: {fn()}")
        except Exception as e:  # noqa: BLE001
            notes.append(f"{name}: nepodařilo se ({e})")
    return notes
