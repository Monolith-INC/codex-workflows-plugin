"""Identify a local work item by an unambiguous numeric branch reference."""

import re


def numeric_alias(ref: str, key: str) -> bool:
    match = re.fullmatch(r"[A-Z][A-Z0-9]*-([0-9]+)", key)
    return ref.isdecimal() and match is not None and int(ref) == int(match.group(1))
