"""YouTube III.E.4 lifecycle: local operations are not a permanent raw API cache.

No network in read paths. Background checks use the existing scoped transports and
budgets. An overdue/failed authorization check never extends a retention deadline.
"""
import json
import math
from datetime import datetime, timedelta, timezone

MAX_AGE = 30 * 86400
CHECK_INTERVAL = 86400
DERIVED_NOTICE = ('API-based timing scores, medians and performance ranking are disabled. '
                  'No accepted YouTube III.L amendment is recorded. Fixed experimental 05:30 IST remains; no audience guarantee.')


def fresh(stamp, now, age=MAX_AGE):
    return (isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
            and math.isfinite(stamp) and 0 <= now - stamp < age)


def validate_growth(growth, channel, videos, now):
    """Prove Analytics access AND ownership/existence, not merely token presence.

    At most twenty known IDs per maintenance pass; oldest proofs go first. The
    caller expires IDs it cannot revalidate in time rather than assuming access.
    """
    if not videos or not growth._channel() or growth._channel()['id'] != channel:
        return {}
    generation = getattr(getattr(growth, 'connection', None), 'generation', None)
    day = (datetime.fromtimestamp(now, timezone.utc) - timedelta(days=3)).date().isoformat()
    growth._report(channel, ('views',), day, day)
    result = {}
    for video in videos[:20]:
        response = growth._request('videos', {'part':'snippet,status,contentDetails', 'id':video}, channel)
        item = next((v for v in response.get('items', []) if v.get('id') == video
                     and v.get('snippet', {}).get('channelId') == channel), None)
        result[video] = item
    current = growth._channel()
    if (not current or current['id'] != channel or
            generation != getattr(getattr(growth, 'connection', None), 'generation', None)):
        raise ValueError('Growth authorization changed during revalidation.')
    return result


def erase_manager_analytics(manager):
    # Privacy writes must still work below the media/publishing disk reserve.
    with manager.p.db() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM auto_metrics')
        db.execute("DELETE FROM settings WHERE key LIKE 'auto_access:%'")
        db.execute("DELETE FROM settings WHERE key LIKE 'auto_video_access:%' AND json_extract(value,'$.purpose')='growth'")
        for key in ('auto_topic_performance', 'auto_weekly_summary'):
            manager.put(db, key, {})
        policy = manager.policy(db); policy['analytics'] = False
        manager.put(db, 'auto_policy', policy)
        manager.put(db, 'auto_analytics_notice', 'Stored API analytics deleted locally; local upload attempts and media are unchanged. Re-enable collection explicitly.')
        db.commit()


