"""Host-only checks for the verify project harness (#152).

No real Docker command runs here. `docker` and `curl` are replaced by a stub
that records its arguments and returns canned output, so the tests can assert
exactly what scripts/verify/stack.sh and the live-stack guards would ask Docker
to do, and that they refuse before asking anything.

Run: python3 scripts/tests/test_verify_stack.py
"""
import contextlib
import http.server
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import signal
import shlex
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import unittest.mock
import urllib.error

try:
    import yaml  # PyYAML: only the two docker-compose.yml tests need it
except ImportError:
    yaml = None

ROOT = Path(__file__).resolve().parents[2]
VERIFY = ROOT / 'scripts/verify'
STACK = VERIFY / 'stack.sh'

STUB = textwrap.dedent(r'''
    #!/usr/bin/env python3
    """Records argv as one JSON line and answers like a tiny Docker."""
    import json, os, sys
    tool = os.path.basename(sys.argv[0])
    args = sys.argv[1:]
    with open(os.environ['STUB_LOG'], 'a') as log:
        log.write(json.dumps([tool, *args]) + '\n')
    if tool == 'curl':
        print(os.environ.get('STUB_CURL_CODE', '000'), end='')
        sys.exit(0)
    state_path = os.environ['STUB_STATE']
    state = json.load(open(state_path)) if os.path.exists(state_path) else {}
    def once(key, text):
        if not state.get(key):
            state[key] = True
            json.dump(state, open(state_path, 'w'))
            print(text)
    if args[:1] == ['compose']:
        if 'config' in args:
            # The env_file check's read without env resolution (#156): a Compose
            # without the flag fails; STUB_CONFIG_RAW stands in for its output.
            raw = '--no-env-resolution' in args
            if raw and os.environ.get('STUB_NO_ENV_RESOLUTION_FAIL'):
                sys.stderr.write('unknown flag: --no-env-resolution\n')
                sys.exit(1)
            # LAN mode's configuration once stack.sh has switched to it (#26).
            lan = os.environ.get('STUB_CONFIG_LAN')
            if raw and os.environ.get('STUB_CONFIG_RAW'):
                print(open(os.environ['STUB_CONFIG_RAW']).read())
            elif lan and 'docker-compose.lan.yml' in os.environ.get('COMPOSE_FILE', ''):
                print(open(lan).read())
            else:
                print(open(os.environ['STUB_CONFIG']).read())
        elif 'exec' in args and 'cat' in args:
            print('-----BEGIN CERTIFICATE-----')
        elif 'up' in args:
            sys.exit(0 if os.environ.get('STUB_UP_OK') else 1)
        elif 'ps' in args:
            print('api exited ')
        sys.exit(0)
    if args[:2] == ['ps', '-aq']:
        once('ps', 'c1')
    elif args[:1] == ['ps'] and '--format' in args:
        # Running containers' project and config-files labels (#608).
        if os.environ.get('STUB_PS_FAIL'):
            sys.stderr.write('Cannot connect to the Docker daemon\n')
            sys.exit(1)
        print(os.environ.get('STUB_RUNNING', ''), end='')
    elif args[:2] == ['network', 'ls']:
        once('net', 'n1')
    elif args[:2] == ['volume', 'ls']:
        once('vol', 'v1\nrag-verify-ollama-models')
    elif args[:2] == ['image', 'inspect']:
        present = {'rag-verify-api:latest', 'ollama/ollama:0.3.14'} - set(state.get('removed', []))
        sys.exit(0 if args[2] in present else 1)
    elif args[:2] == ['image', 'ls']:
        # Only the verify project's labelled images, as `down` asks for them.
        if 'label=com.docker.compose.project=rag-verify' in args:
            names = os.environ.get('STUB_IMAGES', 'rag-verify-api:latest').split('\n')
            for name in names:
                if name and name not in state.get('removed', []):
                    print(name)
    elif args[:2] == ['image', 'rm']:
        stuck = os.environ.get('STUB_STUCK', '').split('\n')
        state['removed'] = state.get('removed', []) + [a for a in args[2:] if a not in stuck]
        json.dump(state, open(state_path, 'w'))
    elif args[:2] == ['volume', 'inspect']:
        sys.exit(1 if os.environ.get('STUB_NO_LIVE') and args[2] == 'rag-docker_ollama_models' else 0)
    elif args[:1] == ['run']:
        print('models: copied=0 repaired=0 removed=0')
    sys.exit(0)
''').lstrip()


def guard_block():
    source = STACK.read_text()
    blocks = re.findall(r"python3 - [^\n]*<<'GUARDPY'\n(.*?)\nGUARDPY", source, re.S)
    assert len(blocks) == 1, 'stack.sh must hold exactly one GUARDPY block'
    return blocks[0]


def passing_config(checkout, exports, port='8081'):
    """The shape `docker compose -p rag-verify config --format json` gives for
    the base file plus the overlay (#154: networks, commands and the
    read-only binds included)."""
    checkout, exports = str(checkout), str(exports)
    net = {'rag-internal': None}
    healthy = {'condition': 'service_healthy', 'required': True}
    started = {'condition': 'service_started', 'required': True}
    probe = {'test': ['CMD', 'true'], 'interval': '10s', 'timeout': '5s', 'retries': 5}
    return {
        'name': 'rag-verify',
        'networks': {'rag-internal': {'name': 'rag-verify_rag-internal', 'driver': 'bridge', 'ipam': {}}},
        'services': {
            'weaviate': {'image': 'semitechnologies/weaviate:1.39.6', 'command': None, 'entrypoint': None,
                         'environment': {'QUERY_DEFAULTS_LIMIT': '25'}, 'healthcheck': probe, 'networks': net,
                         'volumes': [{'type': 'volume', 'source': 'weaviate_data',
                                      'target': '/var/lib/weaviate', 'volume': {}}]},
            'ollama': {'image': 'ollama/ollama:0.3.14', 'command': None,
                       'entrypoint': ['/bin/bash', '/entrypoint.sh'], 'healthcheck': probe, 'networks': net,
                       'volumes': [{'type': 'volume', 'source': 'ollama_models',
                                    'target': '/root/.ollama', 'volume': {}},
                                   {'type': 'bind', 'source': checkout + '/ollama/entrypoint.sh',
                                    'target': '/entrypoint.sh', 'read_only': True,
                                    'bind': {'create_host_path': True}}]},
            'api': {'image': 'rag-verify-api:latest', 'command': None, 'entrypoint': None,
                    'build': {'context': checkout + '/api', 'dockerfile': 'Dockerfile'},
                    'environment': {'WEAVIATE_HOST': 'weaviate'}, 'healthcheck': probe, 'networks': net,
                    'depends_on': {'ollama': healthy, 'weaviate': healthy},
                    'volumes': [{'type': 'volume', 'source': 'ingest_uploads', 'target': '/app/uploads', 'volume': {}},
                                {'type': 'volume', 'source': 'rag_sources', 'target': '/app/sources', 'volume': {}},
                                {'type': 'bind', 'source': exports, 'target': '/app/exports',
                                 'bind': {'create_host_path': True}},
                                {'type': 'volume', 'source': 'ollama_models', 'target': '/ollama', 'volume': {}}]},
            'ui': {'image': 'rag-verify-ui:latest', 'command': None, 'entrypoint': None, 'networks': net,
                   'build': {'context': checkout + '/ui', 'dockerfile': 'Dockerfile'},
                   'depends_on': {'api': healthy}},
            'proxy': {'image': 'nginx:1.29-alpine', 'command': None, 'entrypoint': None, 'networks': net,
                      'depends_on': {'api': started, 'ui': started},
                      'ports': [{'mode': 'ingress', 'host_ip': '127.0.0.1', 'target': 80,
                                 'published': port, 'protocol': 'tcp'}],
                      'volumes': [{'type': 'bind', 'source': checkout + '/proxy/nginx.conf',
                                   'target': '/etc/nginx/nginx.conf', 'read_only': True, 'bind': {}}]},
        },
        'volumes': {
            'weaviate_data': {'name': 'rag-verify_weaviate_data'},
            'ollama_models': {'name': 'rag-verify-ollama-models', 'external': True},
            'ingest_uploads': {'name': 'rag-verify_ingest_uploads'},
            'rag_sources': {'name': 'rag-verify_rag_sources'},
        },
    }


def lan_config(checkout, exports, port='8081'):
    """passing_config switched to LAN mode as stack.sh --lan resolves it (#26):
    TLS on loopback at the verify port, the tls-init step and its volume."""
    config = passing_config(checkout, exports, port)
    checkout = str(checkout)
    services = config['services']
    proxy = services['proxy']
    proxy['ports'][0]['target'] = 443
    proxy['depends_on']['tls-init'] = {'condition': 'service_completed_successfully', 'required': True}
    proxy['volumes'] = [
        {'type': 'bind', 'source': checkout + '/proxy/nginx.lan.conf', 'target': '/etc/nginx/nginx.conf',
         'read_only': True, 'bind': {}},
        {'type': 'bind', 'source': checkout + '/proxy/locations.conf', 'target': '/etc/nginx/rag/locations.conf',
         'read_only': True, 'bind': {}},
        {'type': 'volume', 'source': 'lan_certs', 'target': '/etc/nginx/certs', 'read_only': True, 'volume': {}}]
    services['api']['environment'].update(RAG_LAN_MODE='true', AUTH_COOKIE_SECURE='true')
    services['tls-init'] = {
        'image': 'rag-verify-api:latest', 'command': ['python', '-m', 'tls_cert'], 'entrypoint': None,
        'environment': {'RAG_LAN_HOSTNAMES': 'vfy-lan.invalid,192.0.2.10'}, 'networks': {'rag-internal': None},
        'volumes': [{'type': 'bind', 'source': checkout + '/proxy/certs', 'target': '/byo', 'read_only': True,
                     'bind': {}},
                    {'type': 'volume', 'source': 'lan_certs', 'target': '/certs', 'volume': {}}]}
    config['volumes']['lan_certs'] = {'name': 'rag-verify_lan_certs'}
    return config


def external_config(checkout, exports, port='8081'):
    """passing_config as stack.sh --external-ollama resolves it (#673): no ollama
    service, the ollama-relay (#966) as Compose renders it (the alias `ollama`,
    extra_hosts host.docker.internal=host-gateway, its read-only template), the
    api waiting for weaviate and the relay and mounting no model store, and no
    extra_hosts on api or weaviate."""
    config = passing_config(checkout, exports, port)
    services = config['services']
    del services['ollama']
    services['api']['depends_on'] = {'ollama-relay': {'condition': 'service_started', 'required': True},
                                     'weaviate': {'condition': 'service_healthy', 'required': True}}
    services['api']['volumes'] = [m for m in services['api']['volumes'] if m['target'] != '/ollama']
    services['ollama-relay'] = {
        'image': 'nginx:1.29-alpine', 'command': None, 'entrypoint': None,
        'environment': {'OLLAMA_RELAY_PORT': '11434'},
        'extra_hosts': ['host.docker.internal=host-gateway'],
        'networks': {'rag-internal': {'aliases': ['ollama']}},
        'volumes': [{'type': 'bind', 'source': str(checkout) + '/proxy/ollama-relay.conf.template',
                     'target': '/etc/nginx/templates/default.conf.template', 'read_only': True, 'bind': {}}]}
    del config['volumes']['ollama_models']
    return config


class Sandbox:
    """Scratch TMPDIR, lock path and stubbed docker/curl for one test."""

    def __init__(self, case):
        self.temp = tempfile.TemporaryDirectory()
        case.addCleanup(self.temp.cleanup)
        self.root = Path(os.path.realpath(self.temp.name))
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        for tool in ('docker', 'curl'):
            path = self.bin / tool
            path.write_text(STUB)
            path.chmod(0o755)
        self.tmp = self.root / 'tmp'
        self.tmp.mkdir()
        # The private per-user folder that holds the exports folder (#154).
        self.private = self.tmp / f'rag-verify-{os.getuid()}'
        self.private.mkdir(mode=0o700)
        self.log = self.root / 'stub.log'
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(('COMPOSE_', 'RAG_'))}
        self.env.update({
            'PATH': f'{self.bin}:{os.environ["PATH"]}',
            'TMPDIR': str(self.tmp),
            'STUB_LOG': str(self.log),
            'STUB_STATE': str(self.root / 'stub.state'),
            'STUB_CONFIG': str(self.root / 'config.json'),
            'RAG_VERIFY_LOCK': str(self.root / 'verify.lock'),
        })

    @property
    def exports(self):
        return self.private / 'exports'

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def run(self, argv, cwd=ROOT, **extra):
        env = {**self.env, **extra}
        env = {k: v for k, v in env.items() if v is not None}
        return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=120)


