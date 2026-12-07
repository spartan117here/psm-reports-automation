"""Unit tests verifying December 2026 live sheet schema fixes, backups, and write safeguards."""

from datetime import date
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.core.config import load_config
from app.core.exceptions import AmbiguousTransactionIdentityError, GoogleSheetsError
from app.core.models import CleanedRecord
from app.google_sheets.backup import (
    SheetBackupManager,
    format_sheet_date,
    validate_sheet_headers,
)
from app.google_sheets.client import (
    DEFAULT_SCOPES,
    READ_WRITE_SCOPES,
    GoogleApiSheetsService,
    MockGoogleSheetsService,
)
from app.google_sheets.pipeline_sync import (
    resolve_sheet_writes_enabled,
    sync_closing_tab,
    sync_consolidate_digi_tab,
    sync_enrollment_scheme_tab,
)
from app.google_sheets.writer import SheetWriter
from app.processing.location import LocationResolver
from app.reporting.closing import (
    CleanedClosingRecord,
    ClosingReportCleaner,
    ClosingReportProcessor,
    ClosingSheetSync,
)
from app.reporting.digi import ConsolidateReportUpdater, DigiExtractionResult


def _seed_dec_consolidate_tab(mock_svc: MockGoogleSheetsService, sid: str, tab: str) -> None:
    """Seed exact live December 2026 Consolidate Report layout (11 branches in rows 22..32)."""
    rows = [[""] * 12 for _ in range(36)]
    rows[2][4] = "New Enrollment as on 04/12/2026"
    rows[3][4:11] = ["Branch ", "Target Value", "Subhiksham", "Viruksham", "Total", "GAP", "Achieved %"]
    rows[19][4:12] = ["Branch ", "Count Target", "Achieved Count", "", "", "", "SS + SV + DG + DS", "AVG"]
    rows[20][4:10] = ["", "SS + SV + DG + DS", "Subhiksham", "Viruksham", "DigiGold", "DigiSilver"]

    dec_branches = [
        ("TVL", 3000, 85, 13, 98, 28),
        ("CPT", 6000, 62, 20, 209, 46),
        ("TVM", 4000, 31, 2, 286, 5),
        ("TPJ", 5000, 50, 20, 204, 42),
        ("CBE", 7000, 45, 13, 365, 181),
        ("SLM", 3000, 19, 14, 151, 25),
        ("PNM", 2000, 22, 5, 29, 6),
        ("PADI", 6000, 62, 12, 79, 13),
        ("KANCHI", "", 29, 6, 125, 24),
        ("NGL", "", 29, 0, 103, 8),
        ("E COMM", "", 63, 11, 906, 178),
    ]
    for offset, (br, tgt, ss, sv, dg, ds) in enumerate(dec_branches):
        r_idx = 21 + offset  # Sheet rows 22..32
        rows[r_idx][4:12] = [br, tgt, ss, sv, dg, ds, ss + sv + dg + ds, round((ss + sv + dg + ds) / 4)]
    rows[32][4:12] = ["Total", 36000, 497, 116, 2555, 556, 3724, 931]
    mock_svc.sheets[f"{sid}:{tab}!A1:N40"] = rows
    mock_svc.sheets[f"{sid}:{tab}!E18:L38"] = [r[4:12] for r in rows[17:36]]


def test_read_write_scopes_exclude_disabled_drive_scope():
    assert READ_WRITE_SCOPES == ["https://www.googleapis.com/auth/spreadsheets"]
    assert "drive.readonly" in DEFAULT_SCOPES[1]


def test_resolve_sheet_writes_enabled_gate(monkeypatch):
    monkeypatch.setenv("STRICT_READ_ONLY", "true")
    monkeypatch.setenv("LIVE_SHEET_WRITES_ENABLED", "true")
    enabled, reason = resolve_sheet_writes_enabled()
    assert enabled is False
    assert "STRICT_READ_ONLY" in reason

    monkeypatch.setenv("STRICT_READ_ONLY", "false")
    monkeypatch.setenv("LIVE_SHEET_WRITES_ENABLED", "false")
    enabled, reason = resolve_sheet_writes_enabled()
    assert enabled is False
    assert "LIVE_SHEET_WRITES_ENABLED=false" in reason

    monkeypatch.setenv("LIVE_SHEET_WRITES_ENABLED", "true")
    enabled, _ = resolve_sheet_writes_enabled()
    assert enabled is True


