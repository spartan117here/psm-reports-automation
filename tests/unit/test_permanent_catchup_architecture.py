"""Comprehensive end-to-end tests for the permanent catch-up & checkpoint architecture.

Covers Scenarios A–G:
  - A: 1 missed reporting day recovery across SS, SV, Closing, Rejoining, DigiGold, DigiSilver.
  - B: 2 consecutive missed days + explicit Nov -> Dec cross-month boundary isolation & backfill.
  - C: 4+ consecutive missed days chronological recovery & idempotent re-sync.
  - D: Crash / restart recovery (0-byte & corrupt caches, unverified empty lists, mid-recovery restart
       without advancing last_successful_date prematurely or duplicating completed days).
  - E: Verified 0-transaction missed day (VERIFIED_ZERO_RECORDS sidecar + 0-count Digi day) vs genuine
       FAILED_UNVERIFIED network outage failing closed.
  - F: Repeated same-day idempotency (zero duplicate appends, identical totals).
  - G: Dec 1–6, 2026 regression (missing 05/12 SV + Closing gap, authoritative employee mappings
       3366/3539/3586, unmapped 3751 preservation, ROUND_HALF_UP AVG/ACH%, exact Closing & Enrollment sync).
"""

import json
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from unittest.mock import MagicMock, patch

import pytest

from app.core.config import load_config
from app.delivery.base import DeliveryReceipt, DeliveryStatus
from app.google_sheets.client import MockGoogleSheetsService
from app.google_sheets.pipeline_sync import SheetSyncOutcome
from app.processing.catchup import (
    CatchupStateStore,
    compute_missing_dates_for_workflow,
    validate_raw_cache_file,
    write_raw_cache_atomic,
)
from app.processing.location import LocationResolver
from app.processing.rejoining import DateVerificationStatus
from scripts.run_independent_daily_pipeline import _round_half_up, run_pipeline


SS_HEADERS = [
    "COSTNAME", "CLIENTID", "GROUPCODE", "MSNO", "NAME", "SCHDATE", "LOCATION 2",
    "LOCATION", "RECAMOUNT", "MOBILENO", "SCHEME", "COMMNAME", "COMMCODE", "BRANCH_CHK",
]

CLOSING_HEADERS = [
    "DOCDATE", "NAME", "PASSBOOK", "MOBILE", "SCHEMENAME", "WEIGHT", "STATUS", "SHOWROOM", "F_I", "F_J",
]

DIGI_BRANCH_LABELS = [
    "TIRUNELVELI", "CHROMEPET", "TRIVANDRUM", "TRICHY", "COIMBATORE", "SALEM",
    "POONAMALLEE", "PADI", "KANCHEEPURAM", "NAGERCOIL", "ECOMMERCE",
]


def _col_letter_to_idx(col: str) -> int:
    idx = 0
    for ch in col.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _parse_a1_range(range_name: str) -> Tuple[str, int, int, Optional[int], Optional[int]]:
    if "!" in range_name:
        tab_raw, coords = range_name.split("!", 1)
    else:
        tab_raw, coords = range_name, "A1:Z"
    tab = tab_raw.strip().strip("'")
    if ":" in coords:
        start_c, end_c = coords.split(":", 1)
    else:
        start_c, end_c = coords, coords

    m1 = re.match(r"^([A-Za-z]+)(\d*)$", start_c.strip())
    m2 = re.match(r"^([A-Za-z]+)(\d*)$", end_c.strip())
    c1 = _col_letter_to_idx(m1.group(1)) if m1 else 0
    r1 = int(m1.group(2)) if (m1 and m1.group(2)) else 1
    c2 = _col_letter_to_idx(m2.group(1)) if m2 else None
    r2 = int(m2.group(2)) if (m2 and m2.group(2)) else None
    return tab, r1, c1, r2, c2


