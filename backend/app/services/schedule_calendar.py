"""按本地日历找下一次（严格晚于）或最近一次（含当前）。"""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo


def occurrence(task, reference, direction):
    if task.schedule == 'manual':
        return None
    if task.schedule == 'once':
        stamp = task.once_at
        return stamp.astimezone(UTC) if stamp.tzinfo else stamp.replace(tzinfo=UTC)
    zone = ZoneInfo(task.timezone)
    date = reference.astimezone(zone).date()
    # 本地时钟回拨只选第一次，跳时缺失的分钟不改排到其他时刻。
    for _ in range(22):
        if (task.schedule == 'daily' or task.schedule == 'weekdays' and date.weekday() < 5
                or task.schedule == 'weekly' and date.weekday() == task.weekday):
            local = datetime.combine(date, time.fromisoformat(task.at), zone)
            instant = local.astimezone(UTC)
            if instant.astimezone(zone) == local and (instant > reference) == (direction > 0):
                return instant
        date += timedelta(days=direction)
    raise ValueError('日历配置无效')
