"""Pre-write backup, schema header validation, and date-formatting safeguards for Google Sheets."""

from datetime import date, datetime
import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.core.exceptions import GoogleSheetsError
from app.google_sheets.client import GoogleSheetsService

logger = logging.getLogger("pothys_reporting")


def format_sheet_date(val: Any) -> str:
    """Format a date/string into DD/MM/YYYY for consistent storage in en_US sheets."""
    if val is None or val == "":
        return ""
    if isinstance(val, datetime):
        return val.date().strftime("%d/%m/%Y")
    if isinstance(val, date):
        return val.strftime("%d/%m/%Y")

    s = str(val).strip().split("T")[0].split(" ")[0].strip()
    if not s:
        return ""

    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).date().strftime("%d/%m/%Y")
        except ValueError:
            continue
    return s


def scan_last_nonempty_row(rows: List[List[Any]], minimum_row: int = 1) -> int:
    """Return the 1-indexed row number of the last row containing any non-whitespace cell."""
    last_row = minimum_row
    for idx, row in enumerate(rows, start=1):
        if row and any(str(cell).strip() for cell in row if cell is not None):
            last_row = idx
    return last_row


def validate_sheet_headers(
    service: GoogleSheetsService,
    spreadsheet_id: str,
    tab_name: str,
    expected_positions: Dict[int, str],
    header_range: str = "A1:Z1",
) -> List[str]:
    """Validate normalized header names at expected 0-based column positions before writes."""
    rows = service.read_range(spreadsheet_id, f"{tab_name}!{header_range}")
    if not rows or not rows[0]:
        raise GoogleSheetsError(
            f"Pre-write header validation failed: worksheet '{tab_name}' has an empty header row."
        )
    headers = [str(c).strip().upper() if c is not None else "" for c in rows[0]]
    mismatches: List[str] = []
    for idx, expected in sorted(expected_positions.items()):
        actual = headers[idx] if idx < len(headers) else "<MISSING>"
        if actual != expected.upper():
            col_letter = chr(ord("A") + idx)
            mismatches.append(f"Col {col_letter}: expected '{expected}', found '{actual}'")
    if mismatches:
        raise GoogleSheetsError(
            f"Pre-write header validation failed in '{tab_name}': {'; '.join(mismatches)}"
        )
    return headers


class SheetBackupManager:
    """Persists timestamped pre-write JSON backups of Google Sheet tabs before mutations."""

    def __init__(self, backup_dir: Optional[Path] = None):
        self.backup_dir = Path(backup_dir or Path("data") / "backups" / "sheets")

    def create_tab_backup(
        self,
        service: GoogleSheetsService,
        spreadsheet_id: str,
        tab_name: str,
        report_date: date,
        tag: str = "pre_write",
        value_range: str = "A1:Z",
        formula_range: Optional[str] = None,
    ) -> Path:
        """Read and persist a checksummed snapshot of tab values and optional formulas."""
        target_dir = self.backup_dir / report_date.isoformat()
        target_dir.mkdir(parents=True, exist_ok=True)

        values = service.read_range(spreadsheet_id, f"{tab_name}!{value_range}")
        formulas: List[List[Any]] = []
        if formula_range:
            formulas = service.read_formulas(spreadsheet_id, f"{tab_name}!{formula_range}")

        payload = {
            "created_at": datetime.now().isoformat(),
            "report_date": report_date.isoformat(),
            "spreadsheet_id": spreadsheet_id,
            "tab_name": tab_name,
            "tag": tag,
            "value_range": value_range,
            "formula_range": formula_range,
            "row_count": len(values),
            "values": values,
            "formulas": formulas,
        }
        canonical = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
        payload["sha256"] = hashlib.sha256(canonical).hexdigest()

        safe_tab = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in tab_name).strip("_")
        ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        out_path = target_dir / f"{safe_tab}_{tag}_{ts}.json"
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False, default=str)

        logger.info(
            f"Saved pre-write backup for '{tab_name}' ({len(values)} rows, sha256={payload['sha256'][:12]}...) to {out_path}"
        )
        return out_path
