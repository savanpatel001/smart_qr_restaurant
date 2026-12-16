"""Automated database backup CLI for DineFlow QR (MySQL & SQLite)."""

import argparse
from datetime import datetime, timezone
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from urllib.parse import urlparse

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from config import BASE_DIR, build_mysql_uri


def backup_sqlite(db_path: Path, dest_file: Path) -> None:
    if not db_path.exists():
        raise FileNotFoundError(f"SQLite database not found at: {db_path}")
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(db_path)) as src_conn:
        with sqlite3.connect(str(dest_file)) as dst_conn:
            src_conn.backup(dst_conn)


def backup_mysql(uri: str, dest_file: Path) -> None:
    parsed = urlparse(uri.replace("mysql+pymysql://", "mysql://", 1))
    host = parsed.hostname or "127.0.0.1"
    port = str(parsed.port or 3306)
    user = parsed.username or ""
    password = parsed.password or ""
    db_name = (parsed.path or "/smart_qr_restaurant").lstrip("/")

    cmd = [
        "mysqldump",
        "--single-transaction",
        "--routines",
        "--triggers",
        f"--host={host}",
        f"--port={port}",
    ]
    if user:
        cmd.append(f"--user={user}")
    cmd.append(db_name)

    env = os.environ.copy()
    if password:
        env["MYSQL_PWD"] = password

    dest_file.parent.mkdir(parents=True, exist_ok=True)
    with dest_file.open("wb") as out_fh:
        proc = subprocess.run(cmd, stdout=out_fh, stderr=subprocess.PIPE, env=env, check=False)
    if proc.returncode != 0:
        dest_file.unlink(missing_ok=True)
        raise RuntimeError(f"mysqldump failed: {proc.stderr.decode(errors='replace').strip()}")


def run_backup(output_dir: str | None = None, db_uri: str | None = None) -> Path:
    uri = db_uri or build_mysql_uri()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_dir = Path(output_dir) if output_dir else (BASE_DIR / "backups")

    if uri.startswith("sqlite:///"):
        raw_path = uri[len("sqlite:///") :]
        db_path = Path(raw_path)
        dest = out_dir / f"dineflow_sqlite_{stamp}.db"
        backup_sqlite(db_path, dest)
        return dest

    dest = out_dir / f"dineflow_mysql_{stamp}.sql"
    backup_mysql(uri, dest)
    return dest


def main():
    parser = argparse.ArgumentParser(description="Create a consistent DineFlow QR database backup.")
    parser.add_argument("--output-dir", default="", help="Directory to store timestamped backups (default: ./backups)")
    args = parser.parse_args()
    out_file = run_backup(args.output_dir or None)
    print(f"[backup] Created backup: {out_file}")


if __name__ == "__main__":
    main()
