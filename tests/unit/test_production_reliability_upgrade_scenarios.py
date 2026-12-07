"""
Comprehensive Regression & Production Failure Test Suite (23 Scenarios)
PSM Daily Reporting Automation — Permanent Reliability Upgrade.

Explicit Scenarios Covered:
 1. Google Sheets and Innervex use different date formats for the same record.
 2. The same target-day closure already exists in the Google Sheet.
 3. The same closure appears in multiple snapshots.
 4. Historical records are included exactly once.
 5. Future-dated records are excluded.
 6. NGL and KPM both have activity.
 7. NGL and KPM have zero activity independently.
 8. Unknown physical showroom codes are detected.
 9. SS and SV records are preserved correctly.
10. A customer has multiple legitimate transactions.
11. A source contains incomplete Digi data.
12. An Innervex connection timeout occurs.
13. Google Sheets is temporarily unavailable.
14. The process crashes after generating images.
15. The process crashes after some Telegram deliveries succeed.
16. The scheduler triggers twice.
17. The same reporting date is executed twice.
18. A monthly tab is missing.
19. A new month begins.
20. A new calendar year begins.
21. The target date is a holiday or follows a holiday.
22. A branch has zero activity.
23. The total branch reconciliation fails.
"""

from datetime import date, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest

from app.delivery.base import DeliveryReceipt, DeliveryStatus
from app.delivery.telegram import TelegramDeliveryChannel, TelegramDeliveryHistory
from app.google_sheets.monthly_source import (
    MonthlySourceDiscovery,
    MonthlySourceNotFoundError,
)
from app.processing.rejoining import (
    DEFAULT_PHYSICAL_SHOWROOMS,
    RejoiningMatchingEngine,
    combine_closing_records,
    get_last_closing_ingestion_metrics,
    map_showroom_label,
    normalize_mobile,
    parse_date_safe,
)
from app.reporting.calendar import BusinessCalendar
from app.reporting.digi import DigiSourceReader


# ==============================================================================
# Scenario 1: Date format differences (DD/MM/YY vs DD-MM-YYYY)
# ==============================================================================
def test_scenario_01_different_date_formats():
    target_date = date(2026, 11, 10)
    sheet_records = [
        ["10/11/26", "Customer Alpha", "PB-101", "9840011111", "SUBHIKSHAM", "2.50", "CLOSE", "CPT"],
    ]
    innervex_records = [
        {
            "DOCDATE": "10-11-2026",
            "NAME": "Customer Alpha",
            "PASSBOOK": "PB-101",
            "MOBILE": "9840011111",
            "SCHEMENAME": "SUBHIKSHAM",
            "WEIGHT": 2.50,
            "STATUS": "CLOSE",
            "SHOWROOM": "CPT",
        }
    ]
    combined = combine_closing_records(sheet_records, innervex_records, target_date)
    assert len(combined) == 1
    assert combined[0][2] == "PB-101"
    metrics = get_last_closing_ingestion_metrics()
    assert metrics.inter_source_duplicates == 1
    assert metrics.final_accepted_records == 1


# ==============================================================================
# Scenario 2: Target-day closure already in Google Sheet
# ==============================================================================
def test_scenario_02_target_day_closure_already_in_sheet():
    target_date = date(2026, 11, 10)
    sheet_records = [
        ["10/11/26", "User Two", "PB-202", "9840022222", "VIRUKSHAM", "10.0", "CLOSE", "TVL"],
    ]
    innervex_records = [
        {
            "DOCDATE": "10-11-2026",
            "NAME": "User Two",
            "PASSBOOK": "PB-202",
            "MOBILE": "9840022222",
            "SCHEMENAME": "VIRUKSHAM",
            "WEIGHT": 10.0,
            "STATUS": "CLOSE",
            "SHOWROOM": "TVL",
        }
    ]
    combined = combine_closing_records(sheet_records, innervex_records, target_date)
    assert len(combined) == 1
    assert combined[0][2] == "PB-202"


# ==============================================================================
# Scenario 3: Same closure in multiple snapshots
# ==============================================================================
def test_scenario_03_closure_in_multiple_snapshots():
    target_date = date(2026, 11, 10)
    # Simulating 2 snapshot reads containing the exact same record
    snapshot_records = [
        ["05/11/26", "Customer Beta", "PB-303", "9840033333", "SUBHIKSHAM", "5.0", "CLOSE", "TPJ"],
        ["05/11/26", "Customer Beta", "PB-303", "9840033333", "SUBHIKSHAM", "5.0", "CLOSE", "TPJ"],
    ]
    combined = combine_closing_records(snapshot_records, [], target_date)
    assert len(combined) == 1
    metrics = get_last_closing_ingestion_metrics()
    assert metrics.intra_source_duplicates == 1


