"""Windows 批处理脚本（.cmd）的编码与换行符守卫。

为什么需要它：这类问题**在开发机上不一定看得出来**，而在用户机器上表现成
一串吓人的报错。

现场（v1.0.51 实际发出去了）：`deploy/windows-native/*.cmd` 用 UTF-8 存了中文
注释，而 cmd.exe 按**系统 ANSI 代码页**解析批处理文件——中文 Windows 上是
936/GBK。UTF-8 的多字节序列被当成 GBK 解码后，行边界被吃掉、两行粘成一行，
于是 `REM` 不再位于行首（不再是注释），碎片被当作命令执行：

    '有一…' 不是内部或外部命令，也不是可运行的程序
    'E' 不是内部或外部命令，也不是可运行的程序

更隐蔽的是：**脚本整体可能仍然“能用”**（比如 start.cmd 后面那句 powershell
照样执行），只是每次启动都喷一堆看不懂的报错，用户以为装坏了。所以「能跑通」
不足以说明没问题——必须直接检查字节。

三条机械可查的性质：

1. **纯 ASCII**（.cmd 不能靠 BOM 救：cmd.exe 会把 BOM 当命令的一部分）。
   .ps1 不受影响——PowerShell 认 BOM，本仓的 .ps1 都带 BOM，故不在此列。
2. **CRLF 换行**：cmd 对 LF-only 批处理在 if 块 / goto / 标签边界上有边缘
   解析风险（上游 #163 专门处理过），且脚本是给用户直接运行的。
3. **有 .gitattributes 规则锁住**，否则 git 检出会按平台改写换行符——
   在 Linux 上跑 CI 打包时会把 CRLF 变回 LF，用户下到的包又坏了。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_ROOT = Path(__file__).resolve().parents[2]


def _script_files(suffixes: tuple[str, ...], root: Path = _ROOT) -> list[Path]:
    """只检查项目脚本，不扫描依赖、生成目录或任意名字的本地 Python 环境。"""
    ignored = {'.git', 'node_modules', '.next', '.tools', '.runtime', 'dist'}
    found: list[Path] = []
    for folder, dirs, files in os.walk(root):
        if 'pyvenv.cfg' in files and Path(folder) != root:
            dirs.clear()
            continue
        dirs[:] = [d for d in dirs if d not in ignored]
        found.extend(Path(folder) / name for name in files if name.lower().endswith(suffixes))
    return sorted(found)


def _batch_files() -> list[Path]:
    return _script_files(('.cmd', '.bat'))


class BatchScriptEncodingTest(unittest.TestCase):
    def test_local_venv_is_not_a_project_script_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = root / 'local-env'
            (env / 'Scripts').mkdir(parents=True)
            (env / 'pyvenv.cfg').touch()
            (env / 'Scripts' / 'Activate.ps1').touch()
            (env / 'Scripts' / 'activate.bat').touch()
            (root / 'install.ps1').touch()
            (root / 'start.cmd').touch()
            self.assertEqual(_script_files(('.ps1', '.cmd', '.bat'), root),
                             [root / 'install.ps1', root / 'start.cmd'])

    def test_found_scripts(self) -> None:
        """先确认扫到了东西，否则下面几条会在空集合上「通过」。"""
        files = _batch_files()
        self.assertGreaterEqual(
            len(files), 3, f'只扫到 {len(files)} 个批处理脚本，扫描逻辑可能失效：{files}',
        )
        names = {p.name for p in files}
        self.assertIn('start-workbuddy2api.cmd', names)
        self.assertIn('stop-workbuddy2api.cmd', names)
        self.assertIn('start.cmd', names)

    def test_ascii_only(self) -> None:
        """不得含非 ASCII 字节。

        cmd.exe 用系统 ANSI 代码页解析批处理，UTF-8 中文注释会被拆成乱码、
        吃掉行边界，然后碎片被当命令执行（详见模块 docstring）。
        注释一律用英文——上游自带的三个 .cmd 也是纯 ASCII。
        """
        for p in _batch_files():
            with self.subTest(script=p.relative_to(_ROOT).as_posix()):
                data = p.read_bytes()
                try:
                    data.decode('ascii')
                except UnicodeDecodeError as exc:
                    bad = data[max(0, exc.start - 30):exc.start + 30]
                    self.fail(
                        f'{p.relative_to(_ROOT)} 含非 ASCII 字节（{exc.reason}，'
                        f'位置 {exc.start}）：{bad!r}\n'
                        '  非 ASCII 注释会让 cmd.exe 解析错乱并执行乱码碎片——'
                        '请把注释改成英文（.cmd 不能靠 BOM 解决，'
                        'cmd.exe 会把 BOM 当命令的一部分）。'
                    )

    def test_no_utf8_bom(self) -> None:
        """不得带 UTF-8 BOM：cmd.exe 会把 BOM 当成命令的第一个字符而报错。"""
        for p in _batch_files():
            with self.subTest(script=p.relative_to(_ROOT).as_posix()):
                self.assertFalse(
                    p.read_bytes().startswith(b'\xef\xbb\xbf'),
                    f'{p.relative_to(_ROOT)} 带 UTF-8 BOM，cmd.exe 会报错',
                )

    def test_crlf_line_endings(self) -> None:
        """必须 CRLF 换行（上游 #163：cmd 对 LF-only 批处理有边缘解析风险）。"""
        for p in _batch_files():
            with self.subTest(script=p.relative_to(_ROOT).as_posix()):
                data = p.read_bytes()
                crlf = data.count(b'\r\n')
                bare_lf = data.count(b'\n') - crlf
                self.assertEqual(
                    bare_lf, 0,
                    f'{p.relative_to(_ROOT)} 有 {bare_lf} 处裸 LF（应全部为 CRLF）',
                )
                self.assertGreater(crlf, 0, f'{p.relative_to(_ROOT)} 没有任何 CRLF')
                self.assertNotIn(
                    b'\r\r\n', data,
                    f'{p.relative_to(_ROOT)} 出现 CRCRLF（重复转换过）',
                )


