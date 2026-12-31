"""The encrypted backup and restore scripts (#848), on throwaway volumes.

scripts/backup.sh streams each data volume through tar and age in a container
of the age image (scripts/age), encrypted to a new X25519 key pair per volume,
and scripts/restore.sh refuses a missing or wrong key, or a damaged archive,
before it stops or empties anything. This runs both for real, with the docker
CLI, on volumes it creates under its own random project name (rd848t<hex>,
with compose's labels) and removes afterwards, never a stack's. The scripts run
from a scratch git checkout holding copies of them, with HOME set to a
temporary folder, so nothing is written into this checkout or the real home.

It checks: a backup then a restore gives back every file, folder, link, mode
and owner; a missing volume is skipped; the project's running containers are
stopped, not removed; every key differs, within a run and between runs; the
backup folder holds only the encrypted archives and their keys, 0700 and 0600,
with no unencrypted archive and no key in the output; the refusals (a wrong
key, a missing key file, a damaged or cut archive) leave the volume and the
running container as they were; the prefix and location rules; the project name
is the one Compose uses in the checkout, and nothing is done when Compose can't
give it (#1121); the closing hint gives the command the stack was started with
(#1131); --restart starts again what the backup stopped, and only that, also
after a failure or an interruption, and refuses before stopping anything when it
couldn't (#1122); no value from .env is printed; and, without Docker, the image pins and `*.key` in .gitignore.

Needs the docker CLI (skipped, with a message, only when it is missing); the
age image is built once if this machine doesn't have it (network). A docker or
build failure fails it.
Run: python3 scripts/tests/test_backup_scripts.py
"""
from pathlib import Path
import hashlib
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ('scripts/backup.sh', 'scripts/restore.sh', 'scripts/backup-common.sh', 'scripts/age/Dockerfile')
VOLUMES = ('weaviate_data', 'ingest_uploads', 'rag_sources', 'rag_preparation', 'auth_data', 'lan_certs')
PIN = re.compile(r'\balpine:(\d+\.\d+\.\d+)@sha256:[0-9a-f]{64}(?![0-9a-f])')
SECRET = 'AGE-SECRET-KEY-'
ENV_VALUE = 'rd365-not-a-real-secret'
# The scratch checkout's compose file: two services that only sleep.
COMPOSE = '''services:
  web: &service
    image: {image}
    command: [sleep, '600']
    init: true
    network_mode: none
  other: *service
'''
NOTHING = 'Nothing was stopped, emptied or restored.'
DOCKER = shutil.which('docker')
# A listing of a volume: the root's mode and owner, every entry's path, mode,
# owner, size and type, link targets and file digests, made in a container so
# the host's tools don't matter.
LISTING = ('stat -c "root %a %u %g" /data; cd /data && find . -mindepth 1 | sort | while read -r f; do '
           'stat -c "%n %a %u %g %s %F" "$f"; [ -L "$f" ] && echo "-> $(readlink "$f")"; done; '
           'find . -type f | sort | xargs -r sha256sum')
FILL = ('chmod 750 /data && chown 4321:4321 /data && '
        'mkdir -p /data/docs/sub /data/empty && echo "note of $1" > /data/docs/sub/note.txt && '
        'echo "hidden of $1" > /data/.hidden && chmod 640 /data/.hidden && chown 1234:1234 /data/.hidden && '
        'head -c 200000 /dev/urandom > /data/docs/random.bin && ln -s docs/sub/note.txt /data/link')


def docker(*args, **kwargs):
    return subprocess.run([DOCKER] + list(args), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          universal_newlines=True, **kwargs)


def dockerfile():
    return (ROOT / 'scripts/age/Dockerfile').read_text()


DIRECTIVE = re.compile(r'\s*#\s*[A-Za-z][A-Za-z0-9_-]*\s*=')


def age_image(text=None, folder=None):
    """The tag rb_image gives the age image: the age version and the first 12 hex digits of the
    SHA-256 of rb_age_text's text (#856, #862): the Dockerfile's parser directives (the
    `# key=value` lines at its top) and its lines that are neither blank nor a comment, then
    `file <path>` and the SHA-256 of each other file of the folder (`link <path>` and the target
    of a link), in byte order of the path. `folder` is the age folder (scripts/age), `text` its
    Dockerfile's text."""
    folder = ROOT / 'scripts/age' if folder is None else Path(folder)
    text = (folder / 'Dockerfile').read_text() if text is None else text
    version = re.search(r'^RUN apk add --no-cache age=(\S+)$', text, re.M).group(1)
    lines, directives = [], True
    for line in text.splitlines():
        if directives and DIRECTIVE.match(line):
            lines.append(line)
            continue
        directives = False
        if line.strip() and not line.lstrip().startswith('#'):
            lines.append(line)
    hashed = ''.join(line + '\n' for line in lines)
    others = [(p.relative_to(folder).as_posix(), p) for p in folder.rglob('*')
              if (p.is_symlink() or not p.is_dir()) and p != folder / 'Dockerfile']
    for rel, path in sorted(others, key=lambda item: item[0].encode()):
        if path.is_symlink():
            hashed += 'link ' + rel + '\n' + os.readlink(str(path)) + '\n'
        else:
            hashed += 'file ' + rel + '\n' + hashlib.sha256(path.read_bytes()).hexdigest() + '\n'
    digest = hashlib.sha256(hashed.encode()).hexdigest()
    return 'rag-docker-age:' + version + '-' + digest[:12]


# A docker for StaticTests: logs each call; no image exists; a build succeeds.
STUB_DOCKER = """#!/bin/bash
printf '%s\\n' "$*" >> "$STUB_LOG"
case "$1 $2" in
  "image inspect") exit 1 ;;
esac
[ "$1" = build ] && exit 0
exit 99
"""


