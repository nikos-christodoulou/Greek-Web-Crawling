#!/usr/bin/env python3
"""
Copy a crawler database safely while the crawler is running, every hour.

  python backup.py greek_sites_B.db                 # every 60 min, keeps the last 6 copies
  python backup.py greek_sites_B.db --every 30 --keep 10

Copies go to backups/. Uses SQLite's backup API, which is safe on a database
that is being written. Stop with Ctrl-C.
"""
import argparse
import glob
import os
import sqlite3
import time


def backup_once(db: str, folder: str, keep: int) -> str:
    os.makedirs(folder, exist_ok=True)
    name = os.path.splitext(os.path.basename(db))[0]
    out = os.path.join(folder, f"{name}_{time.strftime('%Y%m%d_%H%M')}.db")
    src, dst = sqlite3.connect(db), sqlite3.connect(out)
    with dst:
        src.backup(dst)
    src.close()
    dst.close()
    old = sorted(glob.glob(os.path.join(folder, f"{name}_*.db")))[:-keep]
    for p in old:
        os.remove(p)
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("db")
    ap.add_argument("--every", type=float, default=60, help="minutes between copies (default 60)")
    ap.add_argument("--keep", type=int, default=6, help="copies to keep (default 6)")
    ap.add_argument("--folder", default="backups")
    a = ap.parse_args()
    while True:
        out = backup_once(a.db, a.folder, a.keep)
        print(time.strftime("%a %H:%M"), "saved", out, flush=True)
        time.sleep(a.every * 60)


if __name__ == "__main__":
    main()
