"""Experimental IST-anchored schedules. Never a claim about optimal audience hours."""
from datetime import datetime, timedelta, timezone, time
from zoneinfo import ZoneInfo

IST = ZoneInfo('Asia/Kolkata')


def instant(value):
    try:
        result = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace('Z', '+00:00'))
        if result.tzinfo is None or result.utcoffset() is None: raise ValueError()
        return result.astimezone(timezone.utc)
    except (ValueError, TypeError, AttributeError):
        raise ValueError('Use a date/time with an explicit UTC offset; IST is +05:30.') from None


def utc_text(value): return instant(value).isoformat(timespec='seconds').replace('+00:00', 'Z')


def display_times(value):
    moment = instant(value)
    return {key: moment.astimezone(ZoneInfo(zone)).strftime('%Y-%m-%d %H:%M %Z')
            for key, zone in (('ist','Asia/Kolkata'),('eastern','America/New_York'),('pacific','America/Los_Angeles'))}


def existing_recommendation(text, now):
    """Only explicit-offset dates are usable; never guess a timezone from prose."""
    import re
    stamps = []
    for date, clock, offset in re.findall(r'(\d{4}-\d\d-\d\d) (\d\d:\d\d)[^\n]*?\(UTC([+-]\d\d:\d\d)\)', text or ''):
        stamps.append(instant(f'{date}T{clock}:00{offset}'))
    if not stamps:
        stamps = [instant(s) for s in re.findall(r'\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?(?:Z|[+-]\d\d:\d\d)', text or '')]
    if not stamps: return None, 'Original recommendation has no unambiguous offset date. A new candidate will be proposed.'
    if len(set(stamps)) != 1: return None, 'Original recommendation contains conflicting dates. Review and choose a new explicit time.'
    if stamps[0] < instant(now) + timedelta(minutes=120):
        return None, 'Original recommendation expired or violates the two-hour lead. A new candidate will be proposed; never publish immediately.'
    return utc_text(stamps[0]), 'Existing future offset-based recommendation retained for explicit batch review.'


def policy(posts_per_day, lead_minutes):
    if type(posts_per_day) is not int or posts_per_day not in (1, 2): raise ValueError('Choose one or two Shorts per IST day.')
    if type(lead_minutes) is not int or not 120 <= lead_minutes <= 10080: raise ValueError('Minimum lead time must be 120–10080 minutes.')


def validate_schedule(value, now, reserved, posts_per_day=1, lead_minutes=120):
    policy(posts_per_day,lead_minutes); moment = instant(value); now = instant(now)
    if moment < now + timedelta(minutes=lead_minutes) or moment > now + timedelta(days=365):
        raise ValueError('Schedule must be at least the configured lead time ahead and within one year. No immediate-publication fallback.')
    others = [instant(t) for t in reserved]; day = moment.astimezone(IST).date()
    if sum(t.astimezone(IST).date() == day for t in others) >= posts_per_day:
        raise ValueError('The IST daily publication cap is already reserved.')
    if any(abs((t-moment).total_seconds()) < 14400 for t in others):
        raise ValueError('Publication conflicts with another reserved video: keep at least four hours apart, including across midnight.')
    return moment


def propose(count, now, reserved, posts_per_day=1, lead_minutes=120):
    policy(posts_per_day,lead_minutes)
    if not 0 <= count <= 50: raise ValueError('Select at most 50 clips per batch.')
    now = instant(now); occupied = list(reserved); result = []; today = now.astimezone(IST).date()
    # Favor the next available weekend; weekdays remain usable when a weekend is full.
    days = [today + timedelta(days=i) for i in range(180)]
    days.sort(key=lambda d: ((d-today).days//7, d.weekday() < 4, d))
    for day in days:
        for hour, minute in ([(5,30)] if posts_per_day == 1 else [(1,30),(5,30)]):
            value = datetime.combine(day,time(hour,minute),IST).astimezone(timezone.utc)
            try: validate_schedule(value,now,occupied,posts_per_day,lead_minutes)
            except ValueError: continue
            result.append(value); occupied.append(value)
            if len(result) == count: return result
    if count: raise ValueError('No safe schedule available within the bounded calendar. Edit the queue or daily policy.')
    return []