class ConfigGuardTests(unittest.TestCase):
    """S13: the resolved configuration is refused unless it is the verify project's."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(os.path.realpath(self.temp.name))
        self.checkout = self.dir / 'checkout'
        self.exports = self.dir / 'rag-verify-exports'
        self.checkout.mkdir()
        self.exports.mkdir()
        self.block = guard_block()

    def guard(self, config, port='8081', raw=None, files=None):
        path = self.dir / 'config.json'
        path.write_text(json.dumps(config))
        extra = []
        if raw is not None:
            # The configuration read without env resolution (#156), as stack.sh passes it.
            unresolved = self.dir / 'config-raw.json'
            unresolved.write_text(json.dumps(raw))
            extra = [str(self.checkout), 'default', '', str(unresolved)]
            if files is not None:
                # COMPOSE_FILE, as stack.sh passes it (#1144).
                extra.append(':'.join(str(f) for f in files))
        return subprocess.run(['python3', '-c', self.block, str(self.checkout), str(self.exports), port, str(path),
                               *extra], capture_output=True, text=True)

    def test_env_file_is_refused(self):
        # #156: compose merges env_file into environment, so the guard reads it from
        # the configuration without env resolution and refuses it in any form.
        config = passing_config(self.checkout, self.exports)
        result = self.guard(config, raw=config)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for entries in ([{'path': '/x/.env'}], [{'path': '/x/.env', 'required': False}], '/x/.env'):
            with self.subTest(env_file=entries):
                raw = passing_config(self.checkout, self.exports)
                raw['services']['api']['env_file'] = entries
                result = self.guard(config, raw=raw)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("(l) service 'api' loads env_file ['/x/.env']", result.stdout)

    def test_a_top_level_include_is_refused(self):
        # #1144: compose applies an include, with its own env_file, before it prints
        # the configuration, so the guard reads the compose files. Compose v5.6.0
        # applies every spelling here.
        config = passing_config(self.checkout, self.exports)
        named, unclear = 'has a top-level include', "isn't a plainly written key"
        plain = self.dir / 'plain.yml'
        plain.write_text('services: {}\n')
        file = self.dir / 'included.yml'
        for name, text, expect in (
                ('list', 'include:\n  - path: x.yml\n    env_file: /x/.env\nservices: {}\n', named),
                ('one line', 'services: {}\ninclude: [x.yml]\n', named),
                ('space before the colon', 'include : [x.yml]\n', named),
                ('double quotes', '"include": [x.yml]\n', named),
                ('single quotes', "'include': [x.yml]\n", named),
                ('indented document', '# c\n  services: {}\n  include: [x.yml]\n', named),
                ('second document', 'services: {}\n--- # c\ninclude: [x.yml]\n', named),
                ('indented second document', 'services: {}\n---\n  include: [x.yml]\n', named),
                ('byte order mark', '\ufeffinclude: [x.yml]\n', named),
                ('merge key', 'x-a: &a\n  include: [x.yml]\n<<: *a\n', unclear),
                ('explicit key', '? include\n: [x.yml]\n', unclear),
                ('escaped name', '"incl\\u0075de": [x.yml]\n', unclear),
                ('flow style', '{include: [x.yml]}\n', unclear),
                ('flow style on the marker', '--- {include: [x.yml]}\n', unclear),
                ('tag', '!!map\ninclude: [x.yml]\n', unclear)):
            for files in ([file, plain], [plain, file]):
                with self.subTest(case=name, first=files[0].name):
                    file.write_text(text, encoding='utf-8')
                    result = self.guard(config, raw=config, files=files)
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertEqual(result.stdout.count('(m) '), 1, result.stdout)
                    self.assertIn(f"(m) compose file '{file}'", result.stdout)
                    self.assertIn(expect, result.stdout)

    def test_an_include_that_is_not_a_top_level_key_passes(self):
        # #1144: and so does every compose file of the repository.
        config = passing_config(self.checkout, self.exports)
        file = self.dir / 'lookalikes.yml'
        file.write_text('# include: [x.yml]\n\nx-include: 1\ninclude.d: 1\n"services":\n  # include:\n  include:\n'
                        '    image: a\n    labels:\n    - include: b\n    command: |\n      include: [x.yml]\n'
                        '---\n  services:\n    include: {image: b}\n...\n')
        repository = sorted(ROOT.glob('docker-compose*.yml'))
        self.assertTrue(repository)
        result = self.guard(config, raw=config, files=[file, *repository])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_compose_file_that_cannot_be_read_stops_the_check(self):
        config = passing_config(self.checkout, self.exports)
        result = self.guard(config, raw=config, files=[self.dir / 'missing.yml'])
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_dotenv_that_resolves_outside_the_checkout_is_refused(self):
        # #1144: compose loads the checkout's .env, so a link out of it feeds a host file in.
        config = passing_config(self.checkout, self.exports)
        dotenv = self.checkout / '.env'
        (self.dir / 'outside.env').write_text('A=1\n')
        (self.checkout / 'inside.env').write_text('A=1\n')
        for name, target, refused in (('outside', self.dir / 'outside.env', True),
                                      ('relative', '../outside.env', True),
                                      ('missing outside', self.dir / 'missing.env', True),
                                      ('inside', 'inside.env', False),
                                      ('regular file', None, False)):
            with self.subTest(case=name):
                if dotenv.is_symlink():
                    dotenv.unlink()
                if target is None:
                    dotenv.write_text('A=1\n')
                else:
                    dotenv.symlink_to(target)
                result = self.guard(config)
                self.assertEqual(result.returncode, 2 if refused else 0, result.stdout + result.stderr)
                if refused:
                    self.assertIn(f"(n) the checkout's .env resolves to '{os.path.realpath(dotenv)}'", result.stdout)

    def test_verify_configuration_passes(self):
        result = self.guard(passing_config(self.checkout, self.exports))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def variants(self):
        def mutate(change):
            config = passing_config(self.checkout, self.exports)
            change(config)
            return config
        S = lambda c: c['services']
        return [
            ('a', 'live volume name', mutate(lambda c: c['volumes']['weaviate_data'].update(name='rag-docker_weaviate_data'))),
            ('a', 'other external volume', mutate(lambda c: c['volumes']['rag_sources'].update(external=True))),
            ('a', 'driver_opts bind', mutate(lambda c: c['volumes']['rag_sources'].update(driver_opts={'type': 'none', 'o': 'bind', 'device': '/Users'}))),
            ('a', 'model volume not external', mutate(lambda c: c['volumes']['ollama_models'].pop('external'))),
            ('b', 'live api image', mutate(lambda c: S(c)['api'].update(image='rag-docker-api:latest'))),
            ('b', 'live image on another service', mutate(lambda c: S(c)['weaviate'].update(image='rag-docker-weaviate:latest'))),
            ('c', 'second port', mutate(lambda c: S(c)['proxy']['ports'].append({'host_ip': '127.0.0.1', 'target': 443, 'published': '8443', 'protocol': 'tcp'}))),
            ('c', 'all interfaces', mutate(lambda c: S(c)['proxy']['ports'][0].update(host_ip='0.0.0.0'))),
            ('c', 'live port', mutate(lambda c: S(c)['proxy']['ports'][0].update(published='8080'))),
            ('c', 'api publishes', mutate(lambda c: S(c)['api'].update(ports=[{'host_ip': '127.0.0.1', 'target': 8000, 'published': '8081', 'protocol': 'tcp'}]))),
            ('d', 'bind outside the checkout', mutate(lambda c: S(c)['ui'].update(volumes=[{'type': 'bind', 'source': '/Users/x/elsewhere', 'target': '/x'}]))),
            ('e', 'docker socket', mutate(lambda c: S(c)['ui'].update(volumes=[{'type': 'bind', 'source': '/var/run/docker.sock', 'target': '/var/run/docker.sock'}]))),
            ('f', 'checkout exports', mutate(lambda c: S(c)['api']['volumes'][2].update(source=str(self.checkout / 'exports')))),
            ('f', 'exports not mounted', mutate(lambda c: S(c)['api']['volumes'].pop(2))),
        ] + self.allow_list_variants(mutate, S)

    def allow_list_variants(self, mutate, S):
        """#154: one adverse variant per allow-list rule."""
        checkout = str(self.checkout)
        built = lambda image=None: dict({'build': {'context': checkout + '/extra', 'dockerfile': 'Dockerfile'},
                                          'networks': {'rag-internal': None}},
                                         **({'image': image} if image else {}))
        variants = [
            # (g) top level
            ('g', 'top-level secrets', mutate(lambda c: c.update(secrets={'s': {'file': '/etc/passwd'}}))),
            ('g', 'top-level configs', mutate(lambda c: c.update(configs={'s': {'file': '/etc/passwd'}}))),
            ('g', 'extension key', mutate(lambda c: c.update({'x-foo': {}}))),
            ('g', 'another project name', mutate(lambda c: c.update(name='rag-docker'))),
            # (i) build
            ('i', 'build tags', mutate(lambda c: S(c)['api']['build'].update(tags=['rag-docker-api:latest']))),
            ('i', 'build ssh', mutate(lambda c: S(c)['api']['build'].update(ssh=['default']))),
            ('i', 'build secrets', mutate(lambda c: S(c)['api']['build'].update(secrets=['s']))),
            ('i', 'build additional_contexts', mutate(lambda c: S(c)['api']['build'].update(additional_contexts={'x': '/etc'}))),
            ('i', 'build args', mutate(lambda c: S(c)['api']['build'].update(args={'A': '1'}))),
            ('i', 'context outside the checkout', mutate(lambda c: S(c)['api']['build'].update(context='/elsewhere'))),
            ('i', 'relative context', mutate(lambda c: S(c)['api']['build'].update(context='api'))),
            ('i', 'url context', mutate(lambda c: S(c)['api']['build'].update(context='https://github.com/x/y.git'))),
            ('i', 'dockerfile outside the checkout', mutate(lambda c: S(c)['api']['build'].update(dockerfile='/etc/Dockerfile'))),
            # (b) images
            ('b', 'registry-qualified live image', mutate(lambda c: S(c)['weaviate'].update(image='docker.io/library/rag-docker-weaviate:latest'))),
            ('b', 'registry-qualified live api', mutate(lambda c: S(c)['api'].update(image='docker.io/library/rag-docker-api:latest'))),
            ('b', 'built proxy with a live third-party tag', mutate(lambda c: S(c)['proxy'].update(build={'context': checkout + '/proxy', 'dockerfile': 'Dockerfile'}))),
            ('b', 'built service with another verify name', mutate(lambda c: S(c).update(extra=built('rag-verify-other:latest')))),
            # (j) networks
            ('j', 'external network', mutate(lambda c: c['networks']['rag-internal'].update(external=True))),
            ('j', 'live network name', mutate(lambda c: c['networks']['rag-internal'].update(name='rag-docker_rag-internal'))),
            ('j', 'network driver_opts', mutate(lambda c: c['networks']['rag-internal'].update(driver_opts={'a': 'b'}))),
            ('j', 'another driver', mutate(lambda c: c['networks']['rag-internal'].update(driver='overlay'))),
            ('j', 'undeclared service network', mutate(lambda c: S(c)['api'].update(networks={'rag-internal': None, 'live': None}))),
            ('j', 'network options', mutate(lambda c: S(c)['api'].update(networks={'rag-internal': {'aliases': ['x']}}))),
            # (a) volumes
            ('a', 'volume driver', mutate(lambda c: c['volumes']['rag_sources'].update(driver='local'))),
            # (d) mounts and binds
            ('d', 'tmpfs mount', mutate(lambda c: S(c)['ui'].update(volumes=[{'type': 'tmpfs', 'target': '/t'}]))),
            ('d', 'read-write bind inside the checkout', mutate(lambda c: S(c)['ui'].update(volumes=[{'type': 'bind', 'source': checkout + '/ui', 'target': '/x'}]))),
            ('d', 'bind of the checkout exports', mutate(lambda c: S(c)['ui'].update(volumes=[{'type': 'bind', 'source': checkout + '/exports', 'target': '/x', 'read_only': True}]))),
            ('d', 'bind of the checkout root', mutate(lambda c: S(c)['ui'].update(volumes=[{'type': 'bind', 'source': checkout, 'target': '/x', 'read_only': True}]))),
            ('d', 'bind propagation', mutate(lambda c: S(c)['proxy']['volumes'][0].update(bind={'propagation': 'rshared'}))),
            ('d', 'volume options', mutate(lambda c: S(c)['weaviate']['volumes'][0].update(volume={'nocopy': True}))),
            ('d', 'bind of the verify exports by another service', mutate(lambda c: S(c)['ui'].update(volumes=[{'type': 'bind', 'source': str(self.exports), 'target': '/x', 'read_only': True}]))),
        ]
        # (h) service keys outside the base file's
        for key, value in [('volumes_from', ['container:rag-docker-weaviate-1']),
                           ('network_mode', 'host'), ('network_mode', 'container:rag-docker-weaviate-1'),
                           ('privileged', True), ('cap_add', ['SYS_ADMIN']), ('devices', ['/dev/kmsg']),
                           ('pid', 'host'), ('ipc', 'host'), ('security_opt', ['seccomp=unconfined']),
                           ('userns_mode', 'host'), ('secrets', ['s']), ('configs', ['s']),
                           ('deploy', {'resources': {}}), ('pull_policy', 'always'),
                           ('container_name', 'rag-docker-api-1')]:
            variants.append(('h', f'{key}: {value}', mutate(lambda c, k=key, v=value: S(c)['api'].update({k: v}))))
        return variants

    def test_allowed_extra_built_services_pass(self):
        # #154 (S24): a service other than api/ui may build, with its own
        # rag-verify-<service> name or none (compose then names it so).
        for image in (None, 'rag-verify-extra:latest', 'rag-verify-extra'):
            with self.subTest(image=image):
                config = passing_config(self.checkout, self.exports)
                service = {'build': {'context': str(self.checkout / 'extra'), 'dockerfile': 'Dockerfile'},
                           'networks': {'rag-internal': None}}
                if image:
                    service['image'] = image
                config['services']['extra'] = service
                result = self.guard(config)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_each_rule_refuses_its_adverse_variant(self):
        for rule, name, config in self.variants():
            with self.subTest(rule=rule, variant=name):
                result = self.guard(config)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(f'({rule})', result.stdout + result.stderr)

    def test_port_must_match(self):
        result = self.guard(passing_config(self.checkout, self.exports, port='8082'))
        self.assertEqual(result.returncode, 2)

    def guard_lan(self, config, port='8081'):
        path = self.dir / 'config.json'
        path.write_text(json.dumps(config))
        return subprocess.run(['python3', '-c', self.block, str(self.checkout), str(self.exports), port, str(path),
                               str(self.checkout), 'lan'], capture_output=True, text=True)

    def test_lan_mode_wants_tls_on_loopback(self):
        # #26: in LAN mode rule (c) wants exactly proxy:127.0.0.1:<port>->443/tcp;
        # every other rule still applies, tls-init included.
        result = self.guard_lan(lan_config(self.checkout, self.exports))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = self.guard_lan(passing_config(self.checkout, self.exports))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('->443/tcp', result.stdout)
        result = self.guard(lan_config(self.checkout, self.exports))
        self.assertEqual(result.returncode, 2, 'the default rule (c) must refuse the LAN publication')

    def test_lan_mode_refuses_other_publications(self):
        def mutate(change):
            config = lan_config(self.checkout, self.exports)
            change(config)
            return config
        P = lambda c: c['services']['proxy']['ports']
        variants = [
            ('all interfaces', mutate(lambda c: P(c)[0].update(host_ip='0.0.0.0'))),
            ('no host address', mutate(lambda c: P(c)[0].pop('host_ip'))),
            ('port 80 beside it', mutate(lambda c: P(c).append({'host_ip': '127.0.0.1', 'target': 80,
                                                                'published': '8082', 'protocol': 'tcp'}))),
            ('a second port', mutate(lambda c: P(c).append({'host_ip': '127.0.0.1', 'target': 443,
                                                            'published': '8443', 'protocol': 'tcp'}))),
            ('the live port', mutate(lambda c: P(c)[0].update(published='8080'))),
            ('the override port', mutate(lambda c: P(c)[0].update(published='443'))),
            ('tls-init publishes', mutate(lambda c: c['services']['tls-init'].update(
                ports=[{'host_ip': '127.0.0.1', 'target': 443, 'published': '8081', 'protocol': 'tcp'}]))),
        ]
        for name, config in variants:
            with self.subTest(variant=name):
                result = self.guard_lan(config)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn('(c)', result.stdout)
        live = mutate(lambda c: c['services']['tls-init'].update(image='rag-docker-api:latest'))
        result = self.guard_lan(live)
        self.assertEqual(result.returncode, 2)
        self.assertIn('(b)', result.stdout)


class LiveGuardTests(unittest.TestCase):
    """S18 and S36: suites and all.sh refuse the live stack unless RAG_VERIFY_LIVE=1."""

    def setUp(self):
        self.box = Sandbox(self)

    def assert_refused(self, result):
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('live rag-docker stack', result.stdout + result.stderr)
        self.assertEqual(self.box.calls(), [], 'no docker or curl call may come before the refusal')

    def test_live_project_is_refused(self):
        for script in ('all.sh', '02_ingest.sh', '25_weaviate_upgrade.sh', '26_external_ollama.sh'):
            with self.subTest(script=script):
                self.assert_refused(self.box.run(['bash', str(VERIFY / script)],
                                                 COMPOSE_PROJECT_NAME='rag-docker', RAG_API='http://localhost:9/api'))

    def test_live_port_is_refused(self):
        for script in ('all.sh', '02_ingest.sh', '25_weaviate_upgrade.sh', '26_external_ollama.sh'):
            with self.subTest(script=script):
                self.assert_refused(self.box.run(['bash', str(VERIFY / script)],
                                                 COMPOSE_PROJECT_NAME='rag-verify', RAG_API='http://localhost:8080/api'))
                self.assert_refused(self.box.run(['bash', str(VERIFY / script)],
                                                 COMPOSE_PROJECT_NAME='rag-verify'))

    def test_verify_target_passes_the_guard(self):
        result = self.box.run(['bash', str(VERIFY / 'all.sh')],
                              COMPOSE_PROJECT_NAME='rag-verify', RAG_API='http://localhost:9/api')
        self.assertEqual(result.returncode, 2)
        self.assertNotIn('live rag-docker stack', result.stdout + result.stderr)
        self.assertIn('No healthy API', result.stdout)
        result = self.box.run(['bash', str(VERIFY / '02_ingest.sh')],
                              COMPOSE_PROJECT_NAME='rag-verify', RAG_API='http://localhost:9/api')
        self.assertEqual(result.returncode, 2)
        self.assertIn('Cannot reach a healthy API', result.stdout)

    def test_opt_in_warns_and_continues(self):
        result = self.box.run(['bash', str(VERIFY / 'all.sh')], COMPOSE_PROJECT_NAME='rag-docker',
                              RAG_API='http://localhost:9/api', RAG_VERIFY_LIVE='1')
        self.assertIn('warning', result.stderr.lower())
        self.assertIn('No healthy API', result.stdout)

    def test_folder_name_is_normalised_when_no_project_is_set(self):
        checkout = self.box.root / 'Rag-Docker'
        shutil.copytree(VERIFY, checkout / 'scripts/verify')
        result = self.box.run(['bash', str(checkout / 'scripts/verify/all.sh')], RAG_API='http://localhost:9/api')
        self.assert_refused(result)

    def test_dotenv_project_name_is_live(self):
        # #154 (S15): compose reads COMPOSE_PROJECT_NAME from the checkout's
        # .env (optionally after `export `, the last line wins, quotes removed).
        checkout = self.box.root / 'other'
        shutil.copytree(VERIFY, checkout / 'scripts/verify')
        (checkout / '.env').write_text('COMPOSE_PROJECT_NAME=something-else\n'
                                       'export COMPOSE_PROJECT_NAME="rag-docker"\n')
        result = self.box.run(['bash', str(checkout / 'scripts/verify/all.sh')], RAG_API='http://localhost:9/api')
        self.assert_refused(result)

    def test_leading_underscore_is_stripped(self):
        # #154 (S15): compose strips leading `-` and `_` from the folder name.
        checkout = self.box.root / '_rag-docker'
        shutil.copytree(VERIFY, checkout / 'scripts/verify')
        result = self.box.run(['bash', str(checkout / 'scripts/verify/all.sh')], RAG_API='http://localhost:9/api')
        self.assert_refused(result)

    def test_helpers_outside_suites_are_not_guarded(self):
        result = self.box.run(['bash', '-c', f'. "{VERIFY}/lib.sh"; echo sourced-ok'],
                              COMPOSE_PROJECT_NAME='rag-docker')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('sourced-ok', result.stdout)


