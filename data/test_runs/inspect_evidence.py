import hashlib
import os
import datetime
from pathlib import Path
import json

print("=== SCREENSHOT METADATA & SHA256 ===")
p = Path("data/screenshots")
for f in sorted(p.glob("*2026111[678]*.png")):
    h = hashlib.sha256(f.read_bytes()).hexdigest()
    stat = f.stat()
    mtime = datetime.datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    ctime = datetime.datetime.fromtimestamp(stat.st_ctime).strftime("%Y-%m-%d %H:%M:%S")
    print(f"File: {f.name}")
    print(f"  Path: {f.resolve()}")
    print(f"  Size: {stat.st_size:,} bytes")
    print(f"  Last Modified: {mtime}")
    print(f"  Created:       {ctime}")
    print(f"  SHA256:        {h}")

print("\n=== ARTIFACT DIRECTORY SCREENSHOTS ===")
art_p = Path(r"C:\Users\spart\.gemini\antigravity\brain\cc6f0772-2bef-483f-8b4b-98f76ce1a3e7")
for f in sorted(art_p.glob("*2026111[678]*.png")):
    h = hashlib.sha256(f.read_bytes()).hexdigest()
    stat = f.stat()
    mtime = datetime.datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    print(f"File: {f.name} | Size: {stat.st_size:,} bytes | SHA256: {h[:16]}... | MTime: {mtime}")

import sys
project_root = Path(".").resolve()
sys.path.insert(0, str(project_root))

print("\n=== TELEGRAM DELIVERY HISTORY VIA CHANNEL ===")
from app.delivery.telegram import TelegramDeliveryChannel
from app.core.config import load_config
cfg = load_config()
channel = TelegramDeliveryChannel(config=cfg.app.telegram)
print("History file path:", channel._history.history_file.resolve())
print("Exists:", channel._history.history_file.exists())
if channel._history.history_file.exists():
    with open(channel._history.history_file, "r", encoding="utf-8") as f:
        data = json.load(f)
    deliveries = data.get("deliveries", [])
    print(f"Total entries in history: {len(deliveries)}")
    for d in deliveries:
        print(f"  {d.get('report_date')} | Chat: {d.get('chat_id')} | Status: {d.get('status')} | MsgId: {d.get('message_id')} | Attachments: {d.get('attachments')}")
else:
    print("History file does not exist yet (no live deliveries recorded).")
