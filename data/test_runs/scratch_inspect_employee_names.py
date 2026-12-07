import json
from pathlib import Path
import os
import sys

project_root = Path(".").resolve()
sys.path.insert(0, str(project_root))

from app.core.config import load_config
from app.google_sheets.client import GoogleApiSheetsService

# Check raw data across all dates in November
raw_files = list(Path("data/raw/2026/11").glob("*/*.json"))
code_records = {"3506": set(), "3442": set(), "3466": set()}

for rf in raw_files:
    try:
        with open(rf, "r", encoding="utf-8") as f:
            items = json.load(f)
        if isinstance(items, list):
            for it in items:
                if isinstance(it, dict):
                    comm = str(it.get("COMMCODE") or it.get("EMPCODE") or "").strip()
                    if comm in code_records:
                        name = it.get("COMMNAME") or it.get("EMPNAME") or ""
                        cost = it.get("COSTNAME") or it.get("CBRANCHNAME") or ""
                        scheme = it.get("SCHEME") or ""
                        code_records[comm].add((comm, name, cost, scheme, rf.name))
    except Exception:
        pass

print("=== RAW DATA COMMCODE OCCURRENCES ===")
for code, occurrences in code_records.items():
    print(f"\nCode {code}:")
    for oc in sorted(occurrences):
        print(f"  Code: {oc[0]} | Name: '{oc[1]}' | Cost: '{oc[2]}' | Scheme: '{oc[3]}' | File: {oc[4]}")

# Check Google Sheets 'SS - Nov' and 'SV - Nov'
config = load_config()
sheets = GoogleApiSheetsService(project_root / "secrets" / "service_account.json", read_only=True)
enr_id = os.getenv("GOOGLE_SHEET_NEW_ENROLLMENT_ID")

for tab in ["SS - Nov", "SV - Nov"]:
    rows = sheets.read_range(enr_id, f"'{tab}'!A1:N")
    headers = rows[0]
    print(f"\n=== Google Sheet Tab '{tab}' Occurrences ===")
    for r in rows[1:]:
        comm_val = str(r[12]).strip() if len(r) > 12 else ""
        if comm_val in ["3506", "3442", "3466"]:
            cname = r[11] if len(r) > 11 else ""
            cost = r[0] if len(r) > 0 else ""
            loc2 = r[6] if len(r) > 6 else ""
            loc = r[7] if len(r) > 7 else ""
            msno = r[3] if len(r) > 3 else ""
            schdate = r[5] if len(r) > 5 else ""
            print(f"  [{tab}] Code: {comm_val} | Name: '{cname}' | Cost: '{cost}' | Loc2: '{loc2}' | Loc: '{loc}' | MSNO: {msno} | Date: {schdate}")