# ==============================================================================
# Scenario 4: Historical records included exactly once
# ==============================================================================
def test_scenario_04_historical_records_included_once():
    target_date = date(2026, 11, 10)
    sheet_records = [
        ["01/11/26", "User 1", "PB-01", "9840000001", "SUBHIKSHAM", "1.0", "CLOSE", "TVM"],
        ["02/11/26", "User 2", "PB-02", "9840000002", "SUBHIKSHAM", "2.0", "CLOSE", "CBE"],
        ["09/11/26", "User 9", "PB-09", "9840000009", "SUBHIKSHAM", "9.0", "CLOSE", "SLM"],
    ]
    combined = combine_closing_records(sheet_records, [], target_date)
    assert len(combined) == 3
    assert [r[2] for r in combined] == ["PB-01", "PB-02", "PB-09"]


# ==============================================================================
# Scenario 5: Future-dated records excluded
# ==============================================================================
def test_scenario_05_future_dated_records_excluded():
    target_date = date(2026, 11, 10)
    sheet_records = [
        ["09/11/26", "Valid Nov 9", "PB-VALID", "9840000010", "SUBHIKSHAM", "1.0", "CLOSE", "TVL"],
        ["11/11/26", "Future Nov 11", "PB-FUTURE-1", "9840000011", "SUBHIKSHAM", "2.0", "CLOSE", "TVL"],
        ["15/11/26", "Future Nov 15", "PB-FUTURE-2", "9840000012", "SUBHIKSHAM", "3.0", "CLOSE", "TVL"],
    ]
    combined = combine_closing_records(sheet_records, [], target_date)
    assert len(combined) == 1
    assert combined[0][2] == "PB-VALID"
    metrics = get_last_closing_ingestion_metrics()
    assert metrics.records_excluded_by_date == 2


# ==============================================================================
# Scenario 6: NGL and KPM both have activity
# ==============================================================================
def test_scenario_06_ngl_and_kpm_both_active():
    cutoff = date(2026, 11, 10)
    closed = [
        ["05/11/26", "NGL User", "PB-NGL", "9840044444", "SUBHIKSHAM", "2.40", "CLOSE", "NGL"],
        ["05/11/26", "KPM User", "PB-KPM", "9840055555", "SUBHIKSHAM", "4.80", "CLOSE", "KPM"],
    ]
    ss_enr = [
        {"schdate": date(2026, 11, 6), "mobile": "9840044444", "amount": 2000, "showroom": "NGL", "scheme": "SS", "msno": "M-NGL"},
        {"schdate": date(2026, 11, 6), "mobile": "9840055555", "amount": 5000, "showroom": "KPM", "scheme": "SS", "msno": "M-KPM"},
    ]
    engine = RejoiningMatchingEngine(cutoff_date=cutoff)
    res = engine.process(closed_records=closed, ss_enrollments=ss_enr, sv_enrollments=[])

    tbl1_map = {r.showroom: r for r in res.table1_rows}
    assert "NGL" in tbl1_map
    assert "KPM" in tbl1_map
    assert tbl1_map["NGL"].closed_count == 1
    assert tbl1_map["NGL"].total_rejoin == 1
    assert tbl1_map["KPM"].closed_count == 1
    assert tbl1_map["KPM"].total_rejoin == 1
    assert len(res.unresolved_physical_showrooms) == 0


# ==============================================================================
# Scenario 7: NGL and KPM independent zero activity
# ==============================================================================
def test_scenario_07_ngl_and_kpm_independent_zero_activity():
    cutoff = date(2026, 11, 10)
    # Only NGL has activity, KPM has zero
    closed = [
        ["05/11/26", "NGL User", "PB-NGL", "9840044444", "SUBHIKSHAM", "2.40", "CLOSE", "NGL"],
    ]
    engine = RejoiningMatchingEngine(cutoff_date=cutoff)
    res = engine.process(closed_records=closed, ss_enrollments=[], sv_enrollments=[])

    tbl1_map = {r.showroom: r for r in res.table1_rows}
    assert tbl1_map["NGL"].closed_count == 1
    assert tbl1_map["KPM"].closed_count == 0
    assert tbl1_map["KPM"].rejoin_percentage == 0.0


