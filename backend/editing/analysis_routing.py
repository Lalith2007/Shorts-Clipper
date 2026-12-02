"""Google-first clip selection with optional OmniRoute; only ordinary jobs can use heuristics."""
import base64
import json
import math
import os
import re
import time
from urllib.parse import urlsplit

import httpx
from google import genai
from google.genai import errors, types
from backend.integrations.gemini_failover import generate_with_failover, GeminiRequestError
from backend.publishing.publishing_context import expanded_hashtags, publishing_rules, source_context, transcript_evidence, sample_frames


class AnalysisError(RuntimeError):
    pass


class SafetyBlocked(AnalysisError):
    pass


class OmniRouteStop(AnalysisError):
    """Do not try other gateway models after auth, access, or quota rejection."""


# Keep the server schema small: Google rejects bounded arrays of this nested object as
# too many constraint states. parse_selection enforces 1–15 clips (0–15 in segmented mode);
# publishing drafts independently require clip-local evidence validation.
SELECTION_SCHEMA = {'type':'object','required':['shorts'],'properties':{
    'video_context':{'type':'object','properties':{'summary':{'type':'string'}}},
    'shorts':{'type':'array','items':{
        'type':'object','required':['start','end'],'properties':{
            'start':{'type':'number'},'end':{'type':'number'},
            'video_title_for_youtube_short':{'type':'string'},
            'video_description_for_tiktok':{'type':'string'},
            'video_description_for_instagram':{'type':'string'},
            'viral_hook_text':{'type':'string'},
            'youtube_upload':{'type':['object','null'],'properties':{
                'title':{'type':'string'},'description':{'type':'string'},
                'hashtags':{'type':'array','items':{'type':'string'}},
                'tags':{'type':'array','items':{'type':'string'}},
                'evidence_quote':{'type':'string'},'scene_summary':{'type':'string'},
                'visual_evidence':{'type':'object','properties':{
                    'frame_seconds':{'type':'array','items':{'type':'number'}}}}}}}}}}}


GAMEPLAY_SCHEMA = {**SELECTION_SCHEMA, 'properties': {**SELECTION_SCHEMA['properties'], 'shorts': {
    'type':'array','items':{'type':'object','required':['start','end'],'properties':{
        **SELECTION_SCHEMA['properties']['shorts']['items']['properties'],
        'gameplay':{'type':'boolean'},
        'opening':{'type':'object','properties':{'text':{'type':'string'},'quote':{'type':'string'},
            'frame_second':{'type':'number'},'punch_start':{'type':'number'},'punch_end':{'type':'number'}}},
        'framing':{'type':'array','items':{'type':'object','properties':{
            'start':{'type':'number'},'end':{'type':'number'},'mode':{'type':'string'},
            'frame_second':{'type':'number'},'camera':{'type':'array','items':{'type':'number'}}}}}}}}}}

GAMEPLAY_RULES = '''
Prefer a distinctive, immediately understandable setup and visible payoff. Skip downtime,
loading screens, routine play, and isolated speech without a worthwhile moment. Do not
assume the streamer is speaking just because the transcript contains dialogue.
For a gaming clip, set gameplay to true and default to showing the full gameplay
frame, including the HUD. Omit gameplay and framing for other videos. Optionally
return a framing array only for beats where you can see a distinct streamer
webcam, never a game character or a cutscene. Each entry has start, end, mode,
frame_second and camera: [left, top, width, height] of that webcam in the original
frame, normalized from 0 to 1. Use the same clock as the clip start/end. Use
exactly one supplied image timestamp for frame_second inside that beat. Use face mode
only for a speaking or reaction beat that carries the clip; use split mode when the
game and streamer reaction both matter. Prefer a few stable beats of at least 3
seconds, inside the clip and not overlapping. Skip cues if the webcam, its position,
or who is speaking is unclear. Do not crop away gameplay just because a face exists.
'''


def fallbacks_enabled():
    return os.getenv('OPENSHORTS_ANALYSIS_FALLBACKS','0') == '1'


