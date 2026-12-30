"""APScheduler 3.x triggers with explicit IANA timezone and fixed interval anchor."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from tzlocal import get_localzone_name


def local_datetime(value, zone, field):
    try:
        stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except (AttributeError, ValueError, TypeError):
        raise ValueError(f'{field} 需要 ISO 8601 日期时间') from None
    if stamp.tzinfo is None:
        first, second = stamp.replace(tzinfo=zone, fold=0), stamp.replace(tzinfo=zone, fold=1)
        roundtrip = first.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)
        if first.utcoffset() != second.utcoffset() or roundtrip != stamp:
            raise ValueError(f'此本地时间处于夏令时跳变，请提供带 UTC 偏移的 {field}')
        stamp = first
    return stamp


def normalize_spec(spec, *, now=None):
    spec = dict(spec)
    now = now or datetime.now(timezone.utc)
    name = spec.get('timezone') or get_localzone_name()
    try:
        zone = ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise ValueError('无效 IANA 时区，请使用 Asia/Shanghai 等名称') from None
    spec['timezone'] = name
    trigger = spec.get('trigger')
    if trigger == 'date':
        stamp = local_datetime(spec.get('run_at', ''), zone, 'run_at')
        if stamp <= now:
            raise ValueError('一次性执行时间必须在未来')
        spec['run_at'] = stamp.isoformat()
    elif trigger == 'interval':
        seconds = spec.get('seconds')
        if isinstance(seconds, bool) or not isinstance(seconds, int) or not 60 <= seconds <= 31536000:
            raise ValueError('间隔 seconds 必须为 60 至 31536000 的整数')
        spec.setdefault('anchor', (now + timedelta(seconds=seconds)).isoformat())
    elif trigger == 'cron':
        raw_cron = str(spec.get('cron', '') or '').strip()
        fields = raw_cron.split()
        if len(fields) != 5:
            raise ValueError('cron 必须为 5 段表达式（分 时 日 月 周）')
        minute, hour, day, month, weekday = fields
        CronTrigger(minute=minute, hour=hour, day=day, month=month, day_of_week=weekday, timezone=zone)
        spec['cron'] = ' '.join(fields)
    else:
        raise ValueError('trigger 必须为 date、interval 或 cron')
    if trigger == 'date' or spec.get('end_at') is None:
        spec.pop('end_at', None)
    else:
        end = local_datetime(spec['end_at'], zone, 'end_at')
        if end <= now:
            raise ValueError('有效期结束时间必须在未来')
        spec['end_at'] = end.isoformat()
        if build_trigger(spec).get_next_fire_time(None, now) is None:
            raise ValueError('有效期内没有可执行的时间，请调整重复设置或结束时间')
    if trigger == 'cron' and not spec.get('end_at') and build_trigger(spec).get_next_fire_time(None, now) is None:
        raise ValueError('该 Cron 表达式没有可执行时间，请检查日期和月份')
    spec.setdefault('timeout_seconds', 900 if spec.get('kind') == 'agent' else 300)
    return spec


def build_trigger(spec):
    zone = ZoneInfo(spec['timezone'])
    end = datetime.fromisoformat(spec['end_at']) if spec.get('end_at') else None
    if spec['trigger'] == 'date':
        return DateTrigger(run_date=datetime.fromisoformat(spec['run_at']), timezone=zone)
    if spec['trigger'] == 'interval':
        return IntervalTrigger(seconds=spec['seconds'], start_date=datetime.fromisoformat(spec['anchor']),
                               end_date=end, timezone=zone)
    minute, hour, day, month, weekday = spec['cron'].split()
    return CronTrigger(minute=minute, hour=hour, day=day, month=month, day_of_week=weekday,
                       end_date=end, timezone=zone)
