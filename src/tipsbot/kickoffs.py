"""Cas vykopu zapasu pro tikety a vybery – dohleda se z dat, ktera bot uz ma (zadny API dotaz ani kredit).

Zdroje: rozbory skenu, vybery profilu (Sledovani), tipy, Profil 5 a Profil 4. Zapas se paruje podle dne
(± 1 den kvuli NHL po pulnoci) a obou tymu (names.match_team). Rucne zapsane vybery bez casu (23:00) se
nepouzivaji. Nenalezeny cas zustane prazdny – nic se neodhaduje.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from .names import match_team

try:
    from zoneinfo import ZoneInfo

    _TZ = ZoneInfo("Europe/Prague")
except Exception:  # chybi tzdata
    _TZ = None


RECENT_DAYS = 10


def to_local(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    aware = dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return aware.astimezone(_TZ) if _TZ else aware


def hhmm(dt: datetime | str | None) -> str:
    """UTC -> 'HH:MM' cesky cas ('' kdyz cas neni)."""
    if isinstance(dt, str):
        dt = _parse(dt)
    loc = to_local(dt)
    return loc.strftime("%H:%M") if loc else ""


def day_time(dt: datetime | str | None) -> str:
    """UTC -> 'dd.mm. HH:MM' cesky cas."""
    if isinstance(dt, str):
        dt = _parse(dt)
    loc = to_local(dt)
    return loc.strftime("%d.%m. %H:%M") if loc else ""


def _parse(raw) -> datetime | None:
    if not raw:
        return None
    try:
        dt = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def _sides(name: str) -> tuple[str, str] | None:
    for sep in (" - ", " – ", " vs ", " @ "):
        if sep in (name or ""):
            h, a = name.split(sep, 1)
            return (a.strip(), h.strip()) if sep == " @ " else (h.strip(), a.strip())
    return None


class Index:
    """(domaci, hoste, vykop UTC) podle data vykopu v ceskem case."""

    def __init__(self) -> None:
        self.by_day: dict[date, list[tuple[str, str, datetime]]] = {}

    def add(self, name: str, kickoff) -> None:
        ko, sides = _parse(kickoff), _sides(name)
        if ko is None or sides is None:
            return
        self.by_day.setdefault(to_local(ko).date(), []).append((sides[0], sides[1], ko))

    def find(self, name: str, day: date | None) -> datetime | None:
        sides = _sides(name)
        if sides is None or day is None:
            return None
        for d in (day, day + timedelta(days=1), day - timedelta(days=1)):
            for h, a, ko in self.by_day.get(d, ()):
                if match_team(sides[0], [h]) and match_team(sides[1], [a]):
                    return ko
        return None


def build(session, picks=None, p4_db: str | Path | None = None) -> Index:
    from . import paper
    from .config import SETTINGS
    from .storage import Ledger, P5Candidate, Tip

    idx, led = Index(), Ledger(session)
    for lg in SETTINGS.odds_api.sport_keys:
        try:
            for v in json.loads(led.analysis(lg) or "[]"):
                idx.add(v.get("name", ""), v.get("kickoff"))
        except (ValueError, AttributeError):
            pass
    for a in paper.load_analyses(led).values():
        idx.add(a.get("name", ""), a.get("kickoff"))
    for p in (picks if picks is not None else paper.load(led)):
        if p.source != "rucne" and not p.legs:  # kombi: nazev je vic zapasu
            idx.add(p.name, p.kickoff)
    for name, ko in session.execute(select(Tip.match_name, Tip.kickoff)):
        idx.add(name, ko)
    for name, ko in session.execute(select(P5Candidate.match, P5Candidate.kickoff)):
        idx.add(name, ko)
    path = Path(p4_db) if p4_db else _p4_path()
    if path and path.exists():
        try:
            con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
            try:
                for name, ko in con.execute("SELECT DISTINCT match, kickoff FROM tips"):
                    idx.add(name, ko)
            finally:
                con.close()
        except sqlite3.Error:
            pass
    return idx


def _p4_path() -> Path | None:
    try:
        from .profil4.config import P4

        return Path(P4.db_path)
    except Exception:  # noqa: BLE001 - bez Profilu 4 se cas hleda jen v hlavni databazi
        return None


def fill(session, picks=None, p4_db: str | Path | None = None) -> int:
    """Doplni chybejici cas vykopu u tiketu a jejich noh. Vraci pocet doplnenych zaznamu."""
    from .storage import Ticket, TicketLeg

    since = date.today() - timedelta(days=RECENT_DAYS)  # starsi zapasy uz ve zdrojich nejsou – nehledat porad dokola
    tickets = list(session.scalars(select(Ticket).where(Ticket.kickoff.is_(None), Ticket.match_day >= since)))
    legs = list(session.scalars(select(TicketLeg).where(TicketLeg.kickoff.is_(None), TicketLeg.match_day >= since)))
    if not tickets and not legs:
        return 0
    idx, n = build(session, picks, p4_db), 0
    for leg in legs:
        leg.kickoff = idx.find(leg.match_name, leg.match_day)
        n += leg.kickoff is not None
    for t in tickets:
        mine = list(session.scalars(select(TicketLeg).where(TicketLeg.ticket_id == t.id)))
        if mine:  # AKU: nejdrivejsi noha, az kdyz je znamy cas vsech noh
            kos = [x.kickoff for x in mine]
            t.kickoff = min(kos) if all(kos) else None
        else:
            t.kickoff = idx.find(t.match_name, t.match_day)
        n += t.kickoff is not None
    session.flush()
    return n
