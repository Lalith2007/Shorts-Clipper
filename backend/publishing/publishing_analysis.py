"""Optional single publishing batch. Callers must reserve/approve paid requests."""
import json
from backend.integrations.gemini_failover import generate_with_failover
from pathlib import Path
from backend.publishing.publishing_context import publishing_rules, sample_frames


def enrich_publishing_batch(missing, work_dir, base_name, api_key):
    missing = [clip for clip in missing if len(clip.get('transcript', '').split()) >= 2 or clip.get('context', {}).get('subject')]
    if not missing:
        return {}
    from google import genai
    from google.genai import types

    contents = [publishing_rules() + '\nReturn JSON {"clips":[{"index":0,"title":"...",'
                '"description":"...","hashtags":["#Topic","#AnotherTopic"],"tags":["topic"],'
                '"evidence_quote":"...","scene_summary":"...",'
                '"visual_evidence":{"frame_seconds":[1.0]}}]}.']
    samples = {}
    for clip in missing:
        contents.append(json.dumps(clip, ensure_ascii=False))
        filename = clip.get('video_filename') or f'{Path(base_name).name}_clip_{clip["index"] + 1}.mp4'
        if Path(filename).name != filename:
            raise ValueError('Invalid evidence filename')
        duration = max(.1, clip['end'] - clip['start'])
        frames = sample_frames(Path(work_dir) / filename, 0, duration)
        samples[clip['index']] = [round(clip['start'] + t, 3) for t, _ in frames]
        for (second, frame), source_second in zip(frames, samples[clip['index']]):
            contents.append(f'Clip {clip["index"]}, source timestamp {source_second} seconds (clip offset {second}).')
            contents.append(types.Part.from_bytes(data=frame, mime_type='image/jpeg'))
    client = genai.Client(api_key=api_key, http_options=types.HttpOptions(
        timeout=180000, retry_options=types.HttpRetryOptions(attempts=1)))
    try:
        response, _model = generate_with_failover(client, contents=contents,
            config=types.GenerateContentConfig(response_mime_type='application/json', temperature=.2))
        payload = json.loads(response.text)
        rows = payload.get('clips') if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise ValueError('Publishing analysis did not return a clips array.')
        requested = {clip['index'] for clip in missing}
        return {row['index']: {**row, '_sampled_frame_seconds': samples.get(row['index'], [])} for row in rows
                if isinstance(row, dict) and type(row.get('index')) is int and row['index'] in requested}
    finally:
        client.close()