def test_format_sheet_date_preserves_en_us_day_month_parity():
    assert format_sheet_date("2026-12-06") == "06/12/2026"
    assert format_sheet_date("2026-12-15") == "15/12/2026"
    assert format_sheet_date(date(2026, 12, 4)) == "04/12/2026"


def test_sheet_writer_append_rows_idempotently_has_os_import(monkeypatch):
    monkeypatch.setenv("STRICT_READ_ONLY", "false")
    mock_svc = MockGoogleSheetsService()
    mock_svc.read_only = False
    writer = SheetWriter(mock_svc)
    res = writer.append_rows_idempotently("SID", "SS - Dec", [["CPT", "C1", "G1", "MS1"]], key_column_index=3)
    assert res.appended_count == 1


def test_sheet_writer_13_col_dec_skips_absent_n2_formula_requirement(tmp_path, monkeypatch):
    monkeypatch.setenv("STRICT_READ_ONLY", "false")
    mock_svc = MockGoogleSheetsService()
    sid = "ENR_SID"
    tab = "SS - Dec"
    mock_svc.metadata = {
        "properties": {"title": "New Enrollment"},
        "sheets": [{"properties": {"title": tab, "sheetId": 1}}],
    }
    ss_rows = [
        ["COSTNAME", "CLIENTID", "GROUPCODE", "MSNO", "NAME", "SCHDATE", "LOCATION 2", "LOCATION", "RECAMOUNT", "MOBILENO", "SCHEME", "COMMNAME", "COMMCODE"],
        ["TVL", "C0", "SSP1", "MSNO-OLD", "OLD USER", "04/12/26", "TIRUNELVELI", "TIRUNELVELI", 1000.0, "9876543210", "NEW SWARNA SUBHIKSHAM", "EMP", "55"],
    ]
    mock_svc.sheets[f"{sid}:{tab}!A1:M"] = ss_rows
    mock_svc.sheets[f"{sid}:{tab}!D:D"] = [["MSNO"], ["MSNO-OLD"]]
    mock_svc.formulas[f"{sid}:{tab}!H2:H2"] = [["=ARRAYFORMULA(IF(A2:A=\"\",\"\",...))"]]
    # Explicitly ensure N2:N2 is empty (13-col live Dec layout)
    mock_svc.formulas[f"{sid}:{tab}!N2:N2"] = [[]]

    orig_update = mock_svc.update_range

    def realistic_ss_update(s_id, rng, vals):
        res = orig_update(s_id, rng, vals)
        if rng == f"{tab}!I3:M3":
            ag = mock_svc.sheets[f"{sid}:{tab}!A3:G3"][0]
            im = vals[0]
            full_row = ag + ["TIRUNELVELI"] + im
            mock_svc.sheets[f"{sid}:{tab}!A3:M3"] = [full_row]
            mock_svc.sheets[f"{sid}:{tab}!A1:M"].append(full_row)
            mock_svc.sheets[f"{sid}:{tab}!D:D"].append([full_row[3]])
        return res

    mock_svc.update_range = realistic_ss_update

    cfg = load_config()
    resolver = LocationResolver(cfg.mappings, allow_digital_fallback=True)
    backup_mgr = SheetBackupManager(tmp_path / "backups")

    fresh = [
        {
            "COSTNAME": "TVL",
            "CLIENTID": "TVL27SSP1/5000",
            "GROUPCODE": "SSP1",
            "MSNO": "TVL27SCT/40001",
            "NAME": "NEW USER",
            "SCHDATE": "2026-12-06",
            "RECAMOUNT": "5000",
            "MOBILENO": "9998887776",
            "SCHEME": "NEW SWARNA SUBHIKSHAM",
            "COMMNAME": "AGENT",
            "COMMCODE": "55",
        },
        # Exact intra-day duplicate must be collapsed safely
        {
            "COSTNAME": "TVL",
            "CLIENTID": "TVL27SSP1/5000",
            "GROUPCODE": "SSP1",
            "MSNO": "TVL27SCT/40001",
            "NAME": "NEW USER",
            "SCHDATE": "2026-12-06",
            "RECAMOUNT": "5000",
            "MOBILENO": "9998887776",
            "SCHEME": "NEW SWARNA SUBHIKSHAM",
            "COMMNAME": "AGENT",
            "COMMCODE": "55",
        },
    ]

    outcome = sync_enrollment_scheme_tab(
        sheets_service=mock_svc,
        spreadsheet_id=sid,
        tab_name=tab,
        scheme_code="SS",
        report_date=date(2026, 12, 6),
        fresh_items=fresh,
        config_bundle=cfg,
        loc_resolver=resolver,
        backup_manager=backup_mgr,
        dry_run=False,
    )
    assert outcome.status == "WRITTEN"
    assert outcome.written_count == 1
    assert outcome.backup_path is not None and Path(outcome.backup_path).is_file()
    written_ag = mock_svc.sheets[f"{sid}:{tab}!A3:G3"]
    assert written_ag[0][3] == "TVL27SCT/40001"
    assert written_ag[0][5] == "06/12/2026"
    assert written_ag[0][6] == "TIRUNELVELI"
    # Verify idempotent re-run detects MSNO in A1:M / D:D and writes 0 rows
    outcome2 = sync_enrollment_scheme_tab(
        sheets_service=mock_svc,
        spreadsheet_id=sid,
        tab_name=tab,
        scheme_code="SS",
        report_date=date(2026, 12, 6),
        fresh_items=fresh,
        config_bundle=cfg,
        loc_resolver=resolver,
        backup_manager=backup_mgr,
        dry_run=False,
    )
    assert outcome2.status == "ALREADY_UP_TO_DATE"
    assert outcome2.written_count == 0


