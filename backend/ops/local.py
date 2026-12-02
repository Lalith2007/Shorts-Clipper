"""OpenShorts local-only service control. No installs, uploads, policy writes or forced kills."""
import argparse
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from backend.ops.resource_sampling import processes
from backend.paths import REPO_ROOT as ROOT
STATE=ROOT/'.local-services'
SERVICES={
    'backend': {'port':8000,'cwd':ROOT,'marker':('backend.api.server',),'health':'/api/runtime',
                'command':[str(ROOT/'.venv/bin/python'),'-B','-m','backend.api.server','--host','127.0.0.1','--port','8000']},
    'renderer': {'port':3100,'cwd':ROOT/'render-service','marker':('server.js','server.ts'),'health':'/health',
                 'command':['node','dist/server.js']},
    'dashboard': {'port':5173,'cwd':ROOT/'dashboard','marker':('vite',),'health':'/index.html',
                  'command':['node','node_modules/vite/bin/vite.js','preview','--host','127.0.0.1','--port','5173','--strictPort']},
}


def same_process(identity, rows):
    return any(r['pid']==identity['pid'] and r['birth']==identity['birth'] for r in rows)


def get(port,path):
    request=urllib.request.Request(f'http://127.0.0.1:{port}{path}',headers={'Origin':'http://127.0.0.1:5173'})
    with urllib.request.urlopen(request,timeout=4) as response:
        data=response.read()
        return json.loads(data) if 'application/json' in response.headers.get('Content-Type','') else {'http_status':response.status}


def listener(service):
    config=SERVICES[service]
    found=subprocess.run(['lsof',f'-tiTCP:{config["port"]}','-sTCP:LISTEN'],capture_output=True,text=True)
    pids=set(int(p) for p in found.stdout.split())
    if not pids:return None
    if len(pids)!=1:raise RuntimeError(f'Multiple listeners on port{config["port"]}; inspect ownership manually')
    pid=pids.pop();row=next(r for r in processes() if r['pid']==pid)
    cwd=subprocess.check_output(['lsof','-a','-p',str(pid),'-d','cwd','-Fn'],text=True)
    owner=subprocess.check_output(['ps','-p',str(pid),'-o','uid='],text=True).strip()
    if not any(marker in row['command'] for marker in config['marker']) or f'n{config["cwd"]}\n' not in cwd or int(owner)!=os.getuid():
        raise RuntimeError(f'Port{config["port"]} belongs to an unrecognized process; nothing was signalled')
    return {k:row[k] for k in ('pid','birth')}


def save(state):
    temporary=STATE/'services.tmp'
    temporary.write_text(json.dumps(state,indent=2));os.chmod(temporary,0o600)
    temporary.replace(STATE/'services.json')


def start():
    if shutil.disk_usage(ROOT).free<4*1024**3:raise RuntimeError('Need4GiB free before starting; no files were deleted')
    for executable in ('ffmpeg','ffprobe','node','npm','lsof'):
        if not shutil.which(executable):raise RuntimeError(f'Missing required installed tool: {executable}')
    state={};created=[]
    env=os.environ|{'MAX_CONCURRENT_JOBS':'1','OPENSHORTS_LOCAL_YOUTUBE_AUTH':'1',
                    'VITE_BACKEND_URL':'http://127.0.0.1:8000','VITE_RENDERER_URL':'http://127.0.0.1:3100'}
    chrome=Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
    if chrome.exists():env.setdefault('REMOTION_BROWSER_EXECUTABLE',str(chrome))
    try:
        for name,config in SERVICES.items():
            identity=listener(name)
            if identity is None:
                if name in ('renderer','dashboard'):
                    subprocess.run(['npm','run','build'],cwd=config['cwd'],env=env,check=True,
                                   stdout=(STATE/f'{name}-build.log').open('w'),stderr=subprocess.STDOUT)
                with (STATE/f'{name}.log').open('a') as log:
                    p=subprocess.Popen(config['command'],cwd=config['cwd'],env=env,stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
                row=next(r for r in processes() if r['pid']==p.pid)
                identity={k:row[k] for k in ('pid','birth')};created.append(identity)
            state[name]=identity;save(state)
            for _ in range(60):
                if not same_process(identity,processes()):raise RuntimeError(f'{name} exited; inspect {STATE/name}.log')
                try:get(config['port'],config['health']);break
                except (OSError,ValueError):time.sleep(1)
            else:raise RuntimeError(f'{name} health check timed out; inspect local logs')
        print(json.dumps({'status':'running','url':'http://127.0.0.1:5173/index.html#app','services':state,
                          'publishing_policy':'unchanged; never automatically activated','cleanup':'unchanged'},indent=2))
    except BaseException:
        # Stop only newly launched idle services; adopted services are never a failure-cleanup target.
        for identity in reversed(created):
            if same_process(identity,processes()):os.kill(identity['pid'],signal.SIGINT)
        raise


def stop():
    state=json.loads((STATE/'services.json').read_text())
    if 'backend' in state and same_process(state['backend'],processes()):
        runtime=get(8000,'/api/runtime')
        if 'activity' not in runtime or any(runtime['activity'].values()):
            raise RuntimeError('Backend outdated or generation/render active. Finish/cancel work before stopping')
        policy=get(8000,'/api/youtube-publisher/manager')['policy']
        live=get(8000,'/api/live')
        if policy['enabled'] or live['status'] not in ('idle','ended','failed','stopped'):
            raise RuntimeError('Pause publishing and stop live capture in the website before stopping')
    for name in ('backend','renderer','dashboard'):
        identity=state.get(name)
        if not identity or not same_process(identity,processes()):continue
        if listener(name)!=identity:raise RuntimeError(f'{name} listener ownership changed; refusing signal')
        os.kill(identity['pid'],signal.SIGINT)
        deadline=time.monotonic()+90
        while same_process(identity,processes()) and time.monotonic()<deadline:time.sleep(.2)
        if same_process(identity,processes()):raise RuntimeError(f'{name} still draining; no forced kill. Inspect logs')
    print('Owned services exited normally. Saved media, policy and ledgers unchanged.')


def status():
    result={}
    for name,config in SERVICES.items():
        try:result[name]={'process':listener(name),'health':get(config['port'],config['health'])}
        except (OSError,ValueError,RuntimeError) as error:result[name]={'unavailable':str(error)}
    for name,path in (('publisher','/api/youtube-publisher/status'),('growth','/api/youtube-growth/status')):
        try:
            data=get(8000,path);result[name]={k:data.get(k) for k in ('state','notice','channel','worker_running','worker_notice')}
        except (OSError,ValueError) as error:result[name]={'unavailable':str(error)}
    print(json.dumps(result,indent=2))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('action',choices=('start','stop','status'))
    args=parser.parse_args();STATE.mkdir(mode=0o700,exist_ok=True)
    with (STATE/'control.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise SystemExit('Another local start/stop command is running')
        try:globals()[args.action]()
        except (OSError,RuntimeError,subprocess.SubprocessError) as error:raise SystemExit(str(error))
