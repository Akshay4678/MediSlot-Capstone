"""Delete the leftover per-patient counter items (slot_id starting with "COUNT#") from the waitlist table.

Usage:  python scripts/purge_waitlist_counters.py <waitlist-table-name> [--yes]
Without --yes it only lists what it would delete. Real queue rows are never touched.
"""
import sys

import boto3
from boto3.dynamodb.conditions import Attr


def main(argv):
    if not argv:
        sys.exit(__doc__)
    table, apply = boto3.resource("dynamodb").Table(argv[0]), "--yes" in argv
    found, kwargs = [], {"FilterExpression": Attr("slot_id").begins_with("COUNT#"),
                         "ProjectionExpression": "slot_id, patient_id"}
    while True:
        page = table.scan(**kwargs)
        found += page.get("Items", [])
        if "LastEvaluatedKey" not in page:
            break
        kwargs["ExclusiveStartKey"] = page["LastEvaluatedKey"]
    for item in found:
        print(("deleting " if apply else "would delete ") + item["slot_id"])
        if apply:
            table.delete_item(Key={"slot_id": item["slot_id"], "patient_id": item["patient_id"]})
    print(f"{len(found)} counter item(s) {'deleted' if apply else 'found (run again with --yes to delete)'}")


if __name__ == "__main__":
    main(sys.argv[1:])
