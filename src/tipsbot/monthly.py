"""Mesicni report: souhrn celeho mesice (ostre tikety, bankroll, profily, Profil 4 a 5, modely A–D, audit).

Jen cteni ulozenych dat – zadny API dotaz, zadna zmena strategie. Mesic = kalendarni mesic v ceskem case podle
vykopu (tikety bez znameho vykopu podle dne zapasu). Automat ulozi zmrazeny report posledni den mesice od 23:00
a znovu 1. den rano (to uz jsou vyhodnocene i nocni zapasy); zalozka Mesicni report ukazuje i prubezny stav.
Definice yieldu a ROI viz metrics (vracene sazky mimo obrat, testovaci tikety se nepocitaji).
"""

from __future__ import annotations

import calendar
import json
import math
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from . import kickoffs, ticketstats
from .metrics import STAKED, WINS, track_record

KEY = "monthly_report:"  # + YYYY-MM
FINAL_HOUR_LAST_DAY = 23  # posledni den mesice od 23:00 (cesky cas)
FINAL_HOUR_NEXT_DAY = 9  # 1. den dalsiho mesice od 9:00 se report uzavre znovu (vyhodnocene nocni zapasy)
MONTHS = ("leden", "únor", "březen", "duben", "květen", "červen", "červenec", "srpen", "září", "říjen",
          "listopad", "prosinec")
MIN_N = 30  # pod tim je vysledek jen orientacni
P4_DECISIONS = ("APPROVED BET", "WATCH", "BEST AVAILABLE (WATCH)", "BEST AVAILABLE (NO BET)", "NO BET")


def _now_local(now: datetime | None = None) -> datetime:
    return kickoffs.to_local(now or datetime.now(timezone.utc).replace(tzinfo=None))


def current_month(now: datetime | None = None) -> str:
    return _now_local(now).strftime("%Y-%m")


def label(ym: str) -> str:
    y, m = ym.split("-")
    return f"{MONTHS[int(m) - 1]} {y}"


def _in_month(dt_utc, ym: str) -> bool:
    loc = kickoffs.to_local(kickoffs._parse(dt_utc))
    return bool(loc) and loc.strftime("%Y-%m") == ym


def _day_in_month(day, ym: str) -> bool:
    if isinstance(day, str):
        day = date.fromisoformat(day[:10])
    return day is not None and day.strftime("%Y-%m") == ym


def _bounds_utc(ym: str) -> tuple[datetime, datetime]:
    y, m = map(int, ym.split("-"))
    first = datetime(y, m, 1)
    nxt = datetime(y + (m == 12), m % 12 + 1, 1)

    def utc(local: datetime) -> datetime:
        aware = local.replace(tzinfo=kickoffs._TZ) if kickoffs._TZ else local.replace(tzinfo=timezone.utc)
        return aware.astimezone(timezone.utc).replace(tzinfo=None)

    return utc(first), utc(nxt)


def _yield(rows) -> dict:
    """rows: (vysledek, zisk j., kurz, clv|None) -> souhrn podle jednotne definice."""
    st = [r for r in rows if r[0] in STAKED]
    n = len(st)
    out = {"n": n, "open": sum(1 for r in rows if r[0] is None), "push": sum(1 for r in rows if r[0] and r[0] not in STAKED)}
    if not n:
        return out | {"profit": 0.0, "roi": None, "hit": None, "odds": None, "clv": None, "clv_n": 0, "ci": None, "w": 0, "l": 0}
    pr = [r[1] or 0.0 for r in st]
    mean = sum(pr) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in pr) / (n - 1)) if n > 1 else None
    clv = [r[3] for r in st if isinstance(r[3], (int, float))]
    w = sum(1 for r in st if r[0] in WINS)
    return out | {"profit": sum(pr), "roi": mean, "hit": w / n, "w": w, "l": n - w, "odds": sum(r[2] for r in st) / n,
                  "implied": sum(1 / r[2] for r in st) / n,
                  "ci": (mean - 1.96 * sd / math.sqrt(n), mean + 1.96 * sd / math.sqrt(n)) if sd else None,
                  "clv": sum(clv) / len(clv) if clv else None, "clv_n": len(clv)}


