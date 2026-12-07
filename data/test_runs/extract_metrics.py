import json
import datetime
from pathlib import Path
import sys

project_root = Path(".").resolve()
sys.path.insert(0, str(project_root))

from app.core.config import load_config
from app.google_sheets.client import GoogleApiSheetsService
from app.google_sheets.monthly_source import MonthlySourceDiscovery
from app.processing.location import CANONICAL_LOC_TO_BRANCH as LOC_TO_BRANCH, LocationResolver
from app.processing.enrollment import ingest_scheme_records
from app.processing.rejoining import (
    RejoiningMatchingEngine,
    combine_closing_records,
)
from app.reporting.digi import DigiSourceReader
from app.repositories.snapshots import SnapshotManager
from scripts.run_independent_daily_pipeline import download_innervex_data
import os

config = load_config()
sa_path = str(project_root / "secrets" / "service_account.json")
sheets = GoogleApiSheetsService(service_account_path=sa_path, read_only=True)
digi_id = os.getenv("GOOGLE_SHEET_DIGI_ID")
enr_id = os.getenv("GOOGLE_SHEET_NEW_ENROLLMENT_ID")
close_id = os.getenv("GOOGLE_SHEET_CLOSED_REJOINING_ID")

dates = [
    datetime.date(2026, 11, 16),
    datetime.date(2026, 11, 17),
    datetime.date(2026, 11, 18),
]

results = {}

for dt in dates:
    dt_str = dt.isoformat()
    ss_day, sv_day, close_day, _ = download_innervex_data(config, dt, force_download=False)
    discovery = MonthlySourceDiscovery(sheets)
    source_info = discovery.discover_sources(
        report_date=dt,
        enrollment_sheet_id=enr_id,
        closing_sheet_id=close_id,
        digi_sheet_id=digi_id,
        validate_headers=True,
    )
    sheet_ss = sheets.read_range(enr_id, f"'{source_info.ss_tab_name}'!A2:N")
    sheet_sv = sheets.read_range(enr_id, f"'{source_info.sv_tab_name}'!A2:N")
    sheet_close = sheets.read_range(close_id, f"'{source_info.closing_tab_name}'!A2:H")

    snap_mgr = SnapshotManager(project_root / "data" / "snapshots")
    close_snapshot = snap_mgr.get_or_create_snapshot(
        category="closing",
        report_date=dt,
        records=sheet_close,
        source_identifier=f"{close_id}::'{source_info.closing_tab_name}'!A2:H",
    )
    loc_resolver = LocationResolver(config.mappings, allow_digital_fallback=True)
    combined_ss, _ = ingest_scheme_records("SS", dt, sheet_ss, ss_day, loc_resolver, strict_conflicts=True)
    combined_sv, _ = ingest_scheme_records("SV", dt, sheet_sv, sv_day, loc_resolver, strict_conflicts=True)

    combined_closing = combine_closing_records(close_snapshot.records, close_day, dt, log_audit=False)
    rejoining_ss = [{"schdate": r["date"], "mobile": r["mobile"], "amount": r["amount"], "showroom": r["location2"], "scheme": "SS", "msno": r["msno"], "name": r["name"]} for r in combined_ss]
    rejoining_sv = [{"schdate": r["date"], "mobile": r["mobile"], "amount": r["amount"], "showroom": r["location2"], "scheme": "SV", "msno": r["msno"], "name": r["name"]} for r in combined_sv]

    matcher = RejoiningMatchingEngine(
        cutoff_date=dt,
        require_enrollment_after_closure=False,
        mode="month_to_date",
        snapshot_id=close_snapshot.snapshot_id,
        snapshot_hash=close_snapshot.sha256,
    )
    rejoin_res = matcher.process(combined_closing, rejoining_ss, rejoining_sv)

    digi_reader = DigiSourceReader(sheets, digi_id)
    _, _, _, raw_digi_rows = digi_reader.check_readiness_and_fetch(dt, source_info.digi_raw_tab_name)
    branch_dg, branch_ds = digi_reader.extract_raw_counts(source_info.digi_raw_tab_name, dt, raw_rows=raw_digi_rows)

    target_branches = ["TVL", "CPT", "TVM", "TPJ", "CBE", "SLM", "PNM", "PADI", "KANCHI", "NGL", "ONLINE"]
    t1_rows = []
    t2_rows = []
    for b in target_branches:
        ss_recs = [r for r in combined_ss if r.get("canonical_branch", LOC_TO_BRANCH.get(r["location2"])) == b]
        sv_recs = [r for r in combined_sv if r.get("canonical_branch", LOC_TO_BRANCH.get(r["location2"])) == b]
        ss_amt = sum(r["amount"] for r in ss_recs)
        sv_amt = sum(r["amount"] for r in sv_recs)
        t1_rows.append({"branch": b, "ss": ss_amt, "sv": sv_amt, "total": ss_amt + sv_amt})
        t2_rows.append({"branch": b, "ss": len(ss_recs), "sv": len(sv_recs), "dg": branch_dg.get(b, 0), "ds": branch_ds.get(b, 0), "total": len(ss_recs) + len(sv_recs) + branch_dg.get(b, 0) + branch_ds.get(b, 0)})

    results[dt_str] = {
        "closing": {
            "total_closed": rejoin_res.total_closed_count,
            "closed_weight": round(rejoin_res.total_closed_weight, 2),
            "rejoin_ss": rejoin_res.total_rejoin_ss,
            "rejoin_sv": rejoin_res.total_rejoin_sv,
            "total_rejoin": rejoin_res.total_rejoin_count,
            "rejoin_pct": rejoin_res.overall_rejoin_percentage,
            "branch_table1": [{"sh": r.showroom, "closed": r.closed_count, "rejoin_ss": r.rejoin_ss, "rejoin_sv": r.rejoin_sv, "tot_rejoin": r.total_rejoin, "pct": r.rejoin_percentage} for r in rejoin_res.table1_rows],
            "branch_weight": [{"sh": r.showroom, "weight": round(r.closed_weight, 2)} for r in rejoin_res.table2_weight_rows],
        },
        "enrollment": {
            "total_ss_rev": sum(r["ss"] for r in t1_rows),
            "total_sv_rev": sum(r["sv"] for r in t1_rows),
            "total_comb_rev": sum(r["total"] for r in t1_rows),
            "target_rev": 340000000,
            "ach_pct": round(sum(r["total"] for r in t1_rows) / 340000000 * 100, 1),
            "total_ss_cnt": sum(r["ss"] for r in t2_rows),
            "total_sv_cnt": sum(r["sv"] for r in t2_rows),
            "total_dg_cnt": sum(r["dg"] for r in t2_rows),
            "total_ds_cnt": sum(r["ds"] for r in t2_rows),
            "total_cnt": sum(r["total"] for r in t2_rows),
            "daily_avg": round(sum(r["total"] for r in t2_rows) / dt.day),
            "table1": t1_rows,
            "table2": t2_rows,
        }
    }

print(json.dumps(results, indent=2))
with open("data/test_runs/reconciliation_summary.json", "w", encoding="utf-8") as f:
    json.dump(results, f, indent=2)

