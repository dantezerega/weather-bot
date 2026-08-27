"""Strike parsing. Ported verbatim from probe.py:parse_strike / verify.py:threshold."""
from __future__ import annotations

import re

from .types import Strike


def parse_strike(title: str) -> Strike | None:
    t = title.replace("≥", ">=").replace("≤", "<=")
    if m := re.search(r"([<>]=?)\s*(-?\d+)\s*°", t):
        return Strike("gt" if ">" in m.group(1) else "lt", int(m.group(2)), None)
    if m := re.search(r"(-?\d+)\s*-\s*(-?\d+)\s*°", t):
        return Strike("range", int(m.group(1)), int(m.group(2)))
    return None
