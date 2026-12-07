import os
import hashlib
import json
import datetime
from pathlib import Path

dates = ['2026-11-12', '2026-11-13', '2026-11-14', '2026-11-15']

def file_info(p):
    if not p.exists():
        return None
    stat = p.stat()
    h = hashlib.sha256(p.read_bytes()).hexdigest()
    tz = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    mtime = datetime.datetime.fromtimestamp(stat.st_mtime, tz).isoformat()
    ctime = datetime.datetime.fromtimestamp(stat.st_ctime, tz).isoformat()
    return {'path': str(p), 'size': stat.st_size, 'mtime': mtime, 'ctime': ctime, 'sha256': h}

# Load telegram history
hist_file = Path('data/delivery/telegram_history.json')
tg_history = json.loads(hist_file.read_text(encoding='utf-8')).get('deliveries', [])

print("================================================================================")
print("FORENSIC PROVENANCE AUDIT: 12/11/2026 - 15/11/2026")
print("================================================================================")

for d in dates:
    print(f"\n=================== REPORT DATE: {d} ===================")
    compact = d.replace('-', '')
    y, m, day = d.split('-')
    
    # 1. Raw files
    raw_dir = Path('data/raw') / y / m / day
    raw_files = list(raw_dir.glob('*.json')) if raw_dir.exists() else []
    print(f"1. RAW FILES DIRECTORY: {raw_dir}")
    for rf in sorted(raw_files):
        info = file_info(rf)
        with open(rf, 'r', encoding='utf-8') as f:
            data = json.load(f)
        count = len(data) if isinstance(data, list) else len(data.get('data', [])) if isinstance(data, dict) else -1
        # Check first record sample
        sample = data[0] if isinstance(data, list) and data else {}
        date_fields = {k: v for k, v in sample.items() if 'DATE' in k.upper()}
        print(f"   - File: {rf.name}")
        print(f"     Path: {rf}")
        print(f"     Size: {info['size']:,} bytes | Records: {count}")
        print(f"     Created: {info['ctime']} | Modified: {info['mtime']}")
        print(f"     SHA-256: {info['sha256']}")
        print(f"     Sample Date Fields: {date_fields}")

    # 2. Closing Snapshots
    snap_p = Path('data/snapshots/closing') / f"closing_snapshot_{compact}.json"
    print(f"\n2. CLOSING SNAPSHOT: {snap_p.name}")
    if snap_p.exists():
        sinfo = file_info(snap_p)
        with open(snap_p, 'r', encoding='utf-8') as f:
            sdata = json.load(f)
        records = sdata.get('records', [])
        print(f"   Path: {snap_p}")
        print(f"   Size: {sinfo['size']:,} bytes | Records: {len(records)}")
        print(f"   Created: {sinfo['ctime']} | Modified: {sinfo['mtime']}")
        print(f"   Snapshot ID: {sdata.get('snapshot_id')} | Target Date: {sdata.get('target_date')}")
        print(f"   SHA-256: {sinfo['sha256']}")
    else:
        print(f"   NOT FOUND")

    # 3. Generated Screenshots
    print(f"\n3. SCREENSHOTS:")
    enr_img = Path('data/screenshots') / f"enrollment_report_{compact}.png"
    close_img = Path('data/screenshots') / f"closing_rejoining_report_{compact}.png"
    for img_p in [enr_img, close_img]:
        if img_p.exists():
            iinfo = file_info(img_p)
            print(f"   - {img_p.name}")
            print(f"     Path: {img_p}")
            print(f"     Size: {iinfo['size']:,} bytes")
            print(f"     Created: {iinfo['ctime']} | Modified: {iinfo['mtime']}")
            print(f"     SHA-256: {iinfo['sha256']}")
        else:
            print(f"   - {img_p.name}: NOT FOUND")

    # 4. Telegram Delivery History
    print(f"\n4. TELEGRAM DELIVERIES RECORDED:")
    deliveries = [entry for entry in tg_history if entry.get('report_date') == d]
    for deliv in deliveries:
        print(f"   - Recipient: {deliv.get('chat_id')} | Channel: {deliv.get('channel')} | Status: {deliv.get('status')}")
        print(f"     Message ID: {deliv.get('message_id')} | Timestamp: {deliv.get('timestamp')}")
        print(f"     Attachments: {deliv.get('attachments')}")
