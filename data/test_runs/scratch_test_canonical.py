import sys
sys.path.insert(0, ".")
from app.processing.location import canonicalize_showroom_identity, CANONICAL_LOC_TO_BRANCH, SHOWROOM_CODE_CANONICAL_ALIASES

test_cases = [
    "NAGERCOIL",
    "NAGARKOVIL",
    "NAGERCOIL ECOMM",
    "NAGARKOVIL ECOMM",
    "TIRUNELVELI",
    "TIRUNELVELI ECOMM",
    "CHROMEPET",
    "CHROMEPET ECOMM",
    "ONLINE",
    "CORPORATE OFFICE",
]

print("=== CANONICALIZE SHOWROOM IDENTITY TEST ===")
for tc in test_cases:
    ident = canonicalize_showroom_identity(tc)
    print(f"'{tc}' -> canonical='{ident.canonical_branch}', channel='{ident.channel}', is_known={ident.is_known_branch}")

