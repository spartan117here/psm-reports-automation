import sys
sys.path.insert(0, ".")
import os
from collections import Counter
from dotenv import load_dotenv
load_dotenv()
from app.google_sheets.client import GoogleApiSheetsService
from app.reporting.digi import parse_schdate

digi_id = os.getenv("GOOGLE_SHEET_DIGI_ID", "1N-4NRCNGHs702W0TlpQpGqgpPsJV9xH5QwXFfR18j2U")
sheets = GoogleApiSheetsService(service_account_path="secrets/service_account.json", read_only=True)

rows = sheets.read_range(digi_id, "'NOV'!A1:R")
print(f"Total rows in 'NOV': {len(rows)}")
headers = [str(c).strip().upper() for c in rows[0]]
print(f"Headers: {headers}")
sch_idx = headers.index("SCHDATE") if "SCHDATE" in headers else 5
print(f"SCHDATE column index: {sch_idx} ('{headers[sch_idx]}')")

raw_date_strings = Counter()
parsed_dates = Counter()
unparsed = []

for r_i, r in enumerate(rows[1:], start=2):
    if len(r) > sch_idx:
        val = str(r[sch_idx]).strip()
        raw_date_strings[val] += 1
        d = parse_schdate(val)
        if d:
            parsed_dates[d] += 1
        else:
            unparsed.append((r_i, val))

print("\n--- Parsed Dates in 'NOV' (Chronological) ---")
for d, cnt in sorted(parsed_dates.items()):
    print(f"  {d.isoformat()} ({d.strftime('%d/%m/%Y')}): {cnt} records")

if unparsed:
    print(f"\n--- Unparsed Date Values ({len(unparsed)} rows) ---")
    unp_counter = Counter(val for _, val in unparsed)
    for val, cnt in unp_counter.most_common(10):
        print(f"  '{val}': {cnt} occurrences")

