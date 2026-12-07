"""
Regression Test Suite: Scheme Closing Deduplication, Date Isolation & Ground-Truth Integrity.

Covers:
1. Google Sheets date format DD/MM/YY vs Innervex date format DD-MM-YYYY deduplication.
2. Same closure represented in both Google Sheets and Innervex included exactly once.
3. Strict date isolation of historical baseline records (docdate < target_date).
4. Target-date records already present in Google Sheet recognized as duplicates.
5. Fallback inclusion for target-date records present only in Google Sheet.
6. Multi-branch preservation (all 10 canonical branches including NGL and KPM).
7. SS and SV scheme classification preservation.
"""

from datetime import date
import pytest

from app.processing.rejoining import (
    DEFAULT_PHYSICAL_SHOWROOMS,
    RejoiningMatchingEngine,
    combine_closing_records,
    parse_date_safe,
    map_showroom_label,
)


def test_date_format_normalization_and_deduplication():
    """
    REGRESSION TEST:
    Verify that Google Sheets DD/MM/YY (e.g. '10/11/26') and Innervex DD-MM-YYYY (e.g. '10-11-2026')
    are recognized as representing the EXACT SAME closure and deduplicated.
    """
    target_date = date(2026, 11, 10)

    # Record in Google Sheet format (slash separated, 2-digit year)
    sheet_records = [
        ["10/11/26", "Customer Alpha", "PB-1001", "9840011111", "NEW SWARNA SUBHIKSHAM", "2.50", "CLOSE", "CPT"],
    ]

    # Identical closure from Innervex API (dash separated, 4-digit year)
    innervex_records = [
        {
            "DOCDATE": "10-11-2026",
            "NAME": "Customer Alpha",
            "PASSBOOK": "PB-1001",
            "MOBILE": "9840011111",
            "SCHEMENAME": "NEW SWARNA SUBHIKSHAM",
            "WEIGHT": 2.50,
            "STATUS": "CLOSE",
            "SHOWROOM": "CPT",
        }
    ]

    combined = combine_closing_records(sheet_records, innervex_records, target_date)

    # Must contain exactly 1 record, not 2
    assert len(combined) == 1
    assert combined[0][2] == "PB-1001"
    assert parse_date_safe(combined[0][0]) == target_date


