"""Étape `ads_kit` : kit de campagne Google Ads pour UNE opportunité choisie.

Produit, à partir des données déjà en base (aucun appel API payant) :
- les mots-clés à acheter (exact + expression), regroupés en groupes d'annonces ;
- la liste de mots-clés à exclure ;
- l'enchère CPC maximale rentable et le budget quotidien du test ;
- un fichier CSV importable dans Google Ads Editor et un plan lisible (Markdown).

RIEN n'est envoyé à Google Ads : le pipeline recommande, tu décides et tu lances.
"""

from __future__ import annotations

import csv
import logging
import re
import unicodedata
from collections import Counter
from pathlib import Path

from app.config import MARKETS, get_settings

log = logging.getLogger(__name__)

TEST_DAYS = 11  # 10 à 12 jours (section 12.3)
MAX_KEYWORDS = 40
MIN_GROUP_SIZE = 3

# Mots-clés négatifs de départ (section 12.3) + grandes enseignes (requêtes de marque).
DEFAULT_NEGATIVES = {
    "fr": [
        "gratuit", "gratuite", "occasion", "pdf", "tuto", "tutoriel", "comment", "diy",
        "fabriquer", "fabrication", "schema", "schéma", "branchement", "norme", "normes",
        "emploi", "recrutement", "stage", "formation", "cours",
        "image", "images", "photo", "photos", "dessin", "wikipedia", "definition", "définition",
        "leboncoin", "ikea", "leroy merlin", "castorama", "brico depot", "bricomarche",
        "amazon", "cdiscount", "action", "lidl", "gifi", "conforama", "but",
    ],
    "en": [
        "free", "used", "pdf", "tutorial", "how to", "diy", "make", "wiring", "diagram",
        "job", "jobs", "career", "course", "image", "images", "picture", "drawing",
        "wikipedia", "definition", "ikea", "amazon", "walmart", "home depot", "lowes", "ebay",
    ],
}

STOPWORDS = {
    "fr": {"de", "du", "des", "la", "le", "les", "pour", "en", "a", "à", "avec", "sans", "et",
           "salle", "bain", "bains", "un", "une", "d", "l"},
    "en": {"for", "the", "a", "an", "of", "with", "and", "in", "to", "bathroom"},
}

OPPORTUNITY_SQL = """
SELECT o.opportunity_id, o.offer_name, o.need, o.segment, o.country_code, o.cluster_id,
       s.cpc_eur, s.cr, s.lead_to_sale, s.max_cpa, s.cpa, s.price_eur, s.breakeven_cr
FROM bod.v_latest_opportunities o
JOIN bod.v_latest_scenarios s ON s.opportunity_id = o.opportunity_id AND s.scenario = 'central'
WHERE o.opportunity_id = @q OR LOWER(o.offer_name) LIKE CONCAT('%', LOWER(@q), '%')
ORDER BY o.opportunity_id = @q DESC
LIMIT 1
"""

DEFAULT_OPPORTUNITY_SQL = """
SELECT opportunity_id FROM bod.v_opportunities_ranked
WHERE country_code IN UNNEST(@countries)
ORDER BY test_ready DESC, marge_securite DESC
LIMIT 1
"""

KEYWORDS_SQL = """
SELECT keyword, search_volume, cpc, competition, intent
FROM bod.cluster_keywords
WHERE cluster_id = @cluster_id
QUALIFY ROW_NUMBER() OVER (PARTITION BY keyword ORDER BY created_at DESC) = 1
ORDER BY search_volume DESC
"""


# --------------------------------------------------------------------------
# Fonctions pures (testées)
# --------------------------------------------------------------------------
def _fold(text: str) -> str:
    """minuscules sans accents, pour les comparaisons."""
    t = unicodedata.normalize("NFKD", str(text).lower())
    return "".join(c for c in t if not unicodedata.combining(c))


def contains_term(keyword: str, terms: list[str]) -> str | None:
    k = f" {_fold(keyword)} "
    for t in terms:
        if re.search(rf"(?<![\w]){re.escape(_fold(t))}(?![\w])", k):
            return t
    return None


