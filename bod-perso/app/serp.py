"""Étape `serp` : analyse profonde des SERP, RÉSERVÉE aux meilleures opportunités.

Jamais lancée sur l'ensemble des mots-clés bruts : on prend le top N (~10)
de `bod.v_opportunities_ranked` (opportunités non éliminées), puis les K
mots-clés les plus volumineux de chaque cluster (~3). Soit ~30 SERP au maximum,
avec un plafond dur `SERP_MAX_CALLS` en plus du plafond de coût du client.

Indicateurs : nombre d'annonces, marketplaces dans le top 10, part de résultats
informationnels, prix visibles dans les titres/extraits, People Also Ask.
"""

from __future__ import annotations

import json
import logging
import re
from urllib.parse import urlparse

from app.config import (
    DATA_KIND_API_ESTIMATE,
    EP_SERP_ORGANIC,
    EP_SERP_SHOPPING,
    MARKETS,
    get_settings,
)
from app.dataforseo_client import ApiResult, DataForSEO

log = logging.getLogger(__name__)

# Grandes plateformes et enseignes difficiles à battre pour un nouveau venu.
MARKETPLACES = (
    "amazon.", "ebay.", "etsy.", "cdiscount.", "leboncoin.", "aliexpress.", "walmart.",
    "fnac.", "rakuten.", "manomano.", "temu.", "zalando.", "otto.de", "flipkart.",
    # Enseignes FR maison / bricolage / ameublement
    "leroymerlin.", "castorama.", "ikea.", "maisonsdumonde.", "conforama.", "but.fr",
    "laredoute.", "bricodepot.", "bricomarche.", "bricorama.", "lapeyre.", "mr-bricolage.", "weldom.",
    "wayfair.", "home24.", "boulanger.", "darty.", "alinea.", "camif.", "habitat.",
    "gifi.", "jysk.", "kave-home.", "vente-unique.", "lidl.", "carrefour.",
)
GOOGLE_HOSTS = ("google.com", "google.fr", "google.de", "google.co.uk", "google.co.in")
_HOST_RE = re.compile(r"(?:https?://)?((?:[a-z0-9-]+\.)+[a-z]{2,})", re.IGNORECASE)
INFORMATIONAL_DOMAINS = ("wikipedia.", "youtube.", "reddit.", "quora.", "pinterest.", "commentcamarche.")
INFORMATIONAL_TITLE = re.compile(
    r"\b(how|what|why|guide|tutorial|comment|pourquoi|qu'est|quest-ce|tuto|wie|was ist|anleitung)\b",
    re.IGNORECASE,
)
PRICE_RE = re.compile(
    r"(?:[€$£]\s?(\d{1,5}(?:[.,]\d{1,2})?))|(?:(\d{1,5}(?:[.,]\d{1,2})?)\s?(?:€|eur\b|euros?\b|\$|usd\b|£))",
    re.IGNORECASE,
)

TOP_SQL = """
SELECT opportunity_id, cluster_id, country_code, priority_score
FROM bod.v_opportunities_ranked
WHERE country_code IN UNNEST(@countries)
QUALIFY ROW_NUMBER() OVER (PARTITION BY cluster_id ORDER BY priority_score DESC) = 1
ORDER BY priority_score DESC
LIMIT @top_n
"""

# Mots-clés principaux du cluster : `top_keywords` est déjà trié par volume
# décroissant au moment du clustering (source unique, pas de jointure fragile).
KEYWORDS_SQL = """
SELECT c.cluster_id, kw AS keyword
FROM bod.clusters c, UNNEST(c.top_keywords) AS kw WITH OFFSET pos
WHERE c.cluster_id IN UNNEST(@clusters) AND pos < @k
"""

RECENT_SQL = """
SELECT DISTINCT country_code, keyword
FROM bod.serp_snapshots
WHERE DATE(observed_at) >= DATE_SUB(CURRENT_DATE(), INTERVAL @days DAY)
"""


# --------------------------------------------------------------------------
# Parsing (pur, testable)
# --------------------------------------------------------------------------
def _clean_host(h: str | None) -> str:
    return (h or "").strip().lower().removeprefix("www.")


def _domain(it: dict) -> str:
    """Domaine réel d'un résultat.

    DataForSEO peut renvoyer des liens de redirection `google.com/goto?url=…`
    avec `domain = google.com` : on se rabat alors sur le fil d'Ariane
    (`breadcrumb`, ex. « https://www.leroymerlin.fr › … ») puis sur `website_name`.
    """
    candidates = [it.get("domain"), urlparse(it.get("url") or "").netloc]
    m = _HOST_RE.search(it.get("breadcrumb") or "")
    if m:
        candidates.append(m.group(1))
    for c in candidates:
        h = _clean_host(c)
        if h and h not in GOOGLE_HOSTS:
            return h
    name = (it.get("website_name") or "").strip().lower()
    return name or "inconnu"


