"""Comprehensive regression test suite for centralized showroom canonicalization and New Enrollment deduplication."""

from datetime import date
import pytest

from app.core.config import load_config
from app.core.exceptions import AmbiguousTransactionIdentityError
from app.google_sheets.client import MockGoogleSheetsService
from app.google_sheets.monthly_source import MonthlySourceDiscovery
from app.processing.enrollment import (
    find_unmapped_enrollment_records,
    ingest_scheme_records,
)
from app.processing.location import (
    CANONICAL_LOC_TO_BRANCH,
    LocationResolver,
    canonicalize_branch_code,
    canonicalize_showroom_identity,
)
from app.reporting.digi import DigiSourceReader, normalize_branch_name


@pytest.fixture
def loc_resolver():
    return LocationResolver(load_config().mappings)


def _sheet_row(msno: str, schdate: str, loc2: str, amt: float, name: str = "Cust", mob: str = "9876543210"):
    return ["COST", "CL1", "GRP1", msno, name, schdate, loc2, loc2, str(amt), mob, "", "", "", ""]


def _fresh_item(msno: str, schdate: str, costname: str, amt: float, commcode: str = "3504", name: str = "Cust", mob: str = "9876543210"):
    return {
        "COSTNAME": costname,
        "CLIENTID": "CL1",
        "GROUPCODE": "SSP1",
        "MSNO": msno,
        "NAME": name,
        "SCHDATE": schdate,
        "RECAMOUNT": amt,
        "MOBILENO": mob,
        "SCHEME": "NEW SWARNA SUBHIKSHAM",
        "COMMNAME": "Emp",
        "COMMCODE": commcode,
    }


def test_1_nagercoil_vs_nagarkovil_ss_deduplicated(loc_resolver):
    """Scenario 1: NAGERCOIL (fresh) and NAGARKOVIL (fallback) normalize to NGL and deduplicate."""
    target = date(2026, 11, 11)
    sheet_rows = [
        _sheet_row("NGL27SCT/677", "11/11/2026", "NAGARKOVIL", 3500.0),
        _sheet_row("NGL27SCT/666", "11/11/2026", "NAGARKOVIL", 5000.0),
    ]
    fresh_items = [
        _fresh_item("NGL27SCT/677", "11-11-2026", "NGL", 3500.0),
        _fresh_item("NGL27SCT/666", "11-11-2026", "NGL", 5000.0),
    ]

    combined, audit = ingest_scheme_records("SS", target, sheet_rows, fresh_items, loc_resolver)
    assert len(combined) == 2
    assert audit.fresh_count == 2
    assert audit.fallback_count == 0
    assert audit.dups_count == 2
    assert audit.alias_dups_count == 2
    assert audit.dup_amount_total == 8500.0
    assert audit.alias_dup_amount_total == 8500.0
    assert all(r["canonical_branch"] == "NGL" for r in combined)
    assert sum(r["amount"] for r in combined) == 8500.0


def test_2_nagercoil_sv_vs_nagarkovil_sv_deduplicated(loc_resolver):
    """Scenario 2: NAGERCOIL SV (fresh) and NAGARKOVIL SV (fallback) normalize to NGL and deduplicate."""
    target = date(2026, 11, 11)
    sheet_rows = [_sheet_row("NGL27SV/101", "11/11/2026", "NAGARKOVIL SV", 125000.0)]
    fresh_items = [_fresh_item("NGL27SV/101", "11-11-2026", "NGL", 125000.0)]

    combined, audit = ingest_scheme_records("SV", target, sheet_rows, fresh_items, loc_resolver)
    assert len(combined) == 1
    assert audit.fresh_count == 1
    assert audit.fallback_count == 0
    assert audit.alias_dups_count == 1
    assert audit.alias_dup_amount_total == 125000.0
    assert combined[0]["canonical_branch"] == "NGL"


