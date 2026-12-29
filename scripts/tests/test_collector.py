"""Focused optional collector checks. Host stdlib plus Docker Compose config only.
No application container is started by these checks.
"""
import copy
import hashlib
import gzip
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def archive(path, config, layer=b'synthetic layer', tags=None):
    with tarfile.open(path, 'w') as tar:
        data = {'config': config, 'layer': layer,
                'manifest.json': json.dumps([{'Config': 'config', 'Layers': ['layer'], 'RepoTags': tags}]).encode(),
                'index.json': b'{"untrusted":"must not pass to Docker"}'}
        for name, body in data.items():
            item = tarfile.TarInfo(name); item.size = len(body)
            tar.addfile(item, io.BytesIO(body))


class Offline(unittest.TestCase):
    def setUp(self):
        self.module = load('collector_offline', 'scripts/collector_offline.py')
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.input = Path(self.temp.name) / 'input.tar'
        self.output = Path(self.temp.name) / 'output.tar'
        self.config = json.dumps({'architecture': 'arm64', 'os': 'linux',
            'rootfs': {'diff_ids': [self.module.sha(b'synthetic layer')]}}).encode()
        self.module.PIN = {'config_ids': {'arm64': self.module.sha(self.config)}}

    def test_verified_bytes_strip_untrusted_tags_and_index(self):
        archive(self.input, self.config, tags=['rag-docker-api:latest'])
        expected = self.module.sanitize(self.input, self.output, 'arm64')
        self.assertEqual(expected, self.module.sha(self.config))
        with tarfile.open(self.output) as tar:
            self.assertEqual(set(tar.getnames()), {'config.json', 'manifest.json', 'layer-0.tar'})
            manifest = json.load(tar.extractfile('manifest.json'))
            self.assertIsNone(manifest[0]['RepoTags'])

    def test_layer_tampering_rejected_before_output(self):
        archive(self.input, self.config, b'tampered')
        with self.assertRaisesRegex(ValueError, 'layer differs'):
            self.module.sanitize(self.input, self.output, 'arm64')
        self.assertFalse(self.output.exists())

    def test_untrusted_config_cannot_select_image(self):
        archive(self.input, b'{}')
        with self.assertRaisesRegex(ValueError, 'trusted platform pin'):
            self.module.sanitize(self.input, self.output, 'arm64')

    def test_wrong_platform_refused(self):
        archive(self.input, self.config)
        with self.assertRaises(KeyError):
            self.module.sanitize(self.input, self.output, 'amd64')

    def test_duplicate_archive_names_refused(self):
        archive(self.input, self.config)
        with tarfile.open(self.input, 'a') as tar:
            data = b'[]'; item = tarfile.TarInfo('manifest.json'); item.size = len(data)
            tar.addfile(item, io.BytesIO(data))
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            self.module.sanitize(self.input, self.output, 'arm64')

    def test_tar_terminators_and_trailing_bytes(self):
        archive(self.input, self.config)
        original = self.input.read_bytes()
        with tarfile.open(self.input) as tar:
            list(tar)
            end = tar.offset
        for suffix in (b'', bytes(512), bytes(1023), bytes(1024)+b'x', bytes(1024)+b'x'*512):
            with self.subTest(length=len(suffix)):
                self.input.write_bytes(original[:end]+suffix)
                with self.assertRaisesRegex(ValueError, 'terminator'):
                    self.module.sanitize(self.input,self.output,'arm64')
                self.assertFalse(self.output.exists())
        for padding in (1024, 2048):
            self.input.write_bytes(original[:end]+bytes(padding))
            self.module.sanitize(self.input,self.output,'arm64')
            self.output.unlink()

    def test_manifest_shapes_and_missing_references(self):
        for image in (None, [], 'bad', {}, {'Config':None,'Layers':[]},
                      {'Config':'config','Layers':None}, {'Config':'config','Layers':['']},
                      {'Config':'config','Layers':[1]}, {'Config':'missing','Layers':[]},
                      {'Config':'config','Layers':['missing']}):
            with self.subTest(image=image):
                with tarfile.open(self.input,'w') as tar:
                    for name, data in [('manifest.json',json.dumps([image]).encode()),('config',self.config)]:
                        item=tarfile.TarInfo(name); item.size=len(data);tar.addfile(item,io.BytesIO(data))
                with self.assertRaises(ValueError):
                    self.module.sanitize(self.input,self.output,'arm64')
                self.assertFalse(self.output.exists())

    def test_package_checks_content_for_both_image_stores(self):
        self.module.PIN['image'] = 'collector@sha256:' + 'a'*64
        for identity in (self.module.sha(self.config), 'sha256:'+'b'*64):
            for tampered in (False, True):
                with self.subTest(identity=identity, tampered=tampered):
                    layer = b'wrong' if tampered else b'synthetic layer'
                    if identity != self.module.sha(self.config):
                        layer = gzip.compress(layer)
                    archive(self.input, self.config, layer)
                    def save(command, **kwargs):
                        self.assertEqual(command[-1], self.module.PIN['image'])
                        self.assertEqual(command[command.index('--platform')+1], 'linux/arm64')
                        shutil.copy(self.input, command[command.index('-o')+1])
                    metadata = Path(self.temp.name)/'collector.json'
                    metadata.unlink(missing_ok=True)
                    with patch('sys.argv', ['collector_offline', 'package', self.temp.name]), \
                         patch.object(self.module.subprocess, 'check_output', side_effect=[json.dumps([
                             {'Id':identity, 'Architecture':'arm64', 'Os':'linux'}]).encode(), '1.48 1.48']), \
                         patch.object(self.module.subprocess, 'run', side_effect=save):
                        if tampered:
                            with self.assertRaisesRegex(ValueError, 'layer differs'):
                                self.module.main()
                            self.assertFalse(metadata.exists())
                        else:
                            self.module.main()
                            self.assertEqual(json.loads(metadata.read_text())['architecture'], 'arm64')
                            self.module.sanitize(Path(self.temp.name)/'collector.tar', self.output, 'arm64')

    def test_package_requires_platform_save_support(self):
        self.module.PIN['image'] = 'collector@sha256:' + 'a'*64
        for version in ('1.47 1.48', '1.48 1.47', 'unavailable'):
            with self.subTest(version=version), \
                 patch('sys.argv', ['collector_offline', 'package', self.temp.name]), \
                 patch.object(self.module.subprocess, 'check_output', side_effect=[
                     json.dumps([{'Architecture':'arm64','Os':'linux'}]).encode(), version]), \
                 patch.object(self.module.subprocess, 'run') as save:
                with self.assertRaisesRegex(ValueError, 'Docker|Docker API'):
                    self.module.main()
                save.assert_not_called()
                self.assertFalse((Path(self.temp.name)/'collector.tar').exists())

    @unittest.skipUnless(os.environ.get('RAG_TEST_REAL_COLLECTOR_SAVE') == '1',
                         'requires explicitly enabled local Docker integration')
    def test_real_platform_save_and_prepare(self):
        # Uses the locally pinned image only. No pull or containers.
        pin = json.loads((ROOT/'telemetry/image.json').read_text())
        module = load('real_collector_offline', 'scripts/collector_offline.py')
        folder = Path(self.temp.name)
        with patch('sys.argv', ['collector_offline', 'package', str(folder)]):
            module.main()
        with patch('sys.argv', ['collector_offline', 'prepare', str(folder), '--output', str(self.output)]):
            module.main()
        self.assertTrue(self.output.is_file())
        self.assertEqual(json.loads((folder/'collector.json').read_text())['architecture'],
                         json.loads(subprocess.check_output(['docker', 'image', 'inspect', pin['image']]))[0]['Architecture'])

    def test_compressed_layer_expansion_is_bounded(self):
        archive(self.input, self.config, gzip.compress(b'x'*100000))
        with patch.object(self.module, 'LIMIT', 20000):
            with self.assertRaisesRegex(ValueError, 'expanded collector layers'):
                self.module.sanitize(self.input, self.output, 'arm64')
        self.assertFalse(self.output.exists())

    def test_corrupt_compressed_layer_refused_before_output(self):
        # A truncated containerd-style gzip layer fails closed.
        archive(self.input, self.config, gzip.compress(b'synthetic layer')[:-6])
        with self.assertRaisesRegex(ValueError, 'invalid compressed collector layer'):
            self.module.sanitize(self.input, self.output, 'arm64')
        self.assertFalse(self.output.exists())

    def test_prepare_metadata_shapes(self):
        for data in (None, [], 'bad', 42, True):
            with self.subTest(data=data):
                Path(self.temp.name,'collector.json').write_text(json.dumps(data))
                with patch('sys.argv',['collector_offline','prepare',self.temp.name,'--output',str(self.output)]), \
                     patch.object(self.module.subprocess,'check_output',return_value='arm64'):
                    with self.assertRaisesRegex(ValueError,'metadata object'):
                        self.module.main()
                self.assertFalse(self.output.exists())