def test_consolidate_updater_dec_11_branch_layout_preserves_headers(tmp_path, monkeypatch):
    monkeypatch.setenv("STRICT_READ_ONLY", "false")
    mock_svc = MockGoogleSheetsService()
    sid = "ENR_SID"
    tab = "Consolidate Report - Dec"
    _seed_dec_consolidate_tab(mock_svc, sid, tab)

    # Seed E18:L38 mock read_range cleanly with Table 2 headers in rows 20..21 and branches in 22..32
    written_ranges = []
    orig_update = mock_svc.update_range

    def spy_update(s_id, rng, vals):
        written_ranges.append(rng)
        return orig_update(s_id, rng, vals)

    mock_svc.update_range = spy_update

    dg_raw = {"TVL": 195, "CPT": 362, "TVM": 395, "TPJ": 433, "CBE": 649, "SLM": 371, "PNM": 48, "PADI": 183, "KANCHI": 239, "NGL": 212, "ONLINE": 1259}
    ds_raw = {"TVL": 58, "CPT": 88, "TVM": 8, "TPJ": 89, "CBE": 340, "SLM": 82, "PNM": 14, "PADI": 43, "KANCHI": 35, "NGL": 21, "ONLINE": 255}

    outcome = sync_consolidate_digi_tab(
        sheets_service=mock_svc,
        spreadsheet_id=sid,
        tab_name=tab,
        report_date=date(2026, 12, 6),
        gold_counts_raw=dg_raw,
        silver_counts_raw=ds_raw,
        backup_manager=SheetBackupManager(tmp_path / "backups"),
        dry_run=False,
    )
    assert outcome.status == "WRITTEN"
    assert outcome.backup_path and Path(outcome.backup_path).is_file()
    assert sorted(written_ranges) == sorted([
        f"{tab}!I22:J32",
        f"{tab}!L22:L33",
        f"{tab}!E3",
    ])
    # NGL is row 31 (index 9 in I22:J32) and E COMM is row 32 (index 10)
    assert mock_svc.sheets[f"{sid}:{tab}!I22:J32"][9] == [212, 21]
    assert mock_svc.sheets[f"{sid}:{tab}!I22:J32"][10] == [1259, 255]
    assert mock_svc.sheets[f"{sid}:{tab}!L22:L33"][0] == ["=K22/6"]
    assert mock_svc.sheets[f"{sid}:{tab}!L22:L33"][11] == ["=K33/6"]
    assert mock_svc.sheets[f"{sid}:{tab}!E3"][0][0] == "New Enrollment as on 06/12/2026"


