"""Anime schedule scraper and exact Unicode HTML caption formatter.

IMPORTANT NOTE:
The live HTML structure of https://hindianimeszone.com/schedule.html could not be
inspected directly in the build environment. Therefore, this scraper provides:
1. Configurable CSS selectors via environment variables (SCRAPER_*_SELECTOR).
2. Multi-strategy heuristic parsing (day-section containers, headings + siblings,
   tables, and embedded JSON-LD/script arrays).
3. Clear diagnostic errors if the page structure changes or yields no entries.
"""

from __future__ import annotations

import html
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Optional

import requests
from bs4 import BeautifulSoup, Tag

from config import ScraperSelectors

logger = logging.getLogger(__name__)

WEEKDAYS = (
    "MONDAY",
    "TUESDAY",
    "WEDNESDAY",
    "THURSDAY",
    "FRIDAY",
    "SATURDAY",
    "SUNDAY",
)

# Exact border constants preserving the user's caption design.
CAPTION_TOP = "╭━━━━━━━━━━━━━━━━━━━━━╮"
CAPTION_BOTTOM = "╰━━━━━━━━━━━━━━━━━━━━━╯"
CAPTION_FOOTER = "└─────────────────────"
TELEGRAM_PHOTO_CAPTION_LIMIT = 1024


@dataclass(frozen=True)
class AnimeEntry:
    """Single anime airing entry."""

    weekday: str
    title: str
    season: str
    episode: str

    def dedup_key(self) -> tuple[str, str, str, str]:
        return (
            normalize_weekday(self.weekday) or self.weekday.upper().strip(),
            re.sub(r"\s+", " ", self.title.lower().strip()),
            normalize_season(self.season) or self.season.upper().strip(),
            normalize_episode(self.episode) or self.episode.upper().strip(),
        )


class ScraperError(RuntimeError):
    """Raised when fetching or parsing the anime schedule fails."""


def normalize_weekday(raw: str) -> Optional[str]:
    """Normalize a weekday string to uppercase full name (MONDAY..SUNDAY)."""
    if not raw:
        return None
    cleaned = re.sub(r"[^a-zA-Z]", "", raw).upper()
    for day in WEEKDAYS:
        if cleaned == day or cleaned.startswith(day[:3]):
            return day
    return None


def _pad_number(num_str: str) -> str:
    digits = num_str.strip()
    if digits.isdigit():
        return f"{int(digits):02d}"
    return digits


def normalize_season(raw: str) -> str:
    """Normalize season label to 'S02' format when numeric, else clean string."""
    if not raw:
        return ""
    text = raw.strip()
    m = re.search(r"(?:season|s)\s*0*(\d+)", text, flags=re.IGNORECASE)
    if m:
        return f"S{int(m.group(1)):02d}"
    if text.isdigit():
        return f"S{int(text):02d}"
    return text.upper()


def normalize_episode(raw: str) -> str:
    """Normalize episode or episode range to 'E09' or 'E06-07' format."""
    if not raw:
        return ""
    text = raw.strip()
    # Match episode range: E06-07, Ep 6 - 7, Episode 06 to 07
    m_range = re.search(
        r"(?:episode|ep|e)?\s*0*(\d+)\s*(?:-|–|—|to)\s*(?:episode|ep|e)?\s*0*(\d+)",
        text,
        flags=re.IGNORECASE,
    )
    if m_range:
        start = _pad_number(m_range.group(1))
        end = _pad_number(m_range.group(2))
        return f"E{start}-{end}"

    m_single = re.search(r"(?:episode|ep|e)\s*0*(\d+)", text, flags=re.IGNORECASE)
    if m_single:
        return f"E{int(m_single.group(1)):02d}"

    if text.isdigit():
        return f"E{int(text):02d}"
    return text.upper()


def extract_season_episode_from_text(text: str) -> tuple[str, str, str]:
    """Extract (title, season, episode) from a combined text line."""
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return "", "", ""

    season = ""
    episode = ""

    # Pattern 1: S02 • E09 / S02 E06-07 / S2 Ep 9
    combined = re.search(
        r"\b(?:season|s)\s*0*(\d+)\s*[•·|/\-,]?\s*(?:episode|ep|e)\s*0*(\d+(?:\s*[-–—]\s*0*\d+)?)",
        cleaned,
        flags=re.IGNORECASE,
    )
    if combined:
        season = f"S{int(combined.group(1)):02d}"
        episode = normalize_episode(combined.group(2))
        title = (cleaned[: combined.start()] + cleaned[combined.end() :]).strip(" -•·|:,")
        return re.sub(r"\s+", " ", title), season, episode

    # Separate season and episode patterns
    m_season = re.search(r"\b(?:season|s)\s*0*(\d+)\b", cleaned, flags=re.IGNORECASE)
    m_episode = re.search(
        r"\b(?:episode|ep|e)\s*0*(\d+(?:\s*[-–—]\s*0*\d+)?)\b",
        cleaned,
        flags=re.IGNORECASE,
    )
    title = cleaned
    if m_season:
        season = f"S{int(m_season.group(1)):02d}"
        title = title.replace(m_season.group(0), " ")
    if m_episode:
        episode = normalize_episode(m_episode.group(1))
        title = title.replace(m_episode.group(0), " ")

    # Remove trailing separators and common noise like time stamps (e.g. "09:00 PM IST")
    title = re.sub(r"\b\d{1,2}:\d{2}\s*(?:AM|PM)?\s*(?:IST|UTC|GMT)?\b", " ", title, flags=re.IGNORECASE)
    title = re.sub(r"[•·|/]+", " ", title)
    title = re.sub(r"\s+", " ", title).strip(" -:,.()")
    return title, season, episode


