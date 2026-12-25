"""
Enrich and optionally sync subtitles data from the Stremio addons:
  - MSone: https://addon.malayalamsubtitles.org
  - Team GOAT + Movie Mirror: https://malayalam-subs.onrender.com

What this script does:
  1. Fetches catalog pages from both addons (concurrently, with retries).
  2. Matches addon entries to existing items in data/subtitles.json using:
     - Exact normalized source_url (from GOAT/MM addon descriptions)
     - IMDb ID (tt...) extracted from imdb_id / imdb_url
     - Normalized English title (+ year fallback) per source_site
  3. Enriches matched entries with:
     - thumbnail_url (upgrades empty, telesco.pe, or missing posters; uses addon poster)
     - backdrop_url (MSone full-res background)
     - imdb_id (tt...) and imdb_url
     - imdb_rating (when missing)
     - genres (fills empty genres, e.g. Movie Mirror, and adds K-Drama / festival tags)
     - year (when missing)
     - movie_language (extracted from Team GOAT addon footer when missing)
     - description (when missing or empty)
  4. Optionally adds genuinely new releases present in the addons (default: enabled).

Usage:
  python enrich_from_addons.py --full               # Scan all catalog pages from both addons
  python enrich_from_addons.py --pages 3            # Scan first 3 pages per catalog (fast incremental)
  python enrich_from_addons.py --no-add-new --full  # Only enrich existing items
"""

import argparse
import concurrent.futures
import json
import logging
import os
import re
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urlparse
from urllib.request import Request, urlopen

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("addon_enricher")

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")
MSONE_ADDON_BASE = "https://addon.malayalamsubtitles.org"
GOAT_MM_ADDON_BASE = "https://malayalam-subs.onrender.com"
MALAYALAMSUB_CATALOG_JS = "https://malayalamsub.com/assets/catalog.js"

# Catalog definitions: (base_url, type, catalog_id, source_site, page_size, extra_genre_tag)
CATALOG_SPECS: List[Tuple[str, str, str, str, int, Optional[str]]] = [
    (MSONE_ADDON_BASE, "movie", "msone-movies", "msone", 20, None),
    (MSONE_ADDON_BASE, "series", "msone-series", "msone", 20, None),
    (MSONE_ADDON_BASE, "series", "msone-kdrama", "msone", 20, "K-Drama"),
    (GOAT_MM_ADDON_BASE, "movie", "goat-latest", "teamgoat", 24, None),
    (GOAT_MM_ADDON_BASE, "movie", "goat-movies", "teamgoat", 24, None),
    (GOAT_MM_ADDON_BASE, "series", "goat-series", "teamgoat", 24, None),
    (GOAT_MM_ADDON_BASE, "movie", "goat-festivals", "teamgoat", 24, None),
    (GOAT_MM_ADDON_BASE, "movie", "mm-latest", "moviemirror", 24, None),
    (GOAT_MM_ADDON_BASE, "movie", "mm-movies", "moviemirror", 24, None),
    (GOAT_MM_ADDON_BASE, "series", "mm-series", "moviemirror", 24, None),
    (GOAT_MM_ADDON_BASE, "movie", "msub-latest", "malayalamsub", 24, None),
    (GOAT_MM_ADDON_BASE, "movie", "msub-movies", "malayalamsub", 24, None),
    (GOAT_MM_ADDON_BASE, "series", "msub-series", "malayalamsub", 24, None),
]

# Human-translated primary sources always take priority over AI-translated malayalamsub.
HUMAN_SOURCES = {"msone", "teamgoat", "moviemirror"}

