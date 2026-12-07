import datetime
from pathlib import Path
import sys

project_root = Path(".").resolve()
sys.path.insert(0, str(project_root))

from app.core.config import load_config
from scripts.run_independent_daily_pipeline import download_innervex_data

config = load_config()
target_date = datetime.date(2026, 11, 16)
print("Downloading 16-Nov data...")
ss, sv, close, cached = download_innervex_data(config, target_date, force_download=False)
print(f"Downloaded 16-Nov successfully: SS={len(ss)}, SV={len(sv)}, Close={len(close)}, Cached={cached}")

