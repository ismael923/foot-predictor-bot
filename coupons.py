"""Construction de coupons à partir des pronostics envoyés."""

from __future__ import annotations

import html
from datetime import datetime
from pathlib import Path
from typing import Any

try:
    from src.config import DATA_DIR
except ImportError:
    DATA_DIR = str(Path(__file__).with_name("data"))

DOSSIER_SITE = DATA_DIR
AVERTISSEMENT = (
    "Pronostics statistiques, pas une garantie de gain. "
    "Ne misez que ce que vous pouvez perdre."
)

ICONES = {"football": "⚽", "basketball": "🏀", "tennis": "🎾", "basket": "🏀"}


def _selection(p: dict[str, Any], double_chance: bool = False) -> dict[str, Any] | None:
    labels = list(p.get("probas") or {})
    if not labels:
        return None
    k = max(labels, key=lambda label: p["probas"][label])
    proba = float(p["probas"][k])
    choix = str(k)
    cotes = p.get("cotes") or {}
    cote = cotes.get(k)
    estimee = False

    if (
        p.get("sport") == "football"
        and len(labels) == 3
        and double_chance
        and proba < 0.62
    ):
        nul = "Nul"
        alternatives = [label for label in labels if label not in (k, nul)]
        if alternatives:
            autre = max(alternatives, key=lambda label: p["probas"][label])
            pdc = proba + float(p["probas"].get(nul, 0))
            if pdc >= 0.70:
                choix = f"{k} ou Nul"
                proba = pdc
                cote = None

    if not isinstance(cote, (int, float)) or float(cote) <= 1.0:
        cote = round(1.0 / max(proba, 0.01), 2)
        estimee = True

    return {
        "titre": p["titre"],
        "sport": p["sport"],
        "date": p.get("date", ""),
        "competition": p.get("competition", ""),
        "choix": choix,
        "proba": proba,
        "cote": float(cote),
        "estimee": estimee,
        "fiable": bool(p.get("fiable", True)),
        "value": p.get("value_bet") == k,
    }


