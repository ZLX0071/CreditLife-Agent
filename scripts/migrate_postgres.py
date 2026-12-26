"""Import a stopped SQLite runtime into an empty tenant schema."""
import argparse
import json
import os

from core.runtime import migrate_sqlite


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True)
    parser.add_argument("--tenant", required=True)
    args = parser.parse_args()
    dsn = os.environ.get("CREDITLIFE_POSTGRES_DSN")
    if not dsn:
        parser.error("missing CREDITLIFE_POSTGRES_DSN")
    print(json.dumps(migrate_sqlite(args.source, dsn, args.tenant), indent=2))


if __name__ == "__main__":
    main()
