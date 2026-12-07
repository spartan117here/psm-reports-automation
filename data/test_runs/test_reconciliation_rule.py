import sys
sys.path.insert(0, ".")
from datetime import date
from app.core.exceptions import AmbiguousTransactionIdentityError
from app.processing.location import canonicalize_showroom_identity

# Simulate the proposed reconciliation rule
def test_reconciliation_logic(existing, incoming):
    msno = existing["msno"]
    date_iso = existing["date"]
    scheme = "SS"
    amt = incoming["amount"]
    
    # 1. Amount check first
    if abs(existing["amount"] - amt) > 0.01:
        raise AmbiguousTransactionIdentityError(
            f"Ambiguous transaction amount for MSNO={msno}: existing ₹{existing['amount']} vs incoming ₹{amt}"
        )
        
    # 2. Canonical branch check
    if existing["canonical_branch"] != incoming["canonical_branch"]:
        # Check if this is a reconcilable digital/ecomm referral attribution
        is_digital_existing = existing["channel"] in ("ONLINE", "ECOMM")
        is_digital_incoming = incoming["channel"] in ("ONLINE", "ECOMM")
        
        if is_digital_existing and is_digital_incoming:
            # Reconcile generic ONLINE with specific showroom ECOMM
            if existing["canonical_branch"] == "ONLINE" and incoming["canonical_branch"] != "ONLINE":
                return "RECONCILED_TO_INCOMING_SPECIFIC"
            elif existing["canonical_branch"] != "ONLINE" and incoming["canonical_branch"] == "ONLINE":
                return "RECONCILED_TO_EXISTING_SPECIFIC"
            elif existing["channel"] == "ECOMM" and incoming["channel"] == "ECOMM":
                # Both claim different specific showrooms (e.g. TVL ECOMM vs CPT ECOMM)
                raise AmbiguousTransactionIdentityError(
                    f"Conflicting e-commerce referral showrooms for MSNO={msno}: {existing['raw_loc']} vs {incoming['raw_loc']}"
                )
        
        # Genuinely conflicting physical branch or physical vs digital
        raise AmbiguousTransactionIdentityError(
            f"Ambiguous transaction location for MSNO={msno}: {existing['raw_loc']} ({existing['canonical_branch']}) vs {incoming['raw_loc']} ({incoming['canonical_branch']})"
        )
        
    return "EXACT_CANONICAL_MATCH"

# Test scenarios:
cases = [
    # Case 1: Unmapped app referral (ONLINE vs NAGARKOVIL ECOMM)
    ("Unmapped 3506 (ONLINE vs NAGARKOVIL ECOMM)",
     {"msno": "M1", "date": "2026-11-18", "amount": 1000.0, "raw_loc": "ONLINE", "canonical_branch": "ONLINE", "channel": "ONLINE"},
     {"msno": "M1", "date": "2026-11-18", "amount": 1000.0, "raw_loc": "NAGARKOVIL ECOMM", "canonical_branch": "NGL", "channel": "ECOMM"},
     "RECONCILED_TO_INCOMING_SPECIFIC"),
     
    # Case 2: Physical store conflict (TVL physical vs CPT physical)
    ("Genuine conflict (TVL physical vs CPT physical)",
     {"msno": "M2", "date": "2026-11-18", "amount": 5000.0, "raw_loc": "TIRUNELVELI", "canonical_branch": "TVL", "channel": "PHYSICAL"},
     {"msno": "M2", "date": "2026-11-18", "amount": 5000.0, "raw_loc": "CHROMEPET", "canonical_branch": "CPT", "channel": "PHYSICAL"},
     "RAISES_ERROR"),
     
    # Case 3: Amount mismatch (₹1,000 vs ₹5,000)
    ("Amount mismatch (₹1,000 vs ₹5,000)",
     {"msno": "M3", "date": "2026-11-18", "amount": 1000.0, "raw_loc": "ONLINE", "canonical_branch": "ONLINE", "channel": "ONLINE"},
     {"msno": "M3", "date": "2026-11-18", "amount": 5000.0, "raw_loc": "ONLINE", "canonical_branch": "ONLINE", "channel": "ONLINE"},
     "RAISES_ERROR"),

    # Case 4: Physical vs Digital mismatch (TVL physical vs ONLINE digital)
    ("Physical vs Digital mismatch (TVL physical vs ONLINE digital)",
     {"msno": "M4", "date": "2026-11-18", "amount": 2000.0, "raw_loc": "TIRUNELVELI", "canonical_branch": "TVL", "channel": "PHYSICAL"},
     {"msno": "M4", "date": "2026-11-18", "amount": 2000.0, "raw_loc": "ONLINE", "canonical_branch": "ONLINE", "channel": "ONLINE"},
     "RAISES_ERROR"),

    # Case 5: Two conflicting specific referral branches (TVL ECOMM vs CPT ECOMM)
    ("Conflicting specific referrals (TVL ECOMM vs CPT ECOMM)",
     {"msno": "M5", "date": "2026-11-18", "amount": 1000.0, "raw_loc": "TIRUNELVELI ECOMM", "canonical_branch": "TVL", "channel": "ECOMM"},
     {"msno": "M5", "date": "2026-11-18", "amount": 1000.0, "raw_loc": "CHROMEPET ECOMM", "canonical_branch": "CPT", "channel": "ECOMM"},
     "RAISES_ERROR"),
]

print("=== RECONCILIATION RULE TEST ===")
for title, ex, inc, expected in cases:
    try:
        res = test_reconciliation_logic(ex, inc)
        status = "PASSED" if res == expected else f"FAILED (got {res}, expected {expected})"
        print(f"[{status}] {title} -> {res}")
    except AmbiguousTransactionIdentityError as e:
        status = "PASSED" if expected == "RAISES_ERROR" else f"FAILED (unexpected error)"
        print(f"[{status}] {title} -> CRASHED WITH ERROR: {e}")

