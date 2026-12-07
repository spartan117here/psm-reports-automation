"""Centralized New Enrollment (Subhiksham & Viruksham) ingestion, canonicalization, and deduplication."""

from dataclasses import dataclass, field
from datetime import date, timedelta
import logging
from typing import Any, Dict, List, Optional, Set, Tuple

from app.core.exceptions import (
    AmbiguousTransactionIdentityError,
    UnresolvedEmployeeCodeError,
)
from app.processing.location import (
    CANONICAL_PHYSICAL_BRANCH_CODES,
    LocationResolver,
    canonicalize_showroom_identity,
)
from app.processing.rejoining import normalize_mobile, parse_date_safe

logger = logging.getLogger("pothys_reporting")


@dataclass
class AliasDuplicateEvent:
    """Record of a cross-source duplicate detected across differing showroom aliases."""

    scheme: str
    msno: str
    report_date: str
    existing_source: str
    incoming_source: str
    existing_raw_loc: str
    incoming_raw_loc: str
    canonical_branch: str
    amount: float


@dataclass
class EnrollmentIngestionAudit:
    """Detailed audit summary for SS or SV ingestion and deduplication."""

    scheme: str
    hist_count: int = 0
    recovered_count: int = 0
    fresh_count: int = 0
    fallback_count: int = 0
    dups_count: int = 0
    alias_dups_count: int = 0
    dup_amount_total: float = 0.0
    alias_dup_amount_total: float = 0.0
    excluded_count: int = 0
    accepted_count: int = 0
    alias_resolutions: List[AliasDuplicateEvent] = field(default_factory=list)


DIGITAL_COSTNAMES = {"APP", "HAPP", "ECOM", "ECOMM"}
GENERIC_ONLINE_LABELS = {"ONLINE", "ONLINE SV"}


def _parse_amount_safe(raw_amt: Any) -> float:
    return float(str(raw_amt or 0.0).replace(",", "").strip() or 0.0)


def _resolve_historical_digital_location(
    *,
    raw_loc2: str,
    cost_name: str,
    comm_code: str,
    scheme: str,
    loc_resolver: LocationResolver,
    msno: str = "",
    date_iso: str = "",
) -> str:
    """Upgrade generic historical ONLINE / ONLINE SV rows using verified employee mapping.

    Preserves explicit showroom ECOMM labels and special labels such as CORPORATE OFFICE.
    """
    norm_loc = " ".join(str(raw_loc2 or "").strip().upper().split())
    norm_cost = str(cost_name or "").strip().upper()
    norm_code = str(comm_code or "").strip()

    if norm_loc not in GENERIC_ONLINE_LABELS:
        return norm_loc
    if norm_cost not in DIGITAL_COSTNAMES or not norm_code:
        return norm_loc

    try:
        loc_attr = loc_resolver.resolve(
            cost_name=norm_cost,
            comm_code=norm_code,
            scheme_type=scheme.lower(),
        )
    except UnresolvedEmployeeCodeError as err:
        logger.warning(
            f"Could not resolve historical {scheme} employee code '{norm_code}' "
            f"for MSNO={msno} ({date_iso}); keeping '{norm_loc}': {err}"
        )
        return norm_loc

    resolved_loc2 = loc_attr.location_2.strip().upper()
    resolved_ident = canonicalize_showroom_identity(resolved_loc2)
    if (
        loc_attr.branch is not None
        and not loc_attr.unresolved_code
        and resolved_ident.is_known_branch
        and resolved_ident.canonical_branch in CANONICAL_PHYSICAL_BRANCH_CODES
    ):
        logger.warning(
            f"Upgraded historical {scheme} attribution for MSNO={msno} ({date_iso}): "
            f"'{norm_loc}' -> '{resolved_loc2}' (canonical={resolved_ident.canonical_branch}) "
            f"via verified COMMCODE={norm_code}"
        )
        return resolved_loc2

    return norm_loc