MALAYALAM_LANG_MAP = {
    "ഇംഗ്ലീഷ്": "English",
    "കൊറിയൻ": "Korean",
    "ഹിന്ദി": "Hindi",
    "ജാപ്പനീസ്": "Japanese",
    "ഫ്രഞ്ച്": "French",
    "സ്പാനിഷ്": "Spanish",
    "ജർമൻ": "German",
    "ചൈനീസ്": "Chinese",
    "മാൻഡറിൻ": "Mandarin",
    "തായ്": "Thai",
    "ഇറ്റാലിയൻ": "Italian",
    "തുർക്കിഷ്": "Turkish",
    "മലയാളം": "Malayalam",
    "തമിഴ്": "Tamil",
    "തെലുഗ്": "Telugu",
    "കന്നഡ": "Kannada",
    "ബംഗാളി": "Bengali",
    "മറാത്തി": "Marathi",
    "റഷ്യൻ": "Russian",
    "പോർച്ചുഗീസ്": "Portuguese",
    "ഡാനിഷ്": "Danish",
    "സ്വീഡിഷ്": "Swedish",
    "നോർവീജിയൻ": "Norwegian",
    "ഡച്ച്": "Dutch",
    "പോളിഷ്": "Polish",
    "അറബിക്": "Arabic",
    "പേർഷ്യൻ": "Persian",
    "ഇന്തോനേഷ്യൻ": "Indonesian",
}


def fetch_json(url: str, timeout: int = 25, retries: int = 2) -> Optional[Dict[str, Any]]:
    """Fetch JSON from an addon URL with retries."""
    for attempt in range(retries + 1):
        try:
            req = Request(
                url,
                headers={
                    "User-Agent": "MalayalamSubsEnricher/1.0",
                    "Accept": "application/json",
                },
            )
            with urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
            else:
                logger.warning("Failed to fetch %s: %s", url, exc)
    return None


def fetch_malayalamsub_dates(timeout: int = 20) -> Dict[str, str]:
    """
    Fetch real subtitle added dates ('a': 'YYYY-MM-DD') from malayalamsub.com/assets/catalog.js.
    Returns a mapping of slug -> YYYY-MM-DD. Returns {} gracefully on any error.
    """
    try:
        req = Request(
            MALAYALAMSUB_CATALOG_JS,
            headers={"User-Agent": "MalayalamSubsEnricher/1.0"},
        )
        with urlopen(req, timeout=timeout) as resp:
            js = resp.read().decode("utf-8", errors="replace")
        match = re.search(r"window\.MS_CATALOG\s*=\s*(\[.*\]);", js, re.S)
        if not match:
            logger.warning("Could not locate MS_CATALOG in malayalamsub catalog.js")
            return {}
        catalog = json.loads(match.group(1))
        dates: Dict[str, str] = {}
        for item in catalog:
            slug = (item.get("s") or "").strip()
            added = (item.get("a") or "").strip()
            if slug and re.match(r"^\d{4}-\d{2}-\d{2}$", added):
                dates[slug] = added
        logger.info("Loaded %d real added dates from malayalamsub.com catalog.js", len(dates))
        return dates
    except Exception as exc:
        logger.warning("Could not fetch malayalamsub.com dates: %s", exc)
        return {}


def _extract_malayalamsub_slug(source_url: str) -> str:
    """Extract the /sub/<slug> identifier from a malayalamsub.com URL."""
    if not source_url or "malayalamsub.com" not in source_url:
        return ""
    parts = [p for p in urlparse(source_url).path.strip("/").split("/") if p]
    if len(parts) >= 2 and parts[0] == "sub":
        return parts[1]
    return parts[-1] if parts else ""


def extract_imdb_id(value: Optional[str]) -> str:
    """Extract canonical tt1234567 IMDb ID from an ID or IMDb URL."""
    if not value:
        return ""
    match = re.search(r"(tt\d{5,})", value)
    return match.group(1) if match else ""


def normalize_url(url: Optional[str]) -> str:
    """Normalize a site URL for reliable matching."""
    if not url:
        return ""
    parsed = urlparse(url.strip())
    if not parsed.netloc:
        return ""
    host = parsed.netloc.lower().removeprefix("www.")
    path = parsed.path.rstrip("/")
    return f"{host}{path}"


def extract_english_title(title: str) -> str:
    """Extract the English title portion without Malayalam text or year tags."""
    if not title:
        return ""
    # Split on slash or em-dash/en-dash separators commonly used for bilingual titles
    part = title.split("/")[0].split("–")[0].strip()
    # Movie Mirror often writes: "മലയാളം(English Title) 2021"
    paren_eng = re.search(r"\(([A-Za-z0-9][^()]{1,})\)", title)
    if re.search(r"[\u0D00-\u0D7F]", part) and paren_eng:
        part = paren_eng.group(1).strip()
    # Remove Malayalam script chars and trailing/embedded 4-digit years
    part = re.sub(r"[\u0D00-\u0D7F]+", " ", part)
    part = re.sub(r"\(\s*\d{4}\s*[-–]?\s*\)", " ", part)
    part = re.sub(r"\b(?:19|20)\d{2}\b\s*$", " ", part)
    part = re.sub(r"[^a-zA-Z0-9]+", " ", part).strip().lower()
    return part


