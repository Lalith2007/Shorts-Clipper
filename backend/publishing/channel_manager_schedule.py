"""Explainable local scheduling; never edits accepted YouTube schedules."""
from datetime import datetime, timedelta, time, timezone
from backend.publishing.youtube_publisher_schedule import IST, instant, validate_schedule, policy
from backend.publishing.youtube_data_policy import DERIVED_NOTICE


def plan_slots(count, now, reserved, posts_per_day=1, lead_minutes=120, offset=0, experiment=False):
    policy(posts_per_day, lead_minutes)
    if type(count) is not int or not 0 <= count <= 500 or offset not in (0,30):
        raise ValueError('Invalid bounded channel calendar.')
    now=instant(now);occupied=list(reserved);result=[];today=now.astimezone(IST).date()
    for i in range(366):
        day=today+timedelta(days=i)
        # Fixed local baseline, independent of API performance data.
        slots=[time(5,30)]
        if posts_per_day==2:slots.insert(0,time(1,30))
        for slot in slots:
            if len(result)==count:return result
            value=datetime.combine(day,slot,IST).astimezone(timezone.utc)
            try:validate_schedule(value,now,occupied,posts_per_day,lead_minutes)
            except ValueError:continue
            result.append(value);occupied.append(value)
    if len(result)!=count:raise ValueError('Backlog exceeds the one-year scheduling bound.')
    return result


def evaluate_timing(rows):
    return {'offset':None,'reason':DERIVED_NOTICE,'evidence':[]}


def rank_queue(rows, now, previous_source=None, previous_topic=None, performance=None):
    """Fair aging, source/topic variety and bounded declared freshness; no API score."""
    now=instant(now);ranked=[]
    for r in rows:
        age=max(0,(now.timestamp()-r['created'])/86400);score=min(age,14)
        reasons=['Validated technical/content checks',f'Waiting {int(age)} days']
        if r['source_id']!=previous_source:score+=12;reasons.append('Different source from previous slot')
        if r['topic']!=previous_topic:score+=6;reasons.append('Topic variety')
        deadline=r.get('fresh_until')
        if deadline and now<instant(deadline)<=now+timedelta(days=3):
            score+=10;reasons.append('Explicit time-sensitive source context, still current')
        # Quality is a prerequisite, not an opaque viral prediction.
        ranked.append((score,r['id'],{**r,'priority_reason':'; '.join(reasons)}))
    return [r for _,__,r in sorted(ranked,key=lambda x:(-x[0],x[2]['created'],x[1]))]
