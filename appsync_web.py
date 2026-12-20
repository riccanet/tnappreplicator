#!/usr/bin/env python3
"""
truenas-appsync web UI. Runs on the SOURCE NAS next to appsync.py, as root, using only the Python
standard library.

  python3 appsync_web.py --set-password          # once: choose the UI password
  python3 appsync_web.py                         # serve on the port in appsync.json ("web" section)

Sync, failover and release runs are started as separate `appsync.py` processes, the same way the cron
job runs them, so the browser and cron share one lock and one run history (the logs/ folder).
"""
import argparse
import base64
import datetime as dt
import fcntl
import getpass
import hashlib
import hmac
import http.server
import json
import os
import re
import secrets
import socketserver
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import appsync as A  # noqa: E402

APPSYNC = os.path.join(HERE, 'appsync.py')
STATIC = os.path.join(HERE, 'web')
WEB_DEFAULTS = {'listen': '0.0.0.0', 'port': 8765, 'tls_cert': None, 'tls_key': None, 'session_hours': 12}
SESSION_COOKIE = 'appsync_session'
CRON_TAG = 'truenas-appsync'
APP_NAME_RE = re.compile(r'^[a-z]([-a-z0-9]*[a-z0-9])?$')
LOG_NAME_RE = re.compile(r'^[0-9]{8}-[0-9]{6}-[0-9]{6}-[a-z]+(-[-a-z0-9,]+)?$')


# --------------------------------------------------------------------------------------------
# Passwords and sessions
# --------------------------------------------------------------------------------------------
def hash_password(pw, salt=None, rounds=310000):
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac('sha256', pw.encode(), salt, rounds)
    return f'pbkdf2_sha256${rounds}${base64.b64encode(salt).decode()}${base64.b64encode(dk).decode()}'


def check_password(pw, stored):
    try:
        _, rounds, salt, dk = stored.split('$')
        calc = hashlib.pbkdf2_hmac('sha256', pw.encode(), base64.b64decode(salt), int(rounds))
        return hmac.compare_digest(calc, base64.b64decode(dk))
    except (ValueError, AttributeError):
        return False


class Sessions:
    def __init__(self, hours):
        self.ttl = hours * 3600
        self.tokens = {}
        self.lock = threading.Lock()
        self.failures = {}  # ip -> [timestamps]

    def create(self):
        tok = secrets.token_urlsafe(32)
        with self.lock:
            self.tokens[tok] = time.time() + self.ttl
        return tok

    def valid(self, tok):
        with self.lock:
            exp = self.tokens.get(tok or '')
            if exp and exp > time.time():
                return True
            self.tokens.pop(tok or '', None)
            return False

    def drop(self, tok):
        with self.lock:
            self.tokens.pop(tok or '', None)

    def throttled(self, ip):
        now = time.time()
        recent = [t for t in self.failures.get(ip, []) if now - t < 300]
        self.failures[ip] = recent
        return len(recent) >= 10

    def failed(self, ip):
        self.failures.setdefault(ip, []).append(time.time())