def omniroute_key():
    key=os.getenv('OMNIROUTE_API_KEY') or os.getenv('OMNIROUTE_KEY')
    if not key:
        from backend.publishing.youtube_growth_auth import NativeVault, GrowthAuthError
        vault=NativeVault();vault.service='OpenShorts.OmniRoute';vault.account='analysis-api-key'
        try:key=vault.load()
        except GrowthAuthError:raise OmniRouteStop('OmniRoute native credential is unavailable; unlock the OS keyring.') from None
    if not isinstance(key,str) or not key or len(key)>4096 or any(c in key for c in '\r\n'):
        raise OmniRouteStop('OmniRoute credential is missing or invalid. Configure its native OS keyring entry.')
    return key


def _duration(value):
    if type(value) not in (int,float) or not math.isfinite(value) or value<15:
        raise AnalysisError('Source duration must be finite and at least 15 seconds; no whole-video substitute was generated.')
    return float(value)


def parse_selection(text,duration,provider,*,allow_empty=False):
    duration=_duration(duration)
    if not isinstance(text,str) or not text.strip():
        raise AnalysisError(f'{provider} returned no response text. No usable clip selections were accepted.')
    if len(text.encode())>2_000_000:raise AnalysisError(f'{provider} response exceeds the 2 MB limit.')
    text=re.sub(r'^```(?:json)?\s*|\s*```$','',text.strip(),flags=re.I)
    try:result=json.loads(text)
    except (ValueError,RecursionError):raise AnalysisError(f'{provider} returned invalid JSON. No usable clip selections were accepted.') from None
    rows=result.get('shorts') if isinstance(result,dict) else None
    if not isinstance(rows,list) or not (0 if allow_empty else 1)<=len(rows)<=15:
        raise AnalysisError(f'{provider} returned no usable clip selections: expected {0 if allow_empty else 1}–15 entries in shorts.')
    seen=set()
    for clip in rows:
        if not isinstance(clip,dict):raise AnalysisError(f'{provider} returned invalid clip entries.')
        a,b=clip.get('start'),clip.get('end')
        if (type(a) not in (int,float) or type(b) not in (int,float) or not math.isfinite(a+b)
                or not 0<=a<b<=duration or not 15<=b-a<=60 or (a,b) in seen):
            raise AnalysisError(f'{provider} returned invalid or duplicate clip timestamps; require finite 15–60 second source intervals.')
        seen.add((a,b))
    # Provider text cannot claim heuristic provenance, billing, clearance, or a different model.
    return {k:result[k] for k in ('shorts','video_context') if k in result}


def _usage(input_tokens,output_tokens,model,provider):
    if type(input_tokens) is not int or type(output_tokens) is not int or min(input_tokens,output_tokens)<0:return None
    print(f'Token Usage ({model}): input {input_tokens}, output {output_tokens}. Total billed cost is unknown; check provider billing.',flush=True)
    return {'input_tokens':input_tokens,'output_tokens':output_tokens,'input_cost':None,'output_cost':None,
            'total_cost':None,'model':model,'provider':provider,
            'notice':'Successful response tokens only. Retry usage and total billed cost are unknown; check provider billing.'}


