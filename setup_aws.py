#!/usr/bin/env python
r"""Shortcut for ``bulkmail.py setup-aws`` - provisions SNS topic, SQS queue and SES configuration set."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bulkmail.cli import main  # noqa: E402

for _stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

if __name__ == "__main__":
    main(["setup-aws", *sys.argv[1:]])