class GitAttributesTest(unittest.TestCase):
    """.gitattributes 必须锁住 .cmd 的换行符，否则发布包里的脚本会变回 LF。"""

    def test_cmd_locked_to_crlf(self) -> None:
        ga = _ROOT / '.gitattributes'
        self.assertTrue(ga.is_file(), '缺少 .gitattributes——.cmd 的 CRLF 无人保障')
        text = ga.read_text(encoding='utf-8')
        # 形如：*.cmd text eol=crlf
        self.assertRegex(
            text, r'(?m)^\s*\*\.cmd\s+.*\beol=crlf\b',
            '.gitattributes 里没有「*.cmd ... eol=crlf」规则：'
            '在 Linux 上检出/打包时 .cmd 会变成 LF，用户下到的发布包里脚本是坏的',
        )

    def test_ps1_files_have_utf8_bom(self) -> None:
        """`.ps1` 必须带 UTF-8 BOM。

        为什么（dev/test-delete-rules.ps1 实测踩到）：没有 BOM 时 Windows PowerShell 5.1
        按**系统 ANSI 代码页**读脚本，中文变成乱码 —— 而且某个汉字的第二字节可能正好是
        `'` 或 `*`，于是引号被吃掉、代码直接解析失败（报「必须在 * 运算符后面提供一个
        值表达式」这种与真实原因毫不相干的错）。`.cmd` 不能带 BOM（cmd.exe 会把 BOM 当
        命令），`.ps1` 相反：PowerShell 认 BOM，本仓的 .ps1 一律带。
        """
        offenders = []
        for path in _script_files(('.ps1',)):
            if not path.read_bytes().startswith(bytes([0xEF, 0xBB, 0xBF])):
                offenders.append(str(path.relative_to(_ROOT)))
        self.assertEqual(
            offenders, [],
            '这些 .ps1 缺 UTF-8 BOM —— PowerShell 5.1 会按 ANSI 读，中文会乱码甚至解析失败：'
            + '、'.join(offenders),
        )

    def test_rule_is_not_vacuous(self) -> None:
        """反证：确认这条规则真的会作用于我们的脚本路径（而不是没匹配上）。"""
        r = subprocess.run(
            ['git', 'check-attr', 'eol', '--', 'deploy/windows-native/start-workbuddy2api.cmd'],
            cwd=str(_ROOT), capture_output=True, text=True, timeout=60, check=False,
        )
        if r.returncode != 0:
            self.skipTest('本环境没有 git，跳过（CI 上会跑）')
        self.assertIn('eol: crlf', r.stdout, f'git 没把该文件判成 crlf：{r.stdout!r}')



