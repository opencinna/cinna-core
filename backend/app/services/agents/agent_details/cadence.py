"""Plain-language cadence for a schedule's five-field UTC cron string.

Deterministic and built from ``cron_string`` only: never from the schedule's
stored ``description`` or ``prompt``, which are free text that may carry
prompt content (plan §9 #6). Shapes it does not recognise read
"On a custom schedule (`<cron>` UTC)".
"""

from __future__ import annotations

import re

_DAY_NAMES = (
    "Sunday",
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
)
_DAY_ALIASES = {name[:3].lower(): index for index, name in enumerate(_DAY_NAMES)}
#: Characters a cron string may contain; anything else is not echoed back.
#: Letters only as three-letter day or month names, so no words get through.
_SAFE_FIELD_RE = re.compile(
    r"^(?:[0-9*/,\-]|(?<![A-Za-z])[A-Za-z]{3}(?![A-Za-z])){1,30}$"
)
_NUMBER_RE = re.compile(r"^\d{1,2}$")
_STEP_RE = re.compile(r"^\*/(\d{1,2})$")


def _number(field: str, low: int, high: int) -> int | None:
    if not _NUMBER_RE.match(field):
        return None
    value = int(field)
    return value if low <= value <= high else None


def _day(token: str) -> int | None:
    alias = _DAY_ALIASES.get(token.lower())
    if alias is not None:
        return alias
    value = _number(token, 0, 7)
    return None if value is None else value % 7


def _days(field: str) -> list[int] | None:
    """A day-of-week list (``1,3``, ``mon-fri``, ``2``) as sorted day indexes."""
    days: set[int] = set()
    for part in field.split(","):
        if "-" in part:
            start_token, _, end_token = part.partition("-")
            start, end = _day(start_token), _day(end_token)
            if start is None or end is None or start > end:
                return None
            days.update(range(start, end + 1))
        else:
            day = _day(part)
            if day is None:
                return None
            days.add(day)
    return sorted(days)


def _join(names: list[str]) -> str:
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


def _custom(cron_string: str) -> str:
    fields = cron_string.split()
    if len(fields) != 5 or not all(_SAFE_FIELD_RE.match(f) for f in fields):
        return "On a custom schedule"
    cron = " ".join(fields)
    return f"On a custom schedule (`{cron}` UTC)"


def describe_cron(cron_string: str | None) -> str:
    """English for the common shapes: every N minutes, hourly at :MM, every N
    hours, daily, weekdays, listed weekdays, monthly on day D."""
    if not isinstance(cron_string, str):
        return "On a custom schedule"
    fields = cron_string.split()
    if len(fields) != 5:
        return _custom(cron_string)
    minute, hour, dom, month, dow = fields
    if month != "*":
        return _custom(cron_string)

    if hour == "*" and dom == "*" and dow == "*":
        if minute == "*":
            return "Every minute"
        step = _STEP_RE.match(minute)
        if step:
            n = int(step.group(1))
            if 1 <= n <= 59:
                return "Every minute" if n == 1 else f"Every {n} minutes"
        at = _number(minute, 0, 59)
        if at is not None:
            return f"Every hour at :{at:02d} UTC"
        return _custom(cron_string)

    at_minute = _number(minute, 0, 59)
    if at_minute is None:
        return _custom(cron_string)

    hour_step = _STEP_RE.match(hour)
    if hour_step and dom == "*" and dow == "*":
        n = int(hour_step.group(1))
        if 1 <= n <= 23:
            every = "Every hour" if n == 1 else f"Every {n} hours"
            return f"{every} at :{at_minute:02d} UTC"
        return _custom(cron_string)

    at_hour = _number(hour, 0, 23)
    if at_hour is None:
        return _custom(cron_string)
    time = f"{at_hour:02d}:{at_minute:02d} UTC"

    if dom == "*" and dow == "*":
        return f"Daily at {time}"
    if dom == "*":
        days = _days(dow)
        if not days:
            return _custom(cron_string)
        if days == [1, 2, 3, 4, 5]:
            return f"Weekdays at {time}"
        if days == [0, 6]:
            return f"Weekends at {time}"
        if len(days) == 7:
            return f"Daily at {time}"
        return f"Every {_join([_DAY_NAMES[d] for d in days])} at {time}"
    if dow == "*":
        day_of_month = _number(dom, 1, 31)
        if day_of_month is not None:
            return f"Monthly on day {day_of_month} at {time}"
    return _custom(cron_string)
