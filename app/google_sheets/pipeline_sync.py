"""Orchestration helpers for safeguarded Google Sheet updates inside the daily pipeline."""

from dataclasses import dataclass, field
from datetime import date
import logging
import os
from typing import Any, Dict, List, Optional, Tuple

from app.core.config import AppConfigBundle
from app.core.exceptions import AmbiguousTransactionIdentityError, GoogleSheetsError
from app.core.models import CleanedRecord
from app.google_sheets.backup import SheetBackupManager, validate_sheet_headers
from app.google_sheets.client import GoogleSheetsService, MockGoogleSheetsService
from app.google_sheets.reconciliation import LiveSheetReconciler, normalize_text
from app.google_sheets.writer import SheetWriter
from app.processing.cleaners import SchemeReportCleaner
from app.processing.location import LocationResolver, canonicalize_showroom_identity
from app.processing.rejoining import parse_date_safe
from app.processing.transformers import RecordTransformer
from app.reporting.closing import ClosingReportCleaner, ClosingSheetSync
from app.reporting.digi import ALL_SHOWROOM_BRANCHES, ConsolidateReportUpdater, DigiExtractionResult

logger = logging.getLogger("pothys_reporting")


@dataclass
class SheetSyncOutcome:
    """Structured outcome for a safeguarded Google Sheet synchronization step."""

    tab_name: str
    status: str  # WRITTEN, DRY_RUN_READY, ALREADY_UP_TO_DATE, NO_RECORDS
    written_count: int = 0
    skipped_count: int = 0
    backup_path: Optional[str] = None
    details: str = ""
    updated_ranges: List[str] = field(default_factory=list)


def resolve_sheet_writes_enabled(override: Optional[bool] = None) -> Tuple[bool, str]:
    """
    Determine whether live Google Sheet mutations are authorized.

    Requires BOTH:
      1. STRICT_READ_ONLY is not active (false/empty).
      2. Either an explicit override=True or LIVE_SHEET_WRITES_ENABLED=true.
    """
    if os.getenv("STRICT_READ_ONLY", "false").lower() in ("true", "1", "yes"):
        return False, "STRICT_READ_ONLY=true (emergency read-only kill switch active)"

    if override is not None:
        return bool(override), f"explicit_override={bool(override)}"

    live_flag = os.getenv("LIVE_SHEET_WRITES_ENABLED", "false").lower() in ("true", "1", "yes")
    if live_flag:
        return True, "STRICT_READ_ONLY=false and LIVE_SHEET_WRITES_ENABLED=true"
    return False, "LIVE_SHEET_WRITES_ENABLED=false (staged dry-run mode)"


def inspect_enrollment_tab_n2_formula(
    sheets_service: GoogleSheetsService,
    spreadsheet_id: str,
    tab_name: str,
) -> bool:
    """Validate SS/SV tab headers and detect whether legacy N2 array formula exists."""
    expected_hdrs = {
        0: "COSTNAME",
        1: "CLIENTID",
        2: "GROUPCODE",
        3: "MSNO",
        4: "NAME",
        5: "SCHDATE",
        7: "LOCATION",
        8: "RECAMOUNT",
        9: "MOBILENO",
        10: "SCHEME",
        11: "COMMNAME",
        12: "COMMCODE",
    }
    headers = validate_sheet_headers(
        sheets_service, spreadsheet_id, tab_name, expected_hdrs, header_range="A1:N1"
    )
    loc2_hdr = headers[6] if len(headers) > 6 else ""
    if loc2_hdr not in ("LOCATION 2", "LOCATION_2"):
        raise GoogleSheetsError(
            f"Pre-write header validation failed in '{tab_name}': Col G expected 'LOCATION 2', found '{loc2_hdr}'."
        )
    if len(headers) < 14:
        return False
    n2 = sheets_service.read_formulas(spreadsheet_id, f"{tab_name}!N2:N2")
    return bool(n2 and n2[0] and str(n2[0][0]).startswith("="))