def test_3_nagarkovil_ecomm_canonicalization_preserves_channel(loc_resolver):
    """Scenario 3: NAGARKOVIL ECOMM canonicalizes to NGL while preserving ECOMM channel metadata."""
    ident = canonicalize_showroom_identity("nagarkovil   ecomm")
    assert ident.canonical_branch == "NGL"
    assert ident.channel == "ECOMM"
    assert ident.is_known_branch is True

    target = date(2026, 11, 11)
    sheet_rows = [
        _sheet_row("NGL27SCT/100", "10/11/2026", "NAGARKOVIL ECOMM", 15000.0),
        _sheet_row("NGL27SCT/101", "10/11/2026", "NAGARKOVIL", 5000.0),
    ]
    combined, audit = ingest_scheme_records("SS", target, sheet_rows, [], loc_resolver)
    assert len(combined) == 2
    assert audit.hist_count == 2
    assert {r["channel"] for r in combined} == {"ECOMM", "PHYSICAL"}
    assert all(r["canonical_branch"] == "NGL" for r in combined)


def test_4_all_other_showroom_aliases():
    """Scenario 4: Centralized canonicalizer normalizes every showroom alias consistently."""
    expected = {
        "TIRUNELVELI": "TVL", "NELLAI": "TVL", "TVL ECOMM": "TVL", "NELLAI SV": "TVL",
        "CHROMEPET": "CPT", "CPT SV": "CPT", "CHROMEPET ECOMM": "CPT",
        "TRIVANDRUM": "TVM", "TVM": "TVM", "TVC": "TVM", "TVC SV": "TVM",
        "TRICHY": "TPJ", "TPJ": "TPJ", "TRI": "TPJ", "TRICHY SV ECOMM": "TPJ",
        "COIMBATORE": "CBE", "CBE SV": "CBE",
        "SALEM": "SLM", "SLM ECOMM": "SLM",
        "POONAMALLEE": "PNM", "PNM SV": "PNM",
        "PADI": "PADI", "PAD": "PADI", "PADI SV ECOMM": "PADI",
        "KANCHEEPURAM": "KANCHI", "KANCHI": "KANCHI", "KPM": "KANCHI", "KANCHEEPURAM SV": "KANCHI",
        "NAGERCOIL": "NGL", "NAGARKOVIL": "NGL", "NAGARKOVIL ECOMM": "NGL", "NAGERCOIL SV": "NGL", "NAGARKOVIL SV": "NGL",
    }
    for raw_loc, expected_code in expected.items():
        assert canonicalize_branch_code(raw_loc) == expected_code
        assert CANONICAL_LOC_TO_BRANCH[raw_loc] == expected_code


def test_5_online_records_canonicalized_and_distinct_from_physical(loc_resolver):
    """Scenario 5: ONLINE and CORPORATE OFFICE resolve to ONLINE without colliding with physical branches."""
    target = date(2026, 11, 11)
    sheet_rows = [
        _sheet_row("APP/001", "11/11/2026", "CORPORATE OFFICE", 2000.0),
        _sheet_row("APP/002", "10/11/2026", "ONLINE", 3000.0),
    ]
    fresh_items = [
        _fresh_item("APP/001", "11-11-2026", "APP", 2000.0, commcode=""),
        _fresh_item("NGL/001", "11-11-2026", "NGL", 5000.0),
    ]
    combined, audit = ingest_scheme_records("SS", target, sheet_rows, fresh_items, loc_resolver)
    assert len(combined) == 3
    assert audit.hist_count == 1
    assert audit.fresh_count == 2
    assert audit.fallback_count == 0
    assert audit.alias_dups_count == 1
    online_recs = [r for r in combined if r["canonical_branch"] == "ONLINE"]
    ngl_recs = [r for r in combined if r["canonical_branch"] == "NGL"]
    assert len(online_recs) == 2
    assert len(ngl_recs) == 1
    assert find_unmapped_enrollment_records(combined) == []