# ---------------------------------------------------------------------------------------------------------------
def _tickets(session, ym: str) -> dict:
    from .storage import BankrollEntry, Ticket, TicketLeg

    tickets = [t for t in session.scalars(select(Ticket).order_by(Ticket.id))
               if (_in_month(t.kickoff, ym) if t.kickoff else _day_in_month(t.match_day, ym))]
    legs: dict[int, list] = {}
    for leg in session.scalars(select(TicketLeg).where(TicketLeg.ticket_id.in_([t.id for t in tickets]))):
        legs.setdefault(leg.ticket_id, []).append(leg)
    summ = ticketstats.summary(tickets, legs)
    live = [t for t in tickets if not t.test]
    st = sorted((t for t in live if t.status in STAKED), key=lambda t: (t.settled_at or t.placed_at, t.id))
    summ["track"] = track_record([t.profit_loss or 0.0 for t in st], [t.stake for t in st])

    def group(key) -> list[dict]:
        out: dict[str, list] = {}
        for t in st:
            out.setdefault(key(t), []).append(t)
        rows = []
        for k, v in out.items():
            stake = sum(t.stake for t in v)
            prof = sum(t.profit_loss or 0.0 for t in v)
            rows.append({"key": k, "n": len(v), "ok": sum(t.status in WINS for t in v), "stake": stake, "profit": prof,
                         "roi": prof / stake if stake else None, "odds": sum(t.odds for t in v) / len(v)})
        return sorted(rows, key=lambda r: -r["n"])

    def sport(t) -> str:
        kinds = {"NHL" if x.league == "NHL" or _is_nhl(x.match_name) else "fotbal" for x in (legs.get(t.id) or [t])}
        return "fotbal + NHL" if len(kinds) > 1 else kinds.pop()

    def band(t) -> str:
        o = t.odds
        return "do 2,00" if o < 2 else "2,00–3,00" if o < 3 else "3,00–5,00" if o < 5 else "5,00+"

    summ["by_book"] = group(lambda t: t.bookmaker or "?")
    summ["by_type"] = group(lambda t: f"AKU {len(legs[t.id])} zápasy" if legs.get(t.id) else "solo")
    summ["by_band"] = sorted(group(band), key=lambda r: ["do 2,00", "2,00–3,00", "3,00–5,00", "5,00+"].index(r["key"]))
    summ["by_sport"] = group(sport)
    summ["list"] = [{"id": t.id, "kickoff": kickoffs.day_time(t.kickoff) or t.match_day.strftime("%d.%m."),
                     "match": t.match_name, "legs": [{"name": x.match_name, "kickoff": kickoffs.day_time(x.kickoff),
                                                      "bet": f"{x.market} {x.selection}", "odds": x.odds, "status": x.status,
                                                      "score": x.score} for x in legs.get(t.id, [])],
                     "book": t.bookmaker, "odds": t.odds, "stake": t.stake, "status": t.status, "pl": t.profit_loss,
                     "test": t.test} for t in tickets]
    # bankroll: stav na zacatku a konci mesice + denni krivka (vsechny pohyby vcetne vkladu)
    lo, hi = _bounds_utc(ym)
    rows = list(session.execute(select(BankrollEntry.timestamp, BankrollEntry.amount, BankrollEntry.reason)
                                .order_by(BankrollEntry.timestamp, BankrollEntry.id)))
    start = sum(a for ts, a, _ in rows if ts < lo)
    inside = [(ts, a, r) for ts, a, r in rows if lo <= ts < hi]
    deposits = sum(a for ts, a, r in inside if not _is_bet(r))
    daily: dict[str, float] = {}
    bal, curve = start, []
    for ts, a, r in inside:
        bal += a
        d = kickoffs.to_local(ts).strftime("%d.%m.")
        if _is_bet(r):
            daily[d] = daily.get(d, 0.0) + a
        curve.append((d, round(bal, 2)))
    summ["bank"] = {"start": start, "end": bal, "deposits": deposits, "change": bal - start,
                    "curve": [start] + [v for _, v in curve], "daily": [{"day": d, "pl": v} for d, v in daily.items()]}
    return summ


def _is_nhl(name: str) -> bool:
    from .names import NHL_ABBR

    return any(side.strip() in NHL_ABBR for side in (name or "").split(" - "))


def _is_bet(reason: str) -> bool:
    r = (reason or "").lower()
    return not any(w in r for w in ("vklad", "deposit", "počáteční", "pocatecni", "výběr", "vyber", "withdraw"))


