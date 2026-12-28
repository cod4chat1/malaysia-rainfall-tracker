from datetime import date

import pytest

from rainfall_tracker.catalog import (
    SourceAsset,
    parse_directory_listing,
    should_process,
    validate_source_url,
)


def test_parse_directory_listing_accepts_tif_and_cog():
    base = "https://data.chc.ucsb.edu/products/CHIRPS/v3.0/test/2025/"
    html = """
    <a href="chirps-v3.0.rnl.2025.01.02.cog">COG</a>
    <a href="chirps-v3.0.rnl.2025.01.03.tif">TIF</a>
    <a href="../">Parent</a>
    """
    result = parse_directory_listing(html, base)
    assert set(result) == {date(2025, 1, 2), date(2025, 1, 3)}
    assert result[date(2025, 1, 2)].endswith(".cog")


def test_unapproved_source_host_is_rejected():
    with pytest.raises(ValueError, match="Unapproved"):
        validate_source_url("https://example.com/rain.tif")


def test_replacement_rule_only_upgrades_preliminary_to_final():
    day = date(2025, 1, 1)
    prelim = SourceAsset(day, "CHIRPS_V3_PRELIM_SAT", "https://data.chc.ucsb.edu/x.tif")
    final = SourceAsset(day, "CHIRPS_V3_FINAL_RNL", "https://data.chc.ucsb.edu/x.cog")
    assert should_process(None, prelim)
    assert not should_process("CHIRPS_V3_PRELIM_SAT", prelim)
    assert should_process("CHIRPS_V3_PRELIM_SAT", final)
    assert not should_process("CHIRPS_V3_FINAL_RNL", final)



def test_final_cog_failure_uses_final_tif_and_caches_year(monkeypatch):
    from rainfall_tracker.catalog import CatalogClient, CatalogUnavailable

    client = CatalogClient()
    day = date(2026, 12, 11)
    calls = []

    def listing(url):
        calls.append(url)
        if "/cogs/" in url:
            raise CatalogUnavailable("primary failed")
        if "/final/" in url:
            return {day: url + "example.tif"}
        return {day: url + "other.tif"}

    monkeypatch.setattr(client, "_listing", listing)
    asset = client.preferred_asset(day)
    assert asset.status == "CHIRPS_V3_FINAL_RNL"
    assert "/final/" in asset.url
    assert client.preferred_asset(day) == asset
    assert len(calls) == 3


def test_both_final_catalogs_fail_but_prelim_can_fill_blanks(monkeypatch, caplog):
    from rainfall_tracker.catalog import CatalogClient, CatalogUnavailable

    client = CatalogClient()
    day = date(2026, 12, 11)

    def listing(url):
        if "/final/" in url:
            raise CatalogUnavailable("final unavailable")
        return {day: url + "example.tif"}

    monkeypatch.setattr(client, "_listing", listing)
    asset = client.preferred_asset(day)
    assert asset.status == "CHIRPS_V3_PRELIM_SAT"
    assert should_process(None, asset)
    assert not should_process("CHIRPS_V3_FINAL_RNL", asset)
    assert "Rainfall source unavailable" in caplog.text


def test_no_usable_catalog_raises_instead_of_quiet_no_data(monkeypatch):
    from rainfall_tracker.catalog import CatalogClient, CatalogUnavailable

    client = CatalogClient()

    def listing(url):
        if "/final/" in url:
            raise CatalogUnavailable("final unavailable")
        return {}

    monkeypatch.setattr(client, "_listing", listing)
    with pytest.raises(CatalogUnavailable, match="No usable"):
        client.assets_for_year(2026)

class _HeadReply:
    def __init__(self, code, mime="image/tiff"):
        self.status_code = code
        self.headers = {"Content-Type": mime}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _DatedResponse:
    def __init__(self, replies):
        self.headers = {}
        self.replies = iter(replies)
        self.calls = []

    def head(self, url, *, timeout, allow_redirects):
        assert timeout == 10
        assert not allow_redirects
        self.calls.append(url)
        return next(self.replies)


def _offline_catalog(client, monkeypatch):
    from rainfall_tracker.catalog import CatalogUnavailable

    calls = []

    def fail(url):
        calls.append(url)
        raise CatalogUnavailable("fixture unavailable")

    monkeypatch.setattr(client, "_listing", fail)
    return calls


def test_exact_fallback_prefers_official_final_then_prelim(monkeypatch):
    from rainfall_tracker.catalog import FINAL_TIF_ROOT, PRELIM_TIF_ROOT, CatalogClient

    session = _DatedResponse([_HeadReply(200), _HeadReply(404), _HeadReply(200)])
    client = CatalogClient(session=session)
    calls = _offline_catalog(client, monkeypatch)
    first = client.preferred_asset(date(2026, 11, 11))
    second = client.preferred_asset(date(2026, 12, 15))
    assert first == SourceAsset(
        date(2026, 11, 11), "CHIRPS_V3_FINAL_RNL",
        FINAL_TIF_ROOT + "2026/chirps-v3.0.rnl.2026.11.11.tif"
    )
    assert second == SourceAsset(
        date(2026, 12, 15), "CHIRPS_V3_PRELIM_SAT",
        PRELIM_TIF_ROOT + "2026/chirps-v3.0.prelim.2026.12.15.tif"
    )
    assert len(calls) == 3 and len(session.calls) == 3