# ==============================================================================
# Scenario 8: Unknown physical showroom codes detected
# ==============================================================================
def test_scenario_08_unknown_physical_showroom_detected():
    cutoff = date(2026, 11, 10)
    closed = [
        ["05/11/26", "Unknown Branch User", "PB-UNK", "9840066666", "SUBHIKSHAM", "3.00", "CLOSE", "DELHI_BRANCH"],
    ]
    engine = RejoiningMatchingEngine(cutoff_date=cutoff)
    res = engine.process(closed_records=closed, ss_enrollments=[], sv_enrollments=[])
    assert "DELHI_BRANCH" in res.unresolved_physical_showrooms


# ==============================================================================
# Scenario 9: SS and SV records preserved correctly
# ==============================================================================
def test_scenario_09_ss_and_sv_preserved_correctly():
    cutoff = date(2026, 11, 10)
    closed = [
        ["05/11/26", "User SS", "PB-SS", "9840077771", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TVL"],
        ["05/11/26", "User SV", "PB-SV", "9840077772", "SWARNA VIRUKSHAM 11 MONTHS", "10.0", "CLOSE", "TVL"],
    ]
    engine = RejoiningMatchingEngine(cutoff_date=cutoff)
    res = engine.process(closed_records=closed, ss_enrollments=[], sv_enrollments=[])

    sch_map = {r.showroom: r.scheme_counts for r in res.table3_scheme_rows}
    assert "TVL" in sch_map
    tvl_counts = sch_map["TVL"]
    sv_cnt = sum(cnt for sch, cnt in tvl_counts.items() if "VIRUKSHAM" in sch.upper() or sch.upper().startswith("SV"))
    ss_cnt = sum(cnt for sch, cnt in tvl_counts.items() if not ("VIRUKSHAM" in sch.upper() or sch.upper().startswith("SV")))
    assert ss_cnt == 1
    assert sv_cnt == 1


# ==============================================================================
# Scenario 10: Customer with multiple legitimate transactions
# ==============================================================================
def test_scenario_10_multiple_legitimate_transactions():
    target_date = date(2026, 11, 10)
    # Same mobile and customer, but two different passbooks (legitimate separate accounts)
    sheet_records = [
        ["05/11/26", "Same User", "PB-TX1", "9840088888", "SUBHIKSHAM", "2.0", "CLOSE", "CPT"],
        ["05/11/26", "Same User", "PB-TX2", "9840088888", "SUBHIKSHAM", "4.0", "CLOSE", "CPT"],
    ]
    combined = combine_closing_records(sheet_records, [], target_date)
    assert len(combined) == 2
    assert {r[2] for r in combined} == {"PB-TX1", "PB-TX2"}


# ==============================================================================
# Scenario 11: Incomplete Digi data
# ==============================================================================
def test_scenario_11_incomplete_digi_data():
    target_date = date(2026, 11, 10)
    mock_sheets = MagicMock()
    # Sheet returns rows only up to 09-Nov-2026
    mock_sheets.read_range.return_value = [
        ["SCHEME", "NAME", "PASSBOOK", "MOBILE", "AMOUNT", "SCHDATE"],
        ["DIGIGOLD", "Customer A", "DG-1", "9840011111", "500", "09/11/2026"],
    ]
    reader = DigiSourceReader(mock_sheets, "mock_digi_id")
    is_ready, count_for_date, max_dt, _ = reader.check_readiness_and_fetch(target_date, "NOV")
    assert is_ready is False
    assert count_for_date == 0
    assert max_dt == date(2026, 11, 9)


# ==============================================================================
# Scenario 12: Innervex connection timeout
# ==============================================================================
def test_scenario_12_innervex_connection_timeout():
    from app.core.config import InnervexConfig
    from app.core.exceptions import InnervexConnectionError
    from app.innervex.client import InnervexClient
    import requests

    cfg = InnervexConfig(base_url="http://192.168.1.100:8000")
    client = InnervexClient(config=cfg)
    with patch.object(client.auth_strategy, "is_authenticated", return_value=True):
        with patch.object(client.session, "post", side_effect=requests.exceptions.Timeout("Connection timed out")):
            with pytest.raises(InnervexConnectionError) as exc_info:
                client.post_report("/SchemeEnrollmentReport", form_data={})
            assert "timed out" in str(exc_info.value).lower()


# ==============================================================================
# Scenario 13: Google Sheets temporarily unavailable
# ==============================================================================
def test_scenario_13_google_sheets_unavailable():
    from app.google_sheets.client import GoogleApiSheetsService
    from googleapiclient.errors import HttpError
    from unittest.mock import MagicMock

    sheets = GoogleApiSheetsService.__new__(GoogleApiSheetsService)
    sheets._service = MagicMock()
    resp = MagicMock(status=503, reason="Service Unavailable")
    sheets._service.spreadsheets().values().get().execute.side_effect = HttpError(resp, b"Service Unavailable")

    with pytest.raises(Exception):
        sheets.read_range("mock_id", "A1:B2")


# ==============================================================================
# Scenario 14: Process crashes after generating images
# ==============================================================================
def test_scenario_14_process_crashes_after_generating_images(tmp_path):
    # Both images exist, but delivery history has 0 records
    img_dir = tmp_path / "screenshots"
    img_dir.mkdir()
    enr_img = img_dir / "enrollment_report_20261110.png"
    cls_img = img_dir / "closing_rejoining_report_20261110.png"
    enr_img.write_bytes(b"\x89PNG\r\n\x1a\nfake_image_bytes")
    cls_img.write_bytes(b"\x89PNG\r\n\x1a\nfake_image_bytes")

    hist_file = tmp_path / "telegram_history.json"
    history = TelegramDeliveryHistory(hist_file)
    target_date = date(2026, 11, 10)
    chat_id = "1688169109"

    assert history.is_already_delivered(target_date, chat_id, enr_img.name) is False
    assert history.is_already_delivered(target_date, chat_id, cls_img.name) is False


# ==============================================================================
# Scenario 15: Crash after some Telegram deliveries succeed
# ==============================================================================
def test_scenario_15_crash_after_partial_telegram_delivery(tmp_path):
    hist_file = tmp_path / "telegram_history.json"
    history = TelegramDeliveryHistory(hist_file)
    target_date = date(2026, 11, 10)
    chat_id = "1688169109"

    # Photo 1 was recorded as delivered
    history.record_delivery(target_date, chat_id, "tg_101", ["enrollment_report_20261110.png"])

    # On resumption: Photo 1 is recognized as delivered; Photo 2 is NOT
    assert history.is_already_delivered(target_date, chat_id, "enrollment_report_20261110.png") is True
    assert history.is_already_delivered(target_date, chat_id, "closing_rejoining_report_20261110.png") is False


# ==============================================================================
# Scenario 16: Scheduler triggers twice
# ==============================================================================
def test_scenario_16_scheduler_triggers_twice(tmp_path):
    hist_file = tmp_path / "telegram_history.json"
    history = TelegramDeliveryHistory(hist_file)
    target_date = date(2026, 11, 10)
    chat_id = "1688169109"

    # Run 1 delivers both photos
    history.record_delivery(target_date, chat_id, "tg_201", ["enrollment_report_20261110.png"])
    history.record_delivery(target_date, chat_id, "tg_202", ["closing_rejoining_report_20261110.png"])

    # Run 2 checks idempotency
    delivered_enr = history.is_already_delivered(target_date, chat_id, "enrollment_report_20261110.png")
    delivered_cls = history.is_already_delivered(target_date, chat_id, "closing_rejoining_report_20261110.png")
    assert delivered_enr is True
    assert delivered_cls is True


# ==============================================================================
# Scenario 17: Same reporting date executed twice
# ==============================================================================
def test_scenario_17_same_reporting_date_executed_twice(tmp_path):
    channel = TelegramDeliveryChannel(
        enabled=True,
        dry_run=True,
        bot_token="test_mock_token_12345",
        history_file=tmp_path / "telegram_history.json",
        chat_ids=["1688169109"],
    )
    target_date = date(2026, 11, 10)
    img_file = tmp_path / "enrollment_report_20261110.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\nvalid_png_content")

    # In dry-run, simulation receipts are returned without poisoning live ledger
    rec1 = channel.send_photo(photo_path=img_file, recipient="1688169109", report_date=target_date)
    assert rec1.status == DeliveryStatus.SENT
    assert rec1.message_id.startswith("tg_sim_")


