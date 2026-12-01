# Daily update operations

The Google Sheet is updated by `.github/workflows/daily-rainfall.yml` at 00:30 UTC (08:30 Malaysia time). The scheduled workflow runs from the default `master` branch.

## Public repository inactivity

GitHub can automatically disable scheduled workflows after 60 days without repository activity. Scheduled workflow runs and sheet writes should not be treated as repository edits. Review the last commit date before the 60-day mark and make a useful maintenance change if needed. Check the Actions tab to confirm the Daily rainfall update workflow remains enabled.

## After an interruption

1. Open the Actions tab and enable the Daily rainfall update workflow if GitHub disabled it.
2. Run it manually with `mode: recent`; review its log and the Google Sheet's latest available dates.
3. If more dates are missing than the recent mode can cover, use the existing backfill workflow for the missing date range in manageable batches.
4. Confirm the Daily_State_Rainfall, State_Daily_Matrix, Monthly_Summary, and Data_Quality sheets reflect the recovered dates.

Keep the service account secret and spreadsheet ID in GitHub Actions secrets. Do not commit credentials to this repository.

## Maintenance check — 2026-12-01

- Repository: `master` last had commit `3e530a2` on 2026-10-13 before this check. The scheduled Daily rainfall update continued to trigger; the 2026-11-30 run succeeded ([run 46384775838](https://github.com/cod4chat1/malaysia-rainfall-tracker/actions/runs/46384775838)).
- Sheet: `Dashboard` and `Mobile Rainfall` show 2026-11-25 as the latest rainfall date. `State_Daily_Matrix` contains values through that date; its 2026-11-26 onward rows have dates but no rainfall values. `Data_Quality` records the last data-writing success on 2026-11-28 (5 preliminary dates, 0 final dates, 0 failures). The 2026-11-30 run recorded `no_new_data` (0 processed dates, 4 missing source dates, 0 failures). This is consistent with CHIRPS publication lag and is not a job failure.
- The 2026-11-27 and 2026-11-29 scheduled jobs failed while reading the CHIRPS final catalog for 2026; the 2026-11-30 scheduled job completed. No code or Sheet repair was needed for these intermittent source-read failures. Continue checking for a newer published date and investigate if failures persist or the rainfall date stops advancing beyond the normal source delay.
- Action: reviewed the workflow, job logs, and Sheet, then documented this check. No manual data write or workflow change was made.
