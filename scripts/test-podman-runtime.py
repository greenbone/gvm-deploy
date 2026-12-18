#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Greenbone AG
# SPDX-License-Identifier: AGPL-3.0-only
"""Integration test on an ephemeral runner. Never start a scanner or fetch feeds."""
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
    print('Podman runtime test passed. Discard the VM including all fixture state.')


if __name__ == '__main__':
    if sys.argv[1:] != ['--disposable-vm']:
        sys.exit('Requires an isolated, disposable VM. See charts/gvm-lite-podman/README.md.')
    if run('podman', 'info', '--format', '{{.Host.ServiceIsRemote}}', capture_output=True).stdout.strip() != 'false':
        sys.exit('Refusing to use a remote Podman service')
    with TemporaryDirectory() as directory:
        test(Path(directory))