def test_6_historical_vs_fresh_duplicates_suppressed(loc_resolver):
    """Scenario 6: If the same transaction exists in historical sheet (< target) and fresh Innervex, fresh copy is skipped."""
    target = date(2026, 11, 11)
    sheet_rows = [_sheet_row("NGL/HIST1", "10/11/2026", "NAGARKOVIL", 4000.0)]
    fresh_items = [_fresh_item("NGL/HIST1", "10-11-2026", "NGL", 4000.0)]  # stale date from Innervex excluded by date filter

    combined, audit = ingest_scheme_records("SS", target, sheet_rows, fresh_items, loc_resolver)
    assert len(combined) == 1
    assert audit.hist_count == 1
    assert audit.excluded_count == 1

    # Also test same-date duplicate where historical row already carried same key (re-run / overlap edge case)
    sheet_rows2 = [_sheet_row("CPT/10", "10/11/2026", "CHROMEPET", 4000.0), _sheet_row("CPT/10", "10/11/2026", "CPT", 4000.0)]
    combined2, audit2 = ingest_scheme_records("SS", target, sheet_rows2, [], loc_resolver)
    assert len(combined2) == 1
    assert audit2.dups_count == 1
    assert audit2.alias_dups_count == 1


def test_7_fallback_ingestion_recovers_missing_but_skips_present(loc_resolver):
    """Scenario 7: Fallback accepts genuine sheet-only target-date rows while suppressing alias duplicates."""
    target = date(2026, 11, 11)
    sheet_rows = [
        _sheet_row("NGL/1", "11/11/2026", "NAGARKOVIL", 5000.0),
        _sheet_row("NGL/2", "11/11/2026", "NAGARKOVIL", 7000.0),  # missing from fresh JSON
    ]
    fresh_items = [_fresh_item("NGL/1", "11-11-2026", "NGL", 5000.0)]

    combined, audit = ingest_scheme_records("SS", target, sheet_rows, fresh_items, loc_resolver)
    assert len(combined) == 2
    assert audit.fresh_count == 1
    assert audit.fallback_count == 1
    assert audit.dups_count == 1
    assert audit.alias_dups_count == 1
    assert sum(r["amount"] for r in combined) == 12000.0


def test_8_legitimate_transactions_with_different_msno_preserved(loc_resolver):
    """Scenario 8: Separate transactions on same date, branch, mobile, and amount with distinct MSNOs are retained."""
    target = date(2026, 11, 11)
    fresh_items = [
        _fresh_item("NGL27SCT/678", "11-11-2026", "NGL", 3500.0, mob="9384234911", name="SANTHIYA"),
        _fresh_item("NGL27SCT/679", "11-11-2026", "NGL", 3500.0, mob="9384234911", name="SANTHIYA"),
    ]
    combined, audit = ingest_scheme_records("SS", target, [], fresh_items, loc_resolver)
    assert len(combined) == 2
    assert audit.fresh_count == 2
    assert audit.dups_count == 0
    assert sum(r["amount"] for r in combined) == 7000.0


def test_9_conflicting_canonical_locations_or_amounts_halt_pipeline(loc_resolver):
    """Scenario 9: Ambiguous MSNO under conflicting canonical branches or amounts halts with detailed error."""
    target = date(2026, 11, 11)

    # Cross-branch location conflict
    sheet_rows_branch_conflict = [_sheet_row("TX/999", "11/11/2026", "PADI", 5000.0)]
    fresh_branch_conflict = [_fresh_item("TX/999", "11-11-2026", "CPT", 5000.0)]
    with pytest.raises(AmbiguousTransactionIdentityError, match="PADI.*CHROMEPET|CHROMEPET.*PADI"):
        ingest_scheme_records("SS", target, sheet_rows_branch_conflict, fresh_branch_conflict, loc_resolver)

    # Unknown genuinely distinct business locations must not collapse together
    sheet_rows_unknown = [_sheet_row("TX/888", "11/11/2026", "STORE_ALPHA", 5000.0)]
    fresh_unknown = [_fresh_item("TX/888", "11-11-2026", "STORE_BETA", 5000.0, commcode="XYZ")]
    with pytest.raises(AmbiguousTransactionIdentityError):
        ingest_scheme_records("SS", target, sheet_rows_unknown, fresh_unknown, loc_resolver)

    # Same canonical branch but conflicting amounts
    sheet_rows_amt_conflict = [_sheet_row("TX/777", "11/11/2026", "NAGARKOVIL", 5000.0)]
    fresh_amt_conflict = [_fresh_item("TX/777", "11-11-2026", "NGL", 3500.0)]
    with pytest.raises(AmbiguousTransactionIdentityError, match="amount"):
        ingest_scheme_records("SS", target, sheet_rows_amt_conflict, fresh_amt_conflict, loc_resolver)