def head_term(keyword: str, lang: str) -> str:
    """Premier mot significatif, au singulier approximatif (miroirs -> miroir)."""
    stop = STOPWORDS.get(lang, set())
    for tok in re.findall(r"[\w']+", _fold(keyword)):
        if tok in stop or len(tok) < 3 or tok.isdigit():
            continue
        return re.sub(r"(?<=\w{3})[sx]$", "", tok)
    return "autres"


def max_profitable_cpc(max_cpa: float, cr: float, lead_to_sale: float = 1.0) -> float:
    """CPC au-delà duquel chaque vente coûte plus qu'elle ne rapporte (au taux central)."""
    return max_cpa * cr * lead_to_sale


def recommend_bid(max_cpa: float, cr: float, lead_to_sale: float, cap_eur: float) -> float:
    """Enchère prudente : 80 % du CPC rentable, plafonnée au CPC max du test."""
    return round(min(0.8 * max_profitable_cpc(max_cpa, cr, lead_to_sale), cap_eur), 2)


def select_keywords(rows: list[dict], *, lang: str, negatives: list[str], usd_to_eur: float,
                    max_keywords: int = MAX_KEYWORDS) -> tuple[list[dict], list[dict]]:
    """Renvoie (mots-clés retenus avec groupe d'annonces, mots-clés écartés avec raison)."""
    kept, dropped = [], []
    for r in rows:
        kw = r["keyword"]
        neg = contains_term(kw, negatives)
        intent = r.get("intent")
        intent = intent.lower() if isinstance(intent, str) else ""  # NaN / None -> inconnue
        if neg:
            dropped.append({**r, "reason": f"négatif:{neg}"})
        elif intent in ("informational", "navigational"):
            dropped.append({**r, "reason": f"intention:{intent}"})
        else:
            cpc = r.get("cpc")
            ok = isinstance(cpc, (int, float)) and cpc == cpc  # exclut None et NaN
            kept.append({**r, "cpc_eur": round(float(cpc) * usd_to_eur, 2) if ok else None})
    kept = sorted(kept, key=lambda x: x.get("search_volume") or 0, reverse=True)
    dropped += [{**r, "reason": "hors_top_volume"} for r in kept[max_keywords:]]
    kept = kept[:max_keywords]

    heads = Counter(head_term(r["keyword"], lang) for r in kept)
    for r in kept:
        h = head_term(r["keyword"], lang)
        r["ad_group"] = h.capitalize() if heads[h] >= MIN_GROUP_SIZE else "Autres"
    return kept, dropped