def extract_year(value: Any) -> Optional[int]:
    """Parse a 4-digit year from releaseInfo or title."""
    if isinstance(value, int):
        return value
    if not value:
        return None
    match = re.search(r"\b((?:19|20)\d{2})\b", str(value))
    return int(match.group(1)) if match else None


def parse_addon_description(raw_desc: str, source_site: str) -> Tuple[str, str, str]:
    """
    Parse description, embedded source_url, and language from an addon meta description.
    Returns: (clean_description, source_url, language)
    """
    if not raw_desc:
        return "", "", ""
    lines = [line.strip() for line in raw_desc.strip().splitlines()]
    source_url = ""
    language = ""
    kept_lines: List[str] = []

    for line in lines:
        if line.startswith("http://") or line.startswith("https://"):
            if (
                (source_site == "teamgoat" and "malayalamsubtitles.in" in line)
                or (source_site == "moviemirror" and "moviemirrorsubtitles.com" in line)
                or (source_site == "malayalamsub" and "malayalamsub.com" in line)
            ):
                source_url = line
                continue
        if line.startswith("Malayalam subtitles from "):
            # Formats:
            #   "Malayalam subtitles from Team GOAT · ഇന്തോനേഷ്യൻ"
            #   "Malayalam subtitles from Malayalam Sub · English · CC BY-SA 4.0"
            if "·" in line:
                parts = [p.strip() for p in line.split("·")]
                if len(parts) >= 2 and parts[1]:
                    raw_lang = parts[1]
                    language = MALAYALAM_LANG_MAP.get(raw_lang, raw_lang)
            continue
        kept_lines.append(line)

    clean_desc = "\n".join(kept_lines).strip()
    return clean_desc, source_url, language


def fetch_catalog(
    base_url: str,
    media_type: str,
    catalog_id: str,
    source_site: str,
    page_size: int,
    extra_genre_tag: Optional[str],
    max_pages: int,
) -> List[Dict[str, Any]]:
    """Fetch up to max_pages of a single Stremio addon catalog."""
    items: List[Dict[str, Any]] = []
    seen_keys = set()
    consecutive_empty = 0

    for page_idx in range(max_pages):
        skip = page_idx * page_size
        if skip == 0:
            url = f"{base_url}/catalog/{media_type}/{catalog_id}.json"
        else:
            url = f"{base_url}/catalog/{media_type}/{catalog_id}/skip={skip}.json"

        data = fetch_json(url, timeout=35 if "onrender.com" in base_url else 25)
        metas = (data.get("metas") or []) if data else []
        if not metas:
            consecutive_empty += 1
            # Movie Mirror occasionally returns an empty page/timeout transiently before later pages
            max_empty = 2 if source_site == "moviemirror" else 1
            if consecutive_empty >= max_empty:
                break
            continue

        consecutive_empty = 0
        new_on_page = 0
        for meta in metas:
            meta_id = str(meta.get("id", ""))
            clean_desc, embedded_url, embedded_lang = parse_addon_description(
                meta.get("description", ""), source_site
            )
            dedup_key = (source_site, meta_id, embedded_url or meta.get("name", ""))
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            new_on_page += 1

            genres = list(meta.get("genres") or [])
            if extra_genre_tag and extra_genre_tag not in genres:
                genres.append(extra_genre_tag)

            meta_type = str(meta.get("type") or media_type).lower()
            imdb_id = extract_imdb_id(meta_id)
            items.append(
                {
                    "source_site": source_site,
                    "release_type": "series" if meta_type == "series" else "movie",
                    "imdb_id": imdb_id,
                    "raw_id": meta_id,
                    "title": (meta.get("name") or "").strip(),
                    "poster": (meta.get("poster") or "").strip(),
                    "background": (meta.get("background") or "").strip(),
                    "description": clean_desc,
                    "source_url": embedded_url,
                    "movie_language": embedded_lang,
                    "year": extract_year(meta.get("releaseInfo")) or extract_year(meta.get("name")),
                    "imdb_rating": _safe_float(meta.get("imdbRating")),
                    "genres": genres,
                }
            )

        if len(metas) < page_size or new_on_page == 0:
            break

    logger.info("Catalog %s (%s): fetched %d entries", catalog_id, source_site, len(items))
    return items