def test_10_repeated_execution_idempotency(loc_resolver):
    """Scenario 10: Re-running ingestion with identical inputs yields bit-for-bit identical output."""
    target = date(2026, 11, 11)
    sheet_rows = [
        _sheet_row("NGL/01", "09/11/2026", "NAGARKOVIL", 3000.0),
        _sheet_row("NGL/02", "11/11/2026", "NAGARKOVIL", 5000.0),
    ]
    fresh_items = [_fresh_item("NGL/02", "11-11-2026", "NGL", 5000.0)]

    run1, audit1 = ingest_scheme_records("SS", target, sheet_rows, fresh_items, loc_resolver)
    run2, audit2 = ingest_scheme_records("SS", target, sheet_rows, fresh_items, loc_resolver)
    assert run1 == run2
    assert audit1 == audit2


def test_11_month_transitions_and_dynamic_tabs(loc_resolver):
    """Scenario 11: Monthly boundary isolation + dynamic tab discovery works for Dec 2026 and Jan 2027 without code edits."""
    mock = MockGoogleSheetsService()
    enr_id, close_id, digi_id = "enr", "close", "digi"
    mock.set_metadata({"sheets": [{"properties": {"title": "SS - Dec"}}, {"properties": {"title": "SV - Dec"}}, {"properties": {"title": "Consolidate Report - Dec"}}]}, enr_id)
    mock.set_metadata({"sheets": [{"properties": {"title": "December - 2026"}}]}, close_id)
    mock.set_metadata({"sheets": [{"properties": {"title": "DEC"}}, {"properties": {"title": "DEC PIVOT"}}]}, digi_id)

    info = MonthlySourceDiscovery(mock).discover_sources(date(2026, 12, 1), enr_id, close_id, digi_id, validate_headers=False)
    assert info.ss_tab_name == "SS - Dec"
    assert info.sv_tab_name == "SV - Dec"
    assert info.digi_raw_tab_name == "DEC"

    # Prior month (November) rows must be excluded from December 1 ingestion
    sheet_rows = [
        _sheet_row("NOV/1", "30/11/2026", "NAGARKOVIL", 5000.0),
        _sheet_row("DEC/1", "01/12/2026", "NAGARKOVIL", 2500.0),
    ]
    fresh_items = [_fresh_item("DEC/1", "01-12-2026", "NGL", 2500.0)]
    combined, audit = ingest_scheme_records("SS", date(2026, 12, 1), sheet_rows, fresh_items, loc_resolver)
    assert len(combined) == 1
    assert audit.excluded_count >= 1
    assert audit.dups_count == 1
    assert combined[0]["canonical_branch"] == "NGL"


def test_12_digi_gold_and_silver_canonicalization_and_dedup():
    """Scenario 12: DigiSourceReader normalizes NAGARKOVIL/NAGERCOIL/NGL, preserves ONLINE/exclusions, and deduplicates."""
    assert normalize_branch_name("NAGARKOVIL") == "NAGERCOIL"
    assert normalize_branch_name("NAGERCOIL") == "NAGERCOIL"
    assert normalize_branch_name("NGL") == "NAGERCOIL"

    mock_rows = [
        ["APP", "DG01", "", "MS-DG1", "", "2026-11-10", "", "", "", "DIGI GOLD", "", "", "", "", "", "", "", "NAGARKOVIL"],
        ["APP", "DG01", "", "MS-DG1", "", "2026-11-10", "", "", "", "DIGI GOLD", "", "", "", "", "", "", "", "NAGERCOIL"],  # alias dup
        ["APP", "DG02", "", "MS-DG2", "", "2026-11-11", "", "", "", "DIGI GOLD", "", "", "", "", "", "", "", "NGL"],
        ["APP", "DS01", "", "MS-DS1", "", "2026-11-11", "", "", "", "DIGI SILVER", "", "", "", "", "", "", "", "NAGARKOVIL"],
        ["APP", "DG03", "", "MS-DG3", "", "2026-11-11", "", "", "", "DIGI GOLD", "", "", "", "", "", "", "", "CORPORATE OFFICE"],
        ["APP", "DG04", "", "MS-DG4", "", "2026-11-11", "", "", "", "DIGI GOLD", "", "", "", "", "", "", "", "#N/A"],
        ["APP", "DG05", "", "MS-DG5", "", "2026-11-11", "", "", "", "DIGI GOLD", "", "", "", "", "", "", "", "POTHYS TRADITIONAL"],
    ]

    class MockDigiSheets:
        def read_range(self, sid, rng):
            return mock_rows

    gold, silver = DigiSourceReader(MockDigiSheets(), "digi").extract_raw_counts("NOV", date(2026, 11, 11))
    assert gold == {"NGL": 2, "ONLINE": 2}
    assert silver == {"NGL": 1}


