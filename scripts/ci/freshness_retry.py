#!/usr/bin/env python3
"""Rerun a git or gh call that failed transiently: HTTP 429 or 5xx, or a DNS,
connection or timeout fault. `freshness_retry.py COMMAND...` wraps a command."""
import re
import subprocess
import sys
import time

PAUSES = (2, 4, 8)
STATUS = re.compile(r"(?:\bHTTP|returned error:) ?(\d{3})\b")
NETWORK = re.compile(
    r"could not resolve host|no such host|name resolution|name or service not known"
    r"|connection (?:refused|reset|timed out)|failed to connect|could(?: not|n't) connect"
    r"|error connecting to|timed out|\btimeout\b|early eof|unexpected eof"
    r"|hung up unexpectedly|handshake", re.IGNORECASE)


def transient(detail):
    status = STATUS.search(detail)
    if status:
        return status.group(1) == "429" or status.group(1).startswith("5")
    return NETWORK.search(detail) is not None


def retry(attempt, what, failures):
    for pause in (*PAUSES, None):
        try:
            return attempt()
        except failures as error:
            if pause is None or not transient(str(error)):
                raise
            print(f"{what} failed, retrying in {pause}s: {error}", file=sys.stderr)
            time.sleep(pause)
    raise AssertionError("unreachable")


class CommandFailed(Exception):
    def __init__(self, done):
        super().__init__(done.stderr.decode("utf-8", "replace").strip()
                         or f"exited {done.returncode}")
        self.done = done


def main(argv):
    def attempt():
        done = subprocess.run(argv[1:], capture_output=True, check=False)
        if done.returncode:
            raise CommandFailed(done)
        return done
    try:
        done = retry(attempt, " ".join(argv[1:3]), CommandFailed)
    except CommandFailed as failure:
        done = failure.done
    sys.stdout.buffer.write(done.stdout)
    sys.stderr.buffer.write(done.stderr)
    return done.returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv))
