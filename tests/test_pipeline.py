from datetime import date

import pytest

from rainfall_tracker.catalog import SourceAsset
from rainfall_tracker.pipeline import date_range, default_date_range, select_assets


class FakeCatalog:
    def __init__(self, assets):
        self.assets = assets

    def preferred_asset(self, day, *, existing_status=None):
        return self.assets.get(day)


def test_date_range_is_inclusive_and_bounded():
    days = date_range(date(2025, 1, 1), date(2025, 1, 3))
    assert days == [date(2025, 1, 1), date(2025, 1, 2), date(2025, 1, 3)]
    with pytest.raises(ValueError):
        date_range(date(2025, 1, 2), date(2025, 1, 1))
    with pytest.raises(ValueError, match="predates this Sheet's calendar start"):
        date_range(date(2012, 12, 31), date(2013, 1, 1))


def test_default_range_ends_yesterday():
    days = default_date_range(date(2025, 1, 10), 3)
    assert days == [date(2025, 1, 7), date(2025, 1, 8), date(2025, 1, 9)]


def test_asset_selection_respects_status_and_run_cap():
    days = [date(2025, 1, day) for day in range(1, 5)]
    assets = {
        days[0]: SourceAsset(days[0], "CHIRPS_V3_PRELIM_SAT", "https://data.chc.ucsb.edu/1.tif"),
        days[1]: SourceAsset(days[1], "CHIRPS_V3_FINAL_RNL", "https://data.chc.ucsb.edu/2.cog"),
        days[2]: SourceAsset(days[2], "CHIRPS_V3_FINAL_RNL", "https://data.chc.ucsb.edu/3.cog"),
    }
    selected, missing, skipped = select_assets(
        days,
        FakeCatalog(assets),
        {
            days[0]: "CHIRPS_V3_PRELIM_SAT",
            days[1]: "CHIRPS_V3_PRELIM_SAT",
            days[2]: None,
            days[3]: None,
        },
        max_dates=1,
    )
    assert [asset.day for asset in selected] == [days[2]]
    assert missing == [days[3]]
    assert set(skipped) == {days[0], days[1]}


def test_revision_queue_does_not_block_a_five_day_fresh_release():
    days = [date(2026, 12, d) for d in range(1, 16)]
    assets = {
        day: SourceAsset(
            day, "CHIRPS_V3_FINAL_RNL" if i < 10 else "CHIRPS_V3_PRELIM_SAT",
            "https://data.chc.ucsb.edu/test.tif",
        )
        for i, day in enumerate(days)
    }
    old = dict.fromkeys(days[:10], "CHIRPS_V3_PRELIM_SAT")
    selected, missing, skipped = select_assets(days, FakeCatalog(assets), old, max_dates=10)
    assert [a.day for a in selected] == days[10:] + days[:5]
    assert not missing
    assert skipped == days[5:10]
