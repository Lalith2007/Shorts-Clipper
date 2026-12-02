"""Narrow generation handoff and hash-proven cleanup inside one owned job workspace."""
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid
from backend.paths import REPO_ROOT
from backend.publishing.publishing_pack import atomic_json, probe_finished_video
from backend.publishing.youtube_publisher_packs import safe_read, fingerprint, signature, read_clip, parse_details

MARKER='.openshorts-publisher-job.json'


def workspace(work,root,job):
    if str(uuid.UUID(job))!=job:raise ValueError('Invalid job identity.')
    work,root=Path(work).absolute(),Path(root).absolute()
    if work!=root/job or any(p.is_symlink() for p in (work,*work.parents)):
        raise ValueError('Cleanup is limited to one exact owned output/job-id workspace.')
    return work


def mark_workspace(work,root,job):
    work=workspace(work,root,job)
    if not work.is_dir() or any(work.iterdir()):raise ValueError('Only a new empty URL-job workspace can be marked for automatic duplicate cleanup.')
    atomic_json(work/MARKER,{'owner':'OpenShortsPublisherJobV1','job_id':job})


def cleanup_duplicates(store,folder,work,work_root,*,probe=probe_finished_video):
    # No traversal of the laptop, saved revisions, uploaded originals, or other jobs.
    pack=json.loads(safe_read(Path(folder)/'pack.json',5_000_000));job=pack['job_id']
    if Path(folder).absolute()!=store._folder(job):raise ValueError('Pack is not the catalog-owned saved folder.')
    work=workspace(work,work_root,job)
    if not (work/MARKER).is_file() or json.loads(safe_read(work/MARKER,1024))!={'owner':'OpenShortsPublisherJobV1','job_id':job}:
        raise ValueError('Missing owned-workspace marker; no cleanup permitted.')
    text=parse_details(safe_read(Path(folder)/'YOUTUBE_UPLOAD_DETAILS.txt',2_000_000))
    if len(text)!=len(pack['clips']):raise ValueError('Incomplete saved pack; retain all work files.')
    # Validate every archived playable final and clean twin before deleting any duplicate.
    saved={}
    for clip in pack['clips']:
        row=read_clip(store,job,clip['index'],probe=probe)
        paths=[Path(folder)/row['filename']]
        paths.extend(Path(folder)/name for name in set((clip.get('clean_versions') or {}).values()))
        for path in paths:
            digest,size=fingerprint(path)
            if not probe(path):raise ValueError('Saved archive failed validation. Work files retained.')
            saved[(digest,size)]=path
    candidates=sorted(p for p in work.iterdir() if p.suffix.lower() in ('.mp4','.mkv','.webm','.mov'))
    if len(candidates)>300:raise ValueError('Too many work files for bounded duplicate cleanup.')
    deletions=[];keep=dict(saved)
    for path in candidates:
        if path.is_symlink() or not path.is_file():continue
        digest,size=fingerprint(path);key=(digest,size)
        if key in keep:
            survivor=keep[key]
            # Recheck both the saved survivor and exact candidate immediately before unlink.
            if fingerprint(survivor)!=(digest,size):raise ValueError('Surviving copy changed; stop cleanup.')
            before=path.stat()
            if fingerprint(path)!=(digest,size) or signature(before)!=signature(path.stat()):raise ValueError('Candidate changed; stop cleanup.')
            path.unlink();deletions.append(path.name)
        else:keep[key]=path  # Never delete the last unique downloaded source or unique intermediate.
    return {'job_id':job,'deleted':deletions,'notice':'Only hash-identical files inside this owned finished job were removed. Last unique copies and all saved outputs remain.'}


def invoke_publisher_cli(pack,work=None,*,cleanup=False):
    command=[sys.executable,'-m','backend.publishing.youtube_auto_publish','--path',pack['folder'],'--prepare-only']
    if cleanup and work:command+=['--cleanup-work',str(work)]
    # The subprocess emits only a short summary, never credentials, sessions or complete metadata.
    result=subprocess.run(command,cwd=REPO_ROOT,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=300,check=False)
    return result.returncode==0