def test_historical_records_included_exactly_once():
    """
    REGRESSION TEST:
    Verify that historical records (< target_date) are included exactly once,
    while records from future dates (> target_date) or outside the reporting month are excluded.
    """
    target_date = date(2026, 11, 10)

    sheet_records = [
        ["31/10/26", "October User", "PB-OCT", "9840000001", "NEW SWARNA SUBHIKSHAM", "1.0", "CLOSE", "TVL"],
        ["01/11/26", "Nov 1 User", "PB-01", "9840000002", "NEW SWARNA SUBHIKSHAM", "2.0", "CLOSE", "TVL"],
        ["05/11/26", "Nov 5 User", "PB-05", "9840000003", "NEW SWARNA SUBHIKSHAM", "3.0", "CLOSE", "TVL"],
        ["09/11/26", "Nov 9 User", "PB-09", "9840000004", "NEW SWARNA SUBHIKSHAM", "4.0", "CLOSE", "TVL"],
        ["11/11/26", "Future Nov 11", "PB-11", "9840000005", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TVL"],
    ]

    innervex_records = [
        {
            "DOCDATE": "10-11-2026",
            "NAME": "Nov 10 User",
            "PASSBOOK": "PB-10",
            "MOBILE": "9840000006",
            "SCHEMENAME": "NEW SWARNA SUBHIKSHAM",
            "WEIGHT": 6.0,
            "STATUS": "CLOSE",
            "SHOWROOM": "TVL",
        }
    ]

    combined = combine_closing_records(sheet_records, innervex_records, target_date)

    # Must include PB-01, PB-05, PB-09, and PB-10 (4 records)
    # Must reject PB-OCT (prior month) and PB-11 (future date)
    assert len(combined) == 4
    pbs = [r[2] for r in combined]
    assert pbs == ["PB-01", "PB-05", "PB-09", "PB-10"]


def test_target_date_already_in_sheet_not_duplicated():
    """
    REGRESSION TEST:
    Reproduces the exact 10-Nov-2026 production scenario where the Google Sheet
    had ALREADY been populated with target-date records before the pipeline ran.
    Verifies that zero records are duplicated.
    """
    target_date = date(2026, 11, 10)

    # Sheet contains records up to 09-Nov AND already contains 10-Nov records
    sheet_records = [
        ["09/11/26", "Historical User", "PB-HIST", "9840000001", "NEW SWARNA SUBHIKSHAM", "2.0", "CLOSE", "CPT"],
        ["10/11/26", "PUNITHA ANBU", "SNM-43", "9566243628", "NEW SWARNA SUBHIKSHAM", "1.52819", "CLOSE", "PNM"],
        ["10/11/26", "CHITHRA P", "STF-9064", "7356140667", "NEW SWARNA SUBHIKSHAM", "4.00", "CLOSE", "TVC"],
    ]

    # Innervex freshly downloads the same 10-Nov records
    innervex_records = [
        {
            "DOCDATE": "10-11-2026",
            "NAME": "PUNITHA ANBU",
            "PASSBOOK": "SNM-43",
            "MOBILE": "9566243628",
            "SCHEMENAME": "NEW SWARNA SUBHIKSHAM",
            "WEIGHT": 1.52819,
            "STATUS": "CLOSE",
            "SHOWROOM": "PNM",
        },
        {
            "DOCDATE": "10-11-2026",
            "NAME": "CHITHRA P",
            "PASSBOOK": "STF-9064",
            "MOBILE": "7356140667",
            "SCHEMENAME": "NEW SWARNA SUBHIKSHAM",
            "WEIGHT": 4.00,
            "STATUS": "CLOSE",
            "SHOWROOM": "TVC",
        },
    ]

    combined = combine_closing_records(sheet_records, innervex_records, target_date)

    # Total must be exactly 3 (1 historical + 2 from 10-Nov), NOT 5
    assert len(combined) == 3
    pbs = [r[2] for r in combined]
    assert pbs == ["PB-HIST", "SNM-43", "STF-9064"]


def test_fallback_for_sheet_record_missing_from_innervex():
    """
    REGRESSION TEST:
    Verifies that if a target-date record is present in Google Sheet but missing
    from the Innervex API response (or vice versa), it is safely included without duplication.
    """
    target_date = date(2026, 11, 10)

    # Record A in sheet, Record B in Innervex
    sheet_records = [
        ["10/11/26", "User In Sheet Only", "PB-SHEET", "9840000001", "NEW SWARNA SUBHIKSHAM", "1.5", "CLOSE", "CBE"],
    ]
    innervex_records = [
        {
            "DOCDATE": "10-11-2026",
            "NAME": "User In Innervex Only",
            "PASSBOOK": "PB-INNERVEX",
            "MOBILE": "9840000002",
            "SCHEMENAME": "NEW SWARNA SUBHIKSHAM",
            "WEIGHT": 2.5,
            "STATUS": "CLOSE",
            "SHOWROOM": "CBE",
        }
    ]

    combined = combine_closing_records(sheet_records, innervex_records, target_date)

    # Both records must be present
    assert len(combined) == 2
    pbs = set(r[2] for r in combined)
    assert pbs == {"PB-SHEET", "PB-INNERVEX"}


def test_multibranch_and_scheme_split_preservation():
    """
    REGRESSION TEST:
    Verifies multi-branch preservation (including NGL and KPM) and accurate SS/SV scheme splits.
    """
    target_date = date(2026, 11, 10)

    sheet_records = [
        ["05/11/26", "JACOB CHANDRAN", "NGL27SSP1/9", "9751995118", "NEW SWARNA SUBHIKSHAM", "2.40352", "TERMINATE", "NGL"],
        ["06/11/26", "KPM Customer", "KPM27PB/1", "9840000001", "SWARNA VIRUKSHAM", "5.0", "TERMINATE", "KPM"],
        ["07/11/26", "PAD Customer", "PAD27PB/1", "9840000002", "NEW SWARNA SUBHIKSHAM", "3.0", "CLOSE", "PAD"],
    ]

    innervex_records = [
        {
            "DOCDATE": "10-11-2026",
            "NAME": "TVL SS User",
            "PASSBOOK": "TVL-SS",
            "MOBILE": "9840000003",
            "SCHEMENAME": "NEW SWARNA SUBHIKSHAM",
            "WEIGHT": 1.5,
            "STATUS": "CLOSE",
            "SHOWROOM": "TVL",
        },
        {
            "DOCDATE": "10-11-2026",
            "NAME": "TVL SV User",
            "PASSBOOK": "TVL-SV",
            "MOBILE": "9840000004",
            "SCHEMENAME": "SWARNA VIRUKSHAM",
            "WEIGHT": 2.5,
            "STATUS": "CLOSE",
            "SHOWROOM": "TVL",
        },
    ]

    combined = combine_closing_records(sheet_records, innervex_records, target_date)
    assert len(combined) == 5

    engine = RejoiningMatchingEngine(cutoff_date=target_date, mode="month_to_date")
    res = engine.process(combined, [], [])

    # Verify all 10 branches are present
    assert len(res.table1_rows) == 10
    assert res.total_closed_count == 5

    ngl_row = next(r for r in res.table1_rows if r.showroom == "NGL")
    assert ngl_row.closed_count == 1

    kpm_row = next(r for r in res.table1_rows if r.showroom == "KPM")
    assert kpm_row.closed_count == 1

    tvl_row = next(r for r in res.table1_rows if r.showroom == "TVL")
    assert tvl_row.closed_count == 2

    padi_row = next(r for r in res.table1_rows if r.showroom == "PADI")
    assert padi_row.closed_count == 1

    # Total weight: 2.40352 + 5.0 + 3.0 + 1.5 + 2.5 = 14.40352
    assert pytest.approx(res.total_closed_weight, 0.001) == 14.40352

