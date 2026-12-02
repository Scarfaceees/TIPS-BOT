"""Doplnujici informace k zapasum: zraneni, absence, sestavy.

Zdroje (zdarma): ESPN (NHL zraneni, bez klice), API-Football (fotbal, klic zdarma, 100 pozadavku/den).
Vsechny funkce jsou tolerantni k chybam - kdyz zdroj neodpovi, vrati se prazdny seznam.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

import requests

from .names import match_team, normalize

log = logging.getLogger(__name__)

# site.api.espn.com zacal pozadavky bota odmitat (403); site.web.api.espn.com vraci stejna data
ESPN_NHL_INJURIES = "https://site.web.api.espn.com/apis/site/v2/sports/hockey/nhl/injuries"
API_FOOTBALL = "https://v3.football.api-sports.io"
API_FOOTBALL_LEAGUES = {"ENG1": 39, "ESP1": 140, "GER1": 78, "ITA1": 135, "FRA1": 61, "POR1": 94, "CZE1": 345,
                        "UCL": 2, "UEL": 3, "UECL": 848}


@dataclass(frozen=True)
class Absence:
    team: str
    player: str
    status: str  # napr. Out, Day-To-Day, Missing Fixture, Questionable
    detail: str = ""

    def line(self) -> str:
        return f"{self.team}: {self.player} – {self.status}" + (f" ({self.detail})" if self.detail else "")


def parse_espn_injuries(payload: dict) -> list[Absence]:
    out = []
    for team in payload.get("injuries", []):
        name = team.get("displayName") or team.get("team", {}).get("displayName", "")
        for inj in team.get("injuries", []):
            ath = inj.get("athlete", {})
            player = ath.get("displayName") or ath.get("fullName")
            if not player:
                continue
            pos = ath.get("position", {}).get("abbreviation") if isinstance(ath.get("position"), dict) else ""
            comment = (inj.get("shortComment") or "").strip()
            out.append(Absence(name, f"{player}{f' ({pos})' if pos else ''}", inj.get("status", "?"), comment[:140]))
    return out


def fetch_nhl_injuries(timeout: int = 20) -> list[Absence]:
    try:
        r = requests.get(ESPN_NHL_INJURIES, timeout=timeout, headers={"User-Agent": "tipsbot"})
        r.raise_for_status()
        return parse_espn_injuries(r.json())
    except Exception as e:  # noqa: BLE001
        log.warning("NHL zraneni nejsou dostupna: %s", e)
        return []


def parse_api_football_injuries(payload: dict) -> list[Absence]:
    out = []
    for item in payload.get("response", []):
        p, t = item.get("player", {}), item.get("team", {})
        if p.get("name") and t.get("name"):
            out.append(Absence(t["name"], p["name"], p.get("type") or "Absence", p.get("reason") or ""))
    return out


def fetch_football_injuries(league: str, season: int, day: str, api_key: str, timeout: int = 20) -> list[Absence]:
    """Absence na zapasy jedne ligy v jeden den (1 pozadavek)."""
    lid = API_FOOTBALL_LEAGUES.get(league)
    if not api_key or lid is None:
        return []
    try:
        r = requests.get(
            f"{API_FOOTBALL}/injuries",
            params={"league": lid, "season": season, "date": day},
            headers={"x-apisports-key": api_key},
            timeout=timeout,
        )
        r.raise_for_status()
        return parse_api_football_injuries(r.json())
    except Exception as e:  # noqa: BLE001
        log.warning("Zraneni %s nejsou dostupna: %s", league, e)
        return []


def parse_lineups(payload: dict) -> dict[str, dict]:
    """API-Football /fixtures/lineups: tym -> {formace, trener, zakladni jedenactka}. Prazdne, dokud nejsou zverejnene."""
    out = {}
    for item in payload.get("response", []):
        name = item.get("team", {}).get("name")
        start = [f"{p['player']['name']} ({p['player'].get('pos') or '?'})" for p in item.get("startXI", []) if p.get("player")]
        if name and start:
            out[name] = {"formation": item.get("formation") or "?", "coach": (item.get("coach") or {}).get("name") or "?", "start": start}
    return out


def fetch_lineups(league: str, season: int, day: str, api_key: str, timeout: int = 20) -> dict[str, dict]:
    """Zakladni sestavy zapasu ligy v jeden den (1 pozadavek na rozpis + 1 na zapas). Sestavy chodi ~1 h pred vykopem."""
    lid = API_FOOTBALL_LEAGUES.get(league)
    if not api_key or lid is None:
        return {}
    head = {"x-apisports-key": api_key}
    out: dict[str, dict] = {}
    try:
        fx = requests.get(f"{API_FOOTBALL}/fixtures", params={"league": lid, "season": season, "date": day}, headers=head, timeout=timeout)
        for item in fx.json().get("response", []):
            if item["fixture"]["status"]["short"] in ("FT", "AET", "PEN", "CANC", "PST"):
                continue
            r = requests.get(f"{API_FOOTBALL}/fixtures/lineups", params={"fixture": item["fixture"]["id"]}, headers=head, timeout=timeout)
            out.update(parse_lineups(r.json()))
    except Exception as e:  # noqa: BLE001
        log.warning("Sestavy %s nejsou dostupne: %s", league, e)
    return out


def for_match(absences: list[Absence], home: str, away: str) -> list[Absence]:
    """Absence obou tymu (nazvy se paruji tolerantne)."""
    teams = {a.team for a in absences}
    h, a_ = match_team(home, teams), match_team(away, teams)
    return [x for x in absences if x.team in {h, a_}]


def severity(absences: list[Absence]) -> int:
    """Pocet jistych absenci (Out/Missing) - orientacni; model je zatim nezapocitava."""
    return sum(1 for a in absences if normalize(a.status) in {"out", "missing fixture", "injured reserve", "suspended"})


# --- pocasi (Open-Meteo, bez klice) a novinky (Google News RSS, bez klice) ---------------

OPEN_METEO_GEO = "https://geocoding-api.open-meteo.com/v1/search"
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
# API-Football nekdy uvadi mesto stadionu jinak, nez ho zna geokodovani Open-Meteo
CITY_ALIASES = {"Rio Mayor": "Rio Maior"}  # Casa Pia hraje v Rio Maior


def fetch_venue_cities(league: str, season: int, day: str, api_key: str, timeout: int = 20) -> dict[str, str]:
    """Domaci tym -> mesto stadionu z API-Football (1 pozadavek na ligu a den)."""
    lid = API_FOOTBALL_LEAGUES.get(league)
    if not api_key or lid is None:
        return {}
    try:
        r = requests.get(f"{API_FOOTBALL}/fixtures", params={"league": lid, "season": season, "date": day},
                         headers={"x-apisports-key": api_key}, timeout=timeout)
        r.raise_for_status()
        return {
            f["teams"]["home"]["name"]: f["fixture"]["venue"]["city"]
            for f in r.json().get("response", [])
            if f.get("fixture", {}).get("venue", {}).get("city")
        }
    except Exception as e:  # noqa: BLE001
        log.warning("Mesta stadionu nejsou dostupna: %s", e)
        return {}


def describe_weather(hourly: dict, kickoff_hour_iso: str) -> str | None:
    """Text o pocasi z odpovedi Open-Meteo pro hodinu vykopu."""
    try:
        i = hourly["time"].index(kickoff_hour_iso)
        temp, rain, prob, wind = (hourly[k][i] for k in ("temperature_2m", "precipitation", "precipitation_probability", "wind_speed_10m"))
    except (KeyError, ValueError, IndexError):
        return None
    note = "těžký déšť, může snížit počet gólů" if rain >= 2.5 else "déšť" if rain >= 0.5 else "sucho"
    return f"{temp:.0f} °C, srážky {rain:.1f} mm (pravděpodobnost {prob:.0f} %), vítr {wind:.0f} km/h – {note}"


def weather_scale(hourly: dict, kickoff_hour_iso: str, effect: float) -> float:
    """Nasobek golu: tezky dest (>= 2,5 mm) nebo silny vitr (>= 35 km/h) = 1 - effect."""
    try:
        i = hourly["time"].index(kickoff_hour_iso)
        return 1.0 - effect if hourly["precipitation"][i] >= 2.5 or hourly["wind_speed_10m"][i] >= 35 else 1.0
    except (KeyError, ValueError, IndexError, TypeError):
        return 1.0


def team_out_counts(absences: list[Absence]) -> dict[str, int]:
    out: dict[str, int] = {}
    for a in absences:
        if severity([a]):
            out[a.team] = out.get(a.team, 0) + 1
    return out


def football_scale(home_out: int, away_out: int, weather: float, cfg) -> tuple[float, float]:
    """Nasobky ocekavanych golu (domaci, hoste): vypadky hracu a pocasi, se stropem na stranu."""
    cap = cfg.absence_cap

    def side(own_out: int, opp_out: int) -> float:
        down = min(own_out * cfg.absence_attack_per_player, cap)
        up = min(opp_out * cfg.absence_defence_per_player, cap)
        return (1.0 - down) * (1.0 + up) * weather

    return side(home_out, away_out), side(away_out, home_out)


def fetch_weather(city: str, kickoff_utc, timeout: int = 20, effect: float | None = None):
    """Text o pocasi; s `effect` vrati dvojici (text, nasobek golu)."""
    try:
        g = requests.get(OPEN_METEO_GEO, params={"name": CITY_ALIASES.get(city, city), "count": 1}, timeout=timeout).json()
        if not g.get("results"):
            raise LookupError(f"město nenalezeno v geokódování ({g.get('reason') or 'bez výsledku'})")
        loc = g["results"][0]
        day = kickoff_utc.strftime("%Y-%m-%d")
        r = requests.get(OPEN_METEO, params={
            "latitude": loc["latitude"], "longitude": loc["longitude"], "timezone": "UTC",
            "hourly": "temperature_2m,precipitation,precipitation_probability,wind_speed_10m",
            "start_date": day, "end_date": day}, timeout=timeout)
        try:
            w = r.json()
        except ValueError:
            w = {}
        if "hourly" not in w:  # Open-Meteo vraci {"error": true, "reason": ...} – do logu skutecny duvod
            raise RuntimeError(f"Open-Meteo HTTP {r.status_code}: {w.get('reason') or r.text[:120]}")
        hour = kickoff_utc.strftime("%Y-%m-%dT%H:00")
        text = describe_weather(w["hourly"], hour)
        return text if effect is None else (text, weather_scale(w["hourly"], hour, effect))
    except Exception as e:  # noqa: BLE001
        log.warning("Pocasi pro %s neni dostupne: %s", city, e)
        return None if effect is None else (None, 1.0)


def parse_news_rss(xml_text: str, limit: int = 3) -> list[str]:
    import xml.etree.ElementTree as ET

    try:
        items = ET.fromstring(xml_text).findall(".//item")
    except ET.ParseError:
        return []
    return [(i.findtext("title") or "").strip() for i in items[:limit] if i.findtext("title")]


NEWS_TTL = 3 * 3600  # stejny dotaz se v ramci 3 h nestahuje znovu (sken, rozbor tymu i Profil 4 se ptaji opakovane)
NEWS_GAP = 1.5  # s mezi dotazy – Google News pri davce dotazu vraci 429
NEWS_COOLDOWN = 30 * 60  # po 429 se novinky 30 min nestahuji vubec
_news_lock = threading.Lock()
_news_cache: dict[tuple[str, str], tuple[float, list[str]]] = {}
_news_state = {"last": 0.0, "blocked_until": 0.0}


def fetch_news(team: str, extra: str = "injury lineup", timeout: int = 20) -> list[str]:
    """Nejnovejsi titulky o tymu (zraneni, sestava). Jen k orientaci - model je nezapocitava."""
    key = (team, extra)
    with _news_lock:  # zamek i kvuli rozestupu dotazu (automat a Profil 4 bezi ve vlaknech)
        now = time.monotonic()
        hit = _news_cache.get(key)
        if hit and now - hit[0] < NEWS_TTL:
            return hit[1]
        if now < _news_state["blocked_until"]:
            return hit[1] if hit else []
        time.sleep(max(0.0, _news_state["last"] + NEWS_GAP - now))
        try:
            r = requests.get("https://news.google.com/rss/search", params={"q": f"{team} {extra} when:2d", "hl": "en"},
                             timeout=timeout)
            _news_state["last"] = time.monotonic()
            if r.status_code == 429:
                _news_state["blocked_until"] = _news_state["last"] + NEWS_COOLDOWN
                log.warning("Google News omezil dotazy (429) – novinky se %d min nestahují", NEWS_COOLDOWN // 60)
                return hit[1] if hit else []
            r.raise_for_status()
            titles = parse_news_rss(r.text)
        except Exception as e:  # noqa: BLE001
            _news_state["last"] = time.monotonic()
            log.warning("Novinky pro %s nejsou dostupne: %s", team, e)
            return hit[1] if hit else []
        _news_cache[key] = (_news_state["last"], titles)
        return titles
