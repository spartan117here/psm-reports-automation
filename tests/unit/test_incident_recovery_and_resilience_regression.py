"""
Regression tests for Incident 1 (unmapped employee codes / digital fallback)
and Incident 2 (Innervex connection failure retry and resilience).
"""

from datetime import date
from unittest.mock import MagicMock, patch
import pytest
import requests

from app.core.config import AppConfigBundle, InnervexConfig
from app.core.exceptions import InnervexConnectionError, UnresolvedEmployeeCodeError
from app.innervex.auth import InnervexAuthenticator
from app.processing.location import (
    CANONICAL_PHYSICAL_BRANCH_CODES,
    LocationResolver,
    canonicalize_showroom_identity,
)
from app.processing.rejoining import KNOWN_DIGITAL_SHOWROOMS, RejoiningMatchingEngine


def test_employee_code_1685_resolves_to_tirunelveli(config_bundle: AppConfigBundle):
    """Verify code 1685 (RAMACHANDRAN - HAPP) resolves to TIRUNELVELI ECOMM / TVL."""
    resolver = LocationResolver(config_bundle.mappings, strict_mode=True)
    
    # Subhiksham
    attr_ss = resolver.resolve(cost_name="HAPP", comm_code="1685", scheme_type="ss")
    assert attr_ss.branch == "TIRUNELVELI"
    assert attr_ss.location_2 == "TIRUNELVELI ECOMM"
    assert canonicalize_showroom_identity(attr_ss.location_2).canonical_branch == "TVL"
    
    # Viruksham
    attr_sv = resolver.resolve(cost_name="HAPP", comm_code="1685", scheme_type="sv")
    assert attr_sv.branch == "TIRUNELVELI"
    assert attr_sv.location_2 == "TIRUNELVELI SV ECOMM"
    assert canonicalize_showroom_identity(attr_sv.location_2).canonical_branch == "TVL"


def test_employee_code_3476_resolves_to_online(config_bundle: AppConfigBundle):
    """Verify code 3476 (AKHILANDESHWARI D S - APP) resolves to ONLINE."""
    resolver = LocationResolver(config_bundle.mappings, strict_mode=True)
    
    # Subhiksham
    attr_ss = resolver.resolve(cost_name="APP", comm_code="3476", scheme_type="ss")
    assert attr_ss.location_2 == "ONLINE"
    assert canonicalize_showroom_identity(attr_ss.location_2).canonical_branch == "ONLINE"
    
    # Viruksham
    attr_sv = resolver.resolve(cost_name="APP", comm_code="3476", scheme_type="sv")
    assert attr_sv.location_2 == "ONLINE SV"
    assert canonicalize_showroom_identity(attr_sv.location_2).canonical_branch == "ONLINE"


def test_unmapped_digital_employee_code_fallback_to_online(config_bundle: AppConfigBundle):
    """Verify new employee code on digital channel gracefully falls back to ONLINE with audit visibility."""
    resolver = LocationResolver(config_bundle.mappings, strict_mode=False, allow_digital_fallback=True)
    
    attr = resolver.resolve(cost_name="APP", comm_code="999999", scheme_type="ss")
    assert attr.branch is None
    assert attr.location_2 == "ONLINE"
    assert attr.is_ecomm is True
    assert "999999" in resolver.get_all_unresolved_codes()


def test_unmapped_physical_showroom_never_falls_back(config_bundle: AppConfigBundle):
    """Verify unknown physical showroom transaction never falls back to ONLINE and produces UNRESOLVED."""
    resolver = LocationResolver(config_bundle.mappings, strict_mode=False, allow_digital_fallback=True)
    
    attr = resolver.resolve(cost_name="MYSTERY_STORE", comm_code="999999", scheme_type="ss")
    assert "UNRESOLVED" in attr.location_2
    assert attr.location_2 != "ONLINE"


def test_exp01_and_exp02_recognized_as_digital_non_physical():
    """Verify EXP01 and EXP02 are classified as non-physical expo channels in rejoining engine."""
    assert "EXP01" in KNOWN_DIGITAL_SHOWROOMS
    assert "EXP02" in KNOWN_DIGITAL_SHOWROOMS
    assert "EXP01" not in CANONICAL_PHYSICAL_BRANCH_CODES
    assert "EXP02" not in CANONICAL_PHYSICAL_BRANCH_CODES