def _deduplicate_entries(entries: list[AnimeEntry]) -> list[AnimeEntry]:
    seen: set[tuple[str, str, str, str]] = set()
    unique: list[AnimeEntry] = []
    for entry in entries:
        if not entry.title or not entry.title.strip():
            continue
        key = entry.dedup_key()
        if key in seen:
            continue
        seen.add(key)
        unique.append(entry)
    return unique


class ScheduleScraper:
    """HTTP scraper with exponential backoff and configurable CSS selectors."""

    DEFAULT_HEADERS = {
        "User-Agent": (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    def __init__(
        self,
        url: str,
        timeout: int = 30,
        max_retries: int = 3,
        selectors: Optional[ScraperSelectors] = None,
    ) -> None:
        self.url = url
        self.timeout = timeout
        self.max_retries = max_retries
        self.selectors = selectors or ScraperSelectors()
        self.session = requests.Session()
        self.session.headers.update(self.DEFAULT_HEADERS)

    def fetch_html(self) -> str:
        """Fetch raw HTML with timeout and exponential backoff retries."""
        last_exc: Optional[Exception] = None
        for attempt in range(1, self.max_retries + 1):
            try:
                logger.info(
                    "Fetching schedule from %s (attempt %d/%d)",
                    self.url,
                    attempt,
                    self.max_retries,
                )
                response = self.session.get(self.url, timeout=self.timeout)
                response.raise_for_status()
                response.encoding = response.apparent_encoding or "utf-8"
                if not response.text or len(response.text.strip()) < 50:
                    raise ScraperError("Website returned an unexpectedly empty HTML document.")
                return response.text
            except (requests.RequestException, ScraperError) as exc:
                last_exc = exc
                logger.warning(
                    "Schedule fetch failed on attempt %d/%d: %s",
                    attempt,
                    self.max_retries,
                    exc,
                )
                if attempt < self.max_retries:
                    backoff = 2 ** (attempt - 1)
                    time.sleep(backoff)

        raise ScraperError(
            f"Failed to fetch schedule from {self.url} after {self.max_retries} attempts: {last_exc}"
        ) from last_exc

    def get_schedule_for_weekday(self, weekday: str) -> list[AnimeEntry]:
        """Fetch and parse schedule entries for the specified weekday."""
        target_day = normalize_weekday(weekday)
        if not target_day:
            raise ValueError(f"Invalid weekday name: {weekday!r}")

        raw_html = self.fetch_html()
        return self.parse_html_for_weekday(raw_html, target_day)

    def parse_html_for_weekday(self, raw_html: str, target_day: str) -> list[AnimeEntry]:
        """Parse HTML and return deduplicated AnimeEntry items for target_day."""
        day_norm = normalize_weekday(target_day)
        if not day_norm:
            raise ValueError(f"Invalid weekday name: {target_day!r}")

        soup = BeautifulSoup(raw_html, "html.parser")
        entries: list[AnimeEntry] = []

        # Strategy 1: User-configured CSS selectors
        if self.selectors.day_selector or self.selectors.item_selector:
            entries = self._parse_with_custom_selectors(soup, day_norm)
            if entries:
                return _deduplicate_entries(entries)

        # Strategy 2: Embedded JSON data inside <script> tags
        entries = self._parse_embedded_json(soup, day_norm)
        if entries:
            return _deduplicate_entries(entries)

        # Strategy 3: Semantic day sections with data-day / id / class matching weekday
        entries = self._parse_day_containers(soup, day_norm)
        if entries:
            return _deduplicate_entries(entries)

        # Strategy 4: Headings naming the weekday followed by cards/lists/tables
        entries = self._parse_heading_sections(soup, day_norm)
        if entries:
            return _deduplicate_entries(entries)

        # Diagnostic error when layout cannot be parsed
        title_text = soup.title.get_text(strip=True) if soup.title else "unknown"
        headings = [h.get_text(" ", strip=True)[:60] for h in soup.find_all(["h1", "h2", "h3", "h4"])[:8]]
        raise ScraperError(
            f"Could not parse anime schedule entries for {day_norm} from {self.url}. "
            f"Page title='{title_text}', sample headings={headings}. "
            "The website layout may have changed or uses dynamic JavaScript rendering. "
            "Configure SCRAPER_DAY_SELECTOR / SCRAPER_ITEM_SELECTOR / SCRAPER_TITLE_SELECTOR / "
            "SCRAPER_SEASON_SELECTOR / SCRAPER_EPISODE_SELECTOR in your environment."
        )

    def _extract_entry_from_item(self, item: Tag, weekday: str) -> Optional[AnimeEntry]:
        if self.selectors.title_selector:
            title_el = item.select_one(self.selectors.title_selector)
            title = title_el.get_text(" ", strip=True) if title_el else ""
            season = ""
            episode = ""
            if self.selectors.season_selector:
                s_el = item.select_one(self.selectors.season_selector)
                season = normalize_season(s_el.get_text(" ", strip=True)) if s_el else ""
            if self.selectors.episode_selector:
                e_el = item.select_one(self.selectors.episode_selector)
                episode = normalize_episode(e_el.get_text(" ", strip=True)) if e_el else ""
            if not season or not episode:
                _, s_fallback, e_fallback = extract_season_episode_from_text(item.get_text(" ", strip=True))
                season = season or s_fallback
                episode = episode or e_fallback
        else:
            title, season, episode = extract_season_episode_from_text(item.get_text(" ", strip=True))

        title = re.sub(r"\s+", " ", title).strip()
        if not title or normalize_weekday(title) == weekday:
            return None
        if not season and not episode:
            # Skip entries that clearly do not contain episode/season metadata
            return None

        return AnimeEntry(
            weekday=weekday,
            title=title,
            season=season or "S01",
            episode=episode or "E01",
        )

    def _parse_with_custom_selectors(self, soup: BeautifulSoup, target_day: str) -> list[AnimeEntry]:
        entries: list[AnimeEntry] = []
        if self.selectors.day_selector:
            for block in soup.select(self.selectors.day_selector):
                header_text = " ".join(
                    [
                        str(block.get("data-day", "")),
                        str(block.get("id", "")),
                        " ".join(block.get("class", [])),
                        (block.find(["h1", "h2", "h3", "h4", "button", "summary"]) or block).get_text(
                            " ", strip=True
                        )[:40],
                    ]
                )
                if target_day.lower() not in header_text.lower() and target_day[:3].lower() not in header_text.lower():
                    continue
                item_sel = self.selectors.item_selector or "li, article, tr, .anime-item, .schedule-item, .card"
                for item in block.select(item_sel):
                    entry = self._extract_entry_from_item(item, target_day)
                    if entry:
                        entries.append(entry)
        elif self.selectors.item_selector:
            for item in soup.select(self.selectors.item_selector):
                item_day = normalize_weekday(str(item.get("data-day", "")))
                if item_day and item_day != target_day:
                    continue
                entry = self._extract_entry_from_item(item, target_day)
                if entry:
                    entries.append(entry)
        return entries

    def _parse_embedded_json(self, soup: BeautifulSoup, target_day: str) -> list[AnimeEntry]:
        entries: list[AnimeEntry] = []
        for script in soup.find_all("script"):
            raw = script.string or script.get_text() or ""
            if not raw or target_day.lower() not in raw.lower():
                continue
            if script.get("type") == "application/ld+json":
                try:
                    data = json.loads(raw)
                    entries.extend(self._extract_from_json_obj(data, target_day))
                except json.JSONDecodeError:
                    continue
        return entries

    def _extract_from_json_obj(self, data: object, target_day: str) -> list[AnimeEntry]:
        results: list[AnimeEntry] = []
        if isinstance(data, dict):
            day_match = normalize_weekday(str(data.get("day", "") or data.get("weekday", "")))
            title = str(data.get("title", "") or data.get("name", "")).strip()
            season_raw = str(data.get("season", ""))
            episode_raw = str(data.get("episode", ""))
            if day_match == target_day and title and (season_raw or episode_raw):
                results.append(
                    AnimeEntry(
                        weekday=target_day,
                        title=title,
                        season=normalize_season(season_raw) or "S01",
                        episode=normalize_episode(episode_raw) or "E01",
                    )
                )
            for key, value in data.items():
                if normalize_weekday(str(key)) == target_day and isinstance(value, list):
                    for item in value:
                        if isinstance(item, dict):
                            t = str(item.get("title", "") or item.get("name", "")).strip()
                            s = normalize_season(str(item.get("season", "")))
                            e = normalize_episode(str(item.get("episode", "")))
                            if t:
                                results.append(
                                    AnimeEntry(
                                        weekday=target_day,
                                        title=t,
                                        season=s or "S01",
                                        episode=e or "E01",
                                    )
                                )
                else:
                    results.extend(self._extract_from_json_obj(value, target_day))
        elif isinstance(data, list):
            for item in data:
                results.extend(self._extract_from_json_obj(item, target_day))
        return results

    def _parse_day_containers(self, soup: BeautifulSoup, target_day: str) -> list[AnimeEntry]:
        entries: list[AnimeEntry] = []
        day_lower = target_day.lower()
        candidates = soup.find_all(
            lambda tag: tag.name in ("section", "div", "article", "ul", "table")
            and (
                str(tag.get("data-day", "")).strip().lower() == day_lower
                or str(tag.get("id", "")).strip().lower() == day_lower
                or day_lower in [c.lower() for c in tag.get("class", [])]
            )
        )
        for container in candidates:
            items = container.find_all(["li", "article", "tr"])
            if not items:
                items = container.select(".anime-item, .schedule-item, .schedule-card, .card, .item")
            for item in items:
                entry = self._extract_entry_from_item(item, target_day)
                if entry:
                    entries.append(entry)
        return entries

    def _parse_heading_sections(self, soup: BeautifulSoup, target_day: str) -> list[AnimeEntry]:
        entries: list[AnimeEntry] = []
        for heading in soup.find_all(["h1", "h2", "h3", "h4", "strong", "button"]):
            heading_text = heading.get_text(" ", strip=True)
            if normalize_weekday(heading_text) != target_day:
                continue

            for sibling in heading.find_next_siblings():
                if sibling.name in ("h1", "h2", "h3", "h4"):
                    other_day = normalize_weekday(sibling.get_text(" ", strip=True))
                    if other_day and other_day != target_day:
                        break
                if sibling.name in ("ul", "ol", "table", "div", "section"):
                    items = sibling.find_all(["li", "tr", "article"]) or [sibling]
                    for item in items:
                        entry = self._extract_entry_from_item(item, target_day)
                        if entry:
                            entries.append(entry)
            if entries:
                break
        return entries


def _truncate_title(title: str, max_len: int) -> str:
    clean = re.sub(r"\s+", " ", title).strip()
    if len(clean) <= max_len:
        return clean
    if max_len <= 3:
        return clean[:max_len]
    return clean[: max_len - 1].rstrip() + "…"


def format_schedule_caption(
    weekday: str,
    entries: list[AnimeEntry],
    max_length: int = TELEGRAM_PHOTO_CAPTION_LIMIT,
    max_title_length: int = 58,
) -> str:
    """Format daily anime schedule using the exact required Unicode HTML design.

    Example output:
    ╭━━━━━━━━━━━━━━━━━━━━━╮
    ━━〔 WEDNESDAY 〕━━
    ╰━━━━━━━━━━━━━━━━━━━━━╯
    │
    ๏ The Detective Is Already Dead
    └ ‣ S02 • E09
    │
    ๏ Naruto Shippuden
    └ ‣ S19 • E06-07
    └─────────────────────
    """
    day_upper = normalize_weekday(weekday) or weekday.upper().strip()
    valid_entries = _deduplicate_entries(entries)
    if not valid_entries:
        raise ScraperError(f"Cannot format empty schedule for {day_upper}.")

    def _build(title_cap: int, items: list[AnimeEntry]) -> str:
        escaped_day = html.escape(day_upper, quote=False)
        lines = [
            CAPTION_TOP,
            f"━━〔 {escaped_day} 〕━━",
            CAPTION_BOTTOM,
        ]
        for entry in items:
            safe_title = html.escape(_truncate_title(entry.title, title_cap), quote=False)
            safe_season = html.escape(normalize_season(entry.season) or "S01", quote=False)
            safe_episode = html.escape(normalize_episode(entry.episode) or "E01", quote=False)
            lines.append("│")
            lines.append(f"๏ {safe_title}")
            lines.append(f"└ ‣ {safe_season} • {safe_episode}")
        lines.append(CAPTION_FOOTER)
        return "\n".join(lines)

    caption = _build(max_title_length, valid_entries)
    if len(caption) <= max_length:
        return caption

    # First gracefully shorten long titles while preserving all entries and exact layout.
    for title_cap in (42, 32, 24):
        caption = _build(title_cap, valid_entries)
        if len(caption) <= max_length:
            return caption

    # If still over Telegram's 1024-char photo caption limit, fit as many complete entries as possible.
    fitted: list[AnimeEntry] = []
    for entry in valid_entries:
        candidate = _build(32, fitted + [entry])
        if len(candidate) > max_length:
            break
        fitted.append(entry)

    if not fitted:
        raise ScraperError("Unable to fit even a single schedule entry within Telegram caption limit.")
    return _build(32, fitted)
