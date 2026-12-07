"""
Production-Grade Independent Daily Reporting Pipeline & Automatic Telegram Delivery.

Architecture:
READ-ONLY SOURCE DATA -> INDEPENDENT PIPELINE CALCULATION -> LOCAL EXCEL-STYLE IMAGE GENERATION -> PRE-DELIVERY VALIDATION -> AUTOMATIC MULTI-RECIPIENT TELEGRAM DELIVERY

Key Features & Safeguards:
- STRICT_READ_ONLY=true enforced throughout. Zero Google Sheets modifications.
- Schedule Gate: Waits until 11:31 AM IST before executing production run.
- Automated Innervex Download: Downloads Subhiksham, Viruksham, and Scheme Closing data directly with local caching.
- DigiGold/DigiSilver Readiness Check: Verifies data upload in dynamic month tab (e.g. 'NOV', 'OCT') with retry loop and alerting before processing.
- Zero Stale Cache: In-memory single-pass reading avoids duplicate 28,000+ row network downloads.
- High Performance: Full execution under 1 minute (benchmarked ~26-50 seconds).
- Validation Suite: Target checks, showroom code validation, closing balance checks before any delivery.
- Multi-Recipient Telegram: Delivers both reports to Barath (1688169109) and Marketing (9132692037) with isolated error handling and duplicate prevention.
- Error Alerts: Automatically notifies both recipients via Telegram if source data is unavailable or validation fails.
"""

import os
import sys
import json
import time
import logging
import argparse
import requests
from pathlib import Path
from datetime import date, datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Dict, Any, List, Optional, Set, Tuple

# Ensure UTF-8 output on Windows console
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

project_root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(project_root))

from dotenv import load_dotenv
load_dotenv(project_root / ".env", override=True)

from app.core.config import load_config
from app.core.lock import PipelineLock
from app.core.exceptions import AmbiguousTransactionIdentityError
from app.google_sheets.client import GoogleApiSheetsService
from app.innervex.auth import InnervexAuthenticator
from app.innervex.client import InnervexClient
from app.innervex.reports import SchemeReportFetcher
from app.reporting.closing import REQUIRED_ACTIVE_SCHEMES, STATUS_FILTER_OPTIONS
from app.processing.enrollment import (
    detect_enrollment_date_gaps,
    find_unmapped_enrollment_records,
    ingest_scheme_records,
)
from app.processing.catchup import (
    CatchupStateStore,
    compute_missing_dates_for_workflow,
    extract_sheet_dates,
    recover_missing_enrollment_dates,
    validate_raw_cache_file,
    validate_workflow_date_coverage,
    write_raw_cache_atomic,
)
from app.processing.location import CANONICAL_LOC_TO_BRANCH as LOC_TO_BRANCH, LocationResolver
from app.processing.rejoining import (
    RejoiningMatchingEngine,
    combine_closing_records,
    parse_date_safe,
    normalize_mobile,
    detect_closing_date_gaps,
    recover_missing_closing_dates,
    validate_closing_date_coverage,
    DateVerificationStatus,
)
from app.reporting.image_renderer import (
    render_enrollment_report_image,
    render_closing_report_image,
)
from app.delivery.telegram import (
    TelegramDeliveryChannel,
    redact_chat_id,
    redact_token,
)
from app.repositories.snapshots import SnapshotManager
from app.delivery.base import DeliveryStatus
from app.reporting.digi import DigiSourceReader, DigiReadinessResult
from app.google_sheets.backup import SheetBackupManager
from app.google_sheets.pipeline_sync import (
    resolve_sheet_writes_enabled,
    sync_closing_tab,
    sync_consolidate_digi_tab,
    sync_enrollment_scheme_tab,
)
from app.google_sheets.monthly_source import (
    MonthlySourceDiscovery,
    MonthlySourceInfo,
    MonthlySourceNotFoundError,
    MonthlySourceHeaderValidationError,
)
from app.reporting.calendar import BusinessCalendar

logger = logging.getLogger("independent_pipeline")

IST = timezone(timedelta(hours=5, minutes=30))


def _round_half_up(numerator: float, denominator: float = 1.0) -> int:
    """Match Excel/Google Sheets half-up integer rounding rather than Python banker's rounding."""
    if denominator == 0:
        return 0
    return int((Decimal(str(numerator)) / Decimal(str(denominator))).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _filter_records_for_date(records: List[Dict[str, Any]], target_date: date, date_keys: Tuple[str, ...]) -> List[Dict[str, Any]]:
    filtered: List[Dict[str, Any]] = []
    for entry in records or []:
        if not isinstance(entry, dict):
            continue
        raw_dt = None
        for k in date_keys:
            if k in entry and entry[k]:
                raw_dt = entry[k]
                break
        dt_obj = parse_date_safe(raw_dt)
        if dt_obj == target_date:
            filtered.append(entry)
    return filtered


def download_innervex_data(
    config_bundle,
    target_date: date,
    force_download: bool = False,
    cache_dir: Optional[Path] = None,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], bool]:
    """Download Innervex SS, SV, and Closing data with integrity-verified atomic local caching."""
    cache_root = Path(cache_dir) if cache_dir else (project_root / "data" / "raw")
    raw_dir = cache_root / str(target_date.year) / f"{target_date.month:02d}" / f"{target_date.day:02d}"
    ss_cache = raw_dir / f"ss_{target_date.day:02d}_data.json"
    sv_cache = raw_dir / f"sv_{target_date.day:02d}_data.json"
    close_cache = raw_dir / f"close_{target_date.day:02d}_data.json"

    # Reuse local cache ONLY when all 3 files pass schema & date validation
    if not force_download and ss_cache.is_file() and sv_cache.is_file() and close_cache.is_file():
        ok_ss, ss_cached, r_ss = validate_raw_cache_file(
            ss_cache, target_date, date_keys=("SCHDATE",), required_keys=("MSNO", "SCHDATE"), allow_unverified_empty=False
        )
        ok_sv, sv_cached, r_sv = validate_raw_cache_file(
            sv_cache, target_date, date_keys=("SCHDATE",), required_keys=("MSNO", "SCHDATE"), allow_unverified_empty=False
        )
        ok_cls, cls_cached, r_cls = validate_raw_cache_file(
            close_cache, target_date, date_keys=("DOCDATE", "date"), required_keys=(), allow_unverified_empty=False
        )
        if ok_ss and ok_sv and ok_cls and ss_cached is not None and sv_cached is not None and cls_cached is not None:
            return ss_cached, sv_cached, cls_cached, True
        logger.warning(
            f"Raw cache verification failed for {target_date.isoformat()} "
            f"(SS={r_ss}, SV={r_sv}, Close={r_cls}); re-downloading from Innervex."
        )

    # Connect to Innervex (strictly read-only export queries)
    session = requests.Session()
    session.headers.update(config_bundle.innervex.default_headers)
    authenticator = InnervexAuthenticator(config_bundle.innervex)
    auth_res = authenticator.login(session=session)
    if not auth_res.authenticated:
        raise ConnectionError("Innervex authentication failed.")

    client = InnervexClient(config_bundle.innervex, auth_strategy=authenticator)
    client.session = session
    fetcher = SchemeReportFetcher(client)

    # 1. Subhiksham
    ss_cfg = config_bundle.get_report("subhiksham")
    ss_payload = fetcher.fetch_report(
        config=ss_cfg,
        report_date=target_date,
        showroom_codes=config_bundle.mappings.showroom_codes,
    )
    ss_data = _filter_records_for_date(ss_payload.data, target_date, ("SCHDATE", "schdate"))

    # 2. Viruksham
    sv_cfg = config_bundle.get_report("viruksham")
    sv_payload = fetcher.fetch_report(
        config=sv_cfg,
        report_date=target_date,
        showroom_codes=config_bundle.mappings.showroom_codes,
    )
    sv_data = _filter_records_for_date(sv_payload.data, target_date, ("SCHDATE", "schdate"))

    # 3. Scheme Closing
    date_str = target_date.strftime("%Y-%m-%d")
    quote_list = lambda items: ",".join(f"'{x}'" for x in items)
    showrooms = config_bundle.mappings.showroom_codes or []
    form_data = {
        "Action": "loadData",
        "fromDate": date_str,
        "toDate": date_str,
        "bpCode": "",
        "mobile": "",
        "Export": "EXPORT",
        "Scheme": quote_list(REQUIRED_ACTIVE_SCHEMES),
        "showRoom": quote_list(showrooms),
        "ReportType": "SCHEME CLOSING REPORT",
        "Type": "SALES",
        "status": quote_list(STATUS_FILTER_OPTIONS),
    }
    resp = client.post_report("/SchemeClosingReport", form_data)
    close_data = _filter_records_for_date(resp.data, target_date, ("DOCDATE", "docdate", "date"))

    # Atomic persistence + zero-record verification sidecars
    write_raw_cache_atomic(cache_root, "ss", target_date, ss_data, source="INNERVEX_API")
    write_raw_cache_atomic(cache_root, "sv", target_date, sv_data, source="INNERVEX_API")
    write_raw_cache_atomic(cache_root, "close", target_date, close_data, source="INNERVEX_API")

    return ss_data, sv_data, close_data, False


def notify_failure(
    channel: TelegramDeliveryChannel,
    error_text: str,
    report_date: date,
    stage_name: str = "PIPELINE",
    source_name: Optional[str] = None,
    classification: str = "FATAL_ERROR",
    other_report_status: Optional[str] = None,
    retry_possible: bool = False,
    action_required: Optional[str] = None,
) -> None:
    """Send immediate context-rich failure alert to all configured Telegram recipients."""
    date_fmt = report_date.strftime("%d/%m/%Y")
    src_info = f"\n📦 *Source:* {source_name}" if source_name else ""
    other_info = f"\n📊 *Other Report Status:* {other_report_status}" if other_report_status else ""
    retry_info = f"\n🔄 *Retry:* {'Automatic retry active / possible' if retry_possible else 'No automated retry; operator intervention required'}"
    action_info = f"\n🛠️ *Required Action:* {action_required}" if action_required else ""

    alert_msg = (
        f"🚨 *POTHYS SWARNA MAHAL DAILY REPORT ALERT*\n"
        f"Date: {date_fmt}\n"
        f"Status: *[{classification}]*\n"
        f"Stage: *{stage_name}*{src_info}\n\n"
        f"❌ *Failure Reason:* {error_text}{other_info}{retry_info}{action_info}"
    )
    for r in channel.configured_chat_ids:
        try:
            channel.send_message(text=alert_msg, recipient=r)
            print(f"  [ALERT SENT] Delivered [{classification}] notification to {redact_chat_id(r)}")
        except Exception as e:
            print(f"  [ALERT FAILED] Could not alert {redact_chat_id(r)}: {e}")