def _safe_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (ValueError, TypeError):
        return None


def fetch_all_addon_catalogs(
    max_pages: int,
    sites: Optional[List[str]] = None,
) -> List[Dict[str, Any]]:
    """Fetch all configured catalogs in parallel and merge duplicates per site."""
    specs = [
        spec for spec in CATALOG_SPECS
        if not sites or spec[3] in sites
    ]
    all_raw: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        futures = [
            executor.submit(fetch_catalog, *spec, max_pages)
            for spec in specs
        ]
        for fut in concurrent.futures.as_completed(futures):
            try:
                all_raw.extend(fut.result())
            except Exception as exc:
                logger.warning("Catalog fetch error: %s", exc)

    # Merge duplicate entries within the same site (e.g. goat-latest + goat-movies + goat-festivals,
    # or msone-series + msone-kdrama) so genres & metadata combine cleanly.
    merged: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for entry in all_raw:
        key_id = normalize_url(entry["source_url"]) or entry["imdb_id"] or f"{extract_english_title(entry['title'])}:{entry['year'] or ''}:{entry['release_type']}"
        key = (entry["source_site"], key_id)
        if key not in merged:
            merged[key] = entry
        else:
            existing = merged[key]
            for g in entry["genres"]:
                if g not in existing["genres"]:
                    existing["genres"].append(g)
            if not existing["poster"] and entry["poster"]:
                existing["poster"] = entry["poster"]
            if not existing["background"] and entry["background"]:
                existing["background"] = entry["background"]
            if not existing["source_url"] and entry["source_url"]:
                existing["source_url"] = entry["source_url"]
            if not existing["movie_language"] and entry["movie_language"]:
                existing["movie_language"] = entry["movie_language"]
            if existing["imdb_rating"] is None and entry["imdb_rating"] is not None:
                existing["imdb_rating"] = entry["imdb_rating"]
            if len(entry["title"]) > len(existing["title"]):
                existing["title"] = entry["title"]

    result = list(merged.values())
    logger.info("Total unique addon entries collected: %d", len(result))
    return result


def _is_weak_poster(url: str) -> bool:
    return not url or "telesco.pe" in url


def _merge_genres(existing_genres: str, addon_genres: List[str]) -> str:
    if not addon_genres:
        return existing_genres
    current = [g.strip() for g in existing_genres.split(",") if g.strip()] if existing_genres else []
    lower_set = {g.lower() for g in current}
    for g in addon_genres:
        g_clean = g.strip()
        if g_clean and g_clean.lower() not in lower_set:
            current.append(g_clean)
            lower_set.add(g_clean.lower())
    return ", ".join(current)


def _make_addon_slug(entry: Dict[str, Any]) -> str:
    site = entry["source_site"]
    if entry["source_url"]:
        parts = [p for p in urlparse(entry["source_url"]).path.strip("/").split("/") if p]
        if parts:
            return f"{site}_{parts[-1]}"
    eng = extract_english_title(entry["title"])
    base = re.sub(r"[^a-z0-9]+", "-", eng).strip("-") or entry["raw_id"].replace(":", "-")
    if entry["year"] and str(entry["year"]) not in base:
        base = f"{base}-{entry['year']}"
    return f"{site}_{base}"


def _get_msone_scraper():
    """Lazily instantiate MSoneScraper when needed."""
    try:
        from scrapers.msone import MSoneScraper
        return MSoneScraper()
    except Exception as exc:
        logger.warning("Could not initialize MSoneScraper: %s", exc)
        return None