# ---------------------------------------------------------------------------------------------------------------
def _profiles(picks, ym: str) -> list[dict]:
    from . import paper

    rows = []
    for pr in paper.PROFILES:
        mine = [p for p in paper.counted(paper.of_profile(picks, pr.key)) if _in_month(p.kickoff, ym)]
        if not mine:
            continue
        y = _yield([(p.result, p.profit, p.odds, (p.meta or {}).get("clv")) for p in mine])
        rows.append({"key": pr.key, "name": pr.name, "shadow": "SHADOW" in pr.name, **y})
    return sorted(rows, key=lambda r: (r["n"] == 0, -(r["roi"] if r["roi"] is not None else -9)))


def _p5(session, ym: str) -> dict | None:
    from .storage import P5Candidate

    rows = [c for c in session.scalars(select(P5Candidate).where(P5Candidate.status == "candidate"))
            if _in_month(c.kickoff, ym)]
    if not rows:
        return None
    return _yield([(c.result, c.profit, c.odds, c.clv) for c in rows])


def _p4(path: Path | None, ym: str) -> dict | None:
    if not path or not path.exists():
        return None
    lo, hi = _bounds_utc(ym)
    try:
        con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            tips = [dict(r) for r in con.execute(
                "SELECT fixture_id, league, kickoff, market, selection, decision, odds, result, profit, clv, clv_status, "
                "predicted_at FROM tips WHERE kickoff >= ? AND kickoff < ? ORDER BY predicted_at",
                (lo.isoformat(), hi.isoformat()))]
            preds = list(con.execute(
                "SELECT league, model, p, p_market, outcome FROM predictions WHERE kickoff >= ? AND kickoff < ? "
                "AND outcome IN (0, 1) AND p IS NOT NULL AND p_market IS NOT NULL", (lo.isoformat(), hi.isoformat())))
            audit = list(con.execute("SELECT checked, matched, mismatched, unverifiable FROM settlement_audit_runs "
                                     "WHERE run_at >= ? AND run_at < ? ORDER BY id", (lo.isoformat(), hi.isoformat())))
        finally:
            con.close()
    except sqlite3.Error:
        return None
    seen, uniq = set(), []
    for r in tips:  # stejna sazka ulozena vic skeny = jedna sazka (prvni zaznam)
        k = (r["fixture_id"], r["market"], r["selection"], r["decision"])
        if k not in seen:
            seen.add(k)
            uniq.append(r)

    def rows(sub):
        return [(r["result"] if r["result"] else None, r["profit"], r["odds"],
                 r["clv"] if r.get("clv_status") in ("kladné", "záporné", "nulové") else None) for r in sub]

    dec = []
    for d in P4_DECISIONS:
        mine = [r for r in uniq if r["decision"] == d]
        if mine:
            dec.append({"decision": d, "all": _yield(rows(mine)),
                        "NHL": _yield(rows([r for r in mine if r["league"] == "NHL"])),
                        "fotbal": _yield(rows([r for r in mine if r["league"] != "NHL"]))})
    models = {}
    eps = 1e-6
    for lg, m, p, pm, y in preds:
        a = models.setdefault(("NHL" if lg == "NHL" else "fotbal", m), {"n": 0, "b": 0.0, "mb": 0.0, "ll": 0.0, "mll": 0.0})
        a["n"] += 1
        a["b"] += (p - y) ** 2
        a["mb"] += (pm - y) ** 2
        pc, pmc = min(max(p, eps), 1 - eps), min(max(pm, eps), 1 - eps)
        a["ll"] -= y * math.log(pc) + (1 - y) * math.log(1 - pc)
        a["mll"] -= y * math.log(pmc) + (1 - y) * math.log(1 - pmc)
    mrows = [{"sport": sp, "model": m, "n": a["n"], "brier": a["b"] / a["n"], "mbrier": a["mb"] / a["n"],
              "ll": a["ll"] / a["n"], "mll": a["mll"] / a["n"], "skill": 1 - a["ll"] / a["mll"] if a["mll"] else None}
             for (sp, m), a in sorted(models.items())]
    aud = {"runs": len(audit), "checked": sum(r[0] or 0 for r in audit), "mismatched": sum(r[2] or 0 for r in audit),
           "last": dict(zip(("checked", "matched", "mismatched", "unverifiable"), audit[-1])) if audit else None}
    return {"decisions": dec, "models": mrows, "audit": aud, "raw": len(tips), "unique": len(uniq)}


