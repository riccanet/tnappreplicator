"""HTTP-level tests for the web UI, against simulated TrueNAS hosts."""
import http.client
import json
import os
import shutil
import tempfile
import threading
import unittest

import appsync as A
import appsync_web as W
from test_appsync import Engine, FakeNAS, plex_config


class FakeLocal:
    """The local middleware, for the cronjob.* calls the schedule page makes."""

    def __init__(self):
        self.jobs = []

    def call(self, method, *args, job=False):
        if method == 'cronjob.query':
            return self.jobs
        if method == 'cronjob.create':
            self.jobs.append({'id': len(self.jobs) + 1, **args[0]})
            return self.jobs[-1]
        if method == 'interface.query':
            return [{'name': 'enp2s0', 'description': 'LAN', 'aliases': [],
                     'state': {'link_state': 'LINK_STATE_UP', 'aliases': [
                         {'type': 'INET', 'address': '192.168.1.10', 'netmask': 24},
                         {'type': 'INET6', 'address': 'fe80::1', 'netmask': 64}]}},
                    {'name': 'enp3s0', 'description': 'direct 10G to nas2', 'aliases': [],
                     'state': {'link_state': 'LINK_STATE_UP', 'aliases': [
                         {'type': 'INET', 'address': '10.10.10.1', 'netmask': 30}]}}]
        if method == 'cronjob.update':
            j = next(j for j in self.jobs if j['id'] == args[0])
            j.update(args[1])
            return j
        raise AssertionError(method)


def build_fakes():
    src = FakeNAS('source', 'tank/ix-apps')
    dst = FakeNAS('destination', 'backup/ix-apps')
    for d in ('tank/apps', 'tank/apps/plex', 'tank/apps/plex/config', 'tank/media',
              'tank/ix-apps/app_mounts/plex', 'tank/ix-apps/app_mounts/plex/data'):
        mp = '/mnt/.ix-apps' + d[len('tank/ix-apps'):] if d.startswith('tank/ix-apps') else None
        src.add_ds(d, mp)
    src.apps['plex'] = {'name': 'plex', 'state': 'RUNNING', 'custom_app': False, 'version': '1.2.0',
                        'human_version': '1.41.3', 'metadata': {'name': 'plex', 'train': 'stable'},
                        'config': plex_config()}
    return src, dst


