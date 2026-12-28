"""用临时目录和命令替身检查容器入口，测试进程不改用户、用户组或实际属主。"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


_ENTRY = Path(__file__).resolve().parents[2] / 'deploy/docker-entrypoint.sh'
_SH = shutil.which('sh')
_STUBS = r'''
# 只使用 shell 内建命令，漏掉的替身必须直接失败。
PATH=./no-commands
id() {
    case "$*" in
        '-u') echo "$RUN_UID" ;;
        '-u app') echo "$APP_UID" ;;
        '-g app') echo "$APP_GID" ;;
        *) exit 2 ;;
    esac
}
awk() {
    case "$*" in
        *./etc/passwd) echo "$APP_HOME" ;;
        *./proc/mounts) case "$*" in *p=./app/data*) return 0 ;; *) return 1 ;; esac ;;
        *) exit 3 ;;
    esac
}
stat() {
    case "$2" in
        %u) echo 1026 ;;
        %g) echo 100 ;;
        %u:%g) if [ "$3" = ./app/data ]; then echo "$VOLUME_OWNER"; else echo "$APP_UID:$APP_GID"; fi ;;
        *) exit 4 ;;
    esac
}
groupmod() { echo "groupmod $*" >> trace; }
usermod() {
    # shadow 只在改 UID/GID 时递归处理目标 HOME。单纯 -d 不改归属。
    change_id=0
    while [ "$#" -gt 0 ]; do
        case "$1" in
            -d) APP_HOME="$2"; shift ;;
            -u|-g) change_id=1; shift ;;
            -m) exit 5 ;;
        esac
        shift
    done
    echo "usermod $change_id $APP_HOME" >> trace
    if [ "$change_id" = 1 ] && [ -e "$APP_HOME" ]; then
        echo "recursive home $APP_HOME" >> trace
    fi
}
chown() {
    echo "chown $*" >> trace
    case "$*" in *./app/server) [ "$READ_ONLY" != 1 ] ;; esac
}
mkdir() { echo "mkdir $*" >> trace; }
dirname() { echo "${1%/*}"; }
finish() { echo "exec $* home=$APP_HOME" >> trace; exit 0; }
'''


@unittest.skipUnless(_SH, '需 POSIX sh 或 Git Bash')
class EntrypointMountOwnershipTest(unittest.TestCase):
    def _run(self, *, placeholders=False, **overrides):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('server', 'web/out', 'deploy', 'upstream', '.local',
                         'data', '.workbuddy', '.workbuddy-ai'):
                (root / 'app' / name).mkdir(parents=True)
            for name in ('.version', 'CHANGELOG.md', 'README.md', 'README.en.md'):
                (root / 'app' / name).touch()
            for name in ('app/.workbuddy/auth', 'app/.workbuddy-ai/auth', 'host-workbuddy-auth'):
                if placeholders:
                    (root / name).touch()
                else:
                    (root / name).mkdir()
                    (root / name / 'login.info').touch()
            script = _ENTRY.read_text(encoding='utf-8')
            for prefix in ('/app', '/opt', '/nonexistent', '/host-workbuddy-auth',
                           '/var/run', '/etc', '/proc'):
                script = script.replace(prefix, '.' + prefix)
            script = script.replace('exec su-exec app "$@"', 'finish su-exec app "$@"')
            script = script.replace('exec "$@"', 'finish "$@"')
            env = {k: os.environ[k] for k in ('SystemRoot', 'WINDIR') if k in os.environ}
            env.update(RUN_UID='0', APP_UID='10001', APP_GID='10001', APP_HOME='./app',
                       VOLUME_OWNER='1026:100', READ_ONLY='0')
            env.update(overrides)
            result = subprocess.run([_SH, '-s', '--', 'manager'], input=_STUBS + script,
                                    cwd=tmp, env=env, capture_output=True, encoding='utf-8',
                                    timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            return (root / 'trace').read_text(encoding='utf-8').splitlines(), result.stderr

    def test_fix_image_without_traversing_desktop_mounts(self):
        for placeholders in (True, False):
            with self.subTest(placeholders=placeholders):
                lines, _ = self._run(placeholders=placeholders)
                self.assertEqual('exec su-exec app manager home=./app', lines[-1])
                self.assertIn('groupmod -o -g 100 app', lines)
                self.assertIn('usermod 1 ./nonexistent/workbuddy-manager', lines)
                self.assertIn('usermod 0 ./app', lines)
                self.assertFalse(any('recursive home' in line for line in lines), lines)
                owners = [line.split() for line in lines if line.startswith('chown ')]
                self.assertTrue(any(item[-1] == './app' for item in owners))
                self.assertFalse(any('R' in item[1] and item[-1] == './app' for item in owners))
                self.assertTrue(all('h' in item[1] for item in owners if item[-1].startswith('./app/')))
                self.assertFalse(any('workbuddy-auth' in word or '/.workbuddy' in word
                                     for item in owners for word in item))
                for name in ('data', '.local', 'server', 'web', 'upstream', 'deploy',
                             '.version', 'README.en.md', 'README.md', 'CHANGELOG.md'):
                    self.assertTrue(any('1026:100' in item and './app/' + name in item
                                        for item in owners), (name, owners))

    def test_group_only_change_and_read_only_image_still_drop_privileges(self):
        lines, err = self._run(PUID='10001', PGID='65000', READ_ONLY='1')
        self.assertIn('groupmod -o -g 65000 app', lines)
        self.assertFalse(any(line.startswith('usermod ') for line in lines))
        self.assertIn('./app/server', err)
        self.assertEqual('exec su-exec app manager home=./app', lines[-1])

    def test_recover_interrupted_home_and_reject_zero_padded_root(self):
        lines, _ = self._run(APP_HOME='./nonexistent/workbuddy-manager', PUID='00', PGID='81')
        self.assertIn('usermod 0 ./app', lines)
        self.assertFalse(any(line.startswith(('usermod 1', 'groupmod ')) for line in lines))
        self.assertEqual('exec su-exec app manager home=./app', lines[-1])
        lines, _ = self._run(PUID='1026', PGID='000')
        self.assertFalse(any(line.startswith(('usermod 1', 'groupmod ')) for line in lines))

    def test_explicit_user_or_disabled_ownership_is_untouched(self):
        for options in ({'WB_FIX_OWNERSHIP': '0'}, {'RUN_UID': '1000'}):
            with self.subTest(options=options):
                lines, _ = self._run(**options)
                self.assertTrue(any(line.startswith('mkdir ') for line in lines))
                self.assertFalse(any(line.startswith(('usermod ', 'groupmod ', 'chown ')) for line in lines))
                self.assertEqual('exec manager home=./app', lines[-1])


# 用已发布的 v2.13.2 Alpine 运行层实测 shadow、BusyBox 和 su-exec。
# 只运行本次提交的入口脚本和锁模块，禁用镜像默认入口、正常服务和健康检查。
_IMAGE = ('ghcr.io/ithtelab/workbuddy-manager:2.13.2@'
          'sha256:4e550eea33e4e63507e9e2825628fd730ebc92dc155626e80c6f670888f8a27f')
_DESKTOP = ('/app/.workbuddy/auth', '/app/.workbuddy-ai/auth', '/host-workbuddy-auth')
_PREPARE = r'''
check="$1"
shift
python3 -I -B - <<'PY'
import os, sys
from pathlib import Path
sys.path.insert(0, '/')
from candidate_lock import refresh_lock, refresh_lock_path

directory = Path('/tmp/lock-test')
directory.mkdir(mode=0o700)
os.chown(directory, 1026, 100)
for name in ('active', 'disabled', 'new'):
    active = directory / ('workbuddy-' + name + '.json')
    if name != 'new':
        auth = active if name == 'active' else active.with_name(active.name + '.disabled')
        auth.touch(mode=0o600)
        os.chown(auth, 1026, 100)
    with refresh_lock(active):
        info = refresh_lock_path(active).stat()
        assert info.st_uid == 1026 and info.st_mode & 0o777 == 0o600 and info.st_size == 0
existing = directory / 'workbuddy-existing.json'
refresh_lock_path(existing).touch(mode=0o600)
with refresh_lock(existing):
    assert refresh_lock_path(existing).stat().st_uid == 0
PY
for path in "$@"; do
    if [ -d "$path" ]; then
        # 目录全部是容器临时内存盘。旧 UID 能触发 shadow 的自动递归改属主。
        : > "$path/example.info"
        chown 10001:10001 "$path" "$path/example.info"
        set -- "$@" "$path/example.info"
    fi
done
before="$(stat -c '%u:%g' "$@")"
export before
: > /opt/workbuddy2api/config.json
exec /bin/sh /candidate.sh /bin/sh -ec "$check" verify "$@"
'''
_CHECK = r'''
test "$(id -u):$(id -g)" = 1026:100
python3 -I -B - <<'PY'
import sys
from pathlib import Path
sys.path.insert(0, '/')
from candidate_lock import refresh_lock
for name in ('active', 'disabled', 'new'):
    with refresh_lock(Path('/tmp/lock-test') / ('workbuddy-' + name + '.json.disabled')):
        pass
PY
test "$HOME" = /app
test "$(stat -c '%u:%g' "$@")" = "$before"
for path in /app /app/.local /app/server /app/web/out /app/data /opt/workbuddy2api/auths; do
    test -w "$path" || { echo "cannot write $path" >&2; exit 1; }
done
echo checked
'''


@unittest.skipUnless(sys.platform == 'linux' and os.getenv('GITHUB_ACTIONS') == 'true'
                     and os.getenv('GITHUB_EVENT_NAME') == 'pull_request'
                     and os.getenv('WB_TEST_DOCKER_MOUNTS') == '1',
                     '仅在 GitHub PR 的 Linux Docker 环境中测试入口降权')
class EntrypointContainerTest(unittest.TestCase):
    def test_real_uid_change_with_desktop_directories_and_placeholders(self):
        def docker(*args, timeout=45):
            result = subprocess.run(['docker', *args], capture_output=True, text=True, timeout=timeout)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn('无法 chown', result.stderr)
            return result.stdout.strip()

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        entry = Path(tmp.name) / 'candidate.sh'
        entry.write_bytes(_ENTRY.read_bytes())
        lock = entry.with_name('candidate_lock.py')
        lock.write_bytes((_ENTRY.parents[1] / 'server/services/filelock.py').read_bytes())
        lock.chmod(0o644)
        empty = entry.with_name('placeholder')
        empty.touch()
        docker('pull', '--quiet', _IMAGE, timeout=150)
        for placeholders in (False, True):
            with self.subTest(placeholders=placeholders):
                # 宿主仅提供只读的临时脚本和普通空文件，绝不挂用户目录或设备。
                mounts = ['--mount', f'type=bind,src={entry},dst=/candidate.sh,readonly',
                          '--mount', f'type=bind,src={lock},dst=/candidate_lock.py,readonly']
                for dest in _DESKTOP:
                    mount = (f'type=bind,src={empty},dst={dest},readonly' if placeholders else
                             f'type=tmpfs,dst={dest},tmpfs-size=1048576,tmpfs-mode=0755')
                    mounts.extend(['--mount', mount])
                cid = docker(
                    'create', '--pull=never', '--entrypoint=/bin/sh', '--no-healthcheck',
                    '--network=none', '--security-opt=no-new-privileges', '--cap-drop=ALL',
                    '--cap-add=CHOWN', '--cap-add=DAC_OVERRIDE', '--cap-add=SETUID',
                    '--cap-add=SETGID', '--pids-limit=64', '--memory=256m', '--stop-timeout=1',
                    '--env=PUID=1026', '--env=PGID=100', *mounts,
                    _IMAGE, '-ec', _PREPARE, 'fixture', _CHECK, *_DESKTOP,
                )
                self.assertRegex(cid, '^[a-f0-9]{64}$')
                self.addCleanup(docker, 'rm', '--force', cid)
                self.assertEqual(docker('start', '--attach', cid), 'checked')
                self.assertEqual(docker('inspect', '--format={{.State.ExitCode}}', cid), '0')