class InMemoryWorkbookSheets(MockGoogleSheetsService):
    """Realistic in-memory Google Sheets backend keyed cleanly by (spreadsheet_id, tab_name)."""

    def __init__(self):
        super().__init__()
        self.grid: Dict[Tuple[str, str], List[List[Any]]] = {}
        self.formula_grid: Dict[Tuple[str, str], List[List[Any]]] = {}
        self.append_calls: List[Tuple[str, str, int]] = []
        self.closing_update_calls: List[Tuple[str, str, int]] = []

    def init_tab(
        self,
        spreadsheet_id: str,
        tab_name: str,
        rows: List[List[Any]],
        formulas: Optional[List[List[Any]]] = None,
    ) -> None:
        self.grid[(spreadsheet_id, tab_name)] = [list(r) for r in rows]
        if formulas:
            self.formula_grid[(spreadsheet_id, tab_name)] = [list(r) for r in formulas]
        meta = self.metadata_by_id.setdefault(
            spreadsheet_id, {"properties": {"title": spreadsheet_id}, "sheets": []}
        )
        existing_titles = {s["properties"]["title"] for s in meta["sheets"]}
        if tab_name not in existing_titles:
            meta["sheets"].append(
                {
                    "properties": {
                        "title": tab_name,
                        "sheetId": len(meta["sheets"]) + 1,
                        "gridProperties": {"rowCount": 5000, "columnCount": 26},
                    }
                }
            )

    def read_range(
        self, spreadsheet_id: str, range_name: str, value_render_option: str = "FORMATTED_VALUE"
    ) -> List[List[Any]]:
        tab, r1, c1, r2, c2 = _parse_a1_range(range_name)
        src = (
            self.formula_grid.get((spreadsheet_id, tab))
            if value_render_option == "FORMULA" and (spreadsheet_id, tab) in self.formula_grid
            else self.grid.get((spreadsheet_id, tab), [])
        )
        if not src:
            return []
        end_row = min(r2, len(src)) if r2 is not None else len(src)
        out: List[List[Any]] = []
        for r_idx in range(r1 - 1, end_row):
            row = src[r_idx] if r_idx < len(src) else []
            end_col = (c2 + 1) if c2 is not None else len(row)
            sliced = [row[ci] if ci < len(row) else "" for ci in range(c1, end_col)]
            while sliced and sliced[-1] == "":
                sliced.pop()
            out.append(sliced)
        while out and not out[-1]:
            out.pop()
        return out

    def append_rows(self, spreadsheet_id: str, range_name: str, values: List[List[Any]]) -> int:
        tab, *_ = _parse_a1_range(range_name)
        tbl = self.grid.setdefault((spreadsheet_id, tab), [])
        tbl.extend([list(r) for r in values])
        self.append_calls.append((spreadsheet_id, tab, len(values)))
        return len(values)

    def update_range(self, spreadsheet_id: str, range_name: str, values: List[List[Any]]) -> bool:
        tab, r1, c1, _, _ = _parse_a1_range(range_name)
        tbl = self.grid.setdefault((spreadsheet_id, tab), [])
        for r_off, row_vals in enumerate(values):
            r_idx = (r1 - 1) + r_off
            while len(tbl) <= r_idx:
                tbl.append([])
            row_ref = tbl[r_idx]
            for c_off, val in enumerate(row_vals):
                c_idx = c1 + c_off
                while len(row_ref) <= c_idx:
                    row_ref.append("")
                row_ref[c_idx] = val
                if isinstance(val, str) and val.startswith("="):
                    ftbl = self.formula_grid.setdefault((spreadsheet_id, tab), [])
                    while len(ftbl) <= r_idx:
                        ftbl.append([])
                    while len(ftbl[r_idx]) <= c_idx:
                        ftbl[r_idx].append("")
                    ftbl[r_idx][c_idx] = val
        if isinstance(values, list) and "A" in range_name and not any(k in tab for k in ("Consolidate",)):
            self.closing_update_calls.append((spreadsheet_id, tab, len(values)))
        return True

    def clear_range(self, spreadsheet_id: str, range_name: str) -> bool:
        tab, r1, c1, r2, c2 = _parse_a1_range(range_name)
        tbl = self.grid.get((spreadsheet_id, tab), [])
        end_row = min(r2, len(tbl)) if r2 is not None else len(tbl)
        for r_idx in range(r1 - 1, end_row):
            end_col = min((c2 + 1) if c2 is not None else len(tbl[r_idx]), len(tbl[r_idx]))
            for c_idx in range(c1, end_col):
                tbl[r_idx][c_idx] = ""
        return True

    def get_existing_column_values(
        self, spreadsheet_id: str, tab_name: str, column_letter: str
    ) -> Set[str]:
        rows = self.read_range(spreadsheet_id, f"{tab_name}!{column_letter}2:{column_letter}")
        return {str(r[0]).strip() for r in rows if r and str(r[0]).strip()}


def _build_consolidate_rows() -> List[List[Any]]:
    rows: List[List[Any]] = [[] for _ in range(32)]
    rows[17] = ["", "", "", "", "Branch", "SS", "SV", "", "DigiGold", "DigiSilver", "SS + SV + DG + DS", "AVG"]
    for idx, label in enumerate(DIGI_BRANCH_LABELS):
        r_num = 19 + idx  # 1-based Excel row number (0-indexed r_num - 1)
        rows[r_num - 1] = ["", "", "", "", label, 0, 0, "", 0, 0, 0, f"=K{r_num}/1"]
    rows[30 - 1] = ["", "", "", "", "TOTAL", 0, 0, "", 0, 0, 0, "=K30/1"]
    return rows


def _make_ss_item(
    d: date,
    msno: str,
    amount: float = 1000.0,
    costname: str = "TVL",
    commcode: str = "55",
    mobile: str = "9876543210",
    scheme: str = "NEW SWARNA SUBHIKSHAM",
) -> Dict[str, Any]:
    return {
        "COSTNAME": costname,
        "CLIENTID": f"CL_{msno}",
        "GROUPCODE": "G1",
        "MSNO": msno,
        "NAME": f"CUSTOMER_{msno}",
        "SCHDATE": d.isoformat(),
        "LOCATION": costname,
        "RECAMOUNT": amount,
        "MOBILENO": mobile,
        "SCHEME": scheme,
        "COMMNAME": "STAFF",
        "COMMCODE": commcode,
    }


def _make_sv_item(
    d: date,
    msno: str,
    amount: float = 100000.0,
    costname: str = "CPT",
    commcode: str = "316",
    mobile: str = "9876543211",
) -> Dict[str, Any]:
    return _make_ss_item(
        d, msno, amount=amount, costname=costname, commcode=commcode,
        mobile=mobile, scheme="SWARNA VIRUKSHAM",
    )


def _make_close_item(
    d: date,
    msno: str,
    showroom: str = "TVL",
    weight: float = 5.0,
    mobile: str = "9900000001",
    scheme: str = "NEW SWARNA SUBHIKSHAM",
) -> Dict[str, Any]:
    return {
        "DOCDATE": d.strftime("%d/%m/%Y"),
        "PASSBOOK": msno,
        "NAME": f"CLOSED_{msno}",
        "MOBILE": mobile,
        "WEIGHT": weight,
        "SCHEMENAME": scheme,
        "STATUS": "CLOSE",
        "SHOWROOM": showroom,
    }


def _make_digi_row(
    d: date,
    msno: str,
    scheme: str = "DIGIGOLD",
    branch: str = "TIRUNELVELI",
) -> List[Any]:
    # Col indices: 1=clientid, 3=msno, 5=schdate, 9=scheme, 17=branch
    row = [""] * 18
    row[1] = f"DG_{msno}"
    row[3] = msno
    row[5] = d.strftime("%d/%m/%Y")
    row[9] = scheme
    row[17] = branch
    return row


