"""Tests for appsync against simulated TrueNAS hosts (fake zfs + middleware)."""
import json
import os
import tempfile
import unittest
from types import SimpleNamespace

import appsync as A


class FakeNAS(A.Host):
    """In-memory TrueNAS: datasets with snapshots (guids), apps, and the few middleware calls appsync uses."""
    _guid = [1000]

    def __init__(self, name, docker_ds):
        super().__init__(name)
        self.ds = {}      # name -> {'mp': str, 'snaps': [(snap, guid)], 'props': {}}
        self.apps = {}    # name -> app dict
        self.docker_ds = docker_ds
        self.calls = []
        self.add_ds(docker_ds, '/mnt/.ix-apps')
        self.add_ds(docker_ds + '/app_mounts', '/mnt/.ix-apps/app_mounts')

    def add_ds(self, name, mp=None):
        self.ds[name] = {'mp': mp or '/mnt/' + name, 'snaps': [], 'props': {}}

    def new_guid(self):
        self._guid[0] += 1
        return str(self._guid[0])

    def run(self, argv, check=True, input=None):
        self.calls.append(argv)
        rc, out = 0, ''
        a = argv
        if a == ['zfs', 'version']:
            return A.subprocess.CompletedProcess(a, 0, 'zfs-2.3.4-1\nzfs-kmod-2.3.4-1\n', '')
        if a[:2] == ['zfs', 'list']:
            if '-t' in a and a[a.index('-t') + 1] == 'snapshot':
                d = self.ds.get(a[-1])
                if d is None:
                    rc = 1
                else:
                    out = ''.join(f'{a[-1]}@{s}\t{g}\n' for s, g in d['snaps'])
            elif a[-1] in ('name,mountpoint',):
                out = ''.join(f'{n}\t{d["mp"]}\n' for n, d in self.ds.items())
            elif '-r' in a:
                root = a[-1]
                out = ''.join(f'{n}\tyes\n' for n in self.ds if n == root or n.startswith(root + '/'))
            else:
                rc = 0 if a[-1] in self.ds else 1
        elif a[:2] == ['zfs', 'get']:
            d = self.ds.get(a[-1])
            if d is None:
                rc = 1
            else:
                out = d['props'].get(a[-2], '-') + '\n'
        elif a[:2] == ['zfs', 'snapshot']:
            for spec in a[3:]:
                ds, snap = spec.split('@')
                for n, d in self.ds.items():
                    if n == ds or n.startswith(ds + '/'):
                        d['snaps'].append((snap, self.new_guid()))
        elif a[:2] == ['zfs', 'destroy']:
            ds, snap = a[-1].split('@')
            for n, d in self.ds.items():
                if n == ds or n.startswith(ds + '/'):
                    d['snaps'] = [x for x in d['snaps'] if x[0] != snap]
        elif a[:2] == ['zfs', 'create']:
            self.add_ds(a[-1])
        elif a[:2] == ['zfs', 'set']:
            k, v = a[2].split('=', 1)
            self.ds[a[3]]['props'][k] = v
        elif a[:2] == ['zfs', 'mount']:
            pass
        else:
            raise AssertionError(f'unexpected command {a}')
        if check and rc:
            raise A.AppSyncError(f'{a} failed')
        return SimpleNamespace(returncode=rc, stdout=out, stderr='')

    def call(self, method, *args, job=False):
        self.calls.append((method, args))
        if method == 'system.version':
            return 'TrueNAS-SCALE-25.10.0'
        if method == 'docker.config':
            return {'dataset': self.docker_ds}
        if method == 'app.query':
            filt = args[0] if args else []
            apps = list(self.apps.values())
            if filt:
                apps = [x for x in apps if x['name'] == filt[0][2]]
            return json.loads(json.dumps(apps))
        if method == 'app.config':
            return self.apps[args[0]]['config']
        if method == 'app.create':
            p = args[0]
            if p.get('version') == '9.9.9':
                raise A.AppSyncError('Version 9.9.9 not found in app')
            self.apps[p['app_name']] = {
                'name': p['app_name'], 'state': 'RUNNING', 'custom_app': p.get('custom_app', False),
                'version': '1.0.0' if p.get('version') == 'latest' else p.get('version'),
                'metadata': {'name': p.get('catalog_app'), 'train': p.get('train')},
                'config': p.get('values') or p.get('custom_compose_config')}
            return {}
        if method == 'app.update':
            v = args[1]
            self.apps[args[0]]['config'] = v.get('values') or v.get('custom_compose_config')
            return {}
        if method == 'app.stop':
            self.apps[args[0]]['state'] = 'STOPPED'
            return None
        if method == 'app.start':
            self.apps[args[0]]['state'] = 'RUNNING'
            return None
        if method == 'app.upgrade':
            self.apps[args[0]]['version'] = args[1]['app_version']
            return {}
        raise AssertionError(method)