def _deduplicate_intraday_records(
    enriched_records: List[CleanedRecord],
    scheme_code: str,
    report_date: date,
) -> Tuple[List[CleanedRecord], int]:
    """
    Collapse exact intra-day duplicate MSNO records before LiveSheetReconciler while failing
    closed on genuine amount or physical branch conflicts.
    """
    by_msno: Dict[str, Tuple[int, CleanedRecord, str, str]] = {}
    unique_list: List[CleanedRecord] = []
    skipped = 0

    for rec in enriched_records:
        msno_key = normalize_text(rec.MSNO).upper()
        if not msno_key:
            unique_list.append(rec)
            continue

        ident = canonicalize_showroom_identity(rec.LOCATION_2 or "")
        existing_entry = by_msno.get(msno_key)
        if existing_entry is None:
            by_msno[msno_key] = (len(unique_list), rec, ident.canonical_branch, ident.channel)
            unique_list.append(rec)
            continue

        idx_u, ex_rec, ex_branch, ex_channel = existing_entry
        if abs(float(ex_rec.RECAMOUNT or 0.0) - float(rec.RECAMOUNT or 0.0)) > 0.01:
            raise AmbiguousTransactionIdentityError(
                f"Ambiguous intra-day {scheme_code} amount for MSNO={msno_key} on {report_date.isoformat()}: "
                f"₹{float(ex_rec.RECAMOUNT or 0.0):,.2f} vs ₹{float(rec.RECAMOUNT or 0.0):,.2f}"
            )

        if ex_branch != ident.canonical_branch:
            if ex_channel in ("ONLINE", "ECOMM") and ident.channel in ("ONLINE", "ECOMM"):
                if ex_branch == "ONLINE" and ident.canonical_branch != "ONLINE":
                    unique_list[idx_u] = rec
                    by_msno[msno_key] = (idx_u, rec, ident.canonical_branch, ident.channel)
                    skipped += 1
                    continue
                if ex_branch != "ONLINE" and ident.canonical_branch == "ONLINE":
                    skipped += 1
                    continue
            raise AmbiguousTransactionIdentityError(
                f"Ambiguous intra-day {scheme_code} location for MSNO={msno_key} on {report_date.isoformat()}: "
                f"'{ex_rec.LOCATION_2}' ({ex_branch}) vs '{rec.LOCATION_2}' ({ident.canonical_branch})"
            )

        skipped += 1

    return unique_list, skipped


