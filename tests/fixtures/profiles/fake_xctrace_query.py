"""A stand-in for `xcrun xctrace` answering queries, run as a real subprocess
by tests/test_profile_query.py (#616).

Each call appends its arguments, as JSON, to <the trace's parent>/argv.jsonl,
so a test reads exactly what quern asked. It prints the file named by
FAKE_QUERY_OUT, and exits FAKE_QUERY_RC (default 0) after writing
FAKE_QUERY_ERR to stderr, which is how real xctrace refuses: for a track that
is not there, exit 1 and "No top-level track matched ... Tracks available at
this level: ..." (measured, Xcode 27.2). FAKE_QUERY_SLEEP_S makes it slow.
"""

import json
import os
import sys
import time
from pathlib import Path


def main() -> int:
    args = sys.argv[1:]
    trace = Path(args[args.index("--input") + 1])
    with (trace.parent / "argv.jsonl").open("a") as f:
        f.write(json.dumps(args) + "\n")
    # A query xctrace takes too long over, as a whole call tree can.
    time.sleep(float(os.environ.get("FAKE_QUERY_SLEEP_S", "0")))
    out = os.environ.get("FAKE_QUERY_OUT")
    if out:
        sys.stdout.write(Path(out).read_text())
    sys.stderr.write(os.environ.get("FAKE_QUERY_ERR", ""))
    return int(os.environ.get("FAKE_QUERY_RC", "0"))


if __name__ == "__main__":
    sys.exit(main())
