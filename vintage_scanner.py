#!/usr/bin/env python3
"""Find underpriced PSA/TAG vintage Pokemon cards on eBay and email them.

Market prices come from PriceCharting (fetched fresh on every run). eBay listings
from ten WotC-era sets are matched to an exact PriceCharting product (set, name,
number, 1st Edition / Shadowless status) and kept only when the all-in price is
at least MIN_DISCOUNT below the PriceCharting price for the same grade.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import random
import re
import smtplib
import sys
import time
import unicodedata
from collections import Counter
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formatdate
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
from dotenv import load_dotenv
from PIL import Image

ROOT = Path(__file__).resolve().parent
EBAY_API = "https://api.ebay.com"
PC_BASE = "https://www.pricecharting.com"
PC_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; vintage-pokemon-deal-scanner)"}
CATEGORY_ID = "183454"  # Pokemon Individual Cards

# Defaults ("reasonable limits"); each can be overridden on the command line.
MIN_DISCOUNT = 10.0        # percent below PriceCharting required to qualify
SUSPICIOUS_DISCOUNT = 40.0  # more than this far below market => needs manual review, never listed as a deal
LOOKBACK_DAYS = 3          # only listings created this recently (daily job, with overlap)
PAGES_PER_QUERY = 2        # 100 results per page
MAX_PC_LOOKUPS = 400       # product-page fetches per run
PC_SLEEP = 0.5
MAX_EMAIL_CARDS = 20

# name -> (PriceCharting console slug, title regex, accepted "/NNN" set totals)
SETS: dict[str, tuple[str, str, set[int]]] = {
    "Base Set": ("pokemon-base-set", r"\bBASE(?:\s+SET)?\b(?!\s*(?:2|II)\b)", {102}),
    "Jungle": ("pokemon-jungle", r"\bJUNGLE\b", {64}),
    "Fossil": ("pokemon-fossil", r"\bFOSSIL\b", {62}),
    "Team Rocket": ("pokemon-team-rocket", r"\bTEAM\s+ROCKET\b(?!\s*S\b)", {82}),
    "Gym Heroes": ("pokemon-gym-heroes", r"\bGYM\s+HEROES\b", {132}),
    "Gym Challenge": ("pokemon-gym-challenge", r"\bGYM\s+CHALLENGE\b", {132}),
    "Neo Genesis": ("pokemon-neo-genesis", r"\bNEO\s+GENESIS\b", {111}),
    "Neo Discovery": ("pokemon-neo-discovery", r"\bNEO\s+DISCOVERY\b", {75}),
    "Neo Revelation": ("pokemon-neo-revelation", r"\bNEO\s+REVELATION\b", {64, 66}),
    "Neo Destiny": ("pokemon-neo-destiny", r"\bNEO\s+DESTINY\b", {105, 113}),
}
QUERY_SUFFIXES = ["", "1st edition", "holo"]
GRADERS = ["PSA", "TAG"]

# ---------------------------------------------------------------- title filters
SIGNED_RE = re.compile(r"\b(AUTO\w*|SIGNED|SIGNATURE|SIGNING|SIGN(?:ED)?\s+BY|INSCRIBED)\b", re.I)
LANG_RE = re.compile(r"\b(JAPANESE|JAPAN|JPN|JP|KOREAN|CHINESE|GERMAN|FRENCH|SPANISH|ITALIAN|DUTCH|PORTUGUESE|THAI|INDONESIAN|RUSSIAN|POLISH)\b", re.I)
NONCARD_RE = re.compile(r"\b(LOT|LOTS|BUNDLE|BOOSTER|SEALED|PROXY|CUSTOM|REPRINT|REPLICA|FAN\s*MADE|ORICA|COMPLETE\s+SET|MASTER\s+SET|SET\s+OF|BOX|PACK|TIN|DISPLAY|BINDER)\b", re.I)
MODERN_RE = re.compile(r"\b(CELEBRATIONS|CLASSIC\s+COLLECTION|EVOLUTIONS|SCARLET|VIOLET|SWORD|SHIELD|SUN\s*&\s*MOON|XY|SHINY\s+STAR|VMAX|VSTAR|PALDEA|OBSIDIAN|151|STELLAR|PRISMATIC|SURGING|TEMPORAL|DESTINED\s+RIVALS|ROCKET'?S|CRIMSON|SILVER\s+TEMPEST|BASE\s+SET\s+2|BASE\s+2|LEGENDARY\s+COLLECTION|EX\s+TEAM|FIRE\s*RED|SKYRIDGE|AQUAPOLIS|EXPEDITION)\b", re.I)
OTHER_GRADERS_RE = re.compile(r"\b(CGC|BGS|BECKETT|SGC|ACE|ARS|GMA|HGA|CSG|PCA|MNT|AGS|PGS|KSA|ISA|GRADED\s+BY\s+(?:CGC|BGS|SGC))\b", re.I)
GRADE_RE = re.compile(r"\b(PSA|TAG)\s*(?:#|NO\.?)?\s*(?:GEM\s*(?:MINT|MT)|MINT|NM[\s-]*MT|NEAR\s+MINT|PRISTINE)?\s*[-:]?\s*(\d{1,2}(?:\.\d)?)\b", re.I)
ALLOWED_GRADES = {"7", "8", "9", "9.5", "10"}


def norm(text: str) -> str:
    """Upper-case, accent-free, alphanumerics and single spaces only."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[’`´]", "'", text)
    text = re.sub(r"'S\b", "S", text.upper())
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9]+", " ", text)).strip()