class RestartGuardTests(unittest.TestCase):
    """S19 and D1: restarts never reach rag-docker, whatever RAG_VERIFY_LIVE says."""

    def reason(self, **env):
        box = Sandbox(self)
        result = box.run(['bash', '-c', f'. "{VERIFY}/lib.sh"; restart_refusal_reason'], **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_refusals(self):
        self.assertTrue(self.reason())
        self.assertTrue(self.reason(COMPOSE_PROJECT_NAME='rag-docker'))
        self.assertTrue(self.reason(COMPOSE_PROJECT_NAME='rag-docker', RAG_VERIFY_LIVE='1'))
        self.assertEqual(self.reason(COMPOSE_PROJECT_NAME='rag-verify'), '')

    def test_every_restart_section_asks_first(self):
        for name in ('01_infrastructure.sh', '02_ingest.sh', '03_query.sh', '04_goldstandard.sh', '05_transfer.sh',
                     '16_api_paths.sh', '17_auth.sh', '19_audit.sh'):
            with self.subTest(suite=name):
                text = (VERIFY / name).read_text()
                block = text[text.index('if [ "${RAG_ALLOW_RESTART:-0}" = "1" ]'):]
                ask = block.index('restart_refusal_reason')
                acts = [m.start() for m in re.finditer(r'docker compose[^\n]*(restart|down|up -d)', block)]
                self.assertTrue(acts, 'restart command not found')
                self.assertLess(ask, min(acts))
        self.assertNotIn('COMPOSE_PROJECT_NAME:-rag-docker', (VERIFY / '01_infrastructure.sh').read_text())

    def removal(self, **env):
        box = Sandbox(self)
        result = box.run(['bash', '-c', f'. "{VERIFY}/lib.sh"; volume_removal_refusal_reason'], **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_volume_removal_refusals(self):
        # #465: `down -v` runs only on rag-verify with the overlay in COMPOSE_FILE.
        both = '/c/docker-compose.yml:/h/docker-compose.verify.yml'
        refused = {
            'project unset': dict(COMPOSE_FILE=both),
            'rag-docker': dict(COMPOSE_PROJECT_NAME='rag-docker', COMPOSE_FILE=both),
            'rag-docker, RAG_VERIFY_LIVE=1': dict(COMPOSE_PROJECT_NAME='rag-docker', COMPOSE_FILE=both,
                                                  RAG_VERIFY_LIVE='1'),
            'another project': dict(COMPOSE_PROJECT_NAME='my-rag', COMPOSE_FILE=both),
            'RAG-VERIFY': dict(COMPOSE_PROJECT_NAME='RAG-VERIFY', COMPOSE_FILE=both),
            'COMPOSE_FILE unset': dict(COMPOSE_PROJECT_NAME='rag-verify'),
            'COMPOSE_FILE empty': dict(COMPOSE_PROJECT_NAME='rag-verify', COMPOSE_FILE=''),
            'base file only': dict(COMPOSE_PROJECT_NAME='rag-verify', COMPOSE_FILE='/c/docker-compose.yml'),
            'look-alike suffix': dict(COMPOSE_PROJECT_NAME='rag-verify',
                                      COMPOSE_FILE='/c/docker-compose.yml:/h/docker-compose.verify.yml.bak'),
            'look-alike prefix': dict(COMPOSE_PROJECT_NAME='rag-verify',
                                      COMPOSE_FILE='/c/docker-compose.yml:/h/my-docker-compose.verify.yml'),
            'overlay as a folder': dict(COMPOSE_PROJECT_NAME='rag-verify',
                                        COMPOSE_FILE='/h/docker-compose.verify.yml/x.yml'),
            'other separator': dict(COMPOSE_PROJECT_NAME='rag-verify', COMPOSE_PATH_SEPARATOR=';',
                                    COMPOSE_FILE='/c:/docker-compose.verify.yml.d;/c/docker-compose.yml'),
            # Only honouring COMPOSE_PATH_SEPARATOR refuses this: split on ':', it would count.
            'overlay behind the default separator': dict(COMPOSE_PROJECT_NAME='rag-verify',
                                                         COMPOSE_PATH_SEPARATOR=';',
                                                         COMPOSE_FILE='/h/docker-compose.verify.yml:/c/docker-compose.yml'),
        }
        for case, env in refused.items():
            with self.subTest(case=case):
                reason = self.removal(**env)
                self.assertTrue(reason)
                if env.get('COMPOSE_PROJECT_NAME') != 'rag-docker':
                    self.assertIn('stack.sh', reason)
        self.assertEqual(self.removal(COMPOSE_PROJECT_NAME='rag-verify', COMPOSE_FILE=both), '')
        self.assertEqual(self.removal(COMPOSE_PROJECT_NAME='rag-verify',
                                      COMPOSE_FILE='/h/docker-compose.verify.yml'), '')
        self.assertEqual(self.removal(COMPOSE_PROJECT_NAME='rag-verify', COMPOSE_PATH_SEPARATOR=';',
                                      COMPOSE_FILE='/c/docker-compose.yml;/h/docker-compose.verify.yml'), '')
        # Only honouring COMPOSE_PATH_SEPARATOR passes this: split on ':', the last name is the base file.
        self.assertEqual(self.removal(COMPOSE_PROJECT_NAME='rag-verify', COMPOSE_PATH_SEPARATOR=';',
                                      COMPOSE_FILE='/h/docker-compose.verify.yml;/c/docker-compose.yml'), '')

    def test_api_paths_asks_before_removing_volumes(self):
        # #465: the first-start check asks the volume guard before `down -v`.
        text = (VERIFY / '16_api_paths.sh').read_text()
        down_v = [m.start() for m in re.finditer(r'docker compose[^\n]*down -v', text)]
        self.assertEqual(len(down_v), 1)
        ask = text.find('$(volume_removal_refusal_reason)')
        self.assertNotEqual(ask, -1, 'the volume guard is not asked')
        self.assertLess(ask, down_v[0])

    def test_infrastructure_checks_the_limit_before_restarting(self):
        # #130: an invalid RAG_RESTART_LIMIT_S fails the check and restarts nothing.
        text = (VERIFY / '01_infrastructure.sh').read_text()
        block = text[text.index('if [ "${RAG_ALLOW_RESTART:-0}" = "1" ]'):]
        down = re.search(r'docker compose[^\n]*down', block)
        self.assertIsNotNone(down, 'restart command not found')
        self.assertIn('restart_limit', block[:down.start()])


class ApiPathsFirstStartTests(unittest.TestCase):
    """#465: suite 16 removes volumes only on the verify project, run with Docker and curl stubbed."""

    BOTH = '/c/docker-compose.yml:/h/docker-compose.verify.yml'

    def run_suite(self, **env):
        box = Sandbox(self)
        # The test accounts (#25): a stand-in that logs every call and logs in no one.
        setup = box.root / 'auth_setup.py'
        (box.root / 'auth').mkdir()
        setup.write_text('import json, os, sys\n'
                         'open(os.environ["STUB_LOG"], "a").write(json.dumps(["auth_setup"] + sys.argv[1:]) + "\\n")\n'
                         'if sys.argv[1] == "login": open(sys.argv[3], "w").close()\n')
        result = box.run(['bash', str(VERIFY / '16_api_paths.sh')], STUB_CURL_CODE='200',
                         RAG_API='http://localhost:9/api', RAG_ALLOW_RESTART='1', RAG_SKIP_SLOW='1',
                         RAG_RESTART_LIMIT_S='5', RAG_AUTH_SETUP=str(setup),
                         RAG_AUTH_DIR=str(box.root / 'auth'), **env)
        compose = [call for call in box.calls() if call[:2] == ['docker', 'compose']]
        removed = [call for call in compose if 'down' in call and '-v' in call]
        restarted = [call for call in compose if 'down' in call and '-v' not in call]
        self.setups = [call for call in box.calls() if call[:1] == ['auth_setup']]
        self.assertTrue(restarted, 'the suite did not reach its restart check: ' + result.stdout + result.stderr)
        return result, removed

    def test_another_project_keeps_its_volumes(self):
        result, removed = self.run_suite(COMPOSE_PROJECT_NAME='my-rag', COMPOSE_FILE=self.BOTH)
        self.assertEqual(removed, [])
        # Not the verify project: the operator command is never allowed (#25).
        self.assertNotIn('--operator', [arg for call in self.setups for arg in call])
        self.assertRegex(result.stdout, r'FAIL\s+a first start from empty volumes[^\n]*rag-verify')

    def test_verify_project_without_the_overlay_keeps_its_volumes(self):
        result, removed = self.run_suite(COMPOSE_PROJECT_NAME='rag-verify', COMPOSE_FILE='/c/docker-compose.yml')
        self.assertEqual(removed, [])
        self.assertRegex(result.stdout, r'FAIL\s+a first start from empty volumes[^\n]*docker-compose\.verify\.yml')

    def test_verify_project_with_the_overlay_removes_them(self):
        result, removed = self.run_suite(COMPOSE_PROJECT_NAME='rag-verify', COMPOSE_FILE=self.BOTH)
        self.assertEqual([call[-2:] for call in removed], [['down', '-v']])
        # The accounts went with the volumes: the suite sets them up again (#25).
        self.assertEqual(self.setups[-2:], [['auth_setup', 'ensure', '--operator'],
                                            ['auth_setup', 'login', 'engineer', self.setups[-1][-1]]])
        self.assertIn('-p', removed[0])
        self.assertEqual(removed[0][removed[0].index('-p') + 1], 'rag-verify')


class WeaviateUpgradeGateTests(unittest.TestCase):
    """#805: suite 25 is skipped under RAG_SKIP_SLOW=1 and refused off the verify project,
    in both cases before any Docker call, run with Docker and curl stubbed."""

    BOTH = '/c/docker-compose.yml:/h/docker-compose.verify.yml'

    def run_suite(self, **env):
        box = Sandbox(self)
        setup = box.root / 'auth_setup.py'
        (box.root / 'auth').mkdir()
        setup.write_text('import json, os, sys\n'
                         'open(os.environ["STUB_LOG"], "a").write(json.dumps(["auth_setup"] + sys.argv[1:]) + "\\n")\n'
                         'if sys.argv[1] == "login": open(sys.argv[3], "w").close()\n')
        result = box.run(['bash', str(VERIFY / '25_weaviate_upgrade.sh')], STUB_CURL_CODE='200',
                         RAG_API='http://localhost:9/api', RAG_AUTH_SETUP=str(setup),
                         RAG_AUTH_DIR=str(box.root / 'auth'), **env)
        docker = [call for call in box.calls() if call[:1] == ['docker']]
        return result, docker

    def test_skipped_in_a_skip_slow_run(self):
        result, docker = self.run_suite(RAG_SKIP_SLOW='1', COMPOSE_PROJECT_NAME='rag-verify',
                                        COMPOSE_FILE=self.BOTH)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertRegex(result.stdout, r'SKIP\s+the Weaviate upgrade path[^\n]*full runs only')
        self.assertEqual(docker, [])

    def test_another_project_is_refused(self):
        result, docker = self.run_suite(RAG_SKIP_SLOW='0', COMPOSE_PROJECT_NAME='my-rag',
                                        COMPOSE_FILE=self.BOTH)
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stdout, r'FAIL\s+the Weaviate upgrade path runs only on the verify project'
                                        r'[^\n]*rag-verify')
        self.assertEqual(docker, [])

    def test_verify_project_without_the_overlay_is_refused(self):
        result, docker = self.run_suite(RAG_SKIP_SLOW='0', COMPOSE_PROJECT_NAME='rag-verify',
                                        COMPOSE_FILE='/c/docker-compose.yml')
        self.assertNotEqual(result.returncode, 0)
        self.assertRegex(result.stdout, r'FAIL\s+the Weaviate upgrade path runs only on the verify project'
                                        r'[^\n]*docker-compose\.verify\.yml')
        self.assertEqual(docker, [])


# Weaviate's measured cold start on a copy of real data, rounded up to 30s (#130).
WEAVIATE_START_PERIOD_S = 180
# The restart check's default limit: the start period plus 60s (#130).
RESTART_LIMIT_DEFAULT_S = WEAVIATE_START_PERIOD_S + 60


@unittest.skipUnless(yaml, 'needs PyYAML on the host to read docker-compose.yml')
class WeaviateHealthcheckTests(unittest.TestCase):
    """#130: compose waits out Weaviate's cold start instead of failing its dependants."""

    def test_start_period_covers_the_measured_cold_start(self):
        compose = yaml.safe_load((ROOT / 'docker-compose.yml').read_text())
        self.assertEqual(compose['services']['weaviate']['healthcheck'], {
            'test': ['CMD', 'wget', '-q', '--spider', 'http://localhost:8080/v1/.well-known/ready'],
            'interval': '10s',
            'timeout': '5s',
            'retries': 10,
            'start_period': f'{WEAVIATE_START_PERIOD_S}s',
        })


@unittest.skipUnless(yaml, 'needs PyYAML on the host to read docker-compose.yml')
class WeaviateRaftSnapshotTests(unittest.TestCase):
    """issue #178: Weaviate snapshots its Raft log often, so a start replays only a short tail."""

    def test_snapshot_settings(self):
        compose = yaml.safe_load((ROOT / 'docker-compose.yml').read_text())
        env = compose['services']['weaviate']['environment']
        self.assertEqual(env.get('RAFT_SNAPSHOT_THRESHOLD'), 128)
        self.assertEqual(env.get('RAFT_SNAPSHOT_INTERVAL'), 30)
        self.assertNotIn('RAFT_TRAILING_LOGS', env)


class RestartTimingTests(unittest.TestCase):
    """#130: a configurable restart limit, with the measured time on a pass and a fail."""

    def bash(self, script, **env):
        box = Sandbox(self)
        result = box.run(['bash', '-c', f'. "{VERIFY}/lib.sh"; {script}'], **env)
        return result

    def test_default_limit(self):
        for value in (None, ''):
            with self.subTest(value=value):
                result = self.bash('restart_limit', RAG_RESTART_LIMIT_S=value)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, str(RESTART_LIMIT_DEFAULT_S))

    def test_valid_override(self):
        for value, limit in (('45', '45'), ('007', '7'), ('999999', '999999')):
            with self.subTest(value=value):
                result = self.bash('restart_limit', RAG_RESTART_LIMIT_S=value)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, limit)

    def test_invalid_values_are_refused(self):
        for value in ('0', '000', '-5', '1.5', 'abc', '10s', ' 30', '1000000', '99999999999999999999'):
            with self.subTest(value=value):
                result = self.bash('restart_limit', RAG_RESTART_LIMIT_S=value)
                self.assertEqual(result.returncode, 1)
                self.assertIn('RAG_RESTART_LIMIT_S', result.stdout)
                self.assertIn(f"'{value}'", result.stdout)

    def test_wait_reports_seconds_once_healthy(self):
        result = self.bash('wait_healthy_timed "$(date +%s)" 30', STUB_CURL_CODE='200',
                           RAG_API='http://localhost:9/api')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, r'^[0-9]+$')
        self.assertLessEqual(int(result.stdout), 1)

    def test_wait_measures_from_the_given_start(self):
        # The time counts from `down`, not from the first poll.
        result = self.bash('wait_healthy_timed "$(( $(date +%s) - 5 ))" 30', STUB_CURL_CODE='200',
                           RAG_API='http://localhost:9/api')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(result.stdout, ('5', '6'))

    def test_wait_prints_nothing_at_the_cap(self):
        started = time.monotonic()
        result = self.bash('wait_healthy_timed "$(date +%s)" 2', STUB_CURL_CODE='000',
                           RAG_API='http://localhost:9/api')
        # A missing or failing helper also prints nothing, so check it ran and waited.
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, '')
        self.assertGreaterEqual(time.monotonic() - started, 2)

    def test_results_report_the_time(self):
        cases = (('300 143', 'PASS', 'restart reaches healthy within 300s (took 143s)'),
                 ('300 300', 'PASS', 'restart reaches healthy within 300s (took 300s)'),
                 ('300 412', 'FAIL', 'took 412s'),
                 ("300 ''", 'FAIL', 'not healthy after 600s'))
        for args, verdict, text in cases:
            with self.subTest(args=args):
                result = self.bash(f'restart_timing_check {args}')
                self.assertIn(verdict, result.stdout)
                self.assertIn(text, result.stdout)


class ExternalOllamaGuardTests(ConfigGuardTests):
    """#673, #966: in external-Ollama mode the guard allows extra_hosts and a
    network alias only on the ollama-relay, exactly as the overlay sets them,
    none on api and weaviate, and no ollama service."""

    def guard_external(self, config, port='8081'):
        path = self.dir / 'config.json'
        path.write_text(json.dumps(config))
        return subprocess.run(['python3', '-c', self.block, str(self.checkout), str(self.exports), port, str(path),
                               str(self.checkout), 'external-ollama'], capture_output=True, text=True)

    def test_the_external_configuration_passes_only_in_its_mode(self):
        for hosts in (['host.docker.internal=host-gateway'], ['host.docker.internal:host-gateway'],
                      {'host.docker.internal': 'host-gateway'}):
            with self.subTest(hosts=hosts):
                config = external_config(self.checkout, self.exports)
                config['services']['ollama-relay']['extra_hosts'] = hosts
                result = self.guard_external(config)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for image in ('docker.io/library/nginx:1.29-alpine', 'nginx:1.29-alpine'):
            with self.subTest(image=image):
                config = external_config(self.checkout, self.exports)
                config['services']['ollama-relay']['image'] = image
                result = self.guard_external(config)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = self.guard(external_config(self.checkout, self.exports))
        self.assertEqual(result.returncode, 2, 'the default mode must refuse the relay\'s extra_hosts and alias')
        self.assertIn("(h) service 'ollama-relay' uses keys not allowed: extra_hosts", result.stdout)
        self.assertIn("(j) service 'ollama-relay' sets options on network 'rag-internal'", result.stdout)

    def test_its_adverse_variants_are_refused(self):
        def mutate(change):
            config = external_config(self.checkout, self.exports)
            change(config)
            return config
        S = lambda c: c['services']
        R = lambda c: c['services']['ollama-relay']
        variants = [
            ('k', 'the old extra_hosts on the api', mutate(lambda c: S(c)['api'].update(extra_hosts=['ollama=host-gateway']))),
            ('k', 'the old extra_hosts on weaviate', mutate(lambda c: S(c)['weaviate'].update(extra_hosts=['ollama=host-gateway']))),
            ('h', 'extra_hosts on the api', mutate(lambda c: S(c)['api'].update(extra_hosts=['ollama=host-gateway']))),
            ('k', 'the relay at another address', mutate(lambda c: R(c).update(extra_hosts=['host.docker.internal=192.168.1.5']))),
            ('k', 'the relay naming the live stack', mutate(lambda c: R(c).update(extra_hosts=['rag-docker-api-1=host-gateway']))),
            ('k', 'the relay with a second entry', mutate(lambda c: R(c).update(
                extra_hosts=['host.docker.internal=host-gateway', 'x=host-gateway']))),
            ('k', 'the relay with a mapping of another name', mutate(lambda c: R(c).update(extra_hosts={'other': 'host-gateway'}))),
            ('k', 'the relay with no extra_hosts', mutate(lambda c: R(c).pop('extra_hosts'))),
            ('k', 'the relay on another image', mutate(lambda c: R(c).update(image='nginx:latest'))),
            ('k', 'the relay on the live image', mutate(lambda c: R(c).update(image='rag-docker-api:latest'))),
            ('k', 'the relay under another alias', mutate(lambda c: R(c).update(networks={'rag-internal': {'aliases': ['weaviate']}}))),
            ('k', 'the relay with a second alias', mutate(lambda c: R(c).update(
                networks={'rag-internal': {'aliases': ['ollama', 'api']}}))),
            ('j', 'the relay with other network options', mutate(lambda c: R(c).update(
                networks={'rag-internal': {'aliases': ['ollama'], 'ipv4_address': '172.30.0.9'}}))),
            ('k', 'the relay without its alias', mutate(lambda c: R(c).update(networks={'rag-internal': None}))),
            ('j', 'the alias on another service', mutate(lambda c: S(c)['api'].update(
                networks={'rag-internal': {'aliases': ['ollama']}}))),
            ('c', 'a published relay port', mutate(lambda c: R(c).update(
                ports=[{'host_ip': '127.0.0.1', 'target': 11434, 'published': '11434', 'protocol': 'tcp'}]))),
            ('d', 'a read-write relay bind', mutate(lambda c: R(c)['volumes'][0].update(read_only=False))),
            ('h', 'network_mode on the relay', mutate(lambda c: R(c).update(network_mode='host'))),
            ('h', 'extra_hosts on the ui', mutate(lambda c: S(c)['ui'].update(extra_hosts=['ollama=host-gateway']))),
            ('h', 'extra_hosts on the proxy', mutate(lambda c: S(c)['proxy'].update(extra_hosts=['ollama=host-gateway']))),
            ('h', 'network_mode host', mutate(lambda c: S(c)['api'].update(network_mode='host'))),
            ('k', 'the ollama service still there', mutate(lambda c: S(c).update(
                ollama=passing_config(self.checkout, self.exports)['services']['ollama']))),
            ('c', 'a published Ollama port', mutate(lambda c: S(c)['weaviate'].update(
                ports=[{'host_ip': '127.0.0.1', 'target': 11434, 'published': '11434', 'protocol': 'tcp'}]))),
        ]
        for rule, name, config in variants:
            with self.subTest(rule=rule, variant=name):
                result = self.guard_external(config)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn('({})'.format(rule), result.stdout + result.stderr)


class RegenerationRetryTests(unittest.TestCase):
    """RD-260: suite 04's regeneration retry, run on the host with curl scripted.

    Only 502 PAIR_GENERATION_FAILED is tried again, 3 attempts at most (#483),
    and a pass after a retry says so in the log.
    """

    FAILED = (502, '{"error":{"code":"PAIR_GENERATION_FAILED"}}')
    OK = (200, '{"pair_id":"p_1","question":"q"}')

    def run_helper(self, answers):
        box = Sandbox(self)
        script = box.root / 'answers'
        script.write_text(''.join(f'{code}\t{body}\n' for code, body in answers))
        calls = box.root / 'calls'
        answer = box.root / 'answer.json'
        stubs = textwrap.dedent(r"""
            _rag_require_lock_owner() { echo lock >> "$CALLS"; }
            curl() {
              local out="" prev="" a line
              for a in "$@"; do [ "$prev" = -o ] && out="$a"; prev="$a"; done
              printf 'curl' >> "$CALLS"; printf '\x1f%s' "$@" >> "$CALLS"; echo >> "$CALLS"
              line=$(sed -n "$(grep -c '^curl' "$CALLS")p" "$ANSWERS")
              printf '%s' "${line#*$'\t'}" > "$out"
              printf '%s' "${line%%$'\t'*}"
            }
        """)
        result = box.run(['bash', '-c', f'. "{VERIFY}/lib.sh"\n{stubs}\n'
                          'regeneration_retry_check regen gs_1 p_1 "$ANSWER"; echo "PASS=$PASS FAIL=$FAIL"'],
                         RAG_API='http://localhost:9/api', CALLS=str(calls), ANSWERS=str(script),
                         ANSWER=str(answer))
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = calls.read_text().splitlines() if calls.exists() else []
        requests = [line.split('\x1f')[1:] for line in lines if line.startswith('curl')]
        return result.stdout, lines, requests, answer.read_text() if answer.exists() else None

    def test_first_attempt_pass(self):
        out, _, requests, _ = self.run_helper([self.OK])
        self.assertEqual(len(requests), 1)
        self.assertIn('PASS  regen\n', out)
        self.assertIn('PASS=1 FAIL=0', out)
        self.assertNotIn('passed on attempt', out)

    def test_pass_after_retry_is_logged(self):
        out, _, requests, _ = self.run_helper([self.FAILED, self.OK])
        self.assertEqual(len(requests), 2)
        self.assertIn('PASS  regen\n      passed on attempt 2 of 3; retried: attempt 1 HTTP 502 '
                      'PAIR_GENERATION_FAILED\n', out)
        self.assertIn('PASS=1 FAIL=0', out)
        out, _, requests, _ = self.run_helper([self.FAILED, self.FAILED, self.OK])
        self.assertEqual(len(requests), 3)
        self.assertIn('      passed on attempt 3 of 3; retried: attempt 1 HTTP 502 PAIR_GENERATION_FAILED, '
                      'attempt 2 HTTP 502 PAIR_GENERATION_FAILED\n', out)

    def test_other_answers_stop_at_once(self):
        for code, error in ((409, 'GENERATION_IN_PROGRESS'), (504, 'PAIR_GENERATION_TIMEOUT'),
                            (502, 'OTHER_FAILURE')):
            with self.subTest(code=code, error=error):
                body = json.dumps({'error': {'code': error}})
                out, _, requests, _ = self.run_helper([(code, body), self.OK])
                self.assertEqual(len(requests), 1)
                self.assertIn(f'FAIL  regen  — HTTP {code} {error} after 1 attempt(s)', out)
                self.assertIn('PASS=0 FAIL=1', out)
                self.assertNotIn('passed on attempt', out)

    def test_three_attempts_at_most(self):
        out, _, requests, _ = self.run_helper([self.FAILED] * 4 + [self.OK])
        self.assertEqual(len(requests), 3)
        self.assertIn('FAIL  regen  — HTTP 502 PAIR_GENERATION_FAILED after 3 attempt(s)', out)
        self.assertNotIn('passed on attempt', out)

    def test_lock_checked_and_request_kept(self):
        _, lines, requests, _ = self.run_helper([self.FAILED, self.OK])
        self.assertEqual([line.split('\x1f')[0] for line in lines], ['lock', 'curl', 'lock', 'curl'])
        for args in requests:
            with self.subTest(args=args):
                self.assertEqual(args[args.index('-m') + 1], '1920')
                self.assertTrue(args[args.index('-o') + 1].endswith('/answer.json'))
                self.assertIn('http://localhost:9/api/goldstandard/regenerate', args)
                self.assertEqual(args[args.index('-X') + 1], 'POST')
                self.assertEqual(json.loads(args[args.index('-d') + 1]), {'session_id': 'gs_1', 'pair_id': 'p_1'})

    def test_answer_file_holds_last_answer(self):
        _, _, _, answer = self.run_helper([self.FAILED, self.OK])
        self.assertEqual(answer, self.OK[1])


