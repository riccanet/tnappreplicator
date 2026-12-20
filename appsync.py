#!/usr/bin/env python3
"""
truenas-appsync: replicate TrueNAS (24.10+ Docker-based) apps, their settings and their data,
from one TrueNAS system to another, and keep the copy in sync.

Runs on the SOURCE NAS as root (e.g. a TrueNAS Cron Job). Uses only the Python standard library,
the local `zfs` and `midclt` commands, and SSH to the destination NAS.

Commands:
  plan      show what would be replicated and where (changes nothing)
  sync      replicate data + app config to the destination; app stays STOPPED there (standby)
  status    show the state of every app on both sides
  failover  stop app on source, do a final sync, start it on the destination
"""
import argparse
import hashlib
import datetime as dt
import fcntl
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.request

SNAP_PREFIX = 'appsync-'
MARKER_PROP = 'org.appsync:failedover'
DEFAULTS = {
    'apps': ['*'],
    'exclude': [],
    'dataset_map': {},
    'skip_data': [],              # datasets kept in sync another way (e.g. Syncthing): settings only, no data
    'quiesce': 'none',            # none | stop   (stop = stop the app on source while snapshotting)
    'keep_snapshots': 3,
    'raw_send': False,            # true to keep encrypted datasets encrypted (raw sends)
    'allow_overwrite': False,     # allow a full receive over an existing dest dataset with no common snapshot
    'version_fallback': True,     # if the exact app version is not in the dest catalog, install latest
    'value_overrides': {},        # {"app": {"dotted.key": value}}
    'healthcheck_url': None,
    'lock_file': '/var/run/appsync.lock',
    'state_file': None,           # defaults to <config dir>/appsync-state.json
    'log_dir': None,              # defaults to <config dir>/logs (run history shown in the web UI)
    'keep_logs': 100,
}
LOG_FH = None
QUIET = False


class AppSyncError(Exception):
    pass


def log(msg, *a):
    line = f'[{dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}] ' + (msg % a if a else msg)
    if not QUIET:
        print(line, flush=True)
    elif any(w in line for w in ('ERROR', 'FAILED', 'WARNING')):
        print(line, file=sys.stderr, flush=True)
    if LOG_FH:
        LOG_FH.write(line + '\n')
        LOG_FH.flush()


def log_dir_for(cfg):
    return cfg.get('log_dir') or os.path.join(os.path.dirname(os.path.abspath(cfg['_config_path'])), 'logs')


def open_run_log(cfg, cmd, target=None, path=None):
    """Start a run log (<ts>-<cmd>.log); its result goes to a .result sidecar when done."""
    global LOG_FH
    d = log_dir_for(cfg)
    os.makedirs(d, exist_ok=True)
    if path is None:
        name = dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f') + f'-{cmd}' + (f'-{target}' if target else '')
        path = os.path.join(d, name + '.log')
    LOG_FH = open(path, 'a')
    logs = sorted(f for f in os.listdir(d) if f.endswith('.log'))
    for old in logs[:-int(cfg.get('keep_logs') or DEFAULTS['keep_logs'])]:
        for ext in ('.log', '.result'):
            try:
                os.remove(os.path.join(d, old[:-4] + ext))
            except OSError:
                pass
    return path


def close_run_log(path, status, rc):
    global LOG_FH
    if LOG_FH:
        LOG_FH.close()
        LOG_FH = None
    with open(path[:-4] + '.result', 'w') as f:
        json.dump({'status': status, 'rc': rc, 'finished': dt.datetime.now().isoformat(timespec='seconds')}, f)


# --------------------------------------------------------------------------------------------
# Command execution (local and remote). Kept small so tests can replace it with a fake.
# --------------------------------------------------------------------------------------------
IFACE_RE = re.compile(r'^[A-Za-z0-9_.:@-]{1,15}$')   # a Linux interface name (at most 15 characters)


