#!/usr/bin/env python3
"""jade.church session broker: one emulator per visitor, up to --slots at the same time.

The broker is the public web server. Each visitor (a browser, told apart by a cookie) gets a
slot of their own: a jade_web.py process with its own libjade worker, storage (NVS) and run
history. When every slot is taken, the page says so.

  - After --idle-timeout seconds without activity (default 60) the emulator is stopped and its
    slot freed. The page shows the countdown, then the last screen in gray marked STOPPED.
  - The next action (a button, a key, running a flow, an RPC...) starts it again with the same
    storage, on the same slot (so the same TCP port) when that slot is still free.
  - Activity: page loads, every POST the page makes, bytes over the slot's TCP port, and a
    running flow or suite. Screen updates and other polling are not activity.
  - Slot N (1-based) has the TCP port --bridge-port + N - 1, speaking Jade's CBOR-RPC: point
    jadepy or other tools at it. Connecting to a stopped slot starts its last emulator again.
  - Pages and data that need no emulator (font/logo/screen designers, about, flow files, the
    shared test pinserver records) are served by one extra "hub" instance, so they work even
    when every slot is taken.
  - One test pinserver is shared by all slots.

Every emulator is reachable by anyone who can reach these ports, and its secrets are readable:
for testing only, never with real funds.

  ./run.sh --broker [options]       (or: venv/bin/python server/session_broker.py)
"""

import argparse
import hashlib
import http.client
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import jade_web
import procstats
from firmware import default_firmware, list_firmware

logger = logging.getLogger('jade-broker')

JADE_WEB = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'jade_web.py')
COOKIE = 'jc_sid'
SID_RE = re.compile(r'^[A-Za-z0-9_-]{22}$')       # secrets.token_urlsafe(16)
SESSIONS_MARKER = '.jade-church-sessions'          # only a folder holding this is ever cleaned
MAX_BODY = jade_web.MAX_BODY
HOP_HEADERS = {'connection', 'keep-alive', 'proxy-connection', 'transfer-encoding', 'te', 'trailer',
               'upgrade', 'server', 'date'}
PAGES = ('/', '/index.html')                       # the emulator page: loading it claims a slot
# Requests every instance answers the same way, served by the hub (no slot needed):
SHARED_GET = ('/api/reference', '/api/flows', '/api/fonts', '/api/logos', '/api/button-events',
              '/api/pinserver')
SHARED_POST = ('/api/flow/check', '/api/pinserver/messages/clear', '/api/pinserver/reset',
               '/api/pinserver/delete')


def _under(path, prefixes):
    return any(path == p or path.startswith(p + '/') for p in prefixes)


def get_json(port, path, timeout=2.0):
    """GET a JSON endpoint of a local instance; None if it does not answer."""
    try:
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
        try:
            conn.request('GET', path, headers={'Host': f'127.0.0.1:{port}'})
            resp = conn.getresponse()
            body = resp.read()
        finally:
            conn.close()
        return json.loads(body) if resp.status == 200 else None
    except (OSError, ValueError, http.client.HTTPException):
        return None


def port_in_use(port):
    with socket.socket() as s:
        return s.connect_ex(('127.0.0.1', port)) == 0


def start_instance(port, bridge_port, nvs_file, runs_dir, lib, log_path, args):
    """Start a jade_web.py on 127.0.0.1:port in a process group of its own. Returns the process
    once it answers, or raises RuntimeError."""
    cmd = [sys.executable, JADE_WEB, '--host', '127.0.0.1', '--port', str(port),
           '--bridge-host', '127.0.0.1', '--bridge-port', str(bridge_port),
           '--nvs-file', nvs_file, '--runs-dir', runs_dir, '--lib', lib,
           '--pinserver-port', str(args.pinserver_port), '--pinserver-host', args.pinserver_host,
           '--log-level', args.log_level]
    with open(log_path, 'ab') as log:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                cwd=jade_web.ROOT, start_new_session=True)
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f'emulator exited while starting (code {proc.returncode}, see {log_path})')
        if get_json(port, '/api/info', timeout=1) is not None:
            return proc
        time.sleep(0.2)
    stop_instance(proc)
    raise RuntimeError(f'emulator did not start within 40 s (see {log_path})')


