from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from datetime import date
from urllib.parse import urljoin, urlparse

import requests

LOGGER = logging.getLogger(__name__)


class CatalogUnavailable(RuntimeError):
    """A bounded catalog request exhausted its retries."""


class CatalogRateLimited(CatalogUnavailable):
    """Publisher requested that all requests to this host stop for this run."""


class CatalogUnrecognized(CatalogUnavailable):
    """An HTTP 200 response did not contain a recognizable directory listing."""


class DatedProbeLimitReached(CatalogUnavailable):
    """Bounded exact-object checks are exhausted for this invocation."""


def is_transient_source_error(error: BaseException | None) -> bool:
    # Only expected publisher availability failures are deferrable. Never
    # defer TLS validation, invalid rainfall assets, local I/O or Sheets errors.
    while error is not None:
        if isinstance(error, CatalogRateLimited | CatalogUnrecognized):
            return True
        if isinstance(error, requests.exceptions.SSLError):
            return False
        if isinstance(error, requests.Timeout | requests.ConnectionError):
            return True
        if isinstance(error, requests.HTTPError) and error.response is not None:
            return error.response.status_code in (500, 502, 503, 504)
        error = error.__cause__
    return False


APPROVED_HOST = "data.chc.ucsb.edu"
FINAL_COG_ROOT = (
    "https://data.chc.ucsb.edu/products/CHIRPS/v3.0/daily/final/rnl/cogs/"
)
FINAL_TIF_ROOT = "https://data.chc.ucsb.edu/products/CHIRPS/v3.0/daily/final/rnl/"
PRELIM_TIF_ROOT = "https://data.chc.ucsb.edu/products/CHIRPS/v3.0/daily/prelim/sat/"

_HREF = re.compile(r"""href=["']([^"'?#]+)["']""", re.IGNORECASE)
_DATE = re.compile(r"(?P<year>19\d{2}|20\d{2})\.(?P<month>\d{2})\.(?P<day>\d{2})")


@dataclass(frozen=True)
class SourceAsset:
    day: date
    status: str
    url: str


def validate_source_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != APPROVED_HOST:
        raise ValueError(f"Unapproved source URL: {url}")


def is_empty_directory_index(html: str, base_url: str) -> bool:
    # Require the requested directory path and an index navigation marker,
    # not merely an HTTP success or a page with no links.
    path = re.escape(urlparse(base_url).path)
    index_title = rf"<(title|h1)\b[^>]*>\s*Index of\s+{path}\s*</\1\s*>"
    parent_link = (
        r"""href\s*=\s*["'](?:\.\./|/[^"']*/?)["'][^>]*>"""
        r"\s*Parent Directory\s*</a\s*>"
    )
    return bool(
        re.search(index_title, html, re.IGNORECASE)
        and re.search(parent_link, html, re.IGNORECASE)
    )


def parse_directory_listing(html: str, base_url: str) -> dict[date, str]:
    validate_source_url(base_url)
    assets: dict[date, str] = {}
    for href in _HREF.findall(html):
        match = _DATE.search(href)
        if not match or not href.lower().endswith((".tif", ".cog")):
            continue
        try:
            day = date(
                int(match.group("year")),
                int(match.group("month")),
                int(match.group("day")),
            )
        except ValueError:
            continue
        url = urljoin(base_url, href)
        validate_source_url(url)
        assets[day] = url
    return assets


