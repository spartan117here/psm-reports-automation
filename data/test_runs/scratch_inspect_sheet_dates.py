import sys
sys.path.insert(0, ".")
import os
import json
from pathlib import Path
from collections import Counter
import datetime
from dotenv import load_dotenv

load_dotenv()
from app.core.config import load_config
from app.google_sheets.client import GoogleApiSheetsService
from app.google_sheets.monthly_source import MonthlySourceDiscovery

config_bundle = load_config()
sa_path = "secrets/service_account.json"
service = GoogleApiSheetsService(
    service_account_path=sa_path,
    read_only=True,
)

enr_id = os.getenv("GOOGLE_SHEET_NEW_ENROLLMENT_ID")
close_id = os.getenv("GOOGLE_SHEET_CLOSED_REJOINING_ID")
digi_id = os.getenv("GOOGLE_SHEET_DIGI_ID")

print(f"Enr ID: {enr_id}")
print(f"Close ID: {close_id}")
print(f"Digi ID: {digi_id}")

discovery = MonthlySourceDiscovery(service)
source_info = discovery.discover_sources(
    report_date=datetime.date(2026, 11, 15),
    enrollment_sheet_id=enr_id,
    closing_sheet_id=close_id,
    digi_sheet_id=digi_id,
    validate_headers=False,
)
print(f"Discovered: SS='{source_info.ss_tab_name}', SV='{source_info.sv_tab_name}', Closing='{source_info.closing_tab_name}'")

# Check SS rows
ss_rows = service.read_range(enr_id, f"'{source_info.ss_tab_name}'!A2:K")
print(f"Total SS rows in '{source_info.ss_tab_name}': {len(ss_rows)}")
ss_dates = Counter()
for r in ss_rows:
    if len(r) > 5 and r[5]:
        ss_dates[str(r[5]).strip()] += 1
print("SS - Nov date breakdown (last 15):")
for d, c in sorted(ss_dates.items(), key=lambda x: str(x[0]))[-15:]:
    print(f"  Date: {d} -> {c} rows")

# Check SV rows
sv_rows = service.read_range(enr_id, f"'{source_info.sv_tab_name}'!A2:K")
print(f"\nTotal SV rows in '{source_info.sv_tab_name}': {len(sv_rows)}")
sv_dates = Counter()
for r in sv_rows:
    if len(r) > 5 and r[5]:
        sv_dates[str(r[5]).strip()] += 1
print("SV - Nov date breakdown (last 15):")
for d, c in sorted(sv_dates.items(), key=lambda x: str(x[0]))[-15:]:
    print(f"  Date: {d} -> {c} rows")

# Check Closing rows
cls_rows = service.read_range(close_id, f"'{source_info.closing_tab_name}'!A2:H")
print(f"\nTotal Closing rows in '{source_info.closing_tab_name}': {len(cls_rows)}")
cls_dates = Counter()
for r in cls_rows:
    if len(r) > 1 and r[1]:
        cls_dates[str(r[1]).strip()] += 1
print("Closing sheet date breakdown (last 15):")
for d, c in sorted(cls_dates.items(), key=lambda x: str(x[0]))[-15:]:
    print(f"  Date: {d} -> {c} rows")
