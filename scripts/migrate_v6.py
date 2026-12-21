"""Run with python -m scripts.migrate_v6 SOURCE [--output NEW --backup SNAPSHOT]."""
import argparse
import json
import sqlite3

from app.v6_migration import inspect_database, migrate
from app.v6_opening import MigrationError


def main():
    parser = argparse.ArgumentParser(description="Offline v1 to sealed V6 opening. Default: read-only dry run.")
    parser.add_argument("source")
    parser.add_argument("--output", help="new DB path (never activated automatically)")
    parser.add_argument("--backup", help="separate pre-migration snapshot")
    args = parser.parse_args()
    if bool(args.output) != bool(args.backup):
        parser.error("--output and --backup must be supplied together")
    try:
        result = (migrate(args.source, args.output, args.backup)
                  if args.output else inspect_database(args.source))
    except MigrationError as exc:
        parser.exit(1, f"Migration refused: {exc}\n")
    except (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError, KeyError, ArithmeticError) as exc:
        reason = getattr(exc, "sqlite_errorname", type(exc).__name__)
        parser.exit(1, f"Migration refused: {reason}\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
