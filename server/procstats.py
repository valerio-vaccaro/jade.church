"""CPU and memory of process trees, for the status page (/status.html).

Reads /proc on Linux; elsewhere (macOS) falls back to `ps`. Standard library only.
CPU is a percentage of one core, measured between two calls (the first call uses the
process's average since it started).
"""

import os
import subprocess
import threading
import time

_PROC = os.path.isdir('/proc/self')
_TICKS = os.sysconf('SC_CLK_TCK') if hasattr(os, 'sysconf') else 100
_PAGE = os.sysconf('SC_PAGE_SIZE') if hasattr(os, 'sysconf') else 4096


def _boot_time():
    try:
        with open('/proc/uptime') as f:
            return time.time() - float(f.read().split()[0])
    except OSError:
        return None


def _read_proc():
    """{pid: {ppid, rss, cpu_s, threads, started}} for every process, from /proc."""
    boot = _boot_time()
    procs = {}
    for name in os.listdir('/proc'):
        if not name.isdigit():
            continue
        try:
            with open(f'/proc/{name}/stat') as f:
                stat = f.read()
        except OSError:
            continue                                  # exited meanwhile
        fields = stat[stat.rfind(')') + 2:].split()   # after "pid (comm) "
        procs[int(name)] = {
            'ppid': int(fields[1]),
            'cpu_s': (int(fields[11]) + int(fields[12])) / _TICKS,
            'threads': int(fields[17]),
            'started': boot + int(fields[19]) / _TICKS if boot else None,
            'rss': int(fields[21]) * _PAGE,
        }
    return procs


def _ps_time(text):
    """ps cumulative CPU time: [[dd-]hh:]mm:ss[.cc] -> seconds."""
    days = 0
    if '-' in text:
        d, text = text.split('-', 1)
        days = int(d)
    secs = 0.0
    for part in text.split(':'):
        secs = secs * 60 + float(part)
    return days * 86400 + secs


def _read_ps():
    out = subprocess.run(['ps', '-A', '-o', 'pid=,ppid=,rss=,time='], capture_output=True, text=True,
                         timeout=5).stdout
    procs = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        try:
            procs[int(parts[0])] = {'ppid': int(parts[1]), 'rss': int(parts[2]) * 1024,
                                    'cpu_s': _ps_time(parts[3]), 'threads': None, 'started': None}
        except ValueError:
            continue
    return procs


def host_info():
    """CPU count, load average and memory of the machine."""
    info = {'cpus': os.cpu_count() or 1, 'load': None, 'mem_total': None, 'mem_available': None}
    try:
        info['load'] = [round(x, 2) for x in os.getloadavg()]
    except (OSError, AttributeError):
        pass
    try:
        with open('/proc/meminfo') as f:
            mem = {line.split(':')[0]: int(line.split()[1]) * 1024 for line in f if line.split()[1:2]}
        info['mem_total'] = mem.get('MemTotal')
        info['mem_available'] = mem.get('MemAvailable')
    except OSError:
        try:
            info['mem_total'] = os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES')
        except (ValueError, OSError, AttributeError):
            pass
    return info


class Sampler:
    """Takes snapshots of every process and sums CPU/memory over process trees."""

    def __init__(self):
        self._lock = threading.Lock()
        self._last = {}            # pid -> (cpu seconds, wall time) at the previous snapshot
        self._procs = {}
        self._now = 0.0

    def snapshot(self):
        """Read every process once; tree() then works on this snapshot."""
        procs = _read_proc() if _PROC else _read_ps()
        now = time.time()
        with self._lock:
            for pid, p in procs.items():
                prev = self._last.get(pid)
                if prev and now > prev[1]:
                    p['cpu'] = max(0.0, (p['cpu_s'] - prev[0]) / (now - prev[1]) * 100)
                elif p['started'] and now > p['started']:
                    p['cpu'] = p['cpu_s'] / (now - p['started']) * 100     # average since it started
                else:
                    p['cpu'] = 0.0
            self._last = {pid: (p['cpu_s'], now) for pid, p in procs.items()}
            self._procs, self._now = procs, now
        return self

    def descendants(self, pid):
        """pid and every process below it."""
        children = {}
        for child, p in self._procs.items():
            children.setdefault(p['ppid'], []).append(child)
        out, todo = [], [pid]
        while todo:
            cur = todo.pop()
            if cur in self._procs:
                out.append(cur)
                todo.extend(children.get(cur, []))
        return out

    def usage(self, pids):
        """Summed {rss, cpu, procs, threads} of these pids (those still alive)."""
        alive = [self._procs[p] for p in pids if p in self._procs]
        threads = [p['threads'] for p in alive if p['threads'] is not None]
        return {'rss': sum(p['rss'] for p in alive), 'cpu': round(sum(p['cpu'] for p in alive), 1),
                'procs': len(alive), 'threads': sum(threads) if threads else None}

    def tree(self, pid):
        """Usage of pid and its descendants; None when pid is unknown or gone."""
        if not pid or pid not in self._procs:
            return None
        return self.usage(self.descendants(pid))

    def started(self, pid):
        p = self._procs.get(pid)
        return p['started'] if p else None
