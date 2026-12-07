import sys
sys.path.insert(0, ".")
import os
from dotenv import load_dotenv
load_dotenv()
from app.google_sheets.client import GoogleApiSheetsService

enr_id = os.getenv("GOOGLE_SHEET_NEW_ENROLLMENT_ID")
sheets = GoogleApiSheetsService(service_account_path="secrets/service_account.json", read_only=True)
ss_rows = sheets.read_range(enr_id, "'SS - Nov'!A1:N")

target_codes = ["3506", "3466", "3442"]
print(f"=== CHECKING CODES {target_codes} IN 'SS - Nov' ===")

for idx, r in enumerate(ss_rows[1:], start=2):
    row_str = " ".join(str(c) for c in r)
    for code in target_codes:
        if code in row_str:
            print(f"Row {idx} (Code {code}): {r}")