def _setup_env_and_workbooks(
    monkeypatch,
    tmp_path: Path,
    datasets: Dict[date, Dict[str, List[Dict[str, Any]]]],
    digi_rows: List[List[Any]],
    *,
    prior_month_tabs: bool = False,
    closing_rows_nov: Optional[List[List[Any]]] = None,
    ss_rows_dec: Optional[List[List[Any]]] = None,
    sv_rows_dec: Optional[List[List[Any]]] = None,
    cls_rows_dec: Optional[List[List[Any]]] = None,
):
    monkeypatch.setenv("STRICT_READ_ONLY", "false")
    monkeypatch.setenv("LIVE_SHEET_WRITES_ENABLED", "true")
    monkeypatch.setenv("GOOGLE_SHEET_NEW_ENROLLMENT_ID", "ENR_SHEET_ID")
    monkeypatch.setenv("GOOGLE_SHEET_CLOSED_REJOINING_ID", "CLS_SHEET_ID")
    monkeypatch.setenv("GOOGLE_SHEET_DIGI_ID", "DIGI_SHEET_ID")

    sheets = InMemoryWorkbookSheets()
    ss_formulas = [list(SS_HEADERS), ["", "", "", "", "", "", "", "=ARRAYFORMULA(A2:A)", "", "", "", "", "", "=ARRAYFORMULA(A2:A)"]]
    sheets.init_tab("ENR_SHEET_ID", "SS - Dec", [SS_HEADERS] + (ss_rows_dec or []), formulas=ss_formulas)
    sheets.init_tab("ENR_SHEET_ID", "SV - Dec", [SS_HEADERS] + (sv_rows_dec or []), formulas=ss_formulas)
    sheets.init_tab("ENR_SHEET_ID", "Consolidate Report - Dec", _build_consolidate_rows())
    sheets.init_tab("CLS_SHEET_ID", "December - 2026", [CLOSING_HEADERS] + (cls_rows_dec or []))
    sheets.init_tab("DIGI_SHEET_ID", "DEC", [["H"] * 18] + digi_rows)

    if prior_month_tabs:
        sheets.init_tab("ENR_SHEET_ID", "SS - Nov", [SS_HEADERS], formulas=ss_formulas)
        sheets.init_tab("ENR_SHEET_ID", "SV - Nov", [SS_HEADERS], formulas=ss_formulas)
        sheets.init_tab("CLS_SHEET_ID", "November - 2026", [CLOSING_HEADERS] + (closing_rows_nov or []))
        sheets.init_tab("DIGI_SHEET_ID", "NOV", [["H"] * 18] + [r for r in digi_rows if "/11/" in str(r[5])])

    captured: Dict[str, Any] = {"enr_renders": [], "cls_renders": [], "alerts": []}

    class _LocalHistory:
        def __init__(self):
            self.sent: Set[Tuple[str, str, str]] = set()

        def is_already_delivered(self, report_date: date, recipient: str, artifact_name: str) -> bool:
            return (report_date.isoformat(), recipient, artifact_name) in self.sent

        def record_delivery(self, *, report_date: date, recipient: str, artifact_name: str, **_kw) -> None:
            self.sent.add((report_date.isoformat(), recipient, artifact_name))

    tg_hist = _LocalHistory()
    cache_root = tmp_path / "raw"
    state_path = tmp_path / "catchup_state.json"

    class FakeTGChannel:
        def __init__(self, config=None, dry_run=False, chat_ids=None, **kw):
            self.dry_run = dry_run
            self.configured_chat_ids = ["1688169109"]
            self._history = tg_hist

        def send_photo(self, photo_path, caption, recipient, report_date, force=False):
            if not self.dry_run:
                self._history.record_delivery(
                    report_date=report_date,
                    recipient=recipient,
                    artifact_name=photo_path.name,
                    message_id=f"msg_{report_date.isoformat()}",
                    status="SENT",
                )
            return DeliveryReceipt(
                channel_name="telegram",
                status=DeliveryStatus.SENT,
                recipient=recipient,
                message_id=f"msg_{report_date.isoformat()}",
                attachments_sent=1,
            )

        def send_message(self, *args, **kwargs):
            msg = kwargs.get("text") or kwargs.get("message") or (args[0] if args else "")
            captured["alerts"].append(msg)
            return MagicMock(status=DeliveryStatus.SENT)

    class FakeFetcher:
        def __init__(self, client=None):
            pass

        def fetch_report(self, config, report_date: date, showroom_codes=None):
            day_data = datasets.get(report_date, {})
            rid = getattr(config, "report_id", "") or ""
            if rid == "subhiksham":
                rows = list(day_data.get("ss", []))
            elif rid == "viruksham":
                rows = list(day_data.get("sv", []))
            else:
                rows = list(day_data.get("close", []))
            if any(isinstance(r, Exception) for r in rows):
                raise rows[0]
            return MagicMock(data=rows)

        def fetch_closing_report(self, config, report_date: date, showroom_codes=None):
            day_data = datasets.get(report_date, {})
            rows = list(day_data.get("close", []))
            if any(isinstance(r, Exception) for r in rows):
                raise rows[0]
            return MagicMock(data=rows)

    def _download_from_datasets(cfg, t_dt: date, force_download=False, cache_dir=None):
        c_dir = Path(cache_dir or cache_root)
        day_data = datasets.get(t_dt, {"ss": [], "sv": [], "close": []})
        ss_rows = list(day_data.get("ss", []))
        sv_rows = list(day_data.get("sv", []))
        cls_rows = list(day_data.get("close", []))
        write_raw_cache_atomic(c_dir, "ss", t_dt, ss_rows)
        write_raw_cache_atomic(c_dir, "sv", t_dt, sv_rows)
        write_raw_cache_atomic(c_dir, "close", t_dt, cls_rows)
        return ss_rows, sv_rows, cls_rows, False

    def _fake_render_enr(r_date, t1, t1_tot, t2, t2_tot, out_path):
        captured["enr_renders"].append((r_date, t1, t1_tot, t2, t2_tot))
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(b"PNG_ENR")

    def _fake_render_cls(r_date, t1, t1_tot, w, w_tot, sch, sch_tot, out_path):
        captured["cls_renders"].append((r_date, t1, t1_tot, w_tot, sch_tot))
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(b"PNG_CLS")

    def _fake_post_report(endpoint: str, form_data: Dict[str, Any]):
        dt = date.fromisoformat(form_data["fromDate"])
        rows = list(datasets.get(dt, {}).get("close", []))
        if any(isinstance(r, Exception) for r in rows):
            raise rows[0]
        return MagicMock(data=rows)

    mock_client = MagicMock()
    mock_client.post_report.side_effect = _fake_post_report

    return {
        "sheets": sheets,
        "captured": captured,
        "cache_root": cache_root,
        "state_path": state_path,
        "tg_cls": FakeTGChannel,
        "fetcher_cls": FakeFetcher,
        "client": mock_client,
        "dl_fn": _download_from_datasets,
        "render_enr": _fake_render_enr,
        "render_cls": _fake_render_cls,
        "snap_dir": tmp_path / "snapshots",
        "backup_dir": tmp_path / "backups",
    }


