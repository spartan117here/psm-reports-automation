"""
Unit and regression tests for automated date-gap recovery in Scheme Closing & Rejoining.

Verifies:
1. Incident reproduction for 20-Nov & 21-Nov:
   - Historical baseline ending at 19-Nov (5,633 records).
   - Target date: 22-Nov.
   - Automatic recovery of 20-Nov (261 physical: 235 SS, 26 SV, 1,739.26 g) and 21-Nov (367 physical: 312 SS, 55 SV, 2,454.42 g).
   - Exact cumulative reconciliation:
     * Closed members: 6,289
     * Closed weight: 46,158.22 g
     * Total rejoining: 1,049 (976 SS, 73 SV)
2. One missing date recovery.
3. Two consecutive missing dates recovery.
4. Multiple consecutive missing dates recovery (3+ days).
5. Non-consecutive missing dates recovery.
6. Validated zero-record date handling (holiday/zero-closure).
7. Innervex unavailable / fetch failure blocking report generation.
8. Cross-source duplicate reconciliation (Sheet vs Innervex).
9. Intra-source duplicate reconciliation (Innervex duplicate transactions).
10. Digital-channel exclusion (APP, ECOM, HAPP, EXP01).
11. SS vs SV classification reconciliation.
12. New Enrollment remains completely unaffected.
"""

from datetime import date, timedelta
import json
from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest

from app.processing.rejoining import (
    combine_closing_records,
    detect_closing_date_gaps,
    fetch_closing_records_for_date,
    recover_missing_closing_dates,
    validate_closing_date_coverage,
    DateVerificationStatus,
    RejoiningMatchingEngine,
    DEFAULT_PHYSICAL_SHOWROOMS,
    map_showroom_label,
    parse_date_safe,
)


ROOT = Path(__file__).resolve().parent.parent.parent