class CatalogClient:
    def __init__(
        self,
        *,
        timeout_seconds: int = 60,
        attempts: int = 4,
        session: requests.Session | None = None,
    ) -> None:
        self.timeout_seconds = timeout_seconds
        self.attempts = attempts
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = "malaysia-rainfall-tracker/0.1"
        self._cache: dict[str, dict[date, str]] = {}
        self._year_cache: dict[int, tuple[dict[date, str], dict[date, str]]] = {}
        self._unavailable_years: set[int] = set()
        self._prelim_errors: dict[int, CatalogUnavailable] = {}
        self._verified_dated_days: set[date] = set()
        # Repeated per-day endpoint errors must not turn a short outage into a storm.
        self._probe_limit = 24
        self._probe_count = 0

    def _listing(self, base_url: str) -> dict[date, str]:
        if base_url in self._cache:
            return self._cache[base_url]
        validate_source_url(base_url)
        last_error: Exception | None = None
        listing_attempts = min(self.attempts, 2)
        for attempt in range(listing_attempts):
            try:
                response = self.session.get(
                    base_url,
                    timeout=min(self.timeout_seconds, 15),
                    allow_redirects=False,
                )
                if response.status_code == 404:
                    self._cache[base_url] = {}
                    return {}
                if response.status_code == 429:
                    raise CatalogRateLimited(f"CHIRPS catalog rate limited: {base_url}")
                if response.status_code != 200:
                    response.raise_for_status()
                    raise CatalogUnavailable(
                        f"Unexpected CHIRPS catalog HTTP {response.status_code}: {base_url}"
                    )
                result = parse_directory_listing(response.text, base_url)
                if not result and not is_empty_directory_index(response.text, base_url):
                    raise CatalogUnrecognized(f"Unrecognized CHIRPS directory index: {base_url}")
                self._cache[base_url] = result
                return result
            except requests.RequestException as exc:
                last_error = exc
                if attempt + 1 < listing_attempts:
                    time.sleep(min(2**attempt, 8))
        raise CatalogUnavailable(f"Could not read CHIRPS catalog {base_url}") from last_error

    def assets_for_year(self, year: int) -> tuple[dict[date, str], dict[date, str]]:
        if year in self._year_cache:
            return self._year_cache[year]
        errors: list[CatalogUnavailable] = []

        def read(root: str) -> dict[date, str]:
            try:
                return self._listing(f"{root}{year}/")
            except CatalogRateLimited:
                raise
            except CatalogUnavailable as exc:
                errors.append(exc)
                if root == PRELIM_TIF_ROOT:
                    self._prelim_errors[year] = exc
                LOGGER.warning("Rainfall source unavailable: %s", exc)
                return {}

        final = read(FINAL_COG_ROOT) or read(FINAL_TIF_ROOT)
        prelim = read(PRELIM_TIF_ROOT)
        if errors and not (final or prelim):
            self._unavailable_years.add(year)
            raise CatalogUnavailable(f"No usable CHIRPS catalog for {year}") from errors[-1]
        self._year_cache[year] = final, prelim
        return final, prelim

    def _dated_tiff(self, day: date, root: str, stage: str, product: str) -> SourceAsset | None:
        if self._probe_count >= self._probe_limit:
            raise DatedProbeLimitReached("CHIRPS dated TIFF probe limit reached")
        name = f"chirps-v3.0.{stage}.{day:%Y.%m.%d}.tif"
        url = f"{root}{day.year}/{name}"
        validate_source_url(url)
        self._probe_count += 1
        try:
            with self.session.head(
                url, timeout=min(self.timeout_seconds, 10), allow_redirects=False
            ) as response:
                if response.status_code == 404:
                    return None
                if response.status_code == 429:
                    raise CatalogRateLimited(f"CHIRPS rate-limited dated object lookup: {url}")
                if response.status_code != 200:
                    raise CatalogUnavailable(
                        f"Dated CHIRPS TIFF HEAD HTTP {response.status_code}: {url}"
                    )
                mime = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                if mime not in ("image/tiff", "image/geotiff", "application/octet-stream"):
                    raise CatalogUnavailable(f"Dated CHIRPS endpoint did not return a TIFF: {url}")
                self._verified_dated_days.add(day)
                LOGGER.info("Dated rainfall object verified: %s", url)
                return SourceAsset(day, product, url)
        except requests.RequestException as exc:
            raise CatalogUnavailable(f"Could not check dated CHIRPS TIFF {url}") from exc

    def preferred_asset(
        self, day: date, *, existing_status: str | None = None
    ) -> SourceAsset | None:
        if day.year not in self._unavailable_years:
            try:
                final, prelim = self.assets_for_year(day.year)
            except CatalogRateLimited:
                raise
            except CatalogUnavailable:
                LOGGER.warning(
                    "CHIRPS catalogs unavailable for %s; checking exact dated TIFFs", day.year
                )
        if day.year in self._unavailable_years:
            if existing_status == "CHIRPS_V3_FINAL_RNL":
                return None
            # Try Final first. A verified Preliminary can fill a blank when
            # Final transport is unavailable, but cannot replace any existing data.
            final_error: CatalogUnavailable | None = None
            try:
                final_asset = self._dated_tiff(day, FINAL_TIF_ROOT, "rnl", "CHIRPS_V3_FINAL_RNL")
            except (CatalogRateLimited, DatedProbeLimitReached):
                raise
            except CatalogUnavailable as exc:
                if existing_status:
                    raise
                final_error = exc
                final_asset = None
            if final_asset is not None or existing_status == "CHIRPS_V3_PRELIM_SAT":
                return final_asset
            preliminary_asset = self._dated_tiff(
                day, PRELIM_TIF_ROOT, "prelim", "CHIRPS_V3_PRELIM_SAT"
            )
            if preliminary_asset is None and final_error is not None:
                raise final_error
            return preliminary_asset

        if day in final:
            return SourceAsset(day, "CHIRPS_V3_FINAL_RNL", final[day])
        if day in prelim:
            return SourceAsset(day, "CHIRPS_V3_PRELIM_SAT", prelim[day])
        if not existing_status and day.year in self._prelim_errors:
            return self._dated_tiff(day, PRELIM_TIF_ROOT, "prelim", "CHIRPS_V3_PRELIM_SAT")
        return None


    def unresolved_preliminary(
        self, candidates: list[date], existing_statuses: dict[date, str | None]
    ) -> set[date]:
        """A transport failure is not evidence that a new daily release is absent."""
        unresolved: set[date] = set()
        for day in candidates:
            error = self._prelim_errors.get(day.year)
            if error is None or existing_statuses.get(day) or day in self._verified_dated_days:
                continue
            final, preliminary = self._year_cache.get(day.year, ({}, {}))
            if day in final or day in preliminary:
                continue
            if not is_transient_source_error(error):
                raise error
            unresolved.add(day)
        return unresolved


def should_process(existing_status: str | None, asset: SourceAsset | None) -> bool:
    if asset is None:
        return False
    if not existing_status:
        return True
    return (
        existing_status == "CHIRPS_V3_PRELIM_SAT"
        and asset.status == "CHIRPS_V3_FINAL_RNL"
    )