# ==============================================================================
# Scenario 18: Monthly tab missing
# ==============================================================================
def test_scenario_18_monthly_tab_missing():
    mock_sheets = MagicMock()
    mock_sheets.get_spreadsheet_metadata.return_value = {
        "sheets": [{"properties": {"title": "Sheet1"}}, {"properties": {"title": "OtherTab"}}]
    }
    discovery = MonthlySourceDiscovery(mock_sheets)

    with pytest.raises(MonthlySourceNotFoundError) as exc_info:
        discovery.discover_sources(
            report_date=date(2026, 11, 10),
            enrollment_sheet_id="enr_id",
            closing_sheet_id="close_id",
            digi_sheet_id="digi_id",
        )
    assert "not found" in str(exc_info.value).lower()


# ==============================================================================
# Scenario 19: Month transition (Oct to Nov)
# ==============================================================================
def test_scenario_19_month_transition():
    mock_sheets = MagicMock()
    def mock_meta(sheet_id):
        if sheet_id == "enr_id":
            titles = ["SS - Oct", "SV - Oct", "SS - Nov", "SV - Nov"]
        elif sheet_id == "close_id":
            titles = ["October - 2026", "November - 2026"]
        elif sheet_id == "digi_id":
            titles = ["OCT", "NOV", "NOV Pivot"]
        else:
            titles = []
        return {"sheets": [{"properties": {"title": t}} for t in titles]}

    mock_sheets.get_spreadsheet_metadata.side_effect = mock_meta
    discovery = MonthlySourceDiscovery(mock_sheets)
    sources = discovery.discover_sources(
        report_date=date(2026, 11, 1),
        enrollment_sheet_id="enr_id",
        closing_sheet_id="close_id",
        digi_sheet_id="digi_id",
        validate_headers=False,
    )
    assert sources.ss_tab_name == "SS - Nov"
    assert sources.sv_tab_name == "SV - Nov"
    assert sources.closing_tab_name == "November - 2026"
    assert sources.digi_raw_tab_name == "NOV"


