"""Bounded presentation-timeline checks, not a semantic or lip-sync certificate."""
import json
import math
import subprocess
from backend.publishing.publishing_pack import probe_finished_video

class MediaTimingError(ValueError):pass

def inspect_timing(path):
    result={'ok':False,'blockers':[],'tolerance_seconds':.15,'streams':{}}
    try:
        probe=subprocess.run(['ffprobe','-v','error','-read_intervals','%+#50000','-show_packets','-show_entries',
            'format=start_time,duration:stream=index,codec_type,start_time,duration:packet=stream_index,pts_time,dts_time,duration_time',
            '-of','json',str(path)],capture_output=True,check=True,timeout=30)
        if len(probe.stdout)>8*1024*1024:raise ValueError('Packet report exceeds bound')
        data=json.loads(probe.stdout);packets=data.get('packets',[])
        if not packets or len(packets)>=50000:raise ValueError('Complete bounded packet timeline unavailable')
        duration=float(data['format']['duration'])
        if not math.isfinite(duration) or not 0<duration<=180.15:raise ValueError('Duration outside bounded timeline check')
        for kind in ('video','audio'):
            streams=[s for s in data['streams'] if s['codec_type']==kind]
            if len(streams)!=1:raise ValueError('Exactly one video and one audio stream required')
            stream=streams[0];rows=[r for r in packets if r['stream_index']==stream['index']]
            points=[(float(r['pts_time']),float(r['duration_time'])) for r in rows]
            dts=[float(r['dts_time']) for r in rows]
            if not points or not all(math.isfinite(v) for pair in points for v in pair) or not all(math.isfinite(v) for v in dts):raise ValueError('Invalid packet timestamps')
            if any(b<a-.000001 for a,b in zip(dts,dts[1:])):raise ValueError('Non-monotonic decode timestamps')
            ordered=sorted(points);start=float(stream['start_time']);length=float(stream['duration']);end=start+length
            if not all(math.isfinite(v) for v in (start,length,end)) or length<=0:raise ValueError('Invalid stream timeline')
            gaps=[b[0]-(a[0]+a[1]) for a,b in zip(ordered,ordered[1:])]
            max_gap=max(gaps,default=0)
            if max_gap>.15:result['blockers'].append(f'A/V timing: {kind} packet gap {max_gap:.3f}s exceeds 0.150s.')
            result['streams'][kind]={'start':start,'duration':length,'end':end,'first_packet_pts':ordered[0][0],
                'last_packet_end':max(t+d for t,d in points),'max_packet_gap':max_gap,'packet_count':len(points)}
        video=result['streams']['video'];audio=result['streams']['audio']
        start_delta=abs(video['start']-audio['start']);end_delta=abs(video['end']-audio['end'])
        result.update(start_delta_seconds=start_delta,end_delta_seconds=end_delta)
        if start_delta>.15 or end_delta>.15:result['blockers'].append(f'A/V timing: stream starts differ {start_delta:.3f}s; ends differ {end_delta:.3f}s (limit 0.150s).')
        if abs(duration-max(video['end'],audio['end']))>.15:result['blockers'].append('A/V timing: container and presentation endpoints disagree.')
        for kind,stream in result['streams'].items():
            if abs(stream['last_packet_end']-stream['end'])>.15:result['blockers'].append(f'A/V timing: {kind} packet and stream endpoints disagree.')
    except (OSError,ValueError,KeyError,TypeError,subprocess.SubprocessError):
        result['blockers'].append('A/V timing: complete bounded presentation timeline unavailable; publishing blocked.')
    result['ok']=not result['blockers'];return result

def publishable_video(path):
    if not probe_finished_video(path):return False
    result=inspect_timing(path)
    if not result['ok']:raise MediaTimingError(' '.join(result['blockers']))
    return True
