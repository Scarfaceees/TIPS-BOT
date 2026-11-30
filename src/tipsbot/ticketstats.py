"""Statistika skutecne vsazenych tiketu (Moje tikety, mesicni report) a jejich male SVG grafy.

Definice podle metrics: OK = vyhra nebo pul vyhra, KO = prohra nebo pul prohra, vracene se do obratu nepocitaji.
Zisk v jednotkach: kazdy tiket = 1 jednotka (zisk tiketu / jeho vklad), aby sel srovnat se Sledovanim.
Testovaci tikety se nepocitaji nikdy.
"""

from __future__ import annotations

from .metrics import STAKED, WINS

LOST = ("lost", "half_lost")


def summary(tickets, legs_by_ticket: dict[int, list] | None = None) -> dict:
    """`tickets` = libovolne tikety (otevrene i ukoncene); vraci souhrn jen za ostre."""
    legs_by_ticket = legs_by_ticket or {}
    live = [t for t in tickets if not t.test]
    st = sorted((t for t in live if t.status in STAKED), key=lambda t: (t.settled_at or t.placed_at, t.id))
    ok = [t for t in st if t.status in WINS]
    staked = sum(t.stake for t in st)
    profit = sum(t.profit_loss or 0.0 for t in st)
    units = sum((t.profit_loss or 0.0) / t.stake for t in st if t.stake)
    clv = [t.clv_pct for t in st if t.clv_pct is not None]
    combos = [t for t in st if legs_by_ticket.get(t.id)]
    errors = {"0": 0, "1": 0, "2+": 0}
    legs_ok = legs_n = 0
    for t in combos:
        legs = legs_by_ticket[t.id]
        bad = sum(1 for x in legs if x.status in LOST)
        errors["0" if bad == 0 else "1" if bad == 1 else "2+"] += 1
        legs_n += sum(1 for x in legs if x.status in STAKED)
        legs_ok += sum(1 for x in legs if x.status in WINS)
    cum, curve = 0.0, [0.0]
    for t in st:
        cum += t.profit_loss or 0.0
        curve.append(round(cum, 2))
    n = len(st)
    return {
        "n": n, "ok": len(ok), "ko": n - len(ok),
        "void": sum(1 for t in live if t.status == "void"),
        "open": sum(1 for t in live if t.status == "open"),
        "open_stake": sum(t.stake for t in live if t.status == "open"),
        "hit": len(ok) / n if n else None,
        "avg_odds": sum(t.odds for t in st) / n if n else None,
        "avg_odds_all": sum(t.odds for t in live) / len(live) if live else None,
        "avg_odds_ok": sum(t.odds for t in ok) / len(ok) if ok else None,
        "implied": sum(1 / t.odds for t in st) / n if n else None,
        "staked": staked, "profit": profit, "roi": profit / staked if staked else None,
        "units": units, "unit_roi": units / n if n else None,
        "avg_stake": staked / n if n else None,
        "clv": sum(clv) / len(clv) if clv else None, "clv_n": len(clv),
        "combos": len(combos), "singles": n - len(combos), "errors": errors,
        "one_off": errors["1"], "legs_n": legs_n, "legs_ok": legs_ok,
        "legs_hit": legs_ok / legs_n if legs_n else None,
        "form": [t.status for t in st[-10:]], "curve": curve,
        "best": max(st, key=lambda t: t.profit_loss or 0.0) if st else None,
    }


def curve_svg(curve: list[float], w: int = 320, h: int = 90, label: str = "vývoj zisku") -> str:
    """Kumulativni zisk jako plocha s nulovou osou (zelena nad nulou, cervena pod)."""
    if len(curve) < 2:
        return ""
    lo, hi = min(0.0, *curve), max(0.0, *curve)
    span = (hi - lo) or 1.0
    pad = 6
    n = len(curve) - 1

    def x(i):
        return pad + i * (w - 2 * pad) / n

    def y(v):
        return pad + (hi - v) / span * (h - 2 * pad)

    pts = " ".join(f"{x(i):.1f},{y(v):.1f}" for i, v in enumerate(curve))
    zero = y(0.0)
    color = "#09865d" if curve[-1] >= 0 else "#d44b59"
    return (f'<svg class="tsvg" viewBox="0 0 {w} {h}" preserveAspectRatio="none" role="img" aria-label="{label}">'
            f'<defs><linearGradient id="tg{len(curve)}" x1="0" x2="0" y1="0" y2="1"><stop offset="0" stop-color="{color}" stop-opacity=".22"/>'
            f'<stop offset="1" stop-color="{color}" stop-opacity="0"/></linearGradient></defs>'
            f'<line x1="{pad}" x2="{w - pad}" y1="{zero:.1f}" y2="{zero:.1f}" stroke="#c9d6e6" stroke-dasharray="3 3"/>'
            f'<polygon points="{x(0):.1f},{zero:.1f} {pts} {x(n):.1f},{zero:.1f}" fill="url(#tg{len(curve)})"/>'
            f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="2" stroke-linejoin="round" vector-effect="non-scaling-stroke"/>'
            f'<circle cx="{x(n):.1f}" cy="{y(curve[-1]):.1f}" r="3" fill="{color}"/></svg>')
