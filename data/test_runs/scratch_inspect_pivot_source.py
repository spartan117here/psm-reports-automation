import sys
sys.path.insert(0, ".")
import os
from dotenv import load_dotenv
load_dotenv()
from app.google_sheets.client import GoogleApiSheetsService

enr_id = os.getenv("GOOGLE_SHEET_NEW_ENROLLMENT_ID")
sheets = GoogleApiSheetsService(service_account_path="secrets/service_account.json", read_only=True)

# Check all tab names in New Enrollment workbook
metadata = sheets.get_spreadsheet_metadata(enr_id)
tab_names = [s.get("properties", {}).get("title") for s in metadata.get("sheets", [])]
print(f"Tabs in New Enrollment workbook: {tab_names}")

# Read Consolidate Report or Pivot tab if any
for t in tab_names:
    if "PIVOT" in t.upper() or "CONSOLIDATE" in t.upper() or "REPORT" in t.upper():
        print(f"\n--- Tab '{t}' Sample ---")
        sample = sheets.read_range(enr_id, f"'{t}'!A1:N25")
        for row in sample[:15]:
            print(row)