def test_exact_fallback_missing_or_already_preliminary(monkeypatch):
    from rainfall_tracker.catalog import CatalogClient

    session = _DatedResponse([_HeadReply(404), _HeadReply(404), _HeadReply(404)])
    client = CatalogClient(session=session)
    _offline_catalog(client, monkeypatch)
    assert not client.preferred_asset(date(2026, 12, 16))
    assert not client.preferred_asset(
        date(2026, 12, 15), existing_status="CHIRPS_V3_PRELIM_SAT"
    )
    assert len(session.calls) == 3


@pytest.mark.parametrize("code,mime", [(429, "text/html"), (301, "image/tiff"), (200, "text/html")])
def test_direct_failure_does_not_mislabel_access_problem_as_missing(monkeypatch, code, mime):
    from rainfall_tracker.catalog import CatalogClient, CatalogUnavailable

    session = _DatedResponse([_HeadReply(code, mime), _HeadReply(404)])
    client = CatalogClient(session=session)
    _offline_catalog(client, monkeypatch)
    with pytest.raises(CatalogUnavailable, match="Dated CHIRPS|rate-limited"):
        client.preferred_asset(date(2026, 12, 15))
    assert len(session.calls) == (1 if code == 429 else 2)


def test_dated_probe_cap_is_explicit_and_makes_no_extra_request(monkeypatch):
    from rainfall_tracker.catalog import CatalogClient, DatedProbeLimitReached

    session = _DatedResponse([])
    client = CatalogClient(session=session)
    _offline_catalog(client, monkeypatch)
    client._probe_count = client._probe_limit
    with pytest.raises(DatedProbeLimitReached):
        client.preferred_asset(date(2026, 12, 15))
    assert session.calls == []

def test_verified_prelim_can_fill_blank_when_exact_final_has_transport_error(monkeypatch):
    from rainfall_tracker.catalog import CatalogClient

    session = _DatedResponse([_HeadReply(503), _HeadReply(200)])
    client = CatalogClient(session=session)
    _offline_catalog(client, monkeypatch)
    asset = client.preferred_asset(date(2026, 12, 15))
    assert asset is not None and asset.status == "CHIRPS_V3_PRELIM_SAT"
    assert len(session.calls) == 2

def test_healthy_historical_final_catalog_does_not_hide_prelim_outage(monkeypatch):
    from rainfall_tracker.catalog import FINAL_COG_ROOT, CatalogClient, CatalogUnavailable

    old = date(2026, 11, 12)
    recent = date(2026, 12, 15)
    session = _DatedResponse([_HeadReply(200)])
    client = CatalogClient(session=session)

    def listing(url):
        if url.startswith(FINAL_COG_ROOT):
            return {old: url + "verified-existing.cog"}
        raise CatalogUnavailable("preliminary listing unavailable")

    monkeypatch.setattr(client, "_listing", listing)
    assert client.preferred_asset(old).status == "CHIRPS_V3_FINAL_RNL"
    assert client.preferred_asset(recent).status == "CHIRPS_V3_PRELIM_SAT"
    assert client.preferred_asset(recent, existing_status="CHIRPS_V3_PRELIM_SAT") is None
    assert len(session.calls) == 1 and "/prelim/sat/" in session.calls[0]


@pytest.mark.parametrize(
    "first_body",
    [
        "<html><title>Service unavailable</title>Try later</html>",
        "",
        '<title>Index of /elsewhere/</title><a href="../">Parent Directory</a>',
        '<title>Index of /fixture/2026/</title><a href="../">Home</a>',
    ],
)
def test_http_ok_non_catalog_is_deferred_not_cached(first_body):
    from rainfall_tracker.catalog import (
        CatalogClient,
        CatalogUnrecognized,
        is_transient_source_error,
    )

    url = "https://data.chc.ucsb.edu/fixture/2026/"
    valid_empty = (
        '<title>Index of /fixture/2026/</title>'
        '<a href="../">Parent Directory</a>'
    )

    class ListingSession:
        headers = {}
        calls = 0

        def get(self, actual_url, **kwargs):
            assert actual_url == url
            assert not kwargs["allow_redirects"]
            self.calls += 1
            body = first_body if self.calls == 1 else valid_empty
            return type("Reply", (), {"status_code": 200, "text": body})()

    session = ListingSession()
    client = CatalogClient(session=session)
    with pytest.raises(CatalogUnrecognized) as caught:
        client._listing(url)
    assert is_transient_source_error(caught.value)
    assert client._listing(url) == {}
    assert client._listing(url) == {}
    assert session.calls == 2
