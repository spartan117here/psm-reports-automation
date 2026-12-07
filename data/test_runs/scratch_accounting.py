import json
from pathlib import Path
import os
import sys

project_root = Path(".").resolve()
sys.path.insert(0, str(project_root))

from app.core.config import load_config
from app.google_sheets.client import GoogleApiSheetsService
from app.google_sheets.monthly_source import MonthlySourceDiscovery
from app.processing.location import LocationResolver
from app.processing.enrollment import ingest_scheme_records, parse_date_safe
from datetime import date

config = load_config()
sheets = GoogleApiSheetsService(project_root / "secrets" / "service_account.json", read_only=True)
enr_id = os.getenv("GOOGLE_SHEET_NEW_ENROLLMENT_ID")
loc_resolver = LocationResolver(config.mappings, allow_digital_fallback=True)

for d in [16, 17, 18]:
    target_date = date(2026, 11, d)
    print("=" * 80)
    print(f"ACCOUNTING FOR DATE: {target_date.isoformat()}")
    print("=" * 80)
    
    # Load raw Innervex downloads
    raw_ss_file = Path(f"data/raw/2026/11/{d:02d}/ss_{d:02d}_data.json")
    raw_sv_file = Path(f"data/raw/2026/11/{d:02d}/sv_{d:02d}_data.json")
    with open(raw_ss_file, "r", encoding="utf-8") as f:
        ss_items = json.load(f)
    with open(raw_sv_file, "r", encoding="utf-8") as f:
        sv_items = json.load(f)
        
    print(f"Raw Innervex downloaded count: SS={len(ss_items)}, SV={len(sv_items)}")
    
    # Check dates within fresh items
    ss_dates = {}
    for it in ss_items:
        dt = parse_date_safe(it.get("SCHDATE"))
        ss_dates[str(dt)] = ss_dates.get(str(dt), 0) + 1
    sv_dates = {}
    for it in sv_items:
        dt = parse_date_safe(it.get("SCHDATE"))
        sv_dates[str(dt)] = sv_dates.get(str(dt), 0) + 1
    print(f"SS fresh items date distribution: {ss_dates}")
    print(f"SV fresh items date distribution: {sv_dates}")
    
    # Load Google Sheets
    sheet_ss = sheets.read_range(enr_id, "'SS - Nov'!A2:N")
    sheet_sv = sheets.read_range(enr_id, "'SV - Nov'!A2:N")
    print(f"Total rows in Google Sheet 'SS - Nov': {len(sheet_ss)}")
    print(f"Total rows in Google Sheet 'SV - Nov': {len(sheet_sv)}")
    
    # Ingest SS
    comb_ss, audit_ss = ingest_scheme_records("SS", target_date, sheet_ss, ss_items, loc_resolver, strict_conflicts=True)
    print(f"\nSS Audit:")
    print(f"  Historical Baseline (< target_date): {audit_ss.hist_count}")
    print(f"  Fresh Accepted (== target_date):    {audit_ss.fresh_count}")
    print(f"  Fallback Sheet Accepted:             {audit_ss.fallback_count}")
    print(f"  Duplicates Excluded:                 {audit_ss.dups_count} (Alias Dups: {audit_ss.alias_dups_count})")
    print(f"  Other Excluded (date != target_date/month): {audit_ss.excluded_count}")
    print(f"  FINAL ACCEPTED TOTAL:                {len(comb_ss)}")
    
    # Ingest SV
    comb_sv, audit_sv = ingest_scheme_records("SV", target_date, sheet_sv, sv_items, loc_resolver, strict_conflicts=True)
    print(f"\nSV Audit:")
    print(f"  Historical Baseline (< target_date): {audit_sv.hist_count}")
    print(f"  Fresh Accepted (== target_date):    {audit_sv.fresh_count}")
    print(f"  Fallback Sheet Accepted:             {audit_sv.fallback_count}")
    print(f"  Duplicates Excluded:                 {audit_sv.dups_count} (Alias Dups: {audit_sv.alias_dups_count})")
    print(f"  Other Excluded (date != target_date/month): {audit_sv.excluded_count}")
    print(f"  FINAL ACCEPTED TOTAL:                {len(comb_sv)}")