def test_consolidate_updater_non_mock_fails_closed_on_missing_headers(monkeypatch):
    monkeypatch.setenv("STRICT_READ_ONLY", "false")
    fake_live = MagicMock()
    fake_live.read_only = False
    fake_live.read_range.return_value = [["Wrong", "Headers"]]
    updater = ConsolidateReportUpdater(fake_live, spreadsheet_id="LIVE_SID")
    extraction = DigiExtractionResult(
        report_date=date(2026, 12, 6),
        gold_values={"NELLAI": 1},
        silver_values={"NELLAI": 1},
    )
    with pytest.raises(GoogleSheetsError, match="Pre-write layout check failed"):
        updater.update_consolidate_report(extraction, tab_name="Consolidate Report - Dec", dry_run=False)
    fake_live.clear_range.assert_not_called()
    fake_live.update_range.assert_not_called()


def test_closing_10_col_dec_schema_writes_passbook_calls_capacity_and_extends_ij(tmp_path, monkeypatch):
    monkeypatch.setenv("STRICT_READ_ONLY", "false")
    mock_svc = MockGoogleSheetsService()
    sid = "CLOSE_SID"
    tab = "December - 2026"
    mock_svc.sheets[f"{sid}:{tab}!A1:J2"] = [
        ["DOCDATE", "NAME", "PASSBOOK", "MOBILE", "SCHEMENAME", "WEIGHT", "STATUS", "SHOWROOM", "REJOINING SS", "REJOINING SV"],
        ["04/12/26", "OLD", "PB-001", "9840000001", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "CPT", "", ""],
    ]
    mock_svc.formulas[f"{sid}:{tab}!I2:J2"] = [[
        '=IFNA(VLOOKUP(D2,IMPORTRANGE("https://docs.google.com/spreadsheets/d/1MijDDFq5g0j4yR4buI_q04yGLst-cK8HlQgW_X06zCc","\'SS - Dec\'!J:K"),2,0))',
        '=IFNA(VLOOKUP(D2,IMPORTRANGE("https://docs.google.com/spreadsheets/d/1MijDDFq5g0j4yR4buI_q04yGLst-cK8HlQgW_X06zCc","\'SV - Dec\'!J:K"),2,0))',
    ]]
    cap_calls = []
    mock_svc.ensure_grid_capacity = lambda s_id, t_name, req_rows: cap_calls.append((t_name, req_rows))

    raw_close = [{
        "DOCDATE": "2026-12-06",
        "NAME": "TEST MEMBER",
        "PASSBOOK": "CPT26PB/999",
        "MOBILE": "9876500001",
        "SCHEMENAME": "NEW SWARNA SUBHIKSHAM",
        "WEIGHT": "12.5",
        "STATUS": "CLOSE",
        "SHOWROOM": "CPT",
    }]

    outcome = sync_closing_tab(
        sheets_service=mock_svc,
        spreadsheet_id=sid,
        tab_name=tab,
        report_date=date(2026, 12, 6),
        date_batches=[(date(2026, 12, 6), raw_close)],
        backup_manager=SheetBackupManager(tmp_path / "backups"),
        dry_run=False,
    )
    assert outcome.status == "WRITTEN"
    assert outcome.written_count == 1
    assert outcome.backup_path and Path(outcome.backup_path).is_file()
    assert cap_calls == [(tab, 3)]
    assert mock_svc.sheets[f"{sid}:{tab}!A3:H3"] == [[
        "06/12/2026", "TEST MEMBER", "CPT26PB/999", "9876500001", "NEW SWARNA SUBHIKSHAM", 12.5, "CLOSE", "CPT"
    ]]
    assert mock_svc.sheets[f"{sid}:{tab}!I3:J3"] == [[
        '=IFNA(VLOOKUP(D3,IMPORTRANGE("https://docs.google.com/spreadsheets/d/1MijDDFq5g0j4yR4buI_q04yGLst-cK8HlQgW_X06zCc","\'SS - Dec\'!J:K"),2,0))',
        '=IFNA(VLOOKUP(D3,IMPORTRANGE("https://docs.google.com/spreadsheets/d/1MijDDFq5g0j4yR4buI_q04yGLst-cK8HlQgW_X06zCc","\'SV - Dec\'!J:K"),2,0))',
    ]]

    # Mirror appended A3 date into A1:A & A1:J as real Google Sheets API would
    mock_svc.sheets[f"{sid}:{tab}!A1:A"] = [["DOCDATE"], ["04/12/26"], ["06/12/2026"]]
    # Idempotent re-run detects 06/12/2026 in A3 and skips write
    outcome2 = sync_closing_tab(
        sheets_service=mock_svc,
        spreadsheet_id=sid,
        tab_name=tab,
        report_date=date(2026, 12, 6),
        date_batches=[(date(2026, 12, 6), raw_close)],
        backup_manager=SheetBackupManager(tmp_path / "backups"),
        dry_run=False,
    )
    assert outcome2.status == "ALREADY_UP_TO_DATE"
    assert outcome2.written_count == 0


