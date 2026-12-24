from datetime import date
from types import SimpleNamespace

import pytest
import requests

from rainfall_tracker import cli
from rainfall_tracker.catalog import CatalogRateLimited, CatalogUnavailable


@pytest.fixture
def setup(monkeypatch):
    recorded, requested = date(2026, 12, 15), date(2026, 12, 23)
    history = SimpleNamespace(
        ensure_through=lambda *args: None,
        get_statuses=lambda *args: {recorded: "CHIRPS_V3_PRELIM_SAT", requested: None},
        write_records=lambda *args: pytest.fail("unexpected rainfall write"),
    )
    monkeypatch.setattr(cli, "_resolve_days", lambda *_: [recorded, requested])
    catalog = SimpleNamespace(unresolved_preliminary=lambda *args: set())
    monkeypatch.setattr(cli, "CatalogClient", lambda **_: catalog)
    monkeypatch.setattr(cli.Settings, "from_env", lambda: SimpleNamespace(
        max_dates_per_run=10,
        max_sheets_requests=50,
        request_timeout_seconds=60,
        boundary_path=None,
        weights_path=None,
    ))
    monkeypatch.setattr(cli.SheetStore, "from_env", lambda **_: history)
    monkeypatch.setattr(cli, "load_weights", lambda *args, **kwargs: None)


@pytest.mark.parametrize("cause", (requests.Timeout, requests.ConnectionError))
def test_scheduled_run_defers_transport_with_explicit_cutoff(setup, monkeypatch, capsys, cause):
    def unavailable(*args, **kwargs):
        raise CatalogUnavailable("catalog unavailable") from cause()
    monkeypatch.setattr(cli, "select_assets", unavailable)
    assert cli.main(["run", "--defer-source"]) == 0
    result = cli.json.loads(capsys.readouterr().err.splitlines()[-1])
    assert result["outcome"] == "source_deferred"
    assert result["latest_observed_date"] == "2026-12-15"
    assert result["stale"] is True
    assert result["records"] == 0


def test_rate_limit_not_silenced_for_manual_runs(setup, monkeypatch):
    def unavailable(*args, **kwargs):
        raise CatalogRateLimited("CHIRPS rate-limited")
    monkeypatch.setattr(cli, "select_assets", unavailable)
    assert cli.main(["run"]) == 1


def test_scheduled_run_does_not_hide_bad_source_data(setup, monkeypatch):
    def unavailable(*args, **kwargs):
        raise CatalogUnavailable("Dated CHIRPS endpoint did not return a TIFF")
    monkeypatch.setattr(cli, "select_assets", unavailable)
    assert cli.main(["run", "--defer-source"]) == 1


def test_smoke_with_no_measurements_fails(setup, monkeypatch):
    monkeypatch.setattr(cli, "select_assets", lambda *args, **kwargs: ([], [], []))
    monkeypatch.setattr(cli, "process_assets", lambda *args: ())
    assert cli.main(["smoke", "--date", "2026-12-15"]) == 1


def test_missing_preliminary_not_reported_as_healthy_no_data(setup, monkeypatch, capsys):
    catalog = SimpleNamespace(unresolved_preliminary=lambda *args: {date(2026, 12, 23)})
    monkeypatch.setattr(cli, "CatalogClient", lambda **kwargs: catalog)
    monkeypatch.setattr(
        cli, "select_assets", lambda *args, **kwargs: ([], [date(2026, 12, 23)], [])
    )
    monkeypatch.setattr(cli, "process_assets", lambda *args: ())
    # The audit log is permitted, but the tracker does not call write_records for empties.
    history = SimpleNamespace(
        ensure_through=lambda *args: None,
        get_statuses=lambda *args: {date(2026, 12, 15): "CHIRPS_V3_FINAL_RNL"},
        prune_quality_logs=lambda **kwargs: None,
        append_quality=lambda *args: None,
        request_count=0,
    )
    monkeypatch.setattr(cli.SheetStore, "from_env", lambda **kwargs: history)
    assert cli.main(["run", "--defer-source"]) == 0
    result = cli.json.loads(capsys.readouterr().err.splitlines()[-1])
    assert result["outcome"] == "source_deferred"
    assert result["preliminary_dates_unverified"] == 1
    assert result["missing_dates"] == 0

@pytest.mark.parametrize("status", ("CHIRPS_V3_FINAL_RNL", "CHIRPS_V3_PRELIM_SAT"))
def test_already_recorded_date_not_reported_as_unknown_preliminary(status):
    from rainfall_tracker.catalog import CatalogClient

    day = date(2026, 12, 23)
    client = CatalogClient()
    client._prelim_errors[day.year] = CatalogUnavailable()
    assert client.unresolved_preliminary([day], {day: status}) == set()


def test_catalog_transport_marks_only_unverified_blank_dates(monkeypatch):
    from rainfall_tracker.catalog import FINAL_COG_ROOT, CatalogClient

    known, missing = date(2026, 11, 12), date(2026, 12, 23)
    client = CatalogClient()

    def listing(url):
        if url.startswith(FINAL_COG_ROOT):
            return {known: url + "known.cog"}
        try:
            raise requests.Timeout("test")
        except requests.Timeout as exc:
            raise CatalogUnavailable("Preliminary listing unavailable") from exc

    monkeypatch.setattr(client, "_listing", listing)
    monkeypatch.setattr(client, "_dated_tiff", lambda *args: None)
    assert client.preferred_asset(known).status == "CHIRPS_V3_FINAL_RNL"
    assert client.preferred_asset(missing) is None
    assert client.unresolved_preliminary([known, missing], {}) == {missing}

    client._verified_dated_days.add(missing)
    assert client.unresolved_preliminary([missing], {}) == set()