def test_13_cross_source_digital_typo_overruled_by_verified_employee_code(loc_resolver):
    """Scenario 13: 25-Nov incident reproduction. Sheet fallback has manual typo 'COIMBATORE SV ECOMM',
    but its own COMMCODE 415 (Geetha S -> CHROMEPET) matches fresh Innervex (CPT). Reconciled safely."""
    target = date(2026, 11, 25)
    fresh_items = [
        {
            "COSTNAME": "APP",
            "CLIENTID": "APP27SVP1/851",
            "GROUPCODE": "NEW",
            "MSNO": "APP27SCTM/2587277",
            "NAME": "DIVYA MAHESHWARI PRABHAKAR",
            "SCHDATE": "25-11-2026",
            "RECAMOUNT": 100000,
            "MOBILENO": "8925780560",
            "SCHEME": "SWARNA VIRUKSHAM",
            "COMMNAME": "Geetha S",
            "COMMCODE": "415",
        }
    ]
    # Sheet fallback row (Row 1314 equivalent)
    sheet_rows = [
        [
            "APP", "APP27SVP1/851", "NEW", "APP27SCTM/2587277",
            "DIVYA MAHESHWARI PRABHAKAR", "25-11-2026", "COIMBATORE SV ECOMM",
            "ONLINE SV", "100000", "8925780560", "SWARNA VIRUKSHAM",
            "Geetha S", "415",
        ]
    ]

    combined, audit = ingest_scheme_records("SV", target, sheet_rows, fresh_items, loc_resolver, strict_conflicts=True)
    assert len(combined) == 1
    assert combined[0]["canonical_branch"] == "CPT"
    assert combined[0]["location2"] == "CHROMEPET SV ECOMM"
    assert combined[0]["amount"] == 100000.0
    assert audit.fresh_count == 1
    assert audit.fallback_count == 0
    assert audit.dups_count == 1
    assert audit.alias_dups_count == 1
    assert audit.alias_dup_amount_total == 100000.0
    assert len(audit.alias_resolutions) == 1
    evt = audit.alias_resolutions[0]
    assert evt.existing_source == "innervex_fresh"
    assert evt.incoming_source == "sheet_fallback"
    assert evt.existing_raw_loc == "CHROMEPET SV ECOMM"
    assert evt.incoming_raw_loc == "COIMBATORE SV ECOMM"
    assert evt.canonical_branch == "CPT"