def _product_prices(it: dict) -> list[float]:
    """Prix structurés des blocs produits (popular_products / shopping)."""
    out = []
    for p in it.get("items") or []:
        price = p.get("price")
        val = price.get("current") if isinstance(price, dict) else price
        if isinstance(val, (int, float)) and val > 0:
            out.append(float(val))
    return out


def extract_prices(text: str) -> list[float]:
    out = []
    for a, b in PRICE_RE.findall(text or ""):
        try:
            out.append(float((a or b).replace(",", ".")))
        except ValueError:
            continue
    return out


def parse_serp(data: dict) -> dict:
    """Résumé d'une réponse `serp/google/organic/live/advanced`."""
    items: list[dict] = []
    for task in data.get("tasks") or []:
        for res in task.get("result") or []:
            items.extend(res.get("items") or [])

    paid, organic, paa, item_types, product_prices = [], [], 0, set(), []
    for it in items:
        t = it.get("type")
        item_types.add(t)
        if t == "paid":
            paid.append({"domain": _domain(it), "title": it.get("title"), "description": it.get("description")})
        elif t == "organic":
            organic.append({"domain": _domain(it), "url": it.get("url"), "title": it.get("title"),
                            "description": it.get("description"), "rank": it.get("rank_group")})
        elif t == "people_also_ask":
            paa += len(it.get("items") or [])
        elif t in ("popular_products", "shopping", "commercial_units"):
            product_prices += _product_prices(it)

    top10 = sorted(organic, key=lambda o: o.get("rank") or 999)[:10]
    marketplaces = sorted({o["domain"] for o in top10 if any(m in o["domain"] for m in MARKETPLACES)})
    informational = [
        o for o in top10
        if any(d in o["domain"] for d in INFORMATIONAL_DOMAINS) or INFORMATIONAL_TITLE.search(o.get("title") or "")
    ]
    # Prix : blocs produits structurés en priorité ; sinon extraction texte (bruitée).
    prices = list(product_prices)
    if not prices:
        for o in paid + top10:
            prices += extract_prices(f"{o.get('title') or ''} {o.get('description') or ''}")

    return {
        "n_paid": len(paid),
        "n_organic": len(organic),
        "paa_count": paa,
        "has_shopping": bool(item_types & {"shopping", "popular_products", "commercial_units"}),
        "marketplaces_top10": marketplaces,
        "marketplace_count": len(marketplaces),
        "informational_share": round(len(informational) / len(top10), 3) if top10 else None,
        "price_mentions": prices[:20],
        "price_median": sorted(prices)[len(prices) // 2] if prices else None,
        "top_domains": [o["domain"] for o in top10],
        "paid": paid,
        "organic": top10,
    }


# --------------------------------------------------------------------------
# Appels API
# --------------------------------------------------------------------------
def serp_snapshot(api: DataForSEO, keyword: str, country: str) -> tuple[dict, ApiResult]:
    s = get_settings()
    loc, lang = MARKETS[country]
    tasks = [{"keyword": keyword, "location_code": loc, "language_code": lang,
              "device": s.serp_device, "depth": s.serp_depth}]
    res = api.post(EP_SERP_ORGANIC, tasks, country)
    return parse_serp(res.data), res


def shopping_prices(api: DataForSEO, keyword: str, country: str) -> list[float]:
    loc, lang = MARKETS[country]
    res = api.post(EP_SERP_SHOPPING, [{"keyword": keyword, "location_code": loc, "language_code": lang}], country)
    prices = []
    for r in res.results():
        for it in r.get("items") or []:
            if isinstance(it.get("price"), (int, float)):
                prices.append(float(it["price"]))
    return prices


def run(api: DataForSEO, markets: list[str] | None = None) -> int:
    from app.bq import load_rows, query, utcnow

    s = get_settings()
    top = query(TOP_SQL, {"countries": list(markets or s.active_markets), "top_n": s.serp_top_n})
    if top.empty:
        log.info("serp.nothing_to_do")
        return 0
    kws = query(KEYWORDS_SQL, {"clusters": top["cluster_id"].tolist(), "k": s.serp_keywords_per_opportunity})
    recent = query(RECENT_SQL, {"days": s.serp_refresh_days})
    already = set(zip(recent["country_code"], recent["keyword"])) if not recent.empty else set()

    log.info("serp.plan", extra={
        "opportunities": len(top), "keywords": len(kws), "already_recent": len(already),
        "clusters_without_keywords": sorted(set(top["cluster_id"]) - set(kws["cluster_id"])) if not kws.empty
        else top["cluster_id"].tolist(),
    })
    if kws.empty:
        log.warning("serp.no_keywords", extra={"hint": "clusters sans top_keywords : relance --stage cluster"})
        return 0
    calls, written, skipped = 0, 0, 0
    for opp in top.to_dict("records"):
        country = opp["country_code"]
        for kw in kws[kws.cluster_id == opp["cluster_id"]]["keyword"].tolist():
            if (country, kw) in already:
                skipped += 1
                continue
            if calls >= s.serp_max_calls:
                log.warning("serp.max_calls_reached", extra={"calls": calls})
                return written
            summary, res = serp_snapshot(api, kw, country)
            calls += 1
            if s.serp_shopping and not api.exhausted:
                shop = shopping_prices(api, kw, country)
                summary["price_mentions"] = (summary["price_mentions"] + shop)[:40]
            row = {
                "opportunity_id": opp["opportunity_id"],
                "cluster_id": opp["cluster_id"],
                "keyword": kw,
                "country_code": country,
                **{k: v for k, v in summary.items() if k not in ("paid", "organic")},
                "paid_json": json.dumps(summary["paid"], ensure_ascii=False),
                "organic_json": json.dumps(summary["organic"], ensure_ascii=False),
                "run_id": api.run_id,
                "batch_id": res.batch_id,
                "raw_uri": res.raw_uri,
                "cost_usd": res.cost_usd,
                "source": "dataforseo",
                "endpoint": EP_SERP_ORGANIC,
                "data_kind": DATA_KIND_API_ESTIMATE,
                "observed_at": utcnow().isoformat(),
            }
            written += load_rows("serp_snapshots", [row])
    log.info("serp.done", extra={"calls": calls, "rows": written, "skipped_recent": skipped,
                                 "spent_usd": round(api.spent, 4)})
    return written


# --------------------------------------------------------------------------
# Retraitement des réponses brutes déjà payées (aucun appel API)
# --------------------------------------------------------------------------
REPROCESS_SQL = """
SELECT * FROM bod.serp_snapshots
WHERE raw_uri IS NOT NULL AND country_code IN UNNEST(@countries)
QUALIFY ROW_NUMBER() OVER (PARTITION BY raw_uri ORDER BY observed_at DESC) = 1
"""


def _read_raw(uri: str) -> dict:
    from app.bq import gcs_client

    bucket, _, path = uri.removeprefix("gs://").partition("/")
    blob = gcs_client().bucket(bucket).blob(path)
    return json.loads(blob.download_as_bytes(timeout=60).decode("utf-8"))


def reprocess(markets: list[str] | None = None) -> int:
    """Relit les JSON bruts de Cloud Storage et réécrit `bod.serp_snapshots`
    avec le parsing courant. Gratuit côté DataForSEO."""
    from app.bq import load_rows, query, run_script

    s = get_settings()
    old = query(REPROCESS_SQL, {"countries": list(markets or s.active_markets)})
    if old.empty:
        log.warning("serp.reprocess.nothing", extra={"hint": "aucun snapshot avec raw_uri"})
        return 0
    rows, failed = [], 0
    records = old.to_dict("records")
    log.info("serp.reprocess.start", extra={"files": len(records)})
    for i, r in enumerate(records, 1):
        log.info("serp.reprocess.file", extra={"n": f"{i}/{len(records)}", "keyword": r["keyword"]})
        try:
            summary = parse_serp(_read_raw(r["raw_uri"]))
        except Exception as exc:
            failed += 1
            log.warning("serp.reprocess.read_failed", extra={"raw_uri": r["raw_uri"], "error": str(exc)[:200]})
            continue
        rows.append({
            **{k: r[k] for k in ("opportunity_id", "cluster_id", "keyword", "country_code", "run_id",
                                 "batch_id", "raw_uri", "cost_usd", "endpoint", "data_kind", "observed_at")},
            **{k: v for k, v in summary.items() if k not in ("paid", "organic")},
            "paid_json": json.dumps(summary["paid"], ensure_ascii=False),
            "organic_json": json.dumps(summary["organic"], ensure_ascii=False),
            "source": "dataforseo:reparsed",
        })
    if rows:
        uris = ", ".join("'" + x["raw_uri"].replace("'", "") + "'" for x in rows)
        run_script(f"DELETE FROM bod.serp_snapshots WHERE raw_uri IN ({uris})")
        load_rows("serp_snapshots", rows)
    no_raw = query("SELECT COUNT(*) AS n FROM bod.serp_snapshots WHERE raw_uri IS NULL").iloc[0]["n"]
    log.info("serp.reprocess.done", extra={"rewritten": len(rows), "read_failed": failed,
                                           "snapshots_without_raw": int(no_raw)})
    return len(rows)