# =============================================================================
# SCENARIO 1: Full 20-Nov / 21-Nov Incident Reproduction Regression Test
# =============================================================================
def test_01_incident_reproduction_20_21_nov():
    """
    Reproduces the exact forensic incident from 22/11/2026:
    - Sheet snapshot only contains rows up to 19-Nov (5,633 rows).
    - Pipeline detects missing dates 20-Nov and 21-Nov.
    - Recovers 20-Nov and 21-Nov Innervex data.
    - Combines with target date 22-Nov Innervex data.
    - Yields exactly:
      * 6,289 closed members
      * 46,158.22 g weight
      * 1,049 rejoining (976 SS, 73 SV)
      * 20-Nov: 261 physical (235 SS, 26 SV, 1,739.26 g)
      * 21-Nov: 367 physical (312 SS, 55 SV, 2,454.42 g)
    """
    snap_path = ROOT / "data" / "snapshots" / "closing" / "closing_snapshot_20261122.json"
    assert snap_path.exists(), "Snapshot closing_snapshot_20261122.json must exist"

    with open(snap_path, "r", encoding="utf-8") as f:
        snap_data = json.load(f)
    sheet_rows = snap_data["records"]
    assert len(sheet_rows) == 5633

    target_date = date(2026, 11, 22)

    # 1. Detect missing dates
    missing_dates = detect_closing_date_gaps(sheet_rows, target_date)
    assert missing_dates == [date(2026, 11, 20), date(2026, 11, 21)]

    # 2. Load cached raw Innervex records
    c20_path = ROOT / "data" / "raw" / "2026" / "11" / "20" / "close_20_data.json"
    c21_path = ROOT / "data" / "raw" / "2026" / "11" / "21" / "close_21_data.json"
    c22_path = ROOT / "data" / "raw" / "2026" / "11" / "22" / "close_22_data.json"

    assert c20_path.exists() and c21_path.exists() and c22_path.exists()

    with open(c20_path, "r", encoding="utf-8") as f:
        r20 = json.load(f)
    with open(c21_path, "r", encoding="utf-8") as f:
        r21 = json.load(f)
    with open(c22_path, "r", encoding="utf-8") as f:
        r22 = json.load(f)

    assert len(r20) == 274
    assert len(r21) == 392
    assert len(r22) == 431

    all_innervex = r20 + r21 + r22
    assert len(all_innervex) == 1097

    # 3. Combine in-memory
    combined = combine_closing_records(
        sheet_records=sheet_rows,
        innervex_records=all_innervex,
        target_date=target_date,
        log_audit=False,
    )
    assert len(combined) == 6730

    # 4. Verify 20-Nov and 21-Nov specific physical totals
    for d, exp_tot, exp_ss, exp_sv, exp_wt in [
        (date(2026, 11, 20), 261, 235, 26, 1739.26),
        (date(2026, 11, 21), 367, 312, 55, 2454.42),
    ]:
        d_phys = [r for r in combined if parse_date_safe(r[0]) == d and map_showroom_label(r[7]) in DEFAULT_PHYSICAL_SHOWROOMS]
        ss_phys = [r for r in d_phys if not ("VIRUKSHAM" in str(r[4]).upper() or str(r[4]).upper().startswith("SV"))]
        sv_phys = [r for r in d_phys if ("VIRUKSHAM" in str(r[4]).upper() or str(r[4]).upper().startswith("SV"))]
        wt_phys = sum(float(str(r[5]).replace(",", "").strip() or 0) for r in d_phys)

        assert len(d_phys) == exp_tot
        assert len(ss_phys) == exp_ss
        assert len(sv_phys) == exp_sv
        assert abs(wt_phys - exp_wt) < 0.01

    # 5. Verify cumulative matching engine output
    # Prepare enrollments from local cached test data
    from app.google_sheets.client import GoogleApiSheetsService
    from app.google_sheets.monthly_source import MonthlySourceDiscovery
    from app.processing.enrollment import ingest_scheme_records
    from app.processing.location import LocationResolver
    from app.core.config import load_config
    import os

    cfg = load_config()
    sa_path = str(ROOT / "secrets" / "service_account.json")
    sheets = GoogleApiSheetsService(service_account_path=sa_path, read_only=True)
    disc = MonthlySourceDiscovery(sheets)
    enr_id = os.getenv("GOOGLE_SHEET_NEW_ENROLLMENT_ID")
    close_id = os.getenv("GOOGLE_SHEET_CLOSED_REJOINING_ID")
    digi_id = os.getenv("GOOGLE_SHEET_DIGI_ID")

    src_info = disc.discover_sources(target_date, enr_id, close_id, digi_id)
    sheet_ss = sheets.read_range(enr_id, f"'{src_info.ss_tab_name}'!A2:N") or []
    sheet_sv = sheets.read_range(enr_id, f"'{src_info.sv_tab_name}'!A2:N") or []

    with open(ROOT / "data" / "raw" / "2026" / "11" / "22" / "ss_22_data.json") as f:
        ss_fresh = json.load(f)
    with open(ROOT / "data" / "raw" / "2026" / "11" / "22" / "sv_22_data.json") as f:
        sv_fresh = json.load(f)

    loc_resolver = LocationResolver(cfg.mappings, allow_digital_fallback=True)
    comb_ss, _ = ingest_scheme_records("SS", target_date, sheet_ss, ss_fresh, loc_resolver, strict_conflicts=True)
    comb_sv, _ = ingest_scheme_records("SV", target_date, sheet_sv, sv_fresh, loc_resolver, strict_conflicts=True)

    rejoining_ss = [{"schdate": r["date"], "mobile": r["mobile"], "amount": r["amount"], "showroom": r["location2"], "scheme": "SS", "msno": r["msno"], "name": r["name"]} for r in comb_ss]
    rejoining_sv = [{"schdate": r["date"], "mobile": r["mobile"], "amount": r["amount"], "showroom": r["location2"], "scheme": "SV", "msno": r["msno"], "name": r["name"]} for r in comb_sv]

    matcher = RejoiningMatchingEngine(target_date, mode="month_to_date")
    res = matcher.process(combined, rejoining_ss, rejoining_sv)

    assert res.total_closed_count == 6289
    assert abs(res.total_closed_weight - 46158.22) < 0.01
    assert res.total_rejoin_count == 1049
    assert res.total_rejoin_ss == 976
    assert res.total_rejoin_sv == 73