# ---------------------------------------------------------------------------------------------------------------
def build(session, picks, ym: str, p4_db: str | Path | None = None, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    p4 = _p4(Path(p4_db) if p4_db else kickoffs._p4_path(), ym)
    rep = {"month": ym, "label": label(ym), "generated": kickoffs.day_time(now), "generated_iso": now.isoformat(),
           "closed": current_month(now) != ym, "tickets": _tickets(session, ym), "profiles": _profiles(picks, ym),
           "p5": _p5(session, ym), "p4": p4}
    rep["highlights"] = _highlights(rep)
    return json.loads(json.dumps(rep, default=str))


def _n(v: float, dec: int) -> str:
    return f"{v:+.{dec}f}".replace(".", ",").replace("-", "−")


def _highlights(rep: dict) -> list[dict]:
    out, t = [], rep["tickets"]
    if t["n"]:
        tone = "good" if t["profit"] >= 0 else "bad"
        out.append({"tone": tone, "text": f"Ostré tikety: {t['ok']} výherních z {t['n']}, zisk {_n(t['profit'], 2)} Kč "
                                          f"(ROI {_n(t['roi'] * 100, 1)} %)." + (" Malý vzorek – spíš štěstí než důkaz." if t["n"] < MIN_N else "")})
    if t["combos"]:
        out.append({"tone": "info", "text": f"AKU tikety: {t['errors']['0']} bez chyby, {t['errors']['1']} prohráno o jediný "
                                            f"zápas, {t['errors']['2+']} se 2 a více chybami."})
    prof = [p for p in rep["profiles"] if p["n"] >= 10 and p["roi"] is not None]
    if prof:
        best = max(prof, key=lambda p: p["roi"])
        worst = min(prof, key=lambda p: p["roi"])
        out.append({"tone": "good" if best["roi"] > 0 else "info", "text": f"Nejlepší profil měsíce: {best['name']} ({_n(best['roi'] * 100, 1)} % na {best['n']} sázkách)."})
        if worst is not best:
            out.append({"tone": "bad" if worst["roi"] < 0 else "info", "text": f"Nejslabší profil: {worst['name']} ({_n(worst['roi'] * 100, 1)} % na {worst['n']} sázkách)."})
    p4 = rep.get("p4") or {}
    ap = next((d for d in p4.get("decisions", []) if d["decision"] == "APPROVED BET"), None)
    if ap and ap["all"]["clv"] is not None:
        c = ap["all"]["clv"]
        out.append({"tone": "good" if c > 0 else "bad", "text": f"Profil 4 – schválené sázky: proti závěrečnému kurzu {_n(c * 100, 1)} % "
                                                                 f"({ap['all']['clv_n']} sázek). Kladná hodnota = bot bere lepší kurz, než jaký platí při výkopu."})
    aud = p4.get("audit") or {}
    if aud.get("runs"):
        out.append({"tone": "good" if not aud["mismatched"] else "bad",
                    "text": f"Kontrola vyhodnocení: {aud['runs']} běhů, {aud['checked']:,} kontrol, neshod {aud['mismatched']}.".replace(",", " ")})
    return out


# ---------------------------------------------------------------------------------------------------------------
def saved(led) -> dict[str, dict]:
    from .storage import State

    out = {}
    for st in led.s.scalars(select(State).where(State.key.like(f"{KEY}%"))):
        try:
            out[st.key[len(KEY):]] = json.loads(st.value)
        except ValueError:
            continue
    return out


def due_month(led, now: datetime | None = None) -> str | None:
    """Ktery mesic ted ulozit: posledni den mesice od 23:00 ten mesic, 1. den od 9:00 predchozi (jen jednou)."""
    loc = _now_local(now)
    last_day = calendar.monthrange(loc.year, loc.month)[1]
    if loc.day == last_day and loc.hour >= FINAL_HOUR_LAST_DAY:
        ym, stage = loc.strftime("%Y-%m"), "last_day"
    elif loc.day == 1 and loc.hour >= FINAL_HOUR_NEXT_DAY:
        ym, stage = (loc.replace(day=1) - timedelta(days=1)).strftime("%Y-%m"), "final"
    else:
        return None
    prev = saved(led).get(ym)
    if prev and prev.get("stage") in (stage, "final"):
        return None
    return ym if stage == "last_day" else f"{ym}|final"


def run(factory, picks_loader=None, now: datetime | None = None) -> list[str]:
    """Automat: ulozi mesicni report, kdyz je cas (viz due_month). Vraci poznamky pro stav automatu."""
    from . import paper
    from .storage import Ledger

    with factory() as s:
        led = Ledger(s)
        due = due_month(led, now)
        if not due:
            return []
        ym, _, final = due.partition("|")
        rep = build(s, (picks_loader or paper.load)(led), ym, now=now)
        rep["stage"] = "final" if final else "last_day"
        rep["closed"] = True
        led._set(KEY + ym, json.dumps(rep, ensure_ascii=False))
        s.commit()
    return [f"měsíční report {label(ym)} uložen ({'uzávěrka' if final else 'poslední den měsíce'})"]


# --- grafy (SVG) ----------------------------------------------------------------------------------------------
def bars_svg(items: list[dict], w: int = 640, h: int = 150) -> str:
    """Denni zisk/ztrata jako sloupce kolem nuly."""
    if not items:
        return ""
    vals = [i["pl"] for i in items]
    top, bot = max(0.0, *vals), min(0.0, *vals)
    span = (top - bot) or 1.0
    pad_t, pad_b = 10, 22
    inner = h - pad_t - pad_b
    zero = pad_t + top / span * inner
    bw = (w - 20) / len(items)
    out = [f'<line x1="10" x2="{w - 10}" y1="{zero:.1f}" y2="{zero:.1f}" stroke="#c9d6e6"/>']
    for k, it in enumerate(items):
        v = it["pl"]
        hh = abs(v) / span * inner
        y = zero - hh if v >= 0 else zero
        bar = min(bw * 0.64, 44)
        x = 10 + k * bw + (bw - bar) / 2
        out.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bar:.1f}" height="{max(hh, 1):.1f}" rx="3" '
                   f'fill="{"#16b07f" if v >= 0 else "#ec6b78"}"><title>{it["day"]}: {v:+.2f}</title></rect>')
        if len(items) <= 16 or k % 2 == 0:
            out.append(f'<text x="{x + bar / 2:.1f}" y="{h - 6}" font-size="10" text-anchor="middle" fill="#7d8da3">{it["day"][:-1]}</text>')
    return f'<svg class="msvg" viewBox="0 0 {w} {h}" role="img" aria-label="denní výsledek">{"".join(out)}</svg>'