class WindowsUpdaterIntegrityTest(unittest.TestCase):
    """Windows 一键更新脚本（`update.ps1`）的完整性守卫。

    2026-10-13 起这里不再有「离线私钥验签」（原因见 docs/release-signing.md），
    改为核对发布包 sha256。这条门禁的特点是**失效时不报错**：一句 `-not` 写反、
    或校验结果没被用来中止流程，就变成「装什么都放行」，而界面看起来一切正常。
    所以按文本机械地钉住四件事。
    """

    UPDATER = _ROOT / 'windows' / 'update.ps1'

    def _src(self) -> str:
        return self.UPDATER.read_text(encoding='utf-8-sig')

    def test_script_exists(self) -> None:
        self.assertTrue(self.UPDATER.is_file(), f'找不到 {self.UPDATER}')

    def test_hashes_with_sha256(self) -> None:
        src = self._src()
        self.assertIn('Test-PackageDigest', src, '没有摘要校验函数')
        self.assertIn('Get-FileHash', src, '没有真的算哈希')
        self.assertIn('-Algorithm SHA256', src, '算的不是 sha256 —— 发布页给的是 sha256')

    def test_digest_mismatch_is_fatal(self) -> None:
        """摘要不符必须中止：函数返回 $false，且调用点据此 exit。"""
        src = self._src()
        body = src.split('function Test-PackageDigest', 1)[1].split('\n# ──', 1)[0]
        self.assertIn('return $false', body, '摘要不符的分支没有报失败')
        self.assertIn('已拒绝安装', body, '摘要不符时没有给出明确拒绝语')
        call = [l.strip() for l in src.splitlines() if 'Test-PackageDigest -archivePath' in l]
        self.assertTrue(call, '没有任何地方调用摘要校验')
        self.assertTrue(any(l.startswith('if (-not (Test-PackageDigest') for l in call),
                            f'调用点没有按「失败即中止」写：{call}')
        after = src.split('Test-PackageDigest -archivePath', 1)[1]
        self.assertIn('exit 1', after.split('# ──', 1)[0],
                      '校验失败后没有中止更新流程')

    def test_signature_machinery_is_gone(self) -> None:
        """旧的公钥验签要不留残渣：留着会让人以为还有这道门禁。"""
        src = self._src()
        for token in ('Test-PackageSignature', 'ssh-ed25519', 'allowed_signers',
                      'tar.gz.sig'):
            self.assertNotIn(token, src, f'{token} 仍在脚本里 —— 旧的签名门禁没清干净')

    def test_no_unverified_source_update(self) -> None:
        """不许在更新流程里 `git reset/fetch`：那是**第二条代码来源**。

        会把 origin 指向的任意代码（fork、镜像）铺进用户目录，并丢弃本地改动。
        """
        src = self._src()
        offending = [l.strip() for l in src.splitlines()
                     if re.search(r'\bgit\s+(reset|fetch|pull|checkout)\b', l)
                     and not l.strip().startswith('#')]
        self.assertEqual(offending, [], f'更新流程里出现了 git 代码来源：{offending}')

    def test_confirm_before_destructive_phase(self) -> None:
        """停服务 / 清 web/out / 覆盖文件之前必须有一次确认。"""
        src = self._src()
        self.assertRegex(src, r'Read-Host\s+"[^"]*确认', '更新前没有确认提示')
        # 且确认必须在「停服务」之前
        self.assertLess(src.index('Read-Host'), src.index('stop.ps1'),
                        '确认排在了停服务之后 —— 用户点「不要」时服务已经被停了')

    def test_dependencies_use_staged_requirements_and_project_python(self) -> None:
        src = self._src()
        install = src.index(r"$reqFile = Join-Path $stage 'server\requirements.txt'")
        replace = src.index('    Replace-Dir (Join-Path $stage')
        self.assertLess(src.index('$pyExe = Get-WbPython -Root $root'), install)
        self.assertLess(src.index('if ($extractExit -ne 0)'), install)
        sync = src[install:replace]
        self.assertIn('& $uvExe pip install -r $reqFile --python $pyExe', sync)
        self.assertIn('& $pyExe -m pip install -r $reqFile', sync)
        self.assertIn('$installExit = $LASTEXITCODE', sync)
        self.assertRegex(sync, r'if \(\$installExit -ne 0\) \{\s*Fail-Update')
        self.assertNotIn('pip install', src[replace:])

    def test_dependency_failure_keeps_installed_files_and_version(self) -> None:
        shell = shutil.which('powershell.exe') or shutil.which('pwsh')
        if not shell:
            self.skipTest('需要 PowerShell 执行临时目录中的更新脚本片段')
        # 只执行解压后的部分。所有路径均在临时目录，两个安装命令都用本地脚本代替。
        src = self._src()
        body = src[src.index('function Restore-Scripts'):src.index('$startNow = Read-Host')]
        body = body.replace(r'.tools\uv\uv.exe', r'.tools\uv\uv.ps1')
        setup = r"""
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$stage = Join-Path $root 'stage'
$tempTar = Join-Path $root 'update_temp.tar.gz'
$backupDir = Join-Path $root 'backup'
$scriptsToProtect = @()
$extractExit = 0
$pyExe = Join-Path $root 'python.ps1'
$latestVer = 'v2'
"""
        for tool, code in [('uv', 17), ('pip', 19), ('uv', 0), ('pip', 0),
                           ('missing', 0), ('empty', 0)]:
            with self.subTest(tool=tool, code=code), tempfile.TemporaryDirectory(prefix='wb test ') as tmp:
                root = Path(tmp)
                (root / 'backup').mkdir()
                (root / 'update_temp.tar.gz').touch()
                (root / '.version').write_text('v1')
                for name in ('server/main.py', 'web/out/index.html', 'server/requirements.txt'):
                    for base, value in [(root, 'old'), (root / 'stage', 'new')]:
                        file = base / name
                        file.parent.mkdir(parents=True, exist_ok=True)
                        if value == 'new' and name.endswith('requirements.txt'):
                            if tool == 'missing':
                                continue
                            if tool == 'empty':
                                value = ''
                        file.write_text(value)
                python = root / 'python.ps1'
                stub = root / '.tools/uv/uv.ps1' if tool == 'uv' else python
                stub.parent.mkdir(parents=True, exist_ok=True)
                stub.write_text(f'Set-Content args.txt -Value $args -Encoding UTF8\nexit {code}\n')
                script = root / 'check.ps1'
                script.write_text(setup + body, encoding='utf-8-sig')
                run = subprocess.run([shell, '-NoProfile', '-NonInteractive', '-File', str(script)],
                                     cwd=root, capture_output=True, timeout=30, check=False)
                valid = tool in ('uv', 'pip')
                success = valid and code == 0
                self.assertEqual(run.returncode, 0 if success else 1, (run.stdout, run.stderr))
                self.assertEqual(b'[SUCCESS]' in run.stdout, success)
                self.assertEqual((root / '.version').read_text(), 'v2' if success else 'v1')
                for name in ('server/main.py', 'web/out/index.html', 'server/requirements.txt'):
                    self.assertEqual((root / name).read_text(), 'new' if success else 'old')
                self.assertFalse((root / 'stage').exists())
                self.assertFalse((root / 'update_temp.tar.gz').exists())
                args = root / 'args.txt'
                if valid:
                    req = str(root / 'stage/server/requirements.txt')
                    expected = ['pip', 'install', '-r', req]
                    expected = expected + ['--python', str(python)] if tool == 'uv' else ['-m'] + expected
                    self.assertEqual(args.read_text(encoding='utf-8-sig').splitlines(), expected)
                else:
                    self.assertFalse(args.exists())