def resolve_msone_detail_via_scraper(
    title: str,
    year: Optional[int] = None,
    scraper: Optional[Any] = None,
) -> Optional[Dict[str, Any]]:
    """
    Search malayalamsubtitles.org for a title and scrape its real detail page
    so addon-sourced MSone entries get release_number, source_url, translator,
    movie_language, and certificate.
    """
    if scraper is None:
        scraper = _get_msone_scraper()
    if scraper is None:
        return None

    eng_q = extract_english_title(title) or title.split("/")[0].strip()
    if not eng_q:
        return None

    search_url = f"https://malayalamsubtitles.org/?s={quote_plus(eng_q)}"
    try:
        soup = scraper._fetch_page(search_url, max_retries=0)
    except Exception as exc:
        logger.warning("MSone search failed for %r: %s", title, exc)
        return None

    if not soup:
        return None

    skip_segments = (
        "/category/",
        "/genres/",
        "/tag/",
        "/certificates/",
        "/release-type/",
        "/releases/",
        "/page/",
        "/wp-content/",
    )

    candidates: List[Tuple[int, str]] = []
    seen_urls = set()
    yr_str = str(year) if year else ""
    q_tokens = [t for t in eng_q.split() if len(t) > 1]

    for a in soup.select("article a[href], h2 a[href], h3 a[href], .entry-title a[href]"):
        href = (a.get("href") or "").strip()
        if not href.startswith("https://malayalamsubtitles.org/") or "?s=" in href:
            continue
        if any(seg in href for seg in skip_segments):
            continue
        if href.rstrip("/") == "https://malayalamsubtitles.org":
            continue
        if href in seen_urls:
            continue
        seen_urls.add(href)

        link_text = a.get_text(" ", strip=True).lower()
        href_lower = href.lower()
        score = 0
        if yr_str and (yr_str in href_lower or yr_str in link_text):
            score += 5
        for tok in q_tokens:
            if tok in href_lower or tok in link_text:
                score += 2
        if "/languages/" in href_lower:
            score += 1
        candidates.append((score, href))

    if not candidates:
        return None

    candidates.sort(key=lambda x: x[0], reverse=True)
    best_url = candidates[0][1]

    try:
        return scraper.scrape_detail_page(best_url)
    except Exception as exc:
        logger.warning("MSone detail scrape failed for %s: %s", best_url, exc)
        return None


def _apply_msone_scraped_details(item: Dict[str, Any], scraped: Dict[str, Any]) -> None:
    """Populate missing/fallback MSone fields on an item from scraped detail data."""
    if scraped.get("source_url"):
        item["source_url"] = scraped["source_url"]
    if scraped.get("download_url"):
        item["download_url"] = scraped["download_url"]
    if scraped.get("release_number") is not None:
        item["release_number"] = scraped["release_number"]
    if scraped.get("translator"):
        item["translator"] = scraped["translator"]
    if scraped.get("certificate"):
        item["certificate"] = scraped["certificate"]
    if scraped.get("movie_language") and not item.get("movie_language"):
        item["movie_language"] = scraped["movie_language"]
    if scraped.get("imdb_url") and not item.get("imdb_url"):
        item["imdb_url"] = scraped["imdb_url"]
    if scraped.get("description") and not item.get("description"):
        item["description"] = scraped["description"]
    if scraped.get("thumbnail_url") and not item.get("thumbnail_url"):
        item["thumbnail_url"] = scraped["thumbnail_url"]


def resolve_incomplete_msone_items(db: List[Dict[str, Any]]) -> int:
    """
    Resolve existing MSone items in db that have a /?s= fallback URL or missing release_number.
    Returns count of items updated.
    """
    targets = [
        item for item in db
        if item.get("source_site") == "msone"
        and ("/?s=" in item.get("source_url", "") or item.get("release_number") is None)
    ]
    if not targets:
        logger.info("No incomplete MSone items to resolve.")
        return 0

    scraper = _get_msone_scraper()
    if scraper is None:
        return 0

    resolved = 0
    for item in targets:
        title = item.get("title", "")
        year = item.get("year")
        logger.info("Resolving MSone item: %s (%s)", title, item.get("slug"))
        scraped = resolve_msone_detail_via_scraper(title, year=year, scraper=scraper)
        if scraped and scraped.get("source_url"):
            _apply_msone_scraped_details(item, scraped)
            resolved += 1
            logger.info(
                "  -> Resolved %s: rn=%s, url=%s",
                item.get("slug"),
                item.get("release_number"),
                item.get("source_url"),
            )
        else:
            logger.warning("  -> Could not resolve %s", item.get("slug"))

    return resolved