def stop_instance(proc, timeout=10):
    """SIGTERM to jade_web.py only: it stops its libjade worker, which saves the NVS. Then
    SIGKILL whatever is left of its process group."""
    if proc is None:
        return
    if proc.poll() is None:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            logger.warning('emulator pid %d did not stop in %d s: killing it', proc.pid, timeout)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(2)
    except subprocess.TimeoutExpired:
        pass


class Slot:
    def __init__(self, index, args):
        self.index = index
        self.web_port = args.instance_port + index
        self.bridge_port = args.internal_bridge_port + index if args.bridge_port >= 0 else -1
        self.tcp_port = args.bridge_port + index if args.bridge_port >= 0 else None
        self.session = None          # the session running (or starting/stopping) here
        self.last_session = None     # the session that used it last: it gets it back if still free
        self.released = 0.0          # when it was freed: free slots are handed out oldest first
        self.usable = True


class Session:
    def __init__(self, sid, sessions_dir, lib):
        self.sid = sid
        self.dir = os.path.join(sessions_dir, sid)
        self.nvs = os.path.join(self.dir, 'nvs_flash.bin')
        self.runs = os.path.join(self.dir, 'runs')
        self.lib = lib
        # new | starting | running | stopping | stopped | full | failed
        self.state = 'new'
        self.slot = None
        self.last_slot = None
        self.proc = None
        self.last_activity = time.monotonic()
        self.seen = time.time()          # wall clock, for --session-ttl
        self.busy = False                # a flow or suite is running: the countdown is paused
        self.status_checked = 0.0
        self.error = None
        self.label = hashlib.sha256(sid.encode()).hexdigest()[:6]   # shown on the status page, not the cookie
        self.started_at = None           # wall clock: when its emulator last started
        self.state_since = time.time()   # wall clock: when it entered its state


