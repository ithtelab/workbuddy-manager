"""从固定版本的面板发布包重放上游补丁，验证实际打包的源码。

python dev/verify_paired_upstream.py /path/to/workbuddy-manager-v2.13.2.tar.gz
发版前追加 --release-asset /path/to/workbuddy2api-src.tar.gz，核对实际上传包。
需要 Python 3.12+、Git 和 Go。Go 依赖已缓存时可以设 GOPROXY=off 离线运行。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile

if __package__:
    from .apply_upstream_patches import MANIFEST_NAME, apply_patches
    from .pack_upstream_src import TOP, tree_id
else:
    from apply_upstream_patches import MANIFEST_NAME, apply_patches
    from pack_upstream_src import TOP, tree_id

DEV = Path(__file__).resolve().parent
PATCHES = DEV / 'upstream-patches'
# upstream-src 会随发版覆盖。保留固定的重放起点，升级基线时同时更新 CI 的下载地址。
BASE = 'workbuddy-manager-v2.13.2/upstream'
SHA256 = '9930177bea1ff141e6a6c08219df2cbf4599b1400e4d5b6c03e93f784d4a6cce'
UPSTREAM_ID = '80170c97785fd336093ce7224fc686a1670dc5d4d78788ceece04adbc4604e98'


def _extract(data: bytes, dest: Path, prefix: str, expected_id: str) -> Path:
    """仅取源码子树。两次解包都使用全新的临时目录，不接受链接或特殊文件。"""
    dest.mkdir()
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
        files = []
        for member in archive:
            if not member.name.startswith(prefix + '/') or member.isdir():
                continue
            name = member.name
            if (not member.isfile() or '\\' in name or ':' in name
                    or any(part in ('', '.', '..') for part in name.split('/'))):
                raise ValueError(f'不安全的归档成员 {name!r}')
            files.append(member)
        archive.extractall(dest, members=files, filter='data')
    source = dest / prefix
    if ((source / '.upstream-id').read_text(encoding='utf-8').strip() != expected_id
            or tree_id(source) != expected_id):
        raise ValueError('上游标识或源码内容不符')
    return source


def _baseline(path: Path, dest: Path) -> Path:
    # 校验和解包使用同一份字节，校验成功前也不读取 tar 目录。
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != SHA256:
        raise ValueError(f'基线 SHA256 不符，请使用发布包 {BASE.split("/")[0]}.tar.gz')
    return _extract(data, dest, BASE, UPSTREAM_ID)


def _manifest(source: Path) -> dict[str, str]:
    manifest = json.loads((source / MANIFEST_NAME).read_text(encoding='utf-8'))
    if not isinstance(manifest, dict) or not manifest:
        raise ValueError('上游补丁清单无效')
    return manifest


def _replay(source: Path, tmp: Path) -> Path:
    old = _manifest(source)
    want = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(PATCHES.glob('*.patch'))}
    changed = [name for name, digest in old.items() if want.get(name) != digest]
    if changed:
        raise ValueError(f'基线补丁已改写或删除，请另加增量补丁 {changed}')

    # 走发版时的真实打包流程，再与从同一基线独立重放的结果比对。
    subprocess.run([sys.executable, '-B', str(DEV / 'pack_fixed_upstream_src.py'),
                    str(source), '-o', str(tmp), '--stamp', 'PR verification'], check=True)
    result = apply_patches(source, PATCHES)
    expected = [('already applied: ' if name in old else 'applied: ') + name for name in want]
    if result != expected:
        raise ValueError(f'增量补丁没有按预期应用 {sorted(set(expected) - set(result))}')
    packed = _extract((tmp / 'workbuddy2api-src.tar.gz').read_bytes(),
                      tmp / 'packed', TOP, tree_id(source))
    if _manifest(packed) != want:
        raise ValueError('打包后的补丁清单或摘要与仓库不符')
    if apply_patches(packed, PATCHES) != [f'already applied: {name}' for name in want]:
        raise ValueError('打包后的源码仍需应用补丁')
    print(f'共 {len(want)} 条补丁，新增 {len(want) - len(old)} 条，重放与打包结果一致', flush=True)
    return packed


def _unformatted(source: Path) -> set[str]:
    return set(subprocess.check_output(['gofmt', '-l', '.'], cwd=source, text=True).splitlines())


def _release_source(asset: Path, replay: Path, tmp: Path) -> Path:
    """核对审核过的附件字节，再查验其中的源码与从历史基线重放的结果相同。"""
    pin = json.loads((DEV / 'upstream-source.json').read_text(encoding='utf-8'))
    data = asset.read_bytes()
    if not isinstance(pin, dict) or hashlib.sha256(data).hexdigest() != pin.get('sha256'):
        raise ValueError('待发布的上游附件摘要不匹配')
    if tree_id(replay) != pin.get('upstream_id'):
        raise ValueError('补丁重放后的源码标识与待发布版本不符')
    return _extract(data, tmp / 'release', TOP, pin['upstream_id'])


def verify(path: Path, asset: Path | None = None) -> None:
    with tempfile.TemporaryDirectory() as directory:
        tmp = Path(directory)
        source = _baseline(path, tmp / 'base')
        old_format = _unformatted(source)
        packed = _replay(source, tmp)
        if asset is not None:
            packed = _release_source(asset, packed, tmp)
        # 只拦截新增的格式问题，避免要求补丁顺带重排历史代码。
        dirty = _unformatted(packed) - old_format
        if dirty:
            raise ValueError(f'请先运行 gofmt {sorted(dirty)}')

        env = dict(os.environ, GOWORK='off', GOFLAGS='-mod=readonly', GOTOOLCHAIN='local')
        subprocess.run(['go', 'mod', 'download'], cwd=packed, env=env, check=True)
        if tree_id(packed) != (packed / '.upstream-id').read_text(encoding='utf-8').strip():
            raise ValueError('下载依赖改写了源码，请先将依赖清单补全到补丁')
        env['GOPROXY'] = 'off'
        for args in (['mod', 'verify'], ['build', './...'],
                     ['test', '-count=1', '-timeout=180s', './...'], ['vet', './...']):
            print('go', *args, flush=True)
            subprocess.run(['go', *args], cwd=packed, env=env, check=True)
        subprocess.run([sys.executable, '-I', '-B', str(DEV / 'verify_credit_contract.py'), str(packed)],
                       env=env, check=True, timeout=120)
        subprocess.run([sys.executable, '-I', '-B', str(DEV / 'verify_refresh_lock.py'), str(packed)],
                       env=env, check=True, timeout=120)
        if env.get('WB_TEST_REFRESH_INTEROP') == '1':
            subprocess.run([sys.executable, '-I', '-B', str(DEV / 'verify_refresh_interop.py'), str(packed)],
                           env=env, check=True, timeout=360)
        scripts = packed / 'scripts'
        if not any(scripts.glob('test_*.py')):
            raise ValueError('找不到上游脚本测试')
        subprocess.run([sys.executable, '-I', '-B', '-m', 'unittest', 'discover', '-s', '.',
                        '-p', 'test_*.py', '-b', '-v'], cwd=scripts, env=env, check=True)
        if sys.platform == 'linux':
            # 封装脚本测试使用临时目录、假 Go 命令和本机回环地址。
            env.update(WRAPPER_SRC_DIR=str(packed), TMPDIR=str(tmp), DISPLAY='')
            subprocess.run(['bash', 'test_wrapper_freshness.sh'], cwd=scripts, env=env, check=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive', type=Path)
    parser.add_argument('--release-asset', type=Path)
    args = parser.parse_args()
    try:
        verify(args.archive, args.release_asset)
    except (OSError, ValueError, RuntimeError, tarfile.TarError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f'{exc}\n')
