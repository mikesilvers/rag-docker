"""Host-only check that the API keeps idle connections longer than the proxy (#1143).

nginx reuses idle connections to the API. If uvicorn closes one first, a POST
nginx is just sending on it gets a 502, and nginx doesn't repeat a POST. So
uvicorn's --timeout-keep-alive (api/Dockerfile) must be longer than nginx's
keepalive_timeout for the API, in proxy/nginx.conf and in proxy/nginx.lan.conf
(SPECIFICATIONS.md 2.2). Both must be set: a default can change with an image.

Standard library only; no Docker or stack needed.
Run: python3 scripts/tests/test_proxy_keepalive.py
"""
from pathlib import Path
import json
import re
import unittest

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = 'api/Dockerfile'
PROXIES = ('proxy/nginx.conf', 'proxy/nginx.lan.conf')


def read(name):
    return (ROOT / name).read_text()


def proxy_timeout(text, name):
    """Seconds nginx keeps an idle connection to the API, from `upstream api`."""
    text = re.sub(r'#[^\n]*', '', text)
    block = re.search(r'\bupstream\s+api\s*\{([^}]*)\}', text)
    assert block, name + ' has no `upstream api` block'
    values = re.findall(r'\bkeepalive_timeout\s+([^;]*);', block.group(1))
    assert len(values) == 1, name + ' must set keepalive_timeout once in `upstream api`'
    value = re.fullmatch(r'(\d+)([sm]?)', values[0].strip())
    assert value, '{}: keepalive_timeout {} is not whole seconds or minutes'.format(name, values[0])
    return int(value.group(1)) * (60 if value.group(2) == 'm' else 1)


def api_timeout(text):
    """Seconds uvicorn keeps an idle connection, from the Dockerfile's last CMD."""
    commands = re.findall(r'^CMD\s+(\[.*\])\s*$', text, re.M)
    assert commands, DOCKERFILE + ' has no CMD in JSON form'
    command = json.loads(commands[-1])
    assert command.count('--timeout-keep-alive') == 1, DOCKERFILE + ' must set --timeout-keep-alive once'
    return int(command[command.index('--timeout-keep-alive') + 1])


def order_error(proxy, api, name):
    """Why the two values are in the wrong order, or None."""
    if api > proxy:
        return None
    return ('{} closes an idle connection after {} s, so {} must keep it longer than that, not {} s: '
            'otherwise a POST can get a 502 (#1143)'.format(name, proxy, DOCKERFILE, api))


def service_keys(text, service):
    """The keys a compose file sets directly on a service."""
    keys, section, inside = [], None, False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if not line.startswith(' '):
            section, inside = line.split(':')[0], False
        elif re.match(r'  \S', line):
            inside = section == 'services' and line.split(':')[0].strip() == service
        elif inside and re.match(r'    [\w-]+:', line):
            keys.append(line.split(':')[0].strip())
    return keys


class KeepaliveOrderTests(unittest.TestCase):
    def test_the_api_keeps_an_idle_connection_longer_than_each_proxy(self):
        api = api_timeout(read(DOCKERFILE))
        for name in PROXIES:
            with self.subTest(name=name):
                self.assertIsNone(order_error(proxy_timeout(read(name), name), api, name))

    def test_no_compose_file_replaces_the_api_command(self):
        # The Dockerfile's CMD is what runs only while no compose file sets its own.
        files = sorted(ROOT.glob('docker-compose*.yml'))
        self.assertIn('build', service_keys(read('docker-compose.yml'), 'api'))
        for path in files:
            with self.subTest(name=path.name):
                self.assertEqual({'command', 'entrypoint'} & set(service_keys(path.read_text(), 'api')), set())


class CheckTests(unittest.TestCase):
    """The helpers report the mistakes this file is for."""

    def test_an_equal_or_shorter_api_value_is_reported(self):
        self.assertIsNone(order_error(60, 75, 'x'))
        for api in (60, 5):
            self.assertIn('502', order_error(60, api, 'x'))

    def test_a_missing_proxy_value_is_reported(self):
        for body in ('server api:8000;', 'server api:8000;\n# keepalive_timeout 60s;\n'):
            with self.subTest(body=body), self.assertRaisesRegex(AssertionError, 'p.conf must set keepalive_timeout'):
                proxy_timeout('keepalive_timeout 65;\nupstream api {' + body + '}\n'
                              'upstream ui { keepalive_timeout 60s; }', 'p.conf')

    def test_a_missing_api_value_is_reported(self):
        with self.assertRaisesRegex(AssertionError, 'must set --timeout-keep-alive'):
            api_timeout('# --timeout-keep-alive 75\nCMD ["uvicorn", "main:app"]\n')

    def test_proxy_units(self):
        for value, seconds in (('60', 60), ('60s', 60), ('2m', 120)):
            self.assertEqual(proxy_timeout('upstream api { keepalive_timeout ' + value + '; }', 'x'), seconds)
        with self.assertRaisesRegex(AssertionError, '500ms'):
            proxy_timeout('upstream api { keepalive_timeout 500ms; }', 'x')

    def test_a_compose_command_on_the_api_is_found(self):
        text = 'services:\n  api:\n    # note\n    command: [x]\n  ui:\n    entrypoint: [y]\nvolumes:\n  api:\n    name: z\n'
        self.assertEqual(service_keys(text, 'api'), ['command'])


class ImplementationCopyTests(unittest.TestCase):
    def test_embedded_copies_match(self):
        document = read('IMPLEMENTATION.md')
        for name in (DOCKERFILE,) + PROXIES:
            with self.subTest(name=name):
                copy = re.search(r'^### ' + re.escape(name) + r'\n\n```[a-z]*\n(.*?)\n```$', document, re.S | re.M)
                self.assertIsNotNone(copy, 'IMPLEMENTATION.md embeds no copy of ' + name)
                self.assertEqual(copy.group(1), read(name).rstrip('\n'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