class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg_path = os.path.join(self.tmp, 'appsync.json')
        cfg = {'destination': {'host': 'nas2', 'user': 'truenas_admin'}, 'dataset_map': {'tank': 'backup/tank'},
               'lock_file': os.path.join(self.tmp, 'lock'),
               'web': {'password_hash': W.hash_password('correct horse battery', rounds=1000)}}
        with open(self.cfg_path, 'w') as f:
            json.dump(cfg, f)
        self.src, self.dst = build_fakes()
        self.launched = []

        def factory(c):
            e = Engine(c, self.src, self.dst)
            e.sent = []
            return e

        def launcher(cmd, apps, logfile):
            self.launched.append((cmd, apps))
            with open(logfile, 'a') as f:
                f.write(f'ran {cmd} {apps}\n')
            with open(logfile[:-4] + '.result', 'w') as f:
                json.dump({'status': 'ok', 'rc': 0}, f)

        self.local = FakeLocal()
        self.app = W.WebApp(self.cfg_path, engine_factory=factory, launcher=launcher, midclt=self.local)
        self.srv = W.make_server(self.app, '127.0.0.1', 0)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.cookie = None

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.tmp)

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection('127.0.0.1', self.port)
        h = {'Content-Type': 'application/json', **(headers or {})}
        if self.cookie:
            h['Cookie'] = self.cookie
        c.request(method, path, json.dumps(body) if body is not None else None, h)
        r = c.getresponse()
        data = r.read()
        sc = r.getheader('Set-Cookie')
        if sc and sc.startswith(W.SESSION_COOKIE + '='):
            self.cookie = sc.split(';')[0]
        try:
            data = json.loads(data)
        except ValueError:
            pass
        return r.status, data, r

    def login(self):
        status, _, _ = self.req('POST', '/api/login', {'password': 'correct horse battery'})
        self.assertEqual(status, 200)

    def test_requires_login(self):
        self.assertEqual(self.req('GET', '/api/overview')[0], 401)
        self.assertEqual(self.req('POST', '/api/run', {'cmd': 'sync'})[0], 401)
        self.assertEqual(self.req('POST', '/api/login', {'password': 'nope'})[0], 401)
        status, page, resp = self.req('GET', '/')
        self.assertEqual(status, 200)
        self.assertIn("frame-ancestors 'none'", resp.getheader('Content-Security-Policy'))

    def test_session_cookie_flags(self):
        _, _, r = self.req('POST', '/api/login', {'password': 'correct horse battery'})
        sc = r.getheader('Set-Cookie')
        self.assertIn('HttpOnly', sc)
        self.assertIn('SameSite=Strict', sc)

    def test_cross_site_post_refused(self):
        self.login()
        status, data, _ = self.req('POST', '/api/run', {'cmd': 'sync'}, {'Origin': 'https://evil.example'})
        self.assertEqual(status, 403)
        self.assertEqual(self.launched, [])

    def test_overview_and_plan(self):
        self.login()
        status, o, _ = self.req('GET', '/api/overview')
        self.assertEqual(status, 200)
        plex = o['apps'][0]
        self.assertEqual((plex['name'], plex['selected'], plex['dest_state']), ('plex', True, 'NOT INSTALLED'))
        status, p, _ = self.req('GET', '/api/plan?app=plex')
        self.assertEqual(status, 200)
        self.assertIn(['tank/media', 'backup/tank/media'], p['datasets'])
        self.assertEqual(p['values']['plex']['claim_token'], '••••••')  # secrets redacted
        self.assertEqual(self.req('GET', '/api/plan?app=../etc')[0], 400)

    def test_run_sync_and_logs(self):
        self.login()
        status, r, _ = self.req('POST', '/api/run', {'cmd': 'sync', 'apps': ['plex']})
        self.assertEqual(status, 200)
        self.assertEqual(self.launched, [('sync', ['plex'])])
        status, runs, _ = self.req('GET', '/api/runs')
        self.assertEqual(runs['runs'][0]['id'], r['id'])
        self.assertEqual(runs['runs'][0]['status'], 'ok')
        status, log, _ = self.req('GET', '/api/log?id=' + r['id'])
        self.assertIn('ran sync', log['text'])
        self.assertEqual(self.req('GET', '/api/log?id=../../etc/passwd')[0], 400)

    def test_failover_needs_typed_confirmation(self):
        self.login()
        status, data, _ = self.req('POST', '/api/run', {'cmd': 'failover', 'apps': ['plex'], 'confirm': 'pl'})
        self.assertEqual(status, 400)
        self.assertEqual(self.launched, [])
        status, _, _ = self.req('POST', '/api/run', {'cmd': 'failover', 'apps': ['plex'], 'confirm': 'plex'})
        self.assertEqual(status, 200)
        self.assertEqual(self.launched, [('failover', ['plex'])])
        self.assertEqual(self.req('POST', '/api/run', {'cmd': 'rm', 'apps': []})[0], 400)

    def test_refuses_while_busy(self):
        self.login()
        import fcntl
        with open(os.path.join(self.tmp, 'lock'), 'w') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            status, data, _ = self.req('POST', '/api/run', {'cmd': 'sync'})
        self.assertEqual(status, 400)
        self.assertIn('in progress', data['error'])

    def test_config_roundtrip_keeps_password(self):
        self.login()
        _, c, _ = self.req('GET', '/api/config')
        self.assertNotIn('web', c)
        c['exclude'] = ['dockge']
        c['quiesce_per_app'] = {'plex': 'stop'}
        self.assertEqual(self.req('POST', '/api/config', c)[0], 200)
        saved = json.load(open(self.cfg_path))
        self.assertEqual(saved['exclude'], ['dockge'])
        self.assertIn('password_hash', saved['web'])
        self.assertEqual(oct(os.stat(self.cfg_path).st_mode & 0o777), '0o600')
        bad = dict(c, destination={'host': ''})
        self.assertEqual(self.req('POST', '/api/config', bad)[0], 400)
        bad = dict(c, quiesce='sometimes')
        self.assertEqual(self.req('POST', '/api/config', bad)[0], 400)

    def test_choose_apps(self):
        self.login()
        for n in ('immich', 'test-db'):
            self.src.apps[n] = {'name': n, 'state': 'RUNNING', 'custom_app': True, 'version': '1.0.0',
                                'metadata': {}, 'config': {}}
        cfg = json.load(open(self.cfg_path))
        cfg['exclude'] = ['test-*']
        json.dump(cfg, open(self.cfg_path, 'w'))

        # keep "*" so apps installed later replicate too: unticked apps go to exclude
        st, r, _ = self.req('POST', '/api/app-selection', {'apps': ['plex'], 'include_new': True})
        self.assertEqual(st, 200)
        saved = json.load(open(self.cfg_path))
        self.assertEqual(saved['apps'], ['*'])
        self.assertEqual(saved['exclude'], ['immich', 'test-*'])
        self.assertIn('password_hash', saved['web'])
        _, o, _ = self.req('GET', '/api/overview')
        self.assertTrue(o['include_new'])
        self.assertEqual({a['name']: a['selected'] for a in o['apps']},
                         {'immich': False, 'plex': True, 'test-db': False})

        # exact list; ticking an app a wildcard exclude hid drops that pattern
        self.req('POST', '/api/app-selection', {'apps': ['plex', 'test-db'], 'include_new': False})
        saved = json.load(open(self.cfg_path))
        self.assertEqual((saved['apps'], saved['exclude']), (['plex', 'test-db'], []))
        _, o, _ = self.req('GET', '/api/overview')
        self.assertFalse(o['include_new'])
        self.assertEqual([a['name'] for a in o['apps'] if a['selected']], ['plex', 'test-db'])

        self.assertEqual(self.req('POST', '/api/app-selection', {'apps': ['nope']})[0], 400)
        self.assertEqual(self.req('POST', '/api/app-selection', {'apps': ['Bad Name']})[0], 400)
        self.assertEqual(self.req('POST', '/api/app-selection', {'apps': 'plex'})[0], 400)

    def test_interfaces_and_interface_setting(self):
        self.login()
        _, r, _ = self.req('GET', '/api/interfaces')
        self.assertEqual([(i['name'], i['addresses']) for i in r['interfaces']],
                         [('enp2s0', ['192.168.1.10/24']), ('enp3s0', ['10.10.10.1/30'])])
        _, c, _ = self.req('GET', '/api/config')
        c['destination']['interface'] = 'enp3s0'
        self.assertEqual(self.req('POST', '/api/config', c)[0], 200)
        self.assertEqual(json.load(open(self.cfg_path))['destination']['interface'], 'enp3s0')
        _, t, _ = self.req('POST', '/api/test-connection', {})
        self.assertTrue(t['ok'], t)
        self.assertEqual(t['interface'], 'enp3s0')
        c['destination']['interface'] = ''
        self.assertEqual(self.req('POST', '/api/config', c)[0], 200)
        self.assertNotIn('interface', json.load(open(self.cfg_path))['destination'])
        c['destination']['interface'] = 'enp3s0 -o ProxyCommand=x'
        self.assertEqual(self.req('POST', '/api/config', c)[0], 400)

    def test_schedule_creates_then_updates_cronjob(self):
        self.login()
        _, s, _ = self.req('GET', '/api/schedule')
        self.assertFalse(s['exists'])
        sched = {'minute': '*/30', 'hour': '*', 'dom': '*', 'month': '*', 'dow': '*'}
        _, s, _ = self.req('POST', '/api/schedule', {'enabled': True, 'schedule': sched})
        self.assertTrue(s['exists'])
        self.assertEqual(len(self.local.jobs), 1)
        job = self.local.jobs[0]
        self.assertIn('--quiet sync', job['command'])
        self.assertEqual((job['user'], job['stdout'], job['stderr']), ('root', True, False))
        self.req('POST', '/api/schedule', {'enabled': False, 'schedule': sched})
        self.assertEqual(len(self.local.jobs), 1)
        self.assertFalse(self.local.jobs[0]['enabled'])
        bad = dict(sched, minute='* ; rm -rf /')
        self.assertEqual(self.req('POST', '/api/schedule', {'schedule': bad})[0], 400)

    def test_login_throttle(self):
        handler = self.srv.RequestHandlerClass
        for _ in range(10):
            handler.sessions.failed('127.0.0.1')
        self.assertEqual(self.req('POST', '/api/login', {'password': 'correct horse battery'})[0], 429)