def test_innervex_auth_retry_on_connection_refused(monkeypatch):
    """Verify InnervexAuthenticator.login retries with backoff and raises InnervexConnectionError with diagnostics."""
    monkeypatch.setenv("INNERVEX_USERNAME", "testuser")
    monkeypatch.setenv("INNERVEX_PASSWORD", "testpass")
    
    cfg = InnervexConfig(
        base_url="http://192.168.5.213:4499",
        timeout_seconds=2,
        max_retries=3,
        backoff_factor=1.1,
    )
    auth = InnervexAuthenticator(cfg)
    
    mock_session = MagicMock(spec=requests.Session)
    mock_session.cookies = {}
    mock_session.post.side_effect = requests.exceptions.ConnectionError(
        "HTTPConnectionPool: Max retries exceeded: WinError 10061: No connection could be made"
    )
    
    with pytest.raises(InnervexConnectionError) as exc_info:
        auth.login(session=mock_session)
        
    assert "192.168.5.213" in str(exc_info.value)
    assert "4499" in str(exc_info.value)
    assert "3 attempts" in str(exc_info.value)
    assert mock_session.post.call_count == 3


def test_all_ten_physical_showrooms_and_online_attribution():
    """Verify 10 physical branches and ONLINE are all distinct and canonical."""
    expected_physical = {"TVL", "CPT", "TVM", "TPJ", "CBE", "SLM", "PNM", "PADI", "KPM", "NGL"}
    # CANONICAL_PHYSICAL_BRANCH_CODES uses 'KANCHI' as base canonical code for KPM
    normalized_codes = {
        "KPM" if code == "KANCHI" else code
        for code in CANONICAL_PHYSICAL_BRANCH_CODES
    }
    assert normalized_codes == expected_physical
    
    # Check that NGL, KPM, and ONLINE resolve properly
    assert canonicalize_showroom_identity("NGL").canonical_branch == "NGL"
    assert canonicalize_showroom_identity("NAGERCOIL").canonical_branch == "NGL"
    assert canonicalize_showroom_identity("KPM").canonical_branch == "KANCHI"
    assert canonicalize_showroom_identity("KANCHEEPURAM").canonical_branch == "KANCHI"
    assert canonicalize_showroom_identity("ONLINE").canonical_branch == "ONLINE"


def test_verified_employee_codes_3506_3442_3466_resolution(config_bundle: AppConfigBundle):
    """Verify codes 3506, 3442, and 3466 resolve correctly to their assigned showroom and ecomm locations."""
    resolver = LocationResolver(config_bundle.mappings, strict_mode=True)

    # 3506 - Kamachi N -> NAGERCOIL
    attr_3506_ss = resolver.resolve(cost_name="APP", comm_code="3506", scheme_type="ss")
    assert attr_3506_ss.branch == "NAGERCOIL"
    assert attr_3506_ss.location_2 == "NAGERCOIL ECOMM"
    assert canonicalize_showroom_identity(attr_3506_ss.location_2).canonical_branch == "NGL"

    attr_3506_sv = resolver.resolve(cost_name="APP", comm_code="3506", scheme_type="sv")
    assert attr_3506_sv.branch == "NAGERCOIL"
    assert attr_3506_sv.location_2 == "NAGERCOIL SV ECOMM"
    assert canonicalize_showroom_identity(attr_3506_sv.location_2).canonical_branch == "NGL"

    # 3442 - KEERTHANA M -> CHROMEPET
    attr_3442_ss = resolver.resolve(cost_name="APP", comm_code="3442", scheme_type="ss")
    assert attr_3442_ss.branch == "CHROMEPET"
    assert attr_3442_ss.location_2 == "CHROMEPET ECOMM"
    assert canonicalize_showroom_identity(attr_3442_ss.location_2).canonical_branch == "CPT"

    # 3466 - SRNITHI ROBERT -> CORPORATE OFFICE
    attr_3466_ss = resolver.resolve(cost_name="APP", comm_code="3466", scheme_type="ss")
    assert attr_3466_ss.location_2 == "CORPORATE OFFICE"
    assert canonicalize_showroom_identity(attr_3466_ss.location_2).canonical_branch == "ONLINE"


