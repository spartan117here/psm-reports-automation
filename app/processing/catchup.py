"""Permanent, crash-safe catch-up recovery and per-workflow checkpointing engine.

Maintains durable per-workflow, per-date recovery checkpoints (`data/state/catchup_state.json`),
validates raw cache files against corruption or partial writes, detects missed reporting
days across both checkpoint history and Google Sheet gaps, and recovers missed dates in
chronological order across all workflows:
  - subhiksham (SS)
  - viruksham (SV)
  - digigold (DG)
  - digisilver (DS)
  - closing
  - rejoining
"""

from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple
from pydantic import BaseModel, Field

from app.processing.rejoining import DateVerificationStatus, parse_date_safe

logger = logging.getLogger("pothys_reporting")

IST = timezone(timedelta(hours=5, minutes=30))

ALL_WORKFLOWS: Tuple[str, ...] = (
    "subhiksham",
    "viruksham",
    "digigold",
    "digisilver",
    "closing",
    "rejoining",
)

ENROLLMENT_CACHE_PREFIX: Dict[str, str] = {
    "SS": "ss",
    "SUBHIKSHAM": "ss",
    "SV": "sv",
    "VIRUKSHAM": "sv",
}

DEFAULT_STATE_PATH = Path("data/state/catchup_state.json")


class DateCheckpointRecord(BaseModel):
    """Recovery lifecycle record for a single (workflow, date) unit."""

    date: str  # YYYY-MM-DD
    status: str = "PENDING"  # PENDING, FETCHED, VALIDATED, SYNCED, COMPLETED, FAILED
    data_status: str = "PENDING"  # FETCHED_WITH_RECORDS, VERIFIED_ZERO_RECORDS, COVERED_IN_SHEET, FAILED_UNVERIFIED
    record_count: int = 0
    total_amount: float = 0.0
    total_weight: float = 0.0
    sheet_synced: bool = False
    source: str = ""
    cache_path: Optional[str] = None
    error: Optional[str] = None
    updated_at: str = Field(default_factory=lambda: datetime.now(IST).isoformat())


class WorkflowCheckpoint(BaseModel):
    """Per-workflow catch-up state and contiguous last successful date."""

    workflow: str
    last_successful_date: Optional[str] = None  # YYYY-MM-DD
    dates: Dict[str, DateCheckpointRecord] = Field(default_factory=dict)


class CatchupStateSnapshot(BaseModel):
    """Serializable root structure stored in data/state/catchup_state.json."""

    version: int = 1
    updated_at: str = Field(default_factory=lambda: datetime.now(IST).isoformat())
    workflows: Dict[str, WorkflowCheckpoint] = Field(default_factory=dict)


def _atomic_write_json(target_path: Path, payload: Any) -> None:
    """Write JSON atomically via temporary file + os.replace so crashes never leave truncated files."""
    target_path = Path(target_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_name(f"{target_path.name}.tmp.{os.getpid()}")
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, default=str)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(str(tmp_path), str(target_path))
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _raw_cache_paths(cache_dir: Path, prefix: str, target_date: date) -> Tuple[Path, Path]:
    day_dir = Path(cache_dir) / str(target_date.year) / f"{target_date.month:02d}" / f"{target_date.day:02d}"
    data_file = day_dir / f"{prefix}_{target_date.day:02d}_data.json"
    meta_file = day_dir / f"{prefix}_{target_date.day:02d}_data.meta.json"
    return data_file, meta_file


def write_raw_cache_atomic(
    cache_dir: Path,
    prefix: str,
    target_date: date,
    records: List[Dict[str, Any]],
    *,
    source: str = "INNERVEX_API",
) -> Path:
    """Persist raw ERP list and verification sidecar metadata atomically."""
    data_file, meta_file = _raw_cache_paths(cache_dir, prefix, target_date)
    _atomic_write_json(data_file, records)
    meta_payload = {
        "prefix": prefix,
        "date": target_date.isoformat(),
        "verified": True,
        "record_count": len(records),
        "source": source,
        "written_at": datetime.now(IST).isoformat(),
    }
    _atomic_write_json(meta_file, meta_payload)
    return data_file