class WindowsScriptLayoutTest(unittest.TestCase):
    """脚本住在 `windows/`：项目根 = 脚本目录的**上一级**。

    这条布局不是审美问题，而是脚本能跑的前提：

      · `start.ps1` / `service-tools.ps1` / `update.ps1` 按「项目根」找 `server/`、
        `web/out`、`.env`、`upstream/`、`.venv/`；
      · `stop.ps1` 调同目录的 `service-tools.ps1`，`start.ps1` 调同目录的 `update.ps1`；
      · `update.ps1` 更新前把这一套脚本备份到 `.tools/scripts_backup`，更新后按名字
        **还原回脚本目录** —— 基准用错的话，更新完脚本会散落到仓库根，下次就找不到了。

    写错的形态都是「脚本语法没错、也能跑，只是在错的地方找文件」：启动时报
    「未找到 .venv」、更新后根目录多出一套脚本。所以这里按文本机械地钉住三条。
    """

    PS1 = ('start.ps1', 'stop.ps1', 'service-tools.ps1', 'update.ps1')
    ENTRY_CMD = (('start.cmd', 'start.ps1'), ('stop.cmd', 'stop.ps1'), ('update.cmd', 'update.ps1'))

    def _scripts(self) -> dict:
        out = {}
        names = list(self.PS1) + [c for c, _ in self.ENTRY_CMD]
        for name in names:
            p = _ROOT / 'windows' / name
            self.assertTrue(p.is_file(), f'windows/{name} 不见了（被挪回根目录了？）')
            out[name] = p.read_text(encoding='utf-8-sig')
        return out

    def test_root_is_the_parent_directory(self) -> None:
        """项目根必须由**脚本目录的上一级**算出，而不是脚本自己所在目录。"""
        for name, src in self._scripts().items():
            if not name.endswith('.ps1'):
                continue
            with self.subTest(script=name):
                self.assertIn('$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path', src)
                self.assertIn('$root = Split-Path -Parent $scriptDir', src,
                              f'{name} 没把项目根当成上一级 —— 它会在脚本目录里找 server/')

    def test_sibling_scripts_use_script_dir(self) -> None:
        """找兄弟脚本（同一目录里的那几个）必须走 `$scriptDir`，不许走 `$root`。"""
        siblings = list(self.PS1) + [c for c, _ in self.ENTRY_CMD]
        for name, src in self._scripts().items():
            if not name.endswith('.ps1'):
                continue
            for line in src.splitlines():
                if line.strip().startswith('#'):
                    continue
                with self.subTest(script=name, line=line.strip()[:60]):
                    self.assertNotIn('Join-Path $root $s', line,
                                     f'{name} 的批量备份/还原又用回 $root 了：{line.strip()[:80]}')
                    for sib in siblings:
                        for quoted in (f"Join-Path $root '{sib}'", f'Join-Path $root "{sib}"'):
                            self.assertNotIn(quoted, line,
                                             f'{name} 用 $root 找兄弟脚本了：{line.strip()[:80]}')

    def test_entry_cmd_stays_sibling(self) -> None:
        """三个双击入口要按 `%~dp0`（自己所在目录）调同目录的 .ps1 —— 它们总是一起挪动。"""
        scripts = self._scripts()
        for cmd, ps1 in self.ENTRY_CMD:
            with self.subTest(script=cmd):
                self.assertIn(f'%~dp0{ps1}', scripts[cmd],
                              f'{cmd} 没有按 %~dp0 调同目录的 {ps1}')