def sync_enrollment_scheme_tab(
    *,
    sheets_service: GoogleSheetsService,
    spreadsheet_id: str,
    tab_name: str,
    scheme_code: str,
    report_date: date,
    fresh_items: List[Dict[str, Any]],
    config_bundle: AppConfigBundle,
    loc_resolver: LocationResolver,
    backup_manager: SheetBackupManager,
    dry_run: bool = False,
    date_batches: Optional[List[Tuple[date, List[Dict[str, Any]]]]] = None,
) -> SheetSyncOutcome:
    """Reconcile, back up, and safely append chronological SS/SV date batches to a monthly tab."""
    scheme_upper = scheme_code.strip().upper()
    if scheme_upper not in ("SS", "SV"):
        raise ValueError(f"Unsupported scheme_code '{scheme_code}'. Expected 'SS' or 'SV'.")
    report_id = "subhiksham" if scheme_upper == "SS" else "viruksham"

    raw_batches = date_batches if date_batches is not None else [(report_date, fresh_items)]
    sorted_batches = sorted(raw_batches, key=lambda pair: pair[0])

    cleaner = SchemeReportCleaner(config_bundle.get_report(report_id))
    transformer = RecordTransformer(loc_resolver)

    chronological_records: List[CleanedRecord] = []
    seen_cross_batch_msnos: Dict[str, Tuple[date, CleanedRecord, str, str]] = {}
    intra_dups = 0
    zero_dates: List[str] = []

    for batch_date, raw_items in sorted_batches:
        target_items = [
            item for item in (raw_items or [])
            if parse_date_safe(item.get("SCHDATE")) == batch_date
        ]
        if not target_items:
            zero_dates.append(batch_date.isoformat())
            continue

        clean_res = cleaner.clean_and_validate(target_items, report_date=batch_date)
        invalid_records = [r for r in clean_res.records if not r.is_valid]
        if invalid_records:
            raise GoogleSheetsError(
                f"Refusing to write invalid {scheme_upper} records for {batch_date.isoformat()} to '{tab_name}': "
                f"{len(invalid_records)} record(s) failed cleaning validation ({invalid_records[0].validation_errors})."
            )

        enriched = transformer.enrich_records(clean_res.records, scheme_type=scheme_upper.lower())
        batch_deduped, batch_dups = _deduplicate_intraday_records(enriched, scheme_upper, batch_date)
        intra_dups += batch_dups

        for rec in batch_deduped:
            msno_key = normalize_text(rec.MSNO).upper()
            if msno_key and msno_key in seen_cross_batch_msnos:
                prev_dt, prev_rec, prev_br, prev_ch = seen_cross_batch_msnos[msno_key]
                ident = canonicalize_showroom_identity(rec.LOCATION_2 or "")
                if abs(float(prev_rec.RECAMOUNT or 0.0) - float(rec.RECAMOUNT or 0.0)) > 0.01:
                    raise AmbiguousTransactionIdentityError(
                        f"Ambiguous multi-date {scheme_upper} amount for MSNO={msno_key}: "
                        f"{prev_dt.isoformat()} ₹{float(prev_rec.RECAMOUNT or 0.0):,.2f} vs "
                        f"{batch_date.isoformat()} ₹{float(rec.RECAMOUNT or 0.0):,.2f}"
                    )
                if prev_br != ident.canonical_branch and not (
                    prev_ch in ("ONLINE", "ECOMM") and ident.channel in ("ONLINE", "ECOMM")
                ):
                    raise AmbiguousTransactionIdentityError(
                        f"Ambiguous multi-date {scheme_upper} branch for MSNO={msno_key}: "
                        f"'{prev_rec.LOCATION_2}' vs '{rec.LOCATION_2}'"
                    )
                intra_dups += 1
                continue

            if msno_key:
                ident = canonicalize_showroom_identity(rec.LOCATION_2 or "")
                seen_cross_batch_msnos[msno_key] = (batch_date, rec, ident.canonical_branch, ident.channel)
            chronological_records.append(rec)

    if not chronological_records:
        return SheetSyncOutcome(
            tab_name=tab_name,
            status="NO_RECORDS",
            details=(
                f"0 Innervex {scheme_upper} records across {len(sorted_batches)} date(s)"
                + (f" (verified zero-record dates: {zero_dates})." if zero_dates else ".")
            ),
        )

    has_n2_formula = inspect_enrollment_tab_n2_formula(sheets_service, spreadsheet_id, tab_name)

    reconciler = LiveSheetReconciler(sheets_service)
    rec_res = reconciler.reconcile_records(
        spreadsheet_id=spreadsheet_id,
        target_tab=tab_name,
        report_date=report_date,
        records=chronological_records,
    )
    if rec_res.status.startswith("FAILED"):
        raise GoogleSheetsError(
            f"Live reconciliation failed for '{tab_name}': {rec_res.status} — {rec_res.error_message}"
        )
    if rec_res.conflict_count > 0:
        conflict_msgs = [
            f"{d.msno}: {'; '.join(d.conflict_reasons)}"
            for d in rec_res.details
            if d.category.value == "CONFLICT"
        ]
        raise GoogleSheetsError(
            f"Refusing to append to '{tab_name}': {rec_res.conflict_count} conflict(s) detected "
            f"({'; '.join(conflict_msgs[:3])})."
        )

    if rec_res.new_record_count == 0:
        return SheetSyncOutcome(
            tab_name=tab_name,
            status="ALREADY_UP_TO_DATE",
            written_count=0,
            skipped_count=rec_res.already_present_count + intra_dups,
            details=f"All {rec_res.incoming_record_count} record(s) across {len(sorted_batches)} date(s) already present in '{tab_name}'.",
        )

    if dry_run:
        return SheetSyncOutcome(
            tab_name=tab_name,
            status="DRY_RUN_READY",
            written_count=rec_res.new_record_count,
            skipped_count=rec_res.already_present_count + intra_dups,
            details=(
                f"Would append {rec_res.new_record_count} NEW {scheme_upper} row(s) across {len(sorted_batches)} date(s) "
                f"to '{tab_name}' (require_n2_formula={has_n2_formula})."
            ),
        )

    backup_path = backup_manager.create_tab_backup(
        service=sheets_service,
        spreadsheet_id=spreadsheet_id,
        tab_name=tab_name,
        report_date=report_date,
        tag=f"{scheme_upper.lower()}_pre_write",
        value_range="A1:N",
        formula_range="A1:N2",
    )

    writer = SheetWriter(sheets_service)
    append_res = writer.append_new_records(
        spreadsheet_id=spreadsheet_id,
        tab_name=tab_name,
        reconciliation_result=rec_res,
        records=chronological_records,
        dry_run=False,
        verify_after_write=True,
        require_n2_formula=has_n2_formula,
        format_dates_for_sheet=True,
    )
    return SheetSyncOutcome(
        tab_name=tab_name,
        status="WRITTEN",
        written_count=append_res.appended_count,
        skipped_count=append_res.skipped_duplicates_count + intra_dups,
        backup_path=str(backup_path),
        details=f"Appended {append_res.appended_count} verified {scheme_upper} row(s) across {len(sorted_batches)} date(s) to '{tab_name}'.",
    )


