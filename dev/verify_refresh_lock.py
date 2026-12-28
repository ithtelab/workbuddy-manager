"""用实打包的 Go 上游与 Python 面板互相争抢同一把续期锁，不读取真实凭据。"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server.services.filelock import RefreshLockBusy, refresh_lock, refresh_lock_path  # noqa: E402


GO_HELPER = """
package main

import (
    "bufio"
    "errors"
    "fmt"
    "os"
    "workbuddy2api/internal/auth"
)

func main() {
    release, err := auth.TryRefreshLock(os.Args[1])
    if errors.Is(err, auth.ErrRefreshLockBusy) {
        fmt.Println("busy")
        return
    }
    if err != nil {
        fmt.Fprintf(os.Stderr, "lock error: %v", err)
        os.Exit(1)
    }
    defer release()
    fmt.Println("locked")
    bufio.NewReader(os.Stdin).ReadByte()
}
"""


def check(helper: Path, directory: Path) -> None:
    path = directory / 'workbuddy-sample.json'
    other = directory / 'workbuddy-other.json'
    alias = directory / 'WorkBuddy-Sample.JSON.disabled'
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)

    def probe(target: Path, expected: bytes) -> None:
        reply = subprocess.run([str(helper), str(target)], input=b'\n', stdout=subprocess.PIPE,
                               timeout=5, check=True, creationflags=flags)
        if reply.stdout.strip() != expected:
            raise RuntimeError(f'Go 续期锁争用结果异常 {reply.stdout!r}')

    with refresh_lock(path):
        probe(alias, b'busy')
        probe(other, b'locked')
    probe(path, b'locked')

    for crash in (False, True):
        with subprocess.Popen([str(helper), str(path)], stdout=subprocess.PIPE,
                              stdin=subprocess.PIPE, creationflags=flags) as child:
            try:
                if child.stdout.readline().strip() != b'locked':
                    raise RuntimeError('Go 未能取得锁')
                try:
                    with refresh_lock(alias):
                        raise RuntimeError('Python 未识别已被 Go 锁定的同一文件')
                except RefreshLockBusy:
                    pass
                with refresh_lock(other):
                    pass
            finally:
                if crash:
                    child.terminate()
                child.communicate(input=None if crash else b'\n', timeout=5)
        with refresh_lock(alias):
            pass
    if refresh_lock_path(path).stat().st_size or len(list(directory.glob('*.lock'))) != 2:
        raise RuntimeError('续期锁文件应为空且同一账号只能有一把锁')


def check_container_ownership(module: Path, tmp: Path) -> None:
    """在断网临时容器内验证 root 与普通用户交替写入，不在宿主机切换身份。"""
    image = ('ghcr.io/ithtelab/workbuddy-manager:2.13.2@'
             'sha256:4e550eea33e4e63507e9e2825628fd730ebc92dc155626e80c6f670888f8a27f')
    tests = ('TestRefreshLockOwnerAsRoot', 'TestAuthReplacementOwnerAsRoot')
    binary = tmp / 'auth.test'
    subprocess.run(['go', 'test', '-c', '-mod=readonly', '-o', str(binary), './internal/auth'],
                   cwd=module, check=True, timeout=120, env=dict(os.environ, CGO_ENABLED='0',
                   GOOS='linux', GOARCH='amd64', GOPROXY='off', GOWORK='off', GOTOOLCHAIN='local'))
    run = subprocess.run([
        'docker', 'run', '--rm', '--user=0:0', '--read-only', '--network=none', '--no-healthcheck',
        '--security-opt=no-new-privileges', '--cap-drop=ALL', '--cap-add=CHOWN', '--cap-add=DAC_OVERRIDE',
        '--cap-add=FOWNER', '--pids-limit=64', '--memory=256m', '--tmpfs=/tmp:rw,nosuid,nodev,size=32m',
        '--mount', f'type=bind,src={binary},dst=/auth.test,readonly', '--entrypoint=/auth.test',
        image, '-test.v', '-test.count=1', '-test.timeout=30s', '-test.run=^(' + '|'.join(tests) + ')$',
    ], timeout=180, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    print(run.stdout, flush=True)
    run.check_returncode()
    for name in tests:
        if f'--- PASS: {name} (' not in run.stdout:
            raise RuntimeError(f'未完成锁文件属主回归验证 {name}')


def verify(source: Path) -> None:
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        # 将测试程序置于同一 Go 模块的临时副本，保证被验证的源码包不被改写。
        module = tmp / 'module'
        shutil.copytree(source / 'internal', module / 'internal')
        for name in ('go.mod', 'go.sum'):
            shutil.copyfile(source / name, module / name)
        (module / 'main.go').write_text(GO_HELPER, encoding='utf-8')
        helper = tmp / ('test-lock.exe' if os.name == 'nt' else 'test-lock')
        subprocess.run(['go', 'build', '-mod=readonly', '-o', str(helper), '.'], cwd=module,
                       env=dict(os.environ, GOPROXY='off', GOWORK='off', GOTOOLCHAIN='local'),
                       check=True, timeout=90)
        check(helper, tmp)
        if os.environ.get('WB_TEST_REFRESH_OWNER') == '1':
            check_container_ownership(module, tmp)
    print('面板与上游的双向续期互斥、别名、独立账号及进程退出释放已验证')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source', type=Path)
    verify(parser.parse_args().source)