def _google_selection(prompt,frames,duration,*,allow_empty=False,gameplay_framing=False):
    api_key=os.getenv('GEMINI_API_KEY')
    if not api_key:raise AnalysisError('Gemini API key is missing. Configure it in Settings before retrying.')
    contents=[prompt]
    for second,frame in frames:
        contents.extend([f'Source frame at {second} seconds.',types.Part.from_bytes(data=frame,mime_type='image/jpeg')])
    client=None
    try:
        client=genai.Client(api_key=api_key,http_options=types.HttpOptions(
            timeout=180000,retry_options=types.HttpRetryOptions(attempts=1),client_args={'trust_env':False}))
        response,model=generate_with_failover(client,contents=contents,config=types.GenerateContentConfig(
            response_mime_type='application/json',response_json_schema=GAMEPLAY_SCHEMA if gameplay_framing else SELECTION_SCHEMA,
            max_output_tokens=12000))
        feedback=getattr(getattr(response,'prompt_feedback',None),'block_reason',None)
        if isinstance(feedback,str) and feedback.rsplit('.',1)[-1] not in ('','BLOCK_REASON_UNSPECIFIED'):
            raise SafetyBlocked('Google blocked the analysis. No provider or heuristic fallback is permitted for a safety refusal.')
        candidates=getattr(response,'candidates',None)
        if isinstance(candidates,list):
            for candidate in candidates:
                reason=getattr(candidate,'finish_reason',None)
                if isinstance(reason,str) and reason.rsplit('.',1)[-1] in ('SAFETY','RECITATION','BLOCKLIST','PROHIBITED_CONTENT','SPII','IMAGE_SAFETY'):
                    raise SafetyBlocked('Google blocked the analysis. No provider or heuristic fallback is permitted for a safety refusal.')
                if isinstance(reason,str) and reason.rsplit('.',1)[-1]=='MAX_TOKENS':
                    raise AnalysisError('Gemini response was truncated. No incomplete clip selections were accepted.')
        usage=getattr(response,'usage_metadata',None)
        cost=_usage(getattr(usage,'prompt_token_count',None),getattr(usage,'candidates_token_count',None),model,'google')
        result=parse_selection(response.text,duration,'Gemini',allow_empty=allow_empty)
        return {**result,'analysis_provider':'google','analysis_model':model,'cost_analysis':cost}
    except (AnalysisError,GeminiRequestError):raise
    except errors.APIError as error:
        messages={400:'Gemini rejected the request or input limits.',401:'Gemini authentication failed.',
                  403:'Gemini access was denied.',429:'Gemini rate or quota limit reached.'}
        raise AnalysisError(messages.get(error.code,'Gemini request failed.')+f' HTTP {error.code}.') from None
    except Exception as error:
        raise AnalysisError(f'Gemini analysis failed ({type(error).__name__}). No usable response was accepted.') from None
    finally:
        if client is not None:client.close()


def omniroute_selection(prompt,frames,duration,*,model=None,allow_empty=False):
    base=os.getenv('OMNIROUTE_BASE_URL','http://localhost:20128/v1').rstrip('/')
    model=model or os.getenv('OMNIROUTE_MODEL','antigravity/claude-sonnet-4-6')
    try:
        url=urlsplit(base)
        valid=(url.scheme=='http' and url.hostname in ('localhost','127.0.0.1','::1') and url.port is not None
               and not url.username and not url.password and url.path=='/v1' and not url.query and not url.fragment)
    except ValueError:valid=False
    if not valid:raise AnalysisError('OmniRoute base URL must be an explicit loopback HTTP /v1 endpoint without credentials or query parameters.')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}',model):raise AnalysisError('Invalid OmniRoute model ID.')
    key=omniroute_key()
    content=[{'type':'text','text':prompt}]
    for second,frame in frames:
        content.extend([{'type':'text','text':f'Source frame at {second} seconds.'},
                        {'type':'image_url','image_url':{'url':'data:image/jpeg;base64,'+base64.b64encode(frame).decode()}}])
    body={'model':model,'messages':[{'role':'user','content':content}],
          'stream':False,'max_tokens':12000,'response_format':{'type':'json_object'}}
    if len(json.dumps(body).encode())>8_000_000:raise AnalysisError('OmniRoute evidence exceeds the 8 MB request bound.')
    print(f'OmniRoute request model: {model} (one request; reusing prepared transcript and frames).',flush=True)
    try:
        started=time.monotonic()
        with httpx.Client(timeout=httpx.Timeout(180,connect=5),follow_redirects=False,trust_env=False) as client:
            with client.stream('POST',base+'/chat/completions',headers={'Authorization':'Bearer '+key,'X-Omniroute-Rtk':'off'},json=body) as response:
                if response.status_code!=200:
                    error=OmniRouteStop if response.status_code in (401,403,429) else AnalysisError
                    raise error(f'OmniRoute HTTP {response.status_code}. No same-model retry was issued.')
                raw=bytearray()
                for block in response.iter_bytes(16384):
                    raw.extend(block)
                    if len(raw)>2_000_000 or time.monotonic()-started>180:
                        raise AnalysisError('OmniRoute response exceeded its size or time bound.')
                data=json.loads(raw)
        choice=data['choices'][0];message=choice['message']
        if choice.get('finish_reason')=='content_filter' or message.get('refusal'):
            raise SafetyBlocked('OmniRoute returned a safety refusal. No heuristic fallback is permitted.')
        if choice.get('finish_reason')!='stop':raise AnalysisError('OmniRoute output is incomplete; no clip selections were accepted.')
        result=parse_selection(message.get('content'),duration,'OmniRoute',allow_empty=allow_empty)
        reported=data.get('model')
        if not isinstance(reported,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}',reported):reported=model
        print(f'OmniRoute response model: {reported} (reported by gateway).',flush=True)
        usage=data.get('usage') or {}
        cost=_usage(usage.get('prompt_tokens'),usage.get('completion_tokens'),reported,'omniroute')
        return {**result,'analysis_provider':'omniroute','analysis_model':reported,'requested_model':model,'cost_analysis':cost}
    except AnalysisError:raise
    except Exception as error:
        raise AnalysisError(f'OmniRoute request failed ({type(error).__name__}); no gateway retry was issued.') from None