def sync_closing_tab(
    *,
    sheets_service: GoogleSheetsService,
    spreadsheet_id: str,
    tab_name: str,
    report_date: date,
    date_batches: List[Tuple[date, List[Dict[str, Any]]]],
    backup_manager: SheetBackupManager,
    dry_run: bool = False,
) -> SheetSyncOutcome:
    """
    Safely append missing closing date batches (including recovered gaps <= report_date)
    to the Closing sheet while skipping dates already present in Col A.
    """
    sync = ClosingSheetSync(sheets_service, spreadsheet_id=spreadsheet_id)
    schema_info = sync.detect_sheet_schema(tab_name)
    is_mock = isinstance(sheets_service, MockGoogleSheetsService)
    cleaner = ClosingReportCleaner()

    pending_batches: List[Tuple[date, List[Any]]] = []
    skipped_dates: List[str] = []

    for batch_date, raw_rows in sorted(date_batches, key=lambda pair: pair[0]):
        already, _ = sync.check_idempotency(tab_name, batch_date)
        if already:
            skipped_dates.append(batch_date.isoformat())
            continue
        if not raw_rows:
            continue
        cleaned = cleaner.clean_records(raw_rows, batch_date)
        if cleaned.rejected_rows:
            raise GoogleSheetsError(
                f"Refusing to write Closing rows for {batch_date.isoformat()} to '{tab_name}': "
                f"{len(cleaned.rejected_rows)} rejected row(s): {cleaned.rejected_rows[0]['issues']}."
            )
        if cleaned.cleaned_row_count > 0:
            pending_batches.append((batch_date, cleaned.records))

    total_planned = sum(len(recs) for _, recs in pending_batches)
    if total_planned == 0:
        return SheetSyncOutcome(
            tab_name=tab_name,
            status="ALREADY_UP_TO_DATE" if skipped_dates else "NO_RECORDS",
            written_count=0,
            skipped_count=len(skipped_dates),
            details=f"Closing tab '{tab_name}' already up to date (skipped existing dates: {skipped_dates}).",
        )

    if dry_run:
        dates_desc = ", ".join(f"{d.isoformat()} ({len(r)} rows)" for d, r in pending_batches)
        return SheetSyncOutcome(
            tab_name=tab_name,
            status="DRY_RUN_READY",
            written_count=total_planned,
            skipped_count=len(skipped_dates),
            details=f"Would append {total_planned} Closing row(s) to '{tab_name}' [{schema_info['schema']}]: {dates_desc}.",
        )

    last_row = sync.find_last_data_row(tab_name, col_range=schema_info["data_range_cols"])
    f_col_range = f"{schema_info['formula_start_col']}{last_row}:{schema_info['formula_end_col']}{last_row}"
    backup_path = backup_manager.create_tab_backup(
        service=sheets_service,
        spreadsheet_id=spreadsheet_id,
        tab_name=tab_name,
        report_date=report_date,
        tag="closing_pre_write",
        value_range="A1:J",
        formula_range=f_col_range,
    )

    total_written = 0
    written_ranges: List[str] = []
    for batch_date, records in pending_batches:
        curr_last = sync.find_last_data_row(tab_name, col_range=schema_info["data_range_cols"])
        start_r, end_r, form_range = sync.append_cleaned_records(
            tab_name=tab_name,
            records=records,
            schema_info=schema_info,
            last_existing_row=curr_last,
            is_mock_service=is_mock,
        )
        total_written += len(records)
        written_ranges.append(f"{tab_name}!A{start_r}:{schema_info['data_col_end']}{end_r}")
        if form_range:
            written_ranges.append(form_range)

    return SheetSyncOutcome(
        tab_name=tab_name,
        status="WRITTEN",
        written_count=total_written,
        skipped_count=len(skipped_dates),
        backup_path=str(backup_path),
        updated_ranges=written_ranges,
        details=f"Appended {total_written} verified Closing row(s) across {len(pending_batches)} date(s) to '{tab_name}'.",
    )


