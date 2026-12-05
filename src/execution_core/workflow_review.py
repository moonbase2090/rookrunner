# SPDX-License-Identifier: MIT

"""Parse public review verdicts without granting execution authority."""

import re


_VERDICT = re.compile(r"(SHIP|CHANGES) at ([0-9a-f]{40}|[0-9a-f]{64})(?:[.:]?(?:[ \t]+[^\r\n]*)?)?")


def head_verdict(body, head):
    """Return a verdict only when its first line names this full head.

    Identity, independence, and API provenance must be established by the
    caller. A matching string alone never authorizes a workflow change.
    """

    if not isinstance(body, str) or not body.strip():
        return None
    lines = body.strip().splitlines()
    if any(re.match(r"(?:SHIP|CHANGES)\b", line.strip()) for line in lines[1:]):
        return None
    match = _VERDICT.fullmatch(lines[0])
    if match is None or match[2] != head:
        return None
    return match[1]
