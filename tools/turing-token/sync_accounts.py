#!/usr/bin/env python3
"""Refresh per-account X-Device-Token values in WorkBuddy auth files.

Each account gets a stable profile binding (by account uid / filename stem)
through turing_token.py. This script only updates the top-level `device_token`
key; all other account/auth fields are preserved. Writes are atomic and keep
the original owner/mode so the upstream container can keep updating the file.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


HERE = Path(__file__).resolve().parent
TOKEN_TOOL = HERE / "turing_token.py"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="批量刷新账号 auth 文件中的 device_token")
    parser.add_argument("--accounts-dir", required=True, help="账号 auth JSON 目录")
    parser.add_argument("--backup-dir", default="", help="可选：首次修改前备份原文件的目录")
    parser.add_argument("--dry-run", action="store_true", help="只生成并校验，不写回账号文件")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少个账号（0=全部）")
    parser.add_argument("--sdk", default="", help="透传给 turing_token.py 的 --sdk")
    parser.add_argument("--wine", default="", help="透传给 turing_token.py 的 --wine")
    parser.add_argument("--node-win", default="", help="透传给 turing_token.py 的 --node-win")
    parser.add_argument("--wineprefix", default="", help="透传给 turing_token.py 的 --wineprefix")
    parser.add_argument("--timeout", type=float, default=20.0, help="单账号 fetchDeviceToken 超时秒数")
    parser.add_argument("--start-delay-ms", type=int, default=0, help="透传给 turing_token.py")
    parser.add_argument("--verbose", action="store_true", help="打印更多日志")
    return parser.parse_args()


def _acquire_lock() -> Any:
    """Linux 下防止 cron 重叠执行；Windows 下退化为无锁。"""
    try:
        import fcntl
    except Exception:
        return None
    lock_path = Path(tempfile.gettempdir()) / "workbuddy-token-sync.lock"
    handle = lock_path.open("a+")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        handle.close()
        raise SystemExit("已有 sync_accounts.py 在运行，跳过本轮")
    return handle


def _account_id(path: Path, data: dict[str, Any]) -> str:
    account = data.get("account")
    if isinstance(account, dict):
        uid = str(account.get("uid") or "").strip()
        if uid:
            return uid
    return path.stem


def _is_global_account(data: dict[str, Any]) -> bool:
    """只处理国际版账号；国内版账号（realm=cn / codebuddy.cn）保持原样。"""
    auth = data.get("auth")
    if not isinstance(auth, dict):
        return False
    realm = str(auth.get("realm") or "").strip().lower()
    if realm:
        return realm == "global"
    domain = str(auth.get("domain") or "").strip().lower()
    return domain.endswith("workbuddy.ai")


def _token_command(args: argparse.Namespace, account_id: str) -> list[str]:
    cmd = [
        sys.executable,
        str(TOKEN_TOOL),
        "--account",
        account_id,
        "--print-token",
        "--require-verified",
        "--timeout",
        str(args.timeout),
    ]
    if args.sdk:
        cmd += ["--sdk", args.sdk]
    if args.wine:
        cmd += ["--wine", args.wine]
    if args.node_win:
        cmd += ["--node-win", args.node_win]
    if args.wineprefix:
        cmd += ["--wineprefix", args.wineprefix]
    if args.start_delay_ms:
        cmd += ["--start-delay-ms", str(args.start_delay_ms)]
    if args.verbose:
        cmd += ["--verbose"]
    return cmd


def _generate_token(args: argparse.Namespace, account_id: str) -> str:
    proc = subprocess.run(
        _token_command(args, account_id),
        cwd=str(HERE),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=args.timeout + 60,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-800:]
        raise RuntimeError(f"turing_token.py 退出码 {proc.returncode}: {detail}")
    token = (proc.stdout or "").strip().splitlines()[-1].strip() if (proc.stdout or "").strip() else ""
    if not token.startswith("v3:"):
        raise RuntimeError("turing_token.py 未输出 v3: Token")
    return token


def _atomic_write_account(path: Path, token: str, backup_dir: Path | None) -> None:
    """保留其它字段和原文件属主/权限，原子写回 device_token。"""
    for _attempt in range(4):
        raw = path.read_bytes()
        data = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(data, dict):
            raise RuntimeError("账号文件顶层不是 JSON 对象")
        if backup_dir is not None and not backup_dir.exists():
            backup_dir.mkdir(parents=True, exist_ok=True)
        if backup_dir is not None:
            backup = backup_dir / f"{path.name}.{time.strftime('%Y%m%d-%H%M%S')}.bak"
            if not backup.exists():
                shutil.copy2(path, backup)

        data["device_token"] = token
        text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
        tmp.write_text(text, encoding="utf-8")
        st = path.stat()
        try:
            os.chown(tmp, st.st_uid, st.st_gid)
        except (AttributeError, PermissionError):
            pass
        try:
            os.chmod(tmp, st.st_mode & 0o7777)
        except OSError:
            pass

        # 避免覆盖上游刚刚刷新过的 accessToken/refreshToken。
        if path.read_bytes() != raw:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass
            continue
        os.replace(tmp, path)
        return
    raise RuntimeError("账号文件在写入期间持续变化，已放弃本轮覆盖")


def main() -> int:
    args = parse_args()
    accounts_dir = Path(args.accounts_dir).expanduser().resolve()
    if not accounts_dir.is_dir():
        raise SystemExit(f"账号目录不存在：{accounts_dir}")
    backup_dir = Path(args.backup_dir).expanduser().resolve() if args.backup_dir else None
    lock_handle = _acquire_lock()

    files = sorted(p for p in accounts_dir.glob("*.json") if p.is_file())
    if args.limit > 0:
        files = files[: args.limit]
    ok = 0
    failed = 0
    skipped = 0
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            print(f"SKIP {path.name}: 无法解析 JSON ({exc})", flush=True)
            skipped += 1
            continue
        if not isinstance(data, dict) or not isinstance(data.get("auth"), dict):
            print(f"SKIP {path.name}: 不是账号 auth 文件", flush=True)
            skipped += 1
            continue
        if not _is_global_account(data):
            realm = str((data.get("auth") or {}).get("realm") or "")
            print(f"SKIP {path.name}: 非国际版账号（realm={realm}），保持原样", flush=True)
            skipped += 1
            continue
        account_id = _account_id(path, data)
        try:
            token = _generate_token(args, account_id)
            if not args.dry_run:
                _atomic_write_account(path, token, backup_dir)
            ok += 1
            print(
                f"OK {path.name} account={account_id} token_len={len(token)} "
                f"{'dry-run' if args.dry_run else 'written'}",
                flush=True,
            )
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"FAIL {path.name} account={account_id}: {exc}", flush=True)
    print(f"DONE ok={ok} failed={failed} skipped={skipped} total={len(files)}", flush=True)
    if lock_handle is not None:
        try:
            lock_handle.close()
        except Exception:
            pass
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