def enrich_dataset(
    db: List[Dict[str, Any]],
    addon_entries: List[Dict[str, Any]],
    add_new: bool = True,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """
    Match addon_entries against db, enrich missing/weak fields, and optionally append new releases.
    """
    stats = {
        "matched": 0,
        "posters_upgraded": 0,
        "backdrops_added": 0,
        "imdb_ids_added": 0,
        "ratings_added": 0,
        "genres_updated": 0,
        "years_added": 0,
        "new_added": 0,
        "skipped_human_exists": 0,
        "superseded_ai": 0,
    }

    # Build lookup indexes over existing db
    by_url: Dict[Tuple[str, str], int] = {}
    by_imdb: Dict[Tuple[str, str], int] = {}
    by_title_year: Dict[Tuple[str, str, str], int] = {}
    by_title_only: Dict[Tuple[str, str], List[int]] = {}
    human_imdb_ids = set()
    human_title_years = set()
    existing_slugs = set()

    for idx, item in enumerate(db):
        site = item.get("source_site", "")
        existing_slugs.add(item.get("slug", ""))

        # Normalize existing imdb_id field if imdb_url already exists
        if not item.get("imdb_id") and item.get("imdb_url"):
            extracted = extract_imdb_id(item.get("imdb_url"))
            if extracted:
                item["imdb_id"] = extracted

        norm_u = normalize_url(item.get("source_url"))
        if norm_u:
            by_url[(site, norm_u)] = idx

        imdb_id = item.get("imdb_id") or extract_imdb_id(item.get("imdb_url"))
        if imdb_id:
            by_imdb[(site, imdb_id)] = idx
            if site in HUMAN_SOURCES:
                human_imdb_ids.add(imdb_id)

        eng = extract_english_title(item.get("title", ""))
        if eng:
            yr = str(item.get("year") or extract_year(item.get("title")) or "")
            if yr:
                by_title_year.setdefault((site, eng, yr), idx)
                if site in HUMAN_SOURCES:
                    human_title_years.add((eng, yr))
            by_title_only.setdefault((site, eng), []).append(idx)

    # Track human items also arriving in this addon batch so they supersede AI entries immediately
    for entry in addon_entries:
        if entry["source_site"] in HUMAN_SOURCES:
            if entry["imdb_id"]:
                human_imdb_ids.add(entry["imdb_id"])
            eng = extract_english_title(entry["title"])
            yr = str(entry["year"] or "")
            if eng and yr:
                human_title_years.add((eng, yr))

    def _has_human_version(imdb_id: str, title: str, year: Any) -> bool:
        if imdb_id and imdb_id in human_imdb_ids:
            return True
        eng = extract_english_title(title)
        yr = str(year or "")
        return bool(eng and yr and (eng, yr) in human_title_years)

    # Fetch real subtitle added dates for malayalamsub.com (1 lightweight request).
    has_msub = any(e["source_site"] == "malayalamsub" for e in addon_entries)
    msub_dates = fetch_malayalamsub_dates() if has_msub else {}
    for entry in addon_entries:
        if entry["source_site"] == "malayalamsub":
            slug = _extract_malayalamsub_slug(entry.get("source_url", ""))
            if slug and slug in msub_dates:
                entry["published_date"] = msub_dates[slug]

    new_items: List[Dict[str, Any]] = []
    msone_scraper: Optional[Any] = None

    for entry in addon_entries:
        site = entry["source_site"]
        match_idx: Optional[int] = None

        norm_u = normalize_url(entry["source_url"])
        if norm_u and (site, norm_u) in by_url:
            match_idx = by_url[(site, norm_u)]
        elif entry["imdb_id"] and (site, entry["imdb_id"]) in by_imdb:
            match_idx = by_imdb[(site, entry["imdb_id"])]
        else:
            eng = extract_english_title(entry["title"])
            yr = str(entry["year"] or "")
            if eng and yr and (site, eng, yr) in by_title_year:
                match_idx = by_title_year[(site, eng, yr)]
            elif eng and (site, eng) in by_title_only:
                candidates = by_title_only[(site, eng)]
                if len(candidates) == 1:
                    match_idx = candidates[0]

        if match_idx is not None:
            stats["matched"] += 1
            item = db[match_idx]

            # Poster upgrade: replace empty, telesco.pe, or missing-image URLs; also prefer addon poster for MSone if currently TMDB
            cur_thumb = item.get("thumbnail_url", "")
            if entry["poster"] and (
                _is_weak_poster(cur_thumb)
                or (site == "msone" and "image.tmdb.org" in cur_thumb)
            ):
                item["thumbnail_url"] = entry["poster"]
                stats["posters_upgraded"] += 1

            # Backdrop (MSone full-res image)
            if entry["background"] and not item.get("backdrop_url"):
                item["backdrop_url"] = entry["background"]
                stats["backdrops_added"] += 1

            # IMDb ID & URL
            if entry["imdb_id"]:
                if not item.get("imdb_id"):
                    item["imdb_id"] = entry["imdb_id"]
                    stats["imdb_ids_added"] += 1
                if not item.get("imdb_url"):
                    item["imdb_url"] = f"https://www.imdb.com/title/{entry['imdb_id']}/"

            # IMDb rating
            if item.get("imdb_rating") is None and entry["imdb_rating"] is not None:
                item["imdb_rating"] = entry["imdb_rating"]
                stats["ratings_added"] += 1

            # Genres (fills 733 missing Movie Mirror genres & adds K-Drama/festival tags)
            merged_genres = _merge_genres(item.get("genres", ""), entry["genres"])
            if merged_genres != item.get("genres", ""):
                item["genres"] = merged_genres
                stats["genres_updated"] += 1

            # Year
            if not item.get("year") and entry["year"]:
                item["year"] = entry["year"]
                stats["years_added"] += 1

            # Language (from Team GOAT footer)
            if (not item.get("movie_language") or item.get("movie_language") == "Unknown") and entry["movie_language"]:
                item["movie_language"] = entry["movie_language"]

            # Description
            if not item.get("description") and entry["description"]:
                item["description"] = entry["description"]

            # Real subtitle published date for malayalamsub.com
            if site == "malayalamsub" and entry.get("published_date"):
                item["published_date"] = entry["published_date"]

        elif add_new:
            # Skip AI-translated malayalamsub entries when any human source already has this title.
            if site == "malayalamsub" and _has_human_version(
                entry["imdb_id"], entry["title"], entry["year"]
            ):
                stats["skipped_human_exists"] += 1
                continue

            slug = _make_addon_slug(entry)
            if slug in existing_slugs:
                continue
            existing_slugs.add(slug)

            # Fallback source URL if addon didn't embed one (MSone)
            source_url = entry["source_url"]
            if not source_url:
                if site == "msone":
                    eng_q = extract_english_title(entry["title"]) or entry["title"]
                    source_url = f"https://malayalamsubtitles.org/?s={eng_q.replace(' ', '+')}"
                elif site == "malayalamsub":
                    source_url = "https://malayalamsub.com/"
                else:
                    source_url = "https://malayalamsubtitles.in/" if site == "teamgoat" else "https://moviemirrorsubtitles.com/"

            imdb_url = f"https://www.imdb.com/title/{entry['imdb_id']}/" if entry["imdb_id"] else ""
            new_item = {
                "title": entry["title"],
                "slug": slug,
                "thumbnail_url": entry["poster"],
                "backdrop_url": entry["background"] or entry["poster"],
                "movie_language": entry["movie_language"] or ("Korean" if "K-Drama" in entry["genres"] else ""),
                "genres": ", ".join(entry["genres"]),
                "imdb_rating": entry["imdb_rating"],
                "imdb_id": entry["imdb_id"],
                "imdb_url": imdb_url,
                "translator": "Mal Sub AI" if site == "malayalamsub" else "",
                "source_site": site,
                "source_url": source_url,
                "download_url": source_url,
                "release_type": entry["release_type"],
                "year": entry["year"],
                "certificate": "",
                "description": entry["description"],
                "release_number": None,
                "created_at": "",
                "updated_at": "",
            }
            if site == "malayalamsub" and entry.get("published_date"):
                new_item["published_date"] = entry["published_date"]
            if site == "msone" and "/?s=" in source_url:
                if msone_scraper is None:
                    msone_scraper = _get_msone_scraper()
                scraped = resolve_msone_detail_via_scraper(
                    entry["title"],
                    year=entry["year"],
                    scraper=msone_scraper,
                )
                if scraped:
                    _apply_msone_scraped_details(new_item, scraped)
            new_items.append(new_item)
            stats["new_added"] += 1

    if new_items:
        # Place genuinely new addon items at the top with current timestamps
        base_dt = datetime.now(timezone.utc)
        for i, item in enumerate(reversed(new_items)):
            ts = (base_dt + timedelta(seconds=i)).isoformat()
            item["created_at"] = ts
            item["updated_at"] = ts
        db = new_items + db

    # Supersede pass: drop any existing malayalamsub entry if a human source now covers it.
    filtered_db: List[Dict[str, Any]] = []
    for item in db:
        if item.get("source_site") == "malayalamsub":
            item_imdb = item.get("imdb_id") or extract_imdb_id(item.get("imdb_url"))
            item_year = item.get("year") or extract_year(item.get("title"))
            if _has_human_version(item_imdb, item.get("title", ""), item_year):
                stats["superseded_ai"] += 1
                continue
        filtered_db.append(item)
    db = filtered_db

    return db, stats


def run_enrichment(
    data_dir: str = DATA_DIR,
    max_pages: int = 3,
    add_new: bool = True,
    sites: Optional[List[str]] = None,
) -> Dict[str, int]:
    """Load subtitles.json, enrich from Stremio addons, and persist subtitles.json + stats.json."""
    subtitles_path = os.path.join(data_dir, "subtitles.json")
    with open(subtitles_path, "r", encoding="utf-8") as f:
        db = json.load(f)

    addon_entries = fetch_all_addon_catalogs(max_pages=max_pages, sites=sites)
    if not addon_entries:
        logger.warning("No addon entries fetched; skipping enrichment.")
        return {}

    updated_db, stats = enrich_dataset(db, addon_entries, add_new=add_new)

    with open(subtitles_path, "w", encoding="utf-8") as f:
        json.dump(updated_db, f, ensure_ascii=False, indent=2)

    # Rebuild stats.json using run_scraper.build_stats if available
    try:
        from run_scraper import build_stats
        stats_data = build_stats(updated_db)
        stats_path = os.path.join(data_dir, "stats.json")
        with open(stats_path, "w", encoding="utf-8") as f:
            json.dump(stats_data, f, ensure_ascii=False, indent=2)
    except Exception as exc:
        logger.warning("Could not rebuild stats.json: %s", exc)

    logger.info("Addon enrichment stats: %s", stats)
    return stats


def main():
    parser = argparse.ArgumentParser(description="Enrich subtitles.json from Stremio addons")
    parser.add_argument("--full", action="store_true", help="Fetch all catalog pages from both addons")
    parser.add_argument("--pages", type=int, default=3, help="Number of pages per catalog (default: 3)")
    parser.add_argument(
        "--sites",
        nargs="+",
        choices=["msone", "teamgoat", "moviemirror", "malayalamsub"],
        help="Optional subset of sites to enrich",
    )
    parser.add_argument("--no-add-new", action="store_true", help="Only enrich existing entries without adding new ones")
    parser.add_argument("--resolve-msone", action="store_true", help="Resolve existing MSone entries with /?s= URLs or missing release_number")
    args = parser.parse_args()

    if args.resolve_msone:
        subtitles_path = os.path.join(DATA_DIR, "subtitles.json")
        with open(subtitles_path, "r", encoding="utf-8") as f:
            db = json.load(f)
        resolved = resolve_incomplete_msone_items(db)
        if resolved > 0:
            with open(subtitles_path, "w", encoding="utf-8") as f:
                json.dump(db, f, ensure_ascii=False, indent=2)
            try:
                from run_scraper import build_stats
                stats_data = build_stats(db)
                with open(os.path.join(DATA_DIR, "stats.json"), "w", encoding="utf-8") as f:
                    json.dump(stats_data, f, ensure_ascii=False, indent=2)
            except Exception as exc:
                logger.warning("Could not rebuild stats.json: %s", exc)
        logger.info("Resolved %d incomplete MSone entries.", resolved)
        return

    max_pages = 250 if args.full else args.pages
    run_enrichment(max_pages=max_pages, add_new=not args.no_add_new, sites=args.sites)


if __name__ == "__main__":
    main()

