"""Header-driven parser for BUFKIT sounding blocks.

BUFKIT profile values can be wrapped across physical lines. The header, not
an assumed fixed column order, defines the meaning of each value. This parser
fails closed when the header is incomplete or the numeric record is ragged.
"""
from __future__ import annotations

import pandas as pd

CANONICAL_FIELDS = (
    "PRES", "TMPC", "TMWC", "DWPC", "THTE",
    "DRCT", "SKNT", "OMEG", "CFRL", "HGHT",
)
FIELD_SET = set(CANONICAL_FIELDS)


def parse_bufkit_profile_block(block: list[str]) -> tuple[pd.DataFrame | None, str]:
    """Return a canonical-column DataFrame, or (None, reason).

    Header labels determine the source order. Numeric tokens are flattened
    across wrapped lines and regrouped using that discovered field count.
    Unknown, duplicated, missing, or ragged fields are rejected rather than
    silently shifted into the wrong meteorological columns.
    """
    header_idx = None
    for index, line in enumerate(block):
        tokens = line.strip().split()
        if tokens and tokens[0] == "PRES":
            header_idx = index
            break
    if header_idx is None:
        return None, "profile header not found"

    header_fields: list[str] = []
    header_end = header_idx
    for index in range(header_idx, min(len(block), header_idx + 3)):
        tokens = block[index].strip().split()
        if not tokens or any(token not in FIELD_SET for token in tokens):
            break
        header_fields.extend(tokens)
        header_end = index
        if len(header_fields) >= len(CANONICAL_FIELDS):
            break

    if len(header_fields) != len(CANONICAL_FIELDS):
        return None, (
            f"incomplete BUFKIT header: found {len(header_fields)} of "
            f"{len(CANONICAL_FIELDS)} field labels"
        )
    if len(set(header_fields)) != len(CANONICAL_FIELDS) or set(header_fields) != FIELD_SET:
        return None, f"unexpected or duplicate BUFKIT header fields: {header_fields}"

    numeric_values: list[float] = []
    started_values = False
    for raw_line in block[header_end + 1:]:
        parts = raw_line.split()
        if not parts:
            continue
        try:
            values = [float(value) for value in parts]
        except ValueError:
            if started_values:
                break
            continue
        numeric_values.extend(values)
        started_values = True

    if not numeric_values:
        return None, "no numeric profile values found"
    field_count = len(header_fields)
    remainder = len(numeric_values) % field_count
    if remainder:
        return None, (
            f"ragged numeric profile: {len(numeric_values)} values for "
            f"{field_count} fields (remainder {remainder})"
        )

    rows = [
        numeric_values[offset:offset + field_count]
        for offset in range(0, len(numeric_values), field_count)
    ]
    frame = pd.DataFrame(rows, columns=header_fields)
    return frame.loc[:, list(CANONICAL_FIELDS)], "ok"