def parse_grade(title: str) -> tuple[str | None, str | None, str]:
    """Return (company, grade, reject_reason). Requires one unambiguous PSA/TAG grade."""
    if OTHER_GRADERS_RE.search(title):
        return None, None, "grader"
    found = {(m.group(1).upper(), m.group(2)) for m in GRADE_RE.finditer(title)}
    if len(found) != 1:
        return None, None, "grader" if not found else "grade_ambiguous"
    company, grade = next(iter(found))
    if grade not in ALLOWED_GRADES or (company == "PSA" and grade == "9.5"):
        return None, None, "grade"
    return company, grade, ""


def parse_numbers(title: str) -> tuple[str | None, int | None]:
    """Card number and (optionally) set total, e.g. '4/102', '#4', '004/102'."""
    m = re.search(r"(?<![\d/])(\d{1,3})\s*/\s*(\d{2,3})(?!\d)", title)
    if m:
        return str(int(m.group(1))), int(m.group(2))
    m = re.search(r"(?:#|\bNO\.?\s*)\s*(\d{1,3})\b", title, re.I)
    if m:
        return str(int(m.group(1))), None
    return None, None


# ---------------------------------------------------------------- PriceCharting
def pc_get(url: str, **kw: Any) -> requests.Response:
    for attempt in range(3):
        resp = requests.get(url, headers=PC_HEADERS, timeout=30, **kw)
        if resp.status_code in (429, 503):
            time.sleep(5 * (attempt + 1))
            continue
        resp.raise_for_status()
        return resp
    resp.raise_for_status()
    return resp


class Product:
    __slots__ = ("pid", "url", "name", "number", "tags", "set")

    def __init__(self, set_name: str, console: str, product_name: str, uri: str, pid: str):
        self.set = set_name
        self.pid = pid
        self.url = f"{PC_BASE}/game/{console}/{uri}"
        product_name = html.unescape(product_name)
        m = re.match(r"^(.*?)\s*((?:\[[^\]]*\]\s*)*)#(\S+)\s*$", product_name)
        self.name = (m.group(1) if m else product_name).strip()
        self.tags = [norm(t) for t in re.findall(r"\[([^\]]*)\]", m.group(2))] if m else []
        self.number = str(int(m.group(3))) if m and m.group(3).isdigit() else (m.group(3) if m else "")


def load_catalog(set_name: str, console: str) -> list[Product]:
    """Every numbered card product in a PriceCharting set (sealed products dropped)."""
    products: list[Product] = []
    cursor = 0
    while True:
        data = pc_get(f"{PC_BASE}/console/{console}", params={"cursor": cursor, "format": "json"}).json()
        batch = data.get("products") or []
        for p in batch:
            if re.search(r"#\S+\s*$", p.get("productName", "")):
                products.append(Product(set_name, console, p["productName"], p["productUri"], str(p["id"])))
        nxt = data.get("cursor")
        if not batch or not nxt or int(nxt) <= cursor:
            break
        cursor = int(nxt)
        time.sleep(PC_SLEEP)
    return products


def parse_price_table(page: str) -> dict[str, float]:
    i = page.find('id="full-prices"')
    if i < 0:
        return {}
    section = page[i:]
    end = section.find("</div>")
    prices: dict[str, float] = {}
    for label, value in re.findall(r"<td>([^<]+)</td>\s*<td class=\"price js-price\">\s*([^<]*?)\s*</td>", section[:end]):
        m = re.fullmatch(r"\$([\d,]+(?:\.\d+)?)", value.strip())
        if m:
            prices[label.strip()] = float(m.group(1).replace(",", ""))
    return prices