def detect_enrollment_date_gaps(
    sheet_rows: List[List[Any]],
    target_date: date,
    month_start: Optional[date] = None,
) -> List[date]:
    """Identify calendar dates in the target month strictly prior to target_date absent from SS/SV sheet rows."""
    if month_start is None:
        month_start = date(target_date.year, target_date.month, 1)

    sheet_dates: Set[date] = set()
    for r in sheet_rows:
        raw_dt = r[5] if len(r) > 5 else ""
        dt = parse_date_safe(raw_dt)
        if dt and dt.year == target_date.year and dt.month == target_date.month and dt < target_date:
            sheet_dates.add(dt)

    missing_dates: List[date] = []
    curr = month_start
    while curr < target_date:
        if curr not in sheet_dates:
            missing_dates.append(curr)
        curr += timedelta(days=1)
    return sorted(missing_dates)


def ingest_scheme_records(
    scheme_code: str,
    target_date: date,
    sheet_rows: List[List[Any]],
    fresh_items: List[Dict[str, Any]],
    loc_resolver: LocationResolver,
    strict_conflicts: bool = True,
    recovered_items: Optional[List[Dict[str, Any]]] = None,
    recovered_dates: Optional[Set[date]] = None,
) -> Tuple[List[Dict[str, Any]], EnrollmentIngestionAudit]:
    """
    Ingest, canonicalize, and deduplicate Subhiksham ('SS') or Viruksham ('SV') records
    across ordered sources:
      1. Historical Google Sheet rows (dt < target_date, same month/year)
      1B. Recovered Innervex historical records for missed dates (month_start <= dt < target_date)
      2. Fresh Innervex API records (dt == target_date)
      3. Fallback Google Sheet rows (dt == target_date)

    Showroom aliases (e.g. 'NAGERCOIL', 'NAGARKOVIL', 'NAGARKOVIL ECOMM',
    'NAGERCOIL SV', 'NAGARKOVIL SV') are canonicalized before building the
    deduplication key `(msno, dt.isoformat(), canonical_branch, scheme_code)`.

    Raises AmbiguousTransactionIdentityError if the same `(msno, dt, scheme_code)`
    conflicts across distinct canonical locations or amounts.
    """
    scheme = scheme_code.strip().upper()
    if scheme not in ("SS", "SV"):
        raise ValueError(f"Unsupported scheme_code '{scheme_code}'. Expected 'SS' or 'SV'.")

    audit = EnrollmentIngestionAudit(scheme=scheme)
    seen_keys: Set[Tuple[str, str, str, str]] = set()
    tx_index: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    combined: List[Dict[str, Any]] = []

    def _try_accept(
        *,
        dt: date,
        raw_loc2: str,
        amt: float,
        mobile: str,
        msno: str,
        name: str,
        source: str,
        cost_name: str = "",
        comm_code: str = "",
    ) -> bool:
        ident = canonicalize_showroom_identity(raw_loc2)
        canonical_branch = ident.canonical_branch
        date_iso = dt.isoformat()

        if msno:
            tx_key = (msno, date_iso, scheme)
            existing = tx_index.get(tx_key)
            if existing is not None:
                # 1. Amount conflict check
                if abs(existing["amount"] - amt) > 0.01:
                    msg = (
                        f"Ambiguous {scheme} transaction amount for MSNO={msno} on {date_iso} "
                        f"({canonical_branch}): existing ₹{existing['amount']:,.2f} "
                        f"({existing['source']}, '{existing['raw_loc']}') vs incoming ₹{amt:,.2f} "
                        f"({source}, '{raw_loc2}')."
                    )
                    logger.critical(msg)
                    if strict_conflicts:
                        raise AmbiguousTransactionIdentityError(
                            msg,
                            details={
                                "scheme": scheme,
                                "msno": msno,
                                "date": date_iso,
                                "existing_source": existing["source"],
                                "incoming_source": source,
                                "existing_raw_loc": existing["raw_loc"],
                                "incoming_raw_loc": raw_loc2,
                                "canonical_branch": canonical_branch,
                                "existing_amount": existing["amount"],
                                "incoming_amount": amt,
                            },
                        )

                # 2. Location & channel conflict check
                if existing["canonical_branch"] != canonical_branch:
                    is_digital_existing = existing.get("channel") in ("ONLINE", "ECOMM")
                    is_digital_incoming = ident.channel in ("ONLINE", "ECOMM")

                    # Context-aware digital referral reconciliation:
                    # If both records represent digital transactions, reconcile generic ONLINE fallback
                    # with specific showroom ECOMM referral attribution.
                    if is_digital_existing and is_digital_incoming:
                        if existing["canonical_branch"] == "ONLINE" and canonical_branch != "ONLINE":
                            # Existing was generic ONLINE fallback. Upgrade to specific showroom referral attribution!
                            logger.warning(
                                f"Reconciled {scheme} digital transaction attribution for MSNO={msno} ({date_iso}): "
                                f"upgrading from generic '{existing['raw_loc']}' [{existing['source']}] "
                                f"to specific showroom referral '{ident.raw_normalized}' [{source}] (canonical={canonical_branch})"
                            )
                            c_idx = existing.get("combined_idx")
                            if c_idx is not None and c_idx < len(combined):
                                combined[c_idx]["canonical_branch"] = canonical_branch
                                combined[c_idx]["location2"] = ident.raw_normalized
                                combined[c_idx]["channel"] = ident.channel
                                combined[c_idx]["is_known_branch"] = ident.is_known_branch
                            existing["canonical_branch"] = canonical_branch
                            existing["raw_loc"] = ident.raw_normalized
                            existing["channel"] = ident.channel
                            audit.alias_dups_count += 1
                            audit.dups_count += 1
                            audit.dup_amount_total += amt
                            return False
                        elif existing["canonical_branch"] != "ONLINE" and canonical_branch == "ONLINE":
                            # Existing already has specific showroom referral; incoming is generic ONLINE fallback
                            logger.warning(
                                f"Preserved specific showroom referral for MSNO={msno} ({date_iso}): "
                                f"keeping '{existing['raw_loc']}' [{existing['source']}] (canonical={existing['canonical_branch']}) "
                                f"over incoming generic '{ident.raw_normalized}' [{source}]"
                            )
                            audit.dups_count += 1
                            audit.dup_amount_total += amt
                            return False
                        elif existing["source"] == "innervex_fresh" and source == "sheet_fallback":
                            # Cross-source digital conflict: Check if sheet fallback's own employee code (COMMCODE)
                            # independently verifies the fresh Innervex canonical branch.
                            if comm_code:
                                try:
                                    sheet_loc = loc_resolver.resolve(
                                        cost_name=cost_name,
                                        comm_code=comm_code,
                                        scheme_type=scheme.lower(),
                                    )
                                    sheet_canonical = canonicalize_showroom_identity(sheet_loc.location_2).canonical_branch
                                    if sheet_canonical == existing["canonical_branch"]:
                                        logger.warning(
                                            f"Reconciled {scheme} digital transaction attribution for MSNO={msno} ({date_iso}): "
                                            f"sheet fallback manual typo '{raw_loc2}' overruled by sheet's own verified employee "
                                            f"COMMCODE={comm_code} matching fresh Innervex location '{existing['raw_loc']}' "
                                            f"(canonical={existing['canonical_branch']})"
                                        )
                                        audit.alias_dups_count += 1
                                        audit.alias_dup_amount_total += amt
                                        audit.dups_count += 1
                                        audit.dup_amount_total += amt
                                        evt = AliasDuplicateEvent(
                                            scheme=scheme,
                                            msno=msno,
                                            report_date=date_iso,
                                            existing_source=existing["source"],
                                            incoming_source=source,
                                            existing_raw_loc=existing["raw_loc"],
                                            incoming_raw_loc=ident.raw_normalized,
                                            canonical_branch=existing["canonical_branch"],
                                            amount=amt,
                                        )
                                        audit.alias_resolutions.append(evt)
                                        return False
                                except Exception as err:
                                    logger.warning(
                                        f"Failed resolving sheet employee code '{comm_code}' during reconciliation: {err}"
                                    )

                    # Genuinely conflicting physical branch or physical vs digital conflict
                    msg = (
                        f"Ambiguous {scheme} transaction identity for MSNO={msno} on {date_iso}: "
                        f"existing location '{existing['raw_loc']}' (canonical={existing['canonical_branch']}, "
                        f"channel={existing.get('channel')}, source={existing['source']}) conflicts with incoming '{raw_loc2}' "
                        f"(canonical={canonical_branch}, channel={ident.channel}, source={source})."
                    )
                    logger.critical(msg)
                    if strict_conflicts:
                        raise AmbiguousTransactionIdentityError(
                            msg,
                            details={
                                "scheme": scheme,
                                "msno": msno,
                                "date": date_iso,
                                "existing_source": existing["source"],
                                "incoming_source": source,
                                "existing_raw_loc": existing["raw_loc"],
                                "incoming_raw_loc": raw_loc2,
                                "existing_canonical_branch": existing["canonical_branch"],
                                "incoming_canonical_branch": canonical_branch,
                                "existing_channel": existing.get("channel"),
                                "incoming_channel": ident.channel,
                                "existing_amount": existing["amount"],
                                "incoming_amount": amt,
                            },
                        )

            dedup_key = (msno, date_iso, canonical_branch, scheme)
            if dedup_key in seen_keys:
                audit.dups_count += 1
                audit.dup_amount_total += amt
                if existing and existing["raw_loc"] != ident.raw_normalized:
                    audit.alias_dups_count += 1
                    audit.alias_dup_amount_total += amt
                    evt = AliasDuplicateEvent(
                        scheme=scheme,
                        msno=msno,
                        report_date=date_iso,
                        existing_source=existing["source"],
                        incoming_source=source,
                        existing_raw_loc=existing["raw_loc"],
                        incoming_raw_loc=ident.raw_normalized,
                        canonical_branch=canonical_branch,
                        amount=amt,
                    )
                    audit.alias_resolutions.append(evt)
                    logger.warning(
                        f"Normalized cross-source {scheme} alias duplicate: MSNO={msno} ({date_iso}) "
                        f"existing='{existing['raw_loc']}' [{existing['source']}] vs "
                        f"incoming='{ident.raw_normalized}' [{source}] -> canonical='{canonical_branch}', "
                        f"amount=₹{amt:,.2f}"
                    )
                return False

            seen_keys.add(dedup_key)
            tx_index[tx_key] = {
                "canonical_branch": canonical_branch,
                "raw_loc": ident.raw_normalized,
                "channel": ident.channel,
                "amount": amt,
                "source": source,
                "combined_idx": len(combined),
            }

        combined.append(
            {
                "date": dt,
                "location2": ident.raw_normalized,
                "canonical_branch": canonical_branch,
                "channel": ident.channel,
                "is_known_branch": ident.is_known_branch,
                "amount": amt,
                "mobile": mobile,
                "msno": msno,
                "name": name,
            }
        )
        return True

    # Pass 1: Historical Google Sheet rows (strictly < target_date within target month/year)
    for r in sheet_rows:
        raw_dt = r[5] if len(r) > 5 else ""
        dt = parse_date_safe(raw_dt)
        if not dt or dt.year != target_date.year or dt.month != target_date.month or dt >= target_date:
            if (dt and dt > target_date) or not dt or (dt.year != target_date.year or dt.month != target_date.month):
                audit.excluded_count += 1
            continue

        raw_loc2 = str(r[6] if len(r) > 6 else "").strip().upper()
        msno = str(r[3] if len(r) > 3 else "").strip()
        cost_name = str(r[0] if len(r) > 0 else "").strip()
        comm_code = str(r[12] if len(r) > 12 else "").strip()
        effective_loc2 = _resolve_historical_digital_location(
            raw_loc2=raw_loc2,
            cost_name=cost_name,
            comm_code=comm_code,
            scheme=scheme,
            loc_resolver=loc_resolver,
            msno=msno,
            date_iso=dt.isoformat(),
        )

        accepted = _try_accept(
            dt=dt,
            raw_loc2=effective_loc2,
            amt=_parse_amount_safe(r[8] if len(r) > 8 else "0"),
            mobile=normalize_mobile(r[9] if len(r) > 9 else ""),
            msno=msno,
            name=str(r[4] if len(r) > 4 else ""),
            source="sheet_historical",
            cost_name=cost_name,
            comm_code=comm_code,
        )
        if accepted:
            audit.hist_count += 1

    # Pass 1B: Recovered Innervex historical records for missing prior dates (< target_date)
    if recovered_items:
        sortable_rec: List[Tuple[date, Dict[str, Any]]] = []
        for item in recovered_items:
            dt = parse_date_safe(item.get("SCHDATE"))
            if not dt or dt.year != target_date.year or dt.month != target_date.month or dt >= target_date:
                audit.excluded_count += 1
                continue
            if recovered_dates is not None and dt not in recovered_dates:
                continue
            sortable_rec.append((dt, item))
        sortable_rec.sort(key=lambda pair: pair[0])

        for dt, item in sortable_rec:
            loc_attr = loc_resolver.resolve(
                cost_name=item.get("COSTNAME"),
                comm_code=item.get("COMMCODE"),
                scheme_type=scheme.lower(),
            )
            accepted = _try_accept(
                dt=dt,
                raw_loc2=loc_attr.location_2.strip().upper(),
                amt=_parse_amount_safe(item.get("RECAMOUNT")),
                mobile=normalize_mobile(item.get("MOBILENO")),
                msno=str(item.get("MSNO") or "").strip(),
                name=str(item.get("NAME") or ""),
                source="innervex_recovered",
                cost_name=str(item.get("COSTNAME") or "").strip(),
                comm_code=str(item.get("COMMCODE") or "").strip(),
            )
            if accepted:
                audit.recovered_count += 1

    # Pass 2: Fresh Innervex JSON records (dt == target_date)
    for item in fresh_items:
        dt = parse_date_safe(item.get("SCHDATE"))
        if not dt or dt.year != target_date.year or dt.month != target_date.month or dt != target_date:
            audit.excluded_count += 1
            continue

        loc_attr = loc_resolver.resolve(
            cost_name=item.get("COSTNAME"),
            comm_code=item.get("COMMCODE"),
            scheme_type=scheme.lower(),
        )
        accepted = _try_accept(
            dt=dt,
            raw_loc2=loc_attr.location_2.strip().upper(),
            amt=_parse_amount_safe(item.get("RECAMOUNT")),
            mobile=normalize_mobile(item.get("MOBILENO")),
            msno=str(item.get("MSNO") or "").strip(),
            name=str(item.get("NAME") or ""),
            source="innervex_fresh",
            cost_name=str(item.get("COSTNAME") or "").strip(),
            comm_code=str(item.get("COMMCODE") or "").strip(),
        )
        if accepted:
            audit.fresh_count += 1

    # Pass 3: Fallback Google Sheet rows (dt == target_date)
    for r in sheet_rows:
        raw_dt = r[5] if len(r) > 5 else ""
        dt = parse_date_safe(raw_dt)
        if dt and dt.year == target_date.year and dt.month == target_date.month and dt == target_date:
            accepted = _try_accept(
                dt=dt,
                raw_loc2=(r[6] if len(r) > 6 else "").strip().upper(),
                amt=_parse_amount_safe(r[8] if len(r) > 8 else "0"),
                mobile=normalize_mobile(r[9] if len(r) > 9 else ""),
                msno=str(r[3] if len(r) > 3 else "").strip(),
                name=str(r[4] if len(r) > 4 else ""),
                source="sheet_fallback",
                cost_name=str(r[0] if len(r) > 0 else "").strip(),
                comm_code=str(r[12] if len(r) > 12 else "").strip(),
            )
            if accepted:
                audit.fallback_count += 1

    audit.accepted_count = len(combined)
    return combined, audit


def find_unmapped_enrollment_records(records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return any ingested enrollment records whose canonical branch is not recognized."""
    valid_targets = CANONICAL_PHYSICAL_BRANCH_CODES | {"ONLINE"}
    return [
        r for r in records
        if not r.get("is_known_branch", False) or r.get("canonical_branch") not in valid_targets
    ]

