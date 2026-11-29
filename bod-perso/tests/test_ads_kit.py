"""Tests du kit Google Ads (fonctions pures)."""

import pytest

from app.ads_kit import (
    DEFAULT_NEGATIVES,
    contains_term,
    editor_rows,
    head_term,
    max_profitable_cpc,
    recommend_bid,
    select_keywords,
)


def test_bid_and_breakeven_cpc():
    # CPA max 45,60 EUR, conversion 3 % -> au-delà de 1,37 EUR/clic, chaque vente perd de l'argent
    assert max_profitable_cpc(45.6, 0.03) == pytest.approx(1.368)
    assert recommend_bid(45.6, 0.03, 1.0, cap_eur=2.0) == pytest.approx(1.09)
    assert recommend_bid(500, 0.05, 1.0, cap_eur=2.0) == 2.0  # plafond du test


def test_head_term_and_negatives():
    assert head_term("Miroirs lumineux salle de bain", "fr") == "miroir"
    assert head_term("plafonnier salle de bain led", "fr") == "plafonnier"
    assert contains_term("miroir salle de bain Leroy Merlin", DEFAULT_NEGATIVES["fr"]) == "leroy merlin"
    assert contains_term("schéma branchement miroir", DEFAULT_NEGATIVES["fr"]) in ("schema", "schéma", "branchement")
    assert contains_term("miroir lumineux", DEFAULT_NEGATIVES["fr"]) is None


def test_select_keywords_groups_and_exclusions():
    rows = [{"keyword": f"miroir led {i}cm", "search_volume": 100 + i, "cpc": 1.0, "intent": "commercial"}
            for i in range(4)]
    rows += [{"keyword": f"plafonnier ip44 modele {i}", "search_volume": 50, "cpc": 0.5, "intent": "transactional"}
             for i in range(3)]
    rows += [
        {"keyword": "spot encastrable", "search_volume": 40, "cpc": 0.4, "intent": "commercial"},
        {"keyword": "miroir ikea", "search_volume": 900, "cpc": 0.3, "intent": "navigational"},
        {"keyword": "norme ip44 salle de bain", "search_volume": 300, "cpc": 0.2, "intent": "informational"},
    ]
    kept, dropped = select_keywords(rows, lang="fr", negatives=DEFAULT_NEGATIVES["fr"], usd_to_eur=0.5)
    groups = {r["keyword"]: r["ad_group"] for r in kept}
    assert groups["miroir led 0cm"] == "Miroir"
    assert groups["plafonnier ip44 modele 0"] == "Plafonnier"
    assert groups["spot encastrable"] == "Autres"
    assert {d["keyword"] for d in dropped} == {"miroir ikea", "norme ip44 salle de bain"}
    assert kept[0]["cpc_eur"] == 0.5
    rows_csv = editor_rows("C", kept, 1.09)
    assert len(rows_csv) == 2 * len(kept)
    assert {r["Criterion Type"] for r in rows_csv} == {"Exact", "Phrase"}