def test_context_aware_digital_reconciliation_safely_resolves(config_bundle: AppConfigBundle):
    """Verify context-aware reconciliation upgrades generic ONLINE to showroom e-commerce referral."""
    from app.processing.enrollment import ingest_scheme_records
    resolver = LocationResolver(config_bundle.mappings, allow_digital_fallback=True)

    target_date = date(2026, 11, 18)
    # Row format A:N -> r[3]: msno, r[4]: name, r[5]: date, r[6]: loc2, r[8]: amt, r[9]: mobile
    sheet_rows = [
        ["", "", "", "APP27SCTM/2458162", "THANENDRAN", "18/11/2026", "NAGARKOVIL ECOMM", "", "1000", "9003776599", "", "", "", ""]
    ]
    # Fresh Innervex download has costname APP and commcode 3506 (Kamachi N)
    fresh_items = [
        {
            "SCHDATE": "18/11/2026",
            "MSNO": "APP27SCTM/2458162",
            "NAME": "THANENDRAN",
            "MOBILENO": "9003776599",
            "RECAMOUNT": 1000.0,
            "COSTNAME": "APP",
            "COMMCODE": "3506",
        }
    ]

    combined, audit = ingest_scheme_records(
        scheme_code="SS",
        target_date=target_date,
        sheet_rows=sheet_rows,
        fresh_items=fresh_items,
        loc_resolver=resolver,
        strict_conflicts=True,
    )
    assert len(combined) == 1
    assert combined[0]["canonical_branch"] == "NGL"
    assert audit.alias_dups_count >= 1


def test_genuine_physical_conflict_strictly_raises_ambiguous_error(config_bundle: AppConfigBundle):
    """Verify conflicting physical branches for same MSNO strictly raise AmbiguousTransactionIdentityError."""
    from app.core.exceptions import AmbiguousTransactionIdentityError
    from app.processing.enrollment import ingest_scheme_records
    resolver = LocationResolver(config_bundle.mappings, allow_digital_fallback=True)

    target_date = date(2026, 11, 18)
    sheet_rows = [
        ["", "", "", "PBM12345", "TEST USER", "18/11/2026", "TIRUNELVELI", "", "5000", "9876543210", "", "", "", ""]
    ]
    fresh_items = [
        {
            "SCHDATE": "18/11/2026",
            "MSNO": "PBM12345",
            "NAME": "TEST USER",
            "MOBILENO": "9876543210",
            "RECAMOUNT": 5000.0,
            "COSTNAME": "CHROMEPET",
            "COMMCODE": "",
        }
    ]

    with pytest.raises(AmbiguousTransactionIdentityError) as exc_info:
        ingest_scheme_records(
            scheme_code="SS",
            target_date=target_date,
            sheet_rows=sheet_rows,
            fresh_items=fresh_items,
            loc_resolver=resolver,
            strict_conflicts=True,
        )
    assert "TIRUNELVELI" in str(exc_info.value)
    assert "CHROMEPET" in str(exc_info.value)


def test_amount_discrepancy_strictly_raises_ambiguous_error(config_bundle: AppConfigBundle):
    """Verify discrepant amounts for same MSNO strictly raise AmbiguousTransactionIdentityError."""
    from app.core.exceptions import AmbiguousTransactionIdentityError
    from app.processing.enrollment import ingest_scheme_records
    resolver = LocationResolver(config_bundle.mappings, allow_digital_fallback=True)

    target_date = date(2026, 11, 18)
    sheet_rows = [
        ["", "", "", "PBM99999", "TEST USER", "18/11/2026", "NAGARKOVIL ECOMM", "", "5000", "9876543210", "", "", "", ""]
    ]
    fresh_items = [
        {
            "SCHDATE": "18/11/2026",
            "MSNO": "PBM99999",
            "NAME": "TEST USER",
            "MOBILENO": "9876543210",
            "RECAMOUNT": 10000.0,  # Discrepant amount
            "COSTNAME": "APP",
            "COMMCODE": "3506",
        }
    ]

    with pytest.raises(AmbiguousTransactionIdentityError) as exc_info:
        ingest_scheme_records(
            scheme_code="SS",
            target_date=target_date,
            sheet_rows=sheet_rows,
            fresh_items=fresh_items,
            loc_resolver=resolver,
            strict_conflicts=True,
        )
    assert "Ambiguous SS transaction amount" in str(exc_info.value)


