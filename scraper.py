import json
import logging
import os
import re
import ssl
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin

from dateutil import parser


# Workaround for SSL certificate verify failed on some systems
if hasattr(ssl, "_create_unverified_context"):
    ssl._create_default_https_context = ssl._create_unverified_context

# Configure logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

SCRAPLING_STORAGE_FILE = os.path.join(os.path.dirname(__file__), ".scrapling.sqlite")
DEFAULT_TIMEOUT_SECONDS = 30
DETAIL_FETCH_LIMIT = 12

SOURCES = [
    {
        "name": "Anthropic Engineering",
        "type": "scrapling_static",
        "url": "https://www.anthropic.com/engineering",
        "base_url": "https://www.anthropic.com",
        "article_path_pattern": re.compile(r"^https://www\.anthropic\.com/engineering/(?!$).+"),
    },
    {
        "name": "Google Developers (AI)",
        "type": "feed",
        "url": "https://developers.googleblog.com/feeds/posts/default?alt=atom&category=AI",
        "sitemap_url": "https://developers.googleblog.com/sitemap.xml",
    },
    {
        "name": "Uber Engineering",
        "type": "scrapling_dynamic",
        "url": "https://www.uber.com/en-IN/blog/engineering/",
        "base_url": "https://www.uber.com",
        "article_path_pattern": re.compile(
            r"^https://www\.uber\.com/en-IN/blog/"
            r"(?!engineering(?:/|$))"
            r"(?!earn/?$)"
            r"(?!ride/?$)"
            r"(?!business/?$)"
            r"(?!higher-education/?$)"
            r"(?!transit/?$)"
            r"[a-z0-9-]+/?$"
        ),
    },
]


def normalize_url(url: str) -> str:
    """Normalizes URL for comparison by removing query params, fragments, and trailing slashes."""
    if not url:
        return ""
    cleaned = url.split("#", 1)[0].split("?", 1)[0]
    return cleaned.rstrip("/")


def fetch_sitemap_dates(sitemap_url: str) -> dict[str, str]:
    """Fetches sitemap and returns a dict of {normalized_url: date_str}."""
    import requests

    logging.info("Fetching sitemap: %s", sitemap_url)
    try:
        response = requests.get(sitemap_url, timeout=10)
        response.raise_for_status()

        root = ET.fromstring(response.content)
        ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}

        sitemap_dates: dict[str, str] = {}
        for url_tag in root.findall("s:url", ns):
            loc_tag = url_tag.find("s:loc", ns)
            lastmod_tag = url_tag.find("s:lastmod", ns)
            if loc_tag is None or lastmod_tag is None or not loc_tag.text or not lastmod_tag.text:
                continue
            sitemap_dates[normalize_url(loc_tag.text)] = lastmod_tag.text

        logging.info("Loaded %s URLs from sitemap.", len(sitemap_dates))
        return sitemap_dates
    except Exception as exc:
        logging.error("Failed to fetch/parse sitemap: %s", exc)
        return {}


def _selector_config(page_url: str) -> dict[str, Any]:
    return {
        "adaptive": True,
        "storage_args": {
            "storage_file": SCRAPLING_STORAGE_FILE,
            "url": page_url,
        },
        "adaptive_domain": page_url,
    }


def _selector_text(selector: Any) -> str | None:
    if selector is None:
        return None
    text = selector.get_all_text(" ", strip=True)
    return str(text).strip() or None


def _first_attr(response: Any, selectors: list[str], attr: str, identifier: str) -> str | None:
    for index, selector in enumerate(selectors):
        node = response.css(
            selector,
            identifier=f"{identifier}:{index}",
            adaptive=True,
            auto_save=True,
            percentage=70,
        ).first
        if node and node.attrib.get(attr):
            value = str(node.attrib.get(attr)).strip()
            if value:
                return value
    return None


def _first_text(response: Any, selectors: list[str], identifier: str) -> str | None:
    for index, selector in enumerate(selectors):
        node = response.css(
            selector,
            identifier=f"{identifier}:{index}",
            adaptive=True,
            auto_save=True,
            percentage=70,
        ).first
        value = _selector_text(node)
        if value:
            return value
    return None