def editor_rows(campaign: str, kept: list[dict], bid: float) -> list[dict]:
    """Lignes Google Ads Editor : chaque mot-clé en Exact et en Expression."""
    out = []
    for r in kept:
        for match in ("Exact", "Phrase"):
            out.append({"Campaign": campaign, "Ad Group": r["ad_group"], "Keyword": r["keyword"],
                        "Criterion Type": match, "Max CPC": f"{bid:.2f}"})
    return out


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------
def run(opportunity: str | None, markets: list[str] | None = None, out_dir: str = "exports") -> dict:
    from app.bq import query

    s = get_settings()
    if not opportunity:
        top = query(DEFAULT_OPPORTUNITY_SQL, {"countries": list(markets or s.active_markets)})
        if top.empty:
            raise RuntimeError("Aucune opportunité classée : lance d'abord --stage simulate")
        opportunity = top.iloc[0]["opportunity_id"]
    opp_df = query(OPPORTUNITY_SQL, {"q": opportunity})
    if opp_df.empty:
        raise RuntimeError(f"Opportunité introuvable : {opportunity}")
    opp = opp_df.iloc[0].to_dict()
    lang = MARKETS[opp["country_code"]][1]

    rows = query(KEYWORDS_SQL, {"cluster_id": opp["cluster_id"]}).to_dict("records")
    negatives = DEFAULT_NEGATIVES.get(lang, [])
    kept, dropped = select_keywords(rows, lang=lang, negatives=negatives, usd_to_eur=s.usd_to_eur)

    bid = recommend_bid(opp["max_cpa"], opp["cr"], opp["lead_to_sale"], s.max_test_cpc_eur)
    breakeven_cpc = round(max_profitable_cpc(opp["max_cpa"], opp["cr"], opp["lead_to_sale"]), 2)
    daily = round(s.test_budget_eur / TEST_DAYS, 2)
    clicks_min = round(s.test_budget_eur / bid) if bid else 0  # si chaque clic coûte le plafond
    clicks = round(s.test_budget_eur / opp["cpc_eur"]) if opp.get("cpc_eur") else clicks_min
    campaign = f"BOD test - {opp['offer_name'][:60]}"

    folder = Path(out_dir) / opp["opportunity_id"]
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "google_ads_editor_keywords.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["Campaign", "Ad Group", "Keyword", "Criterion Type", "Max CPC"])
        w.writeheader()
        w.writerows(editor_rows(campaign, kept, bid))
    extra_neg = sorted({d["keyword"] for d in dropped if d["reason"].startswith("intention")})
    (folder / "negative_keywords.txt").write_text("\n".join(negatives + extra_neg) + "\n", encoding="utf-8")

    groups: dict[str, list[dict]] = {}
    for r in kept:
        groups.setdefault(r["ad_group"], []).append(r)
    lines = [
        f"# Kit Google Ads — {opp['offer_name']}",
        "",
        f"- Opportunité : `{opp['opportunity_id']}` ({opp['country_code']}) — besoin : {opp['need']}",
        f"- Prix supposé : {opp['price_eur']:.2f} EUR — CPA max : {opp['max_cpa']:.2f} EUR "
        f"— conversion minimale : {100 * (opp['breakeven_cr'] or 0):.2f} %",
        "",
        "## Réglages de campagne (section 12.3)",
        "- Type : **Réseau de Recherche uniquement** (Display et partenaires désactivés)",
        f"- Zone : {opp['country_code']} uniquement, option « Présence »",
        f"- Budget : **{daily:.2f} EUR / jour** pendant {TEST_DAYS} jours (plafond {s.test_budget_eur:.0f} EUR)",
        f"- Enchères : CPC manuel ou « Maximiser les clics » avec **plafond {bid:.2f} EUR** "
        f"(CPC rentable au taux central : {breakeven_cpc:.2f} EUR)",
        f"- Clics attendus : ~{clicks} au CPC estimé ({opp['cpc_eur']:.2f} EUR), au minimum ~{clicks_min} ; "
        f"ventes attendues à {100 * opp['cr']:.0f} % : ~{clicks * opp['cr']:.1f} (au minimum ~{clicks_min * opp['cr']:.1f})",
        "- Mesure : conversion principale (achat / précommande / inscription) + micro-conversion (clic bouton)",
        "",
        "## Groupes d'annonces",
    ]
    for g, items in sorted(groups.items(), key=lambda kv: -sum(i.get("search_volume") or 0 for i in kv[1])):
        lines.append(f"\n### {g} ({len(items)} mots-clés)")
        lines.append("| Mot-clé | Volume/mois | CPC estimé (EUR) |")
        lines.append("|---|---|---|")
        for i in items:
            lines.append(f"| [{i['keyword']}] / \"{i['keyword']}\" | {i.get('search_volume') or '-'} | "
                         f"{i['cpc_eur'] if i['cpc_eur'] is not None else '-'} |")
    lines += ["", "## Mots-clés à exclure", ", ".join(negatives + extra_neg), "",
              "_Hypothèses du modèle : à remplacer par les résultats réels du test (bod.experiments)._"]
    (folder / "plan.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    summary = {"opportunity_id": opp["opportunity_id"], "offer_name": opp["offer_name"],
               "keywords": len(kept), "ad_groups": sorted(groups), "excluded": len(dropped),
               "bid_cap_eur": bid, "breakeven_cpc_eur": breakeven_cpc, "daily_budget_eur": daily,
               "files": [str(folder / n) for n in
                         ("plan.md", "google_ads_editor_keywords.csv", "negative_keywords.txt")]}
    log.info("ads_kit.done", extra=summary)
    print("\n".join(lines))
    return summary
