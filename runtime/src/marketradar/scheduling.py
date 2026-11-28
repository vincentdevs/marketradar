from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from croniter import croniter

from .models import ScheduleInput, utcnow


def next_tick(schedule: ScheduleInput, after: datetime | None = None) -> datetime:
    local = (after or utcnow()).astimezone(ZoneInfo(schedule.timezone))
    return croniter(schedule.cron, local).get_next(datetime).astimezone(UTC)
