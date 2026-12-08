#!/usr/bin/env python3
"""Back up every RDS table to CSV, empty the tables (schema stays), and load the CSV back.

    python scripts/db_backup_wipe_restore.py backup   [--dir backup]   # tables -> backup/*.csv + backup/_schema.sql
    python scripts/db_backup_wipe_restore.py wipe     [--dir backup]   # empties all tables (asks first; needs a backup)
    python scripts/db_backup_wipe_restore.py restore  [--dir backup]   # creates missing tables, loads the CSV files

Connection (environment variables, the same names the app uses):
    DB_HOST  DB_NAME  DB_USER  DB_PASSWORD  [DB_PORT=3306]

The database is private, so run this on a machine inside the VPC (for example the EC2 web server) or through an SSH tunnel.
NULL is written as \\N so it can be told apart from an empty string.
"""

import argparse
import csv
import os
import sys
from pathlib import Path

import pymysql

NULL = "\\N"


def connect():
    env = os.environ
    missing = [k for k in ("DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD") if not env.get(k)]
    if missing:
        sys.exit(f"Set these environment variables first: {', '.join(missing)}")
    return pymysql.connect(host=env["DB_HOST"], user=env["DB_USER"], password=env["DB_PASSWORD"],
                           database=env["DB_NAME"], port=int(env.get("DB_PORT", "3306")), charset="utf8mb4",
                           ssl={"check_hostname": False}, autocommit=False)


def tables(cur):
    cur.execute("SHOW FULL TABLES WHERE Table_type = 'BASE TABLE'")
    return [row[0] for row in cur.fetchall()]


def backup(conn, folder):
    folder.mkdir(parents=True, exist_ok=True)
    schema = []
    with conn.cursor() as cur:
        for table in tables(cur):
            cur.execute(f"SHOW CREATE TABLE `{table}`")
            schema.append(cur.fetchone()[1].replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS", 1) + ";")
            cur.execute(f"SELECT * FROM `{table}`")
            rows, columns = cur.fetchall(), [c[0] for c in cur.description]
            with open(folder / f"{table}.csv", "w", newline="", encoding="utf-8") as fh:
                out = csv.writer(fh)
                out.writerow(columns)
                out.writerows([NULL if v is None else v for v in row] for row in rows)
            print(f"saved   {table:<35} {len(rows)} rows")
    (folder / "_schema.sql").write_text("\n\n".join(schema), encoding="utf-8")
    print(f"schema  -> {folder / '_schema.sql'}")


def wipe(conn, folder):
    if not (folder / "_schema.sql").exists():
        sys.exit(f"No backup found in {folder}. Run 'backup' first; nothing was deleted.")
    if input(f"This EMPTIES every table of {os.environ['DB_NAME']}. Type the database name to continue: ") != os.environ["DB_NAME"]:
        sys.exit("Cancelled, nothing was deleted.")
    with conn.cursor() as cur:
        cur.execute("SET FOREIGN_KEY_CHECKS = 0")
        for table in tables(cur):
            cur.execute(f"TRUNCATE TABLE `{table}`")
            print(f"emptied {table}")
        cur.execute("SET FOREIGN_KEY_CHECKS = 1")
    conn.commit()


def restore(conn, folder):
    schema_file = folder / "_schema.sql"
    if not schema_file.exists():
        sys.exit(f"{schema_file} not found. Run 'backup' first.")
    with conn.cursor() as cur:
        cur.execute("SET FOREIGN_KEY_CHECKS = 0")
        for statement in schema_file.read_text(encoding="utf-8").split(";\n\n"):
            if statement.strip():
                cur.execute(statement.strip().rstrip(";"))  # IF NOT EXISTS: existing tables are left alone
        for path in sorted(folder.glob("*.csv")):
            table = path.stem
            with open(path, newline="", encoding="utf-8") as fh:
                reader = csv.reader(fh)
                columns = next(reader)
                rows = [[None if v == NULL else v for v in row] for row in reader]
            cur.execute(f"TRUNCATE TABLE `{table}`")  # so running restore twice never duplicates rows
            if rows:
                marks = ", ".join(["%s"] * len(columns))
                names = ", ".join(f"`{c}`" for c in columns)
                cur.executemany(f"INSERT INTO `{table}` ({names}) VALUES ({marks})", rows)
            print(f"loaded  {table:<35} {len(rows)} rows")
        cur.execute("SET FOREIGN_KEY_CHECKS = 1")
    conn.commit()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["backup", "wipe", "restore"])
    parser.add_argument("--dir", default="backup", help="folder for the CSV files (default: backup)")
    args = parser.parse_args()
    conn = connect()
    try:
        {"backup": backup, "wipe": wipe, "restore": restore}[args.action](conn, Path(args.dir))
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
