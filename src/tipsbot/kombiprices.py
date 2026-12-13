"""Skutecne kurzy kancelari ke kombi noham (API-Football /odds: Bet365, Pinnacle, Betano, Betfair, 1xBet...).

Kombi noha ma jen cilovy (minimalni) kurz z modelu. Aby slo zpetne zjistit, jestli se cil dal u kancelare vsadit,
bot ke kazde fotbalove noze pred vykopem ulozi nabidku kancelari: prvni snimek (`book_first`) a posledni pred vykopem
(`book_odds`, `book_best`, `book_at`). Jen evidence – konstrukce tiketu, cilovy kurz ani vyhodnoceni se nemeni.

Ceske kancelare API nemaji (jejich stranky se nestahuji), NHL nohy a asijsky handicap API-Football nepokryva.
Stejna sazka ve vice tiketech dostane stejne kurzy. Obnova nejdriv po REFRESH (pred vykopem po REFRESH_LATE),
at opakovane skeny soutezi neplytvaji dotazy.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

import requests

from . import paper
from .context import API_FOOTBALL
from .names import match_team

log = logging.getLogger(__name__)
PROFILE = "kombi"
REFRESH = timedelta(hours=2)
REFRESH_LATE = timedelta(minutes=30)
LATE = timedelta(hours=3)  # posledni hodiny pred vykopem se kurz obnovuje casteji (blizko zaviraciho)
MAX_LEGS = 40  # strop noh na jeden beh (kazda noha = 1 dotaz na kurzy)
BET = {"OU": "Goals Over/Under", "TTH": "Total - Home", "TTA": "Total - Away", "ROHY": "Corners Over Under",
       "KARTY": "Cards Over/Under", "DC": "Double Chance", "DNB": "Home/Away", "BTTS": "Both Teams Score"}
_DC = {"1X": "Home/Draw", "12": "Home/Away", "X2": "Draw/Away"}


def api_value(market: str, selection: str) -> tuple[str, str] | None:
    """(nazev sazky v API-Football, hodnota vyberu) pro trh nohy; None = trh API nepokryva."""
    fam, _, line = market.partition("_")
    s = selection.lower()
    if fam in ("OU", "TTH", "TTA", "ROHY", "KARTY") and line and s in ("over", "under"):
        return BET[fam], f"{s.capitalize()} {line}"
    if fam == "DC" and selection.upper() in _DC:
        return BET[fam], _DC[selection.upper()]
    if fam == "DNB" and s in ("home", "away"):
        return BET[fam], s.capitalize()
    if fam == "BTTS" and s in ("yes", "no"):
        return BET[fam], s.capitalize()
    return None


def prices(odds_response: list[dict], bet: str, value: str) -> dict[str, float]:
    """Kurz vyberu u kazde kancelare z odpovedi /odds?fixture=."""
    out = {}
    for item in odds_response:
        for bk in item.get("bookmakers", []):
            for b in bk.get("bets", []):
                if b.get("name") != bet:
                    continue
                for v in b.get("values", []):
                    if str(v.get("value", "")).strip().lower() == value.lower():
                        try:
                            out[bk["name"]] = float(v["odd"])
                        except (KeyError, TypeError, ValueError):
                            pass
    return out


def book_median(x: dict) -> float | None:
    """Median nabidky kancelari u nohy (posledni snimek), None bez kurzu."""
    v = sorted((x.get("book_odds") or {}).values())
    if not v:
        return None
    m = len(v) // 2
    return round(v[m] if len(v) % 2 else (v[m - 1] + v[m]) / 2, 2)


def find_fixture(name: str, fixtures: list[dict]) -> dict | None:
    """Zapas z /fixtures?date= podle nazvu „Domaci - Hoste“: oba tymy, nebo jeden a zacatek nazvu druheho."""
    if " - " not in name:
        return None
    h, a = (s.strip() for s in name.split(" - ", 1))
    hn = match_team(h, [f["teams"]["home"]["name"] for f in fixtures])
    an = match_team(a, [f["teams"]["away"]["name"] for f in fixtures])
    for f in fixtures:
        if f["teams"]["home"]["name"] == hn and f["teams"]["away"]["name"] == an:
            return f
    for f in fixtures:
        fh, fa = f["teams"]["home"]["name"], f["teams"]["away"]["name"]
        if (fh == hn and a.split()[0].lower() in fa.lower()) or (fa == an and h.split()[0].lower() in fh.lower()):
            return f
    return None


def _due(x: dict, now: datetime) -> bool:
    ko = datetime.fromisoformat(x["kickoff"])
    if ko <= now or x.get("result") is not None or x.get("league") == "NHL":
        return False
    if api_value(x["market"], x["selection"]) is None:
        return False
    if not x.get("book_at"):
        return True
    return now - datetime.fromisoformat(x["book_at"]) >= (REFRESH_LATE if ko - now <= LATE else REFRESH)


class Client:
    """Tenky klient API-Football (jen GET; v testech se nahradi)."""

    def __init__(self, api_key: str, timeout: int = 20):
        self.head, self.timeout = {"x-apisports-key": api_key}, timeout

    def get(self, path: str, **params) -> list[dict]:
        d = requests.get(f"{API_FOOTBALL}/{path}", headers=self.head, params=params, timeout=self.timeout).json()
        if d.get("errors"):
            raise ValueError(f"API-Football odmítlo dotaz: {d['errors']}")
        return d.get("response", [])


def capture(ledger, now: datetime, client: Client | None = None) -> int:
    """Ulozi kurzy kancelari k otevrenym fotbalovym kombi noham, kterym je obnova na rade. Vraci pocet noh."""
    picks = paper.load(ledger)
    groups: dict[tuple, list[dict]] = {}
    for p in picks:
        if p.profile == PROFILE:
            for x in p.legs:
                if _due(x, now):
                    groups.setdefault((x["name"], x["day"], x["market"], x["selection"]), []).append(x)
    if not groups:
        return 0
    if client is None:
        key = ledger.api_football_key()
        if not key:
            return 0
        client = Client(key)
    fixtures: dict[str, list[dict]] = {}
    stamp, done = now.isoformat(timespec="minutes"), 0
    for k, legs in sorted(groups.items(), key=lambda kv: kv[1][0]["kickoff"])[:MAX_LEGS]:
        x = legs[0]
        try:
            fid = x.get("book_fixture")
            if not fid:
                if x["day"] not in fixtures:
                    fixtures[x["day"]] = client.get("fixtures", date=x["day"])
                f = find_fixture(x["name"], fixtures[x["day"]])
                fid = f["fixture"]["id"] if f else None
            if not fid:
                continue
            bet, value = api_value(x["market"], x["selection"])
            got = prices(client.get("odds", fixture=fid), bet, value)
        except Exception as e:  # noqa: BLE001 - jedna noha nesmi zastavit ostatni
            log.warning("kurzy kancelari ke kombi noze %s %s: %s", x["name"], x["market"], e)
            continue
        for y in legs:  # stejna sazka ve vice tiketech -> stejne kurzy
            y["book_fixture"], y["book_at"] = fid, stamp
            if got:
                best = max(got, key=got.get)
                y["book_odds"], y["book_best"], y["book_best_book"] = got, got[best], best
                y.setdefault("book_first", {"at": stamp, "best": got[best], "book": best})
        done += 1
    if done:
        paper.save(ledger, picks)
    return done