def validate_raw_cache_file(
    cache_file: Path,
    expected_date: date,
    *,
    date_keys: Sequence[str],
    required_keys: Sequence[str] = (),
    meta_file: Optional[Path] = None,
    allow_unverified_empty: bool = False,
) -> Tuple[bool, Optional[List[Dict[str, Any]]], str]:
    """Validate an existing raw JSON cache file against corruption, truncation, or stale dates.

    Empty `[]` lists are only considered valid cached results when accompanied by a verified
    metadata sidecar (`.meta.json` with `verified=True` and matching `date`/`record_count=0`),
    unless `allow_unverified_empty=True` for legacy Closing compatibility.
    """
    if not cache_file.is_file():
        return False, None, "Cache file missing"
    try:
        if cache_file.stat().st_size == 0:
            return False, None, "Cache file is 0 bytes"
        with open(cache_file, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        return False, None, f"Corrupt JSON cache ({e})"

    if not isinstance(data, list):
        return False, None, f"Unexpected cache payload type: {type(data).__name__}"

    if len(data) == 0:
        sidecar = meta_file or cache_file.with_name(cache_file.name.replace(".json", ".meta.json"))
        if sidecar.is_file():
            try:
                meta = json.loads(sidecar.read_text(encoding="utf-8"))
                if (
                    isinstance(meta, dict)
                    and meta.get("verified") is True
                    and meta.get("date") == expected_date.isoformat()
                    and int(meta.get("record_count", -1)) == 0
                ):
                    return True, [], "Verified zero-record cache via sidecar"
            except Exception as e:
                return False, None, f"Corrupt zero-record metadata sidecar ({e})"
        if allow_unverified_empty:
            return True, [], "Empty list accepted (legacy mode)"
        return False, None, "Empty list lacks verified zero-record sidecar metadata"

    for idx, entry in enumerate(data):
        if not isinstance(entry, dict):
            return False, None, f"Non-dict entry at index {idx}"
        entry_upper = {str(k).strip().upper(): v for k, v in entry.items()}
        for req in required_keys:
            if req.upper() not in entry_upper:
                return False, None, f"Missing required key '{req}' in cached row {idx}"

        raw_dt = None
        for dk in date_keys:
            if dk.upper() in entry_upper and entry_upper[dk.upper()]:
                raw_dt = entry_upper[dk.upper()]
                break
        dt_obj = parse_date_safe(raw_dt)
        if dt_obj != expected_date:
            return False, None, f"Date mismatch in cached row {idx}: {dt_obj} != {expected_date}"

    return True, data, "OK"


class CatchupStateStore:
    """Durable, restart-safe per-workflow checkpoint manager."""

    def __init__(self, state_path: Optional[Path] = None):
        self.state_path = Path(state_path or DEFAULT_STATE_PATH)
        self.state = self._load()

    def _load(self) -> CatchupStateSnapshot:
        if not self.state_path.is_file():
            return CatchupStateSnapshot()
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            return CatchupStateSnapshot(**raw)
        except Exception as e:
            logger.warning(f"Could not load catch-up checkpoint {self.state_path} ({e}); reinitializing safely.")
            return CatchupStateSnapshot()

    def reload(self) -> None:
        self.state = self._load()

    def save(self) -> None:
        self.state.updated_at = datetime.now(IST).isoformat()
        _atomic_write_json(self.state_path, self.state.model_dump(mode="json"))

    def _ensure_workflow(self, workflow: str) -> WorkflowCheckpoint:
        wf = workflow.strip().lower()
        if wf not in self.state.workflows:
            self.state.workflows[wf] = WorkflowCheckpoint(workflow=wf)
        return self.state.workflows[wf]

    def get_last_successful_date(self, workflow: str) -> Optional[date]:
        wf_cp = self._ensure_workflow(workflow)
        if not wf_cp.last_successful_date:
            return None
        return parse_date_safe(wf_cp.last_successful_date)

    def get_date_status(self, workflow: str, d: date) -> Optional[DateCheckpointRecord]:
        wf_cp = self._ensure_workflow(workflow)
        return wf_cp.dates.get(d.isoformat())

    def is_date_completed(self, workflow: str, d: date) -> bool:
        rec = self.get_date_status(workflow, d)
        return bool(rec and rec.status == "COMPLETED")

    def mark_date_stage(
        self,
        workflow: str,
        d: date,
        *,
        status: str,
        data_status: Optional[str] = None,
        record_count: Optional[int] = None,
        total_amount: Optional[float] = None,
        total_weight: Optional[float] = None,
        sheet_synced: Optional[bool] = None,
        source: Optional[str] = None,
        cache_path: Optional[str] = None,
        error: Optional[str] = None,
        calendar: Optional[Any] = None,
        persist: bool = True,
    ) -> DateCheckpointRecord:
        """Update per-date recovery stage and recalculate contiguous last_successful_date."""
        wf_cp = self._ensure_workflow(workflow)
        d_iso = d.isoformat()
        existing = wf_cp.dates.get(d_iso) or DateCheckpointRecord(date=d_iso)

        existing.status = status
        if data_status is not None:
            existing.data_status = data_status
        if record_count is not None:
            existing.record_count = int(record_count)
        if total_amount is not None:
            existing.total_amount = round(float(total_amount), 2)
        if total_weight is not None:
            existing.total_weight = round(float(total_weight), 3)
        if sheet_synced is not None:
            existing.sheet_synced = bool(sheet_synced)
        if source is not None:
            existing.source = source
        if cache_path is not None:
            existing.cache_path = cache_path
        existing.error = error
        existing.updated_at = datetime.now(IST).isoformat()

        wf_cp.dates[d_iso] = existing
        self._recompute_last_successful_date(wf_cp, calendar=calendar)
        if persist:
            self.save()
        return existing

    def _recompute_last_successful_date(
        self,
        wf_cp: WorkflowCheckpoint,
        calendar: Optional[Any] = None,
    ) -> None:
        """Advance last_successful_date only across contiguous COMPLETED reporting dates."""
        if not wf_cp.dates:
            return
        completed = {
            parse_date_safe(k)
            for k, rec in wf_cp.dates.items()
            if rec.status == "COMPLETED" and parse_date_safe(k) is not None
        }
        if not completed:
            wf_cp.last_successful_date = None
            return

        anchor = parse_date_safe(wf_cp.last_successful_date) if wf_cp.last_successful_date else min(completed)
        if anchor not in completed:
            # Walk backward to highest completed date before any incomplete gap
            incomplete_or_failed = sorted(
                d for d in (parse_date_safe(k) for k, v in wf_cp.dates.items() if v.status != "COMPLETED")
                if d is not None
            )
            earliest_gap = incomplete_or_failed[0] if incomplete_or_failed else None
            valid_before_gap = [d for d in completed if earliest_gap is None or d < earliest_gap]
            wf_cp.last_successful_date = max(valid_before_gap).isoformat() if valid_before_gap else None
            return

        curr = anchor
        max_date = max(completed)
        while curr <= max_date:
            if calendar and hasattr(calendar, "is_reporting_day") and not calendar.is_reporting_day(curr):
                curr += timedelta(days=1)
                continue
            if curr in completed:
                anchor = curr
                curr += timedelta(days=1)
            else:
                # An intermediate active date is NOT COMPLETED -> stop advancing checkpoint here!
                break

        wf_cp.last_successful_date = anchor.isoformat()


def extract_sheet_dates(
    sheet_rows: Sequence[Any],
    *,
    date_col_idx: int,
    month: Optional[int] = None,
    year: Optional[int] = None,
    max_date: Optional[date] = None,
) -> Set[date]:
    """Return all valid dates present in sheet_rows matching optional month/year/cutoff constraints."""
    found: Set[date] = set()
    for r in sheet_rows:
        if isinstance(r, (list, tuple)):
            raw_dt = r[date_col_idx] if len(r) > date_col_idx else ""
        elif isinstance(r, dict):
            raw_dt = r.get("SCHDATE") or r.get("DOCDATE") or r.get("date") or ""
        else:
            continue
        dt = parse_date_safe(raw_dt)
        if not dt:
            continue
        if year is not None and dt.year != year:
            continue
        if month is not None and dt.month != month:
            continue
        if max_date is not None and dt > max_date:
            continue
        found.add(dt)
    return found


def compute_missing_dates_for_workflow(
    *,
    workflow: str,
    target_date: date,
    state_store: Optional[CatchupStateStore],
    sheet_dates: Optional[Set[date]] = None,
    calendar: Optional[Any] = None,
    month_start: Optional[date] = None,
) -> Tuple[List[date], List[date], List[date]]:
    """Compute chronologically ordered missed reporting dates (< target_date).

    Combines:
      1. Dates after `last_successful_date` up to `target_date - 1` (handles multi-day & cross-month outages).
      2. Active reporting dates in `[month_start .. target_date - 1]` missing from `sheet_dates`
         or not marked `COMPLETED` in `state_store`.

    Returns:
      (all_dates_to_recover, missing_from_sheet_dates, cross_month_prior_dates)
    """
    if month_start is None:
        month_start = date(target_date.year, target_date.month, 1)

    is_active = (
        calendar.is_reporting_day
        if calendar and hasattr(calendar, "is_reporting_day")
        else (lambda _d: True)
    )

    last_ok = state_store.get_last_successful_date(workflow) if state_store else None
    sheet_date_set = sheet_dates or set()

    # Determine earliest scan start
    scan_start = month_start
    if last_ok is not None and (last_ok + timedelta(days=1)) < scan_start:
        # Guardrail: cap cross-month checkpoint lookback to 31 days max to prevent unbounded loops
        earliest_cap = target_date - timedelta(days=31)
        scan_start = max(last_ok + timedelta(days=1), earliest_cap)

    all_needed: List[date] = []
    missing_from_sheet: List[date] = []
    cross_month_prior: List[date] = []

    curr = scan_start
    while curr < target_date:
        if not is_active(curr):
            curr += timedelta(days=1)
            continue

        in_current_month = (curr.year == target_date.year and curr.month == target_date.month)
        rec = state_store.get_date_status(workflow, curr) if state_store else None
        is_completed = bool(rec and rec.status == "COMPLETED")
        is_verified_zero = bool(rec and rec.data_status == "VERIFIED_ZERO_RECORDS" and is_completed)
        in_sheet = curr in sheet_date_set if in_current_month else False

        needs_recovery = False
        if not in_current_month:
            # Prior month missed date after last_successful_date and not yet COMPLETED
            if not is_completed:
                needs_recovery = True
                cross_month_prior.append(curr)
        else:
            if not in_sheet and not is_verified_zero:
                needs_recovery = True
                missing_from_sheet.append(curr)
            elif state_store is not None and not is_completed:
                needs_recovery = True

        if needs_recovery:
            all_needed.append(curr)
        curr += timedelta(days=1)

    return sorted(all_needed), sorted(missing_from_sheet), sorted(cross_month_prior)


def fetch_enrollment_records_for_date(
    scheme_code: str,
    target_date: date,
    config_bundle: Any,
    client: Optional[Any] = None,
    force_download: bool = False,
    cache_dir: Optional[Path] = None,
) -> Tuple[List[Dict[str, Any]], DateVerificationStatus]:
    """Retrieve and validate raw SS or SV records for a single date (read-only Innervex or cache)."""
    scheme_upper = scheme_code.strip().upper()
    if scheme_upper not in ("SS", "SV"):
        raise ValueError(f"Unsupported scheme_code '{scheme_code}'. Expected 'SS' or 'SV'.")
    prefix = "ss" if scheme_upper == "SS" else "sv"
    report_id = "subhiksham" if scheme_upper == "SS" else "viruksham"

    if cache_dir:
        cache_file, meta_file = _raw_cache_paths(Path(cache_dir), prefix, target_date)
        if not force_download and cache_file.is_file():
            valid, cached_rows, reason = validate_raw_cache_file(
                cache_file,
                target_date,
                date_keys=("SCHDATE", "schdate"),
                required_keys=("MSNO", "SCHDATE"),
                meta_file=meta_file,
                allow_unverified_empty=False,
            )
            if valid and cached_rows is not None:
                st = "FETCHED_WITH_RECORDS" if len(cached_rows) > 0 else "VERIFIED_ZERO_RECORDS"
                return cached_rows, DateVerificationStatus(
                    date=target_date,
                    status=st,
                    record_count=len(cached_rows),
                    source="LOCAL_CACHE",
                )
            logger.warning(
                f"Invalid/incomplete {scheme_upper} cache at {cache_file} ({reason}); "
                f"re-fetching {target_date.isoformat()} from Innervex."
            )

    try:
        if client is None:
            import requests
            from app.innervex.auth import InnervexAuthenticator
            from app.innervex.client import InnervexClient

            if not hasattr(config_bundle, "innervex"):
                return [], DateVerificationStatus(
                    date=target_date,
                    status="FAILED_UNVERIFIED",
                    error_message="Missing Innervex configuration in bundle",
                    source="INNERVEX_API",
                )
            session = requests.Session()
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

        from app.innervex.reports import SchemeReportFetcher

        fetcher = SchemeReportFetcher(client)
        rep_cfg = config_bundle.get_report(report_id)
        showrooms = getattr(getattr(config_bundle, "mappings", None), "showroom_codes", None) or []
        payload = fetcher.fetch_report(rep_cfg, target_date, showrooms)
        raw_rows = payload.data if hasattr(payload, "data") and isinstance(payload.data, list) else []

        # Strict date isolation filter on API response
        filtered_rows: List[Dict[str, Any]] = []
        for entry in raw_rows:
            if not isinstance(entry, dict):
                continue
            dt_obj = parse_date_safe(entry.get("SCHDATE") or entry.get("schdate"))
            if dt_obj == target_date:
                filtered_rows.append(entry)

        if cache_dir:
            write_raw_cache_atomic(
                Path(cache_dir),
                prefix,
                target_date,
                filtered_rows,
                source="INNERVEX_API",
            )

        st = "FETCHED_WITH_RECORDS" if len(filtered_rows) > 0 else "VERIFIED_ZERO_RECORDS"
        return filtered_rows, DateVerificationStatus(
            date=target_date,
            status=st,
            record_count=len(filtered_rows),
            source="INNERVEX_API",
        )
    except Exception as e:
        logger.error(f"Failed to fetch {scheme_upper} records for {target_date.isoformat()}: {e}")
        return [], DateVerificationStatus(
            date=target_date,
            status="FAILED_UNVERIFIED",
            error_message=str(e),
            source="INNERVEX_API",
        )


def recover_missing_enrollment_dates(
    missing_dates: List[date],
    scheme_code: str,
    config_bundle: Any,
    client: Optional[Any] = None,
    force_download: bool = False,
    cache_dir: Optional[Path] = None,
) -> Tuple[Dict[date, List[Dict[str, Any]]], Dict[date, DateVerificationStatus]]:
    """Recover missing chronological enrollment dates for SS or SV cleanly."""
    records_by_date: Dict[date, List[Dict[str, Any]]] = {}
    statuses: Dict[date, DateVerificationStatus] = {}
    for d in sorted(missing_dates):
        rows, st = fetch_enrollment_records_for_date(
            scheme_code=scheme_code,
            target_date=d,
            config_bundle=config_bundle,
            client=client,
            force_download=force_download,
            cache_dir=cache_dir,
        )
        statuses[d] = st
        records_by_date[d] = rows
    return records_by_date, statuses


def validate_workflow_date_coverage(
    expected_dates: List[date],
    verification_statuses: Dict[date, DateVerificationStatus],
    *,
    workflow_label: str = "workflow",
) -> List[str]:
    """Ensure every expected active reporting date was checked and verified (allowing 0-record holidays)."""
    errors: List[str] = []
    for d in sorted(expected_dates):
        st = verification_statuses.get(d)
        if not st:
            errors.append(
                f"{workflow_label}: Date {d.isoformat()} was skipped / not checked in coverage validation."
            )
        elif st.status == "FAILED_UNVERIFIED":
            errors.append(
                f"{workflow_label}: Date {d.isoformat()} verification failed ({st.error_message or 'Unknown error'})."
            )
    return errors