class WindowsPythonIsolationTest(unittest.TestCase):
    """issue #268：预置运行时不能被用户级 site-packages 覆盖。"""

    def test_python_env_disables_user_site(self) -> None:
        src = (_ROOT / 'windows' / 'python-env.ps1').read_text(encoding='utf-8-sig')
        self.assertIn("$env:PYTHONNOUSERSITE = '1'", src,
                      'python-env.ps1 没有禁用用户级 site-packages；'
                      '用户目录里的旧 typing_extensions 会盖住内置运行时')

    def test_runtime_scripts_source_the_common_env(self) -> None:
        """启动/准备/更新/服务脚本都必须 dot-source 这个公共设置。"""
        build = (_ROOT / 'windows/launcher/build.ps1').read_text(encoding='utf-8-sig')
        manifest = build.split('$winScripts = @(', 1)[1].split(')', 1)[0]
        self.assertIn("'python-env.ps1'", manifest)
        for name in ('prepare.ps1', 'start.ps1', 'update.ps1', 'service-tools.ps1'):
            with self.subTest(script=name):
                self.assertIn(f"'{name}'", manifest)
                src = (_ROOT / 'windows' / name).read_text(encoding='utf-8-sig')
                self.assertIn('python-env.ps1', src,
                              f'{name} 没加载 python-env.ps1，无法继承 PYTHONNOUSERSITE')

    def test_installer_checks_task_imports_in_the_staged_payload(self) -> None:
        shell = shutil.which('powershell.exe') or shutil.which('pwsh')
        if not shell:
            self.skipTest('需要 PowerShell 执行安装包自检')
        # 只执行压缩前的自检，借用当前测试解释器，既不下载依赖也不创建安装器。
        build = (_ROOT / 'windows/launcher/build.ps1').read_text(encoding='utf-8-sig')
        body = build[build.index('# 在最终暂存目录检查定时任务'):build.index('# ── 5. 压缩 payload')]
        body = body.replace(r"Join-Path $stageDir '.runtime\python\python.exe'", '$env:WB_TEST_PYTHON')
        with tempfile.TemporaryDirectory(prefix='wb payload ') as tmp:
            root = Path(tmp)
            scripts = root / 'upstream/scripts'
            scripts.mkdir(parents=True)
            (scripts / 'task_common.py').touch()
            for name in ('school_open_day_2026.py', 'task_runner.py'):
                (scripts / name).write_text(
                    'import os, sys\n'
                    'assert sys.flags.isolated and sys.dont_write_bytecode\n'
                    'assert __name__ != "__main__"\n'
                    'sys.path.insert(0, os.path.dirname(__file__))\n'
                    'import task_common\n')
            check = root / 'check.ps1'
            check.write_text("$ErrorActionPreference = 'Stop'\n$stageDir = $PSScriptRoot\n"
                             "$runtimeOk = $true\n$SkipUpstream = $false\n" + body, encoding='utf-8-sig')

            def validate() -> subprocess.CompletedProcess:
                return subprocess.run(
                    [shell, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                     '-File', str(check)], cwd=root, timeout=20, capture_output=True,
                    env={**os.environ, 'WB_TEST_PYTHON': sys.executable})

            result = validate()
            self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
            (scripts / 'task_common.py').write_text('import missing_wb_task_dependency\n')
            self.assertNotEqual(validate().returncode, 0)
            (scripts / 'task_common.py').unlink()
            self.assertNotEqual(validate().returncode, 0)

    def test_gateway_inherits_project_python_before_manager_start(self) -> None:
        """#633 前台和桌面启动都在网关启动时取环境，不能等到启动管理端再设置。"""
        shell = shutil.which('powershell.exe') or shutil.which('pwsh')
        if not shell:
            self.skipTest('需要 PowerShell 执行临时启动脚本')
        with tempfile.TemporaryDirectory(prefix='wb 启动 ') as tmp:
            root = Path(tmp)
            (root / 'windows').mkdir()
            (root / 'upstream').mkdir()
            for name in ('start.ps1', 'service-tools.ps1', 'python-env.ps1'):
                shutil.copyfile(_ROOT / 'windows' / name, root / 'windows' / name)
            (root / 'windows/prepare.ps1').touch()
            (root / 'upstream/start-workbuddy2api.cmd').touch()
            runtime = root / '.runtime/python/python.exe'
            venv = root / '.venv/Scripts/python.exe'
            override = root / 'custom python.exe'
            for file in (runtime, venv, override):
                file.parent.mkdir(parents=True, exist_ok=True)
                file.touch()
            # 接管网关命令后立即退出，不访问服务、端口或浏览器。
            check = root / 'check.ps1'
            check.write_text(r"""
param($entry)
$ErrorActionPreference = 'Stop'
$initialPath = $env:PATH
function Get-NetTCPConnection { return @() }
function Start-Process { throw 'unexpected process' }
function cmd.exe {
    if ($args[-1] -notlike '*start-workbuddy2api.cmd') { throw 'unexpected command' }
    if ($env:PATH -cne $initialPath) { throw 'PATH changed' }
    [IO.File]::WriteAllLines((Join-Path $root 'seen.txt'), [string[]]@(
        $env:WB2A_PYTHON, $env:PYTHONNOUSERSITE, $env:PYTHONUTF8, $env:PYTHONIOENCODING))
    exit 0
}
& (Join-Path $PSScriptRoot "windows\$entry") start
""", encoding='utf-8-sig')

            def launch(entry: str, configured: str, expected: Path | None) -> None:
                seen = root / 'seen.txt'
                seen.unlink(missing_ok=True)
                result = subprocess.run(
                    [shell, '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass',
                     '-File', str(check), entry], cwd=root, timeout=20, capture_output=True,
                    env={**os.environ, 'WB2A_PYTHON': configured, 'PYTHONUTF8': '0',
                         'PYTHONNOUSERSITE': '0', 'PYTHONIOENCODING': 'ascii'})
                if expected is None:
                    self.assertFalse(seen.exists())
                    self.assertNotEqual(result.returncode, 0)
                    return
                self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
                self.assertEqual(seen.read_text(encoding='utf-8-sig').splitlines(),
                                 [str(expected), '1', '1', 'utf-8'])

            launch('start.ps1', '', runtime)
            launch('service-tools.ps1', 'python3', runtime)
            if os.name == 'nt':
                launch('service-tools.ps1', f' {override} ', override)
            runtime.unlink()
            launch('service-tools.ps1', str(runtime), venv)
            venv.unlink()
            launch('service-tools.ps1', '', None)


