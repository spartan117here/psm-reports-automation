import sys
sys.path.insert(0, ".")
import json
import os
from dotenv import load_dotenv
load_dotenv()
from app.google_sheets.client import GoogleApiSheetsService

target_msno = "APP27SCTM/2458162"

print(f"=== SEARCHING FOR MSNO: {target_msno} ===")

# 1. Check raw Innervex files for 2026-11-18
raw_p = "data/raw/2026/11/18/ss_18_data.json"
if os.path.exists(raw_p):
    with open(raw_p, "r", encoding="utf-8") as f:
        ss_18 = json.load(f)
    print(f"Total records in {raw_p}: {len(ss_18)}")
    matches_innervex = [r for r in ss_18 if target_msno in str(r.get("MSNO", ""))]
    print(f"Matches in Innervex fresh ({len(matches_innervex)}):")
    for m in matches_innervex:
        print(json.dumps(m, indent=2))
else:
    print(f"File not found: {raw_p}")

# 2. Check Google Sheet 'SS - Nov'
enr_id = os.getenv("GOOGLE_SHEET_NEW_ENROLLMENT_ID")
sheets = GoogleApiSheetsService(service_account_path="secrets/service_account.json", read_only=True)
ss_rows = sheets.read_range(enr_id, "'SS - Nov'!A1:N")
print(f"\nTotal rows in 'SS - Nov': {len(ss_rows)}")
headers = ss_rows[0]
print(f"Headers: {headers}")

matches_sheet = []
for idx, r in enumerate(ss_rows[1:], start=2):
    row_str = " ".join(str(c) for c in r)
    if target_msno in row_str:
        matches_sheet.append((idx, r))

print(f"Matches in Google Sheet 'SS - Nov' ({len(matches_sheet)}):")
for row_num, r in matches_sheet:
    print(f"  Row {row_num}: {r}")

# 3. Check for any other 'NAGERCOIL ECOMM' or 'ECOMM' in 'SS - Nov' and in Innervex
print("\n=== SEARCHING FOR 'NAGERCOIL ECOMM' IN 'SS - Nov' ===")
ngl_ecomm_sheet = []
for idx, r in enumerate(ss_rows[1:], start=2):
    row_str = " ".join(str(c) for c in r).upper()
    if "NAGERCOIL ECOMM" in row_str or "NGL ECOMM" in row_str:
        ngl_ecomm_sheet.append((idx, r))
print(f"Found {len(ngl_ecomm_sheet)} rows with 'NAGERCOIL ECOMM' in 'SS - Nov':")
for row_num, r in ngl_ecomm_sheet[:10]:
    print(f"  Row {row_num}: {r}")

