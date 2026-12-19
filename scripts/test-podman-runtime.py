#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Greenbone AG
# SPDX-License-Identifier: AGPL-3.0-only
"""Integration test on an ephemeral runner. Never start a scanner or fetch feeds."""
from contextlib import contextmanager
import json
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory

import yaml


def run(*args, **kw):
    return subprocess.run(args, check=True, text=True, timeout=180, **kw)


def expect_error(args, message):
    result = subprocess.run(args, text=True, capture_output=True, timeout=45)
    if result.returncode == 0 or message not in result.stderr:
        raise RuntimeError(f'expected {message!r}, got {result.stderr}')


def test_scanner_probe(name, manifests, ready):
    # Serve only synthetic data on the disposable network, without publishing ports.
    feed, = yaml.safe_load_all((manifests / 'feed.yaml').read_text())
    busybox = feed['spec']['initContainers'][0]['image']
    server = run('podman', 'run', '-d', '--rm', '--network', name + '-net', '--name', name + '-scanner',
                 '--cap-drop=all', busybox, 'sh', '-ec', '''
                     mkdir /tmp/health
                     echo ok > /tmp/health/ready
                     echo '[]' > /tmp/vts
                     exec httpd -f -p 3001 -h /tmp
                 ''', capture_output=True).stdout.strip()
    try:
        expect_error([*ready, 'scanner', '--timeout', '3'], name + '-scanner not ready')
        run('podman', 'exec', server, 'sh', '-ec', 'echo \'["1.2.3"]\' > /tmp/vts')
        run(*ready, 'scanner', '--timeout', '20')
    finally:
        run('podman', 'stop', server)


def redis_fixture(root):
    name = 'redis-' + secrets.token_hex(5)
    config, pod = yaml.safe_load_all(run('helm', 'template', name, 'charts/gvm-lite-podman',
                                         '--show-only', 'templates/scanner.yaml', capture_output=True).stdout)
    spec = pod['spec']
    container, = spec['containers']
    # Use the real pinned image and entrypoint, but no feeds and no scanner process.
    if container['command'][:3] != ['/bin/bash', '/etc/redis/scanner-start.sh', 'openvasd']:
        raise RuntimeError('review fixture before changing the scanner image')
    container['command'][2:] = ['sh', '-ec', '''
        test "$(id -u):$(id -g)" = 1000:1000
        caps=$(getcap /usr/local/sbin/openvas)
        test -z "$caps"
        test "$(redis-cli -s /run/redis/redis.sock EXISTS fixture)" = 0
        redis-cli -s /run/redis/redis.sock SET fixture "$1"
        exec sleep 300
    ''', 'fixture', name]
    spec['volumes'] = [v for v in spec['volumes'] if 'persistentVolumeClaim' not in v]
    container['volumeMounts'] = [m for m in container['volumeMounts'] if m['name'] not in ('plugins', 'notus')]
    for v in spec['volumes']:
        volume = v.get('configMap', {}).get('name', v['name'])
        if not volume.startswith(name + '-') or not ('configMap' in v or 'emptyDir' in v):
            raise RuntimeError('refusing unscoped fixture volume')
        result = subprocess.run(['podman', 'volume', 'exists', volume], timeout=10)
        if result.returncode != 1:
            raise RuntimeError(f'fixture volume not known to be free: {volume}')
    path = root / (name + '.yaml')
    path.write_text(yaml.safe_dump_all([config, pod], sort_keys=False))
    return path


def check_redis(path, initialize=False):
    run('podman', 'exec', '--user', '1000:1000', path.stem + '-scanner-scanner', 'sh', '-ec', '''
        socket=/run/redis/redis.sock
        for n in $(seq 1 35); do
            if [ -S "$socket" ] && [ "$(timeout 2 redis-cli -s "$socket" GET fixture)" = "$1" ]; then
                break
            fi
            sleep 1
        done
        test "$(timeout 2 redis-cli -s "$socket" PING)" = PONG
        test "$(timeout 2 redis-cli -s "$socket" GET fixture)" = "$1"
        test "$(stat -c %u:%g:%a "$socket")" = 1000:1000:770
        for dir in /run/redis /run/ospd; do
            if [ "$2" = init ]; then
                test ! -e "$dir/marker" || test "$(cat "$dir/marker")" = "$1"
                echo "$1" > "$dir/marker"
            fi
            test "$(cat "$dir/marker")" = "$1"
        done
    ''', 'check', path.stem, 'init' if initialize else 'verify')