def _coupon(
    nom: str,
    icone: str,
    desc: str,
    selections: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not selections:
        return None
    proba = 1.0
    cote = 1.0
    for selection in selections:
        proba *= selection["proba"]
        cote *= selection["cote"]
    return {
        "nom": nom,
        "icone": icone,
        "desc": desc,
        "selections": selections,
        "proba": proba,
        "cote": cote,
        "estimee": any(selection["estimee"] for selection in selections),
    }


def construire(preds: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Construit jusqu'à trois coupons depuis les pronostics actuels."""
    selections = [
        selection
        for selection in (
            _selection(prediction, double_chance=True)
            for prediction in preds
        )
        if selection is not None
    ]
    base = [selection for selection in selections if selection["fiable"]] or selections
    base.sort(key=lambda selection: -selection["proba"])

    sur = []
    for seuil in (0.70, 0.62, 0.55, 0.0):
        sur = [selection for selection in base if selection["proba"] >= seuil][:3]
        if len(sur) >= 2 or seuil == 0.0:
            break

    reste = [selection for selection in base if selection not in sur]
    equi = [selection for selection in reste if 0.50 <= selection["proba"] < 0.75][:4]
    if not equi:
        equi = reste[:4]

    vals = sorted(
        (selection for selection in selections if selection["value"]),
        key=lambda selection: -(selection["proba"] * selection["cote"]),
    )[:3]

    coupons = [
        _coupon("Coupon SÛR", "🛡️", "Les sélections les plus probables du jour", sur),
        _coupon("Coupon ÉQUILIBRÉ", "⚖️", "Risque moyen, cote plus élevée", equi),
        _coupon("Coupon VALUE", "💎", "Cotes jugées trop généreuses par le modèle", vals),
    ]
    return [coupon for coupon in coupons if coupon is not None]


def depuis_historique(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convertit les lignes sent_predictions du dashboard en prédictions coupons."""
    preds: list[dict[str, Any]] = []
    for row in rows:
        if row.get("prediction_status") != "PENDING":
            continue
        if row.get("effective_status") not in ("LIVE", "PRE-MATCH"):
            continue
        confidence = max(0.0, min(1.0, float(row.get("confidence_pct") or 0) / 100))
        if confidence <= 0:
            continue
        sport_name = str(row.get("sport_name") or "").casefold()
        sport = (
            "tennis"
            if "tennis" in sport_name
            else "basket"
            if "basket" in sport_name
            else "football"
        )
        team1 = str(row.get("team1") or "Équipe 1")
        team2 = str(row.get("team2") or "Équipe 2")
        market = str(row.get("market_label") or "Sélection")
        choice = market
        odds = float(row.get("odds") or 0)
        is_value = odds >= 1.8 and confidence >= 0.55
        preds.append(
            {
                "titre": f"{team1} vs {team2}",
                "sport": sport,
                "date": str(row.get("sent_at") or ""),
                "competition": str(row.get("match_number") or ""),
                "probas": {choice: confidence},
                "cotes": {choice: odds},
                "fiable": confidence >= 0.60,
                "value_bet": choice if is_value else None,
            }
        )
    return preds


def telegram(coupons: list[dict[str, Any]]) -> list[str]:
    if not coupons:
        return ["🎟️ Aucun coupon possible aujourd'hui : pas assez de matchs analysés."]
    messages: list[str] = []
    for coupon in coupons:
        lines = [
            f"🎟️ {coupon['icone']} {coupon['nom']} ({datetime.now():%d/%m/%Y})",
            coupon["desc"],
            "─" * 22,
        ]
        for index, selection in enumerate(coupon["selections"], 1):
            estimated = "~" if selection["estimee"] else ""
            lines.append(
                f"{index}. {ICONES.get(selection['sport'], '')} {selection['titre']}\n"
                f"   ➜ {selection['choix']} | cote {estimated}{selection['cote']:.2f}"
                f" | {selection['proba'] * 100:.0f}%"
            )
        lines.extend(
            [
                "─" * 22,
                f"💰 Cote totale : {'~' if coupon['estimee'] else ''}{coupon['cote']:.2f}",
                f"🎯 Chance estimée : {coupon['proba'] * 100:.0f}%",
            ]
        )
        if coupon["estimee"]:
            lines.append("ℹ️ Cote ~ estimée : vérifie la vraie cote avant de jouer.")
        lines.append(f"⚠️ {AVERTISSEMENT}")
        messages.append("\n".join(lines))
    return messages


CSS = """
:root{--bg:#f4f1ea;--carte:#fffdf8;--txt:#1d1b16;--doux:#6b665a;--bord:#d9d3c3;--vert:#1f7a4d;--or:#b8860b;--rouge:#b3412f}
@media(prefers-color-scheme:dark){:root{--bg:#14130f;--carte:#1d1c17;--txt:#f1ede2;--doux:#a39d8c;--bord:#35332a;--vert:#4cc38a;--or:#e0b54a;--rouge:#e5806e}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font:15px/1.45 system-ui,Segoe UI,sans-serif;padding:20px 16px 40px}
.wrap{max-width:1000px;margin:auto}h1{font-size:22px;margin:0 0 4px}.sous{color:var(--doux);margin:0 0 18px}
.grille{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:18px}
.ticket{background:var(--carte);border:1px solid var(--bord);border-radius:14px;overflow:hidden}
.tete{padding:14px 16px;border-bottom:2px dashed var(--bord)}.ticket h2{margin:0;font-size:17px}.desc{color:var(--doux);font-size:13px}
.sel{padding:12px 16px;border-bottom:1px solid var(--bord)}.sel:last-of-type{border-bottom:0}
.m{font-weight:600}.c{color:var(--doux);font-size:12px}.l{display:flex;justify-content:space-between;align-items:center;margin-top:6px;gap:8px}
.choix{background:color-mix(in srgb,var(--vert) 14%,transparent);color:var(--vert);padding:3px 10px;border-radius:999px;font-weight:700;font-size:13px}
.cote{font-variant-numeric:tabular-nums;font-weight:700}.pc{color:var(--doux);font-size:12px}
.pied{background:color-mix(in srgb,var(--or) 10%,transparent);padding:14px 16px;display:flex;justify-content:space-between;border-top:2px dashed var(--bord)}
.gros{font-size:26px;font-weight:800;color:var(--or)}.p{font-size:12px;color:var(--doux)}
.note{padding:8px 16px 14px;font-size:12px;color:var(--rouge)}.avert{margin-top:22px;font-size:12px;color:var(--doux);text-align:center}
"""


def page(coupons: list[dict[str, Any]]) -> str:
    escape = html.escape
    if not coupons:
        body = "<p>Aucun coupon possible : pas assez de matchs analysés.</p>"
    else:
        tickets: list[str] = []
        for coupon in coupons:
            selections = "".join(
                f'<div class="sel"><div class="m">{ICONES.get(selection["sport"], "")} {escape(selection["titre"])}</div>'
                f'<div class="c">{escape(selection["competition"])} · {escape(str(selection["date"]))}</div>'
                f'<div class="l"><span class="choix">{escape(selection["choix"])}</span>'
                f'<span class="cote">{"~" if selection["estimee"] else ""}{selection["cote"]:.2f}</span>'
                f'<span class="pc">{selection["proba"] * 100:.0f}%</span></div></div>'
                for selection in coupon["selections"]
            )
            note = (
                '<div class="note">Cote ~ estimée : vérifie la vraie cote avant de jouer.</div>'
                if coupon["estimee"]
                else ""
            )
            tickets.append(
                f'<div class="ticket"><div class="tete"><h2>{coupon["icone"]} {escape(coupon["nom"])}</h2>'
                f'<div class="desc">{escape(coupon["desc"])}</div></div>{selections}'
                f'<div class="pied"><div><div class="p">Cote totale</div><div class="gros">'
                f'{"~" if coupon["estimee"] else ""}{coupon["cote"]:.2f}</div></div>'
                f'<div style="text-align:right"><div class="p">Chance estimée</div>'
                f'<div class="cote">{coupon["proba"] * 100:.0f}%</div></div></div>{note}</div>'
            )
        body = f'<div class="grille">{"".join(tickets)}</div>'

    return (
        "<!doctype html><html lang=\"fr\"><head><meta charset=\"utf-8\">"
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<meta http-equiv="refresh" content="300"><title>Coupons du jour</title>'
        f"<style>{CSS}</style></head><body><div class=\"wrap\">"
        "<h1>🎟️ Coupons du jour</h1>"
        f"<p class=\"sous\">{datetime.now():%d/%m/%Y %H:%M} · construits automatiquement depuis les pronostics du bot</p>"
        f"{body}<p class=\"avert\">{escape(AVERTISSEMENT)} Une combinaison multiplie le risque : "
        "la chance de gagner baisse à chaque sélection ajoutée.</p>"
        "</div></body></html>"
    )


def ecrire_page(coupons: list[dict[str, Any]], dossier: str | None = None) -> Path:
    directory = Path(dossier or DOSSIER_SITE)
    directory.mkdir(parents=True, exist_ok=True)
    file_path = directory / "coupons.html"
    file_path.write_text(page(coupons), encoding="utf-8")
    return file_path