class Broker:
    def __init__(self, args):
        self.args = args
        self.lock = threading.Condition()
        self.slots = [Slot(i, args) for i in range(args.slots)]
        self.sessions = {}
        self.hub = None
        self.hub_port = args.instance_port + args.slots
        self.closing = False
        self.started_at = time.time()
        self.pinserver = None
        self.sampler = procstats.Sampler()

    # -- sessions
    def new_session(self):
        sid = secrets.token_urlsafe(16)
        session = Session(sid, self.args.sessions_dir, self.args.lib)
        os.makedirs(session.runs, exist_ok=True)
        with self.lock:
            self.sessions[sid] = session
        logger.info('new session %s', sid[:6])
        return session

    def session(self, sid):
        if not sid or not SID_RE.match(sid):
            return None
        with self.lock:
            return self.sessions.get(sid)

    def touch(self, session):
        session.last_activity = time.monotonic()
        session.seen = time.time()

    def port_of(self, session):
        with self.lock:
            return session.slot.web_port if session.state == 'running' and session.slot else None

    def _pick_slot(self, session):
        free = [s for s in self.slots if s.session is None and s.usable]
        if not free:
            return None
        if session.last_slot is not None and self.slots[session.last_slot] in free:
            return self.slots[session.last_slot]
        # Keep freed slots for their last users as long as possible: never-used slots first,
        # then those freed longest ago.
        free.sort(key=lambda s: (s.last_session is not None, s.released))
        return free[0]

    def ensure_running(self, session, timeout=60):
        """Start the session's emulator unless it runs: on its last slot if free, otherwise on
        any free slot. False if no slot is free (state 'full') or it failed to start."""
        deadline = time.monotonic() + timeout
        with self.lock:
            while True:
                if self.closing:
                    return False
                if session.state == 'running':
                    return True
                if session.state in ('starting', 'stopping'):       # someone else is on it
                    left = deadline - time.monotonic()
                    if left <= 0:
                        return False
                    self.lock.wait(left)
                    continue
                slot = self._pick_slot(session)
                if slot is None:
                    if session.state != 'full':
                        session.state_since = time.time()
                    session.state = 'full'
                    session.error = f'All {len(self.slots)} emulators are in use.'
                    return False
                slot.session, session.slot = session, slot
                session.state, session.error = 'starting', None
                session.state_since = time.time()
                break
        log_path = os.path.join(session.dir, 'emulator.log')
        try:
            proc = start_instance(slot.web_port, slot.bridge_port, session.nvs, session.runs,
                                  session.lib, log_path, self.args)
            error = None
        except Exception as exc:                # noqa: BLE001 - reported to the page
            proc, error = None, str(exc)
            logger.error('session %s: %s', session.sid[:6], error)
        with self.lock:
            if proc:
                session.proc, session.state = proc, 'running'
                session.started_at = session.state_since = time.time()
                session.last_slot, slot.last_session = slot.index, session
                session.busy, session.status_checked = False, 0.0
                self.touch(session)
                logger.info('session %s: emulator %d started (pid %d)', session.sid[:6], slot.index + 1, proc.pid)
            else:
                slot.session, slot.released = None, time.time()
                session.slot, session.state, session.error = None, 'failed', error
                session.state_since = time.time()
            self.lock.notify_all()
        return proc is not None

    def stop(self, session, reason):
        with self.lock:
            if session.state != 'running':
                return
            session.state = 'stopping'
            slot, proc = session.slot, session.proc
            self.lock.notify_all()
        # restart later with the firmware the user switched to, if they did
        fw = get_json(slot.web_port, '/api/firmware')
        if fw and fw.get('active'):
            path = os.path.join(jade_web.FIRMWARE_DIR, os.path.basename(fw['active']))
            if os.path.isfile(path):
                session.lib = path
        stop_instance(proc)
        with self.lock:
            slot.session, slot.released = None, time.time()
            session.slot, session.proc, session.busy = None, None, False
            session.state, session.state_since = 'stopped', time.time()
            self.lock.notify_all()
        logger.info('session %s: emulator %d stopped (%s)', session.sid[:6], slot.index + 1, reason)

    def session_on_slot(self, slot):
        """For a TCP connection to `slot`: its running session, or the session that used it
        last, started again if the slot is free. None if neither."""
        with self.lock:
            session = slot.session or slot.last_session
            if session is None or (slot.session is None and session.state not in ('stopped', 'failed', 'full')):
                return None
            if slot.session is None:
                session.last_slot = slot.index              # ask for this very slot
        if not self.ensure_running(session):
            return None
        with self.lock:
            return session if session.slot is slot else None

    def describe(self, session, request_host):
        """The page's view of its session (GET /_session)."""
        t = self.args.idle_timeout
        with self.lock:
            used = sum(1 for s in self.slots if s.session is not None)
            info = {'broker': True, 'slots_total': len(self.slots), 'slots_used': used,
                    'idle_timeout': t, 'state': 'none'}
            if session is None:
                return info
            slot = session.slot or (self.slots[session.last_slot] if session.last_slot is not None else None)
            info.update(state=session.state, busy=session.busy, error=session.error,
                        slot=slot.index + 1 if slot else None)
            if session.state == 'running':
                info['idle_left'] = t if session.busy else max(0, round(t - (time.monotonic() - session.last_activity)))
            if slot and slot.tcp_port:
                host = self.args.bridge_host
                if host in ('0.0.0.0', '::', ''):
                    host = urlsplit(f'//{request_host}').hostname or 'localhost'
                info['tcp'] = {'host': host, 'port': slot.tcp_port}
            return info

    def status(self, viewer):
        """Everything the status page shows (GET /_status): every slot with its emulator's
        CPU/memory, the sessions waiting for or holding a stopped emulator, and the platform."""
        sampler = self.sampler.snapshot()
        now, t = time.time(), self.args.idle_timeout
        hub_pid = self.hub.pid if self.hub and self.hub.poll() is None else None
        pin_pid = self.pinserver.pid if self.pinserver and self.pinserver.poll() is None else None
        with self.lock:
            slots, emulator_pids = [], []
            for slot in self.slots:
                s = slot.session
                row = {'slot': slot.index + 1, 'tcp_port': slot.tcp_port,
                       'state': 'disabled' if not slot.usable else s.state if s else 'free'}
                if s is not None:
                    pid = s.proc.pid if s.proc else None
                    pids = sampler.descendants(pid) if pid else []
                    emulator_pids += pids
                    row.update(session=s.label, you=s is viewer, pid=pid, busy=s.busy,
                               firmware=os.path.basename(s.lib), started=s.started_at,
                               usage=sampler.usage(pids) if pids else None)
                    if s.state == 'running':
                        row['idle_left'] = None if s.busy else max(0, round(t - (time.monotonic() - s.last_activity)))
                else:
                    row['free_since'] = slot.released or None
                    row['kept_for'] = slot.last_session.label if slot.last_session else None
                slots.append(row)
            pending = [{'session': s.label, 'you': s is viewer, 'state': s.state, 'since': s.state_since,
                        'last_slot': s.last_slot + 1 if s.last_slot is not None else None,
                        'firmware': os.path.basename(s.lib), 'error': s.error,
                        'stored': os.path.exists(s.nvs)}
                       for s in self.sessions.values() if s.state in ('full', 'stopped', 'failed')]
        order = {'full': 0, 'failed': 1, 'stopped': 2}
        pending.sort(key=lambda p: (order[p['state']], p['since']))
        me = os.getpid()
        platform = {
            'broker': {'pid': me, 'usage': sampler.usage([me]), 'started': self.started_at},
            'hub': {'pid': hub_pid, 'usage': sampler.tree(hub_pid), 'started': sampler.started(hub_pid)},
            'pinserver': {'pid': pin_pid, 'usage': sampler.tree(pin_pid), 'started': sampler.started(pin_pid),
                          'external': bool(getattr(self.args, 'pinserver_reach', None)) and pin_pid is None},
            'emulators': {'usage': sampler.usage(emulator_pids)},
            'total': {'usage': sampler.tree(me)},
        }
        return {'mode': 'broker', 'now': now, 'started': self.started_at, 'idle_timeout': t,
                'session_ttl': self.args.session_ttl, 'slots_total': len(self.slots),
                'host': procstats.host_info(), 'platform': platform, 'slots': slots, 'pending': pending}

    # -- background work
    def reaper(self):
        """Every second: stop idle emulators, notice crashed ones, forget old sessions."""
        while not self.closing:
            time.sleep(1)
            now = time.monotonic()
            with self.lock:
                running = [s for s in self.sessions.values() if s.state == 'running']
            for s in running:
                slot, proc = s.slot, s.proc
                if proc is None or slot is None:
                    continue
                if proc.poll() is not None:
                    self._crashed(s, proc)
                    continue
                if now - s.status_checked >= 2:
                    s.status_checked = now
                    st = get_json(slot.web_port, '/api/status') or {}
                    flow = st.get('flow')
                    s.busy = bool(st.get('suite')) or bool(flow and flow.get('paused_line') is None)
                if s.busy:
                    self.touch(s)
                elif now - s.last_activity >= self.args.idle_timeout:
                    threading.Thread(target=self.stop, args=(s, 'idle'), daemon=True).start()
            self._keep_hub()
            self._forget_old_sessions()

    def _crashed(self, session, proc):
        with self.lock:
            if session.proc is not proc or session.state != 'running':
                return
            slot = session.slot
            slot.session, slot.released = None, time.time()
            session.slot, session.proc, session.state = None, None, 'stopped'
            session.state_since = time.time()
            session.error = f'The emulator exited (code {proc.returncode}).'
            self.lock.notify_all()
        logger.warning('session %s: emulator %d exited (code %s)', session.sid[:6], slot.index + 1, proc.returncode)
        stop_instance(proc)                       # reap what is left of its process group

    def _forget_old_sessions(self):
        cutoff = time.time() - self.args.session_ttl
        with self.lock:
            old = [s for s in self.sessions.values()
                   if s.seen < cutoff and s.state in ('new', 'stopped', 'full', 'failed')]
            for s in old:
                del self.sessions[s.sid]
                for slot in self.slots:
                    if slot.last_session is s:
                        slot.last_session = None
        for s in old:
            shutil.rmtree(s.dir, ignore_errors=True)
            logger.info('session %s forgotten (unused for %d s)', s.sid[:6], self.args.session_ttl)

    def start_hub(self):
        hub_dir = os.path.join(self.args.sessions_dir, '_hub')
        os.makedirs(hub_dir, exist_ok=True)
        self.hub = start_instance(self.hub_port, -1, 'none', os.path.join(hub_dir, 'runs'), self.args.lib,
                                  os.path.join(hub_dir, 'hub.log'), self.args)
        logger.info('hub (pages and shared data) on 127.0.0.1:%d', self.hub_port)

    def _keep_hub(self):
        if self.hub is not None and self.hub.poll() is not None and not self.closing:
            logger.warning('hub exited (code %s): starting it again', self.hub.returncode)
            try:
                self.start_hub()
            except RuntimeError as exc:
                logger.error('hub: %s', exc)

    def shutdown(self):
        with self.lock:
            self.closing = True
            procs = [s.proc for s in self.sessions.values() if s.proc]
            self.lock.notify_all()
        threads = [threading.Thread(target=stop_instance, args=(p,)) for p in procs + [self.hub]]
        for t in threads:
            t.start()
        for t in threads:
            t.join()