def test_14_cross_source_digital_conflict_with_mismatched_employee_strictly_halts(loc_resolver):
    """Scenario 14: If sheet fallback employee code actually resolves to a DIFFERENT branch (e.g. CBE),
    AmbiguousTransactionIdentityError MUST be raised to prevent silent misattribution."""
    target = date(2026, 11, 25)
    fresh_items = [
        {
            "COSTNAME": "APP",
            "CLIENTID": "APP27SVP1/851",
            "MSNO": "APP27SCTM/9999999",
            "NAME": "CUSTOMER",
            "SCHDATE": "25-11-2026",
            "RECAMOUNT": 100000,
            "MOBILENO": "8925780560",
            "SCHEME": "SWARNA VIRUKSHAM",
            "COMMNAME": "Geetha S",
            "COMMCODE": "415",  # CPT
        }
    ]
    # Sheet fallback claims Coimbatore and has Coimbatore employee 1938 (Srimathi B -> CBE)
    sheet_rows = [
        [
            "APP", "APP27SVP1/851", "NEW", "APP27SCTM/9999999",
            "CUSTOMER", "25-11-2026", "COIMBATORE SV ECOMM",
            "ONLINE SV", "100000", "8925780560", "SWARNA VIRUKSHAM",
            "Srimathi B", "1938",  # CBE
        ]
    ]

    with pytest.raises(AmbiguousTransactionIdentityError) as exc_info:
        ingest_scheme_records("SV", target, sheet_rows, fresh_items, loc_resolver, strict_conflicts=True)
    assert "Ambiguous SV transaction identity" in str(exc_info.value)
    assert "CHROMEPET SV ECOMM" in str(exc_info.value)
    assert "COIMBATORE SV ECOMM" in str(exc_info.value)


def test_15_cross_source_digital_conflict_without_employee_code_strictly_halts(loc_resolver):
    """Scenario 15: If sheet fallback location conflicts and provides no employee code to verify,
    AmbiguousTransactionIdentityError MUST be raised."""
    target = date(2026, 11, 25)
    fresh_items = [
        {
            "COSTNAME": "APP",
            "CLIENTID": "APP27SVP1/851",
            "MSNO": "APP27SCTM/8888888",
            "NAME": "CUSTOMER",
            "SCHDATE": "25-11-2026",
            "RECAMOUNT": 100000,
            "MOBILENO": "8925780560",
            "SCHEME": "SWARNA VIRUKSHAM",
            "COMMNAME": "Geetha S",
            "COMMCODE": "415",  # CPT
        }
    ]
    sheet_rows = [
        [
            "APP", "APP27SVP1/851", "NEW", "APP27SCTM/8888888",
            "CUSTOMER", "25-11-2026", "COIMBATORE SV ECOMM",
            "ONLINE SV", "100000", "8925780560", "SWARNA VIRUKSHAM",
            "", "",  # No employee name or code
        ]
    ]

    with pytest.raises(AmbiguousTransactionIdentityError) as exc_info:
        ingest_scheme_records("SV", target, sheet_rows, fresh_items, loc_resolver, strict_conflicts=True)
    assert "Ambiguous SV transaction identity" in str(exc_info.value)


def test_16_historical_online_with_verified_commcode_resolves_to_pnm(loc_resolver):
    """Scenario 16: Historical ONLINE row with COSTNAME=APP and verified COMMCODE 2710
    upgrades from ONLINE to POONAMALLEE ECOMM (PNM), resolving the 03-Dec incident record."""
    target = date(2026, 12, 3)
    # Reproduces MSNO=APP27SCTM/2686830 on 02-12-2026 when Sheet Col G still held stale 'ONLINE'
    sheet_rows = [
        [
            "APP", "APP27SSP1/3273", "NEW", "APP27SCTM/2686830",
            "ASHIF", "02/12/26", "ONLINE", "ONLINE",
            "5000", "8883405060", "NEW SWARNA SUBHIKSHAM",
            "VASANTHI", "2710",
        ]
    ]

    combined, audit = ingest_scheme_records("SS", target, sheet_rows, [], loc_resolver, strict_conflicts=True)
    assert len(combined) == 1
    assert audit.hist_count == 1
    assert combined[0]["msno"] == "APP27SCTM/2686830"
    assert combined[0]["canonical_branch"] == "PNM"
    assert combined[0]["location2"] == "POONAMALLEE ECOMM"
    assert combined[0]["channel"] == "ECOMM"
    assert combined[0]["amount"] == 5000.0

    # Also verify SV historical ONLINE SV upgrades with verified SV COMMCODE 415 -> CPT
    sv_rows = [
        [
            "HAPP", "APP27SVP1/901", "NEW", "APP27SCTM/2689000",
            "CUST", "02/12/26", "ONLINE SV", "ONLINE SV",
            "100000", "9876543210", "SWARNA VIRUKSHAM",
            "Geetha S", "415",
        ]
    ]
    sv_combined, sv_audit = ingest_scheme_records("SV", target, sv_rows, [], loc_resolver, strict_conflicts=True)
    assert len(sv_combined) == 1
    assert sv_audit.hist_count == 1
    assert sv_combined[0]["canonical_branch"] == "CPT"
    assert sv_combined[0]["location2"] == "CHROMEPET SV ECOMM"
    assert sv_combined[0]["channel"] == "ECOMM"


