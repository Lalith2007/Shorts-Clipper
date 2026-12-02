"""Read-only macOS process-tree sampling with explicit PID and birth identities."""
import re
import subprocess


def command(args):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=8)
        return {'available': p.returncode == 0, 'output': (p.stdout or p.stderr).strip()}
    except (OSError, subprocess.TimeoutExpired) as error:
        return {'available': False, 'error': type(error).__name__}


def parse_processes(raw):
    rows = []
    for line in raw.splitlines():
        fields = line.split(None, 9)
        if len(fields) != 10:
            continue
        pid, parent, cpu, rss = fields[:4]
        rows.append({'pid': int(pid), 'ppid': int(parent), 'cpu_percent': float(cpu),
                     'rss_kib': int(rss), 'birth': ' '.join(fields[4:9]), 'command': fields[9]})
    return rows


def process_tree(rows, tracked):
    # Remember descendants after reparenting, but never adopt a recycled PID.
    owned = {r['pid'] for r in rows if tracked.get(r['pid']) == r['birth']}
    while True:
        children = {r['pid'] for r in rows if r['ppid'] in owned and
                    (r['pid'] not in tracked or tracked[r['pid']] == r['birth'])}
        if children <= owned:
            break
        owned |= children
    for row in rows:
        if row['pid'] in owned:
            tracked[row['pid']] = row['birth']
    return [r for r in rows if r['pid'] in owned]


def processes():
    raw = subprocess.check_output(['ps', '-axo', 'pid=,ppid=,%cpu=,rss=,lstart=,command='], text=True, timeout=8)
    return parse_processes(raw)


def system_metrics():
    return {
        'memory_pressure': command(['memory_pressure', '-Q']),
        'vm_stat': command(['vm_stat']),
        'swap': command(['sysctl', 'vm.swapusage']),
        'pressure_level': command(['sysctl', '-n', 'kern.memorystatus_vm_pressure_level']),
        'thermal': command(['pmset', '-g', 'therm']),
    }


def file_descriptors(pids):
    if not pids:
        return {}
    result = command(['lsof', '-nP', '-w', '-a', '-p', ','.join(map(str, pids)), '-Fpf'])
    counts = {}; pid = None
    for line in result.get('output', '').splitlines():
        if line.startswith('p') and line[1:].isdigit():
            pid = int(line[1:]); counts[pid] = 0
        elif pid is not None and re.match(r'^f\d', line):
            counts[pid] += 1
    return counts
