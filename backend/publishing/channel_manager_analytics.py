"""Dated read-only evidence using Growth's existing token, quota and transport boundaries."""
from datetime import timedelta
from zoneinfo import ZoneInfo
from backend.publishing.youtube_publisher_schedule import instant

METRICS=('views','engagedViews','averageViewDuration','averageViewPercentage','likes','shares','subscribersGained')
PACIFIC=ZoneInfo('America/Los_Angeles')


def collect(growth,channel,row,now):
    if not growth._channel() or growth._channel()['id']!=channel:raise ValueError('Connect the matching read-only Growth channel; publishing scopes cannot read analytics.')
    response=growth._request('videos',{'part':'snippet,status,contentDetails','id':row['video_id']},channel)
    video=next((v for v in response.get('items',[]) if v.get('id')==row['video_id']),None)
    if not video or video.get('snippet',{}).get('channelId')!=channel:return [{'video_id':row['video_id'],'status':'unavailable_or_removed','fetched_at':now.timestamp()}]
    if video.get('status',{}).get('privacyStatus')!='public':return [{'video_id':row['video_id'],'status':'not_public','fetched_at':now.timestamp()}]
    published=instant(video['snippet']['publishedAt']);start=published.astimezone(PACIFIC).date()+timedelta(days=1)
    through=now.astimezone(PACIFIC).date()-timedelta(days=3);snapshots=[]
    for window in (7,28):
        for rolling in (False,True):
            end=through if rolling else start+timedelta(days=window-1)
            first=end-timedelta(days=window-1) if rolling else start
            name=('rolling_' if rolling else 'first_')+str(window)
            base={'video_id':row['video_id'],'window_name':name,'window':window,'published_at':published.isoformat(),'period_start':first.isoformat(),'period_end':end.isoformat(),'period_timezone':'America/Los_Angeles','fetched_at':now.timestamp(),'source_id':row['source_id'],'topic':row['topic'],'duration':row['duration'],'offset':row.get('offset',0),'complete':False,'metrics':{m:None for m in METRICS},'us_engaged':None,'us_average_percentage':None,'revenue':None,'revenue_note':'Monetary permissions/eligibility not established; no estimate inferred.'}
            if first<start or end>through:
                snapshots.append({**base,'status':'immature_or_delayed'});continue
            errors=[]
            def report(metrics,dimensions=(),filters=None):
                try:return growth._report(channel,metrics,first.isoformat(),end.isoformat(),dimensions=dimensions,filters=filters or 'video=='+row['video_id'])
                except ValueError:errors.append('Requested report unavailable, unsupported, quota-limited or delayed.');return {'rows':[]}
            daily=report(('engagedViews',),('day',))
            expected={(first+timedelta(days=i)).isoformat() for i in range(window)}
            present={r.get('day') for r in daily['rows'] if r.get('engagedViews') is not None}
            total=report(METRICS)
            countries=report(('views','engagedViews','averageViewPercentage'),('country',))
            us=next((r for r in countries['rows'] if r.get('country')=='US'),{})
            values=total['rows'][0] if len(total['rows'])==1 else {}
            snapshots.append({**base,'status':'reported' if values else 'unavailable','complete':present==expected,'metrics':{m:values.get(m) for m in METRICS},'us_engaged':us.get('engagedViews'),'us_average_percentage':us.get('averageViewPercentage'),'countries':countries['rows'],'notes':errors,'note':'Missing values are not zero; delayed reports can be revised. Country data is not an audience activity heatmap.'})
    # One retention request per selected video, not per window.
    if through>=start:
        try:retention=growth._report(channel,('audienceWatchRatio',),start.isoformat(),min(through,start+timedelta(days=27)).isoformat(),dimensions=('elapsedVideoTimeRatio',),filters='video=='+row['video_id'])
        except ValueError:retention={'rows':[],'status':'unavailable'}
        if snapshots:snapshots[-1]['retention']=retention
    return snapshots