class WindowsHostSettingsTest(unittest.TestCase):
    """issue #368：启动器里保存的监听地址不能被 prepare 每次启动重置。

    现场：Windows 安装版把 IP 改成 0.0.0.0 保存，重启/开机自启后又变回 127.0.0.1，
    局域网访问时好时坏。根因是 prepare.ps1 无条件把 0.0.0.0 改写成回环地址。
    模板默认已经是 127.0.0.1，不需要这条「迁移」；它只会覆盖用户设置。
    """

    def test_prepare_does_not_reset_user_host(self) -> None:
        src = (_ROOT / 'windows' / 'prepare.ps1').read_text(encoding='utf-8-sig')
        self.assertNotIn("WB_MANAGER_HOST=127.0.0.1", src,
                         'prepare.ps1 仍在改写 WB_MANAGER_HOST，用户保存的 0.0.0.0 会被重置')

    def test_service_tools_uses_env_host(self) -> None:
        """监听地址必须来自 .env，才能在保存后真正生效。"""
        src = (_ROOT / 'windows' / 'service-tools.ps1').read_text(encoding='utf-8-sig')
        self.assertIn("WB_MANAGER_HOST", src)
        self.assertIn("'--host', $bindHost", src)


class WindowsLauncherCredentialLookupTest(unittest.TestCase):
    def test_initial_credential_lookup_has_explicit_worker_scheduler(self) -> None:
        """#569: health completion runs on the UI scheduler, but lookup must not."""
        src = (_ROOT / 'windows' / 'launcher' / 'src' / 'MainForm.cs').read_text(encoding='utf-8-sig')
        method = src.split('private void MaybeShowInitialCredentials()', 1)[1].split(
            'private void OnShowInitialCredentials', 1)[0]
        self.assertIn('TaskScheduler.Default', method)
        self.assertIn('TaskScheduler.FromCurrentSynchronizationContext()', method)
        self.assertIn('_credentialLookupRunning', method)
        self.assertNotIn('users.json', method, 'first-run record may be written after the user file')