class StaticTests(unittest.TestCase):
    def test_the_age_image_uses_the_readmes_pinned_alpine(self):
        froms = re.findall(r'^FROM (\S+)$', dockerfile(), re.M)
        self.assertEqual(len(froms), 1, froms)
        self.assertTrue(PIN.fullmatch(froms[0]), 'not pinned by version and digest: ' + froms[0])
        readme_pins = set(m.group(0) for m in PIN.finditer((ROOT / 'README.md').read_text()))
        self.assertEqual(readme_pins, {froms[0]})

    def test_age_is_pinned_to_an_exact_package_version(self):
        self.assertRegex(dockerfile(), r'(?m)^RUN apk add --no-cache age=\d+\.\d+\.\d+-r\d+$')

    def test_the_tag_follows_the_whole_dockerfile(self):
        # Any change of an instruction gives a new tag, so the image is built
        # again rather than reused; a comment or a blank line doesn't (#852, #856).
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder).resolve()
            (folder / 'scripts' / 'age').mkdir(parents=True)
            shutil.copy2(str(ROOT / 'scripts/backup-common.sh'), str(folder / 'scripts'))
            stub = folder / 'bin' / 'docker'
            stub.parent.mkdir()
            stub.write_text(STUB_DOCKER)
            stub.chmod(0o755)
            log = folder / 'docker.log'
            env = dict(os.environ, PATH=str(stub.parent) + os.pathsep + os.environ['PATH'], STUB_LOG=str(log))
            today = dockerfile()
            changed = {
                'a new alpine digest': re.sub(r'@sha256:[0-9a-f]{64}', '@sha256:' + 'ab12' * 16, today),
                'an added instruction': today + 'RUN echo added\n',
                # A parser directive changes the build, so it changes the tag (#862).
                'an added parser directive': '# syntax=docker/dockerfile:1\n' + today,
                'a changed parser directive': '# syntax=docker/dockerfile:1.7\n' + today,
            }
            same = {
                'an added comment': today + '# a comment\n',
                'an added blank line': today + '\n   \n',
                'a changed comment': today.replace('# The age tool', '# The age utility', 1),
                # After the first comment a `# key=value` line is a comment, not a directive.
                'a key=value comment after the first comment':
                    today.replace('\n', '\n# syntax=docker/dockerfile:1\n', 1),
            }
            for name, text in list(changed.items()) + list(same.items()):
                self.assertNotEqual(text, today, name)

            def tag_of(text):
                (folder / 'scripts/age/Dockerfile').write_text(text)
                log.write_text('')
                run = subprocess.run(['bash', '-c', '. scripts/backup-common.sh; rb_image; echo "tag=$RB_IMAGE"'],
                                     cwd=str(folder), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     universal_newlines=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                tag = re.search(r'^tag=(\S+)$', run.stdout, re.M).group(1)
                self.assertEqual(tag, age_image(text, folder / 'scripts/age'))
                self.assertIn('build -q -t {} {}/scripts/age'.format(tag, folder), log.read_text().splitlines())
                return tag

            original = tag_of(today)
            self.assertEqual(original, age_image())
            tags = {tag_of(text) for text in changed.values()}
            self.assertEqual(len(tags), len(changed))
            self.assertNotIn(original, tags)
            for name, text in same.items():
                self.assertEqual(tag_of(text), original, name)
            # Another file in scripts/age is in the build context, so it is in the tag (#862).
            extra = folder / 'scripts/age/extra.txt'
            extra.write_text('one\n')
            added = tag_of(today)
            self.assertNotEqual(added, original)
            self.assertNotIn(added, tags)
            extra.write_text('two\n')
            edited = tag_of(today)
            self.assertNotIn(edited, tags | {original, added})
            extra.unlink()
            self.assertEqual(tag_of(today), original)
            (folder / 'scripts/age/Dockerfile').write_text(re.sub(r'@sha256:[0-9a-f]{64}', '', today))
            log.write_text('')
            run = subprocess.run(['bash', '-c', '. scripts/backup-common.sh; rb_image'], cwd=str(folder), env=env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
            self.assertEqual(run.returncode, 1)
            self.assertIn('scripts/age/Dockerfile names no alpine digest', run.stderr)
            self.assertNotIn('build', log.read_text())

    def test_the_tag_follows_links_and_nested_files_in_the_age_folder(self):
        # rb_age_text hashes every entry of scripts/age but its folders: a file in a
        # subfolder by its path there, and a link by its target, not by what it points
        # at (#862, reviewer).
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder).resolve()
            age = folder / 'scripts' / 'age'
            age.mkdir(parents=True)
            shutil.copy2(str(ROOT / 'scripts/backup-common.sh'), str(folder / 'scripts'))
            (age / 'Dockerfile').write_text(dockerfile())
            stub = folder / 'bin' / 'docker'
            stub.parent.mkdir()
            stub.write_text(STUB_DOCKER)
            stub.chmod(0o755)
            env = dict(os.environ, PATH=str(stub.parent) + os.pathsep + os.environ['PATH'],
                       STUB_LOG=str(folder / 'docker.log'))

            def tag():
                run = subprocess.run(['bash', '-c', '. scripts/backup-common.sh; rb_image; echo "tag=$RB_IMAGE"'],
                                     cwd=str(folder), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     universal_newlines=True)
                self.assertEqual(run.returncode, 0, run.stderr)
                found = re.search(r'^tag=(\S+)$', run.stdout, re.M).group(1)
                self.assertEqual(found, age_image(None, age))
                return found

            original = tag()
            self.assertEqual(original, age_image())
            # An empty subfolder is not in the tag; a file in it is, by its path.
            (age / 'sub').mkdir()
            self.assertEqual(tag(), original)
            (age / 'sub' / 'a.txt').write_text('one\n')
            nested = tag()
            self.assertNotEqual(nested, original)
            (age / 'sub' / 'a.txt').rename(age / 'a.txt')
            moved = tag()
            self.assertNotIn(moved, {original, nested})
            # A link is hashed by its target: a new link, then a new target, each give a new tag.
            (age / 'link').symlink_to('a.txt')
            linked = tag()
            self.assertNotIn(linked, {original, nested, moved})
            (age / 'link').unlink()
            (age / 'link').symlink_to('Dockerfile')
            retargeted = tag()
            self.assertNotIn(retargeted, {original, nested, moved, linked})
            # Removing them all gives today's tag back.
            (age / 'link').unlink()
            (age / 'a.txt').unlink()
            (age / 'sub').rmdir()
            self.assertEqual(tag(), original)

    def test_an_unreadable_entry_in_the_age_folder_stops_before_any_docker_call(self):
        # A find that fails partway (here on a folder it can't read) fails rb_age_text,
        # so the tag is never hashed from part of scripts/age and no image is inspected
        # or built (#937).
        if os.geteuid() == 0:
            self.skipTest('runs as root, where a folder of mode 000 can still be read')
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder).resolve()
            age = folder / 'scripts' / 'age'
            age.mkdir(parents=True)
            shutil.copy2(str(ROOT / 'scripts/backup-common.sh'), str(folder / 'scripts'))
            (age / 'Dockerfile').write_text(dockerfile())
            (age / 'sub').mkdir()
            (age / 'sub' / 'a.txt').write_text('one\n')
            stub = folder / 'bin' / 'docker'
            stub.parent.mkdir()
            stub.write_text(STUB_DOCKER)
            stub.chmod(0o755)
            log = folder / 'docker.log'
            env = dict(os.environ, PATH=str(stub.parent) + os.pathsep + os.environ['PATH'], STUB_LOG=str(log))
            (age / 'sub').chmod(0o000)
            try:
                run = subprocess.run(['bash', '-c', '. scripts/backup-common.sh; rb_image; echo "tag=$RB_IMAGE"'],
                                     cwd=str(folder), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     universal_newlines=True)
            finally:
                (age / 'sub').chmod(0o755)
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            self.assertNotIn('tag=', run.stdout)
            self.assertFalse(log.exists() and log.read_text(), 'docker was called: ' + (
                log.read_text() if log.exists() else ''))

    def test_the_age_listing_leaves_pipefail_off_in_the_caller(self):
        # rb_age_text sets pipefail only in its own subshell (#937): a readable
        # scripts/age still succeeds, and the scripts that source it keep pipefail off,
        # under each bash on this machine (macOS's /bin/bash 3.2 included).
        for bash in sorted({b for b in (shutil.which('bash'), '/bin/bash') if b and os.path.exists(b)}):
            with self.subTest(bash=bash):
                run = subprocess.run([bash, '-c', '. scripts/backup-common.sh; rb_age_text >/dev/null; '
                                      'echo "status=$?"; set -o | grep "^pipefail"'],
                                     cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     universal_newlines=True)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assertIn('status=0', run.stdout, run.stderr)
                self.assertRegex(run.stdout, r'(?m)^pipefail\s+off$', run.stdout + run.stderr)

    def test_the_tag_without_sha256sum_uses_shasum_and_without_either_stops(self):
        # rb_sha256 falls back to shasum where there is no sha256sum, with the same
        # tag, and with neither it stops before building anything (#856).
        tools = {name: shutil.which(name) for name in ('sed', 'awk', 'dirname', 'basename', 'find', 'sort', 'shasum')}
        if not all(tools.values()):
            self.skipTest('missing on this host: ' + ', '.join(n for n, p in tools.items() if not p))
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder).resolve()
            (folder / 'scripts' / 'age').mkdir(parents=True)
            shutil.copy2(str(ROOT / 'scripts/backup-common.sh'), str(folder / 'scripts'))
            (folder / 'scripts/age/Dockerfile').write_text(dockerfile())
            log = folder / 'docker.log'
            for case in ('shasum', 'neither'):
                bin_dir = folder / ('bin-' + case)
                bin_dir.mkdir()
                stub = bin_dir / 'docker'
                stub.write_text(STUB_DOCKER)
                stub.chmod(0o755)
                for name, path in tools.items():
                    if name != 'shasum' or case == 'shasum':
                        (bin_dir / name).symlink_to(path)
                log.write_text('')
                run = subprocess.run([shutil.which('bash'), '-c',
                                      '. scripts/backup-common.sh; rb_image; echo "tag=$RB_IMAGE"'],
                                     cwd=str(folder), env=dict(os.environ, PATH=str(bin_dir), STUB_LOG=str(log)),
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
                if case == 'shasum':
                    self.assertEqual(run.returncode, 0, run.stderr)
                    self.assertIn('tag=' + age_image(), run.stdout.splitlines())
                    self.assertIn('build -q -t {} {}/scripts/age'.format(age_image(), folder),
                                  log.read_text().splitlines())
                else:
                    self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                    self.assertIn('neither sha256sum nor shasum is on PATH', run.stderr)
                    self.assertNotIn('tag=', run.stdout)
                    self.assertNotIn('build', log.read_text())

    def test_gitignore_lists_key_files(self):
        self.assertIn('*.key', (ROOT / '.gitignore').read_text().splitlines())

    def test_git_ignores_a_key_file(self):
        if not shutil.which('git'):
            self.skipTest('git is not on PATH')
        inside = subprocess.run(['git', '-C', str(ROOT), 'rev-parse', '--is-inside-work-tree'],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, universal_newlines=True)
        if inside.stdout.strip() != 'true':
            self.skipTest(str(ROOT) + ' is not a git work tree')
        for name in ('weaviate_data-20261120T000000Z.key', 'backups/x/auth_data-20261120T000000Z.key'):
            result = subprocess.run(['git', '-C', str(ROOT), 'check-ignore', '-q', name])
            self.assertEqual(result.returncode, 0, 'git does not ignore ' + name)


@unittest.skipUnless(DOCKER, 'the docker CLI is not on PATH')
class ScriptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.image = age_image()
        if docker('image', 'inspect', cls.image).returncode != 0:
            built = docker('build', '-q', '-t', cls.image, str(ROOT / 'scripts/age'))
            assert built.returncode == 0, built.stderr

    def setUp(self):
        self.prefix = 'rd848t' + secrets.token_hex(4)
        self.tmp = Path(tempfile.mkdtemp(prefix='rd848-')).resolve()
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.home = self.tmp / 'home'
        self.home.mkdir()
        self.checkout = self.tmp / 'checkout'
        for name in SCRIPTS:
            target = self.checkout / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(ROOT / name), str(target))
        (self.checkout / 'backups').mkdir()
        (self.checkout / 'docker-compose.yml').write_text(COMPOSE.format(image=self.image))
        subprocess.run(['git', 'init', '-q', str(self.checkout)], check=True)
        self.volumes = []
        self.containers = []
        self.projects = [self.prefix]
        self.addCleanup(self.cleanup)
        self.outputs = []

    def cleanup(self):
        for container in self.containers:
            docker('rm', '-f', container)
        for project in self.projects:
            left = docker('ps', '-aq', '--filter', 'label=com.docker.compose.project=' + project).stdout.split()
            if left:
                docker('rm', '-f', *left)
        for volume in self.volumes:
            docker('volume', 'rm', '-f', volume)

    def create_volume(self, name, fill=True, project=None):
        volume = (project or self.prefix) + '_' + name
        created = docker('volume', 'create', '--label', 'com.docker.compose.project=' + (project or self.prefix),
                         '--label', 'com.docker.compose.volume=' + name, volume)
        self.assertEqual(created.returncode, 0, created.stderr)
        self.volumes.append(volume)
        if fill:
            self.in_volume(name, FILL, name)
        return volume

    def in_volume(self, name, script, *args, readonly=False):
        mount = self.prefix + '_' + name + ':/data' + (':ro' if readonly else '')
        result = docker('run', '--rm', '--network', 'none', '-v', mount, self.image, 'sh', '-c', script, 'sh', *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def listing(self, name):
        return self.in_volume(name, LISTING, readonly=True)

    def start_container(self, **labels):
        extra = []
        for label, value in labels.items():
            extra += ['--label', 'com.docker.compose.' + label.replace('__', '.') + '=' + value]
        started = docker('run', '-d', '--network', 'none', '--label', 'com.docker.compose.project=' + self.prefix,
                         *extra, self.image, 'sleep', '600')
        self.assertEqual(started.returncode, 0, started.stderr)
        self.containers.append(started.stdout.strip())
        return started.stdout.strip()

    def running(self, container):
        state = docker('inspect', '-f', '{{.State.Running}}', container)
        self.assertEqual(state.returncode, 0, 'the container was removed: ' + state.stderr)
        return state.stdout.strip() == 'true'

    def compose(self, *args, files=()):
        """docker compose in the scratch checkout, under the test's project."""
        options = [option for name in files for option in ('-f', name)]
        result = docker('compose', '-p', self.prefix, *options, *args, cwd=str(self.checkout),
                        env=self.environment(home=False))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def service(self, name):
        """The ID of the service's container, running or not (not a one-off's)."""
        ids = docker('ps', '-aq', '--no-trunc', '--filter', 'label=com.docker.compose.project=' + self.prefix,
                     '--filter', 'label=com.docker.compose.service=' + name,
                     '--filter', 'label=com.docker.compose.oneoff=False').stdout.split()
        self.assertEqual(len(ids), 1, ids)
        return ids[0]

    def environment(self, env=None, home=True):
        environment = dict(os.environ)
        if home:
            environment['HOME'] = str(self.home)
            if 'DOCKER_CONFIG' not in os.environ:
                environment['DOCKER_CONFIG'] = os.path.expanduser('~/.docker')
        for name in ('COMPOSE_PROJECT_NAME', 'COMPOSE_FILE', 'COMPOSE_PROFILES'):
            environment.pop(name, None)
        environment.update(env or {})
        return environment

    def script(self, name, *args, env=None):
        # HOME is the test's own; the docker CLI keeps finding its context
        # (Docker Desktop's socket is named in ~/.docker) through DOCKER_CONFIG.
        environment = self.environment(env)
        result = subprocess.run(['bash', str(self.checkout / 'scripts' / name)] + list(args), cwd=str(self.tmp),
                                env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, universal_newlines=True)
        self.outputs.append(result.stdout + result.stderr)
        self.assertNotIn(SECRET, result.stdout + result.stderr, 'a script printed a secret key')
        self.assertNotIn(ENV_VALUE, result.stdout + result.stderr, 'a script printed a value from .env')
        return result

    def wrapped(self, body):
        """The environment for a script whose docker is a wrapper: body (bash) runs
        first, with the arguments in "$@", then the real docker CLI takes the call."""
        folder = self.tmp / 'wrapper'
        folder.mkdir()
        wrapper = folder / 'docker'
        wrapper.write_text('#!/bin/bash\n' + body + '\nexec "$REAL_DOCKER" "$@"\n')
        wrapper.chmod(0o755)
        return {'PATH': str(folder) + os.pathsep + os.environ['PATH'], 'REAL_DOCKER': DOCKER}

    def backup(self, *args):
        result = self.script('backup.sh', '--prefix', self.prefix, '--yes', *args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        runs = re.findall(r'^Backup folder: (.+)$', result.stdout, re.M)
        self.assertEqual(len(runs), 1, result.stdout)
        return result, Path(runs[0])

    @staticmethod
    def pairs(run, names):
        found = []
        for name in names:
            archives = list(run.glob(name + '-*.tgz.age'))
            keys = list(run.glob(name + '-*.key'))
            assert len(archives) == 1 and len(keys) == 1, (name, archives, keys)
            found += [str(archives[0]), str(keys[0])]
        return found

    def restore(self, *paths):
        return self.script('restore.sh', '--prefix', self.prefix, '--yes', *paths)

    def assert_refused_untouched(self, result, name, before, container):
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(NOTHING, result.stderr)
        self.assertEqual(self.listing(name), before, 'a refused restore changed the volume')
        self.assertTrue(self.running(container), 'a refused restore stopped the stack')

    # The round trip

    def test_backup_then_restore_gives_back_every_volume(self):
        main = VOLUMES[:5]
        for name in main:
            self.create_volume(name)
        before = {name: self.listing(name) for name in main}
        container = self.start_container()
        result, run = self.backup()
        self.assertIn('lan_certs: no volume {}_lan_certs, skipped'.format(self.prefix), result.stdout)
        self.assertFalse(self.running(container), 'the backup did not stop the running container')
        self.assertEqual(run.parent, self.home / 'rag-docker-backups')
        self.assertEqual(run.parent.stat().st_mode & 0o777, 0o700)
        for name in main:
            self.in_volume(name, 'rm -r /data/docs && echo changed > /data/added-later')
            self.assertNotEqual(self.listing(name), before[name])
        restored = self.restore(*self.pairs(run, main))
        self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
        for name in main:
            self.assertEqual(self.listing(name), before[name], name + ' did not come back the same')
            self.assertIn(name + ': restored', restored.stdout)

    def test_the_backup_folder_holds_only_encrypted_archives_and_keys(self):
        for name in ('weaviate_data', 'auth_data'):
            self.create_volume(name)
        _, run = self.backup()
        self.assertEqual(run.stat().st_mode & 0o777, 0o700)
        names = sorted(p.name for p in run.iterdir())
        stamp = run.name[len(self.prefix) + 1:]
        self.assertEqual(names, sorted(n + '-' + stamp + suffix for n in ('weaviate_data', 'auth_data')
                                       for suffix in ('.tgz.age', '.key')))
        for path in run.iterdir():
            data = path.read_bytes()
            self.assertEqual(path.stat().st_mode & 0o777, 0o600, path.name)
            self.assertFalse(data.startswith(b'\x1f\x8b'), path.name + ' is a gzip stream')
            self.assertNotEqual(data[257:262], b'ustar', path.name + ' is a tar archive')
            if path.name.endswith('.tgz.age'):
                self.assertTrue(data.startswith(b'age-encryption.org/v1\n-> X25519 '), path.name)
            else:
                self.assertIn(SECRET.encode(), data)

    def test_every_key_differs_within_and_between_runs(self):
        for name in ('weaviate_data', 'ingest_uploads', 'rag_sources'):
            self.create_volume(name)
        _, first = self.backup()
        _, second = self.backup('--dir', str(self.tmp / 'elsewhere'))
        keys, stanzas = [], []
        for run in (first, second):
            for path in run.glob('*.key'):
                keys += [line for line in path.read_text().splitlines() if line.startswith(SECRET)]
            for path in run.glob('*.tgz.age'):
                stanzas.append(path.read_bytes().split(b'\n')[1])
        self.assertEqual(len(keys), 6)
        self.assertEqual(len(set(keys)), 6, 'two archives share a key')
        self.assertEqual(len(set(stanzas)), 6)

    # Refusals before anything is stopped or emptied

    def test_an_interrupted_restores_staging_folder_is_not_backed_up(self):
        # An interrupted restore leaves .rag-docker-restore.<x> in the volume; a
        # backup skips it, leaves it alone, and the next restore removes it (#856).
        self.create_volume('weaviate_data')
        before = self.listing('weaviate_data')
        entries = self.in_volume('weaviate_data', 'find /data -mindepth 1 | wc -l').strip()
        self.in_volume('weaviate_data', 'mkdir -p /data/.rag-docker-restore.abc123/sub && '
                       'echo left > /data/.rag-docker-restore.abc123/sub/file && '
                       'echo hid > /data/.rag-docker-restore.abc123/.hidden')
        result, run = self.backup()
        # The count shown before the backup skips the folder; the archive's own count adds its root entry './'.
        self.assertIn('{}_weaviate_data  {} files and folders'.format(self.prefix, entries), result.stdout)
        self.assertIn('weaviate_data: {} entries ->'.format(int(entries) + 1), result.stdout)
        self.assertIn('.rag-docker-restore.abc123', self.listing('weaviate_data'), 'a backup removed the folder')
        archive, key = self.pairs(run, ['weaviate_data'])
        with open(archive, 'rb') as stream:
            listed = docker('run', '--rm', '-i', '--network', 'none', '-v', key + ':/run/age.key:ro', self.image,
                            'sh', '-c', 'age -d -i /run/age.key | tar tzf -', stdin=stream)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertNotIn('.rag-docker-restore.', listed.stdout)
        self.assertIn('./docs/sub/note.txt', listed.stdout)
        self.assertIn('./.hidden', listed.stdout)
        self.in_volume('weaviate_data', 'rm -r /data/docs')
        restored = self.restore(archive, key)
        self.assertEqual(restored.returncode, 0, restored.stdout + restored.stderr)
        self.assertEqual(self.listing('weaviate_data'), before)

    def test_a_wrong_or_missing_key_or_a_damaged_archive_changes_nothing(self):
        for name in ('weaviate_data', 'auth_data'):
            self.create_volume(name)
        _, run = self.backup()
        archive, key, _, other_key = self.pairs(run, ('weaviate_data', 'auth_data'))
        self.in_volume('weaviate_data', 'echo changed > /data/added-later')
        before = self.listing('weaviate_data')
        container = self.start_container()
        damaged = self.tmp / 'damaged' / Path(archive).name
        damaged.parent.mkdir()
        data = bytearray(Path(archive).read_bytes())
        data[len(data) // 2] ^= 0xff
        damaged.write_bytes(bytes(data))
        cut = self.tmp / 'cut' / Path(archive).name
        cut.parent.mkdir()
        cut.write_bytes(Path(archive).read_bytes()[:-20])
        cases = {
            'wrong key': (archive, other_key),
            'missing key file': (archive, str(run / 'no-such.key')),
            'damaged archive': (str(damaged), key),
            'cut archive': (str(cut), key),
        }
        for case, paths in cases.items():
            with self.subTest(case=case):
                result = self.restore(*paths)
                self.assert_refused_untouched(result, 'weaviate_data', before, container)
                if case == 'wrong key':
                    # What age said is shown, not hidden (#852).
                    self.assertIn('failed its check with', result.stderr)
                    self.assertIn('no identity matched any of the recipients', result.stderr)

    def test_a_docker_error_in_the_restore_check_is_shown(self):
        self.create_volume('weaviate_data')
        _, run = self.backup()
        container = self.start_container()
        before = self.listing('weaviate_data')
        env = self.wrapped('case "$*" in *age.key*tzf*) echo "wrapper: mount refused" >&2; exit 125 ;; esac')
        result = self.script('restore.sh', '--prefix', self.prefix, '--yes',
                             *self.pairs(run, ('weaviate_data',)), env=env)
        self.assert_refused_untouched(result, 'weaviate_data', before, container)
        self.assertIn('a wrong key, a damaged or incomplete archive, or a Docker error.', result.stderr)
        self.assertIn('  wrapper: mount refused', result.stderr)

    def test_a_docker_error_in_the_key_step_is_shown_and_no_secret_is(self):
        # A failed age-keygen run used to end in a bare "backup FAILED" (#852).
        # The wrapper also prints a secret-looking line, which must not be shown.
        self.create_volume('weaviate_data')
        env = self.wrapped('case "$*" in *age-keygen*) case "$*" in *-y*) ;; *) '
                           'echo "wrapper: daemon error" >&2; echo "AGE-SECRET-KEY-1WRAPPERTEST" >&2; '
                           'exit 125 ;; esac ;; esac')
        result = self.script('backup.sh', '--prefix', self.prefix, '--yes', env=env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('weaviate_data: backup FAILED', result.stdout)
        self.assertIn('  wrapper: daemon error', result.stderr)
        run = Path(re.search(r'^Backup folder: (.+)$', result.stdout, re.M).group(1))
        self.assertEqual(list(run.iterdir()), [])

    # A failed restore

    def test_an_extraction_that_fails_after_the_check_leaves_the_volume_unchanged(self):
        # Stands in for an archive that changed between the check and the
        # restore: the wrapper feeds a damaged copy to the extraction only (#852).
        self.create_volume('weaviate_data')
        _, run = self.backup()
        archive, key = self.pairs(run, ('weaviate_data',))
        self.in_volume('weaviate_data', 'echo changed > /data/added-later')
        before = self.listing('weaviate_data')
        damaged = self.tmp / 'damaged.tgz.age'
        data = bytearray(Path(archive).read_bytes())
        data[len(data) // 2] ^= 0xff
        damaged.write_bytes(bytes(data))
        volume = self.prefix + '_weaviate_data:/data'
        env = self.wrapped('for a in "$@"; do [ "$a" = "{}" ] && exec "$REAL_DOCKER" "$@" <"{}"; done'
                           .format(volume, damaged))
        result = self.script('restore.sh', '--prefix', self.prefix, '--yes', archive, key, env=env)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn('weaviate_data: OK', result.stdout)
        self.assertIn('weaviate_data: restore FAILED: the archive could not be extracted; this volume is unchanged.',
                      result.stderr)
        self.assertNotIn('weaviate_data: restored', result.stdout)
        self.assertEqual(self.listing('weaviate_data'), before, 'a failed extraction changed the volume')

    def test_a_missing_key_argument_is_refused(self):
        self.create_volume('weaviate_data')
        _, run = self.backup()
        archive = self.pairs(run, ('weaviate_data',))[0]
        result = self.restore(archive)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('give each archive followed by its key file', result.stderr)

    def test_restore_refuses_a_volume_that_does_not_exist(self):
        self.create_volume('weaviate_data')
        _, run = self.backup()
        archive, key = self.pairs(run, ('weaviate_data',))
        renamed = self.tmp / ('rag_sources-' + Path(archive).name.split('-', 1)[1])
        shutil.copy2(archive, str(renamed))
        result = self.restore(str(renamed), key)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('no such volume: {}_rag_sources'.format(self.prefix), result.stderr)
        self.assertIn(NOTHING, result.stderr)

    # The prefix and the location

    def test_a_prefix_with_no_volumes_is_refused_and_lists_the_projects(self):
        self.create_volume('weaviate_data', fill=False)
        result = self.script('backup.sh', '--prefix', self.prefix + 'x', '--yes')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("no volume of project '{}x'".format(self.prefix), result.stderr)
        self.assertIn(self.prefix, result.stderr.split('Projects with rag-docker volumes:')[1].split('\n')[0].split())
        self.assertFalse((self.home / 'rag-docker-backups').exists())

    def test_an_invalid_prefix_is_refused(self):
        result = self.script('backup.sh', '--prefix', 'Bad/Prefix', '--yes')
        self.assertEqual(result.returncode, 1)
        self.assertIn('is not a compose project name', result.stderr)

    def test_yes_needs_a_prefix(self):
        for name in ('backup.sh', 'restore.sh'):
            with self.subTest(script=name):
                args = ['--yes'] + (['a.tgz.age', 'a.key'] if name == 'restore.sh' else [])
                result = self.script(name, *args)
                self.assertEqual(result.returncode, 1)
                self.assertIn('--yes needs --prefix', result.stderr)

    def test_without_a_terminal_the_detected_prefix_is_shown_and_nothing_is_done(self):
        self.create_volume('weaviate_data')
        container = self.start_container()
        result = self.script('backup.sh', env={'COMPOSE_PROJECT_NAME': self.prefix})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Back up project '{}'".format(self.prefix), result.stdout)
        self.assertIn('no terminal to confirm on', result.stderr)
        self.assertFalse((self.home / 'rag-docker-backups').exists())
        self.assertTrue(self.running(container))

    def test_the_checkout_folder_name_is_the_default_prefix(self):
        named = self.tmp / self.prefix.upper()
        self.checkout.rename(named)
        self.checkout = named
        self.create_volume('weaviate_data', fill=False)
        result = self.script('backup.sh')
        self.assertIn("Back up project '{}'".format(self.prefix), result.stdout)
        self.assertEqual(result.returncode, 1)

    def test_a_folder_inside_the_checkout_is_refused_unless_under_backups(self):
        self.create_volume('weaviate_data', fill=False)
        for inside in (self.checkout, self.checkout / 'scripts', self.checkout / 'new' / 'folder',
                       self.checkout / 'backups' / '..' / 'scripts'):
            with self.subTest(folder=str(inside)):
                result = self.script('backup.sh', '--prefix', self.prefix, '--yes', '--dir', str(inside))
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn('inside the git checkout', result.stderr)
        result = self.script('backup.sh', '--prefix', self.prefix, '--yes', '--dir', 'checkout/backups/nested/../x')
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertFalse((self.checkout / 'backups' / 'nested').exists())
        _, run = self.backup('--dir', str(self.checkout / 'backups' / 'mine'))
        self.assertEqual(run.parent, self.checkout / 'backups' / 'mine')
        self.assertEqual(run.parent.stat().st_mode & 0o777, 0o700)

    def test_the_checkout_named_in_another_case_is_refused(self):
        # macOS's default filesystem ignores case, so ~/repo/RAG-Docker is the
        # checkout ~/repo/rag-docker (#852).
        other = self.checkout.parent / self.checkout.name.upper()
        if not other.is_dir():
            self.skipTest('this filesystem is case-sensitive: {} is not the checkout'.format(other))
        self.create_volume('weaviate_data', fill=False)
        for inside in (other, other / 'scripts', other / 'new' / 'folder', other / 'BACKUPS' / '..' / 'x'):
            with self.subTest(folder=str(inside)):
                result = self.script('backup.sh', '--prefix', self.prefix, '--yes', '--dir', str(inside))
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn('inside the git checkout', result.stderr)
        self.assertFalse((self.checkout / 'new').exists())
        self.assertFalse((self.checkout / 'x').exists())
        _, run = self.backup('--dir', str(other / 'BACKUPS' / 'mine'))
        self.assertTrue((self.checkout / 'backups' / 'mine').is_dir())

    # The project name (#1121)

    def test_the_name_is_the_one_compose_uses_in_the_checkout(self):
        override = self.prefix + 'named'
        self.projects.append(override)
        for project in (override, self.prefix):
            self.create_volume('weaviate_data', fill=False, project=project)
        _, run = self.backup()
        pair = self.pairs(run, ('weaviate_data',))
        (self.checkout / 'docker-compose.override.yml').write_text('name: {}\n'.format(override))

        def names(expected, env=None):
            # No terminal, so each stops at its prompt, after naming the project.
            for script, args, line in (('backup.sh', [], "Back up project '{}'"),
                                       ('restore.sh', pair, "Restore project '{}'")):
                with self.subTest(script=script, expected=expected):
                    result = self.script(script, *args, env=env)
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn(line.format(expected), result.stdout, result.stderr)
                    self.assertIn('no terminal to confirm on', result.stderr)

        names(override)
        names(self.prefix, env={'COMPOSE_PROJECT_NAME': self.prefix})
        (self.checkout / '.env').write_text('COMPOSE_PROJECT_NAME={}\n'.format(self.prefix))
        names(self.prefix)

    def test_the_name_follows_compose_file(self):
        # COMPOSE_FILE counts as it does for Compose (#1121, reviewer).
        self.create_volume('weaviate_data', fill=False)
        (self.checkout / 'other.yml').write_text('name: "{}"\n{}'.format(self.prefix, COMPOSE.format(image=self.image)))
        result = self.script('backup.sh', env={'COMPOSE_FILE': 'other.yml'})
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("Back up project '{}'".format(self.prefix), result.stdout, result.stderr)
        self.assertIn('no terminal to confirm on', result.stderr)

    def test_a_name_compose_cannot_give_stops_both_scripts(self):
        self.create_volume('weaviate_data')
        _, run = self.backup()
        pair = self.pairs(run, ('weaviate_data',))
        container = self.start_container()
        runs = sorted(run.parent.iterdir())
        # An unterminated quote: Compose refuses the file, and quotes the value.
        (self.checkout / '.env').write_text('API_KEY="{}\n'.format(ENV_VALUE))
        for script, args in (('backup.sh', []), ('restore.sh', pair)):
            with self.subTest(script=script):
                result = self.script(script, *args)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn('could not get the project name from Docker Compose; pass --prefix <name>', result.stderr)
                self.assertIn('docker compose config -q', result.stderr)
                self.assertIn('Nothing was changed.', result.stderr)
                self.assertTrue(self.running(container))
        self.assertEqual(sorted(run.parent.iterdir()), runs)
        self.backup('--dir', str(self.tmp / 'elsewhere'))

    # The start command (#1131)

    def hint(self, output):
        """The folder and the command of the closing hint."""
        found = re.search(r'^The stack is stopped\. To start it again, in (.+):\n  (docker compose .+)$', output, re.M)
        self.assertIsNotNone(found, output)
        return found.groups()

    def test_the_hint_is_the_command_the_stack_was_started_with(self):
        self.create_volume('weaviate_data')
        (self.checkout / 'my files').mkdir()
        (self.checkout / 'my files' / 'extra.yml').write_text('services: {other: {environment: {A: b}}}\n')
        self.compose('up', '-d', files=('docker-compose.yml', 'my files/extra.yml'))
        web = self.service('web')
        expected = (str(self.checkout), 'docker compose -p {} -f docker-compose.yml -f my\\ files/extra.yml up -d'
                    .format(self.prefix))
        result, run = self.backup()
        self.assertFalse(self.running(web))
        self.assertEqual(self.hint(result.stdout), expected)
        # The printed command starts the same containers.
        started = docker(*shlex.split(expected[1])[1:], cwd=expected[0], env=self.environment(home=False))
        self.assertEqual(started.returncode, 0, started.stderr)
        self.assertTrue(self.running(web))
        restored = self.restore(*self.pairs(run, ('weaviate_data',)))
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual(self.hint(restored.stdout), expected)
        # Now the stack is stopped: its stopped containers say the same.
        result, _ = self.backup('--restart', '--dir', str(self.tmp / 'elsewhere'))
        self.assertIn('there is nothing to start again', result.stdout)
        self.assertEqual(self.hint(result.stdout), expected)
        self.assertFalse(self.running(web))

    def test_the_hint_names_another_project_folder(self):
        # A stack started with --project-directory: the first file's folder isn't the project's.
        self.create_volume('weaviate_data', fill=False)
        self.start_container(project__working_dir='/srv/stack', project__config_files='/srv/stack/sub/a.yml,/etc/b.yml')
        result, _ = self.backup()
        self.assertEqual(self.hint(result.stdout), (
            '/srv/stack', 'docker compose -p {} --project-directory . -f sub/a.yml -f /etc/b.yml up -d'.format(self.prefix)))

    def test_the_hint_adds_the_telemetry_profile(self):
        # Reviewer test (#1139): Compose's labels don't record profiles, so the
        # collector's container stands for --profile telemetry.
        self.create_volume('weaviate_data', fill=False)
        labels = {'project__working_dir': '/srv/stack', 'project__config_files': '/srv/stack/a.yml'}
        self.start_container(service='web', **labels)
        self.start_container(service='otel-collector', **labels)
        result, _ = self.backup()
        self.assertEqual(self.hint(result.stdout), (
            '/srv/stack', 'docker compose -p {} -f a.yml --profile telemetry up -d'.format(self.prefix)))

    def test_the_hint_is_general_when_the_labels_are_missing_or_differ(self):
        self.create_volume('weaviate_data', fill=False)
        general = 'use the same -f files and any --profile it was\nstarted with'
        self.start_container()
        result, _ = self.backup('--dir', str(self.tmp / 'missing'))
        self.assertIn(general, result.stdout)
        self.assertIn("The stack is stopped. The script couldn't tell which compose files the stack was "
                      "started with.\n", result.stdout)
        for files in ('/srv/a.yml', '/srv/a.yml,/srv/b.yml'):
            self.start_container(project__working_dir='/srv', project__config_files=files)
        result, _ = self.backup('--dir', str(self.tmp / 'differ'))
        self.assertIn(general, result.stdout)
        self.assertIn('docker compose -f docker-compose.yml -f docker-compose.lan.yml up -d', result.stdout)

    # --restart (#1122)

    def start_stack(self):
        """web runs, other is stopped, and a one-off container of web runs. Returns their IDs."""
        self.create_volume('weaviate_data')
        self.compose('up', '-d')
        self.compose('stop', '-t', '1', 'other')
        oneoff = self.compose('run', '-d', 'web').stdout.split()[-1]
        self.assertTrue(self.running(oneoff))
        return self.service('web'), self.service('other'), oneoff

    def assert_only_web_runs_again(self, ids, before):
        self.assertEqual([self.running(i) for i in ids], [True, False, False])
        self.assertEqual(self.service('web'), ids[0], 'the container was recreated')
        self.assertNotEqual(self.started_at(ids[0]), before, 'the container was never stopped')

    @staticmethod
    def started_at(container):
        return docker('inspect', '-f', '{{.State.StartedAt}}', container).stdout

    def test_restart_starts_again_what_the_backup_stopped(self):
        ids = self.start_stack()
        before = self.started_at(ids[0])
        result, _ = self.backup('--restart')
        self.assertIn('will be stopped (not removed), and started again after the backup.', result.stdout)
        self.assertIn('Started again: web\n', result.stdout)
        self.assertNotIn('The stack is stopped', result.stdout)
        self.assert_only_web_runs_again(ids, before)

    def test_without_restart_the_stack_stays_stopped(self):
        ids = self.start_stack()
        result, _ = self.backup()
        self.assertNotIn('started again', result.stdout)
        self.assertNotIn('nothing to start again', result.stdout)
        self.assertEqual([self.running(i) for i in ids], [False, False, False])

    def test_restart_starts_the_stack_after_a_failed_volume(self):
        ids = self.start_stack()
        before = self.started_at(ids[0])
        env = self.wrapped('case "$*" in *"tar czf"*) exit 125 ;; esac')
        result = self.script('backup.sh', '--prefix', self.prefix, '--yes', '--restart', env=env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('backup FAILED for: weaviate_data', result.stderr)
        self.assertIn('Started again: web\n', result.stdout)
        self.assert_only_web_runs_again(ids, before)

    def check_restart_after_an_interruption(self, sig, code):
        ids = self.start_stack()
        before = self.started_at(ids[0])
        mark = self.tmp / 'mark'
        env = self.wrapped('case "$*" in *"tar czf"*) touch "{}"; sleep 3 ;; esac'.format(mark))
        running = subprocess.Popen(['bash', str(self.checkout / 'scripts/backup.sh'), '--prefix', self.prefix, '--yes',
                                    '--restart'], env=self.environment(env), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True)
        deadline = time.time() + 60
        while not mark.exists() and running.poll() is None and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(mark.exists(), 'the backup never reached the archive step')
        running.send_signal(sig)
        output = running.communicate(timeout=120)[0]
        self.assertEqual(running.returncode, code, output)
        self.assertIn('Started again: web\n', output)
        self.assert_only_web_runs_again(ids, before)

    def test_restart_starts_the_stack_after_an_interruption(self):
        self.check_restart_after_an_interruption(signal.SIGTERM, 143)

    def test_restart_starts_the_stack_after_a_ctrl_c(self):
        # Reviewer test (#1139): the INT trap, as the TERM one.
        self.check_restart_after_an_interruption(signal.SIGINT, 130)

    def test_restart_starts_the_stack_after_a_hangup(self):
        # Reviewer test (#1139): the HUP trap, as the TERM one.
        self.check_restart_after_an_interruption(signal.SIGHUP, 129)

    def test_restart_says_so_when_the_start_fails(self):
        ids = self.start_stack()
        env = self.wrapped('case "$*" in compose*" start web") echo "{}" >&2; exit 1 ;; esac'.format(ENV_VALUE))
        result = self.script('backup.sh', '--prefix', self.prefix, '--yes', '--restart', env=env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('the stack could NOT be started again', result.stderr)
        self.assertEqual(self.hint(result.stderr), (
            str(self.checkout), 'docker compose -p {} -f docker-compose.yml up -d'.format(self.prefix)))
        self.assertNotIn('Started again', result.stdout)
        self.assertFalse(self.running(ids[0]))

    def test_restart_refuses_before_it_stops_anything(self):
        ids = self.start_stack()

        def refused(message):
            result = self.script('backup.sh', '--prefix', self.prefix, '--yes', '--restart')
            self.assertEqual(result.returncode, 1, result.stdout)
            self.assertIn(message, result.stderr)
            self.assertIn('Nothing was changed.', result.stderr)
            self.assertTrue(self.running(ids[0]))
            self.assertFalse((self.home / 'rag-docker-backups').exists())

        (self.checkout / 'docker-compose.yml').write_text('services: {{web: {{image: [{}]}}}}\n'.format(ENV_VALUE))
        refused("Docker Compose can't read the files it was started with")
        self.start_container(project__working_dir='/srv', project__config_files='/srv/a.yml')
        refused("don't all name the same compose files")
        refused("'up -d --force-recreate --remove-orphans'")

    def test_restart_waits_for_a_stop_an_interruption_cut_short(self):
        # The signal ends the script's `docker stop` while Docker is still stopping
        # the container: a start at once would be undone (#1122, reviewer).
        self.create_volume('weaviate_data')
        (self.checkout / 'docker-compose.yml').write_text(
            'services: {{web: {{image: "{}", init: true, network_mode: none, stop_grace_period: 4s, '
            'command: [sh, -c, "trap \'\' TERM; sleep 600"]}}}}\n'.format(self.image))
        self.compose('up', '-d')
        web = self.service('web')
        before = self.started_at(web)
        mark = self.tmp / 'mark'
        env = self.wrapped('if [ "$1" = stop ] && [ ! -e "{0}" ]; then "$REAL_DOCKER" "$@" & sleep 1; '
                           'touch "{0}"; sleep 60; exit 1; fi'.format(mark))
        running = subprocess.Popen(['bash', str(self.checkout / 'scripts/backup.sh'), '--prefix', self.prefix, '--yes',
                                    '--restart'], env=self.environment(env), stdin=subprocess.DEVNULL,
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, universal_newlines=True,
                                   start_new_session=True)
        deadline = time.time() + 60
        while not mark.exists() and running.poll() is None and time.time() < deadline:
            time.sleep(0.1)
        self.assertTrue(mark.exists(), 'the backup never reached the stop')
        self.assertTrue(self.running(web), 'the container stopped before the signal')
        os.killpg(running.pid, signal.SIGTERM)
        output = running.communicate(timeout=120)[0]
        self.assertEqual(running.returncode, 143, output)
        self.assertIn('Started again: web\n', output)
        time.sleep(5)  # longer than the grace period: a stop still in progress would end it
        self.assertTrue(self.running(web), 'the stop in progress undid the start')
        self.assertNotEqual(self.started_at(web), before, 'the container was never stopped')

    def test_restart_starts_the_stack_after_a_stop_that_fails(self):
        ids = self.start_stack()
        before = self.started_at(ids[0])
        env = self.wrapped('if [ "$1" = stop ]; then "$REAL_DOCKER" "$@"; exit 1; fi')
        result = self.script('backup.sh', '--prefix', self.prefix, '--yes', '--restart', env=env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('could not stop the containers', result.stderr)
        self.assertIn('Started again: web\n', result.stdout)
        self.assert_only_web_runs_again(ids, before)

    def test_restart_refuses_when_the_containers_cannot_be_listed(self):
        # A failed `docker ps` is not "nothing is running" (#1122, reviewer).
        ids = self.start_stack()
        env = self.wrapped('[ "$1 $2" = "ps -q" ] && exit 1')
        result = self.script('backup.sh', '--prefix', self.prefix, '--yes', '--restart', env=env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn('could not list the containers', result.stderr)
        self.assertIn('Nothing was changed.', result.stderr)
        self.assertTrue(self.running(ids[0]))
        self.assertFalse((self.home / 'rag-docker-backups').exists())

    def test_restart_stops_when_the_check_after_the_prompt_fails(self):
        # Reviewer test (#1139): the check runs again after the confirmation. The
        # first check lists the containers twice; the third listing is the second
        # check's, and it fails.
        ids = self.start_stack()
        count = self.tmp / 'listings'
        env = self.wrapped('if [ "$1 $2" = "ps -q" ]; then n=$(($(cat "{0}" 2>/dev/null || echo 0) + 1)); '
                           'echo "$n" > "{0}"; [ "$n" -lt 3 ] || exit 1; fi'.format(count))
        result = self.script('backup.sh', '--prefix', self.prefix, '--yes', '--restart', env=env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertEqual(count.read_text().strip(), '3')
        self.assertIn('could not list the containers', result.stderr)
        self.assertIn('Nothing was changed.', result.stderr)
        self.assertTrue(self.running(ids[0]))
        self.assertFalse((self.home / 'rag-docker-backups').exists())

    def test_a_failed_listing_stops_no_container(self):
        # Reviewer test (#1139): rb_stop doesn't read a failed `docker ps` as
        # "nothing is running", in a backup or a restore.
        self.create_volume('weaviate_data')
        container = self.start_container()
        _, run = self.backup('--dir', str(self.tmp / 'first'))
        pairs = self.pairs(run, ('weaviate_data',))
        before = self.listing('weaviate_data')
        self.assertTrue(docker('start', container).returncode == 0)
        env = self.wrapped('[ "$1 $2" = "ps -q" ] && exit 1')
        error = "could not list the containers of project '{}', so none was stopped".format(self.prefix)
        result = self.script('backup.sh', '--prefix', self.prefix, '--yes', '--dir', str(self.tmp / 'second'),
                             env=env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(error, result.stderr)
        self.assertEqual([p for p in (self.tmp / 'second').rglob('*') if p.is_file()], [])
        self.assertTrue(self.running(container))
        result = self.script('restore.sh', '--prefix', self.prefix, '--yes', *pairs, env=env)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(error, result.stderr)
        self.assertEqual(self.listing('weaviate_data'), before)
        self.assertTrue(self.running(container))

    def test_restart_uses_the_project_folder_the_stack_was_started_in(self):
        # The compose file is in a subfolder and its env_file is relative to the
        # project folder, so Compose can read it only with that folder (#1122, reviewer).
        self.create_volume('weaviate_data', fill=False)
        (self.checkout / 'sub').mkdir()
        (self.checkout / 'web.env').write_text('A=b\n')
        (self.checkout / 'sub' / 'a.yml').write_text(
            'services: {{web: {{image: "{}", command: [sleep, "600"], init: true, network_mode: none, '
            'env_file: web.env}}}}\n'.format(self.image))
        self.compose('--project-directory', '.', '-f', 'sub/a.yml', 'up', '-d')
        web = self.service('web')
        before = self.started_at(web)
        result, _ = self.backup('--restart')
        self.assertIn('Started again: web\n', result.stdout)
        self.assertTrue(self.running(web))
        self.assertNotEqual(self.started_at(web), before, 'the container was never stopped')

    # The README's restore example (#1123)

    def test_the_readmes_restore_example_restores_the_five_volumes(self):
        readme = (ROOT / 'README.md').read_text()
        example = re.search(r'```bash\n(T=\S+\nB=\S+\nK=\S+\nscripts/restore\.sh .*?)```', readme, re.S).group(1)
        table = readme.split('| Left out | What is missing |', 1)[1].split('\n\n', 1)[0]
        self.assertEqual(tuple(re.findall(r'^\| `(\w+)` \|', table, re.M)), VOLUMES)
        main = VOLUMES[:5]
        for name in main:
            self.create_volume(name)
        before = {name: self.listing(name) for name in main}
        _, run = self.backup()
        keys = self.tmp / 'keys'
        keys.mkdir()
        for key in run.glob('*.key'):
            key.rename(keys / key.name)
        for name in main:
            self.in_volume(name, 'rm -r /data/docs')
        stamp = run.name[len(self.prefix) + 1:]
        # Only the three values the README says to set change, and the prompt is skipped.
        command = re.sub(r'(?m)^T=.*$', 'T=' + stamp, example)
        command = re.sub(r'(?m)^B=~/rag-docker-backups/rag-docker-', 'B=~/rag-docker-backups/' + self.prefix + '-', command)
        command = re.sub(r'(?m)^K=.*$', 'K=' + shlex.quote(str(keys)), command)
        command = command.replace('scripts/restore.sh ', 'scripts/restore.sh --prefix ' + self.prefix + ' --yes ', 1)
        result = subprocess.run(['bash', '-c', command], cwd=str(self.checkout), env=self.environment(),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                universal_newlines=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for name in main:
            self.assertEqual(self.listing(name), before[name], name + ' did not come back the same')


if __name__ == '__main__':
    unittest.main()