def test_decoupled_pipeline_executes_closing_when_digi_pending(monkeypatch, tmp_path):
    """Verify decoupled pipeline completes and delivers Closing Report even when Digi upload is delayed."""
    from scripts.run_independent_daily_pipeline import run_pipeline
    from app.google_sheets.monthly_source import MonthlySourceInfo

    # Mock discovery to return mock tabs
    mock_source_info = MonthlySourceInfo(
        report_date=date(2026, 11, 18),
        month=11,
        month_abbr_upper="NOV",
        month_name_full="November",
        month_name_short="Nov",
        year=2026,
        enrollment_sheet_id="enr_mock",
        closing_sheet_id="close_mock",
        digi_sheet_id="digi_mock",
        ss_tab_name="NOV-SS",
        sv_tab_name="NOV-SV",
        closing_tab_name="NOV-CLOSING",
        digi_raw_tab_name="NOV",
        digi_pivot_tab_name="NOV PIVOT",
    )

    with patch("scripts.run_independent_daily_pipeline.download_innervex_data") as mock_innervex, \
         patch("scripts.run_independent_daily_pipeline.MonthlySourceDiscovery") as mock_disc_cls, \
         patch("scripts.run_independent_daily_pipeline.GoogleApiSheetsService") as mock_sheets_cls, \
         patch("scripts.run_independent_daily_pipeline.DigiSourceReader") as mock_digi_cls, \
         patch("scripts.run_independent_daily_pipeline.recover_missing_closing_dates", side_effect=lambda missing_dates, **kw: ([], {d: MagicMock(status="VERIFIED_ZERO_RECORDS", record_count=0, source="MOCK", error_message=None) for d in missing_dates})), \
         patch("scripts.run_independent_daily_pipeline._prepare_enrollment_scheme_catchup", side_effect=lambda workflow, scheme_code, target_date, day_items, **kw: {
             "workflow": workflow, "scheme": scheme_code, "all_needed": [], "missing_from_sheet": [], "cross_month_prior": [],
             "statuses_all": {target_date: MagicMock(status="FETCHED_WITH_RECORDS", record_count=len(day_items), source="MOCK", error_message=None)},
             "records_by_date": {target_date: day_items}, "ingest_recovery_dates": set(), "recovered_items": [],
             "same_month_sync_batches": [(target_date, day_items)], "cross_month_sync_batches": [], "coverage_errors": [], "sheet_dates": set(),
         }), \
         patch("scripts.run_independent_daily_pipeline.render_closing_report_image") as mock_render_close, \
         patch("scripts.run_independent_daily_pipeline.TelegramDeliveryChannel") as mock_tg_cls:

        # Mock innervex data
        mock_innervex.return_value = (
            [],  # ss
            [],  # sv
            [{"DOCDATE": "2026-11-18", "PASSBOOK": "PB1", "NAME": "A", "SHOWROOM": "TVL", "SCHEMENAME": "SS", "WEIGHT": "10.0", "STATUS": "CLOSED"}],  # close
            True,
        )

        # Mock discovery
        mock_disc_instance = MagicMock()
        mock_disc_instance.discover_sources.return_value = mock_source_info
        mock_disc_cls.return_value = mock_disc_instance

        # Mock sheets historical data
        mock_sheets_instance = MagicMock()
        mock_sheets_instance.read_range.side_effect = [
            [],  # sheet_ss
            [],  # sheet_sv
            [["17/11/2026", "B", "PB0", "", "SS", "10.0", "CLOSED", "TVL"]],  # sheet_close
        ]
        mock_sheets_cls.return_value = mock_sheets_instance

        # Mock Digi reader: NOT ready
        mock_digi_instance = MagicMock()
        mock_digi_instance.check_readiness_and_fetch.return_value = (False, 0, None, [])
        mock_digi_cls.return_value = mock_digi_instance

        # Mock Telegram
        mock_tg_instance = MagicMock()
        mock_tg_instance.configured_chat_ids = ["1688169109"]
        mock_history = MagicMock()
        mock_history.is_already_delivered.return_value = False
        mock_tg_instance._history = mock_history
        mock_send_res = MagicMock()
        mock_send_res.status.value = "SENT"
        mock_send_res.status.name = "SENT"
        from app.delivery.base import DeliveryStatus
        mock_send_res.status = DeliveryStatus.SENT
        mock_send_res.message_id = "msg_123"
        mock_send_res.error_message = None
        mock_tg_instance.send_photo.return_value = mock_send_res
        mock_tg_cls.return_value = mock_tg_instance

        rc = run_pipeline(
            target_date=date(2026, 11, 18),
            dry_run=True,
            skip_time_check=True,
            retry_interval_sec=0,
            max_retries=1,
            state_path=tmp_path / "catchup_state.json",
            cache_dir=tmp_path / "raw",
        )

        # Exit code 2 indicates partial success: Closing delivered, Enrollment deferred
        assert rc == 2
        # Closing report image was generated
        assert mock_render_close.called
        # Telegram delivery attempted for Closing
        assert mock_tg_instance.send_photo.called
        # Notice message sent for Digi pending
        assert mock_tg_instance.send_message.called

