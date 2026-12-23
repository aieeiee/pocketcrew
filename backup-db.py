#!/usr/bin/env python3
"""Daily SQLite backup of the gateway DB, keep 14 days.

Backups are owner-only (600, folder 700): a backup is a full copy of
the job/message database (#524/#550). Contents are never printed.
"""
import os
import sqlite3
from datetime import datetime
from pathlib import Path

os.umask(0o077)
base = Path(__file__).parent
folder = base / "backups"
folder.mkdir(exist_ok=True, mode=0o700)
folder.chmod(0o700)
dest = folder / f"gateway-{datetime.now():%Y%m%d}.db"
src = sqlite3.connect(base / "gateway.db")
out = sqlite3.connect(dest)
with out:
    src.backup(out)
out.close()
src.close()
dest.chmod(0o600)
for old in sorted(folder.glob("gateway-*.db"))[:-14]:
    old.unlink()
for kept in folder.glob("gateway-*.db"):
    if kept.is_file() and not kept.is_symlink():
        kept.chmod(0o600)
db_file = base / "gateway.db"
if db_file.exists():
    db_file.chmod(0o600)
print(dest)