def plex_config(path='/mnt/tank/apps/plex'):
    return {
        'plex': {'claim_token': 'x'},
        'storage': {
            'config': {'type': 'host_path', 'host_path_config': {'path': path + '/config', 'acl_enable': False}},
            'data': {'type': 'ix_volume', 'ix_volume_config': {'dataset_name': 'data'}},
            'media': {'type': 'host_path', 'host_path_config': {
                'acl_enable': True, 'acl': {'path': '/mnt/tank/media'}}},
        },
        'ix_context': {'operation': 'INSTALL'},
        'ix_volumes': {'data': '/mnt/.ix-apps/app_mounts/plex/data'},
    }


class Engine(A.AppSync):
    """Simulates `zfs send | zfs recv` between the two fake hosts."""

    def _pipe(self, send_argv, dst_ds, resume=False):
        src_ds, snap = send_argv[-1].split('@')
        base = send_argv[send_argv.index('-I') + 1].split('@')[1] if '-I' in send_argv else None
        self.sent.append((src_ds, dst_ds, base, snap))
        for n, d in list(self.src.ds.items()):
            if n == src_ds or n.startswith(src_ds + '/'):
                target = dst_ds + n[len(src_ds):]
                if target not in self.dst.ds:
                    self.dst.add_ds(target)
                # recv -F with -R: destination snapshots mirror the source
                self.dst.ds[target]['snaps'] = list(d['snaps'])


class AppSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.src = FakeNAS('source', 'tank/ix-apps')
        self.dst = FakeNAS('destination', 'backup/ix-apps')
        for d in ('tank/apps', 'tank/apps/plex', 'tank/apps/plex/config', 'tank/media',
                  'tank/ix-apps/app_mounts/plex', 'tank/ix-apps/app_mounts/plex/data'):
            mp = '/mnt/.ix-apps' + d[len('tank/ix-apps'):] if d.startswith('tank/ix-apps') else None
            self.src.add_ds(d, mp)
        self.src.apps['plex'] = {'name': 'plex', 'state': 'RUNNING', 'custom_app': False, 'version': '1.2.0',
                                 'metadata': {'name': 'plex', 'train': 'stable'}, 'config': plex_config()}
        self.cfg = {'destination': {'host': 'nas2'}, 'dataset_map': {'tank': 'backup/tank'},
                    'state_file': os.path.join(self.tmp, 'state.json'), 'keep_snapshots': 2}
        self.eng = self.make()

    def make(self, **over):
        e = Engine({**self.cfg, **over}, self.src, self.dst)
        e.sent = []
        return e

    def test_plan_maps_paths_and_datasets(self):
        app = self.eng.select_apps()[0]
        p = self.eng.plan_app(app)
        self.assertEqual(sorted(p['datasets']), [
            ('tank/apps/plex/config', 'backup/tank/apps/plex/config'),
            ('tank/ix-apps/app_mounts/plex', 'backup/ix-apps/app_mounts/plex'),
            ('tank/media', 'backup/tank/media')])
        st = p['values']['storage']
        self.assertEqual(st['config']['host_path_config']['path'], '/mnt/backup/tank/apps/plex/config')
        self.assertEqual(st['media']['host_path_config']['acl']['path'], '/mnt/backup/tank/media')
        self.assertNotIn('ix_context', p['values'])
        self.assertNotIn('ix_volumes', p['values'])

    def test_full_then_incremental_and_config(self):
        self.assertEqual(self.eng.run_sync(), [])
        self.assertTrue(all(base is None for _, _, base, _ in self.eng.sent))
        d = self.dst.apps['plex']
        self.assertEqual(d['state'], 'STOPPED')
        self.assertEqual(d['version'], '1.2.0')
        self.assertEqual(d['config']['storage']['config']['host_path_config']['path'],
                         '/mnt/backup/tank/apps/plex/config')

        # second run: incremental, config unchanged -> no app.update
        eng2 = self.make()
        self.dst.calls.clear()
        self.assertEqual(eng2.run_sync(), [])
        self.assertTrue(all(base is not None for _, _, base, _ in eng2.sent))
        self.assertNotIn('app.update', [c[0] for c in self.dst.calls if isinstance(c, tuple)])

        # source config change -> app.update on destination
        self.src.apps['plex']['config']['plex']['claim_token'] = 'y'
        eng3 = self.make()
        eng3.run_sync()
        self.assertEqual(self.dst.apps['plex']['config']['plex']['claim_token'], 'y')
        # pruning keeps only 2 appsync snapshots on source
        snaps = [s for s, _ in self.src.ds['tank/media']['snaps']]
        self.assertEqual(len(snaps), 2)

    def test_source_upgrade_propagates(self):
        self.eng.run_sync()
        self.src.apps['plex']['version'] = '1.3.0'
        self.make().run_sync()
        self.assertEqual(self.dst.apps['plex']['version'], '1.3.0')
        self.assertEqual(self.dst.apps['plex']['state'], 'STOPPED')

    def test_version_fallback(self):
        self.src.apps['plex']['version'] = '9.9.9'
        self.assertEqual(self.eng.run_sync(), [])
        self.assertEqual(self.dst.apps['plex']['version'], '1.0.0')

    def test_refuses_when_dest_running(self):
        self.eng.run_sync()
        self.dst.apps['plex']['state'] = 'RUNNING'
        failures = self.make().run_sync()
        self.assertEqual(len(failures), 1)
        self.assertIn('must be stopped', failures[0][1])

    def test_refuses_overwrite_without_common_snapshot(self):
        self.dst.add_ds('backup/tank/media')
        failures = self.eng.run_sync()
        self.assertIn('allow_overwrite', failures[0][1])
        self.assertEqual(self.make(allow_overwrite=True).run_sync(), [])

    def test_skip_data_settings_only(self):
        # tank/media is kept in sync by Syncthing: settings point at it, data is not sent
        eng = self.make(skip_data=['tank/media'])
        p = eng.plan_app(eng.select_apps()[0])
        self.assertEqual(p['external'], [('tank/media', 'backup/tank/media')])
        self.assertNotIn('tank/media', [s for s, _ in p['datasets']])
        self.assertEqual(p['values']['storage']['media']['host_path_config']['acl']['path'], '/mnt/backup/tank/media')

        failures = eng.run_sync()                      # not on the destination yet
        self.assertIn('does not exist on the destination', failures[0][1])
        self.assertNotIn('plex', self.dst.apps)

        self.dst.add_ds('backup/tank/media')           # unrelated copy, no common snapshot
        eng = self.make(skip_data=['tank/m*'])         # patterns work too
        self.assertEqual(eng.run_sync(), [])
        self.assertNotIn('tank/media', [s for s, _, _, _ in eng.sent])
        self.assertEqual(self.dst.apps['plex']['config']['storage']['media']['host_path_config']['acl']['path'],
                         '/mnt/backup/tank/media')

    def test_skip_data_covers_child_datasets(self):
        eng = self.make(skip_data=['tank/apps'])
        p = eng.plan_app(eng.select_apps()[0])
        self.assertEqual(p['problems'], [])            # plex/config is under tank/apps: not copied either
        self.assertIn(('tank/apps/plex/config', 'backup/tank/apps/plex/config'), p['external'])

    def test_failover(self):
        self.eng.run_sync()
        self.make().failover('plex')
        self.assertEqual(self.src.apps['plex']['state'], 'STOPPED')
        self.assertEqual(self.dst.apps['plex']['state'], 'RUNNING')
        self.assertIn(A.MARKER_PROP, self.dst.ds['backup/tank/media']['props'])
        # later syncs skip the failed-over app instead of overwriting it
        e = self.make()
        self.assertEqual(e.run_sync(), [])
        self.assertEqual(e.sent, [])

    def test_quiesce_stop_restarts_source(self):
        self.make(quiesce='stop').run_sync()
        methods = [c[0] for c in self.src.calls if isinstance(c, tuple)]
        self.assertIn('app.stop', methods)
        self.assertEqual(self.src.apps['plex']['state'], 'RUNNING')

    def test_pool_root_path_is_a_problem(self):
        self.src.add_ds('tank', '/mnt/tank')
        self.src.apps['plex']['config']['storage']['config']['host_path_config']['path'] = '/mnt/tank/plexcfg'
        failures = self.eng.run_sync()
        self.assertIn('pool root', failures[0][1])

    def test_custom_app(self):
        self.src.add_ds('tank/apps/web')
        self.src.apps['web'] = {'name': 'web', 'state': 'RUNNING', 'custom_app': True, 'version': '1.0.0',
                                'metadata': {}, 'config': {'services': {'nginx': {
                                    'image': 'nginx', 'volumes': ['/mnt/tank/apps/web:/usr/share/nginx/html:ro',
                                                                  {'type': 'bind', 'source': '/mnt/tank/apps/web/x'}]}}}}
        self.assertEqual(self.make().run_sync(['web']), [])
        vols = self.dst.apps['web']['config']['services']['nginx']['volumes']
        self.assertEqual(vols[0], '/mnt/backup/tank/apps/web:/usr/share/nginx/html:ro')
        self.assertEqual(vols[1]['source'], '/mnt/backup/tank/apps/web/x')
        self.assertTrue(self.dst.apps['web']['custom_app'])

    def test_value_overrides(self):
        self.make(value_overrides={'plex': {'plex.claim_token': '', 'network.host_ips': []}}).run_sync()
        cfg = self.dst.apps['plex']['config']
        self.assertEqual(cfg['plex']['claim_token'], '')
        self.assertEqual(cfg['network']['host_ips'], [])


class HelpersTest(unittest.TestCase):
    def test_ssh_wrap_uses_sudo_for_non_root(self):
        h = A.Host('d', {'host': 'nas2', 'user': 'truenas_admin', 'ssh_key': '/root/.ssh/k'})
        argv = h.popen_argv(['zfs', 'recv', 'a b'])
        self.assertEqual(argv[-2], 'truenas_admin@nas2')
        self.assertEqual(argv[-1], "sudo -n zfs recv 'a b'")

    def test_parse_midclt_job_output(self):
        self.assertEqual(A.parse_midclt_output('Status: x\n50%: y\n{"a": 1}\n'), {'a': 1})


if __name__ == '__main__':
    unittest.main()