def test_17_historical_explicit_ecomm_with_unmapped_commcode_preserved(loc_resolver):
    """Scenario 17: Historical explicit showroom ECOMM (e.g. NAGERCOIL ECOMM with unmapped COMMCODE 3586,
    or TIRUNELVELI ECOMM with unmapped 3751) must be preserved and never overwritten with ONLINE."""
    target = date(2026, 12, 3)
    sheet_rows = [
        [
            "APP", "APP27SSP1/3254", "NEW", "APP27SCTM/2673847",
            "S REVATHY", "01/12/26", "NAGERCOIL ECOMM", "ONLINE",
            "5000", "9790550762", "NEW SWARNA SUBHIKSHAM",
            "ABIRAMI R", "3586",
        ],
        [
            "APP", "APP27SSP1/3266", "NEW", "APP27SCTM/2683323",
            "MUTHU KUMAR", "02/12/26", "TIRUNELVELI ECOMM", "ONLINE",
            "1000", "8148796412", "NEW SWARNA SUBHIKSHAM",
            "ARUN B", "3751",
        ],
    ]

    combined, audit = ingest_scheme_records("SS", target, sheet_rows, [], loc_resolver, strict_conflicts=True)
    assert len(combined) == 2
    assert audit.hist_count == 2
    by_msno = {r["msno"]: r for r in combined}
    assert by_msno["APP27SCTM/2673847"]["canonical_branch"] == "NGL"
    assert by_msno["APP27SCTM/2673847"]["location2"] == "NAGERCOIL ECOMM"
    assert by_msno["APP27SCTM/2683323"]["canonical_branch"] == "TVL"
    assert by_msno["APP27SCTM/2683323"]["location2"] == "TIRUNELVELI ECOMM"


def test_18_historical_corporate_office_preserved(loc_resolver):
    """Scenario 18: Historical CORPORATE OFFICE remains ONLINE/E COMM even when COSTNAME=APP
    and COMMCODE is non-empty (e.g., mapped to Corporate Office or even a showroom staff code)."""
    target = date(2026, 12, 3)
    sheet_rows = [
        [
            "APP", "APP27SSP1/3258", "NEW", "APP27SCTM/2675357",
            "MUJIBUR REHMAN", "01/12/26", "CORPORATE OFFICE ", "ONLINE",
            "3000", "9876543210", "NEW SWARNA SUBHIKSHAM",
            "NOORUL THAHIRA A", "3334",
        ],
        [
            "APP", "APP27SSP1/3268", "NEW", "APP27SCTM/2684174",
            "JEYAGANESH", "02/12/26", "CORPORATE OFFICE", "ONLINE",
            "5000", "9876543211", "NEW SWARNA SUBHIKSHAM",
            "AJAY SUBRAMANIAM V", "2595",
        ],
        [
            "APP", "APP27SSP1/9999", "NEW", "APP27SCTM/9990001",
            "TEST CORP", "02/12/26", "CORPORATE OFFICE", "ONLINE",
            "2000", "9876543212", "NEW SWARNA SUBHIKSHAM",
            "VASANTHI", "2710",  # Explicit CORPORATE OFFICE must not be overwritten
        ],
    ]

    combined, audit = ingest_scheme_records("SS", target, sheet_rows, [], loc_resolver, strict_conflicts=True)
    assert len(combined) == 3
    assert audit.hist_count == 3
    assert all(r["canonical_branch"] == "ONLINE" for r in combined)
    assert all(r["location2"] == "CORPORATE OFFICE" for r in combined)