# --------------------------------------------------------------------------------------------
# The application (everything the API does, independent of HTTP)
# --------------------------------------------------------------------------------------------
class WebApp:
    def __init__(self, config_path, engine_factory=None, launcher=None, midclt=None):
        self.config_path = os.path.abspath(config_path)
        self.engine_factory = engine_factory or (lambda cfg: A.AppSync(cfg))
        self.launcher = launcher or self._launch_process
        self.local = midclt or A.Host('source')
        self.cache = {}
        self.cache_gen = 0
        self.cache_lock = threading.Lock()
        self.procs = {}

    # ---- config ----
    def raw_config(self):
        with open(self.config_path) as f:
            return json.load(f)

    def config(self):
        cfg = self.raw_config()
        cfg['_config_path'] = self.config_path
        return cfg

    def web_config(self):
        return {**WEB_DEFAULTS, **(self.raw_config().get('web') or {})}

    def public_config(self):
        cfg = self.raw_config()
        cfg.pop('web', None)
        return {**{k: v for k, v in A.DEFAULTS.items() if k not in ('lock_file',)}, **cfg}

    def save_config(self, new):
        if not isinstance(new, dict):
            raise A.AppSyncError('config must be a JSON object')
        dest = new.get('destination')
        if not isinstance(dest, dict) or not str(dest.get('host') or '').strip():
            raise A.AppSyncError('destination host is required')
        iface = str(dest.get('interface') or '').strip()
        if iface and not A.IFACE_RE.match(iface):
            raise A.AppSyncError('interface must be an interface name such as enp3s0')
        if iface:
            dest['interface'] = iface
        else:
            dest.pop('interface', None)
        try:
            dest['port'] = int(dest.get('port') or 22)
        except (TypeError, ValueError):
            raise A.AppSyncError('destination port must be a number')
        for k in ('apps', 'exclude', 'skip_data'):
            v = new.get(k, [])
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise A.AppSyncError(f'{k} must be a list of names or patterns')
        for k in ('dataset_map', 'quiesce_per_app', 'value_overrides'):
            if not isinstance(new.get(k, {}), dict):
                raise A.AppSyncError(f'{k} must be an object')
        for k, v in (new.get('quiesce_per_app') or {}).items():
            if v not in ('none', 'stop'):
                raise A.AppSyncError(f'quiesce for {k} must be "none" or "stop"')
        if new.get('quiesce', 'none') not in ('none', 'stop'):
            raise A.AppSyncError('quiesce must be "none" or "stop"')
        try:
            new['keep_snapshots'] = max(1, int(new.get('keep_snapshots', 3)))
        except (TypeError, ValueError):
            raise A.AppSyncError('keep_snapshots must be a number')
        for k in ('raw_send', 'allow_overwrite', 'version_fallback'):
            new[k] = bool(new.get(k, A.DEFAULTS[k]))
        current = self.raw_config()
        if 'web' in current:
            new['web'] = current['web']          # the UI never edits its own password / listener
        for k in list(new):
            if k.startswith('_'):
                new.pop(k)
        self._write_config(new)

    def _write_config(self, new):
        tmp = self.config_path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(new, f, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.config_path)
        self.invalidate()

    def set_app_selection(self, data):
        """Choose which apps replicate. include_new keeps "*" so apps installed later replicate too;
        otherwise the include list becomes exactly the chosen apps."""
        chosen = data.get('apps') if isinstance(data, dict) else None
        if not isinstance(chosen, list) or not all(isinstance(n, str) and APP_NAME_RE.match(n) for n in chosen):
            raise A.AppSyncError('apps must be a list of app names')
        include_new = bool(data.get('include_new'))
        eng = self.engine_factory(self.config())
        names = sorted(a['name'] for a in eng.src.call('app.query'))
        unknown = set(chosen) - set(names)
        if unknown:
            raise A.AppSyncError(f'not on this NAS: {", ".join(sorted(unknown))}')
        chosen = sorted(set(chosen))
        cfg = self.raw_config()
        # keep wildcard excludes (e.g. "test-*") unless they would hide an app that was just chosen
        patterns = [p for p in cfg.get('exclude') or [] if any(c in p for c in '*?[')
                    and not any(A.fnmatch.fnmatch(n, p) for n in chosen)]
        if include_new:
            cfg['apps'] = ['*']
            cfg['exclude'] = [n for n in names if n not in chosen
                              and not any(A.fnmatch.fnmatch(n, p) for p in patterns)] + patterns
        else:
            cfg['apps'] = chosen
            cfg['exclude'] = patterns
        self._write_config(cfg)
        return {'ok': True, 'apps': cfg['apps'], 'exclude': cfg['exclude']}

    # ---- cached reads from both NASes ----
    def invalidate(self):
        with self.cache_lock:
            self.cache.clear()
            self.cache_gen += 1

    def cached(self, key, ttl, fn):
        with self.cache_lock:
            hit = self.cache.get(key)
            if hit and time.time() - hit[0] < ttl:
                return hit[1]
            gen = self.cache_gen
        val = fn()
        with self.cache_lock:
            # A read that began before a settings change (e.g. a new destination name) is not cached.
            if self.cache_gen == gen:
                self.cache[key] = (time.time(), val)
        return val

    def overview(self, refresh=False):
        if refresh:
            self.invalidate()
        return self.cached('overview', 15, self._overview)

    def _overview(self):
        cfg = self.config()
        eng = self.engine_factory(cfg)
        state = eng.load_state()
        out = {'source_error': None, 'dest_error': None, 'apps': [],
               'destination': cfg['destination'].get('host'), 'generated': now_iso(),
               'include_new': '*' in eng.cfg['apps']}
        try:
            src_apps = eng.src.call('app.query')
        except A.AppSyncError as e:
            out['source_error'] = str(e)
            src_apps = []
        try:
            dst_apps = {a['name']: a for a in eng.dst.call('app.query')}
        except A.AppSyncError as e:
            out['dest_error'] = str(e)
            dst_apps = None
        for a in sorted(src_apps, key=lambda x: x['name']):
            n = a['name']
            selected = any(A.fnmatch.fnmatch(n, p) for p in eng.cfg['apps']) and \
                not any(A.fnmatch.fnmatch(n, p) for p in eng.cfg['exclude'])
            st = state.get(n, {})
            d = (dst_apps or {}).get(n)
            out['apps'].append({
                'name': n, 'selected': selected, 'custom_app': bool(a.get('custom_app')),
                'catalog_app': (a.get('metadata') or {}).get('name'),
                'version': a.get('version'), 'human_version': a.get('human_version'),
                'source_state': a.get('state'),
                'dest_state': d.get('state') if d else (None if dst_apps is None else 'NOT INSTALLED'),
                'dest_version': d.get('version') if d else None,
                'last_sync': st.get('last_sync'), 'last_error': st.get('last_error'),
                'failed_over': st.get('failed_over'), 'datasets': st.get('datasets') or [],
            })
        return out

    def plan(self, name):
        if not APP_NAME_RE.match(name or ''):
            raise A.AppSyncError('invalid app name')
        eng = self.engine_factory(self.config())
        p = eng.plan_app(eng.select_apps([name])[0])
        p['values'] = redact(p['values'])
        return p

    def interfaces(self):
        """This NAS's network interfaces and their addresses, for choosing the one that reaches the destination."""
        out = []
        for i in self.local.call('interface.query') or []:
            state = i.get('state') or {}
            addrs = [f"{a['address']}/{a['netmask']}" for a in (state.get('aliases') or i.get('aliases') or [])
                     if a.get('type') in ('INET', 'INET6') and not str(a.get('address', '')).startswith('fe80:')]
            out.append({'name': i['name'], 'description': i.get('description') or '', 'addresses': addrs,
                        'up': state.get('link_state') in (None, 'LINK_STATE_UP')})
        return sorted(out, key=lambda x: x['name'])

    def test_connection(self):
        cfg = self.config()
        eng = self.engine_factory(cfg)
        res = {}
        try:
            res['source_version'] = eng.src.call('system.version')
            res['source_apps_dataset'] = eng.docker_dataset(eng.src)
        except A.AppSyncError as e:
            return {'ok': False, 'error': f'source: {e}'}
        try:
            res['dest_version'] = eng.dst.call('system.version')
            res['dest_apps_dataset'] = eng.docker_dataset(eng.dst)
            res['dest_zfs'] = eng.dst.run(['zfs', 'version']).stdout.strip().splitlines()[0]
        except A.AppSyncError as e:
            return {'ok': False, 'error': f'destination: {e}', **res}
        res['ok'] = True
        res['interface'] = cfg['destination'].get('interface')
        if res['source_version'] != res['dest_version']:
            res['warning'] = 'The two systems run different TrueNAS versions; app versions may differ between catalogs.'
        return res

    # ---- runs ----
    def log_dir(self):
        return A.log_dir_for(self.config())

    def busy(self):
        """True while any appsync run (browser or cron) holds the lock."""
        path = {**A.DEFAULTS, **self.raw_config()}['lock_file']
        try:
            with open(path, 'a') as f:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(f, fcntl.LOCK_UN)
            return False
        except OSError:
            return True

    def start(self, cmd, apps=None, confirm=None):
        if cmd not in ('sync', 'failover', 'release'):
            raise A.AppSyncError('unknown action')
        apps = apps or []
        if not all(isinstance(a, str) and APP_NAME_RE.match(a) for a in apps):
            raise A.AppSyncError('invalid app name')
        if cmd in ('failover', 'release'):
            if len(apps) != 1:
                raise A.AppSyncError(f'{cmd} needs exactly one app')
            if confirm != apps[0]:
                raise A.AppSyncError(f'type the app name ({apps[0]}) to confirm')
        if self.busy():
            raise A.AppSyncError('a run is already in progress; wait for it to finish')
        d = self.log_dir()
        os.makedirs(d, exist_ok=True)
        target = ','.join(apps)
        run_id = dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f') + f'-{cmd}' + (f'-{target}' if target else '')
        logfile = os.path.join(d, run_id + '.log')
        open(logfile, 'a').close()
        self.launcher(cmd, apps, logfile)
        self.invalidate()
        return run_id

    def _launch_process(self, cmd, apps, logfile):
        argv = [sys.executable, APPSYNC, '-c', self.config_path, '--log-file', logfile, cmd] + apps
        p = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        self.procs[logfile] = p
        threading.Thread(target=p.wait, daemon=True).start()  # reap it

    def runs(self, limit=50):
        d = self.log_dir()
        if not os.path.isdir(d):
            return []
        names = sorted((f[:-4] for f in os.listdir(d) if f.endswith('.log') and LOG_NAME_RE.match(f[:-4])),
                       reverse=True)[:limit]
        newest = names[0] if names else None
        return [self.run_info(n, newest) for n in names]

    def run_info(self, run_id, newest=None):
        d = self.log_dir()
        ts, rest = run_id[:22], run_id[23:]
        cmd, _, target = rest.partition('-')
        info = {'id': run_id, 'cmd': cmd, 'target': target or None,
                'started': dt.datetime.strptime(ts, '%Y%m%d-%H%M%S-%f').isoformat(timespec='seconds')}
        try:
            with open(os.path.join(d, run_id + '.result')) as f:
                info.update(json.load(f))
        except (OSError, ValueError):
            if newest is None:
                logs = sorted(f for f in os.listdir(d) if f.endswith('.log'))
                newest = logs[-1][:-4] if logs else None
            info['status'] = 'running' if (run_id == newest and self.busy()) else 'interrupted'
        return info

    def run_log(self, run_id, offset=0):
        if not LOG_NAME_RE.match(run_id or ''):
            raise A.AppSyncError('invalid run id')
        path = os.path.join(self.log_dir(), run_id + '.log')
        if not os.path.exists(path):
            raise A.AppSyncError('no such run')
        with open(path, 'rb') as f:
            f.seek(max(0, offset))
            data = f.read(512 * 1024)
        return {'info': self.run_info(run_id), 'offset': offset + len(data),
                'text': data.decode(errors='replace')}

    # ---- schedule (a TrueNAS Cron Job, managed through the local middleware) ----
    def cron_command(self):
        return f'{sys.executable} {APPSYNC} -c {self.config_path} --quiet sync'

    def find_cronjob(self):
        for job in self.local.call('cronjob.query') or []:
            if CRON_TAG in (job.get('description') or '') or APPSYNC in (job.get('command') or ''):
                return job
        return None

    def schedule(self):
        job = self.find_cronjob()
        if not job:
            return {'exists': False, 'enabled': False, 'command': self.cron_command(),
                    'schedule': {'minute': '*/15', 'hour': '*', 'dom': '*', 'month': '*', 'dow': '*'}}
        return {'exists': True, 'id': job['id'], 'enabled': job.get('enabled', True),
                'command': job.get('command'), 'schedule': job.get('schedule')}

    def save_schedule(self, data):
        sched = data.get('schedule') or {}
        clean = {}
        for k in ('minute', 'hour', 'dom', 'month', 'dow'):
            v = str(sched.get(k, '*')).strip()
            if not re.match(r'^[0-9*/,\-a-z]+$', v, re.I):
                raise A.AppSyncError(f'invalid cron field {k}: {v!r}')
            clean[k] = v
        payload = {'enabled': bool(data.get('enabled', True)), 'schedule': clean,
                   'command': self.cron_command(), 'user': 'root',
                   'description': f'{CRON_TAG}: replicate apps to {self.config()["destination"]["host"]}',
                   'stdout': True, 'stderr': False}   # hide stdout, email stderr (= errors only)
        job = self.find_cronjob()
        if job:
            self.local.call('cronjob.update', job['id'], payload)
        else:
            self.local.call('cronjob.create', payload)
        return self.schedule()