def maintain_manager(manager, revalidate=False, revoke_publisher=False):
    p = manager.p; now = p.now().timestamp()
    with p.db() as db:
        history = [json.loads(r['data']) for r in db.execute('SELECT data FROM upload_history')]
        metrics = [dict(r) for r in db.execute('SELECT * FROM auto_metrics')]
    by_video = {r['video_id']:r for r in history if r.get('video_id')}
    growth = (manager.growth() if callable(manager.growth) else manager.growth) if (metrics or manager.policy().get('analytics')) and manager.growth else None
    epoch = getattr(growth, 'privacy', {}).get('deletion_epoch', 0)
    if epoch != manager.setting('auto_growth_deletion_epoch', 0):
        erase_manager_analytics(manager)
        with p.db() as db:manager.put(db, 'auto_growth_deletion_epoch', epoch)
        metrics = []
    checked = {v:manager.setting('auto_access:'+v, {'checked_at':r.get('verified_at',0),'channel_id':r['channel_id']}) for v,r in by_video.items()}
    last_fetched={}
    for metric in metrics:
        video=metric['video'];last_fetched[video]=max(metric['fetched'],last_fetched.get(video,0))
    for video,fetched in last_fetched.items():
        row=by_video.get(video);proof=manager.setting('auto_access:'+video)
        if proof:checked[video]=proof
        elif row:checked[video]={'checked_at':fetched,'channel_id':row['channel_id']}
    refreshed = {}
    if revalidate and growth and not getattr(growth, 'privacy', {}).get('paused', False):
        due = sorted((v for v in checked if not fresh(checked[v].get('checked_at'), now, CHECK_INTERVAL)),
                     key=lambda v:checked[v].get('checked_at', 0))
        channel = (growth._channel() or {}).get('id')
        due = [v for v in due if checked[v]['channel_id'] == channel]
        try:refreshed = validate_growth(growth, channel, due, now)
        except (ValueError, OSError):pass  # Never renew proofs on quota/auth/network failure.
    publisher_checked={}
    publisher_generation=getattr(p.connection,'generation',None)
    publisher_revoked=manager.setting('auto_publisher_revoked_at',0)
    if revalidate and not revoke_publisher:
        channel=(p.connection.status().get('channel') or {}).get('id')
        candidates=sorted((r for r in history if r.get('video_id') and r['channel_id']==channel and r['video_id'] not in refreshed
                           and not fresh(manager.setting('auto_video_access:'+r['video_id'],{}).get('checked_at'),now,CHECK_INTERVAL)),key=lambda r:r.get('verified_at') or 0)
        for row in candidates[:20]:
            try:
                item=p.api.video(row['video_id'])
                if item.get('id')==row['video_id'] and item.get('snippet',{}).get('channelId')==channel:
                    publisher_checked[row['video_id']]={'checked_at':now,'channel_id':channel,'purpose':'publisher'}
            except (ValueError,OSError,AttributeError):pass
    with p.db() as db:
        db.execute('BEGIN IMMEDIATE')
        publisher_auth=p.connection.status()
        if (publisher_auth.get('state')=='connected' and publisher_generation==getattr(p.connection,'generation',None)
                and publisher_revoked==manager.setting('auto_publisher_revoked_at',0,db)):
            for video,proof in publisher_checked.items():manager.put(db,'auto_video_access:'+video,proof)
        # A deletion request may race the bounded network work. Never restore deleted snapshots.
        if epoch != getattr(growth, 'privacy', {}).get('deletion_epoch', 0):
            db.rollback();erase_manager_analytics(manager);return
        for video, item in refreshed.items():
            if item:
                proof = {'checked_at':now, 'channel_id':checked[video]['channel_id'],
                         'published_at':item.get('snippet', {}).get('publishedAt'),'purpose':'growth'}
                checked[video] = proof;manager.put(db, 'auto_access:'+video, proof)
                manager.put(db, 'auto_video_access:'+video, proof)
            else:
                db.execute('DELETE FROM auto_metrics WHERE video=?', (video,))
                checked.pop(video, None)
        # Legacy snapshots were collected by the owned-video/report path. Their original
        # fetch time is the last proof, never a new thirty-day grace period on upgrade.
        for video in last_fetched:
            proof=checked.get(video,{})
            if growth and (growth._channel() or {}).get('id')==proof.get('channel_id') and fresh(proof.get('checked_at'),now) and not manager.setting('auto_access:'+video,None,db):
                manager.put(db,'auto_access:'+video,{**proof,'purpose':'growth'})
        for metric in metrics:
            video = metric['video']; proof = manager.setting('auto_access:'+video,None,db) or checked.get(video,{})
            if not fresh(proof.get('checked_at'), now):
                db.execute('DELETE FROM auto_metrics WHERE video=?', (video,));continue
            snapshot = json.loads(metric['data'])
            # Publication metadata is III.E.4.c, not a permanently retained statistic.
            if not fresh(metric['fetched'], now):
                snapshot.pop('published_at', None)
                if proof.get('published_at'):snapshot['published_at'] = proof['published_at']
                db.execute('UPDATE auto_metrics SET data=? WHERE video=? AND window=? AND fetched=?',
                           (json.dumps(snapshot), video, metric['window'], metric['fetched']))
        # Re-read under the write lock: network checks must not restore an older local record.
        for record in db.execute('SELECT data FROM upload_history').fetchall():
            row=json.loads(record['data'])
            video = row.get('video_id'); proof = manager.setting('auto_video_access:'+str(video), {}, db) or manager.setting('auto_access:'+str(video),{},db)
            # An unsent local draft has no API response; do not leave a sticky expiry marker on future uploads.
            if not revoke_publisher and not row.get('api_data_removed') and all(row.get(k) is None for k in ('verified_at','intent_at','video_id','upload_receipt','processing')):continue
            # Raw insert/verification responses expire even when a later existence check succeeds.
            expired = revoke_publisher or row.get('api_data_removed') or not fresh(row.get('verified_at') or row.get('intent_at'), now)
            if not expired:continue
            receipt=row.get('upload_receipt') or {}
            row['local_upload_verified']=bool(row.get('local_upload_verified') or (row.get('verified_at') and video and receipt.get('video_id')==video and receipt.get('channel_id')==row['channel_id']))
            row['api_data_removed'] = True;row['upload_receipt'] = None;row['processing'] = None
            if revoke_publisher:
                independent=manager.setting('auto_access:'+str(video),{},db)
                keep=bool(growth and (growth._channel() or {}).get('id')==row['channel_id'] and fresh(independent.get('checked_at'),now))
                if not keep:row['video_id']=None
            elif not fresh(proof.get('checked_at'), now):row['video_id'] = None
            text = json.dumps(row)
            db.execute('UPDATE upload_history SET data=? WHERE id=?', (text, row['id']))
            working = db.execute('SELECT data FROM drafts WHERE id=?', (row['id'],)).fetchone()
            if working:
                draft = json.loads(working['data'])
                for key in ('api_data_removed','local_upload_verified','upload_receipt','processing','video_id'):draft[key] = row.get(key)
                db.execute('UPDATE drafts SET data=? WHERE id=?', (json.dumps(draft), row['id']))
        for receipt in db.execute('SELECT id,created,data FROM upload_receipts WHERE created<=?', (now if revoke_publisher else now-MAX_AGE,)).fetchall():
            value = json.loads(receipt['data'])
            for key in ('video_id','processing','upload_receipt'):value.pop(key, None)
            db.execute('UPDATE upload_receipts SET data=? WHERE id=?', (json.dumps(value), receipt['id']))
        for event in db.execute('SELECT id,data FROM auto_events WHERE created<=?', (now if revoke_publisher else now-MAX_AGE,)).fetchall():
            value = json.loads(event['data'])
            for key in ('video_id','published_at','status'):value.pop(key, None)
            db.execute('UPDATE auto_events SET data=? WHERE id=?', (json.dumps(value), event['id']))
        for record in db.execute("SELECT key,value FROM settings WHERE key LIKE 'auto_publication:%'").fetchall():
            if revoke_publisher or not fresh(json.loads(record['value']).get('checked_at'), now):
                db.execute('DELETE FROM settings WHERE key=?', (record['key'],))
        db.execute('DELETE FROM previews WHERE expires<=?',(now,))
        for record in db.execute("SELECT key,value FROM settings WHERE key LIKE 'auto_access:%' OR key LIKE 'auto_video_access:%'").fetchall():
            if not fresh(json.loads(record['value']).get('checked_at'),now):db.execute('DELETE FROM settings WHERE key=?',(record['key'],))
        for event in db.execute("SELECT id,data FROM auto_events WHERE kind='weekly_timing_review'").fetchall():
            value={k:v for k,v in json.loads(event['data']).items() if k in ('old_primary','new_primary','at')}
            value['notice']=DERIVED_NOTICE
            db.execute('UPDATE auto_events SET data=? WHERE id=?',(json.dumps(value),event['id']))
        # Old derived caches must not influence the calendar or be exported as raw YouTube metrics.
        manager.put(db, 'auto_topic_performance', {})
        manager.put(db, 'auto_weekly_summary', {'reason':DERIVED_NOTICE, 'matched_cohorts':[]})
        db.commit()
