import sys
sys.path.insert(0, ".")
import os
from collections import Counter
from dotenv import load_dotenv
load_dotenv()
from app.google_sheets.client import GoogleApiSheetsService

enr_id = os.getenv("GOOGLE_SHEET_NEW_ENROLLMENT_ID")
sheets = GoogleApiSheetsService(service_account_path="secrets/service_account.json", read_only=True)
ss_rows = sheets.read_range(enr_id, "'SS - Nov'!A1:N")

print(f"Total rows in 'SS - Nov': {len(ss_rows)}")
print(f"Headers: {ss_rows[0]}")

# Look at rows where Column 6 (LOCATION 2) has ECOMM
ecomm_rows = []
col6_counts = Counter()
col7_counts = Counter()
col6_col7_pairs = Counter()

for r in ss_rows[1:]:
    c0 = str(r[0] if len(r) > 0 else "").strip()
    c5_date = str(r[5] if len(r) > 5 else "").strip()
    c6_loc2 = str(r[6] if len(r) > 6 else "").strip()
    c7_loc = str(r[7] if len(r) > 7 else "").strip()
    
    col6_counts[c6_loc2] += 1
    col7_counts[c7_loc] += 1
    col6_col7_pairs[(c6_loc2, c7_loc)] += 1

print("\n--- Top LOCATION 2 (Column 6) Values ---")
for val, cnt in col6_counts.most_common(20):
    print(f"  '{val}': {cnt}")

print("\n--- Top LOCATION (Column 7) Values ---")
for val, cnt in col7_counts.most_common(20):
    print(f"  '{val}': {cnt}")

print("\n--- LOCATION 2 vs LOCATION Pairs (where ECOMM in LOC2 or APP in c0) ---")
for (l2, l1), cnt in col6_col7_pairs.most_common(30):
    if "ECOMM" in l2.upper() or "ONLINE" in l2.upper() or "ONLINE" in l1.upper():
        print(f"  LOC2: '{l2}' | LOC: '{l1}' -> {cnt} rows")