class TcpFront:
    """Slot N's public TCP port: forwards CBOR-RPC to that slot's emulator (starting the slot's
    last one again if it was stopped). The bytes count as activity."""

    def __init__(self, broker, slot, host):
        self.broker, self.slot = broker, slot
        self.sock = socket.create_server((host, slot.tcp_port), reuse_port=False)
        threading.Thread(target=self._accept, daemon=True, name=f'tcp-{slot.tcp_port}').start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        with conn:
            session = self.broker.session_on_slot(self.slot)
            if session is None:
                return                        # nobody's emulator on this slot
            try:
                up = socket.create_connection(('127.0.0.1', self.slot.bridge_port), timeout=5)
                up.settimeout(None)
            except OSError:
                return
            with up:
                t = threading.Thread(target=self._pump, args=(conn, up, session), daemon=True)
                t.start()
                self._pump(up, conn, session)
                t.join()

    def _pump(self, src, dst, session):
        try:
            while data := src.recv(65536):
                dst.sendall(data)
                self.broker.touch(session)
        except OSError:
            pass
        finally:
            for s in (src, dst):
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


def make_handler(broker):
    allowed_hosts = set()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        server_version = 'jade-broker'

        def log_message(self, fmt, *a):
            logger.debug('%s ' + fmt, self.address_string(), *a)

        def _guard(self):
            """Same rule as jade_web.py: no foreign Host (DNS rebinding) or cross-origin requests."""
            host = self.headers.get('Host', '')
            if allowed_hosts and host not in allowed_hosts:
                self._json({'error': {'message': 'bad host'}}, HTTPStatus.FORBIDDEN)
                return False
            origin = self.headers.get('Origin')
            if origin and urlsplit(origin).netloc != host:
                self._json({'error': {'message': 'cross-origin request refused'}}, HTTPStatus.FORBIDDEN)
                return False
            return True

        def _json(self, obj, status=HTTPStatus.OK, cookie=None):
            body = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.send_header('Cache-Control', 'no-store')
            if cookie:
                self._cookie_header(cookie)
            self.end_headers()
            self.wfile.write(body)

        def _cookie_header(self, sid):
            self.send_header('Set-Cookie', f'{COOKIE}={sid}; Path=/; HttpOnly; SameSite=Strict')

        def _sid(self):
            try:
                morsel = SimpleCookie(self.headers.get('Cookie', '')).get(COOKIE)
            except CookieError:
                return None
            return morsel.value if morsel else None

        def do_GET(self):
            self._handle('GET')

        def do_POST(self):
            self._handle('POST')

        def _handle(self, method):
            body = None
            if method == 'POST':
                n = int(self.headers.get('Content-Length') or 0)
                if n > MAX_BODY:
                    self.close_connection = True
                    return self._json({'error': {'message': 'request too large'}}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                body = self.rfile.read(n)
            if not self._guard():
                return
            path = urlsplit(self.path).path
            session = broker.session(self._sid())

            if path == '/_status' and method == 'GET':
                return self._json(broker.status(session))

            if path == '/_session':
                if method == 'POST':                      # "Try again" / "Start" on the page
                    if session is None:
                        return self._json(broker.describe(None, self.headers.get('Host')), HTTPStatus.UNAUTHORIZED)
                    broker.touch(session)
                    broker.ensure_running(session)
                return self._json(broker.describe(session, self.headers.get('Host')))

            if method == 'GET' and path in PAGES:
                new = session is None
                if new:
                    session = broker.new_session()
                broker.touch(session)
                broker.ensure_running(session)            # when full, the page itself says so
                return self._proxy(broker.hub_port, method, body, cookie=session.sid if new else None)

            if not path.startswith('/api/') or _under(path, SHARED_GET if method == 'GET' else SHARED_POST):
                return self._proxy(broker.hub_port, method, body)

            # the visitor's own emulator
            if session is None:
                return self._json({'error': {'code': 'no-session', 'message': 'No emulator session: reload the page.'}},
                                  HTTPStatus.UNAUTHORIZED)
            if method == 'POST':
                broker.touch(session)
                if session.state != 'running':
                    if not broker.ensure_running(session):
                        return self._json({'error': {'code': session.state, 'message': session.error or 'No emulator available.'}},
                                          HTTPStatus.SERVICE_UNAVAILABLE)
                    if path == '/api/input':
                        # the press that starts it again is not passed on: the device has just
                        # booted (like the press that wakes a dimmed Jade)
                        return self._json({'ok': True, 'resumed': True})
            port = broker.port_of(session)
            if port is None:
                full = session.state == 'full'
                return self._json({'error': {'code': session.state,
                                             'message': session.error if full else 'The emulator is stopped.'}},
                                  HTTPStatus.SERVICE_UNAVAILABLE)
            self._proxy(port, method, body)

        def _proxy(self, port, method, body, cookie=None):
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in HOP_HEADERS and k.lower() not in ('host', 'origin', 'cookie', 'content-length')}
            headers['Host'] = f'127.0.0.1:{port}'          # what the instance's Host check accepts
            if body is not None:
                headers['Content-Length'] = str(len(body))
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=None)
            try:
                conn.request(method, self.path, body=body, headers=headers)
                resp = conn.getresponse()
            except OSError:
                conn.close()
                return self._json({'error': {'code': 'stopped', 'message': 'The emulator is not reachable.'}},
                                  HTTPStatus.SERVICE_UNAVAILABLE)
            try:
                self.send_response(resp.status)
                length = resp.getheader('Content-Length')
                for k, v in resp.getheaders():
                    if k.lower() not in HOP_HEADERS:
                        self.send_header(k, v)
                if cookie:
                    self._cookie_header(cookie)
                if length is None:                         # streamed (Server-Sent Events): until it closes
                    self.send_header('Connection', 'close')
                    self.close_connection = True
                self.end_headers()
                if length is not None:
                    self.wfile.write(resp.read())
                else:
                    while chunk := resp.read1(65536):
                        self.wfile.write(chunk)
                        self.wfile.flush()
            except (OSError, http.client.HTTPException):
                self.close_connection = True
            finally:
                conn.close()

    def configure(host, port):
        if host in ('127.0.0.1', 'localhost', '::1'):
            for name in ('127.0.0.1', 'localhost', '[::1]'):
                allowed_hosts.add(f'{name}:{port}')

    Handler.configure = staticmethod(configure)
    return Handler


