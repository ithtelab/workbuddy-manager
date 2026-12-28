"""只运行 bins 的下载与校验部分，所有网络、安装和解包操作均为本地替身。"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[2]
_SH = shutil.which('sh')
# 三组分别为 download.docker.com 的原始静态包，以及官方 Compose Release 的 .sha256。
_PINS = (
    (('amd64', 'x86_64'), 'x86_64', 'x86_64',
     '9b4f6fe406e50f9085ee474c451e2bb5adb119a03591f467922d3b4e2ddf31d3',
     'dba9d98e1ba5bfe11d88c99b9bd32fc4a0624a30fafe68eea34d61a3e42fd372'),
    (('arm64', 'aarch64'), 'aarch64', 'aarch64',
     '4da6a6c7502b7ab561675a5ff5ac192d9b49d76d0b8847cf17ade246122279f4',
     'd26373b19e89160546d15407516cc59f453030d9bc5b43ba7faf16f7b4980137'),
    (('arm', 'armv7l'), 'armhf', 'armv7',
     '3bb75ca75ae485e0e10014da8da6a72b850a0ad4d7ad7f0f3a4564e4469f45cc',
     '66aa2f460820b17aaa71e65b2c70e55eb27c11bdb9816169c322065a5b016d29'),
)
_STUBS = r'''
apk() { :; }
curl() {
    url=''
    dest=''
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --url) shift; url="$1" ;;
            -o) shift; dest="$1" ;;
        esac
        shift
    done
    printf 'GET %s\n' "$url"
    case "$dest" in
        ./docker.tgz) printf '%s' "$CLI_DATA" > "$dest" ;;
        ./docker-compose) printf '%s' "$COMPOSE_DATA" > "$dest" ;;
        *) exit 91 ;;
    esac
}
'''
_CLI = 'local docker fixture'
_COMPOSE = 'local compose fixture'


@unittest.skipUnless(_SH, '需要 POSIX sh 或 Git Bash')
class DockerToolIntegrityTest(unittest.TestCase):
    def _run(self, *, inspect_pins=False, **args: str) -> subprocess.CompletedProcess:
        df = (_ROOT / 'Dockerfile').read_text(encoding='utf-8')
        stage = df.split(' AS bins\n', 1)[1].split('\nFROM ', 1)[0]
        defaults = {k: v.strip('"') for k, v in re.findall(r'^ARG (\w+)=(\S+)', stage, re.M)}
        # 在第一个实际消费二进制的指令前截断，避免运行任何工具或写入系统目录。
        run = stage.split('\nRUN ', 1)[1].replace('\\\n', '')
        cutoff = min(run.index(cmd) for cmd in ('tar -xzf', 'install -m', 'strip --', 'docker --version'))
        script = _STUBS
        if inspect_pins:
            script += 'sha256sum() { test "$1 $2" = "-c -" && cat; }\n'
        script += run[:cutoff].replace('/tmp/', './') + 'echo READY\n'
        env = dict(os.environ, **defaults, TARGETARCH='amd64', CLI_DATA=_CLI, COMPOSE_DATA=_COMPOSE)
        env.update(args)
        with tempfile.TemporaryDirectory() as folder:
            return subprocess.run([_SH, '-c', script], cwd=folder, env=env, timeout=15,
                                  capture_output=True, encoding='utf-8', errors='replace')

    def test_architecture_pins_and_urls(self):
        for aliases, cli, plugin, cli_sha, compose_sha in _PINS:
            for arch in aliases:
                with self.subTest(arch=arch):
                    p = self._run(inspect_pins=True, TARGETARCH=arch)
                    self.assertEqual(p.returncode, 0, p.stderr)
                    self.assertEqual(p.stdout.splitlines(), [
                        f'GET https://download.docker.com/linux/static/stable/{cli}/docker-27.3.1.tgz',
                        f'{cli_sha}  ./docker.tgz',
                        'GET https://github.com/docker/compose/releases/download/'
                        f'v2.40.3/docker-compose-linux-{plugin}',
                        f'{compose_sha}  ./docker-compose', 'READY'])

    def test_default_mirror_cannot_replace_archive_or_pin(self):
        for value in ('', hashlib.sha256(_CLI.encode()).hexdigest()):
            with self.subTest(override=bool(value)):
                p = self._run(DOCKER_CLI_BASE='https://mirror.invalid', DOCKER_CLI_SHA256=value)
                self.assertNotEqual(p.returncode, 0)
                self.assertNotIn('READY', p.stdout)
                if not value:
                    self.assertIn('GET https://mirror.invalid/linux/static/', p.stdout)
                    self.assertIn('docker.tgz', p.stdout + p.stderr)

    def test_custom_versions_require_a_single_digest_each(self):
        for arg, version, checksum in [('DOCKER_CLI_VERSION', '28.0.0', 'DOCKER_CLI_SHA256'),
                                       ('COMPOSE_VERSION', 'v2.39.0', 'COMPOSE_SHA256')]:
            for value in ('', 'z' * 64, '1' * 63, '1' * 64 + '\nfile'):
                with self.subTest(arg=arg, invalid=value):
                    p = self._run(**{arg: version, checksum: value})
                    self.assertNotEqual(p.returncode, 0)
                    self.assertIn(checksum, p.stderr)
                    self.assertNotIn('GET ', p.stdout)

    def test_custom_mirror_checks_both_payloads_before_unpacking(self):
        args = dict(DOCKER_CLI_BASE='https://mirror.invalid', COMPOSE_URL_PREFIX='https://proxy.invalid/',
                    DOCKER_CLI_VERSION='28.0.0', COMPOSE_VERSION='v2.39.0',
                    DOCKER_CLI_SHA256=hashlib.sha256(_CLI.encode()).hexdigest().upper(),
                    COMPOSE_SHA256=hashlib.sha256(_COMPOSE.encode()).hexdigest())
        p = self._run(**args)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('GET https://mirror.invalid/linux/static/stable/x86_64/docker-28.0.0.tgz', p.stdout)
        self.assertIn('GET https://proxy.invalid/https://github.com/docker/compose/releases/download/v2.39.0/', p.stdout)
        self.assertIn('READY', p.stdout)
        for name in ('CLI_DATA', 'COMPOSE_DATA'):
            with self.subTest(corrupt=name):
                p = self._run(**args, **{name: 'truncated download'})
                self.assertNotEqual(p.returncode, 0)
                self.assertNotIn('READY', p.stdout)


if __name__ == '__main__':
    unittest.main()