class WindowsAutostartProjectTest(unittest.TestCase):
    """issue #388：开机自启不能只驻留托盘，还要能按偏好自动启动项目。"""

    def _src(self, name: str) -> str:
        path = _ROOT / 'windows' / 'launcher' / 'src' / name
        self.assertTrue(path.is_file(), f'缺少 {path}')
        return path.read_text(encoding='utf-8-sig')

    def test_preference_is_persisted_and_gated(self) -> None:
        src = self._src('MainForm.cs')
        self.assertIn('autostart_project', src)
        self.assertIn('_chkAutostartProject.Enabled = _chkAutostart.Checked', src,
                      '「同时启动项目」必须在未勾开机自启时禁用')

    def test_boot_starts_project_quietly(self) -> None:
        src = self._src('MainForm.cs')
        self.assertIn('StartProject(true)', src,
                      '开机自启没有调用静默启动')
        self.assertIn('_openBrowserOnHealthy = !quiet', src,
                      '静默启动不该自动打开浏览器')
        self.assertIn('if (quiet) { AppendLog', src,
                      '静默启动出错时不该弹模态框')

class WindowsAutostartTest(unittest.TestCase):
    """issue #269：Windows 启动器开机自启（HKCU Run + 静默到托盘 + 卸载清理）。"""

    def _src(self, name: str) -> str:
        path = _ROOT / 'windows' / 'launcher' / 'src' / name
        self.assertTrue(path.is_file(), f'缺少 {path}')
        return path.read_text(encoding='utf-8-sig')

    def test_uses_current_user_run_key(self) -> None:
        """当前用户 Run 键即可，不需要管理员权限；不能写 HKLM。"""
        src = self._src('Autostart.cs')
        self.assertIn(r'Software\Microsoft\Windows\CurrentVersion\Run', src)
        self.assertIn('Registry.CurrentUser', src)
        self.assertNotIn('Registry.LocalMachine', src)

    def test_silent_argument_is_tray(self) -> None:
        self.assertIn('--tray', self._src('Autostart.cs'))
        self.assertIn('Autostart.SilentArgument', self._src('Program.cs'))

    def test_hidden_start_does_not_show_then_hide(self) -> None:
        """静默启动必须拦住 SetVisibleCore，不能先 Show 再 Hide（会闪窗口）。"""
        src = self._src('MainForm.cs')
        self.assertIn('protected override void SetVisibleCore(bool value)', src)
        self.assertIn('base.SetVisibleCore(false)', src)
        self.assertIn('CreateHandle()', src)

    def test_tray_failure_falls_back_to_window(self) -> None:
        src = self._src('MainForm.cs')
        self.assertIn('_startHidden = false;', src,
                      '托盘初始化失败时必须回退为显示窗口（否则既无窗口也无托盘）')

    def test_uninstall_removes_autostart(self) -> None:
        src = self._src('UninstallForm.cs')
        self.assertIn('Autostart.DisableIfOwned(_installDir)', src,
                      '卸载要清理开机自启，否则卸载后仍会自启')


