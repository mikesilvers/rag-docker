"""Distribution archives hold only the tracked files of HEAD (#384).

Host-side, no stack: each script runs in a scratch git repository, and
package-offline.sh talks to a stub `docker` first on PATH, never to a daemon.

Run: python3 scripts/tests/test_package_archives.py
"""
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ('package.sh', 'package-offline.sh')
REFUSAL = 'not the top level of a git checkout'
COMMITTED_README = 'Scratch project.\n'
GIT = ['git', '-c', 'user.name=Package Test', '-c', 'user.email=package-test@example.invalid',
       '-c', 'commit.gpgsign=false', '-c', 'init.defaultBranch=develop']


def isolated_git_environment(source, root):
    """Keep user and system Git config, attributes and ignores out of archive fixtures."""
    env = dict(source)
    for key in tuple(env):
        if key.startswith('GIT_CONFIG_'):
            env.pop(key)
    home, xdg = root / 'home', root / 'xdg'
    home.mkdir(parents=True, exist_ok=True)
    xdg.mkdir(parents=True, exist_ok=True)
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull,
               GIT_ATTR_NOSYSTEM='1', HOME=str(home), XDG_CONFIG_HOME=str(xdg))
    return env

# Answers what package-offline.sh asks of docker, and logs each call.
STUB_DOCKER = r'''#!/usr/bin/env bash
echo "$*" >> "$STUB_DOCKER_LOG"
case "$1 $2" in
  "compose config") echo '{"name":"scratch","services":{"ollama":{"environment":{"LLM_MODEL":"llama3.1:8b","BUILD_LLM_MODEL":"","ANSWER_LLM_MODEL":""}}}}' ;;
  "image inspect"|"volume inspect") ;;
  save*) printf 'stub image layers' ;;
  run*)
    while [ $# -gt 0 ]; do
      case "$1" in -v) case "$2" in *:/out) touch "${2%:/out}/ollama_models.tar.gz" ;; esac; shift ;; esac
      shift
    done ;;
  *) echo "stub docker: unexpected call: $*" >&2; exit 1 ;;
esac
'''

# Untracked or ignored content that must never reach an archive.
UNTRACKED = (
    '.env', '.env.local', 'tools/.env.production', 'rag-docker-offline.tar', 'old.zip',
    'offline/images.tar.gz', '.claude/worktrees/fix-1/README.md', 'dev-docs/issue-1/analysis.md',
    '0', '.DS_Store', 'notes.txt', 'ingest-inbox/doc.pdf', 'exports/pkg.tar.gz',
)
EXECUTABLE = ('install-offline.sh', 'tools/run.sh')


def write(path, text, mode=0o644):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(mode)


class PackageArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self._setup_project('project', os.environ)

    def _setup_project(self, project_name, source_env):
        self.git_env = isolated_git_environment(source_env, self.tmp)
        self.repo = self.tmp / project_name
        self.repo.mkdir()
        for script_name in SCRIPTS + ('.gitignore',):
            shutil.copy(ROOT / script_name, self.repo / script_name)
        # package-offline.sh reads the model names the entrypoint pulls (#647), resolved
        # from the compose settings by these two scripts (#671).
        for script_name in ('entrypoint.sh', 'models.sh', 'compose-models.sh'):
            write(self.repo / 'ollama' / script_name, (ROOT / 'ollama' / script_name).read_text())
        write(self.repo / 'install-offline.sh', '#!/usr/bin/env bash\necho install\n', 0o755)
        # package-offline.sh tags and saves the age image of the backup scripts (#852).
        for script_name in ('scripts/backup-common.sh', 'scripts/age/Dockerfile'):
            write(self.repo / script_name, (ROOT / script_name).read_text())
        write(self.repo / 'README.md', COMMITTED_README)
        write(self.repo / 'ingest-inbox' / '.gitkeep', '')
        write(self.repo / 'exports' / '.gitkeep', '')
        write(self.repo / 'tools' / 'run.sh', '#!/usr/bin/env bash\n', 0o755)
        write(self.repo / 'tools' / 'data.txt', 'data\n')
        self.git('init', '-q')
        self.git('add', '-A')
        self.git('add', '-f', 'ingest-inbox/.gitkeep', 'exports/.gitkeep')
        self.git('commit', '-q', '-m', 'scratch')
        self.tracked = set(self.git('ls-files').split())
        for name in UNTRACKED:
            write(self.repo / name, 'must not ship\n')
        with open(self.repo / 'README.md', 'a') as handle:
            handle.write('UNCOMMITTED EDIT\n')
        self.assertEqual(set(self.git('ls-files').split()), self.tracked)
        bin_dir = self.tmp / f'bin-{project_name}'
        write(bin_dir / 'docker', STUB_DOCKER, 0o755)
        self.log = self.tmp / f'{project_name}-docker.log'
        self.env = dict(self.git_env, PATH=f'{bin_dir}{os.pathsep}{os.environ["PATH"]}',
                        STUB_DOCKER_LOG=str(self.log))

    def git(self, *args, cwd=None):
        return subprocess.run(GIT + list(args), cwd=cwd or self.repo, env=self.git_env, check=True,
                              capture_output=True, text=True).stdout

    def run_script(self, directory, script, out):
        return subprocess.run(['bash', str(directory / script), str(out)], cwd=self.tmp, env=self.env,
                              capture_output=True, text=True, timeout=120)

    def assert_ran(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def expected_bundle(self):
        return ({'rag-docker/' + name for name in self.tracked}
                | {'rag-docker/offline/images.tar.gz', 'rag-docker/offline/ollama_models.tar.gz'})

    def assert_archives_hold_the_tracked_files(self, directory):
        zip_out, bundle_out = self.tmp / 'check.zip', self.tmp / 'check.tar'
        self.assert_ran(self.run_script(directory, 'package.sh', zip_out))
        self.assert_ran(self.run_script(directory, 'package-offline.sh', bundle_out))
        with zipfile.ZipFile(zip_out) as archive:
            self.assertEqual({i.filename for i in archive.infolist() if not i.filename.endswith('/')},
                             self.tracked)
        with tarfile.open(bundle_out) as archive:
            self.assertEqual({m.name for m in archive.getmembers() if m.isfile()}, self.expected_bundle())

    def test_zip_holds_exactly_the_tracked_files(self):
        out = self.tmp / 'out.zip'
        self.assert_ran(self.run_script(self.repo, 'package.sh', out))
        with zipfile.ZipFile(out) as archive:
            infos = {i.filename: i for i in archive.infolist() if not i.filename.endswith('/')}
            self.assertEqual(set(infos), self.tracked)
            self.assertEqual(archive.read('README.md').decode(), COMMITTED_README)
        for name in EXECUTABLE:
            with self.subTest(executable=name):
                self.assertTrue((infos[name].external_attr >> 16) & stat.S_IXUSR)

    def test_offline_bundle_holds_tracked_files_and_offline_payload(self):
        out = self.tmp / 'bundle.tar'
        self.assert_ran(self.run_script(self.repo, 'package-offline.sh', out))
        expected = {'rag-docker/' + name for name in self.tracked}
        expected |= {'rag-docker/offline/images.tar.gz', 'rag-docker/offline/ollama_models.tar.gz'}
        with tarfile.open(out) as archive:
            files = {m.name: m for m in archive.getmembers() if m.isfile()}
            self.assertEqual(set(files), expected)
            self.assertEqual(archive.extractfile('rag-docker/README.md').read().decode(), COMMITTED_README)
        for name in EXECUTABLE:
            with self.subTest(executable=name):
                self.assertTrue(files['rag-docker/' + name].mode & stat.S_IXUSR)

    def test_refuses_outside_a_git_top_level(self):
        plain = self.tmp / 'extracted'
        nested = self.repo / 'tools' / 'copy'
        for directory in (plain, nested):
            directory.mkdir(parents=True)
            for script in SCRIPTS:
                shutil.copy(ROOT / script, directory / script)
                out = self.tmp / f'{directory.name}-{script}.out'
                with self.subTest(directory=directory.name, script=script):
                    result = self.run_script(directory, script, out)
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn(REFUSAL, result.stderr)
                    self.assertFalse(out.exists())
        calls = self.log.read_text() if self.log.exists() else ''
        self.assertEqual(calls, '', 'docker was called before the refusal')

    def test_runs_in_a_checkout_reached_through_a_symlink(self):
        link = self.tmp / 'linked'
        link.symlink_to(self.repo, target_is_directory=True)
        self.assert_archives_hold_the_tracked_files(link)

    def test_ignores_the_users_git_config(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        hostile = Path(temp.name).resolve()
        marker = hostile / 'hook-ran'
        write(hostile / 'hooks' / 'pre-commit', f'#!/bin/sh\ntouch "{marker}"\nexit 1\n', 0o755)
        write(hostile / 'attributes', 'README.md export-ignore\n')
        write(hostile / '.config' / 'git' / 'attributes', 'README.md export-ignore\n')
        write(hostile / 'xdg' / 'git' / 'attributes', 'README.md export-ignore\n')
        write(hostile / 'gitconfig', f'[core]\n\thooksPath = {hostile / "hooks"}\n'
                                     f'\tattributesFile = {hostile / "attributes"}\n'
                                     f'\texcludesFile = {hostile / "ignore"}\n')
        write(hostile / 'ignore', 'README.md\n')
        hostile_env = {
            'HOME': str(hostile),
            'XDG_CONFIG_HOME': str(hostile / 'xdg'),
            'GIT_CONFIG_GLOBAL': str(hostile / 'gitconfig'),
            'GIT_CONFIG_COUNT': '1',
            'GIT_CONFIG_KEY_0': 'core.attributesFile',
            'GIT_CONFIG_VALUE_0': str(hostile / 'attributes'),
            'GIT_CONFIG_PARAMETERS': f"'core.hooksPath={hostile / 'hooks'}'",
        }
        with mock.patch.dict(os.environ, hostile_env):
            # Rebuild through the fixture helper while every user config channel is hostile.
            self._setup_project('isolated-project', os.environ)
            self.assertEqual(self.git_env['HOME'], str(self.tmp / 'home'))
            self.assertEqual(self.git_env['XDG_CONFIG_HOME'], str(self.tmp / 'xdg'))
            self.assertEqual({k for k in self.git_env if k.startswith('GIT_CONFIG_')},
                             {'GIT_CONFIG_NOSYSTEM', 'GIT_CONFIG_GLOBAL'})
            self.assert_archives_hold_the_tracked_files(self.repo)
        self.assertIn('README.md', self.tracked)
        self.assertFalse(marker.exists(), 'the global pre-commit hook ran')


class EmbeddedCopyTests(unittest.TestCase):
    def test_embedded_copies_match(self):
        text = (ROOT / 'IMPLEMENTATION.md').read_text()
        for name in SCRIPTS + ('scripts/verify/01_infrastructure.sh', 'scripts/verify/README.md',
                               'scripts/tests/test_package_archives.py'):
            with self.subTest(file=name):
                fence = '````' if name.endswith('.md') else '```'
                language = 'markdown' if name.endswith('.md') else 'bash' if name.endswith('.sh') else 'python'
                header = f'### {name}\n\n'
                start = text.index(header) + len(header)
                start = text.index(f'{fence}{language}\n', start) + len(fence + language) + 1
                end = text.index('\n' + fence + '\n', start)
                self.assertEqual(text[start:end], (ROOT / name).read_text().rstrip('\n'))


if __name__ == '__main__':
    unittest.main()