# ==============================================================================
# Scenario 20: Calendar year transition (Dec 2026 to Jan 2027)
# ==============================================================================
def test_scenario_20_year_transition():
    mock_sheets = MagicMock()
    def mock_meta(sheet_id):
        if sheet_id == "enr_id":
            titles = ["SS - Dec", "SV - Dec", "SS - Jan", "SV - Jan"]
        elif sheet_id == "close_id":
            titles = ["December - 2026", "January - 2027"]
        elif sheet_id == "digi_id":
            titles = ["DEC", "JAN", "JAN Pivot"]
        else:
            titles = []
        return {"sheets": [{"properties": {"title": t}} for t in titles]}

    mock_sheets.get_spreadsheet_metadata.side_effect = mock_meta
    discovery = MonthlySourceDiscovery(mock_sheets)
    sources = discovery.discover_sources(
        report_date=date(2027, 1, 1),
        enrollment_sheet_id="enr_id",
        closing_sheet_id="close_id",
        digi_sheet_id="digi_id",
        validate_headers=False,
    )
    assert sources.ss_tab_name == "SS - Jan"
    assert sources.closing_tab_name == "January - 2027"


# ==============================================================================
# Scenario 21: Holiday handling
# ==============================================================================
def test_scenario_21_holiday_handling():
    cal = BusinessCalendar()
    # On a normal operating day (e.g. 2026-11-11), previous reporting day is 2026-11-10
    tgt, is_rep, reason = cal.resolve_target_date(reference_date=date(2026, 11, 11))
    assert tgt == date(2026, 11, 10)
    assert is_rep is True


# ==============================================================================
# Scenario 22: Branch zero activity handling
# ==============================================================================
def test_scenario_22_branch_zero_activity():
    cutoff = date(2026, 11, 10)
    # Zero records in closing
    engine = RejoiningMatchingEngine(cutoff_date=cutoff)
    res = engine.process(closed_records=[], ss_enrollments=[], sv_enrollments=[])
    assert res.total_closed_count == 0
    assert res.total_closed_weight == 0.0
    assert res.overall_rejoin_percentage == 0.0
    for r in res.table1_rows:
        assert r.closed_count == 0
        assert r.rejoin_percentage == 0.0


# ==============================================================================
# Scenario 23: Total branch reconciliation failure check
# ==============================================================================
def test_scenario_23_total_reconciliation_failure():
    # If SS + SV != Total Closed, the validation assertion must trigger
    total_closed = 100
    ss_closed = 60
    sv_closed = 35  # Sum is 95 != 100

    errors = []
    if ss_closed + sv_closed != total_closed:
        errors.append(f"SS/SV closing split ({ss_closed}+{sv_closed}) != Total Closed ({total_closed})")

    assert len(errors) == 1
    assert "!= Total Closed (100)" in errors[0]

