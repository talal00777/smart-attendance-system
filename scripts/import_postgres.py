"""Copy an offline schema-5 SQLite database into an empty PostgreSQL destination."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app_v3 import create_app
from attendance.v3.db import initialize
from attendance.v3.import_sqlite import import_sqlite


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--source-offline', action='store_true', help='Confirm both source and destination applications are stopped')
    args = parser.parse_args()
    if not args.source_offline:
        parser.error('Stop both applications, then use --source-offline. The command never stops a live service.')
    app = create_app()
    if not app.config['DATABASE_URL']:
        parser.error('Set ATTENDANCE_DATABASE_URL privately; do not put credentials in command arguments.')
    with app.app_context():
        initialize()
        counts = import_sqlite(args.source)
    print(json.dumps({'verified': True, 'source_modified': False, 'row_counts': counts}, indent=2))


if __name__ == '__main__':
    try: main()
    except (ValueError, sqlite3.DatabaseError):
        print('Import refused or failed; source retained and destination import rolled back. Check source version, empty destination and database availability.', file=sys.stderr)
        raise SystemExit(1)