def test_validate_sheet_headers_fails_closed_on_mismatch():
    mock_svc = MockGoogleSheetsService()
    mock_svc.sheets["SID:BadTab!A1:Z1"] = [["DOCDATE", "WRONG_COL"]]
    with pytest.raises(GoogleSheetsError, match="Pre-write header validation failed"):
        validate_sheet_headers(mock_svc, "SID", "BadTab", {0: "DOCDATE", 1: "NAME"})


def _patch_independent_pipeline_common(target_date: date):
    from unittest.mock import patch
    from app.delivery.base import DeliveryStatus
    from app.reporting.digi import DigiReadinessResult
    return None


def test_independent_pipeline_runs_all_sheet_syncs_when_enabled(monkeypatch, tmp_path):
    from unittest.mock import patch
    from app.delivery.base import DeliveryStatus
    from app.google_sheets.pipeline_sync import SheetSyncOutcome
    from app.processing.rejoining import DateVerificationStatus
    from app.reporting.digi import DigiReadinessResult
    from scripts.run_independent_daily_pipeline import run_pipeline

    monkeypatch.setenv("STRICT_READ_ONLY", "false")
    monkeypatch.setenv("LIVE_SHEET_WRITES_ENABLED", "true")

    with patch("scripts.run_independent_daily_pipeline.PipelineLock") as mock_lock_cls, \
         patch("scripts.run_independent_daily_pipeline.SnapshotManager") as mock_snap_cls, \
         patch("scripts.run_independent_daily_pipeline.download_innervex_data") as mock_dl, \
         patch("scripts.run_independent_daily_pipeline.recover_missing_closing_dates", side_effect=lambda missing_dates, **kw: ([], {d: DateVerificationStatus(date=d, status="VERIFIED_ZERO_RECORDS", record_count=0, source="MOCK") for d in missing_dates})), \
         patch("scripts.run_independent_daily_pipeline._prepare_enrollment_scheme_catchup", side_effect=lambda workflow, scheme_code, target_date, day_items, **kw: {
             "workflow": workflow,
             "scheme": scheme_code,
             "all_needed": [],
             "missing_from_sheet": [],
             "cross_month_prior": [],
             "statuses_all": {target_date: DateVerificationStatus(date=target_date, status="FETCHED_WITH_RECORDS", record_count=len(day_items), source="MOCK")},
             "records_by_date": {target_date: day_items},
             "ingest_recovery_dates": set(),
             "recovered_items": [],
             "same_month_sync_batches": [(target_date, day_items)],
             "cross_month_sync_batches": [],
             "coverage_errors": [],
             "sheet_dates": set(),
         }), \
         patch("scripts.run_independent_daily_pipeline.GoogleApiSheetsService") as mock_sheets_cls, \
         patch("scripts.run_independent_daily_pipeline.MonthlySourceDiscovery") as mock_disc_cls, \
         patch("scripts.run_independent_daily_pipeline.DigiSourceReader") as mock_digi_cls, \
         patch("scripts.run_independent_daily_pipeline.sync_enrollment_scheme_tab") as mock_sync_enr, \
         patch("scripts.run_independent_daily_pipeline.sync_closing_tab") as mock_sync_cls, \
         patch("scripts.run_independent_daily_pipeline.sync_consolidate_digi_tab") as mock_sync_cons, \
         patch("scripts.run_independent_daily_pipeline.render_closing_report_image") as mock_render_close, \
         patch("scripts.run_independent_daily_pipeline.render_enrollment_report_image") as mock_render_enr, \
         patch("scripts.run_independent_daily_pipeline.TelegramDeliveryChannel") as mock_tg_cls:

        mock_lock = MagicMock()
        mock_lock.acquire.return_value = True
        mock_lock_cls.return_value = mock_lock

        mock_dl.return_value = (
            [{"SCHDATE": "2026-12-06", "MSNO": "SS1", "NAME": "A", "MOBILENO": "9876543210", "RECAMOUNT": 1000, "COSTNAME": "TVL", "COMMCODE": "55"}],
            [{"SCHDATE": "2026-12-06", "MSNO": "SV1", "NAME": "B", "MOBILENO": "9876543211", "RECAMOUNT": 5000, "COSTNAME": "CPT", "COMMCODE": "316"}],
            [{"DOCDATE": "2026-12-06", "PASSBOOK": "PB1", "NAME": "C", "SHOWROOM": "TVL", "SCHEMENAME": "SS", "WEIGHT": "10.0", "STATUS": "CLOSE", "MOBILE": "9876543212"}],
            True,
        )

        mock_sheets = MagicMock()
        mock_sheets.read_range.side_effect = [
            [],
            [],
            [["05/12/2026", "H1", "PB0", "9800000001", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TVL"]],
        ]
        mock_sheets_cls.return_value = mock_sheets

        mock_snap = MagicMock()
        mock_snap.get_or_create_snapshot.return_value = MagicMock(
            snapshot_id="snap_test", sha256="abc", records=[["05/12/2026", "H1", "PB0", "9800000001", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TVL"]]
        )
        mock_snap_cls.return_value = mock_snap

        mock_disc = MagicMock()
        mock_disc.get_workbook_tab_names.return_value = ["SS - Dec", "SV - Dec", "Consolidate Report - Dec", "December - 2026", "DEC", "DEC Pivot"]
        mock_disc._find_enrollment_tab.side_effect = lambda tabs, pref, m, y: f"{pref} - Dec"
        mock_disc._find_consolidation_tab.return_value = "Consolidate Report - Dec"
        mock_disc._find_closing_tab.return_value = "December - 2026"
        mock_disc._find_digi_raw_tab.return_value = "DEC"
        mock_disc._find_digi_pivot_tab.return_value = "DEC Pivot"
        mock_disc_cls.return_value = mock_disc

        mock_digi = MagicMock()
        mock_digi.check_readiness_and_fetch.return_value = DigiReadinessResult(
            is_ready=True,
            count_for_report_date=10,
            max_schdate=date(2026, 12, 6),
            raw_data_rows=[["dummy"]],
            is_gold_ready=True,
            is_silver_ready=True,
            gold_count=5,
            silver_count=5,
            max_gold_date=date(2026, 12, 6),
            max_silver_date=date(2026, 12, 6),
            status_reason="Ready",
        )
        mock_digi.extract_raw_counts.return_value = ({"ONLINE": 5}, {"ONLINE": 5})
        mock_digi_cls.return_value = mock_digi

        mock_sync_enr.side_effect = [
            SheetSyncOutcome(tab_name="SS - Dec", status="WRITTEN", written_count=1),
            SheetSyncOutcome(tab_name="SV - Dec", status="WRITTEN", written_count=1),
        ]
        mock_sync_cls.return_value = SheetSyncOutcome(tab_name="December - 2026", status="WRITTEN", written_count=1)
        mock_sync_cons.return_value = SheetSyncOutcome(tab_name="Consolidate Report - Dec", status="WRITTEN", written_count=3)

        mock_tg = MagicMock()
        mock_tg.configured_chat_ids = ["1688169109"]
        mock_hist = MagicMock()
        mock_hist.is_already_delivered.return_value = False
        mock_tg._history = mock_hist
        mock_tg.send_photo.return_value = MagicMock(status=DeliveryStatus.SENT, message_id="tg_1", error_message=None)
        mock_tg_cls.return_value = mock_tg

        rc = run_pipeline(
            target_date=date(2026, 12, 6),
            dry_run=False,
            skip_time_check=True,
            single_attempt=True,
            state_path=tmp_path / "catchup_state.json",
            cache_dir=tmp_path / "raw",
        )
        assert rc == 0
        mock_sheets_cls.assert_called_once()
        assert mock_sheets_cls.call_args.kwargs["read_only"] is False
        assert mock_sync_enr.call_count == 2
        assert mock_sync_cls.call_count == 1
        assert mock_sync_cons.call_count == 1
        assert mock_render_close.called
        assert mock_render_enr.called


def test_independent_pipeline_ss_sv_sync_failure_blocks_enrollment_keeps_closing(monkeypatch, tmp_path):
    from unittest.mock import patch
    from app.delivery.base import DeliveryStatus
    from app.google_sheets.pipeline_sync import SheetSyncOutcome
    from app.processing.rejoining import DateVerificationStatus
    from app.reporting.digi import DigiReadinessResult
    from scripts.run_independent_daily_pipeline import run_pipeline

    monkeypatch.setenv("STRICT_READ_ONLY", "false")
    monkeypatch.setenv("LIVE_SHEET_WRITES_ENABLED", "true")

    with patch("scripts.run_independent_daily_pipeline.PipelineLock") as mock_lock_cls, \
         patch("scripts.run_independent_daily_pipeline.SnapshotManager") as mock_snap_cls, \
         patch("scripts.run_independent_daily_pipeline.download_innervex_data") as mock_dl, \
         patch("scripts.run_independent_daily_pipeline.recover_missing_closing_dates", side_effect=lambda missing_dates, **kw: ([], {d: DateVerificationStatus(date=d, status="VERIFIED_ZERO_RECORDS", record_count=0, source="MOCK") for d in missing_dates})), \
         patch("scripts.run_independent_daily_pipeline._prepare_enrollment_scheme_catchup", side_effect=lambda workflow, scheme_code, target_date, day_items, **kw: {
             "workflow": workflow,
             "scheme": scheme_code,
             "all_needed": [],
             "missing_from_sheet": [],
             "cross_month_prior": [],
             "statuses_all": {target_date: DateVerificationStatus(date=target_date, status="FETCHED_WITH_RECORDS", record_count=len(day_items), source="MOCK")},
             "records_by_date": {target_date: day_items},
             "ingest_recovery_dates": set(),
             "recovered_items": [],
             "same_month_sync_batches": [(target_date, day_items)],
             "cross_month_sync_batches": [],
             "coverage_errors": [],
             "sheet_dates": set(),
         }), \
         patch("scripts.run_independent_daily_pipeline.GoogleApiSheetsService") as mock_sheets_cls, \
         patch("scripts.run_independent_daily_pipeline.MonthlySourceDiscovery") as mock_disc_cls, \
         patch("scripts.run_independent_daily_pipeline.DigiSourceReader") as mock_digi_cls, \
         patch("scripts.run_independent_daily_pipeline.sync_enrollment_scheme_tab", side_effect=GoogleSheetsError("Conflict detected")), \
         patch("scripts.run_independent_daily_pipeline.sync_closing_tab") as mock_sync_cls, \
         patch("scripts.run_independent_daily_pipeline.sync_consolidate_digi_tab") as mock_sync_cons, \
         patch("scripts.run_independent_daily_pipeline.render_closing_report_image") as mock_render_close, \
         patch("scripts.run_independent_daily_pipeline.render_enrollment_report_image") as mock_render_enr, \
         patch("scripts.run_independent_daily_pipeline.TelegramDeliveryChannel") as mock_tg_cls:

        mock_lock = MagicMock()
        mock_lock.acquire.return_value = True
        mock_lock_cls.return_value = mock_lock

        mock_dl.return_value = (
            [{"SCHDATE": "2026-12-06", "MSNO": "SS1", "NAME": "A", "MOBILENO": "9876543210", "RECAMOUNT": 1000, "COSTNAME": "TVL", "COMMCODE": "55"}],
            [],
            [{"DOCDATE": "2026-12-06", "PASSBOOK": "PB1", "NAME": "C", "SHOWROOM": "TVL", "SCHEMENAME": "SS", "WEIGHT": "10.0", "STATUS": "CLOSE", "MOBILE": "9876543212"}],
            True,
        )

        mock_sheets = MagicMock()
        mock_sheets.read_range.side_effect = [
            [],
            [],
            [["05/12/2026", "H1", "PB0", "9800000001", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TVL"]],
        ]
        mock_sheets_cls.return_value = mock_sheets

        mock_snap = MagicMock()
        mock_snap.get_or_create_snapshot.return_value = MagicMock(
            snapshot_id="snap_test", sha256="abc", records=[["05/12/2026", "H1", "PB0", "9800000001", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TVL"]]
        )
        mock_snap_cls.return_value = mock_snap

        mock_disc = MagicMock()
        mock_disc.get_workbook_tab_names.return_value = ["SS - Dec", "SV - Dec", "Consolidate Report - Dec", "December - 2026", "DEC"]
        mock_disc._find_enrollment_tab.side_effect = lambda tabs, pref, m, y: f"{pref} - Dec"
        mock_disc._find_consolidation_tab.return_value = "Consolidate Report - Dec"
        mock_disc._find_closing_tab.return_value = "December - 2026"
        mock_disc._find_digi_raw_tab.return_value = "DEC"
        mock_disc._find_digi_pivot_tab.return_value = None
        mock_disc_cls.return_value = mock_disc

        mock_digi = MagicMock()
        mock_digi.check_readiness_and_fetch.return_value = DigiReadinessResult(
            is_ready=True,
            count_for_report_date=10,
            max_schdate=date(2026, 12, 6),
            raw_data_rows=[["dummy"]],
            is_gold_ready=True,
            is_silver_ready=True,
            gold_count=5,
            silver_count=5,
            max_gold_date=date(2026, 12, 6),
            max_silver_date=date(2026, 12, 6),
            status_reason="Ready",
        )
        mock_digi.extract_raw_counts.return_value = ({"ONLINE": 5}, {"ONLINE": 5})
        mock_digi_cls.return_value = mock_digi
        mock_sync_cls.return_value = SheetSyncOutcome(tab_name="December - 2026", status="WRITTEN", written_count=1)

        mock_tg = MagicMock()
        mock_tg.configured_chat_ids = ["1688169109"]
        mock_hist = MagicMock()
        mock_hist.is_already_delivered.return_value = False
        mock_tg._history = mock_hist
        mock_tg.send_photo.return_value = MagicMock(status=DeliveryStatus.SENT, message_id="tg_1", error_message=None)
        mock_tg_cls.return_value = mock_tg

        rc = run_pipeline(
            target_date=date(2026, 12, 6),
            dry_run=False,
            skip_time_check=True,
            single_attempt=True,
            state_path=tmp_path / "catchup_state.json",
            cache_dir=tmp_path / "raw",
        )
        assert rc == 2  # Closing delivered cleanly, Enrollment blocked fail-closed
        assert mock_render_close.called
        assert not mock_render_enr.called
        assert not mock_sync_cons.called
        assert mock_tg.send_message.called