class Installer(unittest.TestCase):
    def test_default_and_optional_commands_and_missing_payload(self):
        # telemetry-timeout: 5 of 6 services run on every poll; slow-start: 4, 5, then 6.
        for mode in ('default', 'optional', 'containerd', 'wrong-loaded', 'missing', 'telemetry-timeout', 'slow-start'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as folder:
                root = Path(folder)
                for sub in ('scripts', 'telemetry', 'offline', 'bin'):
                    (root/sub).mkdir()
                shutil.copy(ROOT/'install-offline.sh', root/'install-offline.sh')
                shutil.copy(ROOT/'scripts/collector_offline.py', root/'scripts/collector_offline.py')
                layer = b'fixture layer'
                config = json.dumps({'architecture':'arm64', 'os':'linux',
                    'rootfs':{'diff_ids':['sha256:'+hashlib.sha256(layer).hexdigest()]}}).encode()
                identity = 'sha256:'+hashlib.sha256(config).hexdigest()
                (root/'telemetry/image.json').write_text(json.dumps({'config_ids':{'arm64':identity}}))
                (root/'offline/images.tar.gz').touch()
                (root/'offline/ollama_models.tar.gz').touch()
                if mode in ('optional', 'containerd', 'wrong-loaded', 'telemetry-timeout', 'slow-start'):
                    target = root/'offline/collector.tar'
                    archive(target, config, layer)
                    (root/'offline/collector.json').write_text(json.dumps({'architecture':'arm64',
                        'archive_sha256':hashlib.sha256(target.read_bytes()).hexdigest()}))
                stub = root/'bin/docker'
                stub.write_text(r"""#!/usr/bin/env python3
import json,os,sys,shutil,tarfile
with open(os.environ['TEST_LOG'],'a') as f: f.write(json.dumps(sys.argv[1:])+'\n')
a=sys.argv[1:]
if a[:1]==['info'] and '--format' in a: print('aarch64')
elif a[:1]==['load'] and a[-1].endswith('collector.tar'):
 with tarfile.open(a[-1]) as tar:
  manifest=json.load(tar.extractfile('manifest.json'))
  assert manifest[0]['RepoTags']==['rag-offline-collector:'+os.environ['TEST_CONFIG'].split(':')[1]]
  assert 'index.json' not in tar.getnames()
elif a[:2]==['image','inspect']: print(os.environ['TEST_ID'])
elif a[:2]==['image','save']:
 assert a[-1]==os.environ['TEST_ID']
 shutil.copy('offline/collector.tar',a[a.index('-o')+1])
 if os.environ['TEST_MODE']=='wrong-loaded':
  with tarfile.open(a[a.index('-o')+1], 'a') as tar:
   import io
   data=b'wrong'; item=tarfile.TarInfo('config'); item.size=len(data)
   tar.addfile(item,io.BytesIO(data))
elif a[:2]==['compose','ps'] and '--services' in a:
 with open(os.environ['TEST_LOG']) as f: polls=sum(1 for x in f if json.loads(x)[:2]==['compose','ps'] and '--services' in json.loads(x))
 counts=os.environ['TEST_COUNT'].split(',')
 for i in range(int(counts[min(polls,len(counts))-1])): print('service'+str(i))
""")
                stub.chmod(0o755)
                sleep = root/'bin/sleep'
                sleep.write_text(r"""#!/usr/bin/env python3
import json,os,sys
with open(os.environ['TEST_LOG'],'a') as f: f.write(json.dumps(['sleep']+sys.argv[1:])+'\n')
""")
                sleep.chmod(0o755)
                env = {**os.environ, 'PATH':str(root/'bin')+os.pathsep+os.environ['PATH'],
                       'TEST_LOG':str(root/'calls'), 'TEST_ID':identity if mode in ('optional', 'telemetry-timeout', 'slow-start') else 'sha256:'+'b'*64, 'TEST_CONFIG':identity, 'TEST_MODE':mode,
                       'TEST_COUNT':{'default':'5', 'telemetry-timeout':'5', 'slow-start':'4,5,6'}.get(mode, '6')}
                run = subprocess.run(['bash', str(root/'install-offline.sh'), *([] if mode=='default' else ['--telemetry'])],
                                     env=env, text=True, capture_output=True)
                if mode == 'missing':
                    self.assertNotEqual(run.returncode,0)
                    self.assertFalse((root/'calls').exists())
                    self.assertIn('offline/collector.tar missing',run.stderr+run.stdout)
                    continue
                calls = [json.loads(x) for x in (root/'calls').read_text().splitlines()]
                if mode == 'wrong-loaded':
                    self.assertNotEqual(run.returncode,0)
                    self.assertFalse(any(x[:1]==['compose'] for x in calls))
                    continue
                polls = calls.count(['compose','ps','--services','--filter','status=running'])
                if mode == 'telemetry-timeout':
                    # One service still missing after 60 polls fails the install (#937).
                    self.assertEqual(run.returncode,1,run.stdout+run.stderr)
                    self.assertEqual((polls, calls.count(['sleep','5'])), (60, 60))
                    self.assertEqual(calls[-1],['compose','ps'])
                    self.assertIn('ERROR: only 5 of 6 services are running after 5 minutes.',run.stderr)
                    self.assertNotIn('http://localhost:8080',run.stdout)
                    continue
                self.assertEqual(run.returncode,0,run.stderr)
                if mode == 'slow-start':
                    # The wait stops at the first poll that sees every service (#937).
                    self.assertEqual((polls, calls.count(['sleep','5'])), (3, 2))
                    self.assertIn('The requested services are up: open http://localhost:8080',run.stdout.splitlines())
                up = next(x for x in calls if x[:2]==['compose','up'])
                restore = next(x for x in calls if x[:2]==['compose','run'])
                if mode in ('optional', 'containerd', 'wrong-loaded', 'slow-start'):
                    self.assertIn('--pull',up); self.assertIn('never',up)
                    self.assertIn('--pull=never',restore)
                else:
                    self.assertEqual(up,['compose','up','-d','--no-build'])
                    self.assertNotIn('--pull=never',restore)


class Packager(unittest.TestCase):
    def test_printed_install_command_matches_bundle_mode(self):
        for telemetry in (False,True):
            with self.subTest(telemetry=telemetry), tempfile.TemporaryDirectory() as folder:
                root=Path(folder);(root/'bin').mkdir();(root/'scripts').mkdir()
                shutil.copy(ROOT/'package-offline.sh',root/'package-offline.sh')
                # package-offline.sh reads the model names the entrypoint pulls (#647),
                # resolved from the compose settings by models.sh and compose-models.sh (#671).
                (root/'ollama').mkdir()
                for name in ('entrypoint.sh','models.sh','compose-models.sh'):shutil.copy(ROOT/'ollama'/name,root/'ollama'/name)
                # It also tags and saves the backup scripts' age image (#852).
                (root/'scripts/age').mkdir()
                for name in ('backup-common.sh','age/Dockerfile'):shutil.copy(ROOT/'scripts'/name,root/'scripts'/name)
                (root/'scripts/collector_offline.py').write_text("from pathlib import Path\nimport sys\nPath(sys.argv[2],'collector.tar').touch()\n")
                stub=root/'bin/docker'
                stub.write_text("""#!/usr/bin/env python3
import sys,json,pathlib
args=sys.argv[1:]
if args[:2]==['compose','config']:print(json.dumps({'name':'fixture','services':{'ollama':{'environment':{'LLM_MODEL':'llama3.1:8b','BUILD_LLM_MODEL':'','ANSWER_LLM_MODEL':''}}}}))
if args[:1]==['run']:
 for arg in args:
  if arg.endswith(':/out'):pathlib.Path(arg[:-5],'ollama_models.tar.gz').touch()
""")
                stub.chmod(0o755)
                # The packager archives committed source, so exercise a real
                # scratch checkout while keeping Docker stubbed.
                git = ['git', '-c', 'core.hooksPath=/dev/null',
                       '-c', 'commit.gpgsign=false', '-c', 'user.name=Test',
                       '-c', 'user.email=test@example.invalid']
                for args in (['init', '-q'], ['add', 'package-offline.sh', 'scripts', 'ollama'],
                             ['commit', '-qm', 'fixture']):
                    subprocess.run(git + args, cwd=root, check=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                result=subprocess.run(['bash',str(root/'package-offline.sh'),*(['--telemetry'] if telemetry else []),'bundle.tar'],
                    env={**os.environ,'PATH':str(root/'bin')+os.pathsep+os.environ['PATH']},text=True,capture_output=True)
                self.assertEqual(result.returncode,0,result.stderr)
                self.assertEqual(result.stdout.splitlines()[-1],'  bash install-offline.sh'+(' --telemetry' if telemetry else ''))
                with tarfile.open(root/'bundle.tar') as tar:
                    self.assertEqual('rag-docker/offline/collector.tar' in tar.getnames(),telemetry)


class PythonGate(unittest.TestCase):
    # #517 item 5: --telemetry needs host Python 3.11+, checked with a clear
    # message before Docker or the collector helper runs; the default path
    # never checks Python; the Docker check comes before the collector block.
    def bin(self, root, docker_info_ok):
        (root/'bin').mkdir(exist_ok=True)
        log = root/'calls'
        old = root/'bin/python3'
        old.write_text('#!/bin/bash\ncase "$*" in *version_info*) exit 1;; esac\nexec %s "$@"\n' % sys.executable)
        old.chmod(0o755)
        docker = root/'bin/docker'
        docker.write_text('#!/bin/bash\necho "$*" >> %s\n[ "$1" = info ] && exit %d\nexit 0\n' % (log, 0 if docker_info_ok else 1))
        docker.chmod(0o755)
        return log

    def installer(self, root):
        for sub in ('scripts', 'offline'):
            (root/sub).mkdir()
        shutil.copy(ROOT/'install-offline.sh', root/'install-offline.sh')
        (root/'scripts/collector_offline.py').write_text("import pathlib\npathlib.Path(__file__).with_name('helper-ran').touch()\n")
        for name in ('images.tar.gz', 'ollama_models.tar.gz', 'collector.tar', 'collector.json'):
            (root/'offline'/name).touch()

    def run_script(self, root, *args, old_python=False):
        if not old_python:
            (root/'bin/python3').unlink(missing_ok=True)
            (root/'bin/python3').symlink_to(sys.executable)
        path = str(root/'bin') + os.pathsep + os.environ['PATH']
        return subprocess.run(['bash', *args], cwd=root, env={**os.environ, 'PATH': path}, text=True, capture_output=True)

    def test_installer_refuses_old_python_only_for_telemetry(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); self.installer(root); log = self.bin(root, docker_info_ok=False)
            run = self.run_script(root, 'install-offline.sh', '--telemetry', old_python=True)
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            self.assertIn('--telemetry requires Python 3.11 or newer', run.stderr)
            self.assertFalse(log.exists(), 'Docker ran before the Python check')
            self.assertFalse((root/'scripts/helper-ran').exists())
            # The default path doesn't need Python: it reaches the Docker check.
            run = self.run_script(root, 'install-offline.sh', old_python=True)
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            self.assertNotIn('Python', run.stderr)
            self.assertIn('Docker is not running', run.stderr)

    def test_installer_checks_docker_before_the_collector_block(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); self.installer(root); log = self.bin(root, docker_info_ok=False)
            run = self.run_script(root, 'install-offline.sh', '--telemetry')
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            self.assertIn('Docker is not running', run.stderr)
            self.assertEqual(log.read_text().split(), ['info'])
            self.assertFalse((root/'scripts/helper-ran').exists(), 'collector helper ran before the Docker check')
            self.assertNotIn('Validating and loading', run.stdout)

    def test_packager_refuses_old_python_for_telemetry_before_docker(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); shutil.copy(ROOT/'package-offline.sh', root/'package-offline.sh')
            git = ['git', '-c', 'core.hooksPath=/dev/null', '-c', 'commit.gpgsign=false',
                   '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid']
            for args in (['init', '-q'], ['add', 'package-offline.sh'], ['commit', '-qm', 'fixture']):
                subprocess.run(git + args, cwd=root, check=True, capture_output=True)
            log = self.bin(root, docker_info_ok=True)
            run = self.run_script(root, 'package-offline.sh', '--telemetry', 'bundle.tar', old_python=True)
            self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
            self.assertIn('--telemetry requires Python 3.11 or newer to prepare the bundled Collector', run.stderr)
            self.assertFalse(log.exists(), 'Docker ran before the Python check')
            self.assertFalse((root/'bundle.tar').exists())


class Compose(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = {**os.environ, 'RAG_VERIFY_PORT': '18081', 'RAG_EXPORTS_DIR': '/tmp/collector-test-exports',
                   'COMPOSE_PROFILES': 'telemetry', 'RAG_VERIFY_HARNESS': str(ROOT)}
        cls.cmd = ['docker', 'compose', '-p', 'rag-verify', '-f', str(ROOT/'docker-compose.yml'),
                   '-f', str(ROOT/'docker-compose.telemetry.yml'), '-f', str(ROOT/'docker-compose.verify.yml'),
                   '-f', str(ROOT/'docker-compose.telemetry.verify.yml'), 'config', '--format', 'json']
        cls.config = json.loads(subprocess.check_output(cls.cmd, env=cls.env))
        cls.guard = re.findall(r"python3 - [^\n]*<<'GUARDPY'\n(.*?)\nGUARDPY", (ROOT/'scripts/verify/stack.sh').read_text(), re.S)[0]

    def run_guard(self, config, checkout=ROOT, pin=''):
        with tempfile.NamedTemporaryFile(mode='w') as file:
            json.dump(config, file); file.flush()
            return subprocess.run(['python3', '-', str(checkout), self.env['RAG_EXPORTS_DIR'], '18081', file.name, str(ROOT),
                                   'default', pin],
                                  input=self.guard, text=True, capture_output=True)

    def test_optional_config_passes_full_guard(self):
        result = self.run_guard(self.config)
        self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
        api = self.config['services']['api']['environment']
        self.assertEqual(api['RAG_OTEL_ENABLED'], 'true')
        self.assertEqual(api['RAG_OTEL_ENDPOINT'], 'http://otel-collector:4318')

    def test_default_does_not_include_collector_or_enable_api(self):
        value = json.loads(subprocess.check_output(['docker', 'compose', '-f', str(ROOT/'docker-compose.yml'),
                                                    'config', '--format', 'json']))
        self.assertEqual(len(value['services']), 5)
        self.assertNotIn('RAG_OTEL_ENABLED', value['services']['api']['environment'])

    def test_ambient_inputs_and_distinct_checkout(self):
        hostile={k:'invalid' for k in self.config['services']['api']['environment'] if k.startswith('RAG_OTEL_')}
        config=json.loads(subprocess.check_output(self.cmd,env={**self.env,**hostile}))
        self.assertEqual(config,self.config)
        with tempfile.TemporaryDirectory() as folder:
            checkout=Path(folder)
            for name in ('docker-compose.yml','docker-compose.telemetry.yml'):
                shutil.copy(ROOT/name,checkout/name)
            cmd=[str(checkout/Path(x).name) if x in (str(ROOT/'docker-compose.yml'),str(ROOT/'docker-compose.telemetry.yml')) else x for x in self.cmd]
            value=json.loads(subprocess.check_output(cmd,env=self.env))
            for service in ('otel-collector','otel-capture'):
                mount=next(v for v in value['services'][service]['volumes'] if v['type']=='bind')
                self.assertTrue(mount['source'].startswith(str(ROOT/'scripts/verify')))
            result=self.run_guard(value,checkout)
            self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            guard=load('guard','scripts/verify/telemetry_guard.py')
            self.assertEqual(guard.check(value,ROOT),[])
            for service in ('otel-collector','otel-capture'):
                changed=copy.deepcopy(value)
                next(v for v in changed['services'][service]['volumes'] if v['type']=='bind')['source']=str(checkout/'scripts/verify')
                self.assertTrue(guard.check(changed,ROOT))

    def test_reviewed_pin_changes_only_tag_and_digest(self):
        # #532: a changed collector pin passes only with an evaluator-supplied
        # reviewed pin of the harness pin's repository.
        harness = json.loads((ROOT/'telemetry/image.json').read_text())['image']
        repository = harness.split('@')[0].rsplit(':', 1)[0]
        bumped = repository + ':0.999.0@sha256:' + 'b'*64
        config = copy.deepcopy(self.config)
        config['services']['otel-collector']['image'] = bumped
        guard = load('guard', 'scripts/verify/telemetry_guard.py')
        self.assertNotEqual(self.run_guard(config).returncode, 0)
        self.assertTrue(guard.check(config, ROOT))
        with tempfile.TemporaryDirectory() as folder:
            def pin_file(name, value):
                path = Path(folder)/name
                path.write_text(json.dumps(value) if not isinstance(value, str) else value)
                return str(path)
            good = pin_file('good.json', {'image': bumped})
            result = self.run_guard(config, pin=good)
            self.assertEqual(result.returncode, 0, result.stdout+result.stderr)
            self.assertEqual(guard.check(config, ROOT, good), [])
            # The harness pin itself no longer matches once a reviewed pin is given.
            self.assertTrue(guard.check(self.config, ROOT, good))
            refused = {
                'another repository': pin_file('other.json', {'image': 'ghcr.io/example/collector:0.999.0@sha256:'+'b'*64}),
                'no digest': pin_file('nodigest.json', {'image': repository + ':0.999.0'}),
                'no tag': pin_file('notag.json', {'image': repository + '@sha256:'+'b'*64}),
                'not JSON': pin_file('broken.json', 'not json'),
                'no image': pin_file('noimage.json', {'config_ids': {}}),
                'missing file': str(Path(folder)/'missing.json'),
            }
            for case, pin in refused.items():
                with self.subTest(case=case):
                    self.assertNotEqual(self.run_guard(config, pin=pin).returncode, 0)
                    self.assertTrue(guard.check(config, ROOT, pin))
                    # A bad pin never lets the harness pin through either.
                    self.assertTrue(guard.check(self.config, ROOT, pin))

    def test_unsafe_variants_still_refused(self):
        mutations = [
            lambda c: c['services']['otel-collector'].update(command=['--config=http://outside.invalid/config']),
            lambda c: c['services']['otel-capture'].update(command=['python', '/tmp/replacement.py']),
            lambda c: c['services']['otel-capture'].update(entrypoint=['sh']),
            lambda c: c['services']['otel-collector'].update(ports=[{'target':4318, 'published':'4318'}]),
            lambda c: c['services']['otel-collector'].update(mem_limit='0'),
            lambda c: c['services']['otel-collector'].update(image='evil:latest'),
            lambda c: c['services']['api'].update(mem_limit='268435456'),
            lambda c: c['services']['api']['depends_on'].update({'otel-collector': {'condition':'service_started'}}),
            lambda c: c['services']['otel-capture']['volumes'][0].update(source='/private/secret'),
            lambda c: c['services']['otel-collector'].update(logging={'driver':'json-file'}),
        ]
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                config = copy.deepcopy(self.config); mutate(config)
                self.assertNotEqual(self.run_guard(config).returncode, 0)

    def test_operator_profile_publishes_nothing_and_stays_off_app_health_chain(self):
        # The operator overlay keeps the collector pinned, bounded, unpublished
        # and outside the default application dependency chain.
        base = ['docker', 'compose', '-p', 'rag-otel-operator-config', '-f', str(ROOT/'docker-compose.yml'),
                '-f', str(ROOT/'docker-compose.telemetry.yml'), 'config', '--format', 'json']
        env = {k: v for k, v in os.environ.items() if not k.startswith(('COMPOSE_', 'RAG_OTEL_'))}
        enabled = json.loads(subprocess.check_output(base, env={**env, 'COMPOSE_PROFILES': 'telemetry'}))
        collector = enabled['services']['otel-collector']
        pin = json.loads((ROOT/'telemetry/image.json').read_text())['image']
        self.assertEqual(collector['image'], pin)
        self.assertRegex(pin, r'@sha256:[0-9a-f]{64}$')
        self.assertFalse(collector.get('ports'))
        self.assertFalse(collector.get('depends_on'))
        self.assertEqual(str(collector['mem_limit']), '268435456')
        self.assertEqual(collector['cpus'], 0.5)
        self.assertIs(collector['read_only'], True)
        mount = next(v for v in collector['volumes'] if v['type'] == 'bind')
        self.assertEqual(mount['source'], str(ROOT/'telemetry/collector.yaml'))
        self.assertIs(mount.get('read_only'), True)
        for name, service in enabled['services'].items():
            if name != 'otel-collector':
                self.assertNotIn('otel-collector', service.get('depends_on') or {}, name)
        published = [(name, p) for name, service in enabled['services'].items() for p in service.get('ports', [])]
        self.assertEqual([name for name, _ in published], ['proxy'], published)
        self.assertEqual(enabled['services']['api']['environment']['RAG_OTEL_ENDPOINT'], 'http://otel-collector:4318')
        plain = json.loads(subprocess.check_output(base, env=env))
        self.assertNotIn('otel-collector', plain['services'])


class OperatorConfigs(unittest.TestCase):
    # Validate operator configs with the current pinned Collector image and no network.
    @classmethod
    def setUpClass(cls):
        cls.image = json.loads((ROOT/'telemetry/image.json').read_text())['image']
        if subprocess.run(['docker', 'image', 'inspect', cls.image], capture_output=True).returncode:
            raise unittest.SkipTest('pinned collector image not present locally')

    def validate(self, folder, name, extra=()):
        return subprocess.run(['docker', 'run', '--rm', '--network', 'none', *extra,
                               '-v', f'{folder}:/cfg:ro', self.image, 'validate', f'--config=/cfg/{name}'],
                              text=True, capture_output=True)

    def test_operator_configs_load_and_a_bad_key_is_refused(self):
        result = self.validate(ROOT/'telemetry', 'collector.yaml')
        self.assertEqual(result.returncode, 0, result.stderr)
        with tempfile.TemporaryDirectory() as secrets:
            Path(secrets, 'otel-headers.yaml').write_text('authorization: "Bearer reviewer-dummy"\n')
            os.chmod(secrets, 0o755)
            extra = ('-e', 'RAG_COLLECTOR_DESTINATION=https://destination.invalid:4318', '-v', f'{secrets}:/run/secrets:ro')
            result = self.validate(ROOT/'telemetry', 'collector-otlp.example.yaml', extra)
            self.assertEqual(result.returncode, 0, result.stderr)
            text = (ROOT/'telemetry/collector-otlp.example.yaml').read_text()
            self.assertIn('queue_size: 32', text)
            Path(secrets, 'bad.yaml').write_text(text.replace('queue_size: 32', 'queue_sizee: 32'))
            result = subprocess.run(['docker', 'run', '--rm', '--network', 'none', *extra, self.image,
                                     'validate', '--config=/run/secrets/bad.yaml'], text=True, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('queue_sizee', result.stderr + result.stdout)


if __name__ == '__main__':
    unittest.main()