def test_19_historical_online_unmapped_or_empty_commcode_unchanged(loc_resolver):
    """Scenario 19: Historical ONLINE rows with unmapped COMMCODE, corporate employee code,
    empty COMMCODE, or non-digital COSTNAME stay ONLINE unchanged."""
    target = date(2026, 12, 3)
    sheet_rows = [
        # Unmapped code with allow_digital_fallback=True
        [
            "APP", "APP27SSP1/4001", "NEW", "APP27SCTM/4000001",
            "CUST1", "01/12/26", "ONLINE", "ONLINE",
            "1000", "9876543210", "NEW SWARNA SUBHIKSHAM",
            "UNKNOWN", "999999",
        ],
        # Empty COMMCODE (organic app user)
        [
            "APP", "APP27SSP1/4002", "NEW", "APP27SCTM/4000002",
            "CUST2", "01/12/26", "ONLINE", "ONLINE",
            "2000", "9876543211", "NEW SWARNA SUBHIKSHAM",
            "", "",
        ],
        # Physical COSTNAME with verified COMMCODE but explicit ONLINE label in sheet
        [
            "PNM", "PNM27SSP1/4003", "SSP1", "PNM27SCT/4000003",
            "CUST3", "01/12/26", "ONLINE", "ONLINE",
            "3000", "9876543212", "NEW SWARNA SUBHIKSHAM",
            "VASANTHI", "2710",
        ],
        # Employee mapped to CORPORATE OFFICE (2595) -> not a physical showroom, keep ONLINE
        [
            "ECOMM", "APP27SSP1/4004", "NEW", "APP27SCTM/4000004",
            "CUST4", "02/12/26", "ONLINE", "ONLINE",
            "4000", "9876543213", "NEW SWARNA SUBHIKSHAM",
            "AJAY", "2595",
        ],
    ]

    combined, audit = ingest_scheme_records("SS", target, sheet_rows, [], loc_resolver, strict_conflicts=True)
    assert len(combined) == 4
    assert audit.hist_count == 4
    assert all(r["canonical_branch"] == "ONLINE" for r in combined)
    assert all(r["location2"] == "ONLINE" for r in combined)

    # Also test strict_mode=True LocationResolver with unmapped code on historical ONLINE doesn't crash
    strict_resolver = LocationResolver(load_config().mappings, strict_mode=True)
    strict_combined, _ = ingest_scheme_records("SS", target, [sheet_rows[0]], [], strict_resolver, strict_conflicts=True)
    assert len(strict_combined) == 1
    assert strict_combined[0]["canonical_branch"] == "ONLINE"
    assert strict_combined[0]["location2"] == "ONLINE"


def test_20_historical_branch_preserved_and_ecom_costname_supported(loc_resolver):
    """Scenario 20: Existing historical branch assignments stay unchanged when no verified mapping exists,
    and COSTNAME=ECOM also triggers verified historical upgrade."""
    target = date(2026, 12, 3)
    sheet_rows = [
        [
            "SALEM", "SLM27SSP1/5001", "SSP1", "SLM27SCT/5000001",
            "CUST5", "01/12/26", "SALEM", "SALEM",
            "2000", "9876543214", "NEW SWARNA SUBHIKSHAM",
            "UNMAPPED", "999999",
        ],
        [
            "ECOM", "APP27SSP1/5002", "NEW", "APP27SCTM/5000002",
            "CUST6", "02/12/26", "ONLINE", "ONLINE",
            "5000", "9876543215", "NEW SWARNA SUBHIKSHAM",
            "VASANTHI", "2710",
        ],
    ]

    combined, audit = ingest_scheme_records("SS", target, sheet_rows, [], loc_resolver, strict_conflicts=True)
    assert len(combined) == 2
    assert audit.hist_count == 2
    by_msno = {r["msno"]: r for r in combined}
    assert by_msno["SLM27SCT/5000001"]["canonical_branch"] == "SLM"
    assert by_msno["SLM27SCT/5000001"]["location2"] == "SALEM"
    assert by_msno["APP27SCTM/5000002"]["canonical_branch"] == "PNM"
    assert by_msno["APP27SCTM/5000002"]["location2"] == "POONAMALLEE ECOMM"