@contextmanager
def running_redis(path):
    run('podman', 'kube', 'play', '--network', 'none', path)
    try:
        check_redis(path, initialize=True)
        yield
    finally:
        run('podman', 'kube', 'down', path)


def test_redis(root):
    first, second = redis_fixture(root), redis_fixture(root)
    with running_redis(first):
        for _ in range(2):
            with running_redis(second):
                check_redis(first)
            check_redis(first)
    print('Service-user Redis and both runtime directories isolated across recreation.')


def test(root):
    name = 'smoke-' + secrets.token_hex(5)
    network = name + '-net'
    helper = 'scripts/lite-podman'
    run('helm', 'template', name, 'charts/gvm-lite-podman', '--output-dir', root)
    manifests = root / 'gvm-lite-podman' / 'templates'
    db = manifests / 'postgres.yaml'
    pod, = [doc for doc in yaml.safe_load_all(db.read_text()) if doc['kind'] == 'Pod']
    postgres = pod['spec']['containers'][0]['image']
    run('podman', 'network', 'create', network)
    expect_error([helper, 'preflight', manifests], 'missing Podman secret')
    for suffix, keys in [('db-password', ['DB_PASSWORD']), ('postgres', ['POSTGRES_PASSWORD']),
                         ('renderer-key', ['GVMR_JWT_SECRET']),
                         ('api-keys', ['ADMIN_PASSWORD', 'JWT_SECRET', 'CREDENTIAL_ENCRYPTION_KEY'])]:
        payload = {'stringData': {key: secrets.token_hex(24) for key in keys}}
        run('podman', 'secret', 'create', name + '-' + suffix, '-', input=json.dumps(payload))
    run(helper, 'preflight', manifests)
    ready = [helper, 'ready', manifests, '--role']
    expect_error([*ready, 'db', '--timeout', '1'], name + '-db not ready')
    expect_error([*ready, 'feed', '--timeout', '1'], name + '-feed not ready')

    # Verify SQL projection and credentials separately from network reachability.
    def sql(query):
        return run('podman', 'exec', name + '-db-db', 'sh', '-ec',
                   'export PGPASSWORD="$LITE_DB_PASSWORD"; '
                   'exec psql -XAt -v ON_ERROR_STOP=1 -h 127.0.0.1 -U gvmd -d gvmd -c "$1"',
                   'probe', query, capture_output=True).stdout.strip()

    for cycle in range(2):
        run('podman', 'kube', 'play', '--network', network, db)
        run(*ready, 'db', '--timeout', '90')
        # Probe the short name as an application would. BusyBox nslookup can
        # report failure for a runner search suffix after a successful answer.
        run('podman', 'run', '--rm', '--pull=never', '--network', network,
            '--entrypoint', 'pg_isready', postgres, '-h', name + '-db',
            '-p', '5432', '-U', 'gvmd', '-d', 'gvmd', '-t', '5')
        if sql('SELECT rolsuper FROM pg_roles WHERE rolname=current_user') != 'f':
            raise RuntimeError('API must not own a PostgreSQL superuser')
        if not cycle:
            sql('CREATE TABLE fixture AS SELECT 42 AS id')
        if sql('SELECT id FROM fixture') != '42':
            raise RuntimeError('fixture missing after restart')
        run(helper, 'down', manifests)
        run('podman', 'volume', 'exists', name + '-postgres-data')
        run('podman', 'secret', 'exists', name + '-db-password')
    test_scanner_probe(name, manifests, ready)
    test_redis(root)
    print('Podman runtime test passed. Discard the VM including all fixture state.')


if __name__ == '__main__':
    if sys.argv[1:] != ['--disposable-vm']:
        sys.exit('Requires an isolated, disposable VM. See charts/gvm-lite-podman/README.md.')
    fields = '{{.Host.ServiceIsRemote}} {{.Host.NetworkBackend}} {{.Host.Security.Rootless}}'
    if run('podman', 'info', '--format', fields, capture_output=True).stdout.split() != ['false', 'netavark', 'false']:
        sys.exit('Requires local rootful Podman with Netavark')
    run('podman', '--version')
    with TemporaryDirectory() as directory:
        test(Path(directory))
