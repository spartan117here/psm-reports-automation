import sys
sys.path.insert(0, ".")
import os
from dotenv import load_dotenv
load_dotenv()
from app.google_sheets.client import GoogleApiSheetsService
from collections import Counter

sheets = GoogleApiSheetsService(service_account_path='secrets/service_account.json', read_only=True)
close_id = os.getenv('GOOGLE_SHEET_CLOSED_REJOINING_ID')
hdr = sheets.read_range(close_id, "'November - 2026'!A1:Z1")
print('Headers:', hdr)
rows = sheets.read_range(close_id, "'November - 2026'!A2:H")
print(f'Total rows: {len(rows)}')
if rows:
    print('Row 0:', rows[0])
    print('Row -1:', rows[-1])

# Check date column (column 4 or 5?)
date_counts = Counter()
for r in rows:
    # Look for DD/MM/YY or DD-MM-YYYY in columns
    for idx, col in enumerate(r):
        s = str(col).strip()
        if '/11/' in s or '-11-' in s:
            date_counts[(idx, s)] += 1

print("\nDate occurrences by column:")
cols_found = set(idx for (idx, s) in date_counts.keys())
for col_idx in sorted(cols_found):
    print(f"\n--- Column {col_idx} ---")
    sub = {s: c for (idx, s), c in date_counts.items() if idx == col_idx}
    for s, c in sorted(sub.items())[-15:]:
        print(f"  {s}: {c}")
