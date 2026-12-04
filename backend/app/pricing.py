"""Language pricing and the rate captured when a task is charged."""

from typing import Any

from .config import POINTS_PER_MINUTE


ENGLISH_POINTS_PER_MINUTE = 8


def language_rate(source_language: str, output_language: str, user: Any = None) -> int:
    # Account prices apply to video recognition only. Each charge captures its
    # rate on the task so later price changes cannot change a refund or history.
    override = dict(user).get("video_points_per_minute") if user is not None else None
    if override is not None:
        if type(override) is not int or override <= 0:
            raise ValueError("Invalid account video price")
        return override
    if source_language == "en" or output_language in {"en", "both"}:
        return ENGLISH_POINTS_PER_MINUTE
    return POINTS_PER_MINUTE


def task_rate(task: Any) -> int:
    # Tasks created before language pricing were all charged at the base rate.
    values = dict(task)
    return int(values.get("points_per_minute") or values.get("pointsPerMinute") or POINTS_PER_MINUTE)