def connect_via(iface, host, port):
    """ssh ProxyCommand: reach host:port only through network interface `iface`, then relay stdin/stdout.

    SO_BINDTODEVICE makes the kernel route the connection out of that interface whatever the routing
    table prefers (ssh's own BindInterface only picks the interface's address). Needs root, as appsync
    already runs. Fails fast if the destination can't be reached from that interface."""
    import socket
    import threading
    so_bind = getattr(socket, 'SO_BINDTODEVICE', 25)
    sock, err = None, None
    try:
        addrs = socket.getaddrinfo(host, int(port), type=socket.SOCK_STREAM)
    except OSError as e:
        addrs, err = [], e
    for family, kind, proto, _, addr in addrs:
        s = socket.socket(family, kind, proto)
        try:
            s.setsockopt(socket.SOL_SOCKET, so_bind, iface.encode() + b'\0')
            s.settimeout(8)                  # under ssh's ConnectTimeout=10, so this clearer error wins
            s.connect(addr)
            s.settimeout(None)
            sock = s
            break
        except OSError as e:
            err = e
            s.close()
    if sock is None:
        sys.stderr.write(f'appsync: cannot reach {host} port {port} through interface {iface}: {err}\n')
        return 255
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    chunk = 1 << 20

    def upstream():                          # ssh -> network
        # Plain copies: splice() from ssh's pipe would mark the data "more to come", and the kernel would
        # hold back ssh's small handshake packets.
        try:
            while True:
                data = os.read(0, chunk)
                if not data:
                    break
                sock.sendall(data)
        except OSError:
            pass
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass

    threading.Thread(target=upstream, daemon=True).start()
    try:                                     # network -> ssh
        while True:
            data = sock.recv(chunk)
            if not data:
                break
            view = memoryview(data)
            while view:
                view = view[os.write(1, view):]
    except OSError:
        pass
    return 0


class Host:
    def __init__(self, name, ssh=None):
        self.name = name
        self.ssh = ssh  # None => local

    def _wrap(self, argv):
        if self.ssh is None:
            return argv
        s = self.ssh
        remote = ' '.join(shlex.quote(x) for x in argv)
        if s.get('sudo', s.get('user', 'root') != 'root'):
            remote = 'sudo -n ' + remote
        cmd = ['ssh', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=accept-new',
               '-o', 'ConnectTimeout=10', '-o', 'ServerAliveInterval=30', '-p', str(s.get('port', 22))]
        if s.get('ssh_key'):
            cmd += ['-i', s['ssh_key']]
        if s.get('interface'):
            if not IFACE_RE.match(s['interface']):
                raise AppSyncError(f"destination interface {s['interface']!r} is not a valid interface name")
            proxy = [sys.executable or 'python3', os.path.abspath(__file__), '--connect-via', s['interface']]
            cmd += ['-o', 'ProxyCommand=' + ' '.join(shlex.quote(x) for x in proxy) + ' %h %p']
        if s.get('cipher'):
            cmd += ['-c', s['cipher']]
        return cmd + [f"{s.get('user', 'root')}@{s['host']}", remote]

    def run(self, argv, check=True, input=None):
        p = subprocess.run(self._wrap(argv), input=input, capture_output=True, text=True)
        if check and p.returncode != 0:
            raise AppSyncError(f'{self.name}: `{" ".join(argv)}` failed ({p.returncode}): '
                               f'{(p.stderr or p.stdout).strip()[-2000:]}')
        return p

    def popen_argv(self, argv):
        return self._wrap(argv)

    # ---- middleware ----
    def call(self, method, *args, job=False):
        argv = ['midclt', 'call'] + (['-j'] if job else []) + [method] + [json.dumps(a) for a in args]
        out = self.run(argv).stdout
        return parse_midclt_output(out)