def required_label(company: str, grade: str) -> str:
    if grade == "10":
        return f"{company} 10"  # "PSA 10" / "TAG 10": never substituted for each other
    return f"Grade {grade}"


def match_product(title: str, set_name: str, catalog: list[Product]) -> tuple[Product | None, str]:
    """Match a listing title to exactly one PriceCharting product, or say why not."""
    t = norm(title)
    names = {p.name for p in catalog}
    hits = [n for n in names if re.search(rf"(?<![A-Z0-9]){re.escape(norm(n))}(?![A-Z0-9])", t)]
    if not hits:
        return None, "no_match"
    longest = max(len(norm(n)) for n in hits)
    top = {n for n in hits if len(norm(n)) == longest}
    # A shorter hit contained in a longer one (Charizard vs Dark Charizard) is fine; two unrelated names are not.
    if len(top) > 1:
        return None, "ambiguous"
    name = next(iter(top))
    cands = [p for p in catalog if p.name == name]
    number, _ = parse_numbers(title)
    if number is not None:
        cands = [p for p in cands if p.number == number]
        if not cands:
            return None, "identity"
    # Edition / variant tags must be evidenced by the title; untagged products need no tag words.
    title_1st = bool(re.search(r"\b(1ST|FIRST)\s*(ED|EDITION)?\b|\bFIRST\s+ED", title, re.I))
    title_shadowless = bool(re.search(r"SHADOW\s*LESS", title, re.I))
    title_unlimited = bool(re.search(r"\bUNLIMITED\b", title, re.I))
    kept = []
    for p in cands:
        ok = True
        for tag in p.tags:
            tag_words = tag.replace("1ST EDITION", "").split()
            if "1ST EDITION" in tag and not title_1st:
                ok = False
            if "SHADOWLESS" in tag and not title_shadowless:
                ok = False
            rest = [w for w in tag_words if w not in {"SHADOWLESS"}]
            if rest and not all(w in t.split() for w in rest):
                ok = False
        if not p.tags and (title_1st or title_shadowless):
            ok = False  # title claims a version this product is not
        if not p.tags:
            # Title names a special variant (Red Cheeks, error, stamp...) that exists as its own product.
            for sib in (q for q in cands if q.tags):
                extra = [w for w in " ".join(sib.tags).split() if w not in {"1ST", "EDITION", "SHADOWLESS", "1999", "2000"}]
                if extra and all(w in t.split() for w in extra):
                    ok = False
        if ok:
            kept.append(p)
    if not kept:
        return None, "identity"
    if len(kept) > 1:
        return None, "ambiguous"
    product = kept[0]
    if (not product.tags and set_name == "Base Set" and not title_unlimited
            and any(p.number == product.number and any("SHADOWLESS" in x for x in p.tags) for p in catalog)):
        return None, "ambiguous"  # unlimited vs shadowless cannot be told apart from this title
    return product, ""