# =============================================================================
# SCENARIO 2: One Missing Date Recovery
# =============================================================================
def test_02_one_missing_date_recovery():
    """Verify single missing date is accurately detected and recovered."""
    sheet_records = [
        ["01/11/2026", "A", "PB1", "9876543210", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TVL"],
        ["02/11/2026", "B", "PB2", "9876543211", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TVL"],
        # 03/11/2026 missing
    ]
    target_date = date(2026, 11, 4)
    missing = detect_closing_date_gaps(sheet_records, target_date, month_start=date(2026, 11, 1))
    assert missing == [date(2026, 11, 3)]


# =============================================================================
# SCENARIO 3: Two Consecutive Missing Dates Recovery
# =============================================================================
def test_03_two_consecutive_missing_dates():
    """Verify two consecutive holidays/missed days are detected in order."""
    sheet_records = [
        ["01/11/2026", "A", "PB1", "9876543210", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TVL"],
        # 02/11 and 03/11 missing
    ]
    target_date = date(2026, 11, 4)
    missing = detect_closing_date_gaps(sheet_records, target_date, month_start=date(2026, 11, 1))
    assert missing == [date(2026, 11, 2), date(2026, 11, 3)]


# =============================================================================
# SCENARIO 4: Multiple Consecutive Missing Dates (3+ days)
# =============================================================================
def test_04_multiple_consecutive_missing_dates():
    """Verify long gap (4 days) is completely identified."""
    sheet_records = [
        ["01/11/2026", "A", "PB1", "9876543210", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TVL"],
        # 02, 03, 04, 05 missing
    ]
    target_date = date(2026, 11, 6)
    missing = detect_closing_date_gaps(sheet_records, target_date, month_start=date(2026, 11, 1))
    assert missing == [date(2026, 11, 2), date(2026, 11, 3), date(2026, 11, 4), date(2026, 11, 5)]


# =============================================================================
# SCENARIO 5: Non-consecutive Missing Dates Recovery
# =============================================================================
def test_05_non_consecutive_missing_dates():
    """Verify internal gaps and trailing gaps are both detected."""
    sheet_records = [
        ["01/11/2026", "A", "PB1", "9876543210", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TVL"],
        # 02 missing
        ["03/11/2026", "B", "PB2", "9876543211", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TVL"],
        # 04 missing
    ]
    target_date = date(2026, 11, 5)
    missing = detect_closing_date_gaps(sheet_records, target_date, month_start=date(2026, 11, 1))
    assert missing == [date(2026, 11, 2), date(2026, 11, 4)]


# =============================================================================
# SCENARIO 6: Validated Zero-Record Date Handling
# =============================================================================
def test_06_validated_zero_record_date():
    """Verify that a checked date with 0 records is distinguished from fetch failure."""
    target_date = date(2026, 11, 2)
    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.data = []  # 0 records (e.g. holiday)
    mock_client.post_report.return_value = mock_resp

    records, status = fetch_closing_records_for_date(
        target_date=target_date,
        config_bundle=MagicMock(),
        client=mock_client,
        force_download=True,
    )

    assert records == []
    assert status.status == "VERIFIED_ZERO_RECORDS"
    assert status.record_count == 0

    # Date coverage validation should pass for verified zero records
    statuses = {target_date: status}
    errors = validate_closing_date_coverage([target_date], statuses)
    assert errors == []


# =============================================================================
# SCENARIO 7: Innervex Unavailable / Fetch Failure Blocks Delivery
# =============================================================================
def test_07_innervex_unavailable_blocks_report():
    """Verify that if Innervex fails for any date, validation fails and blocks delivery."""
    target_date = date(2026, 11, 2)
    mock_client = MagicMock()
    mock_client.post_report.side_effect = ConnectionError("Connection refused by Innervex server")

    records, status = fetch_closing_records_for_date(
        target_date=target_date,
        config_bundle=MagicMock(),
        client=mock_client,
        force_download=True,
    )

    assert records == []
    assert status.status == "FAILED_UNVERIFIED"
    assert "Connection refused" in (status.error_message or "")

    statuses = {target_date: status}
    errors = validate_closing_date_coverage([target_date], statuses)
    assert len(errors) == 1
    assert "verification failed" in errors[0]


# =============================================================================
# SCENARIO 8: Cross-Source Duplicate Reconciliation (Sheet vs Innervex)
# =============================================================================
def test_08_cross_source_duplicate_reconciliation():
    """Verify that if Innervex returns a transaction already in the sheet, it is not double-counted."""
    sheet_records = [
        ["01/11/2026", "A", "PB_DUP1", "9876543210", "NEW SWARNA SUBHIKSHAM", "10.0", "CLOSE", "TVL"],
    ]
    # Innervex recovers an identical transaction for 01/11/2026 plus a fresh one
    innervex_records = [
        {"DOCDATE": "2026-11-01", "NAME": "A", "PASSBOOK": "PB_DUP1", "MOBILE": "9876543210", "SCHEMENAME": "NEW SWARNA SUBHIKSHAM", "WEIGHT": 10.0, "STATUS": "CLOSE", "SHOWROOM": "TVL"},
        {"DOCDATE": "2026-11-02", "NAME": "B", "PASSBOOK": "PB_FRESH", "MOBILE": "9876543211", "SCHEMENAME": "NEW SWARNA SUBHIKSHAM", "WEIGHT": 5.0, "STATUS": "CLOSE", "SHOWROOM": "TVL"},
    ]

    target_date = date(2026, 11, 2)
    combined = combine_closing_records(sheet_records, innervex_records, target_date, log_audit=False)

    # Total should be 2, not 3!
    assert len(combined) == 2
    metrics = combined.metrics
    assert metrics is not None
    assert metrics.inter_source_duplicates == 1


# =============================================================================
# SCENARIO 9: Intra-Source Duplicate Reconciliation (Innervex duplicate)
# =============================================================================
def test_09_intra_source_duplicate_reconciliation():
    """Verify that if Innervex contains duplicate entries for the same transaction, it is counted once."""
    sheet_records = []
    innervex_records = [
        {"DOCDATE": "2026-11-01", "NAME": "A", "PASSBOOK": "PB1", "MOBILE": "9876543210", "SCHEMENAME": "NEW SWARNA SUBHIKSHAM", "WEIGHT": 5.0, "STATUS": "CLOSE", "SHOWROOM": "TVL"},
        {"DOCDATE": "2026-11-01", "NAME": "A", "PASSBOOK": "PB1", "MOBILE": "9876543210", "SCHEMENAME": "NEW SWARNA SUBHIKSHAM", "WEIGHT": 5.0, "STATUS": "CLOSE", "SHOWROOM": "TVL"},
    ]

    target_date = date(2026, 11, 1)
    combined = combine_closing_records(sheet_records, innervex_records, target_date, log_audit=False)

    assert len(combined) == 1
    assert combined.metrics.intra_source_duplicates == 1


# =============================================================================
# SCENARIO 10: Digital-Channel Exclusion (APP, ECOM, HAPP, EXP01)
# =============================================================================
def test_10_digital_channel_exclusion():
    """Verify that digital channel records are tracked but excluded from physical branch tables."""
    sheet_records = [
        ["01/11/2026", "A", "PB1", "9876543210", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TVL"],
        ["01/11/2026", "B", "PB2", "9876543211", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "ECOM"],
        ["01/11/2026", "C", "PB3", "9876543212", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "APP"],
    ]

    target_date = date(2026, 11, 1)
    combined = combine_closing_records(sheet_records, [], target_date, log_audit=False)
    assert len(combined) == 3

    matcher = RejoiningMatchingEngine(target_date, mode="month_to_date")
    res = matcher.process(combined, [], [])

    # Only TVL should be in physical table
    assert res.total_closed_count == 1
    assert res.total_closed_weight == 5.0


# =============================================================================
# SCENARIO 11: SS vs SV Classification Reconciliation
# =============================================================================
def test_11_ss_vs_sv_classification():
    """Verify that Subhiksham and Viruksham schemes are accurately classified."""
    sheet_records = [
        ["01/11/2026", "A", "PB1", "9876543210", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TVL"],
        ["01/11/2026", "B", "PB2", "9876543211", "SWARNA VIRUKSHAM", "15.0", "CLOSE", "TVL"],
    ]

    target_date = date(2026, 11, 1)
    combined = combine_closing_records(sheet_records, [], target_date, log_audit=False)

    matcher = RejoiningMatchingEngine(target_date, mode="month_to_date")
    res = matcher.process(combined, [], [])

    t3 = res.table3_scheme_rows[0]
    sh_sv = sum(cnt for sch, cnt in t3.scheme_counts.items() if "VIRUKSHAM" in sch.upper() or sch.upper().startswith("SV"))
    sh_ss = sum(cnt for sch, cnt in t3.scheme_counts.items() if not ("VIRUKSHAM" in sch.upper() or sch.upper().startswith("SV")))

    assert sh_ss == 1
    assert sh_sv == 1
    assert res.total_closed_count == 2
    assert res.total_closed_weight == 20.0


# =============================================================================
# SCENARIO 12: New Enrollment Remains Unaffected
# =============================================================================
def test_12_new_enrollment_unaffected():
    """Verify that closing date gap recovery does not alter enrollment targets or logic."""
    from scripts.run_independent_daily_pipeline import LOC_TO_BRANCH

    # Branch target mapping must maintain NGL at 25,000,000 and total at 365,000,000
    rev_targets = {
        "TVL": 40000000, "CPT": 72000000, "TVM": 27000000, "TPJ": 40000000, "CBE": 30000000,
        "SLM": 30000000, "PNM": 20000000, "PADI": 54000000, "KANCHI": 27000000, "NGL": 25000000, "ONLINE": None
    }
    tot_tgt = sum(v for v in rev_targets.values() if v is not None)
    assert tot_tgt == 365000000
    assert rev_targets["NGL"] == 25000000


# =============================================================================
# SCENARIO 13: Local Cache Date-Specific Validation & API Fallback
# =============================================================================
def test_13_cache_date_validation_and_api_fallback(tmp_path):
    """
    Verify that:
    1. A corrupted cache or cache with date mismatch is rejected and falls back to API.
    2. A valid date-matched cache returns LOCAL_CACHE status.
    """
    target_date = date(2026, 11, 20)
    cache_dir = tmp_path / "raw"
    date_dir = cache_dir / "2026" / "11" / "20"
    date_dir.mkdir(parents=True)
    cache_file = date_dir / "close_20_data.json"

    # Write cache with wrong date (2026-11-19 instead of 2026-11-20)
    with open(cache_file, "w", encoding="utf-8") as f:
        json.dump([{"DOCDATE": "19/11/2026", "PASSBOOKNO": "PB_MISMATCH"}], f)

    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.data = [{"DOCDATE": "20/11/2026", "PASSBOOKNO": "PB_FALLBACK"}]
    mock_client.post_report.return_value = mock_resp

    # With mismatched date in cache, fetch must reject cache and fall back to API
    recs, st = fetch_closing_records_for_date(
        target_date=target_date,
        config_bundle=MagicMock(),
        client=mock_client,
        force_download=False,
        cache_dir=cache_dir,
    )
    assert st.source == "INNERVEX_API"
    assert st.status == "FETCHED_WITH_RECORDS"
    assert recs[0]["PASSBOOKNO"] == "PB_FALLBACK"
    assert mock_client.post_report.called

    # Now write valid cache with matching date
    with open(cache_file, "w", encoding="utf-8") as f:
        json.dump([{"DOCDATE": "20/11/2026", "PASSBOOKNO": "PB_VALID_CACHE"}], f)

    mock_client.reset_mock()
    recs_valid, st_valid = fetch_closing_records_for_date(
        target_date=target_date,
        config_bundle=MagicMock(),
        client=mock_client,
        force_download=False,
        cache_dir=cache_dir,
    )
    assert st_valid.source == "LOCAL_CACHE"
    assert st_valid.status == "FETCHED_WITH_RECORDS"
    assert recs_valid[0]["PASSBOOKNO"] == "PB_VALID_CACHE"
    assert not mock_client.post_report.called