class PasswordTest(unittest.TestCase):
    def test_hash_and_check(self):
        h = W.hash_password('s3cret-pass', rounds=1000)
        self.assertTrue(W.check_password('s3cret-pass', h))
        self.assertFalse(W.check_password('wrong', h))
        self.assertFalse(W.check_password('x', 'garbage'))


class CacheAndSshTest(unittest.TestCase):
    def test_read_started_before_settings_change_is_not_cached(self):
        app = W.WebApp.__new__(W.WebApp)
        app.cache, app.cache_gen, app.cache_lock = {}, 0, threading.Lock()
        calls = []

        def slow_read():          # the settings change lands while this read is in flight
            calls.append(1)
            app.invalidate()
            return 'old-destination'
        self.assertEqual(app.cached('overview', 15, slow_read), 'old-destination')
        self.assertEqual(app.cached('overview', 15, lambda: 'new-destination'), 'new-destination')

    def test_ssh_gives_up_connecting_after_a_timeout(self):
        argv = A.Host('destination', {'host': 'nas2.lan', 'user': 'root'})._wrap(['midclt', 'call', 'system.version'])
        self.assertIn('ConnectTimeout=10', argv)


class InterfaceTest(unittest.TestCase):
    def test_ssh_goes_through_the_chosen_interface(self):
        argv = A.Host('destination', {'host': '10.10.10.2', 'user': 'root', 'interface': 'enp3s0'})._wrap(['zfs', 'version'])
        proxy = next(x for x in argv if x.startswith('ProxyCommand='))
        self.assertIn('--connect-via enp3s0 %h %p', proxy)
        self.assertIn(os.path.abspath(A.__file__), proxy)
        plain = A.Host('destination', {'host': 'nas2', 'user': 'root'})._wrap(['zfs', 'version'])
        self.assertFalse(any(x.startswith('ProxyCommand=') for x in plain))

    def test_bad_interface_name_refused(self):
        with self.assertRaises(A.AppSyncError):
            A.Host('destination', {'host': 'nas2', 'interface': 'eth0; rm -rf /'})._wrap(['true'])

    def test_relay_through_loopback(self):
        import socket
        import subprocess
        import sys
        srv = socket.socket()
        srv.bind(('127.0.0.1', 0))
        srv.listen()

        def echo():
            c, _ = srv.accept()
            while True:
                d = c.recv(65536)
                if not d:
                    break
                c.sendall(d)
            c.close()
        threading.Thread(target=echo, daemon=True).start()
        port = str(srv.getsockname()[1])
        cmd = [sys.executable, A.__file__, '--connect-via']
        r = subprocess.run(cmd + ['lo', '127.0.0.1', port], input=b'hello through lo', capture_output=True, timeout=20)
        if r.returncode == 255 and b'Operation not permitted' in r.stderr:
            self.skipTest('binding to an interface needs root')
        self.assertEqual((r.returncode, r.stdout), (0, b'hello through lo'))
        r = subprocess.run(cmd + ['nope0', '127.0.0.1', port], input=b'', capture_output=True, timeout=20)
        self.assertEqual(r.returncode, 255)
        self.assertIn(b'through interface nope0', r.stderr)
        srv.close()


class RunLogTest(unittest.TestCase):
    def test_cli_run_writes_log_and_result(self):
        tmp = tempfile.mkdtemp()
        try:
            cfg = {'destination': {'host': 'x'}, '_config_path': os.path.join(tmp, 'c.json')}
            path = A.open_run_log(cfg, 'sync')
            A.log('hello')
            A.close_run_log(path, 'ok', 0)
            self.assertIn('hello', open(path).read())
            self.assertEqual(json.load(open(path[:-4] + '.result'))['status'], 'ok')
            self.assertRegex(os.path.basename(path)[:-4], W.LOG_NAME_RE)
        finally:
            shutil.rmtree(tmp)


if __name__ == '__main__':
    unittest.main()