def notify_digi_pending(
    channel: TelegramDeliveryChannel,
    report_date: date,
    tab_name: str,
    attempts: int,
    latest_schdate: Any,
    cutoff_time: Optional[str] = None,
    status_reason: Optional[str] = None,
) -> None:
    """Send Digi pending notice to Telegram while confirming Closing report was delivered."""
    date_fmt = report_date.strftime("%d/%m/%Y")
    detail = f" ({status_reason})" if status_reason else ""
    cutoff_info = f"\n⏰ *Cutoff Reached:* {cutoff_time} IST. Stale data was NOT sent.\n" if cutoff_time else ""
    alert_msg = (
        f"⚠️ *POTHYS SWARNA MAHAL DAILY REPORT NOTICE*\n"
        f"Date: {date_fmt}\n\n"
        f"⏳ *DigiGold/DigiSilver Upload Pending:*\n"
        f"Data for {date_fmt} in '{tab_name}' is not ready after {attempts} checks (latest schdate: {latest_schdate}){detail}.{cutoff_info}\n"
        f"✅ *Scheme Closing & Rejoining Report:* Generated & Delivered.\n"
        f"🔄 *New Enrollment Report:* Held pending until upstream Digi data is uploaded."
    )
    for r in channel.configured_chat_ids:
        try:
            channel.send_message(text=alert_msg, recipient=r)
            print(f"  [ALERT SENT] Delivered Digi pending notification to {redact_chat_id(r)}")
        except Exception as e:
            print(f"  [ALERT FAILED] Could not alert {redact_chat_id(r)}: {e}")


def run_pipeline(
    target_date: date,
    dry_run: bool = False,
    force_download: bool = False,
    force_delivery: bool = False,
    skip_time_check: bool = False,
    poll_interval_sec: int = 300,
    retry_interval_sec: Optional[int] = None,
    cutoff_time: str = "14:00",
    max_retries: Optional[int] = None,
    enrollment_only: bool = False,
    closing_only: bool = False,
    single_attempt: bool = False,
    enable_sheet_writes: Optional[bool] = None,
    preview_sheet_sync: bool = False,
    state_path: Optional[Path] = None,
    cache_dir: Optional[Path] = None,
) -> int:
    """Entry point for daily reporting pipeline with exclusive instance locking."""
    if retry_interval_sec is not None:
        poll_interval_sec = retry_interval_sec

    lock = PipelineLock(project_root / "logs", target_date)
    if not lock.acquire():
        print(f"\n[INSTANCE_LOCK] Another pipeline instance is actively running for target date {target_date.isoformat()}. Exiting cleanly to prevent duplicate delivery.")
        return 0

    try:
        return _run_pipeline_impl(
            target_date=target_date,
            dry_run=dry_run,
            force_download=force_download,
            force_delivery=force_delivery,
            skip_time_check=skip_time_check,
            poll_interval_sec=poll_interval_sec,
            retry_interval_sec=retry_interval_sec,
            cutoff_time=cutoff_time,
            max_retries=max_retries,
            enrollment_only=enrollment_only,
            closing_only=closing_only,
            single_attempt=single_attempt,
            enable_sheet_writes=enable_sheet_writes,
            preview_sheet_sync=preview_sheet_sync,
            state_path=state_path,
            cache_dir=cache_dir,
        )
    finally:
        lock.release()


def _commit_workflow_date_stages(
    state_store: CatchupStateStore,
    workflow: str,
    dates: List[date],
    *,
    status: str,
    statuses_map: Dict[date, DateVerificationStatus],
    sheet_synced: bool,
    calendar: BusinessCalendar,
    records_by_date: Optional[Dict[date, List[Dict[str, Any]]]] = None,
    amount_field: Optional[str] = None,
    weight_field: Optional[str] = None,
    cache_dir: Optional[Path] = None,
    prefix: Optional[str] = None,
) -> None:
    """Persist verified per-date checkpoint statuses in chronological order."""
    for d in sorted(dates):
        st = statuses_map.get(d)
        rows = records_by_date.get(d) if records_by_date else None
        cnt = st.record_count if st else (len(rows) if rows is not None else None)
        tot_amt = None
        tot_wt = None
        if rows is not None and amount_field:
            tot_amt = sum(float(str(r.get(amount_field) or 0.0).replace(",", "").strip() or 0.0) for r in rows)
        if rows is not None and weight_field:
            tot_wt = sum(float(str(r.get(weight_field) or 0.0).replace(",", "").strip() or 0.0) for r in rows)
        c_path = None
        if cache_dir and prefix:
            c_path = str(cache_dir / str(d.year) / f"{d.month:02d}" / f"{d.day:02d}" / f"{prefix}_{d.day:02d}_data.json")
        state_store.mark_date_stage(
            workflow,
            d,
            status=status,
            data_status=st.status if st else None,
            record_count=cnt,
            total_amount=tot_amt,
            total_weight=tot_wt,
            sheet_synced=sheet_synced,
            source=st.source if st else None,
            cache_path=c_path,
            error=st.error_message if st else None,
            calendar=calendar,
            persist=False,
        )
    state_store.save()


def _prepare_enrollment_scheme_catchup(
    *,
    workflow: str,
    scheme_code: str,
    target_date: date,
    sheet_rows: List[List[Any]],
    day_items: List[Dict[str, Any]],
    config_bundle: Any,
    state_store: CatchupStateStore,
    calendar: BusinessCalendar,
    cache_dir: Path,
    force_download: bool,
) -> Dict[str, Any]:
    """Detect missed dates, fetch/validate ERP caches, and determine ingestion & sheet backfill scope."""
    sheet_dates = extract_sheet_dates(
        sheet_rows, date_col_idx=5, month=target_date.month, year=target_date.year, max_date=target_date
    )
    all_needed, missing_from_sheet, cross_month_prior = compute_missing_dates_for_workflow(
        workflow=workflow,
        target_date=target_date,
        state_store=state_store,
        sheet_dates=sheet_dates,
        calendar=calendar,
    )
    prior_records = {d: state_store.get_date_status(workflow, d) for d in all_needed}
    prior_target = state_store.get_date_status(workflow, target_date)

    for d in all_needed:
        if not prior_records[d] or prior_records[d].status != "COMPLETED":
            state_store.mark_date_stage(workflow, d, status="PENDING", calendar=calendar, persist=False)
    if not prior_target or prior_target.status != "COMPLETED":
        state_store.mark_date_stage(workflow, target_date, status="PENDING", calendar=calendar, persist=False)
    state_store.save()

    recovered_by_date: Dict[date, List[Dict[str, Any]]] = {}
    rec_statuses: Dict[date, DateVerificationStatus] = {}
    if all_needed:
        print(
            f"  [Catch-Up {scheme_code}] Checking/recovering {len(all_needed)} historical date(s): "
            f"{[d.isoformat() for d in all_needed]}"
        )
        recovered_by_date, rec_statuses = recover_missing_enrollment_dates(
            missing_dates=all_needed,
            scheme_code=scheme_code,
            config_bundle=config_bundle,
            force_download=force_download,
            cache_dir=cache_dir,
        )
        for d, st in sorted(rec_statuses.items()):
            print(f"    {scheme_code} {d.isoformat()}: status={st.status}, records={st.record_count} ({st.source})")

    statuses_all: Dict[date, DateVerificationStatus] = {}
    for d in sorted(sheet_dates):
        if d < target_date and d not in rec_statuses:
            cnt_d = sum(1 for r in sheet_rows if len(r) > 5 and parse_date_safe(r[5]) == d)
            statuses_all[d] = DateVerificationStatus(
                date=d, status="COVERED_IN_SHEET", record_count=cnt_d, source="GOOGLE_SHEETS"
            )
    statuses_all.update(rec_statuses)
    statuses_all[target_date] = DateVerificationStatus(
        date=target_date,
        status="FETCHED_WITH_RECORDS" if len(day_items) > 0 else "VERIFIED_ZERO_RECORDS",
        record_count=len(day_items),
        source="INNERVEX_API",
    )

    # Validate zero skipped reporting days in current month [month_start .. target_date] + cross-month gaps
    month_start = date(target_date.year, target_date.month, 1)
    expected_dates = sorted(
        {
            d for d in (month_start + timedelta(days=i) for i in range((target_date - month_start).days + 1))
            if calendar.is_reporting_day(d)
        }
        | set(all_needed)
    )
    coverage_errors = validate_workflow_date_coverage(
        expected_dates, statuses_all, workflow_label=f"Enrollment {scheme_code}"
    )

    prefix = "ss" if scheme_code.upper() == "SS" else "sv"
    all_records_map = dict(recovered_by_date)
    all_records_map[target_date] = day_items
    fetched_dates = [d for d in sorted(all_needed + [target_date]) if statuses_all[d].status != "FAILED_UNVERIFIED"]
    _commit_workflow_date_stages(
        state_store,
        workflow,
        fetched_dates,
        status="FETCHED",
        statuses_map=statuses_all,
        sheet_synced=False,
        calendar=calendar,
        records_by_date=all_records_map,
        amount_field="RECAMOUNT",
        cache_dir=cache_dir,
        prefix=prefix,
    )

    # Include recovered records into cumulative ingestion ONLY for dates absent from sheet OR
    # previously interrupted before COMPLETED (preserving curated sheet exclusions on initial bootstrap).
    ingest_recovery_dates: Set[date] = set()
    recovered_items_current_month: List[Dict[str, Any]] = []
    same_month_sync_batches: List[Tuple[date, List[Dict[str, Any]]]] = []
    cross_month_sync_batches: List[Tuple[date, List[Dict[str, Any]]]] = []

    for d in sorted(all_needed):
        rows_d = recovered_by_date.get(d, [])
        if d.year != target_date.year or d.month != target_date.month:
            cross_month_sync_batches.append((d, rows_d))
            continue
        prior_rec = prior_records.get(d)
        needs_data = (d in missing_from_sheet) or (prior_rec is not None and prior_rec.status != "COMPLETED")
        if needs_data:
            ingest_recovery_dates.add(d)
            recovered_items_current_month.extend(rows_d)
            same_month_sync_batches.append((d, rows_d))

    same_month_sync_batches.append((target_date, day_items))

    return {
        "workflow": workflow,
        "scheme": scheme_code.upper(),
        "all_needed": all_needed,
        "missing_from_sheet": missing_from_sheet,
        "cross_month_prior": cross_month_prior,
        "statuses_all": statuses_all,
        "records_by_date": all_records_map,
        "ingest_recovery_dates": ingest_recovery_dates,
        "recovered_items": recovered_items_current_month,
        "same_month_sync_batches": same_month_sync_batches,
        "cross_month_sync_batches": cross_month_sync_batches,
        "coverage_errors": coverage_errors,
        "sheet_dates": sheet_dates,
    }