# ---------------------------------------------------------------- eBay
def ebay_token(client_id: str, client_secret: str) -> str:
    resp = requests.post(
        f"{EBAY_API}/identity/v1/oauth2/token",
        auth=(client_id, client_secret),
        data={"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def search_ebay(token: str, query: str, cutoff: datetime, pages: int, zip_code: str) -> list[dict[str, Any]]:
    headers = {"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": "EBAY_US", "Accept": "application/json"}
    if zip_code:
        headers["X-EBAY-C-ENDUSERCTX"] = "contextualLocation=" + quote(f"country=US,zip={zip_code}", safe="")
    out: list[dict[str, Any]] = []
    for page in range(pages):
        resp = requests.get(
            f"{EBAY_API}/buy/browse/v1/item_summary/search", headers=headers, timeout=30,
            params={"q": query, "category_ids": CATEGORY_ID, "limit": 100, "offset": page * 100,
                    "sort": "newlyListed", "filter": "buyingOptions:{FIXED_PRICE}"},
        )
        if resp.status_code == 429:
            raise RuntimeError("eBay rate limit (429) hit")
        resp.raise_for_status()
        batch = resp.json().get("itemSummaries") or []
        for item in batch:
            created = item.get("itemCreationDate")
            try:
                when = datetime.fromisoformat(created.replace("Z", "+00:00")) if created else None
            except ValueError:
                when = None
            if when is not None and when < cutoff:
                return out  # sorted newest first: everything after this is older
            out.append(item)
        if len(batch) < 100:
            break
    return out


def total_price(item: dict[str, Any]) -> tuple[float | None, bool]:
    """(price + shipping, shipping_known). Non-USD listings return None."""
    price = item.get("price") or {}
    if price.get("currency", "USD") != "USD" or price.get("value") is None:
        return None, False
    base = float(price["value"])
    options = item.get("shippingOptions") or []
    if options:
        cost = (options[0].get("shippingCost") or {}).get("value")
        if cost is not None:
            return base + float(cost), True
    return base, False


# ---------------------------------------------------------------- listing-detail verification
# Descriptions often carry the seller's store menu ("Autographs" category), so match only the past participle.
SIGNED_DESC_RE = re.compile(r"\b(AUTOGRAPHED|HAND[\s-]?SIGNED|SIGNED(?:\s+BY)?)\b", re.I)
FLAG_RE = re.compile(r"\b(ALTERED|COUNTERFEIT|FAKE|REPRINT|PROXY|REPLICA|CUSTOM\s+CARD)\b", re.I)
NEGATION_RE = re.compile(r"(?:\bNOT|\bNO|\bNON|\bNEVER|\bWITHOUT|\bUN)[\s-]*$", re.I)


def strip_html(text: str) -> str:
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", text))).strip()


def has_flag(rx: re.Pattern, text: str) -> bool:
    """True if rx matches and the match is not negated ("not signed", "non-japanese")."""
    return any(not NEGATION_RE.search(text[max(0, m.start() - 12):m.start()]) for m in rx.finditer(text))


def aspects_of(details: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for a in details.get("localizedAspects") or []:
        if a.get("name") and a.get("value"):
            out[norm(a["name"])] = str(a["value"])
    for d in details.get("conditionDescriptors") or []:
        vals = " ".join(str(v.get("content", "")) for v in d.get("values") or [])
        if d.get("name") and vals:
            out.setdefault(norm(d["name"]), vals)
    return out


def card_numbers(text: str, valid_totals: set[int]) -> set[str]:
    """Card numbers a text asserts: 'n/total' with a plausible total, '#n', 'Card Number: n'."""
    found = {str(int(m.group(1))) for m in re.finditer(r"(?<![\d/])(\d{1,3})\s*/\s*(\d{2,3})(?!\d)", text)
             if int(m.group(2)) in valid_totals}
    found |= {str(int(m)) for m in re.findall(r"(?:#|\bCARD\s*(?:NUMBER|NO\.?|#)\s*:?)\s*(\d{1,3})\b", text, re.I)}
    return found


def verify_details(token: str, cand: dict[str, Any], zip_code: str) -> str:
    """Check the listing's description and item specifics against what we matched.

    Returns "" when the listing passes, else a stats key. The description can only
    reject a listing or confirm its card number; it never establishes the set."""
    item, product = cand["item"], cand["product"]

    def fail(key: str, why: str) -> str:
        cand["reject_detail"] = why
        return key
    headers = {"Authorization": f"Bearer {token}", "X-EBAY-C-MARKETPLACE-ID": "EBAY_US", "Accept": "application/json"}
    if zip_code:
        headers["X-EBAY-C-ENDUSERCTX"] = "contextualLocation=" + quote(f"country=US,zip={zip_code}", safe="")
    try:
        resp = requests.get(f"{EBAY_API}/buy/browse/v1/item/{quote(item['itemId'], safe='')}", headers=headers, timeout=30)
        resp.raise_for_status()
        details = resp.json()
    except (requests.RequestException, ValueError, KeyError):
        return "detail_unavailable"
    text = strip_html(details.get("description", "") + " " + details.get("shortDescription", ""))
    aspects = aspects_of(details)
    totals = SETS[cand["set"]][2]

    # Things that disqualify the listing outright.
    for rx in (SIGNED_DESC_RE, LANG_RE, FLAG_RE):
        if has_flag(rx, text):
            m = next(m for m in rx.finditer(text) if not NEGATION_RE.search(text[max(0, m.start() - 12):m.start()]))
            return fail("rejected_description", f"description has '{text[max(0, m.start() - 40):m.end() + 40]}'")
    lang = aspects.get("LANGUAGE", "")
    if lang and "ENGLISH" not in norm(lang):
        return fail("rejected_description", f"language specific = {lang}")

    # Item specifics must agree with the title-derived identity wherever eBay provides them.
    set_aspect = aspects.get("SET", "")
    if set_aspect and not re.search(SETS[cand["set"]][1], set_aspect, re.I):
        return fail("failed_identity", f"Set specific = {set_aspect}")
    grader = next((v for k, v in aspects.items() if "GRADER" in k), "")
    if grader and cand["company"] not in norm(grader).split() and cand["company"] not in grader.upper():
        return fail("failed_identity", f"Grader specific = {grader}")
    grade = next((v for k, v in aspects.items() if k == "GRADE"), "")
    if grade:
        nums = re.findall(r"\d{1,2}(?:\.\d)?", grade)
        if nums and nums[-1] != cand["grade"]:
            return fail("failed_identity", f"Grade specific = {grade}")
    edition = norm(aspects.get("EDITION", ""))
    if edition:
        first = "1ST" in edition or "FIRST" in edition
        if first != any("1ST EDITION" in t for t in product.tags):
            return fail("failed_identity", f"Edition specific = {aspects.get('EDITION')} vs product tags {product.tags}")

    # The card number must appear in the title, specifics or description and agree with the product.
    in_title, _ = parse_numbers(item.get("title", ""))
    claimed = card_numbers(text + " " + aspects.get("CARD NUMBER", "") + " " + aspects.get("NUMBER", ""), totals)
    if aspects.get("CARD NUMBER"):
        claimed |= {str(int(n)) for n in re.findall(r"\d+", aspects["CARD NUMBER"].split("/")[0])}
    if in_title is not None:
        claimed.add(in_title)
    if not claimed:
        return "no_card_number"
    stated = {str(int(m.group(1))) for m in re.finditer(r"(?<![\d/])(\d{1,3})\s*/\s*(\d{2,3})(?!\d)", text)
              if int(m.group(2)) in totals}
    if stated and product.number not in stated:
        return fail("failed_identity", f"description numbers {sorted(stated)} vs product #{product.number}")
    if product.number not in claimed:
        return fail("failed_identity", f"numbers found {sorted(claimed)} vs product #{product.number}")
    cand["number_source"] = "title" if in_title is not None else "description/item specifics"
    return ""


# ---------------------------------------------------------------- scan
def classify(item: dict[str, Any], stats: Counter) -> dict[str, Any] | None:
    """Apply every title-only filter. Returns a candidate dict or None (counted in stats)."""
    title = item.get("title", "")
    if SIGNED_RE.search(title):
        stats["rejected_signed"] += 1
        return None
    if LANG_RE.search(title):
        stats["rejected_language"] += 1
        return None
    if NONCARD_RE.search(title):
        stats["rejected_lot_sealed_proxy"] += 1
        return None
    if MODERN_RE.search(title):
        stats["rejected_set_conflict"] += 1
        return None
    company, grade, reason = parse_grade(title)
    if reason:
        stats["rejected_grader_or_grade"] += 1
        return None
    sets = [s for s, (_, rx, _) in SETS.items() if re.search(rx, title, re.I)]
    if len(sets) != 1:
        stats["rejected_set_id"] += 1
        return None
    set_name = sets[0]
    _, total = parse_numbers(title)
    if total is not None and total not in SETS[set_name][2]:
        stats["rejected_set_conflict"] += 1
        return None
    price, ship_known = total_price(item)
    if price is None or price <= 0:
        stats["rejected_no_price"] += 1
        return None
    return {"item": item, "title": title, "company": company, "grade": grade, "set": set_name,
            "price": price, "ship_known": ship_known}


def run_scan(args: argparse.Namespace, log) -> tuple[list[dict], list[dict], Counter]:
    stats: Counter = Counter()
    cutoff = datetime.now(timezone.utc) - timedelta(days=args.lookback_days)
    token = ebay_token(os.environ["EBAY_CLIENT_ID"], os.environ["EBAY_CLIENT_SECRET"])
    zip_code = os.getenv("EBAY_ZIP_CODE", "")

    sets = [s for s in SETS if not args.only_sets or s in args.only_sets]
    unique: dict[str, dict[str, Any]] = {}
    for set_name in sets:
        for grader in GRADERS:
            for suffix in QUERY_SUFFIXES:
                q = " ".join(x for x in ["pokemon", set_name.lower(), suffix, grader] if x)
                for item in search_ebay(token, q, cutoff, args.pages, zip_code):
                    stats["retrieved_total"] += 1
                    iid = item.get("itemId")
                    if iid in unique:
                        stats["duplicates_removed"] += 1
                    elif iid:
                        unique[iid] = item
        log(f"searched {set_name}: {len(unique)} unique listings so far")
    stats["unique_listings"] = len(unique)

    candidates = [c for c in (classify(i, stats) for i in unique.values()) if c]
    stats["candidates"] = len(candidates)
    log(f"{len(candidates)} candidates passed title filters")
    random.shuffle(candidates)

    catalogs: dict[str, list[Product]] = {}
    for set_name in {c["set"] for c in candidates}:
        catalogs[set_name] = load_catalog(set_name, SETS[set_name][0])
        log(f"PriceCharting catalog {set_name}: {len(catalogs[set_name])} products")
        time.sleep(PC_SLEEP)

    price_cache: dict[str, dict[str, float]] = {}
    deals: list[dict] = []
    review: list[dict] = []
    for cand in candidates:
        product, why = match_product(cand["title"], cand["set"], catalogs[cand["set"]])
        stats["pc_match_attempted"] += 1
        if product is None:
            stats[{"no_match": "no_pc_match", "ambiguous": "ambiguous_pc_match"}.get(why, "failed_identity")] += 1
            continue
        if product.url not in price_cache:
            if stats["pc_lookups"] >= args.max_lookups:
                stats["skipped_lookup_budget"] += 1
                continue
            time.sleep(PC_SLEEP)
            price_cache[product.url] = parse_price_table(pc_get(product.url).text)
            stats["pc_lookups"] += 1
            if stats["pc_lookups"] % 100 == 0:
                log(f"{stats['pc_lookups']} PriceCharting lookups, {len(deals)} deals, budget left {args.max_lookups - stats['pc_lookups']}")
        market = price_cache[product.url].get(required_label(cand["company"], cand["grade"]))
        if not market:
            stats["no_price_for_grade"] += 1
            continue
        discount = (market - cand["price"]) / market * 100
        cand.update(product=product, market=market, discount=discount)
        if discount < args.min_discount:
            stats["not_below_market"] += 1
        elif discount > args.suspicious:
            stats["suspicious_discount"] += 1
            review.append(cand)
        else:
            deals.append(cand)
    deals.sort(key=lambda c: -c["discount"])
    review.sort(key=lambda c: -c["discount"])
    # Only listings that passed set matching and the discount test get the (costlier) detail check.
    verified: list[dict] = []
    stats["passed_discount"] = len(deals)
    for cand in deals:
        if len(verified) >= MAX_EMAIL_CARDS:
            break
        stats["detail_checked"] += 1
        reason = verify_details(token, cand, zip_code)
        if reason:
            stats[STAGE3_KEYS.get(reason, reason)] += 1
            log(f"detail check rejected ({reason}: {cand.get('reject_detail', '')}): {cand['title']}")
        else:
            verified.append(cand)
    stats["d_unchecked"] = len(deals) - stats["detail_checked"]
    stats["qualifying"] = len(verified)
    return verified, review[:10], stats


# ---------------------------------------------------------------- email
# Footer funnel: each stage's lines add up to its total. Activity counts are listed separately.
FUNNEL = [
    ("Stage 1 - eBay listings -> candidates", "unique_listings", "Unique listings", [
        ("rejected_signed", "signed/autographed"), ("rejected_language", "non-English"),
        ("rejected_lot_sealed_proxy", "lot/sealed/proxy"), ("rejected_grader_or_grade", "grader/grade not accepted"),
        ("rejected_set_id", "set not identified"), ("rejected_set_conflict", "conflicting/modern set"),
        ("rejected_no_price", "no usable price"), ("candidates", "candidates kept")]),
    ("Stage 2 - candidates -> PriceCharting price check", "candidates", "Candidates", [
        ("no_pc_match", "no PriceCharting match"), ("ambiguous_pc_match", "ambiguous PriceCharting match"),
        ("failed_identity", "failed identity verification"), ("no_price_for_grade", "no price for required grade"),
        ("skipped_lookup_budget", "skipped (lookup budget)"), ("not_below_market", "not far enough below market"),
        ("suspicious_discount", "held for review (too cheap)"), ("passed_discount", "passed to listing check")]),
    ("Stage 3 - listing description/specifics check", "passed_discount", "Listings passed to check", [
        ("d_identity", "specifics or card number mismatch"), ("d_description", "description red flag or non-English"),
        ("d_no_number", "no card number found"), ("d_unavailable", "listing page unavailable"),
        ("d_unchecked", "not checked (email already full)"), ("qualifying", "qualifying cards")]),
]
ACTIVITY = [("retrieved_total", "eBay results retrieved"), ("duplicates_removed", "duplicates removed"),
            ("pc_lookups", "PriceCharting product pages fetched")]
STAGE3_KEYS = {"failed_identity": "d_identity", "rejected_description": "d_description",
               "no_card_number": "d_no_number", "detail_unavailable": "d_unavailable"}


def stats_text(stats: Counter) -> str:
    lines = ["activity: " + ", ".join(f"{label} {stats[k]}" for k, label in ACTIVITY)]
    for title, total_key, total_label, rows in FUNNEL:
        lines.append(f"{title}: {total_label} {stats[total_key]} = " + " + ".join(f"{label} {stats[k]}" for k, label in rows))
    return "\n".join(lines)


def stats_html(stats: Counter) -> str:
    out = ["<p style='font-size:11px;color:#555;margin:2px 0'><b>Activity:</b> " +
           " &middot; ".join(f"{html.escape(label)}: {stats[k]}" for k, label in ACTIVITY) + "</p>"]
    for title, total_key, total_label, rows in FUNNEL:
        out.append(f"<p style='font-size:11px;color:#555;margin:2px 0'><b>{html.escape(title)}</b> &mdash; "
                   f"{total_label}: {stats[total_key]} = " +
                   " + ".join(f"{html.escape(label)}: {stats[k]}" for k, label in rows) + "</p>")
    return "".join(out)


def fetch_photo(url: str) -> bytes | None:
    for candidate in (re.sub(r"s-l\d+", "s-l1600", url), re.sub(r"s-l\d+", "s-l500", url), url):
        try:
            resp = requests.get(candidate, timeout=20)
            resp.raise_for_status()
            with Image.open(BytesIO(resp.content)) as img:
                if img.width > 1200:
                    img = img.resize((1200, round(img.height * 1200 / img.width)))
                if img.mode not in ("RGB", "L"):
                    img = img.convert("RGB")
                out = BytesIO()
                img.save(out, format="JPEG", quality=85)
                return out.getvalue()
        except (requests.RequestException, OSError, ValueError):
            continue
    return None


def build_email(deals: list[dict], review: list[dict], stats: Counter, args: argparse.Namespace,
                error: str = "") -> EmailMessage:
    e = html.escape
    today = datetime.now().strftime("%B %d, %Y")
    msg = EmailMessage()
    msg["Subject"] = f"Underpriced PSA & TAG Pokemon Cards - {today}"
    msg["From"] = os.environ.get("SMTP_FROM", "")
    msg["To"] = args.email_to
    msg["Date"] = formatdate(localtime=True)
    parts = ["<html><body style='font-family:Arial,sans-serif'>",
             f"<h2>Underpriced PSA &amp; TAG vintage Pokemon cards</h2>",
             f"<p>Scan completed {today}. {stats['unique_listings']} unique eBay listings checked, "
             f"{stats['candidates']} candidates evaluated, {stats['pc_lookups']} PriceCharting lookups, "
             f"<b>{len(deals)} qualifying</b> (at least {args.min_discount:g}% below market, listed in the last {args.lookback_days} days).</p>"]
    if error:
        parts.append(f"<p style='color:#b00'><b>The scan did not finish:</b> {e(error)}. Results below are only those verified before the failure.</p>")
    if not deals:
        parts.append("<p>No qualifying opportunities were found.</p>")
    images: list[tuple[bytes, str]] = []
    parts.append("<table width='100%' style='max-width:640px' cellpadding='0' cellspacing='0'>")
    for i, d in enumerate(deals):
        item, cid = d["item"], f"card{i}@vintage-scanner"
        photo_url = (item.get("image") or {}).get("imageUrl", "")
        data = fetch_photo(photo_url) if photo_url else None
        img_html = ""
        if data:
            images.append((data, cid))
            img_html = f"<img src='cid:{cid}' style='width:100%;max-width:600px;height:auto' alt='listing photo'>"
        ship = "" if d["ship_known"] else " (shipping not confirmed)"
        parts.append(
            f"<tr><td style='padding:16px 0;border-top:1px solid #ccc'>{img_html}"
            f"<h3 style='margin:8px 0'>{e(d['title'])}</h3>"
            f"<p style='margin:4px 0'>Card number verified in {d.get('number_source','title')}.</p><p style='margin:4px 0'>{d['company']} {d['grade']} &middot; {e(d['set'])} &middot; {e(d['product'].name)} #{e(d['product'].number)}</p>"
            f"<p style='margin:4px 0'>eBay price: <b>${d['price']:,.2f}</b>{ship} &middot; PriceCharting: <b>${d['market']:,.2f}</b> &middot; "
            f"<b style='color:#080'>{d['discount']:.1f}% below market</b></p>"
            f"<p style='margin:4px 0;font-size:12px'>eBay: {e(item.get('itemWebUrl', ''))}<br>PriceCharting: {e(d['product'].url)}</p></td></tr>")
    parts.append("</table>")
    if review:
        parts.append("<h3>Held for manual review (more than "
                     f"{args.suspicious:g}% below market: possible fake, damaged, or wrong version)</h3><ul style='font-size:12px'>")
        for d in review:
            parts.append(f"<li>{e(d['title'])} &mdash; ${d['price']:,.2f} vs ${d['market']:,.2f} ({d['discount']:.0f}% below) {e(d['item'].get('itemWebUrl', ''))}</li>")
        parts.append("</ul>")
    parts.append("<hr>" + stats_html(stats) + "<p style='font-size:11px;color:#555'>PriceCharting values are reference estimates, not guaranteed resale prices. "
                 "Titles are matched automatically; always check the photos and listing before buying.</p></body></html>")
    msg.set_content(f"{len(deals)} qualifying cards. Open in an HTML-capable mail client.")
    msg.add_alternative("".join(parts), subtype="html")
    body = msg.get_body(preferencelist=("html",))
    for data, cid in images:
        body.add_related(data, maintype="image", subtype="jpeg", cid=f"<{cid}>")
    return msg


def send(msg: EmailMessage) -> None:
    host, port = os.environ["SMTP_HOST"], int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USERNAME", "").strip() or os.environ["SMTP_FROM"].strip()
    password = os.getenv("SMTP_PASSWORD", "")
    for attempt in (1, 2):
        try:
            if os.getenv("SMTP_USE_SSL", "false").lower() in {"1", "true", "yes"}:
                server = smtplib.SMTP_SSL(host, port, timeout=30)
            else:
                server = smtplib.SMTP(host, port, timeout=30)
                server.starttls()
            with server:
                server.login(user, password)
                server.send_message(msg)
            return
        except (smtplib.SMTPException, OSError):
            if attempt == 2:
                raise
            time.sleep(5)


def main() -> int:
    load_dotenv(ROOT / ".env")
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--send-email", action="store_true")
    ap.add_argument("--dry-run", action="store_true", help="write scan_preview.eml instead of sending")
    ap.add_argument("--email-to", default=os.getenv("EMAIL_TO", ""))
    ap.add_argument("--min-discount", type=float, default=MIN_DISCOUNT)
    ap.add_argument("--suspicious", type=float, default=SUSPICIOUS_DISCOUNT)
    ap.add_argument("--lookback-days", type=float, default=LOOKBACK_DAYS)
    ap.add_argument("--pages", type=int, default=PAGES_PER_QUERY)
    ap.add_argument("--max-lookups", type=int, default=MAX_PC_LOOKUPS)
    ap.add_argument("--only-sets", nargs="*", help="limit to these set names (for testing)")
    args = ap.parse_args()
    if not os.getenv("EBAY_CLIENT_ID") or not os.getenv("EBAY_CLIENT_SECRET"):
        print("Missing EBAY_CLIENT_ID / EBAY_CLIENT_SECRET", file=sys.stderr)
        return 2

    def log(m: str) -> None:
        print(f"[{datetime.now():%H:%M:%S}] {m}", flush=True)

    deals: list[dict] = []
    review: list[dict] = []
    stats: Counter = Counter()
    error = ""
    try:
        deals, review, stats = run_scan(args, log)
    except Exception as exc:  # report and still send whatever was verified
        error = f"{type(exc).__name__}: {exc}"
        print(f"Scan failed: {error}", file=sys.stderr)
    log("\n" + stats_text(stats))
    for d in deals:
        log(f"DEAL {d['discount']:.1f}% {d['company']} {d['grade']} ${d['price']:.2f} vs ${d['market']:.2f} {d['title']} {d['item'].get('itemWebUrl')}")
    for d in review:
        log(f"REVIEW {d['discount']:.1f}% ${d['price']:.2f} vs ${d['market']:.2f} {d['title']}")
    if args.send_email or args.dry_run:
        msg = build_email(deals, review, stats, args, error)
        if args.dry_run:
            Path(ROOT / "scan_preview.eml").write_bytes(bytes(msg))
            log("wrote scan_preview.eml")
        else:
            send(msg)
            log(f"email submitted to SMTP for {args.email_to}")
    return 1 if error else 0


if __name__ == "__main__":
    raise SystemExit(main())