SECRET_KEY_RE = re.compile(r'pass|secret|token|key|api', re.I)


def redact(o):
    if isinstance(o, dict):
        return {k: ('••••••' if SECRET_KEY_RE.search(k) and isinstance(v, str) and v else redact(v))
                for k, v in o.items()}
    if isinstance(o, list):
        return [redact(v) for v in o]
    return o


def now_iso():
    return dt.datetime.now().isoformat(timespec='seconds')


# --------------------------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------------------------
class Handler(http.server.BaseHTTPRequestHandler):
    server_version = 'appsync'
    app: WebApp = None
    sessions: Sessions = None
    secure_cookie = False

    def log_message(self, fmt, *args):
        sys.stderr.write('%s - %s\n' % (self.client_address[0], fmt % args))

    # ---- helpers ----
    def send_json(self, obj, code=200, headers=None):
        body = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.security_headers()
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def security_headers(self):
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy',
                         "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; "
                         "frame-ancestors 'none'")

    def token(self):
        for part in (self.headers.get('Cookie') or '').split(';'):
            k, _, v = part.strip().partition('=')
            if k == SESSION_COOKIE:
                return v
        return None

    def authed(self):
        return self.sessions.valid(self.token())

    def body(self):
        n = int(self.headers.get('Content-Length') or 0)
        if n > 1_000_000:
            raise A.AppSyncError('request too large')
        if n and 'application/json' not in (self.headers.get('Content-Type') or ''):
            raise A.AppSyncError('expected JSON')
        return json.loads(self.rfile.read(n) or b'{}')

    def same_origin(self):
        """Reject cross-site writes (on top of the SameSite=Strict cookie)."""
        origin = self.headers.get('Origin')
        if not origin:
            return True
        return urllib.parse.urlparse(origin).netloc == self.headers.get('Host')

    # ---- routing ----
    def do_GET(self):
        url = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(url.query)
        if url.path in ('/', '/index.html'):
            return self.static('index.html', 'text/html; charset=utf-8')
        if url.path in ('/app.js', '/style.css'):
            return self.static(url.path[1:], 'text/javascript' if url.path.endswith('.js') else 'text/css')
        if url.path == '/api/session':
            return self.send_json({'authenticated': self.authed()})
        if not url.path.startswith('/api/'):
            return self.send_json({'error': 'not found'}, 404)
        if not self.authed():
            return self.send_json({'error': 'not signed in'}, 401)
        try:
            if url.path == '/api/overview':
                return self.send_json(self.app.overview(refresh=q.get('refresh') == ['1']))
            if url.path == '/api/plan':
                return self.send_json(self.app.plan((q.get('app') or [''])[0]))
            if url.path == '/api/config':
                return self.send_json(self.app.public_config())
            if url.path == '/api/runs':
                return self.send_json({'busy': self.app.busy(), 'runs': self.app.runs()})
            if url.path == '/api/log':
                return self.send_json(self.app.run_log((q.get('id') or [''])[0], int((q.get('offset') or ['0'])[0])))
            if url.path == '/api/schedule':
                return self.send_json(self.app.schedule())
            if url.path == '/api/interfaces':
                return self.send_json({'interfaces': self.app.interfaces()})
        except A.AppSyncError as e:
            return self.send_json({'error': str(e)}, 400)
        except Exception as e:                   # never drop the connection: say what went wrong
            return self.send_json({'error': f'internal error: {type(e).__name__}: {e}'}, 500)
        return self.send_json({'error': 'not found'}, 404)

    def do_POST(self):
        url = urllib.parse.urlparse(self.path)
        if not self.same_origin():
            return self.send_json({'error': 'cross-site request refused'}, 403)
        try:
            data = self.body()
        except (ValueError, A.AppSyncError) as e:
            return self.send_json({'error': str(e)}, 400)
        if url.path == '/api/login':
            return self.login(data)
        if url.path == '/api/logout':
            self.sessions.drop(self.token())
            return self.send_json({'ok': True}, headers={'Set-Cookie': self.cookie('', 0)})
        if not self.authed():
            return self.send_json({'error': 'not signed in'}, 401)
        try:
            if url.path == '/api/run':
                rid = self.app.start(data.get('cmd'), data.get('apps') or [], data.get('confirm'))
                return self.send_json({'id': rid})
            if url.path == '/api/config':
                self.app.save_config(data)
                return self.send_json({'ok': True})
            if url.path == '/api/app-selection':
                return self.send_json(self.app.set_app_selection(data))
            if url.path == '/api/test-connection':
                return self.send_json(self.app.test_connection())
            if url.path == '/api/schedule':
                return self.send_json(self.app.save_schedule(data))
        except A.AppSyncError as e:
            return self.send_json({'error': str(e)}, 400)
        except Exception as e:                   # never drop the connection: say what went wrong
            return self.send_json({'error': f'internal error: {type(e).__name__}: {e}'}, 500)
        return self.send_json({'error': 'not found'}, 404)

    def cookie(self, value, max_age):
        c = f'{SESSION_COOKIE}={value}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}'
        return c + ('; Secure' if self.secure_cookie else '')

    def login(self, data):
        ip = self.client_address[0]
        if self.sessions.throttled(ip):
            return self.send_json({'error': 'too many attempts; try again in a few minutes'}, 429)
        stored = self.app.web_config().get('password_hash')
        if not stored:
            return self.send_json({'error': 'no password set: run appsync_web.py --set-password on the NAS'}, 400)
        if not check_password(str(data.get('password') or ''), stored):
            self.sessions.failed(ip)
            time.sleep(1)
            return self.send_json({'error': 'wrong password'}, 401)
        tok = self.sessions.create()
        return self.send_json({'ok': True}, headers={'Set-Cookie': self.cookie(tok, self.sessions.ttl)})

    def static(self, name, ctype):
        try:
            with open(os.path.join(STATIC, name), 'rb') as f:
                body = f.read()
        except OSError:
            return self.send_json({'error': 'not found'}, 404)
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Cache-Control', 'no-cache')
        self.security_headers()
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(app, listen, port, tls_cert=None, tls_key=None, session_hours=12):
    handler = type('BoundHandler', (Handler,), {'app': app, 'sessions': Sessions(session_hours),
                                                'secure_cookie': bool(tls_cert)})
    srv = Server((listen, port), handler)
    if tls_cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(tls_cert, tls_key)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    return srv


def set_password(config_path):
    pw = getpass.getpass('New web UI password: ')
    if len(pw) < 10:
        sys.exit('Use at least 10 characters.')
    if pw != getpass.getpass('Repeat: '):
        sys.exit('Passwords do not match.')
    with open(config_path) as f:
        cfg = json.load(f)
    cfg.setdefault('web', {})['password_hash'] = hash_password(pw)
    tmp = config_path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(cfg, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, config_path)
    print('Password saved.')


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('-c', '--config', default=os.path.join(HERE, 'appsync.json'))
    ap.add_argument('--set-password', action='store_true', help='set the web UI password and exit')
    args = ap.parse_args(argv)
    if args.set_password:
        return set_password(args.config)
    app = WebApp(args.config)
    w = app.web_config()
    if not w.get('password_hash'):
        sys.exit('No web UI password set yet. Run: python3 appsync_web.py --set-password')
    srv = make_server(app, w['listen'], int(w['port']), w.get('tls_cert'), w.get('tls_key'), w['session_hours'])
    scheme = 'https' if w.get('tls_cert') else 'http'
    print(f'appsync web UI on {scheme}://{w["listen"]}:{w["port"]}/', flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    sys.exit(main())
