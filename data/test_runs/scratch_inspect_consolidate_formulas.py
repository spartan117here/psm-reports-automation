import sys
sys.path.insert(0, ".")
import os
from dotenv import load_dotenv
load_dotenv()
from app.google_sheets.client import GoogleApiSheetsService

enr_id = os.getenv("GOOGLE_SHEET_NEW_ENROLLMENT_ID")
sheets = GoogleApiSheetsService(service_account_path="secrets/service_account.json", read_only=True)
rows = sheets.read_range(enr_id, "'Consolidate Report - Nov'!A15:N35")
formulas = sheets.read_formulas(enr_id, "'Consolidate Report - Nov'!A15:N35")

for idx, (r, f) in enumerate(zip(rows, formulas), start=15):
    print(f"Row {idx}:")
    print(f"  Vals: {r}")
    print(f"  Form: {f}")

