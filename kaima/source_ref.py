"""Caller supplied logical names, never filesystem paths or receipt keys."""

import re


def valid_source_ref(value):
    # Task 5 needs a logical filename, not a path or a new identity resolver.
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}", value) is not None
