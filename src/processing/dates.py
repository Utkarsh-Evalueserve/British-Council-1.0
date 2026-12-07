"""User-selected publication dates (UTC). Nothing runs for dates the user did not enter."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

MAX_DATES = 62


@dataclass(frozen=True)
class DateSelection:
    """An exact set of calendar dates (UTC)."""

    dates: tuple[date, ...]

    @property
    def start(self) -> datetime:
        return datetime.combine(min(self.dates), datetime.min.time(), tzinfo=timezone.utc)

    @property
    def end(self) -> datetime:
        """Exclusive upper bound (midnight after the latest date)."""
        return datetime.combine(max(self.dates), datetime.min.time(), tzinfo=timezone.utc) + timedelta(days=1)

    def contains(self, dt: datetime | None) -> bool:
        """True only if ``dt`` is known and falls on a selected date. Undated items never match."""
        if dt is None:
            return False
        d = dt.astimezone(timezone.utc).date() if dt.tzinfo else dt.date()
        return d in self.dates

    def label(self) -> str:
        """Short text for messages and file names."""
        ds = sorted(self.dates)
        if len(ds) == 1:
            return ds[0].isoformat()
        if (ds[-1] - ds[0]).days + 1 == len(ds):
            return f"{ds[0].isoformat()}_to_{ds[-1].isoformat()}"
        return "_".join(d.isoformat() for d in ds)


def parse_dates(spec: str, today: date | None = None) -> DateSelection:
    """Parse '2026-12-05', '2026-12-03,2026-12-05' or '2026-12-01..2026-12-05' (mixable).

    'today' and 'yesterday' (UTC) are accepted only when typed explicitly, e.g. in a scheduled task.
    """
    today = today or datetime.now(timezone.utc).date()
    found: set[date] = set()
    for part in (p.strip() for p in spec.replace(";", ",").split(",") if p.strip()):
        try:
            if part.lower() in {"today", "yesterday"}:   # optional shortcuts for scheduled tasks (UTC)
                found.add(today - timedelta(days=1 if part.lower() == "yesterday" else 0))
            elif ".." in part:
                a, b = (date.fromisoformat(x.strip()) for x in part.split("..", 1))
                if b < a:
                    raise ValueError(f"range end before start: {part}")
                found.update(a + timedelta(days=i) for i in range((b - a).days + 1))
            else:
                found.add(date.fromisoformat(part))
        except ValueError as exc:
            raise ValueError(f"Bad date '{part}': use YYYY-MM-DD (or a..b for a range). {exc}") from None
    if not found:
        raise ValueError("No dates given.")
    if max(found) > today:
        raise ValueError(f"Date {max(found).isoformat()} is in the future (today is {today.isoformat()} UTC).")
    if len(found) > MAX_DATES:
        raise ValueError(f"{len(found)} dates selected; the limit is {MAX_DATES} per run.")
    return DateSelection(tuple(sorted(found)))
