"""Parse and validate the 'Runtime Config' tab into typed settings."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import pandas as pd

_RANGE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*-\s*(-?\d+(?:\.\d+)?)\s*$")


@dataclass(frozen=True)
class RuntimeConfig:
    """Typed view of Runtime Config. Values come only from the workbook."""

    values: dict[str, Any]

    def get(self, key: str) -> Any:
        return self.values[key]

    def __getitem__(self, key: str) -> Any:
        return self.values[key]

    @property
    def user_agent_is_placeholder(self) -> bool:
        return "contact-email" in str(self.values.get("USER_AGENT", ""))


def _to_bool(raw: str) -> bool:
    low = raw.strip().lower()
    if low in {"true", "yes", "1"}:
        return True
    if low in {"false", "no", "0"}:
        return False
    raise ValueError(f"not a boolean: {raw!r}")


def parse_runtime_config(df: pd.DataFrame, errors: list[str]) -> RuntimeConfig:
    """Convert the Runtime Config sheet to typed values, appending problems to ``errors``."""
    values: dict[str, Any] = {}
    for _, row in df.iterrows():
        key = str(row["Config Key"]).strip()
        raw = str(row["Default Value"]).strip()
        typ = str(row["Type"]).strip().lower()
        allowed = "" if pd.isna(row["Allowed / Range"]) else str(row["Allowed / Range"]).strip()
        try:
            if typ == "boolean":
                val: Any = _to_bool(raw)
            elif typ == "integer":
                val = int(raw)
            elif typ == "number":
                val = float(raw)
            else:
                val = raw
            m = _RANGE.match(allowed)
            if m and typ in {"integer", "number"}:
                lo, hi = float(m.group(1)), float(m.group(2))
                if not lo <= val <= hi:
                    raise ValueError(f"{val} outside allowed range {allowed}")
            elif typ == "string" and "|" in allowed:
                options = [o.strip() for o in allowed.split("|")]
                if val not in options:
                    raise ValueError(f"{val!r} not in {options}")
        except ValueError as exc:
            errors.append(f"Runtime Config[{key}]: {exc}")
            continue
        if key in values:
            errors.append(f"Runtime Config: duplicate key {key}")
        values[key] = val
    return RuntimeConfig(values)
