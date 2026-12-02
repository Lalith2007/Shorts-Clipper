"""Verified-future-job media reclamation; metadata/receipt/source files are never targets."""
import json
from pathlib import Path
import subprocess
from backend.publishing.youtube_publisher import worker_lock
from backend.publishing.youtube_publisher_packs import fingerprint, safe_read


def file_open(path):
    try:
        result=subprocess.run(['lsof','-t','--',str(path)],capture_output=True,timeout=5)
        # Fail closed if lsof is unavailable or cannot determine ownership.
        return result.returncode!=1 or bool(result.stdout) or bool(result.stderr)
    except (OSError,subprocess.SubprocessError):return True


def cleanup(manager,*,active=None,open_file=file_open):
    p=manager.p;policy=manager.policy();active=active or getattr(manager,'active_job',lambda job:True)
    if not policy['enabled'] or policy.get('cleanup',True) is not True:return
    with worker_lock(p.root/'cleanup.lock') as acquired:
        if not acquired:return
        with p.db() as db:rows=[json.loads(r['data']) for r in db.execute("SELECT data FROM drafts WHERE state='scheduled'")]
        for row in rows[:500]:
            origin=(row.get('approval') or {}).get('automation')
            if not origin or not row.get('verified_at') or not row.get('video_id') or row.get('processing')!='succeeded':continue
            verified=row.get('upload_receipt') or {}
            if verified.get('video_id')!=row['video_id'] or verified.get('channel_id')!=row['channel_id'] or verified.get('processing')!='succeeded':continue
            intended=(row['approval'].get('request') or {})
            returned=verified.get('status') or {}
            if (returned.get('privacyStatus')!='private' or returned.get('publishAt')!=intended.get('status',{}).get('publishAt')
                or verified.get('snippet')!=intended.get('snippet') or verified.get('verified_at')!=row['verified_at']
                or row.get('publish_at')!=intended.get('status',{}).get('publishAt')
                or row['channel_id']!=policy['channel_id'] or origin['policy_version']!=policy['version']):continue
            key='auto_cleanup:'+row['id'];receipt=manager.setting(key,{})
            if receipt.get('state')=='deleted' or manager.setting('auto_keep:'+row['id'],False):continue
            if p.now().timestamp()<row['verified_at']+policy.get('cleanup_delay_minutes',15)*60:continue
            if active(row['job_id']) or manager.setting('auto_lease:'+row['job_id'],0)>p.now().timestamp():continue
            try:
                with p.store.lock:
                    folder=p.store._folder(row['job_id']);marker=json.loads(safe_read(folder/'.auto-managed.json',4096))
                    if marker!={'owner':'OpenShorts.ChannelManager.v1','job_id':row['job_id'],'channel_id':row['channel_id']}:continue
                    if any(q.is_symlink() for q in (folder,*folder.parents)):continue
                    pack=p.store.load(row['job_id']);clip=next(c for c in pack['clips'] if c['index']==row['clip_index'])
                    if pack['revision']!=row['revision'] or clip['filename']!=row['filename']:continue
                    name=row['filename']
                    if Path(name).name!=name or not name.endswith('.mp4'):continue
                    target=folder/name
                    # Never remove a clean/base file or another clip's current/reference media.
                    if clip.get('base_filename')==name or name in (clip.get('clean_versions') or {}).values():continue
                    if any(name in json.dumps(c) for c in pack['clips'] if c['index']!=row['clip_index']):continue
                    if clip.get('caption_export',{}).get('status')=='rendering':continue
                    with p.db() as db:
                        if any(json.loads(r['data']).get('job_id')==row['job_id'] and json.loads(r['data']).get('filename')==name for r in db.execute('SELECT data FROM drafts WHERE id!=?',(row['id'],))):continue
                    if target.is_symlink():continue
                    if not target.exists():
                        if receipt.get('state')=='planned' and receipt.get('sha256')==row['sha256']:
                            receipt.update(state='deleted',reclaimed_bytes=0,reconciled=True,notice='File missing after durable deletion intent; reclaimed bytes cannot be attributed after interruption.')
                            with p.db(True) as db:manager.put(db,key,receipt)
                        continue
                    if target.stat().st_nlink!=1 or open_file(target):continue
                    stat=target.stat();identity=(stat.st_dev,stat.st_ino,stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns,stat.st_nlink)
                    sha,size=fingerprint(target)
                    if sha!=row['sha256'] or size!=row['size']:continue
                    # A permanent preview must exist before its only generated media is removed.
                    manager.thumbnail(row['id'])
                    stat=target.stat()
                    if identity!=(stat.st_dev,stat.st_ino,stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns,stat.st_nlink):continue
                    receipt={'state':'planned','filename':name,'job_id':row['job_id'],'sha256':sha,'size':size,'reclaimed_bytes':0,'planned_at':p.now().timestamp()}
                    # The SQLite write lock serializes Keep Local and lease acquisition with unlink.
                    with p.db(True) as db:
                        current=p.get(db,row['id']);live=manager.policy(db)
                        if live!=policy or current!=row or manager.setting('auto_keep:'+row['id'],False,db) or manager.setting('auto_lease:'+row['job_id'],0,db)>p.now().timestamp():continue
                        manager.put(db,key,receipt)
                    with p.db(True) as db:
                        current=p.get(db,row['id']);live=manager.policy(db)
                        if live!=policy or current!=row or manager.setting('auto_keep:'+row['id'],False,db) or manager.setting('auto_lease:'+row['job_id'],0,db)>p.now().timestamp() or active(row['job_id']):continue
                        st=target.stat()
                        if identity!=(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns,st.st_nlink) or st.st_nlink!=1 or target.is_symlink() or open_file(target):continue
                        # lsof is external work: reject identity/link changes occurring during that check too.
                        st=target.lstat()
                        if identity!=(st.st_dev,st.st_ino,st.st_size,st.st_mtime_ns,st.st_ctime_ns,st.st_nlink):continue
                        target.unlink()
                        receipt.update(state='deleted',deleted_at=p.now().timestamp(),reclaimed_bytes=size)
                        manager.put(db,key,receipt);manager.event(db,'media_cleanup',receipt)
            except (OSError,ValueError,KeyError,StopIteration,TypeError,subprocess.SubprocessError):
                # Upload success never becomes failure due to cleanup. Keep planned intent for reconciliation.
                try:
                    with p.db(True) as db:
                        saved=manager.setting(key,{},db)
                        audit={'id':row['id'],'at':p.now().timestamp(),'notice':'Cleanup verification or deletion failed. Media retained unless interrupted after unlink; durable intent will be reconciled.'}
                        if saved.get('state')=='planned':manager.put(db,key,{**saved,'last_error':audit})
                        else:manager.put(db,key,{'state':'deferred','reclaimed_bytes':0,**audit})
                        manager.event(db,'cleanup_deferred',audit)
                except (OSError,ValueError):pass
                continue
