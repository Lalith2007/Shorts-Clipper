#!/usr/bin/env python3
"""Exact-folder publishing handoff. Automatic preparation; explicit terminal batch approval."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import sys
import time
from backend.publishing.publishing_pack import PublishingStore, atomic_json, probe_finished_video
from backend.publishing.youtube_growth_auth import private_root
from backend.publishing.youtube_publisher_packs import catalog, read_clip
from backend.paths import REPO_ROOT as ROOT


def resolve_folder(store,folder):
    folder=Path(folder).absolute()
    if any(p.is_symlink() for p in (folder,*folder.parents)):raise ValueError('Publisher path must not contain symlinks.')
    jobs={r['job_id'] for r in catalog(store)}
    for job in jobs:
        try:
            if store._folder(job)==folder:return job
        except (OSError,ValueError):continue
    raise ValueError('Choose the exact existing catalog-owned generated pack folder, not a parent or arbitrary MP4 directory.')


def prepare_folder(store,folder,*,probe=probe_finished_video):
    job=resolve_folder(store,folder);clips=[]
    for item in catalog(store):
        if item['job_id']!=job:continue
        if item.get('error'):raise ValueError(item['error'])
        row=read_clip(store,job,item['clip_index'],probe=probe)
        clips.append({k:v for k,v in row.items() if k not in ('path','pack')})
    if not clips:raise ValueError('No explicit finished clips found in this pack.')
    return {'job_id':job,'folder':str(Path(folder).absolute()),'upload_approved':False,'clips':clips,
            'notice':'Exact-folder analysis only. No upload approval, Google consent or publication was performed.'}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--path','--path-to-current-generated-clips-in-openshorts-generated',required=True,type=Path,help='Exact saved pack folder (legacy generated or indexed folder-first).')
    parser.add_argument('--prepare-only',action='store_true',help='Generation hook: prepare only, never consent/upload/approve.')
    parser.add_argument('--approve',action='store_true',help='Interactive exact-batch approval. Requires an actual terminal and complete review/disclosures.')
    parser.add_argument('--private-test',action='store_true',help='Private-only acceptance test; exactly one selected clip, no publishAt.')
    parser.add_argument('--clip',type=int,action='append',help='1-based explicit clip number; may repeat, defaults to all pack clips.')
    parser.add_argument('--posts-per-day',type=int,choices=(1,2),default=1)
    parser.add_argument('--propose-new-times',action='store_true',help='Explicitly clear source date choices in publisher drafts and propose new future times at batch preview. Original pack dates remain unchanged.')
    parser.add_argument('--lead-minutes',type=int,default=120)
    parser.add_argument('--made-for-kids',choices=('yes','no'))
    parser.add_argument('--synthetic-media',choices=('yes','no'))
    parser.add_argument('--paid-promotion',choices=('yes','no'))
    parser.add_argument('--rights-confirmed',action='store_true')
    parser.add_argument('--reviewed',action='store_true',help='I previewed each selected finished clip and verified its metadata.')
    parser.add_argument('--historical-uploads-reviewed',action='store_true')
    parser.add_argument('--metadata-source',choices=('manifest','text'),help='Explicit reconciliation choice for conflicting text/manifest fields.')
    parser.add_argument('--cleanup-work',type=Path,help='Remove only hash-proven duplicates in this marked output/job-id workspace, after archive validation.')
    args=parser.parse_args(argv)
    if args.prepare_only and args.approve:parser.error('--prepare-only cannot approve uploads.')
    if args.approve and not sys.stdin.isatty():parser.error('Approval requires a human terminal; noninteractive generation cannot approve a batch.')
    store=PublishingStore(ROOT/'generated',output_root=Path(os.environ.get('OPENSHORTS_OUTPUT_ROOT',str(ROOT.parent))))
    service=None
    try:
        report=prepare_folder(store,args.path)
        folder=private_root(ROOT/'.youtube-publisher'/'prepared')
        if len(json.dumps(report).encode())>2_000_000:raise ValueError('Preparation receipt exceeds 2 MB; narrow the pack.')
        atomic_json(folder/(report['job_id']+'.json'),report)
        selected=[c for c in report['clips'] if not args.clip or c['clip_index']+1 in args.clip]
        if not selected or (args.clip and set(args.clip)!={c['clip_index']+1 for c in selected}):raise ValueError('Selected clip numbers do not match this exact pack.')
        if args.cleanup_work:
            from backend.publishing.youtube_publisher_job import cleanup_duplicates
            cleanup=cleanup_duplicates(store,args.path,args.cleanup_work,Path(os.environ.get('OPENSHORTS_JOB_OUTPUT_ROOT',str(ROOT/'output'))))
            print('Verified job-local duplicate cleanup:',len(cleanup['deleted']),'files; unique sources and saved outputs retained.')
        connection_file=ROOT/'.youtube-publisher'/'auth'/'connection.json'
        if not connection_file.is_file():
            print('Prepared',len(selected),'finished clips from',report['job_id']+'. Connect the separate publisher in OpenShorts, then review/approve this exact folder. No uploads started.')
            if args.approve:raise ValueError('Connect and confirm the separate publisher channel in the app first; consent is never initiated by this job.')
            return 0
        from backend.publishing.youtube_publisher import YouTubePublisher
        service=YouTubePublisher(ROOT/'.youtube-publisher',store)
        ids=[]
        for clip in selected:
            row=service.prepare(report['job_id'],clip['clip_index']);changes={}
            for key in ('made_for_kids','synthetic_media','paid_promotion'):
                value=getattr(args,key)
                if value is not None:changes[key]=value=='yes'
            for key,flag in (('rights_confirmed','rights_confirmed'),('preview_reviewed','reviewed'),('historical_upload_reviewed','historical_uploads_reviewed')):
                if getattr(args,flag):changes[key]=True
            if args.metadata_source:changes['metadata_choice']=args.metadata_source
            if args.propose_new_times:changes['publish_at']=None
            if changes:row=service.edit(row['id'],row['version'],changes)
            ids.append(row['id'])
        if not args.approve:
            print('Prepared',len(ids),'publisher drafts for this folder only. Research suggestions and manual fields retained. Review in OpenShorts or rerun with explicit --approve and disclosure/review flags. No uploads started.')
            return 0
        preview=service.preview(ids,mode='private_test' if args.private_test else 'schedule',posts_per_day=args.posts_per_day,lead_minutes=args.lead_minutes)
        print(json.dumps(preview,ensure_ascii=False,indent=2))
        typed=input('\nReal upload approval. Type exactly '+preview['confirmation']+' (anything else cancels): ')
        if typed!=preview['confirmation']:print('Cancelled. No batch approved.');return 1
        service.approve(preview['preview_id'],typed)
        deadline=time.monotonic()+1800
        while time.monotonic()<deadline:
            service.run_once(keys=ids)
            rows=[r for r in service.status()['drafts'] if r['id'] in ids]
            if all(r['state'] not in ('approved','initiating','uploading','verifying') for r in rows):break
            time.sleep(2)
        rows=[row for row in service.status()['drafts'] if row['id'] in ids]
        for row in rows:print(row['filename'],row['state'],'video ID:',row.get('video_id') or 'not established',row.get('notice',''))
        return 0 if len(rows)==len(ids) and all(row['state'] in ('scheduled','private_test_uploaded') for row in rows) else 2
    except (ValueError,OSError) as error:
        print('Publisher stopped safely:',str(error) if isinstance(error,ValueError) else 'Private ledger/files/keyring unavailable. Preserve history; no blind retry.',file=sys.stderr);return 2
    finally:
        if service:service.close()

if __name__=='__main__':raise SystemExit(main())