def omniroute_with_failover(prompt,frames,duration,*,allow_empty=False):
    primary=os.getenv('OMNIROUTE_MODEL','antigravity/claude-sonnet-4-6')
    extras=[name.strip() for name in os.getenv('OMNIROUTE_FALLBACK_MODELS',
        'antigravity/gemini-3-flash,antigravity/gemini-3.1-flash-lite').split(',') if name.strip()]
    models=list(dict.fromkeys([primary,*extras]))
    if len(extras)>2 or any(not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}',name) for name in models):
        raise AnalysisError('Invalid OmniRoute model configuration; at most two fallback model IDs are allowed.')
    for index,model in enumerate(models):
        try:return omniroute_selection(prompt,frames,duration,model=model,allow_empty=allow_empty)
        except (SafetyBlocked,OmniRouteStop):raise
        except AnalysisError as error:
            print(f'[warning] OmniRoute model {index+1}/{len(models)} failed: {error}',flush=True)
    raise AnalysisError(f'OmniRoute models failed after {len(models)} bounded requests.')


def heuristic_clips(transcript,duration,target_min=15.0,target_max=60.0):
    """Bounded unranked windows, optionally aligned to existing transcript boundaries."""
    duration=_duration(duration)
    if target_min!=15.0 or target_max!=60.0:raise AnalysisError('Heuristic candidates use fixed 15–60 second bounds.')
    count=min(15,max(1,int(duration//30)))
    segments=[]
    for segment in (transcript or {}).get('segments',[]):
        if not isinstance(segment,dict):continue
        a,b=segment.get('start'),segment.get('end')
        if type(a) in (int,float) and type(b) in (int,float) and math.isfinite(a+b) and 0<=a<b<=duration:segments.append((a,b))
    shorts=[]
    for index in range(count):
        left,right=duration*index/count,duration*(index+1)/count
        starts=[a for a,b in segments if left<=a<=right-15]
        start=min(starts) if starts else left
        target=min(right,start+30)
        ends=[b for a,b in segments if start+15<=b<=min(right,start+60)]
        end=min(ends,key=lambda b:abs(b-target)) if ends else target
        start,end=round(start,3),min(round(end,3),duration)
        if not 15<=end-start<=60:continue
        shorts.append({'start':start,'end':end,'video_title_for_youtube_short':f'Unreviewed candidate {index+1}',
                       'description':'Local time-window candidate; not AI-ranked. Watch and write accurate metadata before publishing.',
                       'youtube_upload':None})
    if not shorts:raise AnalysisError('No valid 15–60 second heuristic candidates. Source retained.')
    return {'shorts':shorts,'is_heuristic':True,'requires_review':True,'analysis_provider':'heuristic',
            'analysis_model':'local-heuristic','cost_analysis':None,
            'analysis_notice':'Heuristic fallback: unranked local candidates, not AI-selected highlights. Watch every clip and review metadata, captions and rights before publishing.'}


def select_clips(transcript,duration,*,prompt_template,source=None,input_video=None,segmented=False,gameplay_framing=False,intelligent_editing=False):
    duration=_duration(duration)
    context=source_context(source or {})
    frame_count = min(20, max(8, math.ceil(duration/12))) if gameplay_framing else 8
    frames=sample_frames(input_video,0,duration,count=frame_count) if input_video else []
    context['frame_seconds']=[second for second,_ in frames]
    words=[]
    for segment in transcript.get('segments',[]):
        for word in segment.get('words',[]):
            a,b=word.get('start'),word.get('end')
            if type(a) in (int,float) and type(b) in (int,float) and math.isfinite(a+b) and 0<=a<b<=duration:
                words.append({'w':str(word.get('word','')),'s':round(a,3),'e':round(b,3)})
    prompt=prompt_template.format(video_duration=duration,transcript_text=json.dumps(transcript.get('text',''),ensure_ascii=False),
        words_json=json.dumps(words,ensure_ascii=False,separators=(',',':')))
    if expanded_hashtags():
        prompt = prompt.replace('2–3 relevant subject/scene hashtags', '3–5 grounded subject/scene keyword hashtags when supported')
    prompt+='\n'+publishing_rules()+'\nSOURCE_CONTEXT_JSON:\n'+json.dumps(context,ensure_ascii=False)
    prompt+='\nTRANSCRIPT_RELIABILITY_JSON:\n'+json.dumps(transcript_evidence(transcript,0,duration),ensure_ascii=False)
    if gameplay_framing:
        from backend.editing.opening_edit import OPENING_RULES
        prompt+=GAMEPLAY_RULES+OPENING_RULES
    print('Analyzing with Gemini...',flush=True)
    try:
        result=_google_selection(prompt,frames,duration,allow_empty=segmented,gameplay_framing=gameplay_framing)
    except SafetyBlocked:raise
    except (AnalysisError,GeminiRequestError) as error:
        # A running backend can spawn new windows using updated code on disk. Only the
        # updated worker opts in, so installing this change cannot reroute an active run.
        if not fallbacks_enabled() or (segmented and os.getenv('OPENSHORTS_SEGMENT_WORKER_OMNIROUTE')!='1'):raise
        print(f'[warning] {str(error).split("No heuristic or whole-video substitute")[0]} Trying OmniRoute with the same evidence.',flush=True)
        try:
            result=omniroute_with_failover(prompt,frames,duration,allow_empty=segmented)
        except SafetyBlocked:raise
        except AnalysisError as error:
            if segmented:raise
            print(f'[warning] {error} Using review-only local heuristic fallback.',flush=True)
            print('Heuristic fallback: local-heuristic (unranked; human review required).',flush=True)
            result=heuristic_clips(transcript,duration)
    from backend.editing.opening_rank import rank_openings, weight
    strength = weight('OPENING_WEIGHT', .25 if intelligent_editing else 0)
    if strength and not result.get('is_heuristic'):
        result['shorts'] = rank_openings(result['shorts'],transcript,duration,strength)
    loop_weight = weight('LOOP_WEIGHT', .15 if intelligent_editing else 0)
    if loop_weight and not result.get('is_heuristic'):
        from backend.editing.loop_rank import rank_loops
        result['shorts'] = rank_loops(result['shorts'], transcript, loop_weight)
    if gameplay_framing:
        from backend.editing.gameplay_framing import validated_cues
        from backend.editing.opening_edit import opening_plan
        for clip in result['shorts']:
            raw_cues = clip.pop('framing', None)
            clip.pop('framing_plan', None)  # Only local validation may create a render plan.
            if clip.pop('gameplay', False) is True:
                clip['framing_plan'] = validated_cues(raw_cues,clip['start'],clip['end'],context['frame_seconds'])
            raw_opening = clip.pop('opening', None)
            clip.pop('opening_plan', None)
            if raw_opening is not None:
                evidence = transcript_evidence(transcript,clip['start'],clip['end'])
                hook, effects = opening_plan(raw_opening,clip,evidence,context['frame_seconds'])
                if hook or effects:
                    clip['opening_plan'] = {'hook':hook,'effects':effects}
        result['gameplay_framing']=True
    return {**result,'publishing_context':context}