def sync_consolidate_digi_tab(
    *,
    sheets_service: GoogleSheetsService,
    spreadsheet_id: str,
    tab_name: str,
    report_date: date,
    gold_counts_raw: Dict[str, int],
    silver_counts_raw: Dict[str, int],
    backup_manager: SheetBackupManager,
    dry_run: bool = False,
) -> SheetSyncOutcome:
    """Validate layout, back up, and surgically update Digi counts, AVG formulas, and E3 title."""
    updater = ConsolidateReportUpdater(sheets_service, spreadsheet_id=spreadsheet_id)
    default_branches = tuple(ALL_SHOWROOM_BRANCHES) + ("ECOMMERCE",)
    norm_gold_in = updater._normalize_counts_map(gold_counts_raw)
    norm_silver_in = updater._normalize_counts_map(silver_counts_raw)
    gold_values = {b: norm_gold_in.get(b, 0) for b in default_branches}
    gold_values.update(norm_gold_in)
    silver_values = {b: norm_silver_in.get(b, 0) for b in default_branches}
    silver_values.update(norm_silver_in)
    extraction = DigiExtractionResult(
        report_date=report_date,
        gold_values=gold_values,
        silver_values=silver_values,
    )

    backup_path_str: Optional[str] = None
    if not dry_run:
        # Validate layout BEFORE taking backup or modifying any cell
        updater._resolve_destination_layout(tab_name)
        backup_path = backup_manager.create_tab_backup(
            service=sheets_service,
            spreadsheet_id=spreadsheet_id,
            tab_name=tab_name,
            report_date=report_date,
            tag="consolidate_pre_write",
            value_range="A1:N40",
            formula_range="A1:N40",
        )
        backup_path_str = str(backup_path)

    res = updater.update_consolidate_report(
        extraction=extraction,
        tab_name=tab_name,
        dry_run=dry_run,
    )
    return SheetSyncOutcome(
        tab_name=tab_name,
        status="DRY_RUN_READY" if dry_run else "WRITTEN",
        written_count=len(res.cells_updated),
        backup_path=backup_path_str,
        updated_ranges=list(res.cells_updated),
        details=(
            f"{'Would update' if dry_run else 'Updated & verified'} {tab_name} "
            f"({', '.join(res.cells_updated)}; divisor=/{res.avg_divisor})."
        ),
    )