def parse_midclt_output(out):
    out = out.strip()
    if not out:
        return None
    try:
        return json.loads(out)
    except ValueError:
        pass
    # `midclt call -j` may print progress lines before the result: take the last JSON line.
    for line in reversed(out.splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return out


# --------------------------------------------------------------------------------------------
# ZFS helpers
# --------------------------------------------------------------------------------------------
def zfs_datasets(host):
    """{name: mountpoint} for every filesystem."""
    out = host.run(['zfs', 'list', '-H', '-p', '-t', 'filesystem', '-o', 'name,mountpoint']).stdout
    res = {}
    for line in out.splitlines():
        name, mp = line.split('\t')
        res[name] = mp
    return res


def zfs_exists(host, ds):
    return host.run(['zfs', 'list', '-H', '-o', 'name', ds], check=False).returncode == 0


def zfs_snapshots(host, ds):
    """Snapshot names (without dataset part) of `ds`, oldest first, with guids."""
    p = host.run(['zfs', 'list', '-H', '-p', '-t', 'snapshot', '-d', '1', '-s', 'createtxg',
                  '-o', 'name,guid', ds], check=False)
    if p.returncode != 0:
        return []
    snaps = []
    for line in p.stdout.splitlines():
        name, guid = line.split('\t')
        snaps.append((name.split('@', 1)[1], guid))
    return snaps


def zfs_get(host, ds, prop):
    p = host.run(['zfs', 'get', '-H', '-o', 'value', prop, ds], check=False)
    return p.stdout.strip() if p.returncode == 0 else None


def dataset_for_path(path, datasets):
    """Longest mountpoint prefix match -> dataset name."""
    path = os.path.normpath(path)
    best = None
    for name, mp in datasets.items():
        if mp in ('none', 'legacy', '-') or not mp.startswith('/'):
            continue
        if path == mp or path.startswith(mp.rstrip('/') + '/'):
            if best is None or len(mp) > len(datasets[best]):
                best = name
    return best


def map_dataset(src_ds, dataset_map):
    """Apply longest-prefix dataset mapping (e.g. {"tank": "backup/tank"})."""
    best = None
    for k in dataset_map:
        if src_ds == k or src_ds.startswith(k + '/'):
            if best is None or len(k) > len(best):
                best = k
    if best is None:
        return src_ds
    return dataset_map[best] + src_ds[len(best):]


def matches_dataset(ds, patterns):
    """True if ds, or a dataset above it, matches one of the patterns (fnmatch)."""
    parts = ds.split('/')
    names = ['/'.join(parts[:i]) for i in range(1, len(parts) + 1)]
    return any(fnmatch.fnmatch(n, p.rstrip('/')) for p in patterns for n in names)


def collapse_nested(datasets):
    """Drop datasets that are children of another dataset in the list (they ride the recursive send)."""
    out = []
    for d in sorted(set(datasets)):
        if not any(d.startswith(o + '/') for o in out):
            out.append(d)
    return out


# --------------------------------------------------------------------------------------------
# App config inspection
# --------------------------------------------------------------------------------------------
def strip_context(values):
    return {k: v for k, v in (values or {}).items() if not k.startswith('ix_')}


def find_host_paths(values, custom_app):
    """Every host path the app mounts."""
    paths = []

    def walk(o):
        if isinstance(o, dict):
            if o.get('type') == 'host_path' and isinstance(o.get('host_path_config'), dict):
                hp = o['host_path_config']
                p = (hp.get('acl') or {}).get('path') if hp.get('acl_enable') else hp.get('path')
                p = p or hp.get('path')
                if p:
                    paths.append(p)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    if custom_app:
        for svc in (values.get('services') or {}).values():
            for vol in (svc or {}).get('volumes') or []:
                if isinstance(vol, str):
                    src = vol.split(':', 1)[0]
                elif isinstance(vol, dict) and vol.get('type', 'bind') == 'bind':
                    src = vol.get('source')
                else:
                    src = None
                if src and src.startswith('/mnt/'):
                    paths.append(src)
    else:
        walk(values)
    return sorted({os.path.normpath(p) for p in paths if p.startswith('/mnt/') and not p.startswith('/mnt/.ix-apps')})


def rewrite_paths(obj, path_map):
    """Replace path prefixes (longest first) in every string value."""
    keys = sorted(path_map, key=len, reverse=True)

    def fix(s):
        for k in keys:
            if s == k or s.startswith(k + '/') or s.startswith(k + ':'):
                return path_map[k] + s[len(k):]
        return s

    def walk(o):
        if isinstance(o, dict):
            return {k: walk(v) for k, v in o.items()}
        if isinstance(o, list):
            return [walk(v) for v in o]
        if isinstance(o, str):
            return fix(o)
        return o

    return walk(obj)


def set_dotted(obj, dotted, value):
    parts = dotted.split('.')
    cur = obj
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        key = int(part) if isinstance(cur, list) else part
        if last:
            cur[key] = value
        else:
            if isinstance(cur, dict) and key not in cur:
                cur[key] = {}
            cur = cur[key]


def find_warnings(values):
    warns = []

    def walk(o, path):
        if isinstance(o, dict):
            for k, v in o.items():
                p = f'{path}.{k}' if path else k
                if k in ('certificate_id', 'cert_id') and v not in (None, '', 0):
                    warns.append(f'{p} references certificate id {v}; ids differ between systems')
                if k in ('host_ips', 'bind_ip') and v:
                    warns.append(f'{p} binds to specific IPs {v}')
                if k == 'gpus' and isinstance(v, dict) and (v.get('use_all_gpus') or v.get('nvidia_gpu_selection')):
                    warns.append(f'{p} uses GPUs; the destination must have matching GPUs')
                walk(v, p)
        elif isinstance(o, list):
            for i, v in enumerate(o):
                walk(v, f'{path}.{i}')

    walk(values, '')
    return warns


# --------------------------------------------------------------------------------------------
# The engine
# --------------------------------------------------------------------------------------------
class AppSync:
    def __init__(self, cfg, src=None, dst=None):
        self.cfg = {**DEFAULTS, **cfg}
        self.src = src or Host('source')
        self.dst = dst or Host('destination', self.cfg['destination'])
        self.state_path = self.cfg['state_file'] or os.path.join(
            os.path.dirname(os.path.abspath(self.cfg.get('_config_path', 'x'))), 'appsync-state.json')
        self._src_ds = self._dst_ds = None
        self._docker = {}

    # ---- state ----
    def load_state(self):
        try:
            with open(self.state_path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def save_state(self, state):
        tmp = self.state_path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(state, f, indent=2, sort_keys=True)
        os.replace(tmp, self.state_path)

    # ---- discovery ----
    def docker_dataset(self, host):
        if host.name not in self._docker:
            ds = (host.call('docker.config') or {}).get('dataset')
            if not ds:
                raise AppSyncError(f'{host.name}: Apps are not configured (no apps pool selected)')
            self._docker[host.name] = ds
        return self._docker[host.name]

    def src_datasets(self):
        if self._src_ds is None:
            self._src_ds = zfs_datasets(self.src)
        return self._src_ds

    def select_apps(self, only=None):
        apps = self.src.call('app.query', [], {'extra': {'retrieve_config': True}})
        sel = []
        for a in apps:
            n = a['name']
            if only and n not in only:
                continue
            if not only and not any(fnmatch.fnmatch(n, p) for p in self.cfg['apps']):
                continue
            if any(fnmatch.fnmatch(n, p) for p in self.cfg['exclude']):
                continue
            if a.get('state') == 'ERROR':
                log('WARNING: skipping %s: app is in ERROR state on source', n)
                continue
            sel.append(a)
        if only:
            missing = set(only) - {a['name'] for a in sel}
            if missing:
                raise AppSyncError(f'apps not found on source: {", ".join(sorted(missing))}')
        return sel

    def plan_app(self, app):
        """Work out datasets, destination names, rewritten values for one app."""
        name = app['name']
        custom = bool(app.get('custom_app'))
        values = strip_context(app.get('config') or self.src.call('app.config', name))
        datasets = self.src_datasets()
        items = []          # (src_ds, dst_ds)
        external = []       # (src_ds, dst_ds) whose data is kept in sync some other way
        path_map = {}
        problems = []

        for p in find_host_paths(values, custom):
            ds = dataset_for_path(p, datasets)
            if not ds:
                problems.append(f'host path {p} is not on a ZFS dataset')
                continue
            if '/' not in ds:
                problems.append(f'host path {p} lives directly on pool root {ds}; '
                                f'put it in its own dataset to replicate it')
                continue
            dst_ds = map_dataset(ds, self.cfg['dataset_map'])
            if matches_dataset(ds, self.cfg['skip_data']):
                if (ds, dst_ds) not in external:
                    external.append((ds, dst_ds))
            else:
                items.append((ds, dst_ds))
            path_map[datasets[ds]] = '/mnt/' + dst_ds

        # ix-volumes (app_mounts/<app>) live in the hidden ix-apps dataset.
        src_vol = f'{self.docker_dataset(self.src)}/app_mounts/{name}'
        if src_vol in datasets:
            items.append((src_vol, f'{self.docker_dataset(self.dst)}/app_mounts/{name}'))

        # collapse nested datasets so each tree is sent once, recursively
        top = collapse_nested([s for s, _ in items])
        items = [(s, d) for s, d in dict(items).items() if s in top]

        new_values = rewrite_paths(values, path_map)
        for k, v in (self.cfg['value_overrides'].get(name) or {}).items():
            set_dotted(new_values, k, v)

        return {
            'name': name, 'custom_app': custom, 'version': app.get('version'),
            'catalog_app': (app.get('metadata') or {}).get('name'),
            'train': (app.get('metadata') or {}).get('train', 'stable'),
            'state': app.get('state'), 'datasets': items, 'external': external, 'path_map': path_map,
            'values': new_values, 'problems': problems, 'warnings': find_warnings(new_values),
        }

    def dst_app(self, name):
        r = self.dst.call('app.query', [['name', '=', name]], {'extra': {'retrieve_config': False}})
        return r[0] if r else None

    # ---- data replication ----
    def snapshot(self, datasets, snapname):
        self.src.run(['zfs', 'snapshot', '-r'] + [f'{d}@{snapname}' for d in datasets])

    def replicate(self, src_ds, dst_ds, snapname):
        """Send src_ds@snapname (recursive) to dst_ds, incrementally when possible."""
        token = zfs_get(self.dst, dst_ds, 'receive_resume_token') if zfs_exists(self.dst, dst_ds) else None
        if token and token != '-':
            log('  resuming interrupted transfer into %s', dst_ds)
            self._pipe(['zfs', 'send', '-t', token], dst_ds, resume=True)

        dst_exists = zfs_exists(self.dst, dst_ds)
        if dst_exists and zfs_get(self.dst, dst_ds, MARKER_PROP) not in (None, '-', ''):
            raise AppSyncError(f'{dst_ds} was failed over to the destination ({MARKER_PROP} is set); '
                               f'refusing to overwrite it. See README "Failing back".')

        src_snaps = zfs_snapshots(self.src, src_ds)
        dst_guids = {g for _, g in zfs_snapshots(self.dst, dst_ds)} if dst_exists else set()
        base = None
        for s, g in reversed(src_snaps):
            if s != snapname and g in dst_guids:
                base = s
                break

        send = ['zfs', 'send', '-R']
        send += ['-w'] if self.cfg['raw_send'] else ['-L', '-c']
        if base:
            send += ['-I', f'{src_ds}@{base}']
            log('  %s -> %s (incremental from @%s)', src_ds, dst_ds, base)
        else:
            if dst_exists and not self.cfg['allow_overwrite']:
                raise AppSyncError(
                    f'{dst_ds} already exists on the destination and has no snapshot in common with '
                    f'{src_ds}. Set "allow_overwrite": true to replace it with the source copy.')
            parent = dst_ds.rsplit('/', 1)[0]
            if '/' in dst_ds and not zfs_exists(self.dst, parent):
                self.dst.run(['zfs', 'create', '-p', parent])
            log('  %s -> %s (full)', src_ds, dst_ds)
        send.append(f'{src_ds}@{snapname}')
        self._pipe(send, dst_ds)

    def _pipe(self, send_argv, dst_ds, resume=False):
        recv = ['zfs', 'recv', '-s', '-F', '-u', '-x', 'mountpoint', '-x', 'sharenfs', '-x', 'sharesmb']
        if resume:
            recv = ['zfs', 'recv', '-s', '-u']
        recv.append(dst_ds)
        sender = subprocess.Popen(self.src.popen_argv(send_argv), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        receiver = subprocess.Popen(self.dst.popen_argv(recv), stdin=sender.stdout,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        sender.stdout.close()
        r_out, r_err = receiver.communicate()
        s_err = sender.stderr.read()
        sender.wait()
        if sender.returncode or receiver.returncode:
            raise AppSyncError(f'replication into {dst_ds} failed: send rc={sender.returncode} '
                               f'{s_err.decode(errors="replace").strip()[-1000:]} | recv rc={receiver.returncode} '
                               f'{r_err.decode(errors="replace").strip()[-1000:]}')
        # mount what was received (recv -u leaves it unmounted)
        names = self.dst.run(['zfs', 'list', '-H', '-r', '-t', 'filesystem', '-o', 'name,mounted', dst_ds],
                             check=False).stdout
        for line in names.splitlines():
            n, mounted = line.split('\t')
            if mounted != 'yes':
                self.dst.run(['zfs', 'mount', n], check=False)

    def prune(self, datasets, keep):
        for ds in datasets:
            ours = [s for s, _ in zfs_snapshots(self.src, ds) if s.startswith(SNAP_PREFIX)]
            for s in ours[:-keep] if keep > 0 else []:
                self.src.run(['zfs', 'destroy', '-r', f'{ds}@{s}'], check=False)

    # ---- app operations ----
    def app_job(self, host, method, *args):
        return host.call(method, *args, job=True)

    def ensure_stopped(self, host, name, state=None):
        if state is None:
            a = host.call('app.query', [['name', '=', name]])
            state = a[0]['state'] if a else None
        if state and state not in ('STOPPED', 'CRASHED'):
            log('  stopping %s on %s', name, host.name)
            self.app_job(host, 'app.stop', name)

    def sync_config(self, plan, dst_app, st):
        name = plan['name']
        if dst_app is None:
            payload = {'app_name': name}
            if plan['custom_app']:
                payload.update(custom_app=True, custom_compose_config=plan['values'])
            else:
                payload.update(catalog_app=plan['catalog_app'], train=plan['train'],
                               version=plan['version'], values=plan['values'])
            log('  installing %s on destination (version %s)', name, plan['version'] or 'custom')
            try:
                self.app_job(self.dst, 'app.create', payload)
            except AppSyncError as e:
                if (not plan['custom_app'] and self.cfg['version_fallback']
                        and 'not found' in str(e).lower() and plan['version']):
                    log('  version %s not in destination catalog, installing latest', plan['version'])
                    payload['version'] = 'latest'
                    self.app_job(self.dst, 'app.create', payload)
                else:
                    raise
            self.ensure_stopped(self.dst, name)
            return 'created'

        changed = []
        if not plan['custom_app'] and plan['version'] and dst_app.get('version') != plan['version'] \
                and version_tuple(plan['version']) > version_tuple(dst_app.get('version') or '0'):
            log('  upgrading %s on destination %s -> %s', name, dst_app.get('version'), plan['version'])
            self.app_job(self.dst, 'app.start', name)
            self.app_job(self.dst, 'app.upgrade', name, {'app_version': plan['version']})
            self.ensure_stopped(self.dst, name)
            changed.append('upgraded')

        if st.get('config_hash') != config_hash(plan['values']):
            log('  updating %s configuration on destination', name)
            upd = {'custom_compose_config': plan['values']} if plan['custom_app'] else {'values': plan['values']}
            self.app_job(self.dst, 'app.update', name, upd)
            self.ensure_stopped(self.dst, name)
            changed.append('updated')
        return ','.join(changed) or 'unchanged'

    # ---- top level ----
    def sync_app(self, app, state):
        plan = self.plan_app(app)
        name = plan['name']
        log('== %s ==', name)
        if plan['problems']:
            raise AppSyncError('; '.join(plan['problems']))
        for w in plan['warnings']:
            log('  NOTE: %s', w)

        dst_app = self.dst_app(name)
        st = state.setdefault(name, {})
        if st.get('failed_over'):
            log('  skipped: app was failed over to the destination on %s', st['failed_over'])
            return
        if dst_app and dst_app['state'] not in ('STOPPED', 'CRASHED'):
            raise AppSyncError(f'{name} is {dst_app["state"]} on the destination. The standby copy must be '
                               f'stopped; stop it there (or run failover) before syncing.')

        for s, d in plan['external']:
            if not zfs_exists(self.dst, d):
                raise AppSyncError(f'{d} does not exist on the destination. Its data is not copied '
                                   f'(skip_data), so it must already be there, kept in sync another way.')
            log('  %s: data not copied (kept in sync another way); settings point at %s', s, d)

        snapname = SNAP_PREFIX + dt.datetime.now().strftime('%Y%m%d-%H%M%S-%f')
        src_dsets = [s for s, _ in plan['datasets']]
        quiesce = (self.cfg.get('quiesce_per_app') or {}).get(name, self.cfg['quiesce'])
        was_running = plan['state'] == 'RUNNING'
        if src_dsets:
            if quiesce == 'stop' and was_running:
                log('  stopping %s on source for a consistent snapshot', name)
                self.app_job(self.src, 'app.stop', name)
            try:
                self.snapshot(src_dsets, snapname)
            finally:
                if quiesce == 'stop' and was_running:
                    self.app_job(self.src, 'app.start', name)
            for s, d in plan['datasets']:
                self.replicate(s, d, snapname)
            self.prune(src_dsets, self.cfg['keep_snapshots'])
        else:
            log('  no datasets to replicate (config only)')

        result = self.sync_config(plan, dst_app, st)
        st.update(last_sync=dt.datetime.now().isoformat(timespec='seconds'), last_snapshot=snapname,
                  version=plan['version'], datasets=plan['datasets'], config=result,
                  config_hash=config_hash(plan['values']))
        log('  done (config %s)', result)

    def run_sync(self, only=None):
        state = self.load_state()
        failures = []
        for app in self.select_apps(only):
            try:
                self.sync_app(app, state)
            except AppSyncError as e:
                log('  ERROR: %s', e)
                failures.append((app['name'], str(e)))
                state.setdefault(app['name'], {})['last_error'] = str(e)
            else:
                state[app['name']].pop('last_error', None)
            self.save_state(state)
        return failures

    def failover(self, name):
        state = self.load_state()
        app = self.select_apps([name])[0]
        plan = self.plan_app(app)
        try:
            self.ensure_stopped(self.src, name, app['state'])
            app['state'] = 'STOPPED'
        except AppSyncError as e:
            log('WARNING: could not stop %s on source (%s); continuing with last replicated data', name, e)
        else:
            self.sync_app(app, state)
        stamp = dt.datetime.now().isoformat(timespec='seconds')
        for _, d in plan['datasets']:
            self.dst.run(['zfs', 'set', f'{MARKER_PROP}={stamp}', d], check=False)
        log('starting %s on destination', name)
        self.app_job(self.dst, 'app.start', name)
        state.setdefault(name, {})['failed_over'] = stamp
        self.save_state(state)
        log('%s is now running on the destination. Source copy is stopped.', name)

    def release(self, name):
        """Undo the failover guard for `name` so syncing source -> destination can resume.
        The next sync overwrites the destination copy with the source copy."""
        state = self.load_state()
        st = state.get(name, {})
        dsets = [d for _, d in st.get('datasets', [])]
        if not dsets:
            dsets = [d for _, d in self.plan_app(self.select_apps([name])[0])['datasets']]
        for d in dsets:
            if zfs_exists(self.dst, d):
                self.dst.run(['zfs', 'inherit', MARKER_PROP, d], check=False)
        st.pop('failed_over', None)
        state[name] = st
        self.save_state(state)
        log('%s: failover guard cleared; the next sync replaces the destination copy with the source copy', name)

    def print_plan(self, only=None):
        for app in self.select_apps(only):
            p = self.plan_app(app)
            kind = 'custom' if p['custom_app'] else f"{p['catalog_app']} ({p['train']}) v{p['version']}"
            print(f"\n{p['name']}: {kind}, source state {p['state']}")
            for s, d in p['datasets']:
                print(f'    data  {s}  ->  {d}')
            for s, d in p['external']:
                print(f'    skip  {s}  ->  {d}  (data not copied)')
            for s, d in p['path_map'].items():
                print(f'    path  {s}  ->  {d}')
            for x in p['problems']:
                print(f'    PROBLEM  {x}')
            for x in p['warnings']:
                print(f'    note     {x}')

    def print_status(self):
        state = self.load_state()
        dst = {a['name']: a for a in self.dst.call('app.query')}
        print(f'{"APP":24} {"SOURCE":10} {"DEST":10} {"LAST SYNC":20} NOTE')
        for a in self.select_apps():
            st = state.get(a['name'], {})
            d = dst.get(a['name'], {})
            note = ('FAILED OVER ' + st['failed_over']) if st.get('failed_over') else st.get('last_error', '')
            print(f'{a["name"]:24} {a["state"]:10} {d.get("state", "-"):10} {st.get("last_sync", "never"):20} {note}')


def config_hash(o):
    return hashlib.sha256(json.dumps(o, sort_keys=True, default=str).encode()).hexdigest()


def version_tuple(v):
    out = []
    for part in str(v).replace('-', '.').split('.'):
        out.append(int(part) if part.isdigit() else 0)
    return tuple(out)


def ping(url, suffix=''):
    if not url:
        return
    try:
        urllib.request.urlopen(url.rstrip('/') + suffix, timeout=10).read()
    except Exception as e:  # noqa: BLE001 - monitoring must never break the sync
        log('WARNING: healthcheck ping failed: %s', e)


def load_config(path):
    with open(path) as f:
        cfg = json.load(f)
    if 'destination' not in cfg or 'host' not in cfg['destination']:
        raise AppSyncError('config needs "destination": {"host": ...}')
    cfg['_config_path'] = path
    return cfg


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('-c', '--config', default=os.path.join(os.path.dirname(os.path.abspath(__file__)), 'appsync.json'))
    sub = ap.add_subparsers(dest='cmd', required=True)
    for c in ('plan', 'sync'):
        sp = sub.add_parser(c)
        sp.add_argument('apps', nargs='*', help='limit to these apps (default: per config)')
    sub.add_parser('status')
    fo = sub.add_parser('failover')
    fo.add_argument('app')
    rl = sub.add_parser('release', help='clear the failover guard so syncing can resume')
    rl.add_argument('app')
    ap.add_argument('--log-file', help=argparse.SUPPRESS)
    ap.add_argument('-q', '--quiet', action='store_true',
                    help='print only warnings and errors (to stderr), for cron jobs that email on output')
    args = ap.parse_args(argv)
    global QUIET
    QUIET = args.quiet

    try:
        cfg = load_config(args.config)
        eng = AppSync(cfg)
        if args.cmd == 'plan':
            eng.print_plan(args.apps or None)
            return 0
        if args.cmd == 'status':
            eng.print_status()
            return 0
    except AppSyncError as e:
        log('ERROR: %s', e)
        return 1

    target = getattr(args, 'app', None) or (','.join(args.apps) if getattr(args, 'apps', None) else None)
    logpath = open_run_log(eng.cfg, args.cmd, target, args.log_file)
    status, rc = 'ok', 0
    try:
        lock = open(eng.cfg['lock_file'], 'w')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log('another appsync run is in progress; exiting')
            status = 'skipped'
            return 0
        log('appsync %s %s', args.cmd, target or '(all configured apps)')
        if args.cmd == 'failover':
            eng.failover(args.app)
            return 0
        if args.cmd == 'release':
            eng.release(args.app)
            return 0
        ping(cfg.get('healthcheck_url'), '/start')
        t0 = time.time()
        failures = eng.run_sync(args.apps or None)
        log('finished in %ds, %d failure(s)', time.time() - t0, len(failures))
        if failures:
            for n, e in failures:
                log('FAILED %s: %s', n, e)
            ping(cfg.get('healthcheck_url'), '/fail')
            status, rc = 'failed', 2
            return 2
        ping(cfg.get('healthcheck_url'))
        return 0
    except AppSyncError as e:
        log('ERROR: %s', e)
        status, rc = 'error', 1
        return 1
    except Exception as e:  # noqa: BLE001 - always record the outcome
        log('ERROR: unexpected %s: %s', type(e).__name__, e)
        status, rc = 'error', 1
        raise
    finally:
        close_run_log(logpath, status, rc)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--connect-via'] and len(sys.argv) == 5:   # used by ssh as its ProxyCommand
        sys.exit(connect_via(*sys.argv[2:]))
    sys.exit(main())