def prepare_sessions_dir(path):
    """Create the sessions folder, or empty one this broker made before (sessions do not survive
    a broker restart). A folder without the marker file is never emptied."""
    path = os.path.realpath(path)
    root = os.path.realpath(jade_web.ROOT)
    if os.path.commonpath([path, root]) == root:
        # inside the project, any flow could read other sessions' storage with "file:<path>"
        sys.exit(f'--sessions-dir must be outside the project folder ({root}): flows can read any file inside it')
    marker = os.path.join(path, SESSIONS_MARKER)
    if os.path.isdir(path) and os.listdir(path):
        if not os.path.exists(marker):
            sys.exit(f'--sessions-dir {path} is not empty and was not made by the broker')
        for name in os.listdir(path):
            full = os.path.join(path, name)
            if name != SESSIONS_MARKER and os.path.isdir(full):
                shutil.rmtree(full, ignore_errors=True)
    os.makedirs(path, exist_ok=True)
    open(marker, 'a').close()
    return path


def main():
    default_lib = jade_web.remembered_firmware() or default_firmware(jade_web.FIRMWARE_DIR)
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--host', default='127.0.0.1', help='web bind address (default: %(default)s)')
    p.add_argument('--port', type=int, default=8642, help='web port (default: %(default)s)')
    p.add_argument('--slots', type=int, default=10, help='emulators running at the same time (default: %(default)s)')
    p.add_argument('--idle-timeout', type=int, default=60,
                   help='seconds without activity before an emulator is stopped (default: %(default)s)')
    p.add_argument('--session-ttl', type=int, default=24 * 3600,
                   help='seconds a stopped session (its storage and runs) is kept (default: %(default)s)')
    p.add_argument('--bridge-host', default='127.0.0.1',
                   help='bind address of the slots\' TCP ports (default: %(default)s)')
    p.add_argument('--bridge-port', type=int, default=30121,
                   help='TCP port of slot 1; slot N gets PORT+N-1; -1 = no TCP ports (default: %(default)s)')
    p.add_argument('--instance-port', type=int, default=8700,
                   help='internal web port of slot 1 (loopback); the hub uses PORT+SLOTS (default: %(default)s)')
    p.add_argument('--internal-bridge-port', type=int, default=31121,
                   help='internal TCP port of slot 1\'s emulator (loopback) (default: %(default)s)')
    p.add_argument('--sessions-dir', default=os.path.join(tempfile.gettempdir(), f'jade-church-sessions-{os.getuid()}'),
                   help='where sessions keep their storage and runs; outside the project (default: %(default)s)')
    p.add_argument('--lib', default=default_lib, help='firmware for new sessions (default: %(default)s)')
    p.add_argument('--pinserver-port', type=int, default=8096,
                   help='the shared test pinserver; -1 = none (default: %(default)s)')
    p.add_argument('--pinserver-host', default='127.0.0.1', help='its bind address (default: %(default)s)')
    p.add_argument('--log-level', default='WARNING', choices=list(jade_web.LOG_LEVELS),
                   help='firmware log verbosity (default: %(default)s)')
    p.add_argument('-v', '--verbose', action='store_true', help='verbose logging')
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    if not args.lib or not os.path.isfile(args.lib):
        sys.exit(f'firmware not found: {args.lib}')
    args.lib = os.path.realpath(args.lib)
    if args.slots < 1:
        sys.exit('--slots must be at least 1')
    args.sessions_dir = prepare_sessions_dir(args.sessions_dir)

    broker = Broker(args)
    for slot in broker.slots:
        busy = [port for port in (slot.web_port, slot.bridge_port) if port > 0 and port_in_use(port)]
        if busy:
            slot.usable = False
            logger.warning('slot %d disabled: port %s already in use', slot.index + 1, busy)
    if port_in_use(broker.hub_port):
        sys.exit(f'hub port {broker.hub_port} is already in use')

    pinserver = broker.pinserver = jade_web.start_test_pinserver(args)   # one, shared by every slot
    broker.start_hub()
    fronts = []
    if args.bridge_port >= 0:
        for slot in broker.slots:
            try:
                fronts.append(TcpFront(broker, slot, args.bridge_host))
            except OSError as exc:
                slot.usable = False
                logger.warning('slot %d disabled: TCP port %d: %s', slot.index + 1, slot.tcp_port, exc)
    threading.Thread(target=broker.reaper, daemon=True, name='reaper').start()

    handler = make_handler(broker)
    server = ThreadingHTTPServer((args.host, args.port), handler)
    server.daemon_threads = True
    handler.configure(args.host, server.server_address[1])
    usable = sum(s.usable for s in broker.slots)
    logger.info('Web UI: http://%s:%d/  (%d emulator slots, stopped after %d s idle%s)',
                'localhost' if args.host in ('127.0.0.1', '::1') else args.host, server.server_address[1],
                usable, args.idle_timeout,
                f', TCP {args.bridge_host}:{args.bridge_port}-{args.bridge_port + args.slots - 1}'
                if args.bridge_port >= 0 else '')

    def on_signal(*_):
        threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    try:
        server.serve_forever()
    finally:
        logger.info('Shutting down: stopping every emulator...')
        for front in fronts:
            front.sock.close()
        broker.shutdown()
        if pinserver:
            pinserver.terminate()


if __name__ == '__main__':
    main()