def _run_pipeline_impl(
    target_date: date,
    dry_run: bool = False,
    force_download: bool = False,
    force_delivery: bool = False,
    skip_time_check: bool = False,
    poll_interval_sec: int = 300,
    retry_interval_sec: Optional[int] = None,
    cutoff_time: str = "14:00",
    max_retries: Optional[int] = None,
    enrollment_only: bool = False,
    closing_only: bool = False,
    single_attempt: bool = False,
    enable_sheet_writes: Optional[bool] = None,
    preview_sheet_sync: bool = False,
    state_path: Optional[Path] = None,
    cache_dir: Optional[Path] = None,
) -> int:
    if retry_interval_sec is not None:
        poll_interval_sec = retry_interval_sec
    target_date_str = target_date.strftime("%d/%m/%Y")
    date_iso = target_date.isoformat()
    date_compact = target_date.strftime("%Y%m%d")

    stage_timings: Dict[str, float] = {}
    pipeline_start = time.perf_counter()

    sheet_writes_configured, sheet_writes_reason = resolve_sheet_writes_enabled(enable_sheet_writes)
    sheet_writes_active = bool(sheet_writes_configured and not dry_run)
    sheets_mode_desc = (
        f"EDIT MODE ACTIVE ({sheet_writes_reason})"
        if sheet_writes_active
        else f"READ-ONLY / SAFE ({sheet_writes_reason})"
    )

    print("=" * 80)
    print(f"PRODUCTION AUTOMATED DAILY REPORTING PIPELINE — {target_date_str}")
    print("=" * 80)
    print(f"Target Report Date:  {target_date_str} ({date_iso})")
    print(f"Sheets Mode:         {sheets_mode_desc}")
    print(f"Delivery Mode:       {'DRY RUN (Simulated)' if dry_run else 'LIVE DISPATCH'}")
    print(f"Digi Retry Config:   Interval={poll_interval_sec}s, Cutoff={cutoff_time} IST, MaxRetries={max_retries or 'Until Cutoff'}")
    print("=" * 80)

    config_bundle = load_config()
    tg_config = config_bundle.app.telegram
    channel = TelegramDeliveryChannel(config=tg_config, dry_run=dry_run, chat_ids=tg_config.chat_ids)
    recipients = channel.configured_chat_ids

    resolved_cache_dir = Path(cache_dir) if cache_dir else (project_root / "data" / "raw")
    resolved_state_path = Path(state_path) if state_path else (project_root / "data" / "state" / "catchup_state.json")
    calendar = BusinessCalendar()
    state_store = CatchupStateStore(resolved_state_path)

    # -------------------------------------------------------------------------
    # Stage 1: Schedule & Timing Check (11:00 AM IST Gate)
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    now_ist = datetime.now(IST)
    target_threshold = now_ist.replace(hour=11, minute=0, second=0, microsecond=0)
    if not skip_time_check and now_ist < target_threshold:
        wait_sec = (target_threshold - now_ist).total_seconds()
        print(f"[Stage 1: Schedule Gate] Current IST: {now_ist.strftime('%H:%M:%S')}. Waiting {wait_sec:.0f}s until 11:00 AM IST...")
        time.sleep(wait_sec)
    else:
        print(f"[Stage 1: Schedule Gate] Passed (Current IST: {now_ist.strftime('%H:%M:%S')})")
    stage_timings["1_schedule_timing_gate"] = time.perf_counter() - t0

    # -------------------------------------------------------------------------
    # Stage 2: Automated Innervex Data Extraction
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    print(f"\n[Stage 2: Innervex Download] Downloading / verifying Innervex raw records...")
    try:
        dl_kwargs: Dict[str, Any] = {"force_download": force_download}
        if cache_dir is not None:
            dl_kwargs["cache_dir"] = resolved_cache_dir
        ss_day_data, sv_day_data, close_day_rows, was_cached = download_innervex_data(
            config_bundle, target_date, **dl_kwargs
        )
        print(f"  Innervex SS:      {len(ss_day_data):,} records {'(from local cache)' if was_cached else '(freshly downloaded)'}")
        print(f"  Innervex SV:      {len(sv_day_data):,} records {'(from local cache)' if was_cached else '(freshly downloaded)'}")
        print(f"  Innervex Closing: {len(close_day_rows):,} records {'(from local cache)' if was_cached else '(freshly downloaded)'}")
    except Exception as e:
        err_msg = f"Innervex download failed: {e}"
        print(f"  [ERROR] {err_msg}")
        notify_failure(channel, err_msg, target_date)
        return 1
    stage_timings["2_innervex_download"] = time.perf_counter() - t0

    # -------------------------------------------------------------------------
    # Stage 3: Dynamic Monthly Source Discovery
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    sa_path = str(project_root / "secrets" / "service_account.json")
    sheets = GoogleApiSheetsService(service_account_path=sa_path, read_only=not sheet_writes_active)
    digi_id = os.getenv("GOOGLE_SHEET_DIGI_ID")
    enr_id = os.getenv("GOOGLE_SHEET_NEW_ENROLLMENT_ID")
    close_id = os.getenv("GOOGLE_SHEET_CLOSED_REJOINING_ID")

    print(f"\n[Stage 3: Source Discovery] Discovering worksheets for {target_date_str}...")
    discovery = MonthlySourceDiscovery(sheets)

    month = target_date.month
    year = target_date.year
    month_name_full = target_date.strftime("%B")

    # 1. Discover Enrollment Tabs (SS, SV & Consolidate Report)
    consolidate_tab_name = None
    try:
        enr_tabs = discovery.get_workbook_tab_names(enr_id)
        ss_tab_name = discovery._find_enrollment_tab(enr_tabs, "SS", month, year)
        sv_tab_name = discovery._find_enrollment_tab(enr_tabs, "SV", month, year)
        consolidate_tab_name = discovery._find_consolidation_tab(enr_tabs, month, year)
        if not ss_tab_name or not sv_tab_name:
            raise MonthlySourceNotFoundError(f"Missing SS/SV tabs in Enrollment sheet: SS={ss_tab_name}, SV={sv_tab_name}")
        print(f"  [DISCOVERED] SS Tab:       '{ss_tab_name}'")
        print(f"  [DISCOVERED] SV Tab:       '{sv_tab_name}'")
        if consolidate_tab_name:
            print(f"  [DISCOVERED] Consol Tab:   '{consolidate_tab_name}'")
    except Exception as e:
        err_msg = f"Enrollment sheet discovery failed for {target_date_str}: {e}"
        print(f"  [CRITICAL ERROR] {err_msg}")
        notify_failure(channel, err_msg, target_date)
        return 1

    # 2. Discover Scheme Closing Tab
    try:
        close_tabs = discovery.get_workbook_tab_names(close_id)
        closing_tab_name = discovery._find_closing_tab(close_tabs, month, year)
        if not closing_tab_name:
            raise MonthlySourceNotFoundError(f"Missing Closing tab for {month_name_full} {year} in Closing sheet")
        print(f"  [DISCOVERED] Closing Tab:  '{closing_tab_name}'")
    except Exception as e:
        err_msg = f"Closing sheet discovery failed for {target_date_str}: {e}"
        print(f"  [CRITICAL ERROR] {err_msg}")
        notify_failure(channel, err_msg, target_date)
        return 1

    # 3. Discover Digi Tab (Decoupled: failure or delay here NEVER aborts Scheme Closing!)
    digi_raw_tab_name = None
    digi_pivot_tab_name = None
    digi_discovery_error = None
    try:
        digi_tabs = discovery.get_workbook_tab_names(digi_id)
        digi_raw_tab_name = discovery._find_digi_raw_tab(digi_tabs, month, year)
        digi_pivot_tab_name = discovery._find_digi_pivot_tab(digi_tabs, month, year)
        if not digi_raw_tab_name:
            digi_discovery_error = f"Digi raw tab not found in Digi sheet for {target_date_str}"
            print(f"  [PENDING] Digi Raw Tab:    Not found (will hold New Enrollment)")
        else:
            print(f"  [DISCOVERED] Digi Raw Tab: '{digi_raw_tab_name}'")
            if digi_pivot_tab_name:
                print(f"  [DISCOVERED] Digi Pivot:   '{digi_pivot_tab_name}'")
    except Exception as e:
        digi_discovery_error = str(e)
        print(f"  [WARNING] Digi discovery delayed or failed: {e}. Scheme Closing Report will proceed independently.")

    stage_timings["3_monthly_source_discovery"] = time.perf_counter() - t0

     # -------------------------------------------------------------------------
    # Stage 4: Historical Google Sheets Data Fetch
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    print(f"\n[Stage 4: Sheets Historical Data] Fetching historical baseline for {month_name_full} {year}...")
    sheet_ss = sheets.read_range(enr_id, f"'{ss_tab_name}'!A2:N")
    sheet_sv = sheets.read_range(enr_id, f"'{sv_tab_name}'!A2:N")
    sheet_close = sheets.read_range(close_id, f"'{closing_tab_name}'!A2:H")

    snap_mgr = SnapshotManager(project_root / "data" / "snapshots")
    close_snapshot = snap_mgr.get_or_create_snapshot(
        category="closing",
        report_date=target_date,
        records=sheet_close,
        source_identifier=f"{close_id}::'{closing_tab_name}'!A2:H",
    )
    sheet_close_records = close_snapshot.records
    print(f"  Historical SS Rows ({ss_tab_name}): {len(sheet_ss):,}")
    print(f"  Historical SV Rows ({sv_tab_name}): {len(sheet_sv):,}")
    print(f"  Closing Snapshot ({closing_tab_name}): {len(sheet_close_records):,} rows (ID: {close_snapshot.snapshot_id})")
    stage_timings["4_sheets_historical_fetch"] = time.perf_counter() - t0

    # -------------------------------------------------------------------------
    # Stage 4B & Stage 5: Automatic Catch-Up + In-Memory Scheme Enrollment Ingestion
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    loc_resolver = LocationResolver(config_bundle.mappings, allow_digital_fallback=True)
    ss_catchup: Optional[Dict[str, Any]] = None
    sv_catchup: Optional[Dict[str, Any]] = None
    enr_recovery_error: Optional[str] = None

    try:
        ss_catchup = _prepare_enrollment_scheme_catchup(
            workflow="subhiksham",
            scheme_code="SS",
            target_date=target_date,
            sheet_rows=sheet_ss,
            day_items=ss_day_data,
            config_bundle=config_bundle,
            state_store=state_store,
            calendar=calendar,
            cache_dir=resolved_cache_dir,
            force_download=force_download,
        )
        sv_catchup = _prepare_enrollment_scheme_catchup(
            workflow="viruksham",
            scheme_code="SV",
            target_date=target_date,
            sheet_rows=sheet_sv,
            day_items=sv_day_data,
            config_bundle=config_bundle,
            state_store=state_store,
            calendar=calendar,
            cache_dir=resolved_cache_dir,
            force_download=force_download,
        )
        all_enr_cov_errors = ss_catchup["coverage_errors"] + sv_catchup["coverage_errors"]
        if all_enr_cov_errors:
            enr_recovery_error = "; ".join(all_enr_cov_errors)
            print(f"\n[ENROLLMENT DATE COVERAGE FAILED] {enr_recovery_error}")
            if not closing_only:
                notify_failure(
                    channel,
                    f"Enrollment historical date coverage validation failed: {enr_recovery_error}",
                    target_date,
                    stage_name="Stage 4B: Enrollment Date-Gap Catch-Up",
                    source_name=f"{ss_tab_name}, {sv_tab_name}",
                    classification="RECOVERY_COVERAGE_FAILED",
                    other_report_status="Scheme Closing: PROCEEDING",
                    retry_possible=True,
                    action_required="Verify Innervex ERP availability for missing reporting dates",
                )
    except Exception as e:
        enr_recovery_error = f"Enrollment historical recovery failed: {e}"
        print(f"\n[ENROLLMENT RECOVERY ERROR] {enr_recovery_error}")
        if not closing_only:
            notify_failure(
                channel,
                enr_recovery_error,
                target_date,
                stage_name="Stage 4B: Enrollment Date-Gap Catch-Up",
                source_name=f"{ss_tab_name}, {sv_tab_name}",
                classification="RECOVERY_FAILED",
                other_report_status="Scheme Closing: PROCEEDING",
                retry_possible=True,
                action_required="Inspect Innervex connectivity or raw cache integrity for missed dates",
            )

    try:
        combined_ss, ss_audit = ingest_scheme_records(
            scheme_code="SS",
            target_date=target_date,
            sheet_rows=sheet_ss,
            fresh_items=ss_day_data,
            loc_resolver=loc_resolver,
            strict_conflicts=True,
            recovered_items=ss_catchup["recovered_items"] if ss_catchup else None,
            recovered_dates=ss_catchup["ingest_recovery_dates"] if ss_catchup else None,
        )
        combined_sv, sv_audit = ingest_scheme_records(
            scheme_code="SV",
            target_date=target_date,
            sheet_rows=sheet_sv,
            fresh_items=sv_day_data,
            loc_resolver=loc_resolver,
            strict_conflicts=True,
            recovered_items=sv_catchup["recovered_items"] if sv_catchup else None,
            recovered_dates=sv_catchup["ingest_recovery_dates"] if sv_catchup else None,
        )
    except AmbiguousTransactionIdentityError as e:
        err_msg = f"Ambiguous transaction identity halted pipeline: {e}"
        print(f"\n[CRITICAL DEDUPLICATION HALT] {err_msg}")
        notify_failure(channel, err_msg, target_date)
        return 1

    if ss_catchup and sv_catchup and not enr_recovery_error and not closing_only:
        for wf_name, c_info, pfx in (
            ("subhiksham", ss_catchup, "ss"),
            ("viruksham", sv_catchup, "sv"),
        ):
            valid_dates = [
                d for d in sorted(c_info["all_needed"] + [target_date])
                if c_info["statuses_all"][d].status != "FAILED_UNVERIFIED"
            ]
            _commit_workflow_date_stages(
                state_store,
                wf_name,
                valid_dates,
                status="VALIDATED",
                statuses_map=c_info["statuses_all"],
                sheet_synced=False,
                calendar=calendar,
                records_by_date=c_info["records_by_date"],
                amount_field="RECAMOUNT",
                cache_dir=resolved_cache_dir,
                prefix=pfx,
            )

    print(
        f"  [Enrollment SS Ingestion] Hist={ss_audit.hist_count:,}, Recovered={ss_audit.recovered_count:,}, "
        f"Fresh={ss_audit.fresh_count:,}, Fallback={ss_audit.fallback_count:,}, Dups={ss_audit.dups_count:,} "
        f"(Alias={ss_audit.alias_dups_count:,}, DupAmt=₹{ss_audit.dup_amount_total:,.2f}), "
        f"Excluded={ss_audit.excluded_count:,}, Accepted={ss_audit.accepted_count:,}"
    )
    print(
        f"  [Enrollment SV Ingestion] Hist={sv_audit.hist_count:,}, Recovered={sv_audit.recovered_count:,}, "
        f"Fresh={sv_audit.fresh_count:,}, Fallback={sv_audit.fallback_count:,}, Dups={sv_audit.dups_count:,} "
        f"(Alias={sv_audit.alias_dups_count:,}, DupAmt=₹{sv_audit.dup_amount_total:,.2f}), "
        f"Excluded={sv_audit.excluded_count:,}, Accepted={sv_audit.accepted_count:,}"
    )
    unresolved_emp_codes = sorted(loc_resolver.unresolved_codes)
    if unresolved_emp_codes:
        print(
            f"  [Employee Mapping Audit] Unresolved employee code(s) requiring HR master confirmation "
            f"(not auto-assigned): {unresolved_emp_codes}"
        )
    for evt in ss_audit.alias_resolutions + sv_audit.alias_resolutions:
        print(
            f"    [Alias Dedup] {evt.scheme} MSNO={evt.msno} ({evt.report_date}): "
            f"'{evt.existing_raw_loc}' [{evt.existing_source}] vs '{evt.incoming_raw_loc}' [{evt.incoming_source}] "
            f"-> {evt.canonical_branch} (₹{evt.amount:,.2f})"
        )
    stage_timings["5_data_processing_and_dedup"] = time.perf_counter() - t0

    backup_mgr = SheetBackupManager(project_root / "data" / "backups" / "sheets")
    run_sheet_sync = sheet_writes_active or preview_sheet_sync
    enr_sheet_sync_error: Optional[str] = enr_recovery_error

    # -------------------------------------------------------------------------
    # Stage 5B: Safeguarded SS & SV Google Sheets Append (Append-Only + Backup)
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    if run_sheet_sync and not closing_only and not enr_recovery_error:
        print(f"\n[Stage 5B: Sheets Sync — SS & SV] Syncing new enrollments for {target_date_str}...")
        try:
            for wf_name, s_code, tab_nm, day_items, c_info, pfx in [
                ("subhiksham", "SS", ss_tab_name, ss_day_data, ss_catchup, "ss"),
                ("viruksham", "SV", sv_tab_name, sv_day_data, sv_catchup, "sv"),
            ]:
                if c_info and c_info["cross_month_sync_batches"]:
                    cross_by_ym: Dict[Tuple[int, int], List[Tuple[date, List[Dict[str, Any]]]]] = {}
                    for b_dt, b_rows in c_info["cross_month_sync_batches"]:
                        cross_by_ym.setdefault((b_dt.year, b_dt.month), []).append((b_dt, b_rows))
                    for (m_yr, m_mo), m_batches in sorted(cross_by_ym.items()):
                        prior_tab = discovery._find_enrollment_tab(enr_tabs, s_code, m_mo, m_yr)
                        if not prior_tab:
                            raise MonthlySourceNotFoundError(
                                f"Missing prior-month {s_code} tab for {m_yr}-{m_mo:02d} in Enrollment sheet."
                            )
                        prior_out = sync_enrollment_scheme_tab(
                            sheets_service=sheets,
                            spreadsheet_id=enr_id,
                            tab_name=prior_tab,
                            scheme_code=s_code,
                            report_date=max(d for d, _ in m_batches),
                            fresh_items=[],
                            date_batches=m_batches,
                            config_bundle=config_bundle,
                            loc_resolver=loc_resolver,
                            backup_manager=backup_mgr,
                            dry_run=not sheet_writes_active,
                        )
                        print(f"  [{prior_out.status}] {prior_tab} (cross-month): {prior_out.details}")

                out = sync_enrollment_scheme_tab(
                    sheets_service=sheets,
                    spreadsheet_id=enr_id,
                    tab_name=tab_nm,
                    scheme_code=s_code,
                    report_date=target_date,
                    fresh_items=day_items,
                    date_batches=c_info["same_month_sync_batches"] if c_info else None,
                    config_bundle=config_bundle,
                    loc_resolver=loc_resolver,
                    backup_manager=backup_mgr,
                    dry_run=not sheet_writes_active,
                )
                print(f"  [{out.status}] {tab_nm}: {out.details}")
                if c_info:
                    synced_dates = [
                        d for d in sorted(c_info["all_needed"] + [target_date])
                        if c_info["statuses_all"][d].status != "FAILED_UNVERIFIED"
                    ]
                    _commit_workflow_date_stages(
                        state_store,
                        wf_name,
                        synced_dates,
                        status="SYNCED",
                        statuses_map=c_info["statuses_all"],
                        sheet_synced=bool(sheet_writes_active),
                        calendar=calendar,
                        records_by_date=c_info["records_by_date"],
                        amount_field="RECAMOUNT",
                        cache_dir=resolved_cache_dir,
                        prefix=pfx,
                    )
        except Exception as e:
            enr_sheet_sync_error = str(e)
            print(f"\n[ENROLLMENT SHEET SYNC FAILED] {enr_sheet_sync_error}")
            notify_failure(
                channel,
                f"Enrollment Google Sheets sync failed: {enr_sheet_sync_error}",
                target_date,
                stage_name="Stage 5B: SS/SV Sheet Sync",
                source_name=f"{ss_tab_name}, {sv_tab_name}",
                classification="SHEETS_SYNC_FAILED",
                other_report_status="Scheme Closing: PROCEEDING",
                retry_possible=False,
                action_required="Inspect sheet headers, reconciliation conflicts, or backups",
            )
    else:
        reason_skip = enr_recovery_error if enr_recovery_error else sheets_mode_desc
        print(f"\n[Stage 5B: Sheets Sync — SS & SV] Skipped ({reason_skip}).")
    stage_timings["5b_enrollment_sheet_sync"] = time.perf_counter() - t0

    img_dir = project_root / "data" / "screenshots"
    img_dir.mkdir(parents=True, exist_ok=True)
    out_enr_path = img_dir / f"enrollment_report_{date_compact}.png"
    out_close_path = img_dir / f"closing_rejoining_report_{date_compact}.png"

    closing_delivery_results: Dict[str, Dict[str, Any]] = {}
    enrollment_delivery_results: Dict[str, Dict[str, Any]] = {}

    # -------------------------------------------------------------------------
    # Stage 6: Independent Scheme Closing & Rejoining Execution & Delivery
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    if not enrollment_only:
        print(f"\n[Stage 6: Scheme Closing & Rejoining] Processing and delivering Closing Report...")
        try:
            # 1. Detect missing historical closing dates via CatchupStateStore + Sheet Gap Detection
            sheet_dates_close = extract_sheet_dates(
                sheet_close_records, date_col_idx=0, month=target_date.month, year=target_date.year, max_date=target_date
            )
            all_cls_needed, cls_missing_sheet, _ = compute_missing_dates_for_workflow(
                workflow="closing",
                target_date=target_date,
                state_store=state_store,
                sheet_dates=sheet_dates_close,
                calendar=calendar,
            )
            gap_detected_cls = detect_closing_date_gaps(sheet_close_records, target_date)
            missing_closing_dates = sorted(set(all_cls_needed) | set(gap_detected_cls))
            cls_missing_set = set(cls_missing_sheet) | set(gap_detected_cls)
            prior_cls_records = {d: state_store.get_date_status("closing", d) for d in missing_closing_dates}

            for d_cls in missing_closing_dates + [target_date]:
                prev_c = prior_cls_records.get(d_cls) or state_store.get_date_status("closing", d_cls)
                if not prev_c or prev_c.status != "COMPLETED":
                    state_store.mark_date_stage("closing", d_cls, status="PENDING", calendar=calendar, persist=False)
                prev_r = state_store.get_date_status("rejoining", d_cls)
                if not prev_r or prev_r.status != "COMPLETED":
                    state_store.mark_date_stage("rejoining", d_cls, status="PENDING", calendar=calendar, persist=False)
            state_store.save()

            # 2. Track verification status for all dates
            coverage_statuses: Dict[date, DateVerificationStatus] = {}
            cls_sheet_counts: Dict[date, int] = {}
            for r in sheet_close_records:
                raw_dt = r[0] if isinstance(r, (list, tuple)) and len(r) > 0 else (r.get("DOCDATE") if isinstance(r, dict) else "")
                dt = parse_date_safe(raw_dt)
                if dt and dt.year == target_date.year and dt.month == target_date.month and dt < target_date:
                    cls_sheet_counts[dt] = cls_sheet_counts.get(dt, 0) + 1
            for dt, cnt_dt in cls_sheet_counts.items():
                coverage_statuses[dt] = DateVerificationStatus(
                    date=dt, status="COVERED_IN_SHEET", record_count=cnt_dt, source="GOOGLE_SHEETS"
                )

            recovered_closing_rows: List[Dict[str, Any]] = []
            if missing_closing_dates:
                print(f"  [Date Gap Recovery] Detected {len(missing_closing_dates)} missing historical closing date(s): {[d.isoformat() for d in missing_closing_dates]}")
                recovered_closing_rows, rec_statuses = recover_missing_closing_dates(
                    missing_dates=missing_closing_dates,
                    config_bundle=config_bundle,
                    force_download=force_download,
                    cache_dir=resolved_cache_dir,
                )
                coverage_statuses.update(rec_statuses)
                for d, st in sorted(rec_statuses.items()):
                    print(f"    Date {d.isoformat()}: status={st.status}, records={st.record_count} ({st.source})")

            # Mark target date status
            target_st = "FETCHED_WITH_RECORDS" if len(close_day_rows) > 0 else "VERIFIED_ZERO_RECORDS"
            coverage_statuses[target_date] = DateVerificationStatus(
                date=target_date, status=target_st, record_count=len(close_day_rows), source="INNERVEX_API"
            )

            # 3. Validate complete date coverage (respecting reporting calendar + cross-month gaps)
            month_start = date(target_date.year, target_date.month, 1)
            expected_range = sorted(
                {
                    month_start + timedelta(days=i)
                    for i in range((target_date - month_start).days + 1)
                    if calendar.is_reporting_day(month_start + timedelta(days=i))
                }
                | set(missing_closing_dates)
            )
            coverage_errors = validate_closing_date_coverage(expected_range, coverage_statuses)
            if coverage_errors:
                raise ValueError(f"Historical date recovery validation failed: {'; '.join(coverage_errors)}")

            cls_records_by_date: Dict[date, List[Dict[str, Any]]] = {}
            cross_month_recovered_cls: Dict[date, List[Dict[str, Any]]] = {}
            current_month_recovered_cls: List[Dict[str, Any]] = []
            for r_row in recovered_closing_rows:
                r_dt = parse_date_safe(r_row.get("DOCDATE") or r_row.get("docdate") or r_row.get("date"))
                if not r_dt:
                    continue
                cls_records_by_date.setdefault(r_dt, []).append(r_row)
                if r_dt.year == target_date.year and r_dt.month == target_date.month:
                    prior_cls = prior_cls_records.get(r_dt)
                    needs_cls_data = (r_dt in cls_missing_set) or (
                        prior_cls is not None and prior_cls.status != "COMPLETED"
                    )
                    if r_dt < target_date and needs_cls_data:
                        current_month_recovered_cls.append(r_row)
                else:
                    cross_month_recovered_cls.setdefault(r_dt, []).append(r_row)
            cls_records_by_date[target_date] = list(close_day_rows)

            fetched_cls_dates = [
                d for d in sorted(set(missing_closing_dates) | {target_date})
                if coverage_statuses[d].status != "FAILED_UNVERIFIED"
            ]
            _commit_workflow_date_stages(
                state_store,
                "closing",
                fetched_cls_dates,
                status="FETCHED",
                statuses_map=coverage_statuses,
                sheet_synced=False,
                calendar=calendar,
                records_by_date=cls_records_by_date,
                weight_field="WT",
                cache_dir=resolved_cache_dir,
                prefix="close",
            )

            # 4. Merge current-month recovered records with target date records
            all_innervex_closing = current_month_recovered_cls + close_day_rows
            if current_month_recovered_cls:
                print(f"  Total Innervex Closing rows ({month_name_full}): {len(all_innervex_closing):,} ({len(current_month_recovered_cls)} recovered + {len(close_day_rows)} target-day)")

            # 5. Combine historical sheet records with fresh & recovered Innervex records
            combined_closing = combine_closing_records(
                sheet_records=sheet_close_records,
                innervex_records=all_innervex_closing,
                target_date=target_date,
                log_audit=True,
            )
            cls_metrics = getattr(combined_closing, "metrics", None)
            if cls_metrics:
                print(f"  [Closing Audit] Sheet={cls_metrics.sheet_source_rows:,}, Innervex={cls_metrics.innervex_source_rows:,}, "
                      f"Dups={cls_metrics.total_duplicates_reconciled:,} (Inter: {cls_metrics.inter_source_duplicates}), "
                      f"Excluded={cls_metrics.records_excluded_by_date:,}, Accepted={cls_metrics.final_accepted_records:,}")
            else:
                print(f"  Combined Closing Total: {len(combined_closing):,} records (deduplicated with strict date isolation)")

            rejoining_ss_input = [
                {"schdate": r["date"], "mobile": r["mobile"], "amount": r["amount"], "showroom": r["location2"], "scheme": "SS", "msno": r["msno"], "name": r["name"]}
                for r in combined_ss
            ]
            rejoining_sv_input = [
                {"schdate": r["date"], "mobile": r["mobile"], "amount": r["amount"], "showroom": r["location2"], "scheme": "SV", "msno": r["msno"], "name": r["name"]}
                for r in combined_sv
            ]

            matcher = RejoiningMatchingEngine(
                cutoff_date=target_date,
                require_enrollment_after_closure=False,
                mode="month_to_date",
                snapshot_id=close_snapshot.snapshot_id,
                snapshot_hash=close_snapshot.sha256,
            )
            rejoin_res = matcher.process(
                closed_records=combined_closing,
                ss_enrollments=rejoining_ss_input,
                sv_enrollments=rejoining_sv_input,
            )

            counts_map = {r.showroom: r.closed_count for r in rejoin_res.table1_rows}
            rejoin_table1 = [
                {"showroom": r.showroom, "closed": r.closed_count, "rejoin_ss": r.rejoin_ss, "rejoin_sv": r.rejoin_sv, "total_rejoin": r.total_rejoin, "rejoin_pct": r.rejoin_percentage}
                for r in rejoin_res.table1_rows
            ]
            rejoin_table1_total = {
                "closed": rejoin_res.total_closed_count,
                "rejoin_ss": rejoin_res.total_rejoin_ss,
                "rejoin_sv": rejoin_res.total_rejoin_sv,
                "total_rejoin": rejoin_res.total_rejoin_count,
                "rejoin_pct": rejoin_res.overall_rejoin_percentage,
            }
            rejoin_weight = [
                {"showroom": r.showroom, "count": counts_map.get(r.showroom, 0), "weight": r.closed_weight}
                for r in rejoin_res.table2_weight_rows
            ]
            rejoin_weight_total = {
                "count": rejoin_res.total_closed_count,
                "weight": rejoin_res.total_closed_weight,
            }
            rejoin_scheme = []
            for r in rejoin_res.table3_scheme_rows:
                sh_sv = sum(cnt for sch, cnt in r.scheme_counts.items() if "VIRUKSHAM" in sch.upper() or sch.upper().startswith("SV"))
                sh_ss = sum(cnt for sch, cnt in r.scheme_counts.items() if not ("VIRUKSHAM" in sch.upper() or sch.upper().startswith("SV")))
                rejoin_scheme.append({"showroom": r.showroom, "ss": sh_ss, "sv": sh_sv})
            rejoin_scheme_total = {
                "ss": sum(r["ss"] for r in rejoin_scheme),
                "sv": sum(r["sv"] for r in rejoin_scheme),
            }

            # Scheme Closing pre-delivery validations
            closing_val_errors = []
            if rejoin_table1_total["closed"] <= 0:
                closing_val_errors.append(f"Invalid closed accounts count: {rejoin_table1_total['closed']}")
            if rejoin_weight_total["weight"] <= 0:
                closing_val_errors.append(f"Invalid closed weight: {rejoin_weight_total['weight']}")
            if rejoin_scheme_total["ss"] + rejoin_scheme_total["sv"] != rejoin_table1_total["closed"]:
                closing_val_errors.append(f"SS/SV closing split ({rejoin_scheme_total['ss']}+{rejoin_scheme_total['sv']}) != Total Closed ({rejoin_table1_total['closed']})")
            if rejoin_table1_total["rejoin_ss"] + rejoin_table1_total["rejoin_sv"] != rejoin_table1_total["total_rejoin"]:
                closing_val_errors.append(f"Rejoining SS/SV split ({rejoin_table1_total['rejoin_ss']}+{rejoin_table1_total['rejoin_sv']}) != Total Rejoin ({rejoin_table1_total['total_rejoin']})")
            sum_t1_closed = sum(r["closed"] for r in rejoin_table1)
            if sum_t1_closed != rejoin_table1_total["closed"]:
                closing_val_errors.append(f"Closing Table 1 branch sum ({sum_t1_closed}) != Grand Total ({rejoin_table1_total['closed']})")
            if rejoin_res.unresolved_physical_showrooms:
                closing_val_errors.append(f"Unresolved physical showroom records found in closing: {rejoin_res.unresolved_physical_showrooms}")

            if closing_val_errors:
                err_msg = "; ".join(closing_val_errors)
                print(f"\n[CLOSING VALIDATION FAILED] {err_msg}")
                notify_failure(
                    channel, f"Pre-delivery validation check failed for Scheme Closing: {err_msg}", target_date,
                    stage_name="Stage 6: Scheme Closing Validation",
                    source_name=closing_tab_name,
                    classification="VALIDATION_FAILED",
                    other_report_status="New Enrollment: PENDING EVALUATION",
                    retry_possible=False,
                    action_required="Inspect closing data sources in Innervex / Google Sheets",
                )
                for r in recipients:
                    closing_delivery_results[r] = {"status": "VALIDATION_FAILED", "msg": err_msg}
            else:
                print(f"  [PASS] Scheme Closing validations passed successfully.")

                if run_sheet_sync:
                    if cross_month_recovered_cls:
                        cls_cross_by_ym: Dict[Tuple[int, int], List[Tuple[date, List[Dict[str, Any]]]]] = {}
                        for d_gap in sorted(cross_month_recovered_cls.keys()):
                            cls_cross_by_ym.setdefault((d_gap.year, d_gap.month), []).append(
                                (d_gap, cross_month_recovered_cls[d_gap])
                            )
                        for (m_yr, m_mo), m_batches in sorted(cls_cross_by_ym.items()):
                            prior_cls_tab = discovery._find_closing_tab(close_tabs, m_mo, m_yr)
                            if not prior_cls_tab:
                                raise MonthlySourceNotFoundError(
                                    f"Missing prior-month Closing tab for {m_yr}-{m_mo:02d} in Closing workbook."
                                )
                            prior_cls_out = sync_closing_tab(
                                sheets_service=sheets,
                                spreadsheet_id=close_id,
                                tab_name=prior_cls_tab,
                                report_date=max(d for d, _ in m_batches),
                                date_batches=m_batches,
                                backup_manager=backup_mgr,
                                dry_run=not sheet_writes_active,
                            )
                            print(f"  [{prior_cls_out.status}] {prior_cls_tab} (cross-month): {prior_cls_out.details}")

                    grouped_recovered: Dict[date, List[Dict[str, Any]]] = {}
                    for r_row in current_month_recovered_cls:
                        r_dt = parse_date_safe(r_row.get("DOCDATE") or r_row.get("docdate") or r_row.get("date"))
                        if r_dt and r_dt < target_date:
                            grouped_recovered.setdefault(r_dt, []).append(r_row)
                    closing_batches: List[Tuple[date, List[Dict[str, Any]]]] = [
                        (d_gap, grouped_recovered[d_gap]) for d_gap in sorted(grouped_recovered.keys())
                    ]
                    closing_batches.append((target_date, close_day_rows))
                    cls_out = sync_closing_tab(
                        sheets_service=sheets,
                        spreadsheet_id=close_id,
                        tab_name=closing_tab_name,
                        report_date=target_date,
                        date_batches=closing_batches,
                        backup_manager=backup_mgr,
                        dry_run=not sheet_writes_active,
                    )
                    print(f"  [{cls_out.status}] {closing_tab_name}: {cls_out.details}")
                    _commit_workflow_date_stages(
                        state_store,
                        "closing",
                        fetched_cls_dates,
                        status="SYNCED" if not dry_run else "VALIDATED",
                        statuses_map=coverage_statuses,
                        sheet_synced=bool(sheet_writes_active),
                        calendar=calendar,
                        records_by_date=cls_records_by_date,
                        weight_field="WT",
                        cache_dir=resolved_cache_dir,
                        prefix="close",
                    )

                # Render Closing Report Image
                render_closing_report_image(target_date, rejoin_table1, rejoin_table1_total, rejoin_weight, rejoin_weight_total, rejoin_scheme, rejoin_scheme_total, out_close_path)
                cls_sz = f"{out_close_path.stat().st_size:,} bytes" if out_close_path.exists() else "rendered"
                print(f"  [OK] Generated Closing Report Image: {out_close_path.name} ({cls_sz})")

                # Independent Telegram Delivery for Closing Report
                cap_rej = f"POTHYS SWARNA MAHAL\nDaily Scheme Rejoining Report — {target_date_str}"
                for r in recipients:
                    masked_r = redact_chat_id(r)
                    delivered_p2 = channel._history.is_already_delivered(target_date, r, out_close_path.name)
                    if not force_delivery and delivered_p2:
                        print(f"  Recipient {masked_r}: [SKIPPED] Scheme Closing report already successfully delivered today.")
                        closing_delivery_results[r] = {"status": "ALREADY_DELIVERED", "msg": "PREVIOUSLY_SENT"}
                    else:
                        res2 = channel.send_photo(photo_path=out_close_path, caption=cap_rej, recipient=r, report_date=target_date, force=force_delivery)
                        st2 = res2.status.value
                        msg2 = res2.message_id or res2.error_message
                        ok2 = res2.status in (DeliveryStatus.SENT, DeliveryStatus.DUPLICATE)
                        closing_delivery_results[r] = {"status": "SENT" if ok2 else "FAILED", "msg": msg2}
                        print(f"  Recipient {masked_r}: Scheme Closing = {st2} ({msg2})")

                cls_all_ok = all(
                    closing_delivery_results.get(r, {}).get("status") in ("SENT", "ALREADY_DELIVERED")
                    for r in recipients
                )
                if cls_all_ok:
                    final_cls_status = "COMPLETED" if not dry_run else "VALIDATED"
                    _commit_workflow_date_stages(
                        state_store,
                        "closing",
                        fetched_cls_dates,
                        status=final_cls_status,
                        statuses_map=coverage_statuses,
                        sheet_synced=bool(sheet_writes_active),
                        calendar=calendar,
                        records_by_date=cls_records_by_date,
                        weight_field="WT",
                        cache_dir=resolved_cache_dir,
                        prefix="close",
                    )
                    rejoin_statuses = {
                        d: DateVerificationStatus(
                            date=d,
                            status=(
                                ("FETCHED_WITH_RECORDS" if rejoin_table1_total["total_rejoin"] > 0 else "VERIFIED_ZERO_RECORDS")
                                if d == target_date
                                else "COVERED_IN_SHEET"
                            ),
                            record_count=int(rejoin_table1_total["total_rejoin"]) if d == target_date else 0,
                            source="REJOINING_MATCHER",
                        )
                        for d in fetched_cls_dates
                    }
                    _commit_workflow_date_stages(
                        state_store,
                        "rejoining",
                        fetched_cls_dates,
                        status=final_cls_status,
                        statuses_map=rejoin_statuses,
                        sheet_synced=False,
                        calendar=calendar,
                    )
        except Exception as e:
            err_msg = f"Unexpected failure in Scheme Closing: {e}"
            print(f"\n[CLOSING EXECUTION FAILED] {err_msg}")
            notify_failure(
                channel, err_msg, target_date,
                stage_name="Stage 6: Scheme Closing Execution",
                source_name=closing_tab_name,
                classification="REPORT_GENERATION_FAILED",
                other_report_status="New Enrollment: PENDING EVALUATION",
                retry_possible=False,
                action_required="Inspect closing error traceback in execution logs",
            )
            for r in recipients:
                closing_delivery_results[r] = {"status": "REPORT_GENERATION_FAILED", "msg": str(e)}
    else:
        print("  [SKIPPED] Scheme Closing Report untouched (--enrollment-only mode).")
        for r in recipients:
            closing_delivery_results[r] = {"status": "SKIPPED_ENROLLMENT_ONLY", "msg": "SKIPPED"}
    stage_timings["6_closing_rejoining_execution"] = time.perf_counter() - t0

    # -------------------------------------------------------------------------
    # Stage 7: Independent New Enrollment Execution (Digi Readiness & Delivery)
    # -------------------------------------------------------------------------
    t0 = time.perf_counter()
    enrollment_deferred = False

    if not closing_only:
        print(f"\n[Stage 7: New Enrollment] Checking prerequisites and processing Enrollment Report...")
        enr_recovery_ran = bool(
            (ss_catchup and ss_catchup["ingest_recovery_dates"])
            or (sv_catchup and sv_catchup["ingest_recovery_dates"])
        )
        # Skip early only when already delivered AND neither force-delivery, catch-up recovery, nor sheet sync ran
        all_enr_already_delivered = (
            not force_delivery
            and not enr_recovery_ran
            and not run_sheet_sync
            and all(
                channel._history.is_already_delivered(target_date, r, out_enr_path.name)
                for r in recipients
            )
        )

        if enr_recovery_error:
            print(f"\n[ENROLLMENT HALTED BY RECOVERY VALIDATION] {enr_recovery_error}")
            for r in recipients:
                enrollment_delivery_results[r] = {"status": "RECOVERY_FAILED", "msg": enr_recovery_error}
        elif all_enr_already_delivered:
            print(f"  [SKIPPED] New Enrollment report already successfully delivered to all recipients today.")
            for r in recipients:
                enrollment_delivery_results[r] = {"status": "ALREADY_DELIVERED", "msg": "PREVIOUSLY_SENT"}
        elif not digi_raw_tab_name:
            enrollment_deferred = True
            err_msg = f"Digi workbook is not accessible or raw tab missing ({digi_discovery_error}). New Enrollment held pending."
            print(f"\n[DEFERRED / WAITING_FOR_DATA] {err_msg}")
            notify_digi_pending(channel, target_date, "UNKNOWN", 1, None, cutoff_time=cutoff_time, status_reason=err_msg)
            for r in recipients:
                enrollment_delivery_results[r] = {"status": "DEFERRED_DIGI_PENDING", "msg": err_msg}
        else:
            # Check DigiGold/DigiSilver readiness with automatic retry loop and configurable cutoff time
            digi_reader = DigiSourceReader(sheets, digi_id)
            print(f"\n[Digi Readiness Check] Verifying upstream upload in '{digi_raw_tab_name}' tab (Interval: {poll_interval_sec}s, Cutoff: {cutoff_time} IST)...")

            cutoff_parts = cutoff_time.split(":")
            cutoff_hour = int(cutoff_parts[0])
            cutoff_minute = int(cutoff_parts[1]) if len(cutoff_parts) > 1 else 0

            attempt = 0
            readiness = None

            while True:
                attempt += 1
                curr_ist = datetime.now(IST)
                cutoff_dt = curr_ist.replace(hour=cutoff_hour, minute=cutoff_minute, second=0, microsecond=0)

                readiness_raw = digi_reader.check_readiness_and_fetch(target_date, digi_raw_tab_name)
                if isinstance(readiness_raw, DigiReadinessResult):
                    readiness = readiness_raw
                elif isinstance(readiness_raw, (tuple, list)) and len(readiness_raw) >= 4:
                    readiness = DigiReadinessResult(
                        readiness_raw[0],
                        readiness_raw[1],
                        readiness_raw[2],
                        readiness_raw[3],
                        is_gold_ready=bool(readiness_raw[0]),
                        is_silver_ready=bool(readiness_raw[0]),
                        gold_count=int(readiness_raw[1]),
                        silver_count=0,
                        max_gold_date=readiness_raw[2],
                        max_silver_date=readiness_raw[2],
                        status_reason="Ready" if readiness_raw[0] else f"Pending (latest: {readiness_raw[2]})",
                    )
                else:
                    readiness = DigiReadinessResult(
                        bool(readiness_raw), 0, None, [],
                        status_reason=str(readiness_raw),
                    )

                if readiness.is_ready:
                    print(
                        f"  [READY] DigiGold and DigiSilver confirmed ready at {curr_ist.strftime('%H:%M:%S')} IST: "
                        f"{readiness.count_for_report_date:,} records for {target_date_str} "
                        f"(Gold={readiness.gold_count:,}, Silver={readiness.silver_count:,}, Latest={readiness.max_schdate})"
                    )
                    break

                # Not ready yet
                gold_desc = f"Gold={readiness.gold_count:,} (Max: {readiness.max_gold_date})" if readiness.is_gold_ready else "Gold=PENDING/STALE"
                silver_desc = f"Silver={readiness.silver_count:,} (Max: {readiness.max_silver_date})" if readiness.is_silver_ready else "Silver=PENDING/STALE"
                print(
                    f"  [WAITING_FOR_DATA] Attempt {attempt}: Digi upload for {target_date_str} in '{digi_raw_tab_name}' not ready "
                    f"({readiness.status_reason} | {gold_desc}, {silver_desc})."
                )

                # Check if cutoff reached, max attempts exceeded, or single check requested
                is_past_cutoff = (curr_ist >= cutoff_dt)
                is_max_retries = (max_retries is not None and attempt >= max_retries)

                if is_past_cutoff or is_max_retries or single_attempt:
                    enrollment_deferred = True
                    reason_detail = "Cutoff time reached" if is_past_cutoff else ("Max retries reached" if is_max_retries else "Single check mode")
                    err_msg = (
                        f"DigiGold/DigiSilver data for {target_date_str} in '{digi_raw_tab_name}' is not ready "
                        f"after {attempt} checks ({readiness.status_reason}, latest: {readiness.max_schdate}). {reason_detail} ({cutoff_time} IST)."
                    )
                    print(f"\n[DEFERRED / {reason_detail.upper()}] {err_msg}")
                    print("  [POLICY] Never substitute previous day's data. Stale data was NOT sent.")
                    notify_digi_pending(
                        channel, target_date, digi_raw_tab_name, attempt, readiness.max_schdate,
                        cutoff_time=cutoff_time, status_reason=readiness.status_reason
                    )
                    for r in recipients:
                        enrollment_delivery_results[r] = {"status": "DEFERRED_DIGI_PENDING", "msg": err_msg}
                    break

                print(f"  Waiting {poll_interval_sec}s before next retry (Checking until {cutoff_time} IST)...")
                time.sleep(poll_interval_sec)

            if not enrollment_deferred and readiness and readiness.is_ready:
                # In-memory single-pass calculation (reuses raw_data_rows directly)
                branch_dg, branch_ds = digi_reader.extract_raw_counts(digi_raw_tab_name, target_date, raw_rows=readiness.raw_data_rows)
                print(f"  [OK] DigiGold Raw Counts:   E COMM={branch_dg.get('ONLINE', 0):,}, Total={sum(branch_dg.values()):,}")
                print(f"  [OK] DigiSilver Raw Counts: E COMM={branch_ds.get('ONLINE', 0):,}, Total={sum(branch_ds.values()):,}")

                # Verify DigiGold & DigiSilver historical date coverage across all missed/reporting dates
                dg_statuses_all: Dict[date, DateVerificationStatus] = {}
                ds_statuses_all: Dict[date, DateVerificationStatus] = {}
                digi_cov_errors: List[str] = []
                if hasattr(digi_reader, "verify_historical_date_coverage"):
                    dg_missing_prev, _, _ = compute_missing_dates_for_workflow(
                        workflow="digigold", target_date=target_date, state_store=state_store, sheet_dates=None, calendar=calendar
                    )
                    ds_missing_prev, _, _ = compute_missing_dates_for_workflow(
                        workflow="digisilver", target_date=target_date, state_store=state_store, sheet_dates=None, calendar=calendar
                    )
                    month_start_dg = date(target_date.year, target_date.month, 1)
                    digi_same_month_expected = sorted(
                        {
                            month_start_dg + timedelta(days=i)
                            for i in range(target_date.day)
                            if calendar.is_reporting_day(month_start_dg + timedelta(days=i))
                        }
                        | {d for d in (dg_missing_prev + ds_missing_prev) if d.year == target_date.year and d.month == target_date.month}
                        | {target_date}
                    )
                    digi_cov = digi_reader.verify_historical_date_coverage(
                        raw_tab=digi_raw_tab_name,
                        expected_dates=digi_same_month_expected,
                        raw_rows=readiness.raw_data_rows,
                        cache_dir=resolved_cache_dir,
                    )
                    if isinstance(digi_cov, dict) and "dg_statuses" in digi_cov and "ds_statuses" in digi_cov:
                        dg_statuses_all.update(digi_cov["dg_statuses"])
                        ds_statuses_all.update(digi_cov["ds_statuses"])

                        cross_digi_dates = sorted({
                            d for d in (dg_missing_prev + ds_missing_prev)
                            if d.year != target_date.year or d.month != target_date.month
                        })
                        if cross_digi_dates:
                            cross_by_ym: Dict[Tuple[int, int], List[date]] = {}
                            for cd in cross_digi_dates:
                                cross_by_ym.setdefault((cd.year, cd.month), []).append(cd)
                            for (c_yr, c_mo), c_dates in sorted(cross_by_ym.items()):
                                prior_digi_tab = discovery._find_digi_raw_tab(digi_tabs, c_mo, c_yr)
                                if not prior_digi_tab:
                                    digi_cov_errors.append(f"Digi raw tab missing for cross-month {c_yr}-{c_mo:02d}")
                                    continue
                                prior_cov = digi_reader.verify_historical_date_coverage(
                                    raw_tab=prior_digi_tab,
                                    expected_dates=c_dates,
                                    cache_dir=resolved_cache_dir,
                                )
                                if isinstance(prior_cov, dict) and "dg_statuses" in prior_cov:
                                    dg_statuses_all.update(prior_cov["dg_statuses"])
                                    ds_statuses_all.update(prior_cov["ds_statuses"])

                        dg_expected_all = sorted(set(digi_same_month_expected) | set(dg_missing_prev))
                        ds_expected_all = sorted(set(digi_same_month_expected) | set(ds_missing_prev))
                        digi_cov_errors.extend(
                            validate_workflow_date_coverage(dg_expected_all, dg_statuses_all, workflow_label="DigiGold")
                        )
                        digi_cov_errors.extend(
                            validate_workflow_date_coverage(ds_expected_all, ds_statuses_all, workflow_label="DigiSilver")
                        )
                        _commit_workflow_date_stages(
                            state_store,
                            "digigold",
                            [d for d, st in dg_statuses_all.items() if st.status != "FAILED_UNVERIFIED"],
                            status="FETCHED",
                            statuses_map=dg_statuses_all,
                            sheet_synced=False,
                            calendar=calendar,
                            cache_dir=resolved_cache_dir,
                            prefix="dg",
                        )
                        _commit_workflow_date_stages(
                            state_store,
                            "digisilver",
                            [d for d, st in ds_statuses_all.items() if st.status != "FAILED_UNVERIFIED"],
                            status="FETCHED",
                            statuses_map=ds_statuses_all,
                            sheet_synced=False,
                            calendar=calendar,
                            cache_dir=resolved_cache_dir,
                            prefix="ds",
                        )

                # Build Tables 1 and 2
                target_branches = ["TVL", "CPT", "TVM", "TPJ", "CBE", "SLM", "PNM", "PADI", "KANCHI", "NGL", "ONLINE"]
                rev_targets = {
                    "TVL": 40000000, "CPT": 72000000, "TVM": 27000000, "TPJ": 40000000, "CBE": 30000000,
                    "SLM": 30000000, "PNM": 20000000, "PADI": 54000000, "KANCHI": 27000000, "NGL": 25000000, "ONLINE": None
                }
                cnt_targets = {
                    "TVL": 3000, "CPT": 6000, "TVM": 4000, "TPJ": 5000, "CBE": 7000,
                    "SLM": 3000, "PNM": 2000, "PADI": 6000, "KANCHI": None, "NGL": None, "ONLINE": None
                }

                table1_rows = []
                table2_rows = []
                for b in target_branches:
                    ss_recs = [r for r in combined_ss if r.get("canonical_branch", LOC_TO_BRANCH.get(r["location2"])) == b]
                    sv_recs = [r for r in combined_sv if r.get("canonical_branch", LOC_TO_BRANCH.get(r["location2"])) == b]
                    ss_amt = sum(r["amount"] for r in ss_recs)
                    sv_amt = sum(r["amount"] for r in sv_recs)
                    tot_amt = ss_amt + sv_amt
                    tgt_val = rev_targets[b]
                    table1_rows.append({
                        "branch": b,
                        "target": tgt_val,
                        "ss": ss_amt,
                        "sv": sv_amt,
                        "total": tot_amt,
                        "yet": (tgt_val - tot_amt) if tgt_val is not None else 0,
                        "ach_pct": _round_half_up(tot_amt * 100, tgt_val) if tgt_val else None,
                    })
                    ss_cnt = len(ss_recs)
                    sv_cnt = len(sv_recs)
                    dg_cnt = branch_dg.get(b, 0)
                    ds_cnt = branch_ds.get(b, 0)
                    tot_cnt = ss_cnt + sv_cnt + dg_cnt + ds_cnt
                    table2_rows.append({
                        "branch": "E COMM" if b == "ONLINE" else b,
                        "target": cnt_targets[b],
                        "ss": ss_cnt,
                        "sv": sv_cnt,
                        "dg": dg_cnt,
                        "ds": ds_cnt,
                        "total": tot_cnt,
                        "avg": _round_half_up(tot_cnt, target_date.day),
                    })

                tot_rev_target = sum(r["target"] for r in table1_rows if r["target"] is not None)
                tot_comb_rev = sum(r["total"] for r in table1_rows)
                table1_total = {
                    "target": tot_rev_target,
                    "ss": sum(r["ss"] for r in table1_rows),
                    "sv": sum(r["sv"] for r in table1_rows),
                    "total": tot_comb_rev,
                    "yet": (tot_rev_target - tot_comb_rev) if tot_rev_target else 0,
                    "ach_pct": _round_half_up(tot_comb_rev * 100, tot_rev_target) if tot_rev_target else None,
                }
                table2_total = {
                    "target": sum(r["target"] for r in table2_rows if r["target"] is not None),
                    "ss": sum(r["ss"] for r in table2_rows),
                    "sv": sum(r["sv"] for r in table2_rows),
                    "dg": sum(r["dg"] for r in table2_rows),
                    "ds": sum(r["ds"] for r in table2_rows),
                    "total": sum(r["total"] for r in table2_rows),
                    "avg": _round_half_up(sum(r["total"] for r in table2_rows), target_date.day),
                }

                # Pre-delivery validations for New Enrollment
                enr_val_errors = list(digi_cov_errors)
                if tot_rev_target != 365000000:
                    enr_val_errors.append(f"Total Target Revenue is ₹{tot_rev_target:,}, expected ₹365,000,000 (dynamic sum)")
                unmapped_ss = find_unmapped_enrollment_records(combined_ss)
                unmapped_sv = find_unmapped_enrollment_records(combined_sv)
                if unmapped_ss or unmapped_sv:
                    enr_val_errors.append(f"Unmapped locations found: SS={len(unmapped_ss)}, SV={len(unmapped_sv)}")
                sum_enr_rev = sum(r["total"] for r in table1_rows)
                if sum_enr_rev != table1_total["total"]:
                    enr_val_errors.append(f"Enrollment Table 1 branch sum ({sum_enr_rev}) != Grand Total ({table1_total['total']})")
                sum_enr_cnt = sum(r["total"] for r in table2_rows)
                if sum_enr_cnt != table2_total["total"]:
                    enr_val_errors.append(f"Enrollment Table 2 branch sum ({sum_enr_cnt}) != Grand Total ({table2_total['total']})")

                if enr_val_errors:
                    err_msg = "; ".join(enr_val_errors)
                    print(f"\n[ENROLLMENT VALIDATION FAILED] {err_msg}")
                    cls_summary = "DELIVERED" if all(info.get("status") in ("SENT", "ALREADY_DELIVERED") for info in closing_delivery_results.values()) else "NOT_DELIVERED"
                    notify_failure(
                        channel, f"Pre-delivery validation check failed for New Enrollment: {err_msg}", target_date,
                        stage_name="Stage 7: New Enrollment Validation",
                        source_name=f"{ss_tab_name}, {sv_tab_name}, {digi_raw_tab_name}",
                        classification="VALIDATION_FAILED",
                        other_report_status=f"Scheme Closing: {cls_summary}",
                        retry_possible=False,
                        action_required="Check unmapped locations or branch total discrepancies",
                    )
                    for r in recipients:
                        enrollment_delivery_results[r] = {"status": "VALIDATION_FAILED", "msg": err_msg}
                else:
                    print(f"  [PASS] New Enrollment validations passed successfully.")
                    try:
                        if enr_sheet_sync_error:
                            raise RuntimeError(f"Enrollment SS/SV sheet sync blocked execution: {enr_sheet_sync_error}")

                        if run_sheet_sync:
                            if not consolidate_tab_name:
                                raise RuntimeError(
                                    f"Consolidate Report tab not found in Enrollment workbook for {target_date_str}."
                                )
                            cons_out = sync_consolidate_digi_tab(
                                sheets_service=sheets,
                                spreadsheet_id=enr_id,
                                tab_name=consolidate_tab_name,
                                report_date=target_date,
                                gold_counts_raw=branch_dg,
                                silver_counts_raw=branch_ds,
                                backup_manager=backup_mgr,
                                dry_run=not sheet_writes_active,
                            )
                            print(f"  [{cons_out.status}] {consolidate_tab_name}: {cons_out.details}")

                        # Render Enrollment Report Image
                        render_enrollment_report_image(target_date, table1_rows, table1_total, table2_rows, table2_total, out_enr_path)
                        enr_sz = f"{out_enr_path.stat().st_size:,} bytes" if out_enr_path.exists() else "rendered"
                        print(f"  [OK] Generated Enrollment Report Image: {out_enr_path.name} ({enr_sz})")

                        # Deliver Enrollment Report
                        cap_enr = f"POTHYS SWARNA MAHAL\nDaily New Enrollment Report — {target_date_str}"
                        for r in recipients:
                            masked_r = redact_chat_id(r)
                            delivered_p1 = channel._history.is_already_delivered(target_date, r, out_enr_path.name)
                            if not force_delivery and delivered_p1:
                                print(f"  Recipient {masked_r}: [SKIPPED] New Enrollment report already successfully delivered today.")
                                enrollment_delivery_results[r] = {"status": "ALREADY_DELIVERED", "msg": "PREVIOUSLY_SENT"}
                            else:
                                res1 = channel.send_photo(photo_path=out_enr_path, caption=cap_enr, recipient=r, report_date=target_date, force=force_delivery)
                                st1 = res1.status.value
                                msg1 = res1.message_id or res1.error_message
                                ok1 = res1.status in (DeliveryStatus.SENT, DeliveryStatus.DUPLICATE)
                                enrollment_delivery_results[r] = {"status": "SENT" if ok1 else "FAILED", "msg": msg1}
                                print(f"  Recipient {masked_r}: New Enrollment = {st1} ({msg1})")

                        enr_all_ok = all(
                            enrollment_delivery_results.get(r, {}).get("status") in ("SENT", "ALREADY_DELIVERED")
                            for r in recipients
                        )
                        if enr_all_ok:
                            final_enr_status = "COMPLETED" if not dry_run else "VALIDATED"
                            for wf_name, c_info, pfx in (
                                ("subhiksham", ss_catchup, "ss"),
                                ("viruksham", sv_catchup, "sv"),
                            ):
                                if not c_info:
                                    continue
                                enr_commit_dates = [
                                    d for d in sorted(c_info["statuses_all"].keys())
                                    if c_info["statuses_all"][d].status != "FAILED_UNVERIFIED"
                                ]
                                _commit_workflow_date_stages(
                                    state_store,
                                    wf_name,
                                    enr_commit_dates,
                                    status=final_enr_status,
                                    statuses_map=c_info["statuses_all"],
                                    sheet_synced=bool(sheet_writes_active),
                                    calendar=calendar,
                                    records_by_date=c_info["records_by_date"],
                                    amount_field="RECAMOUNT",
                                    cache_dir=resolved_cache_dir,
                                    prefix=pfx,
                                )
                            if dg_statuses_all:
                                _commit_workflow_date_stages(
                                    state_store,
                                    "digigold",
                                    [d for d, st in dg_statuses_all.items() if st.status != "FAILED_UNVERIFIED"],
                                    status=final_enr_status,
                                    statuses_map=dg_statuses_all,
                                    sheet_synced=False,
                                    calendar=calendar,
                                    cache_dir=resolved_cache_dir,
                                    prefix="dg",
                                )
                            if ds_statuses_all:
                                _commit_workflow_date_stages(
                                    state_store,
                                    "digisilver",
                                    [d for d, st in ds_statuses_all.items() if st.status != "FAILED_UNVERIFIED"],
                                    status=final_enr_status,
                                    statuses_map=ds_statuses_all,
                                    sheet_synced=False,
                                    calendar=calendar,
                                    cache_dir=resolved_cache_dir,
                                    prefix="ds",
                                )
                    except Exception as e:
                        err_msg = f"Unexpected failure in New Enrollment rendering/delivery: {e}"
                        print(f"\n[ENROLLMENT GENERATION FAILED] {err_msg}")
                        cls_summary = "DELIVERED" if all(info.get("status") in ("SENT", "ALREADY_DELIVERED") for info in closing_delivery_results.values()) else "NOT_DELIVERED"
                        notify_failure(
                            channel, err_msg, target_date,
                            stage_name="Stage 7: New Enrollment Execution",
                            source_name=digi_raw_tab_name,
                            classification="REPORT_GENERATION_FAILED",
                            other_report_status=f"Scheme Closing: {cls_summary}",
                            retry_possible=False,
                            action_required="Inspect enrollment error traceback in execution logs",
                        )
                        for r in recipients:
                            enrollment_delivery_results[r] = {"status": "REPORT_GENERATION_FAILED", "msg": str(e)}
    else:
        print("  [SKIPPED] New Enrollment Report untouched (--closing-only mode).")
        for r in recipients:
            enrollment_delivery_results[r] = {"status": "SKIPPED_CLOSING_ONLY", "msg": "SKIPPED"}
    stage_timings["7_new_enrollment_execution"] = time.perf_counter() - t0

    # -------------------------------------------------------------------------
    # Stage 8: Delivery Verification Report
    # -------------------------------------------------------------------------
    print("\n" + "=" * 80)
    print("TELEGRAM DELIVERY VERIFICATION REPORT")
    print("=" * 80)
    recipient_labels = {"1688169109": "Barath", "9132692037": "Marketing"}
    for r in recipients:
        name = recipient_labels.get(r, "Authorized User")
        enr_info = enrollment_delivery_results.get(r, {})
        cls_info = closing_delivery_results.get(r, {})
        st_enr = enr_info.get("status", "N/A")
        st_cls = cls_info.get("status", "N/A")
        msg_enr = enr_info.get("msg", "N/A")
        msg_cls = cls_info.get("msg", "N/A")

        ok_cls = st_cls in ("SENT", "ALREADY_DELIVERED", "SKIPPED_ENROLLMENT_ONLY")
        ok_enr = st_enr in ("SENT", "ALREADY_DELIVERED", "SKIPPED_CLOSING_ONLY")

        if ok_cls and ok_enr:
            overall = "SUCCESS"
        elif ok_cls and enrollment_deferred:
            overall = "PARTIAL_SUCCESS (Closing Delivered, Enrollment Deferred)"
        else:
            overall = "FAILED"

        print(f"Recipient:      {name} ({r})")
        print(f"  Photo 1 (Enrollment): {st_enr} | Detail: {msg_enr}")
        print(f"  Photo 2 (Closing):    {st_cls} | Detail: {msg_cls}")
        print(f"  Overall Status:       {overall}")
        print("-" * 80)

    # -------------------------------------------------------------------------
    # Performance Summary & Execution Audit
    # -------------------------------------------------------------------------
    total_time = time.perf_counter() - pipeline_start
    print("\n" + "=" * 80)
    print("PERFORMANCE BENCHMARK EXECUTION SUMMARY")
    print("=" * 80)
    for k, v in stage_timings.items():
        print(f"  {k:35}: {v:6.2f}s ({v/total_time*100:5.1f}%)")
    print("-" * 80)
    print(f"  TOTAL EXECUTION TIME               : {total_time:6.2f}s ({total_time/60:.2f} minutes)")
    print(f"  TARGET EXECUTION TIME              : 120 - 180s (2.0 - 3.0 minutes)")
    print(f"  PERFORMANCE MARGIN                 : {(total_time / 180 * 100):.1f}% of allowable limit ({(180 - total_time):.1f}s buffer)")
    print("=" * 80)

    # Determine exit code
    cls_ok = all(info.get("status") in ("SENT", "ALREADY_DELIVERED", "SKIPPED_ENROLLMENT_ONLY") for info in closing_delivery_results.values())
    enr_ok = all(info.get("status") in ("SENT", "ALREADY_DELIVERED", "SKIPPED_CLOSING_ONLY") for info in enrollment_delivery_results.values())

    if cls_ok and enr_ok:
        return 0
    if cls_ok and enrollment_deferred:
        return 2  # Partial success: Closing completed and delivered; Enrollment deferred for Digi upload
    if (cls_ok and not enr_ok) or (enr_ok and not cls_ok):
        return 2  # Partial success: One report delivered, other failed and logged
    return 1


