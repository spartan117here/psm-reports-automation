import json, datetime
from pathlib import Path
import sys
sys.path.insert(0, str(Path('.').resolve()))
from app.core.config import load_config
from app.google_sheets.client import GoogleApiSheetsService
from app.google_sheets.monthly_source import MonthlySourceDiscovery
from app.processing.rejoining import RejoiningMatchingEngine, combine_closing_records
from app.repositories.snapshots import SnapshotManager
from scripts.run_independent_daily_pipeline import download_innervex_data
import os

config = load_config()
sheets = GoogleApiSheetsService('secrets/service_account.json', read_only=True)
close_id = os.getenv('GOOGLE_SHEET_CLOSED_REJOINING_ID')

for d in [16, 17, 18]:
    dt = datetime.date(2026, 11, d)
    discovery = MonthlySourceDiscovery(sheets)
    info = discovery.discover_sources(dt, os.getenv('GOOGLE_SHEET_NEW_ENROLLMENT_ID'), close_id, os.getenv('GOOGLE_SHEET_DIGI_ID'), False)
    sheet_close = sheets.read_range(close_id, f"'{info.closing_tab_name}'!A2:H")
    _, _, close_day, _ = download_innervex_data(config, dt, False)
    snap = SnapshotManager('data/snapshots').get_or_create_snapshot('closing', dt, sheet_close, f'{close_id}::{info.closing_tab_name}')
    comb = combine_closing_records(snap.records, close_day, dt, False)
    matcher = RejoiningMatchingEngine(dt, mode='month_to_date', snapshot_id=snap.snapshot_id, snapshot_hash=snap.sha256)
    res = matcher.process(comb, [], [])
    sh_rows = []
    for r in res.table3_scheme_rows:
        sv_cnt = sum(cnt for sch, cnt in r.scheme_counts.items() if 'VIRUKSHAM' in sch.upper() or sch.upper().startswith('SV'))
        ss_cnt = sum(cnt for sch, cnt in r.scheme_counts.items() if not ('VIRUKSHAM' in sch.upper() or sch.upper().startswith('SV')))
        sh_rows.append((r.showroom, ss_cnt, sv_cnt, ss_cnt + sv_cnt))
    tot_ss = sum(x[1] for x in sh_rows)
    tot_sv = sum(x[2] for x in sh_rows)
    print(f'Date: {dt.isoformat()} | Total Closed: {res.total_closed_count} | SS: {tot_ss} | SV: {tot_sv} | Sum: {tot_ss + tot_sv}')
    for x in sh_rows:
        print(f'   {x[0]:10} SS: {x[1]:5} | SV: {x[2]:5} | Total: {x[3]:5}')