def _run_harness(env, target_date: date, *, dry_run: bool = False, force_delivery: bool = False) -> int:
    from app.google_sheets.backup import SheetBackupManager
    from app.repositories.snapshots import SnapshotManager

    with patch("scripts.run_independent_daily_pipeline.PipelineLock") as mock_lock_cls, \
         patch("scripts.run_independent_daily_pipeline.GoogleApiSheetsService", return_value=env["sheets"]), \
         patch("scripts.run_independent_daily_pipeline.TelegramDeliveryChannel", env["tg_cls"]), \
         patch("scripts.run_independent_daily_pipeline.download_innervex_data", side_effect=env["dl_fn"]), \
         patch("app.innervex.reports.SchemeReportFetcher", env["fetcher_cls"]), \
         patch("app.innervex.auth.InnervexAuthenticator") as mock_auth_cls, \
         patch("app.innervex.client.InnervexClient", return_value=env["client"]), \
         patch("scripts.run_independent_daily_pipeline.render_enrollment_report_image", side_effect=env["render_enr"]), \
         patch("scripts.run_independent_daily_pipeline.render_closing_report_image", side_effect=env["render_cls"]), \
         patch("scripts.run_independent_daily_pipeline.SnapshotManager", return_value=SnapshotManager(env["snap_dir"])), \
         patch("scripts.run_independent_daily_pipeline.SheetBackupManager", return_value=SheetBackupManager(env["backup_dir"])):
        mock_lock = MagicMock()
        mock_lock.acquire.return_value = True
        mock_lock_cls.return_value = mock_lock
        mock_auth = MagicMock()
        mock_auth.login.return_value = MagicMock(authenticated=True)
        mock_auth_cls.return_value = mock_auth

        return run_pipeline(
            target_date=target_date,
            dry_run=dry_run,
            force_delivery=force_delivery,
            skip_time_check=True,
            single_attempt=True,
            enable_sheet_writes=True,
            state_path=env["state_path"],
            cache_dir=env["cache_root"],
        )


