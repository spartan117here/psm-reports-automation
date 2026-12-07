"""
Closed Member & Rejoining Report processing module and point-in-time matching engine.

Features:
1. Strict separation of run date and report cutoff date.
2. Enrollment cutoff enforcement: only enrollments with date <= report_date can match.
3. Preservation of established Google Sheets many-to-one matching policy for shared mobile numbers,
   with explicit detection and flagging of ambiguous shared-phone matches for audit review.
4. Robust date parsing across all formats (%Y-%m-%d, %d/%m/%Y, %d-%m-%Y, %d/%m/%y, %d-%m-%y),
   rejecting invalid or future-dated records so they cannot silently produce incorrect matches.
5. Generation of all three report tables:
   - Table 1: Main Rejoining Table (Closed Count, Rejoin SS, Rejoin SV, Total Rejoin, Rejoin %)
   - Table 2: Closed Weight Table (Closed Weight, Rejoin SS Weight, Rejoin SV Weight)
   - Table 3: Closed Count Table by Scheme
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import json
import logging
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Set, Tuple
from pydantic import BaseModel, Field

logger = logging.getLogger("pothys_reporting")

# Canonical showroom mappings
SHOWROOM_MAPPING: Dict[str, str] = {
    "TVC": "TVM",
    "TVM": "TVM",
    "TRIVANDRUM": "TVM",
    "PAD": "PADI",
    "PADI": "PADI",
    "CPT": "CPT",
    "CHROMEPET": "CPT",
    "TVL": "TVL",
    "TIRUNELVELI": "TVL",
    "NELLAI": "TVL",
    "TPJ": "TPJ",
    "TRICHY": "TPJ",
    "TRI": "TPJ",
    "CBE": "CBE",
    "COIMBATORE": "CBE",
    "SLM": "SLM",
    "SALEM": "SLM",
    "PNM": "PNM",
    "POONAMALLEE": "PNM",
    "KPM": "KPM",
    "KANCHI": "KPM",
    "KANCHEEPURAM": "KPM",
    "NGL": "NGL",
    "NAGERCOIL": "NGL",
    "NAGARKOVIL": "NGL",
}

SHOWROOM_CANONICAL: Dict[str, str] = SHOWROOM_MAPPING

DEFAULT_PHYSICAL_SHOWROOMS: List[str] = [
    "TVL", "CPT", "TVM", "TPJ", "CBE", "SLM", "PNM", "PADI", "KPM", "NGL"
]

KNOWN_DIGITAL_SHOWROOMS: Set[str] = {"APP", "ECOM", "HAPP", "EXP01", "EXP02"}

# Dynamic configuration loader to support adding showrooms via config/mappings.yaml
try:
    import yaml
    _cfg_path = Path("config/mappings.yaml")
    if _cfg_path.is_file():
        with open(_cfg_path, "r", encoding="utf-8") as _f:
            _raw_yaml = yaml.safe_load(_f) or {}
            if "showroom_canonical" in _raw_yaml and isinstance(_raw_yaml["showroom_canonical"], dict):
                for _k, _v in _raw_yaml["showroom_canonical"].items():
                    SHOWROOM_MAPPING[str(_k).strip().upper()] = str(_v).strip().upper()
            if "physical_showrooms" in _raw_yaml and isinstance(_raw_yaml["physical_showrooms"], list):
                DEFAULT_PHYSICAL_SHOWROOMS = [str(_s).strip().upper() for _s in _raw_yaml["physical_showrooms"]]
            if "digital_channels" in _raw_yaml and isinstance(_raw_yaml["digital_channels"], list):
                KNOWN_DIGITAL_SHOWROOMS = {str(_s).strip().upper() for _s in _raw_yaml["digital_channels"]}
except Exception:
    pass



def normalize_mobile(val: Any) -> str:
    """Normalize mobile number by extracting the last 10 digits."""
    if not val:
        return ""
    s = str(val).strip()
    digits = re.sub(r"\D", "", s)
    if digits.startswith("91") and len(digits) == 12:
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    return digits[-10:] if len(digits) >= 10 else digits


def parse_date_safe(val: Any) -> Optional[date]:
    """
    Safely parse date values across supported representations.
    Returns None if date is invalid or unparseable.
    """
    if val is None or val == "":
        return None
    if isinstance(val, date) and not isinstance(val, datetime):
        return val
    if isinstance(val, datetime):
        return val.date()

    s = str(val).strip()
    date_part = s.split("T")[0].split(" ")[0].strip()

    for fmt in (
        "%Y-%m-%d",
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%d/%m/%y",
        "%d-%m-%y",
        "%d.%m.%Y",
        "%d.%m.%y",
        "%m/%d/%Y",
        "%m-%d-%Y",
        "%m/%d/%y",
    ):
        try:
            return datetime.strptime(date_part, fmt).date()
        except ValueError:
            continue
    return None


def map_showroom_label(val: Any) -> str:
    """Map raw showroom code or name to canonical summary table label."""
    if not val:
        return ""
    code = str(val).strip().upper()
    return SHOWROOM_MAPPING.get(code, code)


def normalize_scheme_type(val: Any) -> str:
    """Normalize scheme name into SS (Subhiksham) or SV (Viruksham)."""
    s = str(val or "").strip().upper()
    if "VIRUKSHAM" in s or s.startswith("SV"):
        return "SV"
    return "SS"


@dataclass
class ClosingIngestionMetrics:
    """Audit metrics for closing records ingestion, strict date isolation, and deduplication."""
    reporting_date: str
    historical_date_range: str
    target_day_range: str
    sheet_source_rows: int
    innervex_source_rows: int
    intra_source_duplicates: int
    inter_source_duplicates: int
    total_duplicates_reconciled: int
    records_excluded_by_date: int
    business_conflicts_detected: int
    final_accepted_records: int
    recovered_dates_count: int = 0
    recovered_dates: List[str] = Field(default_factory=list)
    verified_zero_record_dates: List[str] = Field(default_factory=list)
    unverified_dates: List[str] = Field(default_factory=list)


class DateVerificationStatus(BaseModel):
    """Verification status for an individual date in Closing Scheme coverage."""
    date: date
    status: str  # "FETCHED_WITH_RECORDS", "VERIFIED_ZERO_RECORDS", "FAILED_UNVERIFIED", "COVERED_IN_SHEET"
    record_count: int = 0
    error_message: Optional[str] = None
    source: str = "INNERVEX_API"


_LAST_CLOSING_METRICS: Optional[ClosingIngestionMetrics] = None


def get_last_closing_ingestion_metrics() -> Optional[ClosingIngestionMetrics]:
    """Retrieve audit metrics from the most recent closing ingestion execution."""
    return _LAST_CLOSING_METRICS


class ClosingRecordList(list):
    """Subclass of list with attached closing ingestion metrics."""
    metrics: Optional[ClosingIngestionMetrics] = None


def combine_closing_records(
    sheet_records: List[Any],
    innervex_records: List[Dict[str, Any]],
    target_date: date,
    log_audit: bool = True,
) -> ClosingRecordList:
    """
    Combines historical Google Sheet closing records with fresh Innervex closing records
    enforcing strict date isolation, normalized ISO date deduplication, scheme classification,
    and zero double-counting.

    Rules:
    1. Historical Google Sheet records strictly earlier than target_date (< target_date)
       within the reporting month are added first.
    2. Fresh target-date records from Innervex API (== target_date) are added.
    3. Any target-date records already in the Google Sheet (== target_date) are included
       only if not already present in the Innervex dataset (fallback protection).
    4. Records from outside the reporting month or future dates (> target_date) are excluded.
    5. Deduplication key: (passbook, ISO date, canonical showroom, scheme type).
    6. Business conflicts (e.g. conflicting weights for same identity) are logged and audited.
    """
    global _LAST_CLOSING_METRICS

    combined_closing: List[List[Any]] = []
    seen_records: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}

    intra_source_dups = 0
    inter_source_dups = 0
    excluded_by_date = 0
    conflicts_detected = 0

    min_hist_dt: Optional[date] = None
    max_hist_dt: Optional[date] = None

    # 1. Historical records strictly earlier than target_date (< target_date) from Google Sheet
    for r in sheet_records:
        if isinstance(r, (list, tuple)):
            raw_dt = r[0] if len(r) > 0 else ""
            raw_pb = r[2] if len(r) > 2 else ""
            raw_sh = r[7] if len(r) > 7 else ""
            raw_sch = r[4] if len(r) > 4 else ""
            raw_wt = r[5] if len(r) > 5 else "0"
            raw_name = r[1] if len(r) > 1 else ""
            row_arr = list(r)
        elif isinstance(r, dict):
            raw_dt = r.get("DOCDATE") or r.get("docdate") or r.get("date") or ""
            raw_pb = r.get("PASSBOOK") or r.get("passbook") or ""
            raw_sh = r.get("SHOWROOM") or r.get("showroom") or r.get("costname") or ""
            raw_sch = r.get("SCHEMENAME") or r.get("schemename") or ""
            raw_wt = r.get("WEIGHT") or r.get("weight") or "0"
            raw_name = r.get("NAME") or r.get("name") or ""
            row_arr = [
                str(raw_dt),
                str(raw_name),
                str(raw_pb).strip(),
                str(r.get("MOBILE") or r.get("mobile") or ""),
                str(raw_sch),
                str(raw_wt),
                str(r.get("STATUS") or r.get("status") or ""),
                str(raw_sh),
            ]
        else:
            continue

        dt_obj = parse_date_safe(raw_dt)
        if not dt_obj:
            excluded_by_date += 1
            continue

        # Strictly inside reporting month
        if dt_obj.year != target_date.year or dt_obj.month != target_date.month:
            excluded_by_date += 1
            continue

        if dt_obj > target_date:
            excluded_by_date += 1
            continue

        if dt_obj < target_date:
            pb = str(raw_pb).strip()
            sh = map_showroom_label(raw_sh)
            sch = normalize_scheme_type(raw_sch)
            dt_iso = dt_obj.isoformat()
            key = (pb, dt_iso, sh, sch)

            if min_hist_dt is None or dt_obj < min_hist_dt:
                min_hist_dt = dt_obj
            if max_hist_dt is None or dt_obj > max_hist_dt:
                max_hist_dt = dt_obj

            try:
                wt_val = float(str(raw_wt).replace(",", "").strip() or 0.0)
            except (ValueError, TypeError):
                wt_val = 0.0

            if pb:
                if key in seen_records:
                    intra_source_dups += 1
                    if abs(seen_records[key]["weight"] - wt_val) > 0.01:
                        conflicts_detected += 1
                        logger.warning(f"Business conflict in historical sheet for {key}: weight {seen_records[key]['weight']} vs {wt_val}")
                    continue
                seen_records[key] = {"weight": wt_val, "source": "GOOGLE_SHEETS", "name": raw_name}

            combined_closing.append(row_arr)

    # 2. Fresh target-date and recovered historical records from Innervex API (<= target_date)
    for row in innervex_records:
        if not isinstance(row, dict):
            continue
        raw_dt = row.get("DOCDATE") or row.get("docdate") or row.get("date") or ""
        dt_obj = parse_date_safe(raw_dt)
        if not dt_obj or dt_obj.year != target_date.year or dt_obj.month != target_date.month or dt_obj > target_date:
            excluded_by_date += 1
            continue

        pb = str(row.get("PASSBOOK") or row.get("passbook") or "").strip()
        raw_sh = str(row.get("SHOWROOM") or row.get("showroom") or row.get("costname") or "").strip()
        raw_sch = str(row.get("SCHEMENAME") or row.get("schemename") or "")
        raw_wt = row.get("WEIGHT") or row.get("weight") or "0"
        raw_name = str(row.get("NAME") or row.get("name") or "")

        sh = map_showroom_label(raw_sh)
        sch = normalize_scheme_type(raw_sch)
        dt_iso = dt_obj.isoformat()
        key = (pb, dt_iso, sh, sch)

        try:
            wt_val = float(str(raw_wt).replace(",", "").strip() or 0.0)
        except (ValueError, TypeError):
            wt_val = 0.0

        if pb:
            if key in seen_records:
                prev_src = seen_records[key]["source"]
                if prev_src == "INNERVEX_API":
                    intra_source_dups += 1
                else:
                    inter_source_dups += 1
                if abs(seen_records[key]["weight"] - wt_val) > 0.01:
                    conflicts_detected += 1
                    logger.warning(f"Business conflict for {key}: {prev_src} weight {seen_records[key]['weight']} vs Innervex {wt_val}")
                continue
            seen_records[key] = {"weight": wt_val, "source": "INNERVEX_API", "name": raw_name}

        row_arr = [
            str(raw_dt),
            raw_name,
            pb,
            str(row.get("MOBILE") or row.get("mobile") or ""),
            str(raw_sch),
            str(raw_wt),
            str(row.get("STATUS") or row.get("status") or ""),
            raw_sh,
        ]
        combined_closing.append(row_arr)

    # 3. Fallback for target-date records already in Google Sheet (== target_date)
    for r in sheet_records:
        if isinstance(r, (list, tuple)):
            raw_dt = r[0] if len(r) > 0 else ""
            raw_pb = r[2] if len(r) > 2 else ""
            raw_sh = r[7] if len(r) > 7 else ""
            raw_sch = r[4] if len(r) > 4 else ""
            raw_wt = r[5] if len(r) > 5 else "0"
            raw_name = r[1] if len(r) > 1 else ""
            row_arr = list(r)
        elif isinstance(r, dict):
            raw_dt = r.get("DOCDATE") or r.get("docdate") or r.get("date") or ""
            raw_pb = r.get("PASSBOOK") or r.get("passbook") or ""
            raw_sh = r.get("SHOWROOM") or r.get("showroom") or r.get("costname") or ""
            raw_sch = r.get("SCHEMENAME") or r.get("schemename") or ""
            raw_wt = r.get("WEIGHT") or r.get("weight") or "0"
            raw_name = r.get("NAME") or r.get("name") or ""
            row_arr = [
                str(raw_dt),
                str(raw_name),
                str(raw_pb).strip(),
                str(r.get("MOBILE") or r.get("mobile") or ""),
                str(raw_sch),
                str(raw_wt),
                str(r.get("STATUS") or r.get("status") or ""),
                str(raw_sh),
            ]
        else:
            continue

        dt_obj = parse_date_safe(raw_dt)
        if dt_obj and dt_obj.year == target_date.year and dt_obj.month == target_date.month and dt_obj == target_date:
            pb = str(raw_pb).strip()
            sh = map_showroom_label(raw_sh)
            sch = normalize_scheme_type(raw_sch)
            dt_iso = dt_obj.isoformat()
            key = (pb, dt_iso, sh, sch)

            try:
                wt_val = float(str(raw_wt).replace(",", "").strip() or 0.0)
            except (ValueError, TypeError):
                wt_val = 0.0

            if pb:
                if key in seen_records:
                    inter_source_dups += 1
                    if abs(seen_records[key]["weight"] - wt_val) > 0.01:
                        conflicts_detected += 1
                        logger.warning(f"Business conflict for {key}: Innervex weight {seen_records[key]['weight']} vs Sheet fallback {wt_val}")
                    continue
                seen_records[key] = {"weight": wt_val, "source": "GOOGLE_SHEETS", "name": raw_name}

            combined_closing.append(row_arr)

    hist_range_str = f"{min_hist_dt.isoformat()} to {max_hist_dt.isoformat()}" if (min_hist_dt and max_hist_dt) else "None"
    total_dups = intra_source_dups + inter_source_dups

    metrics = ClosingIngestionMetrics(
        reporting_date=target_date.isoformat(),
        historical_date_range=hist_range_str,
        target_day_range=target_date.isoformat(),
        sheet_source_rows=len(sheet_records),
        innervex_source_rows=len(innervex_records),
        intra_source_duplicates=intra_source_dups,
        inter_source_duplicates=inter_source_dups,
        total_duplicates_reconciled=total_dups,
        records_excluded_by_date=excluded_by_date,
        business_conflicts_detected=conflicts_detected,
        final_accepted_records=len(combined_closing),
    )
    _LAST_CLOSING_METRICS = metrics

    if log_audit:
        logger.info(
            f"[Closing Deduplication Audit] Date: {metrics.reporting_date} | Historical: {metrics.historical_date_range} | "
            f"Sheet: {metrics.sheet_source_rows:,} | Innervex: {metrics.innervex_source_rows:,} | "
            f"Dups Reconciled: {metrics.total_duplicates_reconciled:,} (Intra: {metrics.intra_source_duplicates}, Inter: {metrics.inter_source_duplicates}) | "
            f"Excluded: {metrics.records_excluded_by_date:,} | Accepted: {metrics.final_accepted_records:,}"
        )

    # Return ClosingRecordList with metrics attached
    result = ClosingRecordList(combined_closing)
    result.metrics = metrics
    return result


def detect_closing_date_gaps(
    sheet_records: List[Any],
    target_date: date,
    month_start: Optional[date] = None,
) -> List[date]:
    """
    Identifies calendar dates within the reporting month strictly prior to target_date
    (< target_date) that are not covered in the historical Google Sheet records.
    Returns a sorted list of missing dates that must be recovered from Innervex.
    """
    if month_start is None:
        month_start = date(target_date.year, target_date.month, 1)

    sheet_dates: Set[date] = set()
    for r in sheet_records:
        if isinstance(r, (list, tuple)):
            raw_dt = r[0] if len(r) > 0 else ""
        elif isinstance(r, dict):
            raw_dt = r.get("DOCDATE") or r.get("docdate") or r.get("date") or ""
        else:
            continue
        dt = parse_date_safe(raw_dt)
        if dt and dt.year == target_date.year and dt.month == target_date.month and dt <= target_date:
            sheet_dates.add(dt)

    missing_dates: List[date] = []
    curr = month_start
    while curr < target_date:
        if curr not in sheet_dates:
            missing_dates.append(curr)
        curr += timedelta(days=1)

    return sorted(missing_dates)


def fetch_closing_records_for_date(
    target_date: date,
    config_bundle: Any,
    client: Optional[Any] = None,
    force_download: bool = False,
    cache_dir: Optional[Path] = None,
) -> Tuple[List[Dict[str, Any]], DateVerificationStatus]:
    """
    Retrieve raw closing records for a single date with date-specific filter.
    Checks local cache if available and not force_download.
    Classifies date verification into:
      - FETCHED_WITH_RECORDS (record_count > 0)
      - VERIFIED_ZERO_RECORDS (record_count == 0)
      - FAILED_UNVERIFIED (error on fetch)
    """
    # 1. Check local cache
    if cache_dir:
        day_dir = Path(cache_dir) / str(target_date.year) / f"{target_date.month:02d}" / f"{target_date.day:02d}"
        cache_file = day_dir / f"close_{target_date.day:02d}_data.json"
        meta_file = day_dir / f"close_{target_date.day:02d}_data.meta.json"
        if not force_download and cache_file.is_file():
            try:
                if cache_file.stat().st_size == 0:
                    raise ValueError("Cache file is 0 bytes")
                with open(cache_file, "r", encoding="utf-8") as f:
                    cached_data = json.load(f)
                if isinstance(cached_data, list):
                    is_valid = True
                    if len(cached_data) == 0:
                        # Require verified sidecar metadata for empty caches when present or detect incomplete stub
                        if meta_file.is_file():
                            meta = json.loads(meta_file.read_text(encoding="utf-8"))
                            if not (
                                isinstance(meta, dict)
                                and meta.get("verified") is True
                                and meta.get("date") == target_date.isoformat()
                                and int(meta.get("record_count", -1)) == 0
                            ):
                                is_valid = False
                        else:
                            logger.warning(f"Empty closing cache {cache_file} lacks verified zero-record sidecar; re-fetching.")
                            is_valid = False
                    for entry in cached_data:
                        if not isinstance(entry, dict):
                            is_valid = False
                            break
                        raw_dt = entry.get("DOCDATE") or entry.get("docdate") or entry.get("date") or ""
                        dt_obj = parse_date_safe(raw_dt)
                        if not dt_obj or dt_obj != target_date:
                            logger.warning(f"Cache entry date mismatch in {cache_file}: {dt_obj} != {target_date}")
                            is_valid = False
                            break
                    if is_valid:
                        st = "FETCHED_WITH_RECORDS" if len(cached_data) > 0 else "VERIFIED_ZERO_RECORDS"
                        return cached_data, DateVerificationStatus(
                            date=target_date,
                            status=st,
                            record_count=len(cached_data),
                            source="LOCAL_CACHE",
                        )
                    else:
                        logger.warning(f"Cache validation failed for {cache_file}; falling back to Innervex API.")
            except Exception as e:
                logger.warning(f"Failed to read cache {cache_file}: {e}")

    # 2. Query Innervex API
    try:
        if client is None:
            import requests
            from app.innervex.auth import InnervexAuthenticator
            from app.innervex.client import InnervexClient
            session = requests.Session()
            if hasattr(config_bundle, "innervex"):
                session.headers.update(config_bundle.innervex.default_headers)
                authenticator = InnervexAuthenticator(config_bundle.innervex)
                login_res = authenticator.login(session=session)
                if not login_res.authenticated:
                    return [], DateVerificationStatus(
                        date=target_date,
                        status="FAILED_UNVERIFIED",
                        error_message="Innervex authentication failed",
                        source="INNERVEX_API",
                    )
                client = InnervexClient(config_bundle.innervex, auth_strategy=authenticator)
                client.session = session
            else:
                return [], DateVerificationStatus(
                    date=target_date,
                    status="FAILED_UNVERIFIED",
                    error_message="Missing Innervex configuration in bundle",
                    source="INNERVEX_API",
                )

        date_str = target_date.strftime("%Y-%m-%d")
        from app.reporting.closing import REQUIRED_ACTIVE_SCHEMES, STATUS_FILTER_OPTIONS
        quote_list = lambda items: ",".join(f"'{x}'" for x in items)
        showrooms = getattr(getattr(config_bundle, "mappings", None), "showroom_codes", None) or []
        form_data = {
            "Action": "loadData",
            "fromDate": date_str,
            "toDate": date_str,
            "bpCode": "",
            "mobile": "",
            "Export": "EXPORT",
            "Scheme": quote_list(REQUIRED_ACTIVE_SCHEMES),
            "showRoom": quote_list(showrooms),
            "ReportType": "SCHEME CLOSING REPORT",
            "Type": "SALES",
            "status": quote_list(STATUS_FILTER_OPTIONS),
        }
        resp = client.post_report("/SchemeClosingReport", form_data)
        records = resp.data if hasattr(resp, "data") and isinstance(resp.data, list) else []

        # Strictly filter to target_date before saving atomically
        records = [
            r for r in records
            if isinstance(r, dict)
            and parse_date_safe(r.get("DOCDATE") or r.get("docdate") or r.get("date")) in (None, target_date)
        ]

        # Save to cache atomically if cache_dir provided
        if cache_dir:
            day_dir = Path(cache_dir) / str(target_date.year) / f"{target_date.month:02d}" / f"{target_date.day:02d}"
            day_dir.mkdir(parents=True, exist_ok=True)
            cache_file = day_dir / f"close_{target_date.day:02d}_data.json"
            meta_file = day_dir / f"close_{target_date.day:02d}_data.meta.json"
            tmp_data = cache_file.with_name(f"{cache_file.name}.tmp.{os.getpid()}")
            with open(tmp_data, "w", encoding="utf-8") as f:
                json.dump(records, f, indent=2)
                f.flush()
            os.replace(str(tmp_data), str(cache_file))
            tmp_meta = meta_file.with_name(f"{meta_file.name}.tmp.{os.getpid()}")
            with open(tmp_meta, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "prefix": "close",
                        "date": target_date.isoformat(),
                        "verified": True,
                        "record_count": len(records),
                        "source": "INNERVEX_API",
                    },
                    f,
                    indent=2,
                )
                f.flush()
            os.replace(str(tmp_meta), str(meta_file))

        st = "FETCHED_WITH_RECORDS" if len(records) > 0 else "VERIFIED_ZERO_RECORDS"
        return records, DateVerificationStatus(
            date=target_date,
            status=st,
            record_count=len(records),
            source="INNERVEX_API",
        )
    except Exception as e:
        logger.error(f"Failed to fetch closing records for {target_date.isoformat()}: {e}")
        return [], DateVerificationStatus(
            date=target_date,
            status="FAILED_UNVERIFIED",
            error_message=str(e),
            source="INNERVEX_API",
        )


def recover_missing_closing_dates(
    missing_dates: List[date],
    config_bundle: Any,
    client: Optional[Any] = None,
    force_download: bool = False,
    cache_dir: Optional[Path] = None,
) -> Tuple[List[Dict[str, Any]], Dict[date, DateVerificationStatus]]:
    """
    Recovers all missing historical closing dates from Innervex.
    Returns (recovered_records, verification_statuses).
    """
    all_recovered: List[Dict[str, Any]] = []
    statuses: Dict[date, DateVerificationStatus] = {}

    for d in missing_dates:
        recs, st = fetch_closing_records_for_date(
            target_date=d,
            config_bundle=config_bundle,
            client=client,
            force_download=force_download,
            cache_dir=cache_dir,
        )
        statuses[d] = st
        if recs:
            all_recovered.extend(recs)

    return all_recovered, statuses


def validate_closing_date_coverage(
    expected_dates: List[date],
    verification_statuses: Dict[date, DateVerificationStatus],
) -> List[str]:
    """
    Validates that every expected date in the reporting range has been checked and verified.
    Returns a list of error messages for any unverified dates.
    """
    errors: List[str] = []
    for d in expected_dates:
        st = verification_statuses.get(d)
        if not st:
            errors.append(f"Date {d.isoformat()} was not checked or verified in historical coverage.")
        elif st.status == "FAILED_UNVERIFIED":
            errors.append(f"Date {d.isoformat()} verification failed: {st.error_message or 'Unknown error'}")
    return errors



class RejoiningRow(BaseModel):
    """Calculated rejoining metrics for a showroom."""
    showroom: str
    closed_count: int = Field(ge=0, description="Total closed accounts")
    rejoin_ss: int = Field(ge=0, description="Rejoined under Subhiksham")
    rejoin_sv: int = Field(ge=0, description="Rejoined under Viruksham")
    total_rejoin: int = Field(default=0, description="Calculated: rejoin_ss + rejoin_sv")
    rejoin_percentage: float = Field(default=0.0, description="Calculated: total_rejoin / closed_count * 100")


class RejoiningWeightRow(BaseModel):
    """Calculated weight rejoining metrics for a showroom."""
    showroom: str
    closed_weight: float = Field(default=0.0, description="Total closed weight in grams")
    rejoin_ss_weight: float = Field(default=0.0, description="Subhiksham rejoining weight")
    rejoin_sv_weight: float = Field(default=0.0, description="Viruksham rejoining weight")
    total_rejoin_weight: float = Field(default=0.0, description="Total rejoining weight")
    rejoin_weight_percentage: float = Field(default=0.0, description="Rejoining weight %")


class RejoiningSchemeRow(BaseModel):
    """Closed count breakdown by scheme for a showroom."""
    showroom: str
    scheme_counts: Dict[str, int] = Field(default_factory=dict)
    total_count: int = 0


class RejoiningMatchAudit(BaseModel):
    """Audit record for an individual rejoining match."""
    closed_row_index: int
    showroom: str
    closed_date: date
    customer_name: str
    passbook: str
    mobile: str
    matched_scheme: str
    enrollment_date: date
    enrollment_branch: str
    enrollment_amount: float = 0.0
    msno: str = ""
    is_ambiguous_shared_phone: bool = False
    matching_rule: str = "PHONE_EXACT_LOOKUP"


class RejoiningCalculator:
    """Calculates Total Rejoin and Rejoin % for closed member reports."""

    @staticmethod
    def calculate_row(showroom: str, closed: int, rejoin_ss: int, rejoin_sv: int) -> RejoiningRow:
        """
        Compute rejoining metrics for a given showroom.

        Formulas:
            TOTAL REJOIN = REJOIN SS + REJOIN SV
            REJOIN % = TOTAL REJOIN / CLOSED
        """
        total = rejoin_ss + rejoin_sv
        pct = (total / closed * 100.0) if closed > 0 else 0.0

        return RejoiningRow(
            showroom=showroom,
            closed_count=closed,
            rejoin_ss=rejoin_ss,
            rejoin_sv=rejoin_sv,
            total_rejoin=total,
            rejoin_percentage=round(pct, 2),
        )

    @staticmethod
    def compute_summary(rows: List[RejoiningRow]) -> RejoiningRow:
        """Compute grand total summary row across all showrooms."""
        tot_closed = sum(r.closed_count for r in rows)
        tot_ss = sum(r.rejoin_ss for r in rows)
        tot_sv = sum(r.rejoin_sv for r in rows)
        tot_rejoin = tot_ss + tot_sv
        rejoin_pct = (tot_rejoin / tot_closed * 100.0) if tot_closed > 0 else 0.0

        return RejoiningRow(
            showroom="TOTAL",
            closed_count=tot_closed,
            rejoin_ss=tot_ss,
            rejoin_sv=tot_sv,
            total_rejoin=tot_rejoin,
            rejoin_percentage=round(rejoin_pct, 2),
        )


class RejoiningReportResult(BaseModel):
    """Consolidated outcome of the Rejoining calculation pipeline."""
    report_date: date
    mode: str = "daily"
    snapshot_id: Optional[str] = None
    snapshot_hash: Optional[str] = None
    table1_rows: List[RejoiningRow]
    table1_summary: RejoiningRow
    table2_weight_rows: List[RejoiningWeightRow]
    table2_summary: RejoiningWeightRow
    table3_scheme_rows: List[RejoiningSchemeRow]
    table3_summary: Dict[str, int]
    matches: List[RejoiningMatchAudit] = Field(default_factory=list)
    ambiguous_shared_phone_matches: List[RejoiningMatchAudit] = Field(default_factory=list)
    total_closed_count: int
    total_closed_weight: float
    total_rejoin_ss: int
    total_rejoin_sv: int
    total_rejoin_count: int
    overall_rejoin_percentage: float
    unresolved_showrooms: List[str] = Field(default_factory=list)
    unresolved_physical_showrooms: List[str] = Field(default_factory=list)
    invalid_date_records_count: int = 0
    excluded_future_records_count: int = 0


class RejoiningMatchingEngine:
    """
    Point-in-time closed member rejoining attribution engine.

    Guarantees:
    - Pure historical isolation: only enrollments with date <= cutoff_date are considered.
    - Strict month-boundary enforcement: only records within the reporting month are evaluated.
    - Two explicit modes:
      * 'daily' (default): strictly enforces cl["docdate"] <= cutoff_date for historical backfills.
      * 'month_to_date': evaluates all verified closures within the target month tab,
        accurately reproducing the Google Sheets monthly Pivot Table for daily operational runs.
    - Zero retroactive mutation: appending future data never affects earlier snapshots.
    - Shared phone transparency: flags ambiguous many-to-one matches for audit.
    - Full three-table reconciliation.
    """

    def __init__(
        self,
        cutoff_date: date,
        showrooms: Optional[List[str]] = None,
        require_enrollment_after_closure: bool = False,
        mode: str = "daily",
        filter_closed_by_cutoff: Optional[bool] = None,
        snapshot_id: Optional[str] = None,
        snapshot_hash: Optional[str] = None,
    ):
        self.cutoff_date = cutoff_date
        self.showrooms = list(showrooms or DEFAULT_PHYSICAL_SHOWROOMS)
        self.require_enrollment_after_closure = require_enrollment_after_closure
        if filter_closed_by_cutoff is not None:
            self.mode = "daily" if filter_closed_by_cutoff else "month_to_date"
        else:
            norm_mode = mode.lower().strip()
            if norm_mode not in ("daily", "month_to_date"):
                raise ValueError(f"Invalid mode '{mode}': must be 'daily' or 'month_to_date'")
            self.mode = norm_mode
        self.snapshot_id = snapshot_id
        self.snapshot_hash = snapshot_hash

    def _extract_closed_record(self, raw: Any, index: int) -> Optional[Dict[str, Any]]:
        """Normalize dict or list into standardized closed record dict."""
        if isinstance(raw, dict):
            raw_date = raw.get("DOCDATE") or raw.get("docdate") or raw.get("date")
            name = str(raw.get("NAME") or raw.get("name") or "").strip()
            passbook = str(raw.get("PASSBOOK") or raw.get("passbook") or "").strip()
            mobile = str(raw.get("MOBILE") or raw.get("mobile") or "").strip()
            scheme = str(raw.get("SCHEMENAME") or raw.get("schemename") or raw.get("scheme") or "").strip()
            raw_weight = raw.get("WEIGHT") or raw.get("weight") or 0.0
            status = str(raw.get("STATUS") or raw.get("status") or "").strip()
            sh = str(raw.get("SHOWROOM") or raw.get("showroom") or raw.get("costname") or "").strip()
        elif isinstance(raw, (list, tuple)):
            # Fallback for Google Sheet row format
            # Row format A:J -> 0:DOCDATE, 1:NAME, 2:PASSBOOK, 3:MOBILE, 4:SCHEME, 5:WEIGHT, 6:STATUS, 7:SHOWROOM
            raw_date = raw[0] if len(raw) > 0 else None
            name = str(raw[1]).strip() if len(raw) > 1 else ""
            passbook = str(raw[2]).strip() if len(raw) > 2 else ""
            mobile = str(raw[3]).strip() if len(raw) > 3 else ""
            scheme = str(raw[4]).strip() if len(raw) > 4 else ""
            raw_weight = raw[5] if len(raw) > 5 else 0.0
            status = str(raw[6]).strip() if len(raw) > 6 else ""
            sh = str(raw[7]).strip() if len(raw) > 7 else ""
        else:
            return None

        dt = parse_date_safe(raw_date)
        if not dt:
            return None

        try:
            weight = float(str(raw_weight).replace(",", "").strip() or 0.0)
        except (ValueError, TypeError):
            weight = 0.0

        canon_sh = map_showroom_label(sh)

        return {
            "index": index,
            "docdate": dt,
            "name": name,
            "passbook": passbook,
            "mobile": normalize_mobile(mobile),
            "scheme": scheme,
            "weight": weight,
            "status": status,
            "raw_showroom": sh,
            "showroom": canon_sh,
        }

    def _extract_enrollment_record(self, raw: Any, default_scheme: str = "SS") -> Optional[Dict[str, Any]]:
        """Normalize enrollment record from dict, CleanedRecord, or list."""
        if hasattr(raw, "SCHDATE"):  # CleanedRecord model
            dt = parse_date_safe(raw.SCHDATE)
            mob = normalize_mobile(raw.MOBILENO)
            amt = float(raw.RECAMOUNT or 0.0)
            sh = map_showroom_label(raw.LOCATION_2 or raw.COSTNAME or "")
            sch = str(raw.SCHEME or default_scheme)
            msno = str(raw.MSNO or "")
            name = str(raw.NAME or "")
        elif isinstance(raw, dict):
            dt = parse_date_safe(raw.get("SCHDATE") or raw.get("schdate") or raw.get("date"))
            mob = normalize_mobile(raw.get("MOBILENO") or raw.get("mobileno") or raw.get("mobile"))
            amt = float(raw.get("RECAMOUNT") or raw.get("recamount") or raw.get("amount") or 0.0)
            sh = map_showroom_label(raw.get("LOCATION_2") or raw.get("COSTNAME") or raw.get("showroom") or "")
            sch = str(raw.get("SCHEME") or raw.get("scheme") or default_scheme)
            msno = str(raw.get("MSNO") or raw.get("msno") or "")
            name = str(raw.get("NAME") or raw.get("name") or "")
        elif isinstance(raw, (list, tuple)):
            # Google Sheet row format for SS / SV tab
            # e.g. SS - Oct: col 3: MSNO, col 4: NAME, col 5: SCHDATE, col 6: LOC2, col 8: AMT, col 9: MOBILENO, col 10: SCHEME
            mob = normalize_mobile(raw[9]) if len(raw) > 9 else ""
            dt = parse_date_safe(raw[5]) if len(raw) > 5 else None
            sh = map_showroom_label(raw[6]) if len(raw) > 6 else ""
            amt = float(str(raw[8]).replace(",", "").strip() or 0.0) if len(raw) > 8 else 0.0
            sch = str(raw[10]).strip() if len(raw) > 10 else default_scheme
            msno = str(raw[3]).strip() if len(raw) > 3 else ""
            name = str(raw[4]).strip() if len(raw) > 4 else ""
        else:
            return None

        if not dt or not mob:
            return None

        return {
            "schdate": dt,
            "mobile": mob,
            "showroom": sh,
            "amount": amt,
            "scheme": sch,
            "msno": msno,
            "name": name,
        }

    def process(
        self,
        closed_records: List[Any],
        ss_enrollments: List[Any],
        sv_enrollments: Optional[List[Any]] = None,
    ) -> RejoiningReportResult:
        """
        Execute point-in-time matching and compute all three report tables.
        """
        sv_enrollments = sv_enrollments or []

        # 1. Index eligible enrollments strictly <= cutoff_date
        eligible_ss_by_mobile = defaultdict(list)
        eligible_sv_by_mobile = defaultdict(list)
        excluded_future_count = 0

        for r in ss_enrollments:
            enr = self._extract_enrollment_record(r, default_scheme="SS")
            if not enr:
                continue
            if enr["schdate"] <= self.cutoff_date:
                eligible_ss_by_mobile[enr["mobile"]].append(enr)
            else:
                excluded_future_count += 1

        for r in sv_enrollments:
            enr = self._extract_enrollment_record(r, default_scheme="SV")
            if not enr:
                continue
            if enr["schdate"] <= self.cutoff_date:
                eligible_sv_by_mobile[enr["mobile"]].append(enr)
            else:
                excluded_future_count += 1

        # 2. Extract and filter closed records strictly <= cutoff_date
        eligible_closed: List[Dict[str, Any]] = []
        invalid_date_count = 0
        unresolved_showrooms_set: Set[str] = set()
        unresolved_physical_showrooms_set: Set[str] = set()

        # Track mobile occurrences among closed records to detect shared phone numbers
        phone_closed_counter = Counter()

        for idx, r in enumerate(closed_records, start=2):
            cl = self._extract_closed_record(r, index=idx)
            if not cl:
                invalid_date_count += 1
                continue

            # 1. Enforce reporting-month boundary in both modes
            if (cl["docdate"].year != self.cutoff_date.year or 
                cl["docdate"].month != self.cutoff_date.month):
                excluded_future_count += 1
                continue

            # 2. In mode='daily', strictly enforce cl['docdate'] <= cutoff_date
            if self.mode == "daily" and cl["docdate"] > self.cutoff_date:
                excluded_future_count += 1
                continue

            if cl["showroom"] not in self.showrooms:
                raw_code = (cl["raw_showroom"] or "EMPTY").strip().upper()
                unresolved_showrooms_set.add(raw_code)
                if raw_code not in KNOWN_DIGITAL_SHOWROOMS:
                    unresolved_physical_showrooms_set.add(raw_code)
                    logger.warning(
                        f"Unresolved physical showroom in closed record: raw='{cl['raw_showroom']}', "
                        f"mapped='{cl['showroom']}', passbook='{cl['passbook']}', name='{cl['name']}'"
                    )
                continue

            eligible_closed.append(cl)
            if cl["mobile"]:
                phone_closed_counter[cl["mobile"]] += 1

        # 3. Perform matching and aggregate metrics
        counts_by_sh = {sh: 0 for sh in self.showrooms}
        ss_by_sh = {sh: 0 for sh in self.showrooms}
        sv_by_sh = {sh: 0 for sh in self.showrooms}

        weight_by_sh = {sh: 0.0 for sh in self.showrooms}
        ss_weight_by_sh = {sh: 0.0 for sh in self.showrooms}
        sv_weight_by_sh = {sh: 0.0 for sh in self.showrooms}

        schemes_by_sh: Dict[str, Dict[str, int]] = {sh: defaultdict(int) for sh in self.showrooms}
        all_schemes: Set[str] = set()

        matches_list: List[RejoiningMatchAudit] = []
        ambiguous_matches: List[RejoiningMatchAudit] = []

        for cl in eligible_closed:
            sh = cl["showroom"]
            mob = cl["mobile"]
            docdate = cl["docdate"]
            weight = cl["weight"]
            sch_name = cl["scheme"] or "UNKNOWN"

            counts_by_sh[sh] += 1
            weight_by_sh[sh] += weight
            schemes_by_sh[sh][sch_name] += 1
            all_schemes.add(sch_name)

            # Check Subhiksham match
            ss_candidates = eligible_ss_by_mobile.get(mob, [])
            if self.require_enrollment_after_closure:
                ss_candidates = [e for e in ss_candidates if e["schdate"] >= docdate]

            matched_ss = len(ss_candidates) > 0
            if matched_ss:
                ss_by_sh[sh] += 1
                ss_weight_by_sh[sh] += weight
                best_ss = ss_candidates[0]
                is_ambiguous = phone_closed_counter[mob] > 1

                audit_rec = RejoiningMatchAudit(
                    closed_row_index=cl["index"],
                    showroom=sh,
                    closed_date=docdate,
                    customer_name=cl["name"],
                    passbook=cl["passbook"],
                    mobile=mob,
                    matched_scheme="SS",
                    enrollment_date=best_ss["schdate"],
                    enrollment_branch=best_ss["showroom"],
                    enrollment_amount=best_ss["amount"],
                    msno=best_ss["msno"],
                    is_ambiguous_shared_phone=is_ambiguous,
                )
                matches_list.append(audit_rec)
                if is_ambiguous:
                    ambiguous_matches.append(audit_rec)

            # Check Viruksham match (only if not already matched to SS or if independent)
            sv_candidates = eligible_sv_by_mobile.get(mob, [])
            if self.require_enrollment_after_closure:
                sv_candidates = [e for e in sv_candidates if e["schdate"] >= docdate]

            matched_sv = len(sv_candidates) > 0
            if matched_sv:
                sv_by_sh[sh] += 1
                sv_weight_by_sh[sh] += weight
                best_sv = sv_candidates[0]
                is_ambiguous = phone_closed_counter[mob] > 1

                audit_rec = RejoiningMatchAudit(
                    closed_row_index=cl["index"],
                    showroom=sh,
                    closed_date=docdate,
                    customer_name=cl["name"],
                    passbook=cl["passbook"],
                    mobile=mob,
                    matched_scheme="SV",
                    enrollment_date=best_sv["schdate"],
                    enrollment_branch=best_sv["showroom"],
                    enrollment_amount=best_sv["amount"],
                    msno=best_sv["msno"],
                    is_ambiguous_shared_phone=is_ambiguous,
                )
                matches_list.append(audit_rec)
                if is_ambiguous and not matched_ss:
                    ambiguous_matches.append(audit_rec)

        # 4. Build Table 1 Rows & Summary
        table1_rows = [
            RejoiningCalculator.calculate_row(
                showroom=sh,
                closed=counts_by_sh[sh],
                rejoin_ss=ss_by_sh[sh],
                rejoin_sv=sv_by_sh[sh],
            )
            for sh in self.showrooms
        ]
        table1_summary = RejoiningCalculator.compute_summary(table1_rows)

        # 5. Build Table 2 (Weight) Rows & Summary
        table2_rows: List[RejoiningWeightRow] = []
        for sh in self.showrooms:
            cw = round(weight_by_sh[sh], 3)
            ss_w = round(ss_weight_by_sh[sh], 3)
            sv_w = round(sv_weight_by_sh[sh], 3)
            tot_w = round(ss_w + sv_w, 3)
            pct_w = round((tot_w / cw * 100.0), 2) if cw > 0 else 0.0

            table2_rows.append(
                RejoiningWeightRow(
                    showroom=sh,
                    closed_weight=cw,
                    rejoin_ss_weight=ss_w,
                    rejoin_sv_weight=sv_w,
                    total_rejoin_weight=tot_w,
                    rejoin_weight_percentage=pct_w,
                )
            )

        tot_cw = round(sum(r.closed_weight for r in table2_rows), 3)
        tot_ss_w = round(sum(r.rejoin_ss_weight for r in table2_rows), 3)
        tot_sv_w = round(sum(r.rejoin_sv_weight for r in table2_rows), 3)
        tot_rejoin_w = round(tot_ss_w + tot_sv_w, 3)
        tot_pct_w = round((tot_rejoin_w / tot_cw * 100.0), 2) if tot_cw > 0 else 0.0

        table2_summary = RejoiningWeightRow(
            showroom="TOTAL",
            closed_weight=tot_cw,
            rejoin_ss_weight=tot_ss_w,
            rejoin_sv_weight=tot_sv_w,
            total_rejoin_weight=tot_rejoin_w,
            rejoin_weight_percentage=tot_pct_w,
        )

        # 6. Build Table 3 (Scheme Breakdown) Rows & Summary
        table3_rows: List[RejoiningSchemeRow] = []
        table3_summary: Dict[str, int] = defaultdict(int)

        for sh in self.showrooms:
            sh_schemes = dict(schemes_by_sh[sh])
            sh_total = sum(sh_schemes.values())
            for sch, cnt in sh_schemes.items():
                table3_summary[sch] += cnt

            table3_rows.append(
                RejoiningSchemeRow(
                    showroom=sh,
                    scheme_counts=sh_schemes,
                    total_count=sh_total,
                )
            )

        return RejoiningReportResult(
            report_date=self.cutoff_date,
            mode=self.mode,
            snapshot_id=self.snapshot_id,
            snapshot_hash=self.snapshot_hash,
            table1_rows=table1_rows,
            table1_summary=table1_summary,
            table2_weight_rows=table2_rows,
            table2_summary=table2_summary,
            table3_scheme_rows=table3_rows,
            table3_summary=dict(table3_summary),
            matches=matches_list,
            ambiguous_shared_phone_matches=ambiguous_matches,
            total_closed_count=table1_summary.closed_count,
            total_closed_weight=table2_summary.closed_weight,
            total_rejoin_ss=table1_summary.rejoin_ss,
            total_rejoin_sv=table1_summary.rejoin_sv,
            total_rejoin_count=table1_summary.total_rejoin,
            overall_rejoin_percentage=table1_summary.rejoin_percentage,
            unresolved_showrooms=sorted(list(unresolved_showrooms_set)),
            unresolved_physical_showrooms=sorted(list(unresolved_physical_showrooms_set)),
            invalid_date_records_count=invalid_date_count,
            excluded_future_records_count=excluded_future_count,
        )
