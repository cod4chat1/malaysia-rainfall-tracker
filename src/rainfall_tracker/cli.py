from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import UTC, date, datetime
from pathlib import Path

from .catalog import CatalogClient, CatalogUnavailable, is_transient_source_error
from .config import Settings
from .constants import STATE_ORDER
from .pipeline import date_range, default_date_range, process_assets, select_assets
from .sheets import SheetStore
from .weights import build_weights, load_weights


def _day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("date must use YYYY-MM-DD") from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rainfall-tracker",
        description="Aggregate CHIRPS v3 rainfall for Malaysian states.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    weights = sub.add_parser("build-weights", help="Build spatial weights")
    weights.add_argument("--boundaries", type=Path)
    weights.add_argument("--output", type=Path)

    init = sub.add_parser("init-sheet", help="Initialize Google Sheet tabs")
    init.add_argument("--through", type=_day)

    sub.add_parser(
        "migrate-calendar-start",
        help="Safely prepend calendar rows when moving the configured start earlier",
    )
    sub.add_parser(
        "refresh-dashboard",
        help="Create or refresh the Google Sheets rainfall dashboard",
    )

    run = sub.add_parser("run", help="Process recent or explicit dates")
    run.add_argument("--start-date", type=_day)
    run.add_argument("--end-date", type=_day)
    run.add_argument("--dry-run", action="store_true")
    run.add_argument("--max-dates", type=int)
    run.add_argument("--defer-source", action="store_true", help=argparse.SUPPRESS)

    backfill = sub.add_parser("backfill", help="Process a bounded historical range")
    backfill.add_argument("--start-date", required=True, type=_day)
    backfill.add_argument("--end-date", required=True, type=_day)
    backfill.add_argument("--dry-run", action="store_true")
    backfill.add_argument("--max-dates", type=int, default=366)

    smoke = sub.add_parser("smoke", help="No-write live-source smoke test")
    smoke.add_argument("--date", required=True, type=_day)

    return parser


def _resolve_days(args: argparse.Namespace, settings: Settings) -> list[date]:
    if args.command == "smoke":
        return [args.date]
    if args.command == "backfill":
        days = date_range(args.start_date, args.end_date)
        if len(days) > 366:
            raise ValueError("Backfill range is limited to 366 days per invocation")
        return days
    if bool(args.start_date) != bool(args.end_date):
        raise ValueError("--start-date and --end-date must be supplied together")
    if args.start_date:
        return date_range(args.start_date, args.end_date)
    return default_date_range(date.today(), settings.lookback_days)


def _records_json(records) -> str:
    values = []
    for record in records:
        values.append(
            {
                "date": record.day.isoformat(),
                "state": record.state,
                "average_mm": round(record.average_mm, 3),
                "median_mm": round(record.median_mm, 3),
                "maximum_mm": round(record.maximum_mm, 3),
                "valid_area_pct": round(record.valid_area_pct, 3),
                "status": record.data_status,
            }
        )
    return json.dumps(values, indent=2)


def _freshness(days, observed) -> dict:
    latest = max(observed, default=None)
    # An ordinary preliminary release can lag several days (pentad cadence).
    # After eight missing days surface the cutoff, not a generic run failure.
    lag = (max(days) - latest).days if latest else None
    return {
        "latest_observed_date": latest.isoformat() if latest else None,
        "stale": latest is None or lag >= 8,
    }


