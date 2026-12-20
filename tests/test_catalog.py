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