class StackArgumentTests(unittest.TestCase):
    """S7 and S8: bad arguments are refused before any Docker command."""

    def test_refusals_before_docker(self):
        # A pin file outside the checkout, for the --telemetry-pin cases (#532).
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        pin = str(Path(folder.name) / 'pin.json')
        Path(pin).write_text('{}')
        link = str(Path(folder.name) / 'link.json')
        os.symlink(ROOT / 'telemetry/image.json', link)
        cases = [
            (['up'], {'RAG_VERIFY_PORT': '8080'}),
            (['up'], {'RAG_VERIFY_PORT': 'abc'}),
            (['up'], {'RAG_VERIFY_PORT': '80'}),
            (['up'], {'RAG_VERIFY_PORT': '70000'}),
            (['run'], {'RAG_VERIFY_PORT': '08080'}),
            (['up', '--checkout', '/nonexistent'], {}),
            (['up', '--checkout'], {}),
            (['down', '--pull'], {}),
            (['run', '--pull'], {}),
            (['up', '--pull'], {}),  # #156: no longer an option
            (['down', '--lan'], {}),
            (['run', '--lan', '--telemetry'], {}),
            (['up', '--telemetry', '--lan'], {}),
            (['run', '--telemetry-pin', pin], {}),
            (['up', '--telemetry-pin', pin], {}),
            (['down', '--telemetry-pin', pin], {}),
            (['run', '--telemetry', '--telemetry-pin'], {}),
            (['run', '--telemetry', '--telemetry-pin', '/nonexistent/pin.json'], {}),
            (['run', '--lan', '--telemetry-pin', pin], {}),
            (['run', '--telemetry', '--telemetry-pin', str(ROOT / 'telemetry/image.json')], {}),
            (['up', '--telemetry', '--telemetry-pin', str(ROOT / 'telemetry')], {}),
            # Written by the testing reviewer: a symlink outside the checkout that
            # resolves into it is refused too.
            (['run', '--telemetry', '--telemetry-pin', link], {}),
            (['telemetry-mode', '--telemetry', '--telemetry-pin', pin], {'RAG_VERIFY_LOCK_HELD': '1'}),
            # Query-only mode (#670): its own option, never with --lan or --telemetry; its
            # switch only under an inherited lock of a --query-only run, with a package name.
            (['down', '--query-only'], {}),
            (['run', '--query-only', '--lan'], {}),
            (['up', '--telemetry', '--query-only'], {}),
            (['run', '--package', 'ragpkg-a.tar.gz'], {}),
            (['query-only-mode', '--package', 'ragpkg-a.tar.gz'], {}),
            (['query-only-mode', '--package', 'ragpkg-a.tar.gz'], {'RAG_VERIFY_LOCK_HELD': '1'}),
            (['query-only-mode', '--package', '../ragpkg-a.tar.gz'],
             {'RAG_VERIFY_LOCK_HELD': '1', 'RAG_VERIFY_QUERY_ONLY': '1'}),
            (['query-only-mode', '--package', 'notes.txt'],
             {'RAG_VERIFY_LOCK_HELD': '1', 'RAG_VERIFY_QUERY_ONLY': '1'}),
            (['query-only-mode'], {'RAG_VERIFY_LOCK_HELD': '1', 'RAG_VERIFY_QUERY_ONLY': '1'}),
            # External-Ollama mode (#673): its own option, on up and run only, alone.
            (['down', '--external-ollama'], {}),
            (['run', '--external-ollama', '--lan'], {}),
            (['up', '--telemetry', '--external-ollama'], {}),
            (['run', '--query-only', '--external-ollama'], {}),
            # #954: the native Ollama's port is a port number, checked before any
            # Docker or curl call; `all` is the one suite name of run --external-ollama.
            *[(['up', '--external-ollama'], {'RAG_VERIFY_OLLAMA_PORT': value})
              for value in ('abc', '0', '70000', '+11435', '123456', '11 435')],
            # #959: never 8080 or the verify port; `all` needs a test-only port, not 11434.
            *[(['up', '--external-ollama'], {'RAG_VERIFY_OLLAMA_PORT': value})
              for value in ('8080', '8081', '08081')],
            (['up', '--external-ollama'], {'RAG_VERIFY_PORT': '9000', 'RAG_VERIFY_OLLAMA_PORT': '9000'}),
            (['run', '--external-ollama'], {'RAG_VERIFY_OLLAMA_PORT': '8080'}),
            (['run', '--external-ollama', 'all'], {}),
            *[(['run', '--external-ollama', 'all'], {'RAG_VERIFY_OLLAMA_PORT': value}) for value in ('', '11434')],
            (['run', 'all'], {}),
            (['run', '--external-ollama', 'all', '02'], {}),
            (['run', '--external-ollama', '02', 'all'], {}),
            (['run', '--lan', 'all'], {}),
            (['bogus'], {}),
            ([], {}),
        ]
        for argv, env in cases:
            with self.subTest(argv=argv, env=env):
                box = Sandbox(self)
                result = box.run(['bash', str(STACK), *argv], **env)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertEqual(box.calls(), [])