def test_scenario_a_single_missed_day_full_recovery(monkeypatch, tmp_path):
    """Scenario A: Dec 1 completed; Dec 2 missed -> running Dec 3 recovers Dec 2 & Dec 3 cleanly."""
    d1, d2, d3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)
    datasets = {
        d1: {"ss": [_make_ss_item(d1, "S1", 2000)], "sv": [_make_sv_item(d1, "V1", 100000)], "close": [_make_close_item(d1, "C1", mobile="9876543210")]},
        d2: {"ss": [_make_ss_item(d2, "S2", 3000)], "sv": [_make_sv_item(d2, "V2", 200000)], "close": [_make_close_item(d2, "C2", mobile="9876543211")]},
        d3: {"ss": [_make_ss_item(d3, "S3", 5000)], "sv": [_make_sv_item(d3, "V3", 300000)], "close": [_make_close_item(d3, "C3", mobile="9876543212")]},
    }
    digi_rows = [
        _make_digi_row(d1, "D1", "DIGIGOLD"),
        _make_digi_row(d2, "D2", "DIGIGOLD"),
        _make_digi_row(d3, "D3", "DIGIGOLD"),
        _make_digi_row(d2, "DS2", "DIGISILVER"),
        _make_digi_row(d3, "DS3", "DIGISILVER"),
    ]
    ss_d1 = [["TVL", "CL1", "G1", "S1", "CUST1", "01/12/2026", "TIRUNELVELI", "TIRUNELVELI", "2000", "9876543210", "NEW SWARNA SUBHIKSHAM", "STAFF", "55", ""]]
    sv_d1 = [["CPT", "CL2", "G1", "V1", "CUSTV1", "01/12/2026", "CHROMEPET SV", "CHROMEPET", "100000", "9876543211", "SWARNA VIRUKSHAM", "STAFF", "316", ""]]
    cls_d1 = [["01/12/2026", "CLOSED_C1", "C1", "9876543210", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TIRUNELVELI"]]

    env = _setup_env_and_workbooks(
        monkeypatch, tmp_path, datasets, digi_rows,
        ss_rows_dec=ss_d1, sv_rows_dec=sv_d1, cls_rows_dec=cls_d1,
    )
    store = CatchupStateStore(env["state_path"])
    for wf in ("subhiksham", "viruksham", "digigold", "digisilver", "closing", "rejoining"):
        store.mark_date_stage(wf, d1, status="COMPLETED", data_status="FETCHED_WITH_RECORDS", record_count=1, sheet_synced=True)

    rc = _run_harness(env, d3)
    assert rc == 0

    store.reload()
    for wf in ("subhiksham", "viruksham", "digigold", "digisilver", "closing", "rejoining"):
        assert store.get_last_successful_date(wf) == d3
        assert store.is_date_completed(wf, d2)
        assert store.is_date_completed(wf, d3)

    _, _, enr_t1_tot, _, enr_t2_tot = env["captured"]["enr_renders"][-1]
    assert enr_t1_tot["ss"] == 10000
    assert enr_t1_tot["sv"] == 600000
    assert enr_t2_tot["dg"] == 3
    assert enr_t2_tot["ds"] == 2
    # Verified S2 + S3 appended to SS - Dec and C2 + C3 appended to December - 2026
    assert "S2" in env["sheets"].get_existing_column_values("ENR_SHEET_ID", "SS - Dec", "D")
    assert "V2" in env["sheets"].get_existing_column_values("ENR_SHEET_ID", "SV - Dec", "D")
    assert len(env["sheets"].read_range("CLS_SHEET_ID", "December - 2026!A2:H")) == 3


def test_scenario_b_cross_month_and_two_day_gap(monkeypatch, tmp_path):
    """Scenario B: Nov 30 + Dec 1 missed -> Dec 2 run backfills Nov tab without leaking Nov rows into Dec totals."""
    nov29, nov30 = date(2026, 11, 29), date(2026, 11, 30)
    dec1, dec2 = date(2026, 12, 1), date(2026, 12, 2)
    datasets = {
        nov30: {"ss": [_make_ss_item(nov30, "S_NOV30", 9000)], "sv": [_make_sv_item(nov30, "V_NOV30", 50000)], "close": [_make_close_item(nov30, "C_NOV30")]},
        dec1: {"ss": [_make_ss_item(dec1, "S_DEC1", 1000)], "sv": [_make_sv_item(dec1, "V_DEC1", 100000)], "close": [_make_close_item(dec1, "C_DEC1")]},
        dec2: {"ss": [_make_ss_item(dec2, "S_DEC2", 2000)], "sv": [_make_sv_item(dec2, "V_DEC2", 200000)], "close": [_make_close_item(dec2, "C_DEC2")]},
    }
    digi_rows = [
        _make_digi_row(nov30, "DN30", "DIGIGOLD"),
        _make_digi_row(dec1, "DD1", "DIGIGOLD"),
        _make_digi_row(dec2, "DD2", "DIGIGOLD"),
        _make_digi_row(nov30, "DSN30", "DIGISILVER"),
        _make_digi_row(dec1, "DSD1", "DIGISILVER"),
        _make_digi_row(dec2, "DSD2", "DIGISILVER"),
    ]
    env = _setup_env_and_workbooks(
        monkeypatch, tmp_path, datasets, digi_rows, prior_month_tabs=True,
    )
    store = CatchupStateStore(env["state_path"])
    for wf in ("subhiksham", "viruksham", "digigold", "digisilver", "closing", "rejoining"):
        store.mark_date_stage(wf, nov29, status="COMPLETED", data_status="FETCHED_WITH_RECORDS", record_count=1, sheet_synced=True)

    rc = _run_harness(env, dec2)
    assert rc == 0

    # Prior-month Nov 30 rows landed in Nov tabs, NOT leaked into December MTD report!
    assert "S_NOV30" in env["sheets"].get_existing_column_values("ENR_SHEET_ID", "SS - Nov", "D")
    assert "S_NOV30" not in env["sheets"].get_existing_column_values("ENR_SHEET_ID", "SS - Dec", "D")
    assert len(env["sheets"].read_range("CLS_SHEET_ID", "November - 2026!A2:H")) == 1
    assert len(env["sheets"].read_range("CLS_SHEET_ID", "December - 2026!A2:H")) == 2

    _, _, enr_t1_tot, _, _ = env["captured"]["enr_renders"][-1]
    assert enr_t1_tot["ss"] == 3000  # Strictly Dec 1 + Dec 2, NEVER Nov 30 (9000)
    assert enr_t1_tot["sv"] == 300000


def test_scenario_c_multi_day_four_day_gap(monkeypatch, tmp_path):
    """Scenario C: Extended 4-day outage (Dec 2..Dec 5 missed) chronologically catches up on Dec 6."""
    d1 = date(2026, 12, 1)
    datasets = {
        date(2026, 12, day): {
            "ss": [_make_ss_item(date(2026, 12, day), f"SS_{day}", 1000 * day)],
            "sv": [_make_sv_item(date(2026, 12, day), f"SV_{day}", 100000)],
            "close": [_make_close_item(date(2026, 12, day), f"CL_{day}")],
        }
        for day in range(1, 7)
    }
    digi_rows = [
        _make_digi_row(date(2026, 12, day), f"DG_{day}", "DIGIGOLD") for day in range(1, 7)
    ] + [
        _make_digi_row(date(2026, 12, day), f"DS_{day}", "DIGISILVER") for day in range(1, 7)
    ]
    ss_d1 = [["TVL", "CL1", "G1", "SS_1", "C", "01/12/2026", "TIRUNELVELI", "TIRUNELVELI", "1000", "9876543210", "NEW SWARNA SUBHIKSHAM", "STAFF", "55", ""]]
    sv_d1 = [["CPT", "CL2", "G1", "SV_1", "C", "01/12/2026", "CHROMEPET SV", "CHROMEPET", "100000", "9876543211", "SWARNA VIRUKSHAM", "STAFF", "316", ""]]
    cls_d1 = [["01/12/2026", "C", "CL_1", "9900000001", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TIRUNELVELI"]]

    env = _setup_env_and_workbooks(
        monkeypatch, tmp_path, datasets, digi_rows,
        ss_rows_dec=ss_d1, sv_rows_dec=sv_d1, cls_rows_dec=cls_d1,
    )
    store = CatchupStateStore(env["state_path"])
    for wf in ("subhiksham", "viruksham", "digigold", "digisilver", "closing", "rejoining"):
        store.mark_date_stage(wf, d1, status="COMPLETED", data_status="FETCHED_WITH_RECORDS", record_count=1, sheet_synced=True)

    rc = _run_harness(env, date(2026, 12, 6))
    assert rc == 0

    ss_written = env["sheets"].read_range("ENR_SHEET_ID", "SS - Dec!A2:F")
    assert [row[3] for row in ss_written] == [f"SS_{day}" for day in range(1, 7)]  # Exact chronological order
    _, _, enr_t1_tot, _, _ = env["captured"]["enr_renders"][-1]
    assert enr_t1_tot["ss"] == sum(1000 * day for day in range(1, 7))
    assert enr_t1_tot["sv"] == 600000


def test_scenario_d_crash_corrupt_cache_and_checkpoint_restart(monkeypatch, tmp_path):
    """Scenario D: Corrupt/0-byte/unverified-empty cache rejected & re-fetched; partial checkpoint resumes cleanly."""
    d1, d2, d3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)

    # 1. Cache validator checks
    bad_dir = tmp_path / "cache_check" / "2026" / "12" / "02"
    bad_dir.mkdir(parents=True, exist_ok=True)
    zero_byte = bad_dir / "ss_02_data.json"
    zero_byte.write_bytes(b"")
    ok0, _, _ = validate_raw_cache_file(zero_byte, d2, date_keys=("SCHDATE",), required_keys=("MSNO",))
    assert not ok0

    trunc = bad_dir / "sv_02_data.json"
    trunc.write_text('[{"MSNO": "BROKEN', encoding="utf-8")
    ok_t, _, _ = validate_raw_cache_file(trunc, d2, date_keys=("SCHDATE",), required_keys=("MSNO",))
    assert not ok_t

    unverified_empty = bad_dir / "close_02_data.json"
    unverified_empty.write_text("[]", encoding="utf-8")
    ok_e, _, _ = validate_raw_cache_file(unverified_empty, d2, date_keys=("DOCDATE",), allow_unverified_empty=False)
    assert not ok_e

    # 2. Mid-recovery crash simulation (d1 COMPLETED, d2 FETCHED only, d3 PENDING, corrupt ss_02 cache on disk)
    datasets = {
        d1: {"ss": [_make_ss_item(d1, "S1", 1000)], "sv": [_make_sv_item(d1, "V1", 100000)], "close": [_make_close_item(d1, "C1")]},
        d2: {"ss": [_make_ss_item(d2, "S2", 2000)], "sv": [_make_sv_item(d2, "V2", 200000)], "close": [_make_close_item(d2, "C2")]},
        d3: {"ss": [_make_ss_item(d3, "S3", 3000)], "sv": [_make_sv_item(d3, "V3", 300000)], "close": [_make_close_item(d3, "C3")]},
    }
    digi_rows = [
        _make_digi_row(d1, "D1", "DIGIGOLD"), _make_digi_row(d2, "D2", "DIGIGOLD"), _make_digi_row(d3, "D3", "DIGIGOLD"),
        _make_digi_row(d3, "DS3", "DIGISILVER"),
    ]
    ss_d1 = [["TVL", "CL1", "G1", "S1", "C", "01/12/2026", "TIRUNELVELI", "TIRUNELVELI", "1000", "9876543210", "NEW SWARNA SUBHIKSHAM", "STAFF", "55", ""]]
    sv_d1 = [["CPT", "CL2", "G1", "V1", "C", "01/12/2026", "CHROMEPET SV", "CHROMEPET", "100000", "9876543211", "SWARNA VIRUKSHAM", "STAFF", "316", ""]]
    cls_d1 = [["01/12/2026", "C", "C1", "9900000001", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TIRUNELVELI"]]

    env = _setup_env_and_workbooks(
        monkeypatch, tmp_path, datasets, digi_rows,
        ss_rows_dec=ss_d1, sv_rows_dec=sv_d1, cls_rows_dec=cls_d1,
    )
    corrupt_d2_dir = env["cache_root"] / "2026" / "12" / "02"
    corrupt_d2_dir.mkdir(parents=True, exist_ok=True)
    (corrupt_d2_dir / "ss_02_data.json").write_text("{corrupt", encoding="utf-8")

    store = CatchupStateStore(env["state_path"])
    for wf in ("subhiksham", "viruksham", "digigold", "digisilver", "closing", "rejoining"):
        store.mark_date_stage(wf, d1, status="COMPLETED", data_status="FETCHED_WITH_RECORDS", record_count=1, sheet_synced=True)
    store.mark_date_stage("subhiksham", d2, status="FETCHED", data_status="FETCHED_WITH_RECORDS", record_count=1, sheet_synced=False)
    store.mark_date_stage("viruksham", d2, status="PENDING")
    store.mark_date_stage("closing", d3, status="COMPLETED", data_status="FETCHED_WITH_RECORDS", record_count=1, sheet_synced=True)
    # Contiguous last_successful_date must stop at d1 (cannot skip incomplete d2 even if closing d3 completed!)
    assert store.get_last_successful_date("closing") == d1

    rc = _run_harness(env, d3)
    assert rc == 0

    store.reload()
    assert store.get_last_successful_date("subhiksham") == d3
    assert store.get_last_successful_date("viruksham") == d3
    assert store.get_last_successful_date("closing") == d3
    # Validated atomic cache replaced the corrupt file
    ok_fixed, fixed_data, _ = validate_raw_cache_file(
        corrupt_d2_dir / "ss_02_data.json", d2, date_keys=("SCHDATE",), required_keys=("MSNO",)
    )
    assert ok_fixed and len(fixed_data) == 1
    assert len(env["sheets"].read_range("ENR_SHEET_ID", "SS - Dec!A2:F")) == 3  # No duplicate S1


def test_scenario_e_verified_zero_records_vs_unverified_failure(monkeypatch, tmp_path):
    """Scenario E: Legitimate 0-record missed day passes via verified sidecar; network error halts fail-closed."""
    d1, d2, d3 = date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)
    datasets = {
        d1: {"ss": [_make_ss_item(d1, "S1", 1000)], "sv": [_make_sv_item(d1, "V1", 100000)], "close": [_make_close_item(d1, "C1")]},
        d2: {"ss": [], "sv": [], "close": []},  # Zero-transaction holiday/quiet day!
        d3: {"ss": [_make_ss_item(d3, "S3", 4000)], "sv": [_make_sv_item(d3, "V3", 250000)], "close": [_make_close_item(d3, "C3")]},
    }
    digi_rows = [
        _make_digi_row(d1, "D1", "DIGIGOLD"),
        # Note d2 has ZERO DigiGold and ZERO DigiSilver rows while d3 is uploaded!
        _make_digi_row(d3, "D3", "DIGIGOLD"),
        _make_digi_row(d3, "DS3", "DIGISILVER"),
    ]
    ss_d1 = [["TVL", "CL1", "G1", "S1", "C", "01/12/2026", "TIRUNELVELI", "TIRUNELVELI", "1000", "9876543210", "NEW SWARNA SUBHIKSHAM", "STAFF", "55", ""]]
    sv_d1 = [["CPT", "CL2", "G1", "V1", "C", "01/12/2026", "CHROMEPET SV", "CHROMEPET", "100000", "9876543211", "SWARNA VIRUKSHAM", "STAFF", "316", ""]]
    cls_d1 = [["01/12/2026", "C", "C1", "9900000001", "NEW SWARNA SUBHIKSHAM", "5.0", "CLOSE", "TIRUNELVELI"]]

    env = _setup_env_and_workbooks(
        monkeypatch, tmp_path, datasets, digi_rows,
        ss_rows_dec=ss_d1, sv_rows_dec=sv_d1, cls_rows_dec=cls_d1,
    )
    store = CatchupStateStore(env["state_path"])
    for wf in ("subhiksham", "viruksham", "digigold", "digisilver", "closing", "rejoining"):
        store.mark_date_stage(wf, d1, status="COMPLETED", data_status="FETCHED_WITH_RECORDS", record_count=1, sheet_synced=True)

    rc = _run_harness(env, d3)
    assert rc == 0

    store.reload()
    rec_d2 = store.get_date_status("viruksham", d2)
    assert rec_d2 is not None and rec_d2.status == "COMPLETED" and rec_d2.data_status == "VERIFIED_ZERO_RECORDS"
    assert store.get_last_successful_date("digigold") == d3
    assert store.get_last_successful_date("digisilver") == d3
    # Verified zero-record sidecar file written cleanly
    assert (env["cache_root"] / "2026" / "12" / "02" / "sv_02_data.meta.json").is_file()

    # Now test fail-closed behavior when historical Innervex fetch actually errors out (NOT zero records!)
    err_tmp = tmp_path / "fail_closed"
    err_tmp.mkdir()
    datasets_fail = {
        d1: datasets[d1],
        d2: {"ss": [ConnectionError("ERP timeout")], "sv": [], "close": [_make_close_item(d2, "C2")]},
        d3: datasets[d3],
    }
    env_fail = _setup_env_and_workbooks(
        monkeypatch, err_tmp, datasets_fail, digi_rows,
        ss_rows_dec=ss_d1, sv_rows_dec=sv_d1, cls_rows_dec=cls_d1,
    )
    rc_fail = _run_harness(env_fail, d3)
    assert rc_fail == 2  # Enrollment halted cleanly while Closing still completed independently
    assert len(env_fail["captured"]["enr_renders"]) == 0
    assert len(env_fail["captured"]["cls_renders"]) == 1


def test_scenario_f_repeated_execution_idempotent(monkeypatch, tmp_path):
    """Scenario F: Re-running same completed target date writes 0 extra rows and produces identical report."""
    d1, d2 = date(2026, 12, 1), date(2026, 12, 2)
    datasets = {
        d1: {"ss": [_make_ss_item(d1, "S1", 2000)], "sv": [_make_sv_item(d1, "V1", 100000)], "close": [_make_close_item(d1, "C1")]},
        d2: {"ss": [_make_ss_item(d2, "S2", 3000)], "sv": [_make_sv_item(d2, "V2", 200000)], "close": [_make_close_item(d2, "C2")]},
    }
    digi_rows = [
        _make_digi_row(d1, "D1", "DIGIGOLD"), _make_digi_row(d2, "D2", "DIGIGOLD"),
        _make_digi_row(d2, "DS2", "DIGISILVER"),
    ]
    env = _setup_env_and_workbooks(monkeypatch, tmp_path, datasets, digi_rows)

    rc1 = _run_harness(env, d2)
    assert rc1 == 0
    appends_after_run1 = list(env["sheets"].append_calls)
    renders1 = env["captured"]["enr_renders"][-1]

    # Run 2 (even with force_delivery=True so Stage 7 re-evaluates end-to-end)
    rc2 = _run_harness(env, d2, force_delivery=True)
    assert rc2 == 0
    assert env["sheets"].append_calls == appends_after_run1  # Zero new sheet row appends!
    renders2 = env["captured"]["enr_renders"][-1]
    assert renders2[2] == renders1[2]  # Identical Table 1 totals
    assert renders2[4] == renders1[4]  # Identical Table 2 totals


def test_scenario_g_dec_1_to_6_regression_and_employee_mappings(monkeypatch, tmp_path):
    """Scenario G: Verify 3366/3539/3586 resolution, 3751 unmapped preservation, Dec 5 NGL SV recovery, & ROUND_HALF_UP."""
    cfg = load_config()
    resolver = LocationResolver(cfg.mappings, allow_digital_fallback=True)

    # Authoritative HR mappings: 3366 -> COIMBATORE, 3539 -> KANCHEEPURAM, 3586 -> NAGERCOIL; 3751 remains unmapped
    assert resolver.resolve(cost_name="APP", comm_code="3366", scheme_type="ss").branch == "COIMBATORE"
    assert resolver.resolve(cost_name="APP", comm_code="3366", scheme_type="sv").branch == "COIMBATORE"
    assert resolver.resolve(cost_name="APP", comm_code="3539", scheme_type="ss").branch == "KANCHEEPURAM"
    assert resolver.resolve(cost_name="APP", comm_code="3586", scheme_type="sv").branch == "NAGERCOIL"

    attr_3751 = resolver.resolve(cost_name="APP", comm_code="3751", scheme_type="ss")
    assert attr_3751.branch is None
    assert attr_3751.location_2 == "ONLINE"
    assert attr_3751.unresolved_code == "3751"

    # Excel/Sheets half-up rounding checks (603/6 = 100.5 -> 101; 1611/6 = 268.5 -> 269)
    assert _round_half_up(603, 6) == 101
    assert _round_half_up(1611, 6) == 269

    # Reproduce Dec 6 scenario: SS - Dec already curated Dec 1..6 (including row 146 3751 TIRUNELVELI ECOMM),
    # while SV - Dec has Dec 1..4 ONLY (missing Dec 5 including NGL27SCT/1264 ₹2,00,000!) and December - 2026 has Dec 1..4 ONLY.
    d5, d6 = date(2026, 12, 5), date(2026, 12, 6)
    ss_curated_rows = [
        ["TVL", f"CL_SS_D{day}", "G1", f"SS_D{day}", f"CUSTOMER_SS_D{day}", f"0{day}/12/2026", "TIRUNELVELI", "TIRUNELVELI", "1000", "9876543210", "NEW SWARNA SUBHIKSHAM", "STAFF", "55", ""]
        for day in range(1, 7)
    ]
    # Historical Row preserving manual TIRUNELVELI ECOMM for employee 3751
    ss_curated_rows.append(
        ["APP", "CA1", "G1", "APP27SCTM/2683323", "ARUN TEST", "02/12/2026", "TIRUNELVELI ECOMM", "APP", "1000", "9876543299", "NEW SWARNA SUBHIKSHAM", "ARUN B", "3751", ""]
    )
    sv_partial_rows = [
        ["CPT", f"V{day}", "G1", f"SV_D{day}", "NAME", f"0{day}/12/2026", "CHROMEPET SV", "CHROMEPET", "100000", "9876543211", "SWARNA VIRUKSHAM", "STAFF", "316", ""]
        for day in range(1, 5)
    ]
    cls_partial_rows = [
        [f"0{day}/12/2026", f"CL_D{day}", "CLOSED", "9900000001", "5.0", "NEW SWARNA SUBHIKSHAM", "CLOSE", "TIRUNELVELI"]
        for day in range(1, 5)
    ]

    datasets = {
        date(2026, 12, day): {
            "ss": [_make_ss_item(date(2026, 12, day), f"SS_D{day}", 1000)],
            "sv": [_make_sv_item(date(2026, 12, day), f"SV_D{day}", 100000)],
            "close": [_make_close_item(date(2026, 12, day), f"CL_D{day}")],
        }
        for day in range(1, 7)
    }
    # Add Dec 5 sole NGL Viruksham sale + Dec 5 App 3366 CBE + App 3586 NGL on Dec 6
    datasets[d5]["sv"].append(_make_sv_item(d5, "NGL27SCT/1264", 200000, costname="NAGERCOIL", commcode="3586", mobile="9876500001"))
    datasets[d6]["sv"].append(_make_sv_item(d6, "APP27SCT/999", 100000, costname="APP", commcode="3366", mobile="9876500002"))
    datasets[d6]["ss"].append(_make_ss_item(d6, "APP27SS/888", 5000, costname="APP", commcode="3539", mobile="9876500003"))

    digi_rows = [
        _make_digi_row(date(2026, 12, day), f"DG_{day}", "DIGIGOLD") for day in range(1, 7)
    ] + [
        _make_digi_row(date(2026, 12, day), f"DS_{day}", "DIGISILVER") for day in range(1, 7)
    ]

    env = _setup_env_and_workbooks(
        monkeypatch, tmp_path, datasets, digi_rows,
        ss_rows_dec=ss_curated_rows, sv_rows_dec=sv_partial_rows, cls_rows_dec=cls_partial_rows,
    )
    rc = _run_harness(env, d6)
    assert rc == 0

    _, t1, t1_tot, t2, t2_tot = env["captured"]["enr_renders"][-1]
    ngl_t1 = next(r for r in t1 if r["branch"] == "NGL")
    ngl_t2 = next(r for r in t2 if r["branch"] == "NGL")
    cbe_t1 = next(r for r in t1 if r["branch"] == "CBE")
    kanchi_t1 = next(r for r in t1 if r["branch"] == "KANCHI")
    tvl_t2 = next(r for r in t2 if r["branch"] == "TVL")

    # NGL Viruksham recovered 05/12 NGL27SCT/1264 (₹2,00,000) -> NO false 0!
    assert ngl_t1["sv"] == 200000
    assert ngl_t2["sv"] == 1
    # App 3366 resolved to CBE SV; App 3539 resolved to KANCHI SS
    assert cbe_t1["sv"] == 100000
    assert kanchi_t1["ss"] == 5000
    # Manual historical TIRUNELVELI ECOMM edit for 3751 on Dec 2 is preserved under TVL!
    assert tvl_t2["ss"] >= 7  # 6 TVL physical + 1 preserved 3751 TIRUNELVELI ECOMM
    # Missing Dec 5 + Dec 6 recovered into Closing sheet too!
    assert len(env["sheets"].read_range("CLS_SHEET_ID", "December - 2026!A2:H")) == 6
