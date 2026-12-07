import json
from pathlib import Path
import os
import sys

project_root = Path(".").resolve()
sys.path.insert(0, str(project_root))

from app.core.config import load_config
from app.google_sheets.client import GoogleApiSheetsService
from app.google_sheets.monthly_source import MonthlySourceDiscovery

# 1. Search in data/raw/2026/11/18/ss_18_data.json
raw_file = Path("data/raw/2026/11/18/ss_18_data.json")
if raw_file.exists():
    with open(raw_file, "r", encoding="utf-8") as f:
        raw_items = json.load(f)
    print(f"Loaded {len(raw_items)} items from {raw_file}")
    
    matches_msno = [it for it in raw_items if "2458162" in str(it.get("MSNO", ""))]
    print(f"\n--- Matches for '2458162' in raw_items ({len(matches_msno)}) ---")
    for it in matches_msno:
        print(json.dumps(it, indent=2))
        
    matches_thanendran = [it for it in raw_items if "THANENDRAN" in str(it.get("NAME", "")).upper()]
    print(f"\n--- Matches for 'THANENDRAN' in raw_items ({len(matches_thanendran)}) ---")
    for it in matches_thanendran:
        print(json.dumps(it, indent=2))

    matches_seetha = [it for it in raw_items if "SEETHA" in str(it.get("NAME", "")).upper()]
    print(f"\n--- Matches for 'SEETHA' in raw_items ({len(matches_seetha)}) ---")
    for it in matches_seetha:
        print(json.dumps(it, indent=2))

    matches_3506 = [it for it in raw_items if str(it.get("COMMCODE", "")) == "3506"]
    print(f"\n--- Matches for COMMCODE '3506' in raw_items ({len(matches_3506)}) ---")
    for it in matches_3506:
        print(json.dumps(it, indent=2))

# 2. Search in Google Sheet 'SS - Nov'
config = load_config()
sheets = GoogleApiSheetsService(project_root / "secrets" / "service_account.json", read_only=True)
enr_id = os.getenv("GOOGLE_SHEET_NEW_ENROLLMENT_ID")
sheet_ss = sheets.read_range(enr_id, "'SS - Nov'!A1:N")

headers = sheet_ss[0]
print(f"\nGoogle Sheet 'SS - Nov' Headers: {headers}")

sheet_matches_msno = [r for r in sheet_ss[1:] if len(r) > 3 and "2458162" in str(r[3])]
print(f"\n--- Matches for '2458162' in Google Sheet ({len(sheet_matches_msno)}) ---")
for r in sheet_matches_msno:
    print(dict(zip(headers, r)))

sheet_matches_thanendran = [r for r in sheet_ss[1:] if len(r) > 4 and "THANENDRAN" in str(r[4]).upper()]
print(f"\n--- Matches for 'THANENDRAN' in Google Sheet ({len(sheet_matches_thanendran)}) ---")
for r in sheet_matches_thanendran:
    print(dict(zip(headers, r)))

sheet_matches_seetha = [r for r in sheet_ss[1:] if len(r) > 4 and "SEETHA" in str(r[4]).upper()]
print(f"\n--- Matches for 'SEETHA' in Google Sheet ({len(sheet_matches_seetha)}) ---")
for r in sheet_matches_seetha:
    print(dict(zip(headers, r)))