def _parse_jsonish_blob(raw_text: str) -> Any:
    if not raw_text:
        return None

    candidate = raw_text.strip()
    if not candidate:
        return None

    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        cleaned = re.sub(r"[\x00-\x1f]+", " ", candidate)
        try:
            return json.loads(cleaned)
        except json.JSONDecodeError:
            return None


def _iter_json_ld_nodes(payload: Any):
    if isinstance(payload, list):
        for item in payload:
            yield from _iter_json_ld_nodes(item)
        return

    if not isinstance(payload, dict):
        return

    if "@graph" in payload and isinstance(payload["@graph"], list):
        for item in payload["@graph"]:
            yield from _iter_json_ld_nodes(item)

    yield payload


def _extract_json_ld_candidates(response: Any) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for script in response.css('script[type="application/ld+json"]'):
        parsed = _parse_jsonish_blob(str(script.text))
        for node in _iter_json_ld_nodes(parsed):
            node_type = node.get("@type")
            if isinstance(node_type, list):
                types = {str(item).lower() for item in node_type}
            else:
                types = {str(node_type).lower()} if node_type else set()

            if {"article", "blogposting", "newsarticle"} & types:
                candidates.append(node)
    return candidates


def _coerce_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = parser.parse(value)
    except Exception:
        return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _extract_date_from_text(text: str | None) -> datetime | None:
    if not text:
        return None

    patterns = [
        r"([A-Z][a-z]{2,9}\s+\d{1,2},\s+\d{4})",
        r"(\d{1,2}\s+[A-Z][a-z]{2,9}\s+\d{4})",
        r"(\d{4}-\d{2}-\d{2}(?:[T ][^,\s]+)?)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text)
        if not match:
            continue
        parsed = _coerce_datetime(match.group(1))
        if parsed:
            return parsed
    return None


def _extract_date_from_raw_html(response: Any) -> datetime | None:
    raw_body = getattr(response, "body", b"")
    if isinstance(raw_body, bytes):
        html = raw_body.decode("utf-8", errors="ignore")
    else:
        html = str(raw_body)

    raw_patterns = [
        r'\\?"datePublished\\?"\s*:\s*\\?"([^"\\]+)\\?"',
        r'\\?"publishedAt\\?"\s*:\s*\\?"([^"\\]+)\\?"',
        r'\\?"publishDate\\?"\s*:\s*\\?"([^"\\]+)\\?"',
        r'\\?"_createdAt\\?"\s*:\s*\\?"([^"\\]+)\\?"',
        r'\\?"_updatedAt\\?"\s*:\s*\\?"([^"\\]+)\\?"',
    ]
    for pattern in raw_patterns:
        match = re.search(pattern, html, flags=re.IGNORECASE)
        if not match:
            continue
        parsed = _coerce_datetime(match.group(1))
        if parsed:
            return parsed
    return None


def _extract_title_from_json_ld(article_nodes: list[dict[str, Any]]) -> str | None:
    for node in article_nodes:
        for key in ("headline", "name"):
            value = node.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _extract_date_from_json_ld(article_nodes: list[dict[str, Any]]) -> datetime | None:
    for node in article_nodes:
        for key in ("datePublished", "dateCreated", "dateModified"):
            parsed = _coerce_datetime(node.get(key))
            if parsed:
                return parsed
    return None


def _extract_canonical_url(response: Any) -> str | None:
    return _first_attr(
        response,
        ['link[rel="canonical"]', 'meta[property="og:url"]'],
        "href",
        "canonical-url",
    ) or _first_attr(response, ['meta[property="og:url"]'], "content", "canonical-url-meta")


def _build_article_record(
    source_name: str,
    response: Any,
    fallback_title: str | None,
    fallback_url: str,
    fallback_date: str | None = None,
) -> dict[str, Any] | None:
    article_nodes = _extract_json_ld_candidates(response)

    title = _extract_title_from_json_ld(article_nodes) or _first_attr(
        response,
        [
            'meta[property="og:title"]',
            'meta[name="twitter:title"]',
            'meta[name="title"]',
        ],
        "content",
        "article-title-meta",
    ) or _first_text(
        response,
        ["h1", "article h1", "main h1"],
        "article-title-text",
    ) or fallback_title

    pub_date = _extract_date_from_json_ld(article_nodes)
    if not pub_date:
        date_candidates = [
            fallback_date,
            _first_attr(
                response,
                [
                    'meta[property="article:published_time"]',
                    'meta[name="article:published_time"]',
                    'meta[name="parsely-pub-date"]',
                    'meta[itemprop="datePublished"]',
                ],
                "content",
                "article-date-meta",
            ),
            _first_attr(response, ["time[datetime]", "article time[datetime]", "main time[datetime]"], "datetime", "article-date-time"),
            _first_text(response, ["time", "article time", "main time"], "article-date-text"),
        ]
        for candidate in date_candidates:
            pub_date = _coerce_datetime(candidate) or _extract_date_from_text(candidate)
            if pub_date:
                break

    if not pub_date:
        page_text = str(response.get_all_text(" ", strip=True))
        pub_date = _extract_date_from_text(page_text)

    if not pub_date:
        pub_date = _extract_date_from_raw_html(response)

    canonical_url = normalize_url(_extract_canonical_url(response) or fallback_url)

    if not title or not pub_date or not canonical_url:
        return None

    return {
        "source": source_name,
        "title": title,
        "date": pub_date.strftime("%Y-%m-%d"),
        "url": canonical_url,
        "timestamp": pub_date.isoformat(),
    }


def _fetch_static_page(url: str) -> Any:
    from scrapling import Fetcher

    return Fetcher.get(
        url,
        timeout=DEFAULT_TIMEOUT_SECONDS,
        retries=2,
        retry_delay=1,
        follow_redirects=True,
        selector_config=_selector_config(url),
    )


def _fetch_dynamic_page(url: str, wait_selector: str | None = None) -> Any:
    from scrapling import DynamicFetcher

    return DynamicFetcher.fetch(
        url,
        timeout=DEFAULT_TIMEOUT_SECONDS * 1000,
        wait=1200,
        network_idle=True,
        disable_resources=False,
        wait_selector=wait_selector,
        selector_config=_selector_config(url),
    )


def _discover_candidate_links(response: Any, base_url: str, url_pattern: re.Pattern[str]) -> list[dict[str, str]]:
    candidates: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    for anchor in response.find_all("a"):
        href = anchor.attrib.get("href")
        if not href:
            continue

        absolute_url = normalize_url(urljoin(base_url, str(href)))
        if not absolute_url or absolute_url in seen_urls:
            continue

        if not url_pattern.match(absolute_url):
            continue

        title = None
        heading = anchor.css("h1, h2, h3, h4").first
        if heading:
            title = _selector_text(heading)
        if not title:
            title = _selector_text(anchor)

        try:
            date_text = _first_text(
                anchor,
                [
                    '[class*="date"]',
                    "time",
                ],
                "candidate-date",
            )
        except Exception:
            date_text = None

        seen_urls.add(absolute_url)
        candidates.append({"url": absolute_url, "title": title or "", "date": date_text or ""})

    return candidates


def _collect_recent_articles(
    source: dict[str, Any],
    cutoff_date,
    listing_response: Any,
    detail_fetcher,
) -> list[dict[str, Any]]:
    source_name = source["name"]
    candidates = _discover_candidate_links(
        listing_response,
        source["base_url"],
        source["article_path_pattern"],
    )
    logging.info("Discovered %s candidate links for %s", len(candidates), source_name)

    recent_articles: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for candidate in candidates[:DETAIL_FETCH_LIMIT]:
        article_url = candidate["url"]
        if article_url in seen_urls:
            continue

        try:
            detail_response = detail_fetcher(article_url)
            record = _build_article_record(
                source_name=source_name,
                response=detail_response,
                fallback_title=candidate.get("title"),
                fallback_url=article_url,
                fallback_date=candidate.get("date"),
            )
        except Exception as exc:
            logging.warning("Failed to fetch %s article details from %s: %s", source_name, article_url, exc)
            continue

        if not record:
            logging.warning("Skipping %s article with incomplete metadata: %s", source_name, article_url)
            continue

        seen_urls.add(record["url"])
        article_date = _coerce_datetime(record["timestamp"])
        if article_date and article_date.date() >= cutoff_date:
            logging.info("New article found on %s: %s (%s)", source_name, record["title"], record["date"])
            recent_articles.append(record)

    return recent_articles


def scrape_anthropic_engineering(source: dict[str, Any], cutoff_date) -> list[dict[str, Any]]:
    """Scrape Anthropic using Scrapling with metadata-first detail page extraction."""
    try:
        listing_response = _fetch_static_page(source["url"])
        return _collect_recent_articles(source, cutoff_date, listing_response, _fetch_static_page)
    except Exception as exc:
        logging.error("Error scraping %s: %s", source["name"], exc)
        return []


def _fetch_uber_detail_page(url: str) -> Any:
    try:
        return _fetch_static_page(url)
    except Exception as exc:
        logging.info("Static fetch failed for Uber detail page %s, retrying dynamically: %s", url, exc)
        return _fetch_dynamic_page(url)


def scrape_uber_engineering(source: dict[str, Any], cutoff_date) -> list[dict[str, Any]]:
    """Scrape Uber with Scrapling's dynamic fetcher on the index and metadata extraction on detail pages."""
    try:
        listing_response = _fetch_dynamic_page(source["url"], wait_selector='a[href*="/blog/"]')
        return _collect_recent_articles(source, cutoff_date, listing_response, _fetch_uber_detail_page)
    except Exception as exc:
        logging.error("Error scraping %s: %s", source["name"], exc)
        return []


def check_for_new_articles(lookback_hours: int = 24) -> list[dict[str, Any]]:
    """
    Scrapes configured blogs and checks for articles published
    within the last `lookback_hours`.
    """
    logging.info("Checking for articles published in the last %s hours...", lookback_hours)

    all_new_articles: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc)
    cutoff_date = (now - timedelta(hours=lookback_hours)).date()

    for source in SOURCES:
        logging.info("Checking %s...", source["name"])

        if source["type"] == "scrapling_static":
            all_new_articles.extend(scrape_anthropic_engineering(source, cutoff_date))
            continue

        if source["type"] == "scrapling_dynamic":
            all_new_articles.extend(scrape_uber_engineering(source, cutoff_date))
            continue

        if source["type"] == "feed":
            try:
                import feedparser

                feed = feedparser.parse(source["url"])
                logging.info("Found %s entries in feed for %s.", len(feed.entries), source["name"])

                sitemap_dates = fetch_sitemap_dates(source["sitemap_url"]) if source.get("sitemap_url") else None

                for entry in feed.entries:
                    title = entry.title
                    link = entry.link
                    date_struct = entry.get("published_parsed") or entry.get("updated_parsed")

                    pub_date = None
                    if date_struct:
                        pub_date = datetime(*date_struct[:6], tzinfo=timezone.utc)
                    elif sitemap_dates:
                        norm_link = normalize_url(link)
                        if norm_link in sitemap_dates:
                            pub_date = _coerce_datetime(sitemap_dates[norm_link])

                    if not pub_date:
                        logging.warning("No date found for entry: %s", title)
                        continue

                    if pub_date.date() >= cutoff_date:
                        logging.info("New article found on %s: %s (%s)", source["name"], title, pub_date)
                        all_new_articles.append(
                            {
                                "source": source["name"],
                                "title": title,
                                "date": pub_date.strftime("%Y-%m-%d"),
                                "url": link,
                                "timestamp": pub_date.isoformat(),
                            }
                        )
            except Exception as exc:
                logging.warning("Error parsing feed for %s: %s", source["name"], exc)

    unique_articles: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    for article in all_new_articles:
        article_url = normalize_url(article["url"])
        if article_url in seen_urls:
            continue
        seen_urls.add(article_url)
        unique_articles.append(article)

    return unique_articles


if __name__ == "__main__":
    found = check_for_new_articles(lookback_hours=24 * 30)
    print(f"Found {len(found)} new articles.")
    for art in found:
        print(f"- [{art['source']}] {art['title']} ({art['url']})")