def gauge_svg(value: float | None, ref: float | None = None, lo: float = 0.0, hi: float = 1.0,
              text: str = "", sub: str = "") -> str:
    """Pulkruhova stupnice; `ref` = carka (napr. ocekavana uspesnost podle kurzu)."""
    def pt(frac: float, r: float) -> tuple[float, float]:
        a = math.pi * (1 - min(max(frac, 0.0), 1.0))
        return 70 + r * math.cos(a), 70 - r * math.sin(a)

    frac = None if value is None else (value - lo) / ((hi - lo) or 1)
    x0, y0 = pt(0, 54)
    x1, y1 = pt(1, 54)
    arc = f'<path d="M{x0:.1f},{y0:.1f} A54,54 0 0 1 {x1:.1f},{y1:.1f}" fill="none" stroke="#eef3f9" stroke-width="12" stroke-linecap="round"/>'
    val = ""
    if frac is not None:
        xe, ye = pt(frac, 54)
        val = (f'<path d="M{x0:.1f},{y0:.1f} A54,54 0 0 1 {xe:.1f},{ye:.1f}" fill="none" stroke="url(#gg)" '
               f'stroke-width="12" stroke-linecap="round"/>')
    mark = ""
    if ref is not None:
        rf = (ref - lo) / ((hi - lo) or 1)
        xa, ya = pt(rf, 44)
        xb, yb = pt(rf, 64)
        mark = f'<line x1="{xa:.1f}" y1="{ya:.1f}" x2="{xb:.1f}" y2="{yb:.1f}" stroke="#132b4a" stroke-width="2.5" stroke-linecap="round"/>'
    return (f'<svg class="gsvg" viewBox="0 0 140 86" role="img" aria-label="{sub}"><defs><linearGradient id="gg" x1="0" x2="1">'
            f'<stop offset="0" stop-color="#4f8ff0"/><stop offset="1" stop-color="#16b07f"/></linearGradient></defs>'
            f'{arc}{val}{mark}<text x="70" y="66" text-anchor="middle" font-size="19" font-weight="800" fill="#132b4a">{text}</text>'
            f'<text x="70" y="82" text-anchor="middle" font-size="9" fill="#7d8da3">{sub}</text></svg>')
