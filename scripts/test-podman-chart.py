#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Greenbone AG
# SPDX-License-Identifier: AGPL-3.0-only
"""Offline contract tests: Kubernetes schema validation cannot catch ignored fields."""
import copy
import re
import runpy
from types import SimpleNamespace
from unittest.mock import Mock, patch
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

CHART = Path('charts/gvm-lite-podman')
HELPER = 'scripts/lite-podman'
RELEASE = 'blue'
ROOTLESS = ['--set-string', 'runtimeMode=rootless']
REMOTE = ['--set', 'externalDatabase.host=db.example.org,externalDatabase.verifiedTLS=true',
          '--set-string', 'images.api=registry.example.org/manager@sha256:' + '1' * 64]


def render(*extra, success=True, release=RELEASE):
    result = subprocess.run(['helm', 'template', release, CHART, *extra], capture_output=True, text=True)
    if success != (result.returncode == 0):
        raise AssertionError(f'unexpected render result for {extra}: {result.stderr}')
    return list(yaml.safe_load_all(result.stdout)) if success else []


class Standalone(unittest.TestCase):
    def fields(self, obj, allowed):
        self.assertFalse(set(obj) - set(allowed.split()), obj)

    def contract(self, docs):
        ports = []
        configs = {d['metadata']['name'] for d in docs if d['kind'] == 'ConfigMap'}
        for d in docs:
            self.assertNotIn('.svc', str(d))
            self.assertEqual(d['apiVersion'], 'v1')
            self.fields(d['metadata'], 'name labels')
            self.assertTrue(d['metadata']['name'].startswith('blue-'))
            if d['kind'] == 'ConfigMap':
                self.fields(d, 'apiVersion kind metadata data')
                continue
            self.assertEqual(d['kind'], 'Pod')
            self.fields(d, 'apiVersion kind metadata spec')
            spec = d['spec']
            self.fields(spec, 'containers initContainers volumes restartPolicy securityContext')
            self.assertEqual(spec['restartPolicy'], 'Never')
            self.fields(spec.get('securityContext', {}), 'supplementalGroups')
            self.assertTrue(d['metadata']['labels']['io.greenbone.lite.instance'].startswith('blue-'))
            for v in spec.get('volumes', []):
                self.fields(v, 'name emptyDir persistentVolumeClaim configMap')
                if 'persistentVolumeClaim' in v:
                    self.fields(v['persistentVolumeClaim'], 'claimName')
                    self.assertTrue(v['persistentVolumeClaim']['claimName'].startswith('blue-'))
                if 'configMap' in v:
                    self.fields(v['configMap'], 'name')
                    self.assertIn(v['configMap']['name'], configs)
            for c in spec['containers'] + spec.get('initContainers', []):
                self.fields(c, 'name image command env volumeMounts ports securityContext')
                self.assertRegex(c['image'], r'^[^/]+\.[^/]+/.+@sha256:[0-9a-f]{64}$')
                self.fields(c.get('securityContext', {}), 'runAsUser runAsGroup allowPrivilegeEscalation')
                for m in c.get('volumeMounts', []):
                    self.fields(m, 'name mountPath readOnly')
                    if c['name'] not in ('prepare-feed', 'feed') and m['name'] in ('gvm', 'notus', 'plugins'):
                        self.assertTrue(m['readOnly'])
                for v in c.get('env', []):
                    self.fields(v, 'name value valueFrom')
                    if re.search('PASSWORD|SECRET|ENCRYPTION_KEY', v['name']):
                        self.assertNotIn('value', v)
                        self.assertTrue(v['valueFrom']['secretKeyRef']['name'].startswith('blue-'))
                ports.extend((c['name'], port['hostIP'], port['containerPort']) for port in c.get('ports', []))
        self.assertEqual(ports, [('ui', '127.0.0.1', 80)])

    def test_local_and_external(self):
        for options, local in [([], True), (['-f', CHART / 'values-example.yaml'], True), (REMOTE, False)]:
            docs = render(*options)
            self.contract(docs)
            pods = {d['metadata']['name']: d['spec'] for d in docs if d['kind'] == 'Pod'}
            self.assertEqual(len(pods), 6 if local else 5)
            self.assertEqual('blue-db' in pods, local)
            self.assertEqual('blue-db-init' in str(docs), local)
            env = {e['name']: e.get('value') for e in pods['blue-api']['containers'][0]['env']}
            self.assertEqual(env['DB_HOST'], 'blue-db' if local else 'db.example.org')
            if not local:
                self.assertEqual(env['DB_SSLMODE'], 'verify-full')
                self.assertEqual(env['DB_SSLROOTCERT'], 'system')

    def test_runtime_profiles_preserve_workloads(self):
        helper = runpy.run_path(HELPER)
        for db in ([], REMOTE):
            baseline = render(*db)
            rootless = render(*db, *ROOTLESS)
            self.contract(rootless)
            for docs, mode in ((baseline, 'rootful'), (rootless, 'rootless')):
                for doc in docs:
                    if doc['kind'] == 'Pod':
                        labels = doc['metadata']['labels']
                        self.assertEqual(labels.pop(helper['RUNTIME']), mode)
                        labels.pop(helper['LABEL'])
            self.assertEqual(baseline, rootless)

    def test_runtime_mismatch_stops_before_store_access(self):
        helper = runpy.run_path(HELPER)
        for args, mode, rootless in (([], 'rootful', 'true'), (ROOTLESS, 'rootless', 'false')):
            with tempfile.TemporaryDirectory() as tmp:
                render(*args, '--output-dir', tmp)
                path = Path(tmp) / CHART.name / 'templates'
                for action in ('preflight', 'up', 'ready', 'down'):
                    podman = Mock(side_effect=[SimpleNamespace(stdout='6.2.1'),
                                              SimpleNamespace(stdout='false netavark ' + rootless)])
                    with self.subTest(mode=mode, action=action), patch('sys.argv', [HELPER, action, str(path)]), \
                            patch.dict(helper['main'].__globals__, podman=podman):
                        with self.assertRaisesRegex(ValueError, f'render requires {mode} Podman'):
                            helper['main']()
                    self.assertEqual([call.args[0] for call in podman.call_args_list], ['version', 'info'])
                    self.assertIn('.Host.Security.Rootless', podman.call_args.args[-1])

    def test_engine_runtime_identity(self):
        check = runpy.run_path(HELPER)['require_local']
        for info, expected, error in [('false netavark false', 'rootful', None),
                                      ('false netavark true', 'rootless', None),
                                      ('true netavark false', 'rootful', 'local Podman'),
                                      ('false netavark', 'rootful', 'cannot determine'),
                                      ('false netavark unknown', 'rootless', 'cannot determine')]:
            engine = Mock(side_effect=[SimpleNamespace(stdout='5.7.0'), SimpleNamespace(stdout=info)])
            with self.subTest(info=info), patch.dict(check.__globals__, podman=engine):
                if error:
                    with self.assertRaisesRegex(ValueError, error):
                        check(expected)
                else:
                    check(expected)

    def test_refuse_missing_or_mixed_runtime_labels(self):
        helper = runpy.run_path(HELPER)
        with tempfile.TemporaryDirectory() as tmp:
            render('--output-dir', tmp)
            path = Path(tmp) / CHART.name / 'templates'
            for file, value in [('feed.yaml', 'rootless'), ('api.yaml', None)]:
                manifest = path / file
                original = manifest.read_text()
                doc = yaml.safe_load(original)
                labels = doc['metadata']['labels']
                if value:
                    labels[helper['RUNTIME']] = value
                else:
                    del labels[helper['RUNTIME']]
                manifest.write_text(yaml.safe_dump(doc))
                with self.assertRaisesRegex(ValueError, 'runtime mode'):
                    helper['load'](path)
                manifest.write_text(original)

    def test_scanner_storage_and_entrypoint(self):
        names = set()
        for release in ('blue', 'green'):
            config, pod = render('--show-only', 'templates/scanner.yaml', release=release)
            spec = pod['spec']
            volumes = {v['name']: v for v in spec['volumes']}
            expected = {f'/run/{d}': f'{release}-{d}-runtime' for d in ('redis', 'ospd')}
            self.assertEqual({k for k, v in volumes.items() if 'emptyDir' in v}, set(expected.values()))
            config_name = volumes['config']['configMap']['name']
            self.assertEqual(config_name, config['metadata']['name'])
            self.assertTrue(config_name.startswith(release + '-'))
            for name in [config_name, *expected.values()]:
                self.assertNotIn(name, names)
                names.add(name)
            for container in spec['initContainers'] + spec['containers']:
                mounts = {m['mountPath']: m['name'] for m in container['volumeMounts']}
                self.assertEqual({path: mounts[path] for path in expected}, expected)
            self.assertIn('unixsocketperm 770', config['data']['redis.conf'].splitlines())
            self.assertEqual(config['data']['scanner-start.sh'], (CHART / 'files/scanner-start.sh').read_text())
            self.assertEqual(spec['containers'][0]['command'][:3],
                             ['/bin/bash', '/etc/redis/scanner-start.sh', 'openvasd'])
        config, pod = render('--show-only', 'templates/scanner.yaml', '--set-string',
                             'images.scanner=registry.example.org/custom@sha256:' + '2' * 64)
        self.assertNotIn('command', pod['spec']['containers'][0])
        self.assertNotIn('scanner-start.sh', config['data'])

    def test_scanner_readiness(self):
        helper = runpy.run_path(HELPER)
        pods = {d['metadata']['name'][5:]: d for d in render() if d['kind'] == 'Pod'}
        cmd = helper['probe']('scanner', RELEASE, 'blue-net', pods)
        self.assertIn('--cap-drop=all', cmd)
        self.assertEqual(cmd[-2], 'http://blue-scanner:3001')
        # Exercise the actual shell pipeline: a failed wget must not be hidden by head.
        script = cmd[cmd.index('-ec') + 1]
        for health, vts, body, ok in [(1, 0, '["1.2.3"]', False), (0, 1, '["1.2.3"]', False),
                                      (0, 0, '[]', False), (0, 0, '<html>', False),
                                      (0, 0, '{}', False), (0, 0, '[null]', False),
                                      (0, 0, '[" "]', False), (0, 0, '["1.2.3"]', True)]:
            with self.subTest(health=health, vts=vts, body=body):
                mock = '''wget() {
                    case "${!#}" in
                        http://blue-scanner:3001/health/ready) return "$health" ;;
                        http://blue-scanner:3001/vts) echo "$body"; return "$vts" ;;
                        *) return 2 ;;
                    esac
                }
                '''
                result = subprocess.run(['bash', '-ec', mock + script, *cmd[-3:]], capture_output=True,
                                        env=dict(health=str(health), vts=str(vts), body=body))
                clock = Mock(side_effect=[0, 0, 0, 1, 1])
                with patch('subprocess.run', return_value=result), patch('time.monotonic', clock):
                    if ok:
                        helper['ready']('scanner', RELEASE, 'blue-net', pods, 1)
                    else:
                        with self.assertRaisesRegex(ValueError, 'blue-scanner not ready'):
                            helper['ready']('scanner', RELEASE, 'blue-net', pods, 1)

    def test_reject_unsupported_inputs(self):
        for value in ('externalDatabase.host=db.svc.cluster.local', 'externalDatabase.host=db.example.org',
                      'externalDatabase.host=db.example.org,externalDatabase.verifiedTLS=true',
                      'runtimeMode=mixed', 'runtimeMode=true', 'runtimeMode=null',
                      'uiPort=80', 'uiPort=65536', 'images.feed=feed:latest', 'password=plaintext'):
            with self.subTest(value=value):
                render('--set', value, success=False)

    def test_negative_controls(self):
        docs = render()
        for bad in ({'hostNetwork': True}, {'serviceAccountName': 'cluster'}, {'dnsPolicy': 'ClusterFirst'}):
            altered = copy.deepcopy(docs)
            next(d['spec'] for d in altered if d['kind'] == 'Pod').update(bad)
            with self.assertRaises(AssertionError):
                self.contract(altered)

    def test_malformed_secret_is_redacted(self):
        helper = runpy.run_path(HELPER)
        pods = {d['metadata']['name']: d for d in render() if d['kind'] == 'Pod'}
        responses = [SimpleNamespace(stdout='bridge true'), SimpleNamespace(returncode=0),
                     SimpleNamespace(stdout='{"stringData":{"unexpected":"SENSITIVE"}}')]
        with patch.dict(helper['preflight'].__globals__, podman=Mock(side_effect=responses)):
            with self.assertRaisesRegex(ValueError, '^invalid or incomplete stringData in blue-api-keys$'):
                helper['preflight']('blue-net', pods)

    def test_retry_ownership_and_shutdown(self):
        helper = runpy.run_path(HELPER)
        with tempfile.TemporaryDirectory() as tmp:
            render('--output-dir', tmp)
            path = Path(tmp) / CHART.name / 'templates'
            release, files, pods = helper['load'](path)
            instance = pods['db']['metadata']['labels'][helper['LABEL']]
            seen = []

            def podman(*args, **kwargs):
                if args[:2] == ('pod', 'exists'):
                    return SimpleNamespace(returncode=0 if args[-1] in ('blue-db', 'blue-feed') else 1)
                if args[:2] == ('pod', 'inspect'):
                    return SimpleNamespace(stdout=instance)
                seen.append(args)

            def run(action):
                def noop(*args):
                    pass

                with patch('sys.argv', [HELPER, action, str(path)]), patch.dict(
                        helper['main'].__globals__, podman=podman, require_local=noop, preflight=noop, ready=noop):
                    helper['main']()

            run('up')
            self.assertEqual(seen, [('kube', 'play', '--network', release + '-net', files[r])
                                    for r in ('scanner', 'renderer', 'api', 'ui')])
            seen.clear()
            run('down')
            self.assertEqual(seen, [('kube', 'down', files[r]) for r in ('feed', 'db')])
            seen.clear()
            instance = 'unrelated'
            with self.assertRaisesRegex(ValueError, 'different deployment'):
                run('down')
            self.assertFalse(seen)

    def test_stale_local_db_render(self):
        helper = runpy.run_path(HELPER)
        with tempfile.TemporaryDirectory() as tmp:
            render('--output-dir', tmp)
            render(*REMOTE, '--output-dir', tmp)
            with self.assertRaisesRegex(ValueError, 'mixed configuration|inconsistent DB mode'):
                helper['load'](Path(tmp) / CHART.name / 'templates')

    def test_file_layout_and_quadlets(self):
        for args, count in [([], 6), (REMOTE, 5), (ROOTLESS, 6), (ROOTLESS + REMOTE, 5)]:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                render(*args, '--output-dir', root)
                manifests = root / CHART.name / 'templates'
                units = root / 'units'
                subprocess.run([HELPER, 'quadlet', manifests, '--output', units], check=True)
                self.assertEqual(len(list(units.glob('*.kube'))), count)
                api = (units / 'blue-api.kube').read_text()
                self.assertEqual('blue-db.service' in api, count == 6)
                self.assertIn('KubeDownForce=false', api)
                self.assertIn('Network=blue-net', api)
                for unit in units.glob('*.kube'):
                    self.assertIn(f'ExecStartPre={Path(HELPER).resolve()} preflight {manifests}', unit.read_text())
                self.assertIn('ExecStartPost=', api)
                self.assertIn('After=blue-api.service', (units / 'blue-ui.kube').read_text())


if __name__ == '__main__':
    unittest.main()