class WindowsLauncherUpdateTest(unittest.TestCase):
    """issue #288：启动器检查最新 Release、下载并校验安装包。

    不做端到端下载（需要网络与 42MB 安装包），但把安全不变量钉在源码里：
      · 只查本仓库的 `releases/latest`；
      · 只接受 HTTPS 资产；
      · 必须先校验 `.sha256` 再启动安装程序；
      · 启动前必须让用户确认，且不能静默覆盖。
    """

    def _src(self) -> str:
        path = _ROOT / 'windows' / 'launcher' / 'src' / 'MainForm.cs'
        self.assertTrue(path.is_file(), f'缺少 {path}')
        return path.read_text(encoding='utf-8-sig')

    def test_checks_this_repo_latest_release(self) -> None:
        src = self._src()
        self.assertIn('api.github.com/repos/ithtelab/workbuddy-manager/releases/latest', src)
        self.assertIn('WorkBuddyManagerSetup.exe', src)

    def test_requires_https_and_sha256_before_running(self) -> None:
        src = self._src()
        self.assertIn('Uri.UriSchemeHttps', src)
        self.assertIn('VerifySha256', src)
        self.assertIn('.sha256', src)
        # 校验失败必须中止，且提示里要说明「未运行安装程序」
        self.assertIn('未运行安装程序', src)

    def test_user_confirms_before_download(self) -> None:
        src = self._src()
        self.assertIn('MessageBoxButtons.YesNo', src)
        self.assertIn('是否下载并安装', src)

    def test_honors_update_proxy(self) -> None:
        """国内网络访问 GitHub 时复用服务器的 WB_UPDATE_PROXY 约定。"""
        self.assertIn('WB_UPDATE_PROXY', self._src())

    def test_update_entry_points_exist(self) -> None:
        src = self._src()
        self.assertIn('OnCheckUpdate', src)
        self.assertIn('检查更新', src)


class WindowsConsoleEncodingTest(unittest.TestCase):
    """issue #306：UTF-8 控制台（Beta「Unicode UTF-8 全球语言支持」）下不能按 GBK 解码。"""

    def _src(self) -> str:
        path = _ROOT / 'windows' / 'launcher' / 'src' / 'ServiceGate.cs'
        self.assertTrue(path.is_file(), f'缺少 {path}')
        return path.read_text(encoding='utf-8-sig')

    def test_uses_console_output_encoding(self) -> None:
        src = self._src()
        self.assertIn('ConsoleOutputEncoding()', src,
                      '脚本输出必须按当前控制台编码解码，不能写死 OEM 代码页')
        self.assertIn('Console.OutputEncoding', src)

    def test_falls_back_to_oem_when_console_missing(self) -> None:
        src = self._src()
        self.assertIn('OEMCodePage', src,
                      '取不到控制台编码时应退回 OEM 代码页（无控制台启动的旧行为）')


if __name__ == '__main__':
    unittest.main()