class ExternalOllamaPreflightTests(unittest.TestCase):
    """#673: --external-ollama checks the host's Ollama before any Docker command."""

    # #959: the refusals of the Ollama port say which port it is.
    def test_the_ollama_port_refusals_name_the_port(self):
        for argv, env, needle in (
                (['up', '--external-ollama'], {'RAG_VERIFY_OLLAMA_PORT': '8080'},
                 "RAG_VERIFY_OLLAMA_PORT can't be 8080: that is the live rag-docker stack's port."),
                (['up', '--external-ollama'], {'RAG_VERIFY_OLLAMA_PORT': '8081'},
                 "RAG_VERIFY_OLLAMA_PORT can't be 8081: that is the verify project's port (RAG_VERIFY_PORT)."),
                (['run', '--external-ollama', 'all'], {},
                 "run --external-ollama all needs RAG_VERIFY_OLLAMA_PORT set to a test-only native Ollama's port, "
                 "not 11434")):
            with self.subTest(argv=argv, env=env):
                box = Sandbox(self)
                result = box.run(['bash', str(STACK), *argv], **env)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(needle, result.stderr)
                self.assertEqual(box.calls(), [])

    def sandbox(self, listening, curl_code, port='11434'):
        box = Sandbox(self)
        stubs = {
            'uname': 'echo Darwin',
            'lsof': ('printf "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\\n'
                     'ollama 1 u 3u IPv4 0x1 0t0 TCP %s:' + port + ' (LISTEN)\\n" ' + listening) if listening else 'exit 1',
        }
        for name, body in stubs.items():
            path = box.bin / name
            path.write_text('#!/bin/bash\n' + body + '\n')
            path.chmod(0o755)
        box.env['STUB_CURL_CODE'] = curl_code
        return box

    def test_a_host_that_doesnt_follow_the_guide_is_refused_before_docker(self):
        for listening, code, needle in (('', '200', 'nothing listens on port 11434'),
                                        ("'*'", '200', 'listens on every address'),
                                        ('192.168.1.5', '200', 'other machines'),
                                        ('127.0.0.1', '000', 'no Ollama answers at http://127.0.0.1:11434')):
            with self.subTest(listening=listening, code=code):
                box = self.sandbox(listening, code)
                result = box.run(['bash', str(STACK), 'up', '--external-ollama'])
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(needle, result.stdout + result.stderr)
                self.assertEqual([c for c in box.calls() if c[0] == 'docker'], [])

    def test_up_uses_no_model_copy_and_shows_the_api_check_on_failure(self):
        box = self.sandbox('127.0.0.1', '200')
        (box.root / 'config.json').write_text(json.dumps(external_config(ROOT, box.exports)))
        result = box.run(['bash', str(STACK), 'up', '--external-ollama'])
        # The stub's `up` fails, so the start fails: after the guard and build.
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertNotIn('configuration is refused', result.stdout + result.stderr)
        docker = [c[1:] for c in box.calls() if c[0] == 'docker']
        self.assertFalse([c for c in docker if c[:1] == ['run']], 'the model copy must not run')
        self.assertFalse([c for c in docker if 'rag-docker_ollama_models' in ' '.join(c)])
        self.assertIn(['compose', '-p', 'rag-verify', 'exec', '-T', 'api', 'python', '-m', 'ollama_check'], docker)
        self.assertTrue([c for c in docker if 'build' in c])

    # #954: the native Ollama's port comes from RAG_VERIFY_OLLAMA_PORT.
    def probes(self, box):
        return [c[-1] for c in box.calls() if c[0] == 'curl' and c[-1].endswith('/api/version')]

    def test_the_port_setting_reaches_the_listener_check_and_the_probe(self):
        box = self.sandbox('127.0.0.1', '000', port='11435')
        result = box.run(['bash', str(STACK), 'up', '--external-ollama'], RAG_VERIFY_OLLAMA_PORT='11435')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('ok: Ollama listens on 127.0.0.1:11435 (loopback)', result.stdout)
        self.assertIn('no Ollama answers at http://127.0.0.1:11435', result.stderr)
        self.assertEqual(self.probes(box), ['http://127.0.0.1:11435/api/version'])
        self.assertEqual([c for c in box.calls() if c[0] == 'docker'], [])

    def test_a_listener_on_another_port_is_refused_before_docker(self):
        box = self.sandbox('127.0.0.1', '200', port='11434')
        result = box.run(['bash', str(STACK), 'up', '--external-ollama'], RAG_VERIFY_OLLAMA_PORT='11435')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('nothing listens on port 11435', result.stdout + result.stderr)
        self.assertEqual(self.probes(box), [])
        self.assertEqual([c for c in box.calls() if c[0] == 'docker'], [])

    def exports_of_up(self, port_setting, port):
        box = self.sandbox('127.0.0.1', '200', port=port)
        (box.root / 'config.json').write_text(json.dumps(external_config(ROOT, box.exports)))
        env = {'STUB_UP_OK': '1'}
        if port_setting is not None:
            env['RAG_VERIFY_OLLAMA_PORT'] = port_setting
        result = box.run(['bash', str(STACK), 'up', '--external-ollama'], **env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        exports = dict(line[len('export '):].split('=', 1) for line in result.stdout.splitlines()
                       if line.startswith('export '))
        return box, exports

    def test_up_loads_the_port_overlay_last_and_prints_the_port(self):
        # Leading zeros are normalised, as RAG_VERIFY_PORT's are.
        for setting, port in (('11435', '11435'), ('09435', '9435'), (None, '11434'), ('', '11434')):
            with self.subTest(setting=setting):
                box, exports = self.exports_of_up(setting, port)
                self.assertEqual(exports.get('RAG_VERIFY_OLLAMA_PORT'), port)
                files = shlex.split(exports['COMPOSE_FILE'])[0].split(':')
                self.assertEqual(files[-1], str(ROOT / 'docker-compose.external-ollama.verify.yml'))
                self.assertEqual(files[-2], str(ROOT / 'docker-compose.verify.yml'))
                self.assertEqual(self.probes(box), ['http://127.0.0.1:%s/api/version' % port])

    def test_the_port_setting_is_ignored_without_external_ollama(self):
        box = Sandbox(self)
        result = box.run(['bash', str(STACK), 'down'], RAG_VERIFY_OLLAMA_PORT='abc')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        box = Sandbox(self)
        (box.root / 'config.json').write_text(json.dumps(passing_config(ROOT, box.exports)))
        result = box.run(['bash', str(STACK), 'up'], RAG_VERIFY_OLLAMA_PORT='abc', STUB_UP_OK='1', STUB_CURL_CODE='200')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn('RAG_VERIFY_OLLAMA_PORT', result.stdout)
        self.assertNotIn('external-ollama.verify.yml', result.stdout)


class ExternalOllamaSuiteSetTests(unittest.TestCase):
    """#954: run --external-ollama all runs every suite; no names, suite 26 only."""

    def run_with(self, *names, port=None):
        box = ExternalOllamaPreflightTests.sandbox(self, '127.0.0.1', '200', port=port or '11434')
        checkout = box.root / 'checkout'
        (checkout / 'scripts/verify').mkdir(parents=True)
        (checkout / 'docker-compose.yml').write_text('services: {}\n')
        (checkout / 'docker-compose.external-ollama.yml').write_text('services: {}\n')
        (checkout / 'scripts/verify/all.sh').write_text('echo "all.sh args=[$*] port=$RAG_VERIFY_OLLAMA_PORT"\n')
        (box.root / 'config.json').write_text(json.dumps(external_config(checkout, box.exports)))
        env = {'STUB_UP_OK': '1'}
        if port:
            env['RAG_VERIFY_OLLAMA_PORT'] = port
        result = box.run(['bash', str(STACK), 'run', '--external-ollama', '--checkout', str(checkout), *names], **env)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_all_no_names_and_named_suites(self):
        # `all` needs a test-only port (#959); the others keep the 11434 default.
        for names, port, expected in ((['all'], '11435', 'all.sh args=[] port=11435'),
                                      ([], None, 'all.sh args=[26_external_ollama] port=11434'),
                                      (['02', '05'], None, 'all.sh args=[02 05] port=11434'),
                                      ([], '11434', 'all.sh args=[26_external_ollama] port=11434')):
            with self.subTest(names=names, port=port):
                self.assertIn(expected, self.run_with(*names, port=port))


class ExternalOllamaVerifyOverlayTests(unittest.TestCase):
    """#954: the harness overlay gives the api and weaviate the native Ollama's
    port from RAG_VERIFY_OLLAMA_PORT, and nothing else."""

    PATH = ROOT / 'docker-compose.external-ollama.verify.yml'
    VALUE = '${RAG_VERIFY_OLLAMA_PORT:?set by scripts/verify/stack.sh}'

    def test_it_sets_only_the_three_port_values(self):
        text = self.PATH.read_text()
        if yaml is None:
            self.assertIn('OLLAMA_PORT: "%s"' % self.VALUE, text)
            self.assertIn('TEXT2VEC_OLLAMA_APIENDPOINT: "http://ollama:%s"' % self.VALUE, text)
            self.assertIn('OLLAMA_RELAY_PORT: "%s"' % self.VALUE, text)
            return
        data = yaml.safe_load(text)
        self.assertEqual(data, {'services': {
            'ollama-relay': {'environment': {'OLLAMA_RELAY_PORT': self.VALUE}},
            'api': {'environment': {'OLLAMA_PORT': self.VALUE}},
            'weaviate': {'environment': {'TEXT2VEC_OLLAMA_APIENDPOINT': 'http://ollama:' + self.VALUE}}}})

    # Testing reviewer (#954): the overlay as Compose really resolves it, with
    # the four files in stack.sh's order. Needs the real Docker CLI (config only:
    # nothing is built or started, and no Ollama is contacted).
    def resolve(self, exports, port):
        docker = shutil.which('docker')
        if not docker:
            self.skipTest('the Docker CLI is not on PATH')
        env = {k: v for k, v in os.environ.items() if k != 'RAG_VERIFY_OLLAMA_PORT'}
        env.update({'RAG_VERIFY_PORT': '8081', 'RAG_EXPORTS_DIR': str(exports),
                    'COMPOSE_FILE': ':'.join(str(ROOT / f) for f in (
                        'docker-compose.yml', 'docker-compose.external-ollama.yml',
                        'docker-compose.verify.yml', 'docker-compose.external-ollama.verify.yml'))})
        if port is not None:
            env['RAG_VERIFY_OLLAMA_PORT'] = port
        return subprocess.run([docker, 'compose', '-p', 'rag-verify', 'config', '--format', 'json'],
                              cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)

    def test_the_resolved_configuration_carries_the_port(self):
        box = ExternalOllamaPreflightTests.sandbox(self, '127.0.0.1', '200', port='11435')
        result = self.resolve(box.exports, '11435')
        self.assertEqual(result.returncode, 0, result.stderr)
        config = json.loads(result.stdout)
        self.assertNotIn('ollama', config['services'])
        self.assertEqual(config['services']['api']['environment'].get('OLLAMA_PORT'), '11435')
        self.assertEqual(config['services']['api']['environment'].get('OLLAMA_HOST'), 'ollama')
        self.assertEqual(config['services']['weaviate']['environment'].get('TEXT2VEC_OLLAMA_APIENDPOINT'),
                         'http://ollama:11435')
        # #966: the name `ollama` is the relay, on the same port.
        relay = config['services']['ollama-relay']
        self.assertEqual(relay['environment'], {'OLLAMA_RELAY_PORT': '11435'})
        self.assertEqual(relay['networks'], {'rag-internal': {'aliases': ['ollama']}})
        self.assertEqual(relay['extra_hosts'], ['host.docker.internal=host-gateway'])
        for svc in ('api', 'weaviate'):
            self.assertNotIn('extra_hosts', config['services'][svc])
        # The guard in stack.sh accepts that real configuration, and it is built.
        (box.root / 'config.json').write_text(json.dumps(config))
        run = box.run(['bash', str(STACK), 'up', '--external-ollama'], RAG_VERIFY_OLLAMA_PORT='11435',
                      STUB_UP_OK='1')
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        compose = [c[1:] for c in box.calls() if c[0] == 'docker' and c[1:2] == ['compose']]
        self.assertTrue(any('build' in c or 'up' in c for c in compose), 'the configuration was never built')

    def test_the_overlay_refuses_to_resolve_without_the_port(self):
        with tempfile.TemporaryDirectory() as exports:
            result = self.resolve(exports, None)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('set by scripts/verify/stack.sh', result.stderr)


class ExternalOllamaContainerOnlySkipTests(unittest.TestCase):
    """#954: in external-Ollama mode the checks that need the ollama container
    skip with a reason (01's exact inventory, 05's E30 mismatch exports and the
    #452 install-then-report check, and since #959 05's model_integrity.py check
    and its E26/E27 block, which need a model store, and since #981 01's two
    checks of the default-mode memory report); the rest of each suite runs."""

    GATE = 'if [ "${RAG_VERIFY_EXTERNAL_OLLAMA:-0}" = 1 ]; then'

    def gated(self, suite, needle):
        """Each line holding needle sits in the else branch of the nearest
        external-Ollama gate above it, whose then branch is a skip whose reason
        starts "external-Ollama mode:" (directly or through $INVENTORY_SKIP)."""
        text = (VERIFY / suite).read_text()
        lines = text.splitlines()
        hits = [i for i, line in enumerate(lines) if needle in line]
        self.assertTrue(hits, f'{needle!r} not found in {suite}')
        for i in hits:
            gate = max((j for j in range(i) if lines[j].strip() == self.GATE), default=None)
            self.assertIsNotNone(gate, f'{suite}:{i + 1} has no external-Ollama gate above it')
            indent = lines[gate][:len(lines[gate]) - len(lines[gate].lstrip())]
            between = lines[gate + 1:i]
            closers = [k for k, line in enumerate(between) if line == indent + 'fi']
            self.assertEqual(closers, [], f'{suite}:{i + 1} is past its gate\'s fi')
            other = [k for k, line in enumerate(between) if line == indent + 'else']
            self.assertEqual(len(other), 1, f'{suite}:{i + 1} is not in the gate\'s else branch')
            then = '\n'.join(between[:other[0]]).strip()
            self.assertTrue(then.startswith('skip '), f'{suite}:{gate + 1}: the then branch is not a skip')
            if '"$INVENTORY_SKIP"' in then:
                self.assertIn('INVENTORY_SKIP="external-Ollama mode:', text)
            else:
                self.assertIn('"external-Ollama mode:', then)

    def ungated(self, suite, needle):
        """Each line holding needle runs in every mode: the nearest external-Ollama
        gate above it, if any, is closed by its fi before the line."""
        lines = (VERIFY / suite).read_text().splitlines()
        hits = [i for i, line in enumerate(lines) if needle in line]
        self.assertTrue(hits, f'{needle!r} not found in {suite}')
        for i in hits:
            gate = max((j for j in range(i) if lines[j].strip() == self.GATE), default=None)
            if gate is None:
                continue
            indent = lines[gate][:len(lines[gate]) - len(lines[gate].lstrip())]
            self.assertIn(indent + 'fi', lines[gate + 1:i], f'{suite}:{i + 1} is inside an external-Ollama gate')

    def test_01_inventory_checks(self):
        lines = (VERIFY / '01_infrastructure.sh').read_text()
        self.assertIn('INVENTORY_SKIP="external-Ollama mode: there is no ollama service', lines)
        self.assertEqual(lines.count('\n  verify_service_inventory\n') + lines.count('\n    verify_service_inventory\n'), 3)
        self.gated('01_infrastructure.sh', 'check "exact configured and running service inventory')
        self.gated('01_infrastructure.sh', 'check "exact service inventory survives')
        self.gated('01_infrastructure.sh', '  verify_service_inventory')
        self.assertIn('test_service_inventory.py', lines.split(self.GATE)[0], 'the policy unit check still runs')

    def test_01_memory_checks(self):
        # #981: /health/details has no allocation or recommendation in external mode.
        self.gated('01_infrastructure.sh', 'check_eq "the recommended minimum defaults to 12.0 GB"')
        self.gated('01_infrastructure.sh', 'check "the memory status agrees with the reported allocation"')
        # The external report is checked in their place, and the override checks run in both modes.
        text = (VERIFY / '01_infrastructure.sh').read_text()
        self.assertIn('check "in external-Ollama mode the memory report is \'external\'', text)
        self.assertIn('scripts/verify/memory_override.py" "$mem_alloc")', text)
        for needle in ('scripts/verify/memory_override.py"',
                       'check_eq "a recommendation above the allocation reports below_recommended"',
                       'check "the below-recommended report includes an explanatory note"'):
            self.ungated('01_infrastructure.sh', needle)

    def test_05_e30_and_452(self):
        self.gated('05_transfer.sh', '"include_models\\":true')
        self.gated('05_transfer.sh', 'alias_mounts=$(cd')
        self.ungated('05_transfer.sh', 'E30: a matching collection records its stored model')

    def test_05_model_store_blocks(self):
        # #959: the api mounts no model store in external-Ollama mode.
        for needle in ('scripts/verify/model_integrity.py',
                       'live_manifest = models.manifest_path(model)',
                       'check_eq "E26 a damaged installed embedding model fails the import"',
                       'e27c=$(m e27_collection)'):
            self.gated('05_transfer.sh', needle)
        text = (VERIFY / '05_transfer.sh').read_text()
        self.assertEqual(text.count('"external-Ollama mode: the api mounts no model store (#673)'), 2)


class StackDockerCallTests(unittest.TestCase):
    """S6, S12 and S17: what stack.sh asks Docker to do."""

    ALLOWED_LIVE = {'rag-docker_ollama_models', 'rag-docker_ollama_models:/live:ro'}

    def assert_no_live_object(self, calls):
        for call in calls:
            for arg in call:
                if 'rag-docker' in arg:
                    self.assertIn(arg, self.ALLOWED_LIVE, call)

    def test_down_removes_only_the_verify_project(self):
        box = Sandbox(self)
        box.exports.mkdir()
        (box.exports / 'pkg.tar.gz').write_text('x')
        result = box.run(['bash', str(STACK), 'down'])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = box.calls()
        docker = [c[1:] for c in calls if c[0] == 'docker']
        self.assertEqual(docker[0], ['compose', '-p', 'rag-verify', 'down', '-v', '--remove-orphans'])
        label = 'label=com.docker.compose.project=rag-verify'
        for call in docker[1:]:
            # #154: images are listed by the project label and removed by name.
            listing = call[:2] in (['ps', '-aq'], ['network', 'ls'], ['volume', 'ls'], ['image', 'ls'])
            removal = call in (['rm', '-f', 'c1'], ['network', 'rm', 'n1'], ['volume', 'rm', 'v1'],
                               ['image', 'rm', 'rag-verify-api:latest'])
            self.assertTrue(listing or removal, call)
            if listing:
                self.assertIn(label, call)
        self.assertIn(['image', 'rm', 'rag-verify-api:latest'], docker)
        self.assertNotIn(['volume', 'rm', 'rag-verify-ollama-models'], docker)
        self.assertFalse(any('rag-verify-ollama-models' in c and c[:2] == ['volume', 'rm'] for c in docker))
        self.assertFalse(any('--rmi' in c for c in docker))
        self.assertFalse(box.exports.exists())
        self.assert_no_live_object(calls)

    def test_up_tears_down_first_seeds_read_only_and_retries_once(self):
        box = Sandbox(self)
        (box.root / 'config.json').write_text(json.dumps(passing_config(ROOT, box.exports)))
        result = box.run(['bash', str(STACK), 'up'])
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        docker = [c[1:] for c in box.calls() if c[0] == 'docker']
        self.assertEqual(docker[0], ['compose', '-p', 'rag-verify', 'down', '-v', '--remove-orphans'])
        runs = [c for c in docker if c[:1] == ['run']]
        self.assertEqual(len(runs), 1)
        seed = runs[0]
        self.assertIn('--rm', seed)
        self.assertIn('none', seed[seed.index('--network') + 1:seed.index('--network') + 2])
        self.assertIn('rag-docker_ollama_models:/live:ro', seed)
        self.assertIn('rag-verify-ollama-models:/copy', seed)
        compose = [c for c in docker if c[:1] == ['compose']]
        for call in compose:
            self.assertEqual(call[1:3], ['-p', 'rag-verify'], call)
        ups = [c for c in compose if 'up' in c]
        self.assertEqual(len(ups), 2)
        for call in ups:
            self.assertEqual(call[3:], ['up', '-d', '--wait', '--wait-timeout', '900'])
        order = [next(i for i, c in enumerate(docker) if c[:1] == ['run']),
                 next(i for i, c in enumerate(docker) if 'config' in c),
                 next(i for i, c in enumerate(docker) if 'build' in c),
                 next(i for i, c in enumerate(docker) if 'up' in c)]
        self.assertEqual(order, sorted(order), 'seed, guard, build, up must run in that order')
        self.assertIn('logs', [a for c in compose for a in c])
        # #156: no --pull on the build, and the env_file check's read before it.
        builds = [c for c in compose if 'build' in c]
        self.assertEqual(builds, [['compose', '-p', 'rag-verify', 'build']])
        raw = docker.index(['compose', '-p', 'rag-verify', 'config', '--no-env-resolution', '--format', 'json'])
        self.assertLess(raw, docker.index(builds[0]))
        self.assert_no_live_object(box.calls())

    def test_up_telemetry_exports_only_the_option_pin(self):
        # #532: up and run take the reviewed pin only from --telemetry-pin and
        # export it, resolved, for telemetry-mode; an ambient value is ignored.
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        pin = Path(folder.name) / 'pin.json'
        pin.write_text('{}')
        for argv, expected in ((['--telemetry-pin', str(pin)], os.path.realpath(pin)), ([], '')):
            with self.subTest(argv=argv):
                box = Sandbox(self)
                (box.root / 'config.json').write_text(json.dumps(passing_config(ROOT, box.exports)))
                result = box.run(['bash', str(STACK), 'up', '--telemetry', *argv], STUB_UP_OK='1',
                                 STUB_CURL_CODE='200', RAG_VERIFY_TELEMETRY_PIN='/elsewhere/pin.json')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                lines = [line for line in result.stdout.splitlines()
                         if line.startswith('export RAG_VERIFY_TELEMETRY_PIN=')]
                self.assertEqual(lines, ['export RAG_VERIFY_TELEMETRY_PIN=' + (shlex.quote(expected) if expected else "''")])

    def telemetry_config(self, box, image=None):
        """The resolved telemetry configuration for ROOT, as stack.sh's guard
        reads it, with the collector image changed when one is given (#532,
        written by the testing reviewer). Needs the real Docker CLI."""
        docker = shutil.which('docker')
        if not docker:
            self.skipTest('the Docker CLI is not on PATH')
        env = {**os.environ, 'RAG_VERIFY_PORT': '8081', 'RAG_EXPORTS_DIR': str(box.exports),
               'COMPOSE_PROFILES': 'telemetry', 'RAG_VERIFY_HARNESS': str(ROOT), 'RAG_VERIFY_CHECKOUT': str(ROOT)}
        config = json.loads(subprocess.check_output(
            [docker, 'compose', '-p', 'rag-verify', '-f', str(ROOT / 'docker-compose.yml'),
             '-f', str(ROOT / 'docker-compose.telemetry.yml'), '-f', str(ROOT / 'docker-compose.verify.yml'),
             '-f', str(ROOT / 'docker-compose.telemetry.verify.yml'), 'config', '--format', 'json'], env=env))
        if image:
            config['services']['otel-collector']['image'] = image
        (box.root / 'config.json').write_text(json.dumps(config))

    def bumped_pin(self):
        harness = json.loads((ROOT / 'telemetry/image.json').read_text())['image']
        image = harness.split('@')[0].rsplit(':', 1)[0] + ':0.999.0@sha256:' + 'c' * 64
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        pin = Path(folder.name) / 'pin.json'
        pin.write_text(json.dumps({'image': image}))
        return image, str(pin)

    def test_telemetry_pin_reaches_the_guard_end_to_end(self):
        # #532 (testing reviewer): stack.sh itself hands --telemetry-pin to the
        # guard. A bumped collector is refused before any build without the
        # option, and accepted with a reviewed pin naming it.
        image, pin = self.bumped_pin()
        for argv, accepted in (([], False), (['--telemetry-pin', pin], True)):
            with self.subTest(argv=argv):
                box = Sandbox(self)
                self.telemetry_config(box, image)
                result = box.run(['bash', str(STACK), 'up', '--telemetry', *argv],
                                 STUB_UP_OK='1', STUB_CURL_CODE='200')
                compose = [c[1:] for c in box.calls() if c[0] == 'docker' and c[1:2] == ['compose']]
                built = any('build' in c or 'up' in c for c in compose)
                if accepted:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertTrue(built, 'the accepted configuration was never built')
                else:
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn('otel-collector: unexpected telemetry image/build', result.stdout + result.stderr)
                    self.assertFalse(built, 'a refused configuration was built or started')

    def test_telemetry_mode_checks_against_the_inherited_pin(self):
        # #532 (testing reviewer): suite 15's nested telemetry-mode call takes
        # the run's reviewed pin from RAG_VERIFY_TELEMETRY_PIN. With it, the
        # bumped collector passes and the API is recreated; without it, the
        # guard refuses and nothing is started.
        image, pin = self.bumped_pin()
        for inherited, accepted in ((None, False), (pin, True)):
            with self.subTest(inherited=inherited):
                box = Sandbox(self)
                self.telemetry_config(box, image)
                # The lock a run holds, owned by this process, an ancestor of stack.sh.
                lock = Path(box.env['RAG_VERIFY_LOCK'])
                lock.mkdir()
                (lock / 'pid').write_text(f'{os.getpid()}\n')
                result = box.run(['bash', str(STACK), 'telemetry-mode', '--telemetry'],
                                 RAG_VERIFY_LOCK_HELD='1', RAG_VERIFY_TELEMETRY_PIN=inherited,
                                 STUB_UP_OK='1', STUB_CURL_CODE='200')
                ups = [c for c in box.calls() if c[0] == 'docker' and 'up' in c]
                if accepted:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(len(ups), 1, box.calls())
                else:
                    self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(ups, [])

    def test_telemetry_mode_refuses_a_bad_inherited_pin(self):
        # #764: the inherited pin gets the checks --telemetry-pin gets: a missing
        # file and a file inside the checkout are refused before any Docker call.
        for inherited in ('/nonexistent/pin.json', str(ROOT / 'telemetry/image.json')):
            with self.subTest(inherited=inherited):
                box = Sandbox(self)
                lock = Path(box.env['RAG_VERIFY_LOCK'])
                lock.mkdir()
                (lock / 'pid').write_text(f'{os.getpid()}\n')
                result = box.run(['bash', str(STACK), 'telemetry-mode', '--telemetry'],
                                 RAG_VERIFY_LOCK_HELD='1', RAG_VERIFY_TELEMETRY_PIN=inherited)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn('RAG_VERIFY_TELEMETRY_PIN', result.stderr)
                self.assertEqual([c for c in box.calls() if c[0] == 'docker'], [])

    def test_pin_in_the_checkout_by_another_spelling_is_refused(self):
        # #764: a different letter case on a case-insensitive volume (APFS), and a
        # hard link outside the checkout, are the checkout's file all the same.
        # Each is refused with its own message (RD-206).
        real = ROOT / 'telemetry/image.json'
        variant = str(real).upper()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        hard = Path(folder.name) / 'hard.json'

        def refused(pin, message):
            box = Sandbox(self)
            result = box.run(['bash', str(STACK), 'run', '--telemetry', '--telemetry-pin', pin])
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertIn(message, result.stderr)
            self.assertEqual([c for c in box.calls() if c[0] == 'docker'], [])

        tried = []
        if variant != str(real) and Path(variant).exists() and os.path.samefile(variant, real):
            tried.append('letter case')
            with self.subTest(spelling='letter case'):
                refused(variant, 'must be outside the checkout')
        # The hard link is made last: once it exists, the checkout's file has a
        # second link, and the letter-case spelling would be refused for that.
        try:
            os.link(real, hard)
        except OSError:
            pass
        else:
            tried.append('hard link')
            with self.subTest(spelling='hard link'):
                refused(str(hard), 'has a second hard link')
        if not tried:
            self.skipTest('the volume is case-sensitive and no hard link can be made')

    def test_up_lan_bootstraps_then_switches_to_lan_mode(self):
        # #26: default up, the first Engineer, the LAN guard, the LAN up without a
        # build, then the certificate copied for the suites, in that order.
        box = Sandbox(self)
        (box.root / 'config.json').write_text(json.dumps(passing_config(ROOT, box.exports)))
        (box.root / 'config-lan.json').write_text(json.dumps(lan_config(ROOT, box.exports)))
        result = box.run(['bash', str(STACK), 'up', '--lan'], STUB_UP_OK='1', STUB_CURL_CODE='200',
                         STUB_CONFIG_LAN=str(box.root / 'config-lan.json'))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        compose = [c[1:] for c in box.calls() if c[0] == 'docker' and c[1:2] == ['compose']]
        for call in compose:
            self.assertEqual(call[1:3], ['-p', 'rag-verify'], call)
        steps = [c[3:] for c in compose if c[3:4] in (['config'], ['build'], ['up'], ['exec'])]
        self.assertEqual(steps, [
            ['config', '--format', 'json'],
            ['config', '--no-env-resolution', '--format', 'json'],
            ['build'],
            ['up', '-d', '--wait', '--wait-timeout', '900'],
            ['exec', '-T', 'api', 'python', '-m', 'auth', 'bootstrap', 'vfy-engineer'],
            ['config', '--format', 'json'],
            ['config', '--no-env-resolution', '--format', 'json'],
            ['up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '300'],
            ['exec', '-T', 'proxy', 'cat', '/etc/nginx/certs/live/cert.pem'],
        ])
        cert = box.private / 'lan-cert.pem'
        self.assertEqual(cert.stat().st_mode & 0o777, 0o600)
        self.assertIn('export RAG_API=https://localhost:8081/api', result.stdout)
        self.assertIn(f'export CURL_CA_BUNDLE={cert}', result.stdout)
        self.assertIn('export RAG_VERIFY_LAN=1', result.stdout)
        self.assertIn('docker-compose.lan.verify.yml', result.stdout)
        curls = [c for c in box.calls() if c[0] == 'curl']
        self.assertIn('https://localhost:8081/api/health', curls[-1])
        self.assert_no_live_object(box.calls())

    def test_up_query_only_exports_the_mode(self):
        # #670: up and run take --query-only; the suites read RAG_VERIFY_QUERY_ONLY.
        for argv, expected in ((['--query-only'], '1'), ([], '0')):
            with self.subTest(argv=argv):
                box = Sandbox(self)
                (box.root / 'config.json').write_text(json.dumps(passing_config(ROOT, box.exports)))
                result = box.run(['bash', str(STACK), 'up', *argv], STUB_UP_OK='1', STUB_CURL_CODE='200')
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('export RAG_VERIFY_QUERY_ONLY=' + expected, result.stdout)
                compose = [c[1:] for c in box.calls() if c[0] == 'docker' and c[1:2] == ['compose']]
                self.assertEqual(len([c for c in compose if 'up' in c]), 1, 'up --query-only starts the default once')

    def test_query_only_mode_restarts_the_project_with_only_the_package(self):
        # #670: under the inherited lock of a --query-only run, the default instance's
        # containers, network and volumes go (not its images or the model copy), the
        # package comes back alone in an empty exports folder, and the project starts
        # again from the query-only configuration after the guard, without a build.
        box = Sandbox(self)
        (box.root / 'config.json').write_text(json.dumps(passing_config(ROOT, box.exports)))
        lock = box.root / 'verify.lock'
        lock.mkdir()
        (lock / 'pid').write_text(str(os.getpid()))
        box.exports.mkdir()
        package = 'ragpkg-vfyqueryonly-1.tar.gz'
        (box.exports / package).write_bytes(b'package bytes')
        (box.exports / 'ragpkg-other.tar.gz').write_bytes(b'left on the build instance')
        result = box.run(['bash', str(STACK), 'query-only-mode', '--package', package, '--checkout', str(ROOT)],
                         RAG_VERIFY_LOCK_HELD='1', RAG_VERIFY_QUERY_ONLY='1', STUB_UP_OK='1',
                         STUB_CURL_CODE='200')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        docker = [c[1:] for c in box.calls() if c[0] == 'docker']
        compose = [c for c in docker if c[:1] == ['compose']]
        for call in compose:
            self.assertEqual(call[1:3], ['-p', 'rag-verify'], call)
        self.assertEqual([c[3:] for c in compose], [
            ['down', '-v', '--remove-orphans'],
            ['config', '--format', 'json'],
            ['config', '--no-env-resolution', '--format', 'json'],
            ['up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '900'],
        ])
        self.assertFalse(any(c[:2] in (['image', 'rm'], ['volume', 'rm']) for c in docker))
        self.assertEqual(sorted(p.name for p in box.exports.iterdir()), [package])
        self.assertEqual((box.exports / package).read_bytes(), b'package bytes')
        self.assertFalse((box.private / 'query-only-carry').exists())
        curls = [c for c in box.calls() if c[0] == 'curl']
        self.assertIn('http://localhost:8081/api/health', curls[-1])
        self.assert_no_live_object(box.calls())

    def test_query_only_mode_refuses_a_missing_package_before_docker(self):
        box = Sandbox(self)
        (box.root / 'config.json').write_text(json.dumps(passing_config(ROOT, box.exports)))
        lock = box.root / 'verify.lock'
        lock.mkdir()
        (lock / 'pid').write_text(str(os.getpid()))
        box.exports.mkdir()
        result = box.run(['bash', str(STACK), 'query-only-mode', '--package', 'ragpkg-absent.tar.gz'],
                         RAG_VERIFY_LOCK_HELD='1', RAG_VERIFY_QUERY_ONLY='1', STUB_UP_OK='1')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual([c for c in box.calls() if c[0] == 'docker'], [])

    def test_up_lan_stops_when_the_lan_guard_refuses(self):
        box = Sandbox(self)
        (box.root / 'config.json').write_text(json.dumps(passing_config(ROOT, box.exports)))
        bad = lan_config(ROOT, box.exports)
        bad['services']['proxy']['ports'][0]['host_ip'] = '0.0.0.0'
        (box.root / 'config-lan.json').write_text(json.dumps(bad))
        result = box.run(['bash', str(STACK), 'up', '--lan'], STUB_UP_OK='1', STUB_CURL_CODE='200',
                         STUB_CONFIG_LAN=str(box.root / 'config-lan.json'))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('(c)', result.stdout + result.stderr)
        compose = [c[1:] for c in box.calls() if c[0] == 'docker' and c[1:2] == ['compose']]
        self.assertEqual(len([c for c in compose if 'up' in c]), 1, 'only the default up may run')

    def test_env_file_check_fails_closed_and_refuses_before_build(self):
        # #156: a Compose that can't read the configuration without env
        # resolution stops the run, and an env_file is refused, before any build.
        for name, extra, expect in (
                ('no --no-env-resolution', {'STUB_NO_ENV_RESOLUTION_FAIL': '1'}, "the env_file check can't run"),
                ('env_file', {}, "(l) service 'api' loads env_file ['/elsewhere/.env']")):
            with self.subTest(case=name):
                box = Sandbox(self)
                config = passing_config(ROOT, box.exports)
                (box.root / 'config.json').write_text(json.dumps(config))
                if name == 'env_file':
                    config['services']['api']['env_file'] = [{'path': '/elsewhere/.env'}]
                    (box.root / 'config-raw.json').write_text(json.dumps(config))
                    extra = {'STUB_CONFIG_RAW': str(box.root / 'config-raw.json')}
                result = box.run(['bash', str(STACK), 'up'], **extra)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(expect, result.stdout + result.stderr)
                docker = [c[1:] for c in box.calls() if c[0] == 'docker']
                self.assertFalse(any('build' in c or 'up' in c for c in docker if c[:1] == ['compose']))

    def test_real_compose_shows_env_file_to_the_guard(self):
        # #156, by the PR's testing reviewer: the stub stands in for Compose above,
        # so this asks the real one (config only: nothing is built or started). The
        # usual output hides an env_file, --no-env-resolution shows it, also through
        # `extends` and when the file is missing but optional, and the guard refuses it.
        docker = shutil.which('docker')
        if not docker:
            self.skipTest('the Docker CLI is not on PATH')
        for name, service in (
                ('plain', 'env_file: {root}/outside.env'),
                ('optional', 'env_file: [{{path: {root}/missing.env, required: false}}]'),
                ('extends', 'extends: {{file: {root}/base.yml, service: base}}')):
            with self.subTest(case=name):
                box = Sandbox(self)
                (box.root / 'outside.env').write_text('FROM_HOST=1\n')
                (box.root / 'base.yml').write_text('services:\n  base:\n    env_file: outside.env\n')
                override = box.root / 'override.yml'
                override.write_text('services:\n  api:\n    ' + service.format(root=box.root) + '\n')
                env = {**os.environ, 'RAG_VERIFY_PORT': '8081', 'RAG_EXPORTS_DIR': str(box.exports),
                       'COMPOSE_FILE': ':'.join(str(f) for f in (ROOT / 'docker-compose.yml', override,
                                                                 ROOT / 'docker-compose.verify.yml'))}
                for target, flags in (('config.json', []), ('config-raw.json', ['--no-env-resolution'])):
                    result = subprocess.run([docker, 'compose', '-p', 'rag-verify', 'config', *flags,
                                             '--format', 'json'],
                                            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    (box.root / target).write_text(result.stdout)
                resolved = json.loads((box.root / 'config.json').read_text())
                self.assertNotIn('env_file', resolved['services']['api'])
                run = box.run(['bash', str(STACK), 'up'], STUB_CONFIG_RAW=str(box.root / 'config-raw.json'))
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                refusals = [line for line in run.stdout.splitlines() if line.lstrip(' -').startswith('(')]
                self.assertEqual(len(refusals), 1, run.stdout)
                self.assertIn("(l) service 'api' loads env_file", refusals[0])

    def outside_file_checkout(self, box, route):
        # A scratch checkout whose api gets FROM_HOST from a file outside it (#1144).
        checkout = box.root / 'checkout'
        checkout.mkdir()
        (box.root / 'outside.env').write_text('FROM_HOST=from_outside\n')
        base = ((ROOT / 'docker-compose.yml').read_text()
                + '---\nservices:\n  api:\n    environment:\n      FROM_HOST: ${FROM_HOST:-unset}\n')
        if route == 'include':
            (checkout / 'base.yml').write_text(base)
            (checkout / 'docker-compose.yml').write_text(
                'include:\n  - path: base.yml\n    env_file: ../outside.env\n')
            return checkout, f"(m) compose file '{checkout}/docker-compose.yml' has a top-level include"
        (checkout / 'docker-compose.yml').write_text(base)
        (checkout / '.env').symlink_to(box.root / 'outside.env')
        return checkout, f"(n) the checkout's .env resolves to '{box.root}/outside.env'"

    def assert_only_refusal(self, box, checkout, expect):
        result = box.run(['bash', str(STACK), 'up', '--checkout', str(checkout)])
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        refusals = [line.strip() for line in result.stdout.splitlines() if line.lstrip().startswith('(')]
        self.assertEqual(len(refusals), 1, result.stdout)
        self.assertIn(expect, refusals[0])
        docker = [c[1:] for c in box.calls() if c[0] == 'docker']
        self.assertFalse(any('build' in c or 'up' in c for c in docker if c[:1] == ['compose']))

    def test_include_and_outside_dotenv_are_refused_before_build(self):
        for route in ('include', '.env'):
            with self.subTest(route=route):
                box = Sandbox(self)
                checkout, expect = self.outside_file_checkout(box, route)
                (box.root / 'config.json').write_text(json.dumps(passing_config(checkout, box.exports)))
                self.assert_only_refusal(box, checkout, expect)

    def test_include_in_a_mode_compose_file_is_refused_before_that_mode_starts(self):
        # #1144, by the PR's testing reviewer: LAN and query-only mode load another
        # compose file after the first check, so the second check must read that one.
        for mode, argv in (('lan', ['up', '--lan']),
                           ('query-only', ['query-only-mode', '--package', 'ragpkg-a.tar.gz'])):
            with self.subTest(mode=mode):
                box = Sandbox(self)
                checkout = box.root / 'checkout'
                checkout.mkdir()
                shutil.copy(ROOT / 'docker-compose.yml', checkout)
                file = checkout / f'docker-compose.{mode}.yml'
                file.write_text('include: [other.yml]\n' + (ROOT / file.name).read_text())
                (box.root / 'config.json').write_text(json.dumps(passing_config(checkout, box.exports)))
                (box.root / 'config-lan.json').write_text(json.dumps(lan_config(checkout, box.exports)))
                extra = {'STUB_UP_OK': '1', 'STUB_CURL_CODE': '200'}
                if mode == 'lan':
                    extra['STUB_CONFIG_LAN'] = str(box.root / 'config-lan.json')
                else:
                    extra.update(RAG_VERIFY_LOCK_HELD='1', RAG_VERIFY_QUERY_ONLY='1')
                    lock = box.root / 'verify.lock'
                    lock.mkdir()
                    (lock / 'pid').write_text(str(os.getpid()))
                    box.exports.mkdir()
                    (box.exports / 'ragpkg-a.tar.gz').write_bytes(b'package bytes')
                result = box.run(['bash', str(STACK), *argv, '--checkout', str(checkout)], **extra)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                refusals = [line.strip() for line in result.stdout.splitlines() if line.lstrip().startswith('(')]
                self.assertEqual(refusals, [f"(m) compose file '{file}' has a top-level include; "
                                            "include is not allowed"])
                ups = [c for c in box.calls() if c[:2] == ['docker', 'compose'] and 'up' in c]
                self.assertEqual(len(ups), 1 if mode == 'lan' else 0, 'only LAN mode\'s default start may run')

    def test_real_compose_hides_include_and_dotenv_from_the_configuration(self):
        # #1144: the real Compose (config only: nothing is built or started) puts the
        # outside value into the api's environment by both routes, and neither output
        # names the file it came from. So the guard looks at the files themselves.
        docker = shutil.which('docker')
        if not docker:
            self.skipTest('the Docker CLI is not on PATH')
        for route in ('include', '.env'):
            with self.subTest(route=route):
                box = Sandbox(self)
                checkout, expect = self.outside_file_checkout(box, route)
                env = {k: v for k, v in os.environ.items() if k != 'FROM_HOST' and not k.startswith('COMPOSE_')}
                env.update(RAG_VERIFY_PORT='8081', RAG_EXPORTS_DIR=str(box.exports),
                           COMPOSE_FILE=f'{checkout}/docker-compose.yml:{ROOT}/docker-compose.verify.yml')
                for target, flags in (('config.json', []), ('config-raw.json', ['--no-env-resolution'])):
                    result = subprocess.run([docker, 'compose', '-p', 'rag-verify', 'config', *flags,
                                             '--format', 'json'],
                                            cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    (box.root / target).write_text(result.stdout)
                    api = json.loads(result.stdout)['services']['api']
                    self.assertEqual(api['environment']['FROM_HOST'], 'from_outside')
                    self.assertNotIn('outside.env', result.stdout)
                box.env['STUB_CONFIG_RAW'] = str(box.root / 'config-raw.json')
                self.assert_only_refusal(box, checkout, expect)

    def test_the_guard_leaves_no_scratch_configuration(self):
        # #156, by the PR's testing reviewer: both scratch files hold the resolved
        # environment, so they are removed whether the check passes or stops the run.
        for name, extra in (('accepted', {'STUB_UP_OK': '1', 'STUB_CURL_CODE': '200'}),
                            ('no --no-env-resolution', {'STUB_NO_ENV_RESOLUTION_FAIL': '1'}),
                            ('refused', {'STUB_CONFIG_RAW': 'config-raw.json'})):
            with self.subTest(case=name):
                box = Sandbox(self)
                config = passing_config(ROOT, box.exports)
                (box.root / 'config.json').write_text(json.dumps(config))
                if 'STUB_CONFIG_RAW' in extra:
                    config['services']['api']['env_file'] = '/elsewhere/.env'
                    (box.root / 'config-raw.json').write_text(json.dumps(config))
                    extra = {'STUB_CONFIG_RAW': str(box.root / 'config-raw.json')}
                result = box.run(['bash', str(STACK), 'up'], **extra)
                self.assertEqual(result.returncode, 0 if name == 'accepted' else 2, result.stdout + result.stderr)
                self.assertEqual([str(p) for p in box.tmp.rglob('rag-verify-config.*')], [])

    def test_the_build_check_calls_stack_up_with_options_it_takes(self):
        # #156, by the PR's testing reviewer: build-check.sh is `up`'s caller, and an
        # option `up` no longer takes (--pull) would fail every PR's build check.
        script = (ROOT / '.claude/skills/rag-pr-review/build-check.sh').read_text()
        calls = re.findall(r'bash "\$main/scripts/verify/stack\.sh" (up [^;\n]*);', script)
        self.assertEqual(len(calls), 1, calls)
        argv = [str(ROOT) if a == '$bundle/merged' else a for a in shlex.split(calls[0])]
        box = Sandbox(self)
        (box.root / 'config.json').write_text(json.dumps(passing_config(ROOT, box.exports)))
        result = box.run(['bash', str(STACK), *argv], STUB_UP_OK='1', STUB_CURL_CODE='200')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_guard_refusal_stops_before_build(self):
        box = Sandbox(self)
        bad = passing_config(ROOT, box.exports)
        bad['services']['api']['image'] = 'rag-docker-api:latest'
        (box.root / 'config.json').write_text(json.dumps(bad))
        result = box.run(['bash', str(STACK), 'up'])
        self.assertEqual(result.returncode, 2)
        docker = [c[1:] for c in box.calls() if c[0] == 'docker']
        self.assertFalse(any('build' in c or 'up' in c for c in docker if c[:1] == ['compose']))

    def test_down_removes_every_labelled_verify_image(self):
        # #154 (S9): every image the verify project built goes, by name,
        # whatever its service; untagged entries are left to Docker.
        box = Sandbox(self)
        result = box.run(['bash', str(STACK), 'down'],
                         STUB_IMAGES='rag-verify-api:latest\nrag-verify-proxy:latest\n<none>:<none>')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        docker = [c[1:] for c in box.calls() if c[0] == 'docker']
        removed = [a for c in docker if c[:2] == ['image', 'rm'] for a in c[2:]]
        self.assertEqual(sorted(removed), ['rag-verify-api:latest', 'rag-verify-proxy:latest'])
        self.assertFalse(any(c[:2] == ['image', 'rm'] and ('-f' in c or '--force' in c) for c in docker))
        self.assertIn('verify project rag-verify removed', result.stdout)

    def test_down_fails_on_a_labelled_image_with_another_name(self):
        # #154 (S10): a verify-built image under another name (a live tag,
        # say) is reported and left alone, and down doesn't claim success.
        box = Sandbox(self)
        result = box.run(['bash', str(STACK), 'down'],
                         STUB_IMAGES='rag-verify-api:latest\nnginx:1.29-alpine')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('nginx:1.29-alpine', result.stderr)
        self.assertNotIn('verify project rag-verify removed', result.stdout)
        docker = [c[1:] for c in box.calls() if c[0] == 'docker']
        self.assertFalse(any(c[:2] == ['image', 'rm'] and 'nginx:1.29-alpine' in c for c in docker))

    def test_down_fails_when_an_image_is_not_removed(self):
        box = Sandbox(self)
        result = box.run(['bash', str(STACK), 'down'],
                         STUB_IMAGES='rag-verify-api:latest', STUB_STUCK='rag-verify-api:latest')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('rag-verify-api:latest', result.stderr)
        self.assertNotIn('verify project rag-verify removed', result.stdout)

    @unittest.skipIf(os.geteuid() == 0, 'root can remove the locked folder')
    def test_down_fails_when_exports_can_not_be_removed(self):
        # #154 (S10, B2): a failed removal of the exports folder is reported.
        box = Sandbox(self)
        locked = box.exports / 'locked'
        locked.mkdir(parents=True)
        (locked / 'pkg.tar.gz').write_text('x')
        locked.chmod(0o500)
        self.addCleanup(locked.chmod, 0o700)
        result = box.run(['bash', str(STACK), 'down'])
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(str(box.exports), result.stderr)
        self.assertNotIn('verify project rag-verify removed', result.stdout)

    def test_private_folder_symlink_or_file_is_refused(self):
        # #154 (S12): the folder holding the exports folder must be a real
        # folder of the user's, checked before any Docker command.
        for kind in ('symlink', 'file'):
            for cmd in ('up', 'down'):
                with self.subTest(kind=kind, cmd=cmd):
                    box = Sandbox(self)
                    box.private.rmdir()
                    if kind == 'symlink':
                        target = box.root / 'elsewhere'
                        target.mkdir()
                        box.private.symlink_to(target)
                    else:
                        box.private.write_text('x')
                    result = box.run(['bash', str(STACK), cmd])
                    self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                    self.assertIn(str(box.private), result.stderr)
                    self.assertEqual(box.calls(), [])

    def test_up_creates_the_private_folder_mode_700(self):
        # #154 (S12): created with mode 700, or tightened to it.
        for state in ('missing', 'loose'):
            with self.subTest(state=state):
                box = Sandbox(self)
                if state == 'missing':
                    box.private.rmdir()
                else:
                    box.private.chmod(0o755)
                (box.root / 'config.json').write_text(json.dumps(passing_config(ROOT, box.exports)))
                box.run(['bash', str(STACK), 'up'])
                self.assertTrue(box.private.is_dir() and not box.private.is_symlink())
                self.assertEqual(box.private.stat().st_mode & 0o777, 0o700)

    def test_run_failed_start_says_removed(self):
        # #154 (S14): `run` tears down after a failed start, and says so.
        box = Sandbox(self)
        (box.root / 'config.json').write_text(json.dumps(passing_config(ROOT, box.exports)))
        result = box.run(['bash', str(STACK), 'run'])
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertNotIn('left running', result.stderr)
        self.assertIn('removes it now', result.stderr)
        docker = [c[1:] for c in box.calls() if c[0] == 'docker']
        last_up = max(i for i, c in enumerate(docker) if c[:1] == ['compose'] and 'up' in c)
        self.assertTrue(any(c[:4] == ['compose', '-p', 'rag-verify', 'down'] for c in docker[last_up:]))

    def test_up_failed_start_is_left_running(self):
        box = Sandbox(self)
        (box.root / 'config.json').write_text(json.dumps(passing_config(ROOT, box.exports)))
        result = box.run(['bash', str(STACK), 'up'])
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('left running for inspection', result.stderr)

    def test_down_refuses_a_symlinked_exports_folder(self):
        # Written by the #153 testing reviewer: do_down must not follow a
        # symlink at the exports path and delete what it points to.
        box = Sandbox(self)
        target = box.root / 'elsewhere'
        target.mkdir()
        (target / 'keep.txt').write_text('x')
        box.exports.symlink_to(target)
        result = box.run(['bash', str(STACK), 'down'])
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('symlink', result.stderr)
        self.assertTrue((target / 'keep.txt').exists())
        self.assertTrue(box.exports.is_symlink())

    def test_seed_is_skipped_without_the_live_model_volume(self):
        # Written by the #153 testing reviewer.
        box = Sandbox(self)
        (box.root / 'config.json').write_text(json.dumps(passing_config(ROOT, box.exports)))
        result = box.run(['bash', str(STACK), 'up'], STUB_NO_LIVE='1')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('there is no rag-docker_ollama_models volume', result.stdout)
        docker = [c[1:] for c in box.calls() if c[0] == 'docker']
        self.assertFalse(any(c[:1] == ['run'] for c in docker), docker)
        self.assertTrue(any(c[:1] == ['compose'] and 'build' in c for c in docker),
                        'the build still runs: the entrypoint pulls the models')
        self.assert_no_live_object(box.calls())


class StackLockTests(unittest.TestCase):
    """#154 (S18, S30): the build check holds the verify lock in its own
    shell; stack.sh inherits it, doesn't release it, and a second run waits."""

    def test_init_or_zero_cannot_authorize_an_inherited_lock(self):
        for owner in ('0', '1', '01', '12345678901'):
            with self.subTest(owner=owner):
                box = Sandbox(self)
                lock = Path(box.env['RAG_VERIFY_LOCK'])
                lock.mkdir()
                (lock / 'pid').write_text(owner)
                result = box.run(['bash', '-c', f'. "{VERIFY}/lock.sh"; echo forbidden'],
                                 RAG_VERIFY_LOCK_HELD='1')
                self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assertNotIn('forbidden', result.stdout)
                self.assertEqual((lock / 'pid').read_text(), owner)

    def test_held_lock_is_inherited_not_released(self):
        box = Sandbox(self)
        lock = box.env['RAG_VERIFY_LOCK']
        script = textwrap.dedent(f"""
            . "{VERIFY}/lock.sh"
            bash "{STACK}" down >/dev/null 2>&1
            echo "down=$?"
            [ "$(cat "{lock}/pid" 2>/dev/null)" = "$$" ] && echo held-after-down
            before=$(wc -l < "{box.log}")
            env -u RAG_VERIFY_LOCK_HELD bash "{STACK}" up >/dev/null 2>&1
            echo "second=$?"
            after=$(wc -l < "{box.log}")
            [ "$before" = "$after" ] && echo no-docker-call
        """)
        result = box.run(['bash', '-c', script])
        self.assertIn('down=0', result.stdout, result.stdout + result.stderr)
        self.assertIn('held-after-down', result.stdout)
        self.assertIn('second=3', result.stdout)
        self.assertIn('no-docker-call', result.stdout)
        self.assertFalse(Path(lock).exists(), 'released when the holding shell exits')


class BuildCheckBundleTests(unittest.TestCase):
    """#505: the PR build check stops on a wrong bundle path before it fetches,
    locks or builds. `git` is stubbed too, so a fetch never leaves the host."""

    GIT_STUB = textwrap.dedent(r'''
        #!/usr/bin/env python3
        import json, os, sys
        with open(os.environ['STUB_LOG'], 'a') as log:
            log.write(json.dumps(['git', *sys.argv[1:]]) + '\n')
        if sys.argv[1:3] == ['worktree', 'list']:
            print('worktree /main-checkout')
            sys.exit(0)
        sys.exit(1)
    ''').lstrip()

    def build_check(self, box, *args):
        git = box.bin / 'git'
        git.write_text(self.GIT_STUB)
        git.chmod(0o755)
        return box.run(['bash', str(ROOT / '.claude/skills/rag-pr-review/build-check.sh'), *args])

    def test_a_bad_bundle_path_stops_before_anything_runs(self):
        for name, args in (('no argument', []), ('empty', ['']), ('missing', ['{root}/absent']),
                           ('merged is a file', ['{root}/bundle'])):
            with self.subTest(case=name):
                box = Sandbox(self)
                (box.root / 'bundle').mkdir()
                (box.root / 'bundle/merged').write_text('')
                result = self.build_check(box, *(a.format(root=box.root) for a in args))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertRegex(result.stdout, r"\ASTOP: the bundle path .*/merged'\n\Z")
                self.assertEqual(box.calls(), [])
                self.assertFalse(Path(box.env['RAG_VERIFY_LOCK']).exists())

    def test_a_bundle_path_with_a_space_passes_the_check(self):
        box = Sandbox(self)
        bundle = box.root / 'pr 1'
        (bundle / 'merged').mkdir(parents=True)
        result = self.build_check(box, str(bundle))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(result.stdout, 'STOP: could not fetch develop\n')
        self.assertEqual(box.calls(), [['git', 'worktree', 'list', '--porcelain'],
                                       ['git', '-C', '/main-checkout', 'fetch', '-q', 'origin', 'develop']])


class StackRunTeardownTests(unittest.TestCase):
    """Written by the #153 testing reviewer: `run` always tears the project
    down, after a failing all.sh and after an interrupt, and keeps all.sh's
    exit status."""

    def checkout(self, box, body):
        checkout = box.root / 'checkout'
        (checkout / 'scripts/verify').mkdir(parents=True)
        (checkout / 'docker-compose.yml').write_text('services: {}\n')
        (checkout / 'scripts/verify/all.sh').write_text(body)
        (box.root / 'config.json').write_text(json.dumps(passing_config(checkout, box.exports)))
        return checkout

    def assert_torn_down_after_up(self, box):
        docker = [c[1:] for c in box.calls() if c[0] == 'docker']
        up = max(i for i, c in enumerate(docker) if c[:1] == ['compose'] and 'up' in c)
        downs = [i for i, c in enumerate(docker)
                 if c == ['compose', '-p', 'rag-verify', 'down', '-v', '--remove-orphans']]
        self.assertTrue(any(i > up for i in downs), 'no teardown after the project came up')
        self.assertFalse(box.exports.exists())

    def test_failing_suite_is_torn_down_and_keeps_its_status(self):
        box = Sandbox(self)
        checkout = self.checkout(box, 'echo "all.sh project=$COMPOSE_PROJECT_NAME api=$RAG_API exports=$RAG_EXPORTS_DIR"\nexit 7\n')
        result = box.run(['bash', str(STACK), 'run', '--checkout', str(checkout)],
                         STUB_UP_OK='1', STUB_CURL_CODE='200')
        self.assertEqual(result.returncode, 7, result.stdout + result.stderr)
        self.assertIn('all.sh project=rag-verify api=http://localhost:8081/api', result.stdout)
        self.assertIn(f'exports={box.exports}', result.stdout)
        self.assertIn('verify project rag-verify removed', result.stdout)
        self.assert_torn_down_after_up(box)

    def test_interrupt_tears_down(self):
        if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
            # #1103: a background job of a non-interactive shell starts with
            # SIGINT ignored, and bash can't trap a signal ignored on entry.
            self.skipTest('SIGINT is ignored in this process (a background job), so bash cannot trap it')
        box = Sandbox(self)
        marker = box.root / 'all-started'
        checkout = self.checkout(box, f'touch "{marker}"\nsleep 30\nexit 0\n')
        env = {k: v for k, v in {**box.env, 'STUB_UP_OK': '1', 'STUB_CURL_CODE': '200'}.items()}
        proc = subprocess.Popen(['bash', str(STACK), 'run', '--checkout', str(checkout)], cwd=ROOT, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True)
        try:
            for _ in range(200):
                if marker.exists():
                    break
                import time; time.sleep(0.05)
            self.assertTrue(marker.exists(), 'all.sh never started')
            os.killpg(proc.pid, signal.SIGINT)
            out, err = proc.communicate(timeout=60)
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
        self.assertEqual(proc.returncode, 130, out + err)
        self.assertIn('verify project rag-verify removed', out)
        self.assert_torn_down_after_up(box)
        self.assertFalse(Path(box.env['RAG_VERIFY_LOCK']).exists(), 'the verify lock is released')


def alive(pid):
    """True while pid runs (a zombie, already dead, counts as gone)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    state = subprocess.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith('Z')


class StackRunSuiteGroupTests(unittest.TestCase):
    """#184: `run` stops the suite's whole process group before it tears the
    project down, so no suite outlives the run that started it."""

    checkout = StackRunTeardownTests.checkout
    assert_torn_down_after_up = StackRunTeardownTests.assert_torn_down_after_up

    def wait_for(self, path):
        import time
        for _ in range(200):
            if path.exists() and path.read_text().strip():
                return int(path.read_text().split()[0])
            time.sleep(0.05)
        self.fail(f'{path} never appeared')

    def assert_gone(self, *pids):
        import time
        for _ in range(100):
            if not any(alive(p) for p in pids):
                return
            time.sleep(0.05)
        self.fail(f'still running: {[p for p in pids if alive(p)]}')

    def start(self, box, checkout):
        env = {**box.env, 'STUB_UP_OK': '1', 'STUB_CURL_CODE': '200'}
        proc = subprocess.Popen(['bash', str(STACK), 'run', '--checkout', str(checkout)], cwd=ROOT, env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                start_new_session=True)
        self.addCleanup(lambda: proc.poll() is None and (os.killpg(proc.pid, signal.SIGKILL), proc.wait()))
        return proc

    def test_a_background_child_left_by_the_suite_is_stopped(self):
        box = Sandbox(self)
        child = box.root / 'child.pid'
        checkout = self.checkout(box, f'sleep 300 &\necho $! > "{child}"\nexit 0\n')
        # Registered before the run: when the group isn't stopped, box.run
        # times out on the child's inherited pipe and the child would be left.
        self.addCleanup(lambda: child.exists() and alive(int(child.read_text()))
                        and os.kill(int(child.read_text()), signal.SIGKILL))
        result = box.run(['bash', str(STACK), 'run', '--checkout', str(checkout)],
                         STUB_UP_OK='1', STUB_CURL_CODE='200')
        pid = int(child.read_text())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_gone(pid)
        self.assert_torn_down_after_up(box)

    def test_term_to_stack_alone_stops_the_suite_at_once(self):
        box = Sandbox(self)
        pids = box.root / 'pids'
        checkout = self.checkout(box, f'sleep 300 &\necho "$$ $!" > "{pids}"\nsleep 30\nexit 0\n')
        proc = self.start(box, checkout)
        self.wait_for(pids)
        suite, child = map(int, pids.read_text().split())
        self.addCleanup(lambda: [alive(p) and os.kill(p, signal.SIGKILL) for p in (suite, child)])
        os.kill(proc.pid, signal.SIGTERM)      # stack.sh only, not its group
        out, err = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 143, out + err)
        self.assert_gone(suite, child)
        self.assertIn('verify project rag-verify removed', out)
        self.assert_torn_down_after_up(box)
        self.assertFalse(Path(box.env['RAG_VERIFY_LOCK']).exists(), 'the verify lock is released')

    def test_term_between_fork_and_pid_registration_stops_the_suite(self):
        for sig, code in (('TERM', 143), ('INT', 130)):
            with self.subTest(signal=sig):
                if sig == 'INT' and signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
                    # #1103: a background job of a non-interactive shell starts with
                    # SIGINT ignored, and bash can't trap a signal ignored on entry.
                    self.skipTest('SIGINT is ignored in this process (a background job), so bash cannot trap it')
                box = Sandbox(self)
                child = box.root / 'child.pid'
                checkout = self.checkout(box, f'echo $$ > "{child}"\nsleep 300\n')
                instrumented = box.root / 'stack.sh'
                source = STACK.read_text()
                source = re.sub(r'^HARNESS=.*$', f'HARNESS="{ROOT}"', source, count=1, flags=re.M)
                source = source.replace('    SUITE=$!', f'    kill -{sig} $$\n    SUITE=$!')
                instrumented.write_text(source)
                # The suite leads its own process group: kill the group, so a
                # failing run doesn't leave the suite's sleep 300 behind.
                self.addCleanup(lambda child=child: child.exists() and alive(int(child.read_text()))
                                and os.killpg(int(child.read_text()), signal.SIGKILL))
                result = box.run(['bash', str(instrumented), 'run', '--checkout', str(checkout)],
                                 STUB_UP_OK='1', STUB_CURL_CODE='200')
                self.assertEqual(result.returncode, code, result.stdout + result.stderr)
                if child.exists(): self.assert_gone(int(child.read_text()))
                self.assert_torn_down_after_up(box)

    def test_background_output_signal_cannot_stop_suite(self):
        box = Sandbox(self)
        checkout = self.checkout(box, 'kill -TTOU $$\necho output-survived\n')
        proc = self.start(box, checkout)
        out, err = proc.communicate(timeout=15)
        self.assertEqual(proc.returncode, 0, out + err)
        self.assertIn('output-survived', out)
        self.assert_torn_down_after_up(box)

    def test_the_suite_reads_no_terminal(self):
        # With job control on, a background job keeps the caller's stdin. From
        # an interactive terminal the suite's first read (docker compose exec
        # -T) is then stopped by SIGTTIN and the run hangs, so stack.sh gives
        # the suite /dev/null. Data on stack.sh's stdin must not reach it.
        box = Sandbox(self)
        seen = box.root / 'stdin'
        checkout = self.checkout(box, f'if read -r line; then echo "read:$line"; else echo eof; fi > "{seen}"\n')
        env = {k: v for k, v in {**box.env, 'STUB_UP_OK': '1', 'STUB_CURL_CODE': '200'}.items() if v is not None}
        result = subprocess.run(['bash', str(STACK), 'run', '--checkout', str(checkout)], cwd=ROOT, env=env,
                                input='from-the-terminal\n', capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(seen.read_text().strip(), 'eof')

    def test_the_suite_is_stopped_before_the_teardown(self):
        box = Sandbox(self)
        started = box.root / 'started'
        checkout = self.checkout(box, textwrap.dedent(f'''\
            trap 'echo '"'"'["suite", "terminated"]'"'"' >> "$STUB_LOG"; exit 143' TERM
            echo $$ > "{started}"
            sleep 30 & wait
            '''))
        proc = self.start(box, checkout)
        self.wait_for(started)
        os.kill(proc.pid, signal.SIGTERM)
        out, err = proc.communicate(timeout=15)
        calls = box.calls()
        self.assertIn(['suite', 'terminated'], calls, out + err)
        down = ['docker', 'compose', '-p', 'rag-verify', 'down', '-v', '--remove-orphans']
        last_down = max(i for i, c in enumerate(calls) if c == down)
        self.assertLess(calls.index(['suite', 'terminated']), last_down)


class OtherProjectsTests(unittest.TestCase):
    """#608: `run` warns about other rag-docker Compose projects that are
    running, or with RAG_VERIFY_REFUSE_OTHER_PROJECTS=1 refuses to start."""

    checkout = StackRunTeardownTests.checkout
    NAMES = 'other rag-docker projects are running: rag-docker, rag-kb.'

    def rag_checkout(self, box, name):
        folder = box.root / name
        (folder / 'scripts/verify').mkdir(parents=True)
        (folder / 'docker-compose.yml').write_text('services: {}\n')
        (folder / 'scripts/verify/stack.sh').write_text('')
        return folder

    def running(self, box):
        kb = self.rag_checkout(box, 'kb')
        live = self.rag_checkout(box, 'live')
        verify = self.rag_checkout(box, 'verify-checkout')
        other = box.root / 'other-app'
        other.mkdir()
        (other / 'docker-compose.yml').write_text('services: {}\n')
        rows = [
            ('rag-kb', f'{kb}/docker-compose.yml'),
            ('rag-kb', f'{kb}/docker-compose.yml'),
            ('rag-docker', f'{live}/docker-compose.lan.yml,{live}/docker-compose.yml'),
            ('rag-verify', f'{verify}/docker-compose.yml,{verify}/docker-compose.verify.yml'),
            ('other-app', f'{other}/docker-compose.yml'),
            ('rag-extra', f'{kb}/docker-compose.override.yml'),
        ]
        return ''.join(f'{project}\t{files}\n' for project, files in rows)

    def run_stack(self, box, cmd='run', **env):
        checkout = self.checkout(box, 'echo suite-ran\n')
        argv = ['bash', str(STACK), cmd] + (['--checkout', str(checkout)] if cmd == 'run' else [])
        return box.run(argv, STUB_UP_OK='1', STUB_CURL_CODE='200', **env)

    @staticmethod
    def docker(box):
        return [c[1:] for c in box.calls() if c[0] == 'docker']

    def ps_calls(self, box):
        return [c for c in self.docker(box) if c[:1] == ['ps'] and '--format' in c]

    def test_nothing_running_runs_without_a_warning(self):
        box = Sandbox(self)
        result = self.run_stack(box)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('suite-ran', result.stdout)
        self.assertNotIn('other rag-docker projects', result.stderr)
        ps = self.ps_calls(box)
        self.assertEqual(len(ps), 1, ps)
        self.assertIn('label=com.docker.compose.project.config_files', ps[0])

    def test_other_projects_are_named_in_a_warning_and_the_run_goes_on(self):
        for value in (None, '', '0'):
            with self.subTest(value=value):
                box = Sandbox(self)
                result = self.run_stack(box, STUB_RUNNING=self.running(box),
                                        RAG_VERIFY_REFUSE_OTHER_PROJECTS=value)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('suite-ran', result.stdout)
                self.assertIn(self.NAMES, result.stderr)
                self.assertIn('docker compose -p <name> stop', result.stderr)
                self.assertIn('RAG_VERIFY_REFUSE_OTHER_PROJECTS=1', result.stderr)
                docker = self.docker(box)
                ps = next(i for i, c in enumerate(docker) if c[:1] == ['ps'] and '--format' in c)
                compose = next(i for i, c in enumerate(docker) if c[:1] == ['compose'])
                self.assertLess(ps, compose)

    def test_opted_in_refuses_before_anything_is_built(self):
        box = Sandbox(self)
        result = self.run_stack(box, STUB_RUNNING=self.running(box), RAG_VERIFY_REFUSE_OTHER_PROJECTS='1')
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn(self.NAMES, result.stderr)
        self.assertIn('docker compose -p <name> stop', result.stderr)
        self.assertNotIn('suite-ran', result.stdout)
        self.assertFalse([c for c in self.docker(box) if c[:1] == ['compose']])
        self.assertFalse(Path(box.env['RAG_VERIFY_LOCK']).exists(), 'the verify lock is released')

    def test_opted_in_with_nothing_running_runs(self):
        box = Sandbox(self)
        result = self.run_stack(box, RAG_VERIFY_REFUSE_OTHER_PROJECTS='1')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('suite-ran', result.stdout)

    def test_other_values_are_refused_before_any_docker_command(self):
        for value in ('yes', '2', 'true', ' 1'):
            with self.subTest(value=value):
                box = Sandbox(self)
                result = self.run_stack(box, STUB_RUNNING=self.running(box),
                                        RAG_VERIFY_REFUSE_OTHER_PROJECTS=value)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn('RAG_VERIFY_REFUSE_OTHER_PROJECTS', result.stderr)
                self.assertEqual(self.docker(box), [])

    def test_up_does_not_check(self):
        box = Sandbox(self)
        self.run_stack(box, cmd='up', STUB_RUNNING=self.running(box), RAG_VERIFY_REFUSE_OTHER_PROJECTS='1')
        self.assertTrue(self.docker(box), 'up called Docker')
        self.assertEqual(self.ps_calls(box), [])

    def test_down_does_not_check(self):
        box = Sandbox(self)
        result = self.run_stack(box, cmd='down', STUB_RUNNING=self.running(box),
                                RAG_VERIFY_REFUSE_OTHER_PROJECTS='1')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.docker(box), 'down called Docker')
        self.assertEqual(self.ps_calls(box), [])
        self.assertNotIn('other rag-docker projects', result.stderr)

    def test_a_failed_docker_ps_finds_nothing(self):
        # A failed `docker ps` neither warns nor refuses, even when opted in.
        for value in ('0', '1'):
            with self.subTest(value=value):
                box = Sandbox(self)
                result = self.run_stack(box, STUB_PS_FAIL='1', RAG_VERIFY_REFUSE_OTHER_PROJECTS=value)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn('suite-ran', result.stdout)
                self.assertNotIn('other rag-docker projects', result.stderr)
                self.assertEqual(len(self.ps_calls(box)), 1)


class CraftedPackageWriteTests(unittest.TestCase):
    """#184: a package the host writes for the API to import is written under
    a .part name in the same folder and renamed into place, because on Docker
    Desktop the container can read a freshly closed bind-mounted file as empty."""

    def test_every_crafted_package_is_renamed_into_place(self):
        for name, var, count in (('05_transfer.sh', 'part', 6), ('retrieval_settings.py', 'part', 1),
                                 ('legacy_retrieval.py', 'partial', 1)):
            with self.subTest(file=name):
                source = (VERIFY / name).read_text()
                opened = re.findall(r"tarfile\.open\(([^,()]+), ['\"]w:gz['\"]\)", source)
                self.assertEqual(len(opened), count, opened)
                self.assertEqual(set(opened), {var}, 'written straight to the final name')
                self.assertEqual(source.count(var + '.replace('), count)


class RetrievalSettingsRequestTests(unittest.TestCase):
    """#1161: a request the API refuses shows which one and why, and is not
    sent again, so a refusal the suite meets is never hidden by a retry."""

    def test_a_refused_request_prints_the_response_and_fails(self):
        seen = []
        body = json.dumps({'detail': {'error_code': 'IMPORT_IN_PROGRESS', 'message': 'Already running.'}})

        class Refuse(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.command, self.path))
                self.send_response(409)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())

            do_POST = do_GET

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(('127.0.0.1', 0), Refuse)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        spec = importlib.util.spec_from_file_location('retrieval_settings', VERIFY / 'retrieval_settings.py')
        module = importlib.util.module_from_spec(spec)
        self.addCleanup(setattr, sys, 'path', list(sys.path))
        spec.loader.exec_module(module)
        errors = io.StringIO()
        with unittest.mock.patch.object(module.auth_headers, 'headers',
                                        return_value={'Cookie': 'rag_session=not-for-the-log'}), \
             contextlib.redirect_stderr(errors), \
             self.assertRaises(urllib.error.HTTPError) as raised:
            module.run(f'http://127.0.0.1:{server.server_port}', 'VFY_Any', 'unused.tar.gz')
        raised.exception.close()
        self.assertEqual(raised.exception.code, 409)
        self.assertEqual(seen, [('GET', '/retrieval/config/VFY_Any')])
        self.assertEqual(errors.getvalue(), f'GET /retrieval/config/VFY_Any: HTTP 409: {body}\n')


@unittest.skipUnless(shutil.which('sha256sum'), 'needs sha256sum (it runs in the ollama image)')
class ModelSyncTests(unittest.TestCase):
    """Written by the #153 testing reviewer: the SYNC script that keeps
    rag-verify-ollama-models in step with the live store copies, repairs and
    removes, and never writes to the live side."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(os.path.realpath(temp.name))
        self.live, self.copy = root / 'L', root / 'C'
        self.live.mkdir()
        self.copy.mkdir()
        blocks = re.findall(r"^SYNC='(.*?)'$", STACK.read_text(), re.S | re.M)
        self.assertEqual(len(blocks), 1, 'stack.sh must hold exactly one SYNC block')
        self.script = blocks[0].replace('/live', str(self.live)).replace('/copy', str(self.copy))
        import hashlib
        self.blob_body = b'model weights'
        digest = hashlib.sha256(self.blob_body).hexdigest()
        self.blob = f'models/blobs/sha256-{digest}'
        self.manifest = 'models/manifests/registry/library/m/latest'
        for rel, body in ((self.blob, self.blob_body), (self.manifest, b'{"layers": []}')):
            (self.live / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.live / rel).write_bytes(body)

    def sync(self):
        result = subprocess.run(['bash', '-c', self.script], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def snapshot(self, base):
        return {str(p.relative_to(base)): (p.read_bytes(), p.stat().st_mtime_ns)
                for p in sorted(base.rglob('*')) if p.is_file()}

    def assert_same_files(self):
        self.assertEqual({k: v[0] for k, v in self.snapshot(self.live).items()},
                         {k: v[0] for k, v in self.snapshot(self.copy).items()})

    def test_copy_then_unchanged(self):
        before = self.snapshot(self.live)
        self.assertIn('copied=2 repaired=0 removed=0', self.sync().stdout)
        self.assert_same_files()
        self.assertIn('copied=0 repaired=0 removed=0', self.sync().stdout)
        self.assertEqual(self.snapshot(self.live), before, 'the live store was written')

    def test_corrupt_copy_is_repaired(self):
        self.sync()
        (self.copy / self.blob).write_bytes(b'corrupted')
        self.assertIn('copied=0 repaired=1 removed=0', self.sync().stdout)
        self.assert_same_files()

    def test_extra_files_and_empty_folders_are_removed(self):
        self.sync()
        (self.copy / 'models/blobs/sha256-stale').write_bytes(b'old')
        (self.copy / 'models/empty/deeper').mkdir(parents=True)
        self.assertIn('copied=0 repaired=0 removed=1', self.sync().stdout)
        self.assert_same_files()
        self.assertFalse((self.copy / 'models/empty').exists())

    def test_symlink_in_the_copy_is_replaced_not_followed(self):
        outside = self.copy.parent / 'outside.txt'
        outside.write_bytes(b'untouched')
        (self.copy / self.manifest).parent.mkdir(parents=True)
        (self.copy / self.manifest).symlink_to(outside)
        self.assertIn('copied=2', self.sync().stdout)
        self.assertFalse((self.copy / self.manifest).is_symlink())
        self.assertEqual(outside.read_bytes(), b'untouched')
        self.assert_same_files()

    def test_directory_symlink_in_the_copy_is_removed_not_followed(self):
        # #156: a directory symlink planted in the copy is deleted before the
        # sync, so one sync completes the copy and its target is left alone.
        outside = self.copy.parent / 'outside'
        outside.mkdir()
        (outside / 'keep.txt').write_bytes(b'untouched')
        (self.copy / 'models').mkdir()
        (self.copy / 'models/manifests').symlink_to(outside, target_is_directory=True)
        result = self.sync()
        self.assertIn('copied=2 repaired=0 removed=1', result.stdout)
        self.assertFalse((self.copy / 'models/manifests').is_symlink())
        self.assertTrue((self.copy / 'models/manifests').is_dir())
        self.assert_same_files()
        self.assertEqual(sorted(p.name for p in outside.iterdir()), ['keep.txt'])
        self.assertEqual((outside / 'keep.txt').read_bytes(), b'untouched')

    def test_a_live_blob_that_does_not_match_its_name_warns(self):
        bad = self.live / 'models/blobs/sha256-0000'
        bad.write_bytes(b'x')
        self.assertIn('does not match its name', self.sync().stderr)


class ExternalOllamaNoModelWritesTests(unittest.TestCase):
    """An external Ollama is shared (#673): no verify suite may pull or delete a
    model in it. `stack.sh run --external-ollama <suites>` runs any suite named,
    so each suite that pulls or deletes a model, itself or through a helper,
    must skip when RAG_VERIFY_EXTERNAL_OLLAMA is 1."""

    WRITES = re.compile(r'/api/(pull|delete|create|copy|push)\b|ollama\s+(pull|rm|cp|create|push)\b')
    GATE = re.compile(r'RAG_VERIFY_EXTERNAL_OLLAMA')

    @staticmethod
    def code(text):
        return '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('#'))

    def suites_that_write(self):
        writers = {}
        files = sorted(VERIFY.glob('*.sh')) + sorted(VERIFY.glob('*.py'))
        for path in files:
            if path.name in ('stack.sh', 'all.sh', 'lib.sh'):
                continue
            if self.WRITES.search(self.code(path.read_text())):
                writers[path.name] = path
        suites = {}
        for suite in sorted(VERIFY.glob('[0-9][0-9]_*.sh')):
            text = suite.read_text()
            hit = [name for name in writers if name == suite.name or name in text]
            if hit:
                suites[suite.name] = (text, hit)
        return suites

    def test_a_suite_that_writes_models_skips_in_external_mode(self):
        suites = self.suites_that_write()
        self.assertIn('23_llm_split.sh', suites, 'expected llm_split.py to be found as a writer')
        for name, (text, hit) in suites.items():
            with self.subTest(suite=name):
                self.assertRegex(self.code(text), self.GATE,
                              f'{name} pulls or deletes a model (through {hit}) but never '
                              'checks RAG_VERIFY_EXTERNAL_OLLAMA, so stack.sh run '
                              '--external-ollama would write to the shared Ollama')


class LlmSplitExternalSkipTests(unittest.TestCase):
    """Suite 23 pulls and deletes a model (#671), so in external-Ollama mode it
    skips before it reaches Docker, the API or Ollama (#673)."""

    def test_it_skips_with_the_reason_and_calls_nothing(self):
        sandbox = Sandbox(self)
        fixtures = sandbox.root / 'fixtures'
        fixtures.mkdir()
        out = sandbox.run(['bash', str(VERIFY / '23_llm_split.sh')],
                          RAG_VERIFY_EXTERNAL_OLLAMA='1', RAG_FIXTURES=str(fixtures),
                          RAG_API='http://localhost:8081/api', COMPOSE_PROJECT_NAME='rag-verify')
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn('SKIP', out.stdout)
        self.assertIn('external-Ollama mode: this suite pulls and deletes qwen2.5:0.5b', out.stdout)
        self.assertIn('rag-docker never writes models to it (#673)', out.stdout)
        self.assertIn('0 passed, 0 failed, 1 skipped', out.stdout)
        self.assertEqual(sandbox.calls(), [], 'no docker or curl call in external-Ollama mode')


def suite_function(suite, start, end='\n}\n'):
    """The text of one shell function of a verify suite, from `start` to its closing brace."""
    text = (VERIFY / suite).read_text()
    assert text.count(start) == 1, (suite, start)
    first = text.index(start)
    return text[first:text.index(end, first) + len(end)]


# A scripted `curl` for a sliced suite helper: it records its arguments, writes
# $BODY (when set) to the -o file, prints $CODE and exits $EXIT, as curl does.
CURL_STUB = textwrap.dedent(r"""
    curl() {
      local out="" prev="" a
      for a in "$@"; do [ "$prev" = -o ] && out="$a"; prev="$a"; done
      printf 'curl' >> "$CALLS"; printf '\x1f%s' "$@" >> "$CALLS"; echo >> "$CALLS"
      [ -n "${BODY+set}" ] && [ -n "$out" ] && printf '%s' "$BODY" > "$out"
      printf '%s' "$CODE"
      return "$EXIT"
    }
""")


class IngestUploadFailureTests(unittest.TestCase):
    """#268: 02_ingest.sh's ingest() on a failed upload, run on the host with curl scripted.

    It prints curl's exit code, the HTTP status and the body, returns 1, and
    leaves {} in the job file, never a previous job's record.
    """

    PREVIOUS = '{"job_id":"old","status":"completed","chunks_stored":9}'

    def run_ingest(self, code, exit_status=0, body=None, previous=None):
        box = Sandbox(self)
        job = box.root / 'vfy_job.json'
        calls = box.root / 'calls'
        if previous is not None:
            job.write_text(previous)
        function = suite_function('02_ingest.sh', 'ingest() {').replace('/tmp/vfy_job.json', str(job))
        stubs = CURL_STUB + textwrap.dedent(r"""
            wait_for_job() { printf 'wait_for_job\x1f%s\n' "$*" >> "$CALLS"; echo completed; }
            api_get() { printf 'api_get\x1f%s\n' "$*" >> "$CALLS"; printf '{"job_id":"j_1","status":"completed"}'; }
        """)
        env = dict(API='http://localhost:9/api', CALLS=str(calls), CODE=code, EXIT=str(exit_status))
        if body is not None:
            env['BODY'] = body
        result = box.run(['bash', '-c', f'{stubs}\n{function}\n'
                          'ingest VfyIngest fixed 200 40 a.txt b.txt; echo "RC=$?"'], **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = calls.read_text().splitlines() if calls.exists() else []
        return result, job.read_text() if job.exists() else None, lines

    def test_an_http_error_prints_its_status_and_body_and_leaves_an_empty_record(self):
        body = '{"error":{"code":"INVALID_PARAMETER","message":"chunk_size"}}'
        result, job, lines = self.run_ingest('422', body=body, previous=self.PREVIOUS)
        self.assertIn('RC=1', result.stdout)
        self.assertIn('Upload failed: curl exit=0 HTTP=422; response body follows:\n' + body, result.stderr)
        self.assertEqual(job, '{}')
        self.assertEqual([line.split('\x1f')[0] for line in lines], ['curl'])

    def test_a_transport_failure_never_leaves_the_previous_record(self):
        result, job, _ = self.run_ingest('000', exit_status=7, previous=self.PREVIOUS)
        self.assertIn('RC=1', result.stdout)
        self.assertIn('Upload failed: curl exit=7 HTTP=000; response body follows:\n', result.stderr)
        self.assertNotIn('"old"', result.stderr)
        self.assertNotIn('No such file', result.stderr)
        self.assertEqual(job, '{}')

    def test_a_success_status_without_a_job_id_fails(self):
        result, job, _ = self.run_ingest('200', body='{"status":"queued"}', previous=self.PREVIOUS)
        self.assertIn('RC=1', result.stdout)
        self.assertIn('curl exit=0 HTTP=200', result.stderr)
        self.assertEqual(job, '{}')

    def test_an_accepted_upload_waits_and_saves_the_job_record(self):
        result, job, lines = self.run_ingest('202', body='{"job_id":"j_1"}', previous=self.PREVIOUS)
        self.assertIn('RC=0', result.stdout)
        self.assertNotIn('Upload failed', result.stderr)
        self.assertEqual(job, '{"job_id":"j_1","status":"completed"}')
        self.assertEqual(lines[1:], ['wait_for_job\x1f/ingest/job/j_1 900', 'api_get\x1f/ingest/job/j_1'])
        request = lines[0].split('\x1f')[1:]
        self.assertEqual(request[request.index('-X') + 1], 'POST')
        self.assertIn('http://localhost:9/api/ingest/upload', request)
        self.assertIn('files=@a.txt', request)
        self.assertIn('files=@b.txt', request)


class BusyJobDetailTests(unittest.TestCase):
    """#595: the detail of 02_ingest.sh's "the ingest job still completes" survives any job record."""

    def detail(self, record):
        text = (VERIFY / '02_ingest.sh').read_text()
        at = text.index('check "the ingest job still completes"')
        start = text.index('$(python3 -c "', at) + len('$(python3 -c "')
        code = text[start:text.index('")"', start)]
        box = Sandbox(self)
        path = box.root / 'vfy_busy_job.json'
        if record is not None:
            path.write_text(record)
        result = box.run(['python3', '-c', code.replace('/tmp/vfy_busy_job.json', str(path))])
        self.assertEqual((result.returncode, result.stderr), (0, ''))
        return result.stdout.strip()

    def test_an_object_record_gives_its_failures_and_errors(self):
        self.assertEqual(self.detail('{"files_failed": 1, "errors": ["x.txt: boom"]}'),
                         'files_failed=1 errors=["x.txt: boom"]')

    def test_a_record_that_is_not_an_object_falls_back_to_its_text(self):
        for record in ('["a", "b"]', '"busy"', 'null', '42'):
            with self.subTest(record=record):
                self.assertEqual(self.detail(record + '\n'), 'job record is not an object: ' + record)

    def test_the_fallback_is_bounded(self):
        out = self.detail(json.dumps(['x' * 50] * 20))
        self.assertEqual(len(out), len('job record is not an object: ') + 300)

    def test_an_unreadable_record_says_so(self):
        self.assertEqual(self.detail('not json'), 'job record unreadable')
        self.assertEqual(self.detail(None), 'job record unreadable')


class AnswerLengthTests(unittest.TestCase):
    """#595: 03_query.sh's ask keeps the HTTP status, and answer_length's detail shows it."""

    OLD = '{"answer":"an old answer from an earlier request"}'

    def ask(self, code, exit_status=0, body=None):
        box = Sandbox(self)
        answer, status, calls = box.root / 'vfy_ans.json', box.root / 'vfy_ans.code', box.root / 'calls'
        answer.write_text(self.OLD)
        status.write_text('200')
        functions = (suite_function('03_query.sh', 'ask() {')
                     + suite_function('03_query.sh', 'answer_length() {', 'ENDPY\n}\n'))
        functions = functions.replace('/tmp/vfy_ans.json', str(answer)).replace('/tmp/vfy_ans.code', str(status))
        stubs = CURL_STUB + '_rag_require_lock_owner() { echo lock >> "$CALLS"; }\n'
        env = dict(API='http://localhost:9/api', C='VfyQuery', CALLS=str(calls), CODE=code, EXIT=str(exit_status))
        if body is not None:
            env['BODY'] = body
        result = box.run(['bash', '-c', f'{stubs}\n{functions}\nask flat end_user false; answer_length $?'], **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = calls.read_text().splitlines()
        return result.stdout.strip(), status.read_text() if status.exists() else None, lines

    def test_an_answer_gives_its_length_and_the_status_is_kept(self):
        out, status, lines = self.ask('200', body='{"answer":"Managers approve overtime."}')
        self.assertEqual(out, str(len('Managers approve overtime.')))
        self.assertEqual(status, '200')
        self.assertEqual([line.split('\x1f')[0] for line in lines], ['lock', 'curl'])
        request = lines[1].split('\x1f')[1:]
        self.assertEqual(request[request.index('-m') + 1], '600')
        self.assertEqual(request[request.index('-X') + 1], 'POST')
        self.assertIn('http://localhost:9/api/query', request)
        self.assertEqual(json.loads(request[request.index('-d') + 1]),
                         {'question': 'who approves overtime?', 'collection': 'VfyQuery', 'retrieval_mode': 'flat',
                          'top_k': 3, 'alpha': 0.5, 'include_citations': False, 'response_format': 'end_user'})

    def test_an_error_body_gives_the_status_and_the_body(self):
        out, _, _ = self.ask('500', body='{"error": {"code": "LLM_UNAVAILABLE"}}')
        self.assertEqual(out, 'error: HTTP 500: {"error": {"code": "LLM_UNAVAILABLE"}}')

    def test_an_empty_body_gives_the_status(self):
        out, _, _ = self.ask('200', body='')
        self.assertEqual(out, 'error: no response (curl exit 0, HTTP 200)')

    def test_a_transport_failure_never_reads_the_old_answer(self):
        out, status, _ = self.ask('000', exit_status=28)
        self.assertEqual(out, 'error: no response (curl exit 28, HTTP 000)')
        self.assertEqual(status, '000')

if __name__ == '__main__':
    unittest.main()
