import sys
sys.path.insert(0, ".")
import json
from datetime import date
from app.core.config import load_config
from app.processing.location import LocationResolver, canonicalize_showroom_identity
from app.processing.enrollment import ingest_scheme_records

# Load current config and mapping
config_bundle = load_config()
with open("config/employee_mapping.json", "r", encoding="utf-8") as f:
    emp_registry = json.load(f)

# Test 1: Without the new mappings
loc_resolver_unmapped = LocationResolver(
    mappings=config_bundle.mappings,
    employee_registry=emp_registry,
    allow_digital_fallback=True,
)

# Test records from 18-Nov-2026:
# 1. MSNO APP27SCTM/2458162 (Code 3506, Kamachi N)
rec_3506_innervex = {
    "MSNO": "APP27SCTM/2458162",
    "CLIENTID": "APP27SSP1/2922",
    "SCHDATE": "18-11-2026",
    "COSTNAME": "APP",
    "COMMCODE": "3506",
    "COMMNAME": "KAMACHI N",
    "RECAMOUNT": 1000.0,
    "MOBILENO": "9003776599",
    "NAME": "THANENDRAN",
    "SCHEME": "NEW SWARNA SUBHIKSHAM",
}
# Sheet row 4038:
row_3506_sheet = [
    "APP", "APP27SSP1/2922", "NEW", "APP27SCTM/2458162", "THANENDRAN",
    "18-11-2026", "NAGARKOVIL ECOMM", "ONLINE", "1000", "9003776599",
    "NEW SWARNA SUBHIKSHAM", "KAMACHI N", "3506"
]

# 2. MSNO APP27SCTM/2464399 (Code 3442, Keerthana M)
rec_3442_innervex = {
    "MSNO": "APP27SCTM/2464399",
    "CLIENTID": "APP27SSP1/2929",
    "SCHDATE": "18-11-2026",
    "COSTNAME": "APP",
    "COMMCODE": "3442",
    "COMMNAME": "KEERTHANA M",
    "RECAMOUNT": 20000.0,
    "MOBILENO": "9003520679",
    "NAME": "A S KUMAR",
    "SCHEME": "NEW SWARNA SUBHIKSHAM",
}
# Sheet row 4044:
row_3442_sheet = [
    "APP", "APP27SSP1/2929", "NEW", "APP27SCTM/2464399", "A S KUMAR",
    "18-11-2026", "CHROMEPET ECOMM", "ONLINE", "20000", "9003520679",
    "NEW SWARNA SUBHIKSHAM", "KEERTHANA M", "3442"
]

# 3. MSNO APP27SCTM/2458869 (Code 3466, Srinithi Robert)
rec_3466_innervex = {
    "MSNO": "APP27SCTM/2458869",
    "CLIENTID": "APP27SSP1/2923",
    "SCHDATE": "18-11-2026",
    "COSTNAME": "APP",
    "COMMCODE": "3466",
    "COMMNAME": "SRNITHI ROBERT",
    "RECAMOUNT": 1000.0,
    "MOBILENO": "9003564975",
    "NAME": "RAMYA RAJA",
    "SCHEME": "NEW SWARNA SUBHIKSHAM",
}
# Sheet row 4039:
row_3466_sheet = [
    "APP", "APP27SSP1/2923", "NEW", "APP27SCTM/2458869", "RAMYA RAJA",
    "18-11-2026", "CORPORATE OFFICE", "ONLINE", "1000", "9003564975",
    "NEW SWARNA SUBHIKSHAM", "SRNITHI ROBERT", "3466"
]

print("=== 1. TEST WITHOUT MAPPINGS (BASELINE REPRODUCTION) ===")
for name, rec_iv, row_sh in [
    ("3506 (Kamachi N)", rec_3506_innervex, row_3506_sheet),
    ("3442 (Keerthana M)", rec_3442_innervex, row_3442_sheet),
    ("3466 (Srinithi Robert)", rec_3466_innervex, row_3466_sheet),
]:
    try:
        combined, audit = ingest_scheme_records(
            scheme_code="SS",
            target_date=date(2026, 11, 18),
            sheet_rows=[row_sh],
            fresh_items=[rec_iv],
            loc_resolver=loc_resolver_unmapped,
            strict_conflicts=True,
        )
        print(f"  [{name}]: UNEXPECTED SUCCESS (Should have failed)")
    except Exception as e:
        print(f"  [{name}]: CRASHED AS EXPECTED -> {e}")

print("\n=== 2. TEST WITH UPDATED MAPPINGS ===")
# Create isolated mapping with the 3 codes
test_emp_registry = json.loads(json.dumps(emp_registry))
test_emp_registry["ss"]["3506"] = "NAGERCOIL"
test_emp_registry["sv"]["3506"] = "NAGERCOIL SV"
test_emp_registry["ss"]["3442"] = "CHROMEPET"
test_emp_registry["sv"]["3442"] = "CHROMEPET SV"
test_emp_registry["ss"]["3466"] = "CORPORATE OFFICE"
test_emp_registry["sv"]["3466"] = "CORPORATE OFFICE SV"

loc_resolver_mapped = LocationResolver(
    mappings=config_bundle.mappings,
    employee_registry=test_emp_registry,
    allow_digital_fallback=True,
)

for name, rec_iv, row_sh in [
    ("3506 (Kamachi N)", rec_3506_innervex, row_3506_sheet),
    ("3442 (Keerthana M)", rec_3442_innervex, row_3442_sheet),
    ("3466 (Srinithi Robert)", rec_3466_innervex, row_3466_sheet),
]:
    try:
        combined, audit = ingest_scheme_records(
            scheme_code="SS",
            target_date=date(2026, 11, 18),
            sheet_rows=[row_sh],
            fresh_items=[rec_iv],
            loc_resolver=loc_resolver_mapped,
            strict_conflicts=True,
        )
        print(f"  [{name}]: RESOLVED! Accepted count={len(combined)}, Dups={audit.dups_count}, AliasDups={audit.alias_dups_count}")
        for r in combined:
            print(f"    Accepted record: MSNO={r['msno']}, canonical_branch={r['canonical_branch']}, loc2={r['location2']}, amount={r['amount']}")
    except Exception as e:
        print(f"  [{name}]: STILL FAILED -> {e}")