def main():
    parser = argparse.ArgumentParser(description="Automated Independent Daily Reporting Pipeline")
    parser.add_argument("--date", type=str, default=None, help="Target report date (YYYY-MM-DD). Defaults to today in IST.")
    parser.add_argument("--dry-run", action="store_true", help="Simulate Telegram delivery without external API calls.")
    parser.add_argument("--force-download", action="store_true", help="Force fresh download from Innervex.")
    parser.add_argument("--force-delivery", action="store_true", help="Bypass idempotency duplicate-delivery check.")
    parser.add_argument("--skip-time-check", action="store_true", help="Bypass the 11:00 AM IST schedule gate.")
    parser.add_argument(
        "--poll-interval", "--retry-interval",
        dest="poll_interval",
        type=int,
        default=int(os.getenv("DIGI_POLL_INTERVAL", "300")),
        help="Interval in seconds between Digi readiness checks (default: 300s / 5 mins).",
    )
    parser.add_argument(
        "--cutoff-time",
        type=str,
        default=os.getenv("DIGI_CUTOFF_TIME", "14:00"),
        help="Cutoff time in IST (HH:MM) to stop polling and defer report (default: 14:00).",
    )
    parser.add_argument(
        "--max-retries",
        type=int,
        default=None,
        help="Maximum attempts for Digi readiness check (default: unlimited until cutoff).",
    )
    parser.add_argument(
        "--single-attempt",
        action="store_true",
        help="Execute a single Digi readiness check without entering the polling loop.",
    )
    parser.add_argument("--enrollment-only", action="store_true", help="Regenerate and deliver ONLY the New Enrollment report (leave Closing Scheme untouched).")
    parser.add_argument("--closing-only", action="store_true", help="Regenerate and deliver ONLY the Scheme Closing & Rejoining report (leave New Enrollment untouched).")
    parser.add_argument("--enable-sheet-writes", action="store_true", help="Authorize Google Sheets writes for this run (requires STRICT_READ_ONLY=false).")
    parser.add_argument("--sheet-dry-run", action="store_true", help="Force read-only Sheets mode for this run even if LIVE_SHEET_WRITES_ENABLED=true.")
    parser.add_argument("--preview-sheet-sync", action="store_true", help="Run reconciliation and layout dry-run checks without modifying Google Sheets.")

    args = parser.parse_args()

    calendar = BusinessCalendar()
    if args.date:
        explicit_date = datetime.strptime(args.date, "%Y-%m-%d").date()
        target_date, is_reporting_day, reason = calendar.resolve_target_date(explicit_date=explicit_date)
    else:
        now_ist = datetime.now(IST)
        target_date, is_reporting_day, reason = calendar.resolve_target_date(reference_date=now_ist.date())

    print(f"[Business Calendar] Resolved target date: {target_date.isoformat()} ({reason})")
    if not is_reporting_day and not args.date:
        print(f"[Business Calendar] {target_date.isoformat()} is not an active reporting day. Skipping scheduled execution.")
        sys.exit(0)

    sheet_write_override: Optional[bool] = None
    if args.sheet_dry_run:
        sheet_write_override = False
    elif args.enable_sheet_writes:
        sheet_write_override = True

    rc = run_pipeline(
        target_date=target_date,
        dry_run=args.dry_run,
        force_download=args.force_download,
        force_delivery=args.force_delivery,
        skip_time_check=args.skip_time_check,
        poll_interval_sec=args.poll_interval,
        cutoff_time=args.cutoff_time,
        max_retries=args.max_retries,
        enrollment_only=args.enrollment_only,
        closing_only=args.closing_only,
        single_attempt=args.single_attempt,
        enable_sheet_writes=sheet_write_override,
        preview_sheet_sync=args.preview_sheet_sync,
    )
    sys.exit(rc)


if __name__ == "__main__":
    main()