def _run(args: argparse.Namespace, settings: Settings) -> int:
    started = datetime.now(UTC)
    run_id = str(uuid.uuid4())
    days = _resolve_days(args, settings)
    max_dates = getattr(args, "max_dates", None) or settings.max_dates_per_run
    if max_dates <= 0:
        raise ValueError("--max-dates must be positive")
    dry_run = args.command == "smoke" or bool(args.dry_run)
    store = None if dry_run else SheetStore.from_env(max_requests=settings.max_sheets_requests)
    if store:
        store.ensure_through(max(days))
        statuses = store.get_statuses(days)
    else:
        statuses = {day: None for day in days}
    catalog = CatalogClient(timeout_seconds=settings.request_timeout_seconds)
    can_defer = args.command == "run" and args.defer_source and not dry_run
    try:
        selected, missing, skipped = select_assets(
            days,
            catalog,
            statuses,
            max_dates=max_dates,
        )
        unresolved_preliminary = catalog.unresolved_preliminary(missing + skipped, statuses)
        if unresolved_preliminary and not can_defer:
            raise CatalogUnavailable("CHIRPS Preliminary catalog could not confirm requested dates")
        weights = load_weights(settings.weights_path, boundary_path=settings.boundary_path)
        records = process_assets(selected, weights, settings)
    except (CatalogUnavailable, RuntimeError) as exc:
        if not can_defer or not is_transient_source_error(exc):
            raise
        print("CHIRPS temporarily unavailable; rainfall records unchanged.", file=sys.stderr)
        print(json.dumps({
            "outcome": "source_deferred",
            "requested_dates": len(days),
            "processed_dates": 0,
            "records": 0,
            "unchecked_dates": len(days),
            **_freshness(days, (day for day, status in statuses.items() if status)),
        }, sort_keys=True), file=sys.stderr)
        return 0
    if args.command == "smoke" and len(records) != len(STATE_ORDER):
        raise RuntimeError("Smoke requires one complete set of 16 state readings")
    if records and len(records) % len(STATE_ORDER) != 0:
        return 2
    records_by_day = {record.day: record.data_status for record in records}
    preliminary_dates = sum(
        status == "CHIRPS_V3_PRELIM_SAT" for status in records_by_day.values()
    )
    final_dates = sum(
        status == "CHIRPS_V3_FINAL_RNL" for status in records_by_day.values()
    )
    if dry_run:
        print(_records_json(records))
    elif store:
        if records:
            store.write_records(records)
            store.rebuild_months({record.day.replace(day=1) for record in records})
            store.refresh_dashboard(settings.weights_path)
        finished = datetime.now(UTC)
        store.prune_quality_logs(now=finished)
        result = (
            "partial_source_deferred" if records else "source_deferred"
        ) if unresolved_preliminary else ("success" if records else "no_new_data")
        store.append_quality(
            [
                run_id,
                started.isoformat(),
                finished.isoformat(),
                min(days).isoformat(),
                max(days).isoformat(),
                len({record.day for record in records}),
                preliminary_dates,
                final_dates,
                len(set(missing) - unresolved_preliminary),
                0,
                store.request_count + 1,
                result,
            ]
        )
    print(
        json.dumps(
            {
                "outcome": (
                    "partial_source_deferred" if records else "source_deferred"
                ) if unresolved_preliminary else ("updated" if records else "no_new_data"),
                "preliminary_dates_unverified": len(unresolved_preliminary),
                **_freshness(
                    days, (*records_by_day, *(day for day, status in statuses.items() if status))
                ),
                "requested_dates": len(days),
                "processed_dates": len({record.day for record in records}),
                "preliminary_dates": preliminary_dates,
                "final_dates": final_dates,
                "records": len(records),
                "missing_dates": len(set(missing) - unresolved_preliminary),
                "skipped_dates": len(skipped),
                "dry_run": dry_run,
            },
            sort_keys=True,
        ),
        file=sys.stderr,
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = Settings.from_env()
    try:
        if args.command == "build-weights":
            result = build_weights(
                args.boundaries or settings.boundary_path,
                args.output or settings.weights_path,
            )
            print(
                json.dumps(
                    {
                        "states": len(result.states),
                        "window": [
                            int(result.window.row_off),
                            int(result.window.col_off),
                            int(result.window.height),
                            int(result.window.width),
                        ],
                        "boundary_sha256": result.boundary_sha256,
                    }
                )
            )
            return 0
        if args.command == "init-sheet":
            store = SheetStore.from_env(max_requests=settings.max_sheets_requests)
            store.init_sheet(through=args.through)
            print(f"Sheet initialized using {store.request_count} API requests")
            return 0
        if args.command == "migrate-calendar-start":
            store = SheetStore.from_env(max_requests=settings.max_sheets_requests)
            changed = store.migrate_calendar_start()
            action = "migrated" if changed else "already current"
            print(
                f"Sheet calendar is {action} at "
                f"{store.calendar_start().isoformat()} using "
                f"{store.request_count} API requests"
            )
            return 0
        if args.command == "refresh-dashboard":
            store = SheetStore.from_env(max_requests=settings.max_sheets_requests)
            snapshot = store.refresh_dashboard(settings.weights_path)
            print(
                "Dashboard refreshed through "
                f"{snapshot.latest_date.isoformat()} using "
                f"{store.request_count} API requests"
            )
            return 0
        return _run(args, settings)
    except (RuntimeError, ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
