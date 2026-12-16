#!/usr/bin/env python3
"""Route-2 PoC: let official WorkBuddy AI Turing SDK issue a v3 device token
for a synthetic, internally coherent Windows device profile.

The installed application is never modified. The native SDK is copied into
the repository's ignored captures directory, loaded by a Node child process,
and Frida replaces only the zlib-compressed device-profile buffer right before
the SDK's own AES-256-CBC encryption.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import platform
import random
import re
import secrets
import shutil
import string
import struct
import subprocess
import sys
import threading
import time
import zlib
from pathlib import Path
from typing import Any

try:
    import frida
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except ImportError as exc:  # pragma: no cover - depends on local environment
    raise SystemExit(
        "缺少依赖：请先安装 frida 与 cryptography（python -m pip install frida cryptography）"
    ) from exc


REPO_ROOT = Path(__file__).resolve().parents[2]
WORK_ROOT = REPO_ROOT / "captures" / "_turing_token"
DEFAULT_SDK = Path(
    r"D:\soft\WorkbuddyAI\versions\5.12.5\resources\app.asar.unpacked\native\turing-sdk"
)
VERSIONS_ROOT = Path(r"D:\soft\WorkbuddyAI\versions")

CHANNEL_ID = 400111
PRODUCT_NAME = "WorkBuddy AI"
PRODUCT_VERSION = "5.12.5"

CPU_BRAND_WIDTH = 47

GPU_RTX_4070 = "NVIDIA GeForce RTX 4070 Laptop GPU-10DE-2860-3C9217AA-A1-8342470656"
GPU_RTX_4060 = "NVIDIA GeForce RTX 4060 Laptop GPU-10DE-28E0-3C9217AA-A1-8342470656"
GPU_RTX_3060 = "NVIDIA GeForce RTX 3060 Laptop GPU-10DE-2520-3C9217AA-A1-8342470656"
GPU_INTEL_XE = "Intel(R) Iris(R) Xe Graphics-8086-A7A0-3C9217AA-C2-536870912"
GPU_AMD_780M = "AMD Radeon(TM) 780M-1002-15BF-3C9217AA-C2-536870912"

# 每个预设的 CPU / GPU / 厂商 / CPUID 组合保持自洽，避免出现
# “Intel 品牌 + AMD 厂商”或“旧 CPU 配不存在的 GPU”这类矛盾。
DEVICE_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "manufacturer": "LENOVO",
        "cpu_brand": "13th Gen Intel(R) Core(TM) i7-13700H",
        "cpu_vendor": "GenuineIntel",
        "processor_id": "BFEBFBFF000B06A2",  # Raptor Lake-P / i7-13700H CPUID
        "gpus": (GPU_RTX_4070, GPU_INTEL_XE, GPU_RTX_4070, GPU_INTEL_XE),
    },
    {
        "manufacturer": "LENOVO",
        "cpu_brand": "AMD Ryzen 7 7840H w/ Radeon 780M Graphics",
        "cpu_vendor": "AuthenticAMD",
        "processor_id": "178BFBFF00A70F41",  # 本机真实 SDK 画像中观察到的 7840H CPUID
        "gpus": (GPU_RTX_4060, GPU_AMD_780M, GPU_RTX_4060, GPU_RTX_4060),
    },
    {
        "manufacturer": "DELL",
        "cpu_brand": "12th Gen Intel(R) Core(TM) i7-12700H",
        "cpu_vendor": "GenuineIntel",
        "processor_id": "BFEBFBFF000906A3",  # Alder Lake-P / i7-12700H CPUID
        "gpus": (GPU_RTX_3060, GPU_INTEL_XE, GPU_RTX_3060, GPU_INTEL_XE),
    },
)


def resolve_sdk(explicit: str | None, backend: str) -> Path:
    if explicit:
        path = Path(explicit).expanduser().resolve()
        if not path.is_dir():
            raise SystemExit(f"SDK 目录不存在：{path}")
        return path

    if backend == "windows":
        if DEFAULT_SDK.is_dir():
            return DEFAULT_SDK
        candidates = sorted(
            VERSIONS_ROOT.glob("*/resources/app.asar.unpacked/native/turing-sdk"),
            reverse=True,
        )
        candidates = [
            p for p in candidates
            if (p / "build" / "Release" / "TuringShieldSDK.dll").is_file()
            and (p / "build" / "Release" / "turing_sdk.node").is_file()
        ]
        if candidates:
            return candidates[0]
        raise SystemExit(
            "找不到 WorkBuddy AI 国际版原生 Turing SDK。请用 --sdk 指定 "
            r"native\turing-sdk 目录。"
        )

    candidates = []
    env_sdk = os.environ.get("TURING_SDK_DIR", "").strip()
    if env_sdk:
        candidates.append(Path(env_sdk))
    candidates.extend([
        WORK_ROOT / "sdk-win",
        Path("/opt/turing-sdk"),
    ])
    for p in candidates:
        if (p / "build" / "Release" / "TuringShieldSDK.dll").is_file():
            return p
    raise SystemExit(
        "Linux/Wine 后端需要 Windows 版 Turing SDK：请用 --sdk 指定包含 "
        "build/Release/TuringShieldSDK.dll 的目录，或设置 TURING_SDK_DIR。"
    )


def detect_backend() -> str:
    """Windows 走原生 bcrypt.dll；Linux 走 Wine + Windows Node + PE bcrypt.dll。"""
    if sys.platform == "win32":
        machine = platform.machine().lower()
        if machine not in ("amd64", "x86_64"):
            raise SystemExit(
                f"Windows 后端仅支持 x64（检测到 {machine}）；"
                "官方安装包内的 turing_sdk.node 是 x64 原生模块。"
            )
        return "windows"
    if sys.platform.startswith("linux"):
        machine = platform.machine().lower()
        if machine not in ("x86_64", "amd64"):
            raise SystemExit(f"Linux/Wine 后端仅支持 x86_64（检测到 {machine}）")
        return "linux-wine"
    raise SystemExit("当前仅实现 Windows x64 与 Linux x86_64（Wine）后端；macOS 需要另行适配。")


def _rng(seed: str) -> random.Random:
    # Python 的随机种子对字符串稳定，跨平台可复现。
    return random.Random(seed)


def _rand_chars(rng: random.Random, n: int, alphabet: str) -> str:
    return "".join(rng.choice(alphabet) for _ in range(n))


def _rand_ip_list(rng: random.Random) -> str:
    """生成 132 字符的私有/虚拟网卡地址列表；不同 seed 的地址不同。"""
    parts = [f"192.168.1.{rng.randint(100, 250)}" for _ in range(3)]
    parts.append(f"192.168.137.{rng.randint(10, 99)}")
    parts.extend(f"10.80.0.{rng.randint(10, 99)}" for _ in range(2))
    parts.extend(f"172.16.0.{rng.randint(10, 99)}" for _ in range(2))
    parts.extend(f"192.168.124.{rng.randint(100, 250)}" for _ in range(2))
    return ",".join(parts)


def build_base_profile(seed: str) -> dict[str, str]:
    rng = _rng(seed)
    now_ms = int(time.time() * 1000)
    uptime_hours = rng.randint(4, 72)
    boot_ms = now_ms - uptime_hours * 3600 * 1000
    resolutions = ("1920x1080", "2560x1440", "1920x1200")
    preset = DEVICE_PRESETS[rng.randrange(len(DEVICE_PRESETS))]

    profile: dict[str, str] = {
        "1": "PC-" + _rand_chars(rng, 4, string.ascii_uppercase + string.digits),
        "2": _rand_chars(rng, 4, string.ascii_uppercase + string.digits),
        "3": "2",
        "5": "10.0.26200",
        "7": "UTC+8",
        "8": str(boot_ms),
        "9": str(rng.randint(10_000_000, 99_999_999)),
        "10": "en-US,zh-Hans-CN",
        "12": _rand_ip_list(rng),
        "13": "file_WorkBuddyAI-app.exe",
        "14": "file_5.12.5",
        "15": rng.choice(resolutions),
        "16": str(now_ms),
        "17": preset["processor_id"],
        "18": preset["cpu_brand"].ljust(CPU_BRAND_WIDTH),
        "19": preset["cpu_vendor"],
        "20": "9",
        "21": "34404",
        "22": preset["manufacturer"],
        # 原版 SDK 的真实 GPU 字段会重复列出活动适配器；这里保留
        # 与预设 CPU/厂商匹配的独显 + 核显混合形态。
        "23": ":".join(preset["gpus"]),
    }
    return profile


def finalize_profile(profile: dict[str, Any]) -> str:
    """Serialize sorted JSON with a realistic fixed-width CPU brand field."""
    normalized = {str(k): str(v) for k, v in profile.items()}
    normalized["18"] = normalized.get("18", "").rstrip().ljust(CPU_BRAND_WIDTH)
    return json.dumps(normalized, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def load_or_create_profile(
    seed: str, profile_path: Path, explicit_profile: str | None
) -> tuple[dict[str, str], str]:
    now_ms = int(time.time() * 1000)
    profile = build_base_profile(seed)

    source: dict[str, Any] = {}
    if explicit_profile:
        source = json.loads(Path(explicit_profile).read_text(encoding="utf-8"))
    elif profile_path.is_file():
        source = json.loads(profile_path.read_text(encoding="utf-8"))

    if source:
        profile.update({str(k): str(v) for k, v in source.items()})
        # 已有画像保留固定启动时间；若旧文件没有启动时间，则补一个合理的值。
        if not profile.get("8"):
            profile["8"] = str(now_ms - 8 * 3600 * 1000)

    profile["16"] = str(now_ms)
    text = finalize_profile(profile)
    profile_path.parent.mkdir(parents=True, exist_ok=True)
    profile_path.write_text(text, encoding="utf-8")
    return profile, text


def resolve_account_seed(account: str, requested_seed: str) -> tuple[str, Path]:
    """把账号稳定绑定到一个 seed/画像文件；首次创建，之后复用。

    同一个账号长期得到同一个 seed，不同账号默认得到不同 seed。
    如果账号已绑定而调用方又传了不同的 --seed，直接拒绝，避免画像被悄悄换掉。
    """
    accounts_dir = WORK_ROOT / "accounts"
    accounts_dir.mkdir(parents=True, exist_ok=True)
    safe_account = re.sub(r"[^A-Za-z0-9._-]+", "_", account).strip("._-")[:80] or "account"
    binding_path = accounts_dir / f"{safe_account}.json"
    binding: dict[str, Any] = {}
    if binding_path.is_file():
        try:
            binding = json.loads(binding_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(f"账号绑定文件损坏：{binding_path} ({exc})") from exc

    existing = str(binding.get("seed") or "").strip()
    if existing:
        if requested_seed.strip() and requested_seed.strip() != existing:
            raise SystemExit(
                f"账号 {account!r} 已绑定 seed={existing!r}，"
                f"拒绝改用 --seed {requested_seed!r}；如需新画像请使用新账号或显式 --profile"
            )
        return existing, binding_path

    new_seed = requested_seed.strip() or f"acct-{safe_account}-{secrets.token_hex(4)}"
    binding = {
        "account": account,
        "seed": new_seed,
        "created_at": int(time.time()),
        "profile_path": str(WORK_ROOT / "profiles" / f"{re.sub(r'[^A-Za-z0-9._-]+', '_', new_seed)[:80] or 'profile'}.json"),
    }
    binding_path.write_text(json.dumps(binding, ensure_ascii=False, indent=2), encoding="utf-8")
    return new_seed, binding_path


def prepare_sdk_copy(source: Path) -> Path:
    target = WORK_ROOT / "sdk"
    if source.resolve() == target.resolve():
        return target
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)
    return target


def to_wine_path(path: Path) -> str:
    """Linux 绝对路径 → Wine 的 Z: 盘路径。"""
    return "Z:" + str(path.resolve()).replace("/", "\\")


def resolve_wine(explicit: str) -> Path:
    candidates: list[str | None] = [
        explicit,
        os.environ.get("TURING_WINE"),
        shutil.which("wine64"),
        "/usr/lib/wine/wine64",
        shutil.which("wine"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    raise SystemExit("找不到 wine64；请安装 Wine 9+ 或用 --wine 指定可执行文件")


def resolve_node_win(explicit: str) -> Path:
    candidates: list[str | None] = [
        explicit,
        os.environ.get("TURING_WIN_NODE"),
        str(WORK_ROOT / "node-win" / "node.exe"),
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    raise SystemExit(
        "Linux/Wine 后端需要 Windows 版 node.exe；请用 --node-win 指定，"
        "或设置 TURING_WIN_NODE / 放到 captures/_turing_token/node-win/node.exe"
    )


def read_status(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def find_wine_node_pid(status_path: Path) -> int | None:
    """Wine 里 process.pid 是 Windows PID；按 Linux /proc cmdline 找真实 PID。"""
    needle = status_path.name
    self_pid = str(os.getpid())
    for entry in os.listdir("/proc"):
        if not entry.isdigit() or entry == self_pid:
            continue
        try:
            cmdline = Path(f"/proc/{entry}/cmdline").read_bytes().decode("utf-8", "replace")
        except Exception:
            continue
        if needle not in cmdline:
            continue
        first = cmdline.split("\0", 1)[0].lower()
        if "node" in first:
            return int(entry)
    return None


def find_wine_bcrypt(pid: int) -> tuple[int, str]:
    """在 Wine 进程的 maps 中定位 PE bcrypt.dll 的装载基址和文件路径。"""
    for line in Path(f"/proc/{pid}/maps").read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split(None, 5)
        if len(parts) < 6:
            continue
        if parts[2] == "00000000" and parts[5].rstrip().endswith("x86_64-windows/bcrypt.dll"):
            return int(parts[0].split("-", 1)[0], 16), parts[5].strip()
    raise RuntimeError("Wine 进程中没有找到 PE bcrypt.dll 映射")


def pe_export_rvas(pe_path: str, names: list[str]) -> dict[str, int]:
    """从 PE 导出表读取指定函数 RVA（用于 Wine PE bcrypt.dll）。"""
    data = Path(pe_path).read_bytes()
    if data[:2] != b"MZ":
        raise RuntimeError(f"不是 PE 文件：{pe_path}")
    pe_off = struct.unpack_from("<I", data, 0x3C)[0]
    if data[pe_off:pe_off + 4] != b"PE\0\0":
        raise RuntimeError(f"PE 头无效：{pe_path}")
    _machine, nsec, _ts, _sym, _nsym, optsize, _chars = struct.unpack_from(
        "<HHIIIHH", data, pe_off + 4
    )
    opt = pe_off + 24
    magic = struct.unpack_from("<H", data, opt)[0]
    dd_off = opt + (112 if magic == 0x20B else 96)
    exp_rva, _exp_size = struct.unpack_from("<II", data, dd_off)
    sections: list[tuple[int, int, int, int]] = []
    sec_off = opt + optsize
    for i in range(nsec):
        vsize, va, rsize, roff = struct.unpack_from("<IIII", data, sec_off + i * 40 + 8)
        sections.append((va, vsize, roff, rsize))

    def rva_to_off(rva: int) -> int:
        for va, vsize, roff, rsize in sections:
            if va <= rva < va + max(vsize, rsize):
                return rva - va + roff
        raise RuntimeError(f"RVA 无法映射到文件偏移：{rva:#x}")

    eo = rva_to_off(exp_rva)
    num_names = struct.unpack_from("<I", data, eo + 24)[0]
    funcs_rva, names_rva, ords_rva = struct.unpack_from("<III", data, eo + 28)
    names_off = rva_to_off(names_rva)
    funcs_off = rva_to_off(funcs_rva)
    ords_off = rva_to_off(ords_rva)
    wanted = set(names)
    found: dict[str, int] = {}
    for i in range(num_names):
        name_rva = struct.unpack_from("<I", data, names_off + i * 4)[0]
        name = data[rva_to_off(name_rva):].split(b"\0", 1)[0].decode("ascii", "replace")
        if name not in wanted:
            continue
        ordinal = struct.unpack_from("<H", data, ords_off + i * 2)[0]
        func_rva = struct.unpack_from("<I", data, funcs_off + ordinal * 4)[0]
        found[name] = func_rva
    missing = wanted - set(found)
    if missing:
        raise RuntimeError(f"PE 导出表缺少函数：{sorted(missing)}")
    return found


def build_wine_frida_script(compressed_hex: str, encrypt_addr: int, key_addr: int) -> str:
    """Linux Frida 侧 hook Wine PE bcrypt.dll（Windows x64 ABI，不经过 Frida 的 args[]）。"""
    return r"""
var compHex = __COMP__;
var compLen = compHex.length / 2;
var patches = 0;
var buf = null;

function hex(p, n) {
    try {
        if (!p || n <= 0) return '';
        return Array.from(new Uint8Array(p.readByteArray(n)))
            .map(function (x) { return x.toString(16).padStart(2, '0'); })
            .join('');
    } catch (e) {
        return '';
    }
}

function ensureBuf() {
    if (!buf) {
        buf = Memory.alloc(compLen);
        var raw = new Uint8Array(compLen);
        for (var i = 0; i < compLen; i++) {
            raw[i] = parseInt(compHex.substr(i * 2, 2), 16);
        }
        buf.writeByteArray(raw);
    }
    return buf;
}

Interceptor.attach(ptr(__ENC__), {
    onEnter: function () {
        try {
            var c = this.context;
            var rsp = c.rsp;
            var cbIn = c.r8.toUInt32();
            var flags = rsp.add(0x50).readU32();
            var cbOut = rsp.add(0x40).readU32();
            var head = hex(c.rdx, 2);
            if (flags === 1 && cbIn >= 100 && cbIn <= 2000 &&
                (head === '789c' || head === '78da' || head === '7801')) {
                var b = ensureBuf();
                c.rdx = b;
                c.r8 = ptr(compLen);
                patches++;
                send({
                    event: 'patch',
                    index: patches,
                    original_len: cbIn,
                    new_len: compLen,
                    output_capacity: cbOut
                });
            }
        } catch (e) {
            send({event: 'patcherr', error: String(e)});
        }
    }
});

Interceptor.attach(ptr(__KEY__), {
    onEnter: function () {
        try {
            var c = this.context;
            var rsp = c.rsp;
            var p = rsp.add(0x28).readPointer();
            var n = rsp.add(0x30).readU32();
            if (n >= 16 && n <= 64) {
                send({event: 'key', hex: hex(p, n)});
            }
        } catch (e) {
            send({event: 'keyerr', error: String(e)});
        }
    }
});

send({event: 'hooks_ready'});
""".replace("__COMP__", json.dumps(compressed_hex)).replace(
        "__ENC__", hex(encrypt_addr)
    ).replace("__KEY__", hex(key_addr))


def build_frida_script(compressed_hex: str) -> str:
    return r"""
var compHex = __COMP__;
var compLen = compHex.length / 2;
var patches = 0;

function moduleName(addr) {
    try {
        var m = Process.findModuleByAddress(addr);
        return m ? m.name : '';
    } catch (e) {
        return '';
    }
}

function isTuring(addr) {
    return /TuringShieldSDK/i.test(moduleName(addr));
}

function hex(p, n) {
    try {
        if (!p || n <= 0) return '';
        return Array.from(new Uint8Array(p.readByteArray(n)))
            .map(function (x) { return x.toString(16).padStart(2, '0'); })
            .join('');
    } catch (e) {
        return '';
    }
}

function install() {
    try {
        var encryptAddr = Module.getExportByName('bcrypt.dll', 'BCryptEncrypt');
        var keyAddr = Module.getExportByName('bcrypt.dll', 'BCryptGenerateSymmetricKey');

        Interceptor.attach(encryptAddr, {
            onEnter: function (args) {
                try {
                    if (!isTuring(this.returnAddress)) return;
                    var n = args[2].toInt32();
                    var flags = args[9].toInt32();
                    if (flags !== 1 || n < 100 || n > 2000) return;
                    var head = hex(args[1], 2);
                    if (head !== '789c' && head !== '78da' && head !== '7801') return;
                    if (compLen > n) {
                        send({event: 'patchfail', error: 'compressed fake profile too large: ' + compLen + ' > ' + n});
                        return;
                    }
                    var raw = new Uint8Array(compLen);
                    for (var i = 0; i < compLen; i++) {
                        raw[i] = parseInt(compHex.substr(i * 2, 2), 16);
                    }
                    args[1].writeByteArray(raw);
                    args[2] = ptr(compLen);
                    patches++;
                    send({
                        event: 'patch',
                        index: patches,
                        original_len: n,
                        new_len: compLen,
                        output_capacity: args[7].toInt32()
                    });
                } catch (e) {
                    send({event: 'patcherr', error: String(e)});
                }
            }
        });

        Interceptor.attach(keyAddr, {
            onEnter: function (args) {
                try {
                    if (!isTuring(this.returnAddress)) return;
                    var len = args[5].toInt32();
                    if (len >= 16 && len <= 64) {
                        send({event: 'key', hex: hex(args[4], len)});
                    }
                } catch (e) {
                    send({event: 'keyerr', error: String(e)});
                }
            }
        });
        send({event: 'hooks_ready'});
    } catch (e) {
        // bcrypt.dll 可能还没加载，稍后重试。
        setTimeout(install, 50);
    }
}

setTimeout(install, 50);
""".replace("__COMP__", json.dumps(compressed_hex))


def decrypt_token_b(token: str, key: bytes) -> tuple[bool, str, str]:
    try:
        if not token.startswith("v3:"):
            return False, "", "token does not start with v3:"
        parts = token[3:].split("#")
        if len(parts) != 3 or parts[1] != "0":
            return False, "", f"unexpected token parts: {len(parts)}"
        blob = base64.b64decode(parts[2])
        if len(blob) < 32:
            return False, "", "token B segment too short"
        iv, ciphertext = blob[:16], blob[16:]
        decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        padded = decryptor.update(ciphertext) + decryptor.finalize()
        unpadder = padding.PKCS7(128).unpadder()
        compressed = unpadder.update(padded) + unpadder.finalize()
        profile_text = zlib.decompress(compressed).decode("utf-8")
        return True, profile_text, ""
    except Exception as exc:  # noqa: BLE001
        return False, "", f"{type(exc).__name__}: {exc}"


def verify_profile(token: str, keys: list[bytes], fake_profile: str) -> tuple[bool, str]:
    errors: list[str] = []
    for key in keys:
        ok, profile_text, error = decrypt_token_b(token, key)
        if ok and profile_text == fake_profile:
            return True, ""
        if error:
            errors.append(error)
        elif ok:
            errors.append("decrypted profile does not match generated profile")
    return False, "; ".join(errors) or "no AES key captured"


def run(args: argparse.Namespace) -> int:
    backend = detect_backend()
    sdk_source = resolve_sdk(args.sdk, backend)
    if not (sdk_source / "build" / "Release" / "TuringShieldSDK.dll").is_file():
        raise SystemExit(f"SDK 中缺少 TuringShieldSDK.dll：{sdk_source}")

    binding_path: Path | None = None
    account = (args.account or "").strip()
    if account:
        seed, binding_path = resolve_account_seed(account, args.seed or "")
    elif args.seed:
        seed = args.seed
    elif args.profile:
        profile_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(args.profile).stem)[:60] or "profile"
        seed = f"profile-{profile_stem}"
    else:
        raise SystemExit(
            "请提供 --account（推荐：每个账号独立且长期固定一个画像）或 --seed；"
            "不再使用时间自动生成 seed，以免画像频繁变化"
        )
    safe_seed = re.sub(r"[^A-Za-z0-9._-]+", "_", seed)[:80] or "profile"

    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    profile_dir = WORK_ROOT / "profiles"
    token_dir = WORK_ROOT / "tokens"
    run_dir = WORK_ROOT / "run"
    for d in (profile_dir, token_dir, run_dir):
        d.mkdir(parents=True, exist_ok=True)

    profile_path = profile_dir / f"{safe_seed}.json"
    _profile, profile_text = load_or_create_profile(seed, profile_path, args.profile)
    compressed = zlib.compress(profile_text.encode("utf-8"), 6)

    sdk_copy = prepare_sdk_copy(sdk_source)
    node_runner = Path(__file__).with_name("node_runner.cjs")
    run_tag = f"{safe_seed}-{secrets.token_hex(3)}"
    token_path = run_dir / f"token-{run_tag}.txt"
    status_path = run_dir / f"status-{run_tag}.json"
    for p in (token_path, status_path):
        try:
            p.unlink()
        except FileNotFoundError:
            pass

    events: list[dict[str, Any]] = []

    def on_message(message: Any, _data: Any) -> None:
        if message.get("type") == "send":
            payload = message.get("payload") or {}
            events.append(payload)
            if args.verbose:
                print("frida:", json.dumps(payload, ensure_ascii=False), flush=True)
        elif args.verbose:
            print("frida-error:", str(message)[:500], flush=True)

    device = frida.get_local_device()
    session = None
    proc: subprocess.Popen | None = None
    wine_log: Path | None = None

    if backend == "windows":
        node_exe = os.environ.get("NODE_EXE") or shutil.which("node")
        if not node_exe:
            raise SystemExit("找不到 node，可通过 NODE_EXE 环境变量指定 node.exe")
        js = build_frida_script(compressed.hex())
        done = threading.Event()

        def on_detached(*_args: Any) -> None:
            done.set()

        spawn_args = [
            str(node_exe),
            str(node_runner),
            str(sdk_copy),
            str(token_path),
            str(int(args.timeout * 1000)),
            str(status_path),
        ]
        pid = device.spawn(spawn_args, cwd=str(run_dir))
        session = device.attach(pid)
        script = session.create_script(js)
        script.on("message", on_message)
        session.on("detached", on_detached)
        script.load()
        device.resume(pid)
        if not done.wait(args.timeout + 12):
            try:
                session.detach()
            except Exception:
                pass
            print("生成超时：Node/Turing SDK 未在预期时间内退出", file=sys.stderr)
            return 2
    else:
        wine_exe = resolve_wine(args.wine)
        node_win = resolve_node_win(args.node_win)
        wineprefix = (
            Path(args.wineprefix).expanduser().resolve()
            if args.wineprefix
            else WORK_ROOT / "wineprefix"
        )
        wineprefix.mkdir(parents=True, exist_ok=True)
        start_delay_ms = int(args.start_delay_ms or 6000)
        env = dict(os.environ)
        env["WINEPREFIX"] = str(wineprefix)
        env["WINEDEBUG"] = "-all"
        wine_log = run_dir / f"wine-{run_tag}.log"
        cmd = [
            str(wine_exe),
            str(node_win),
            to_wine_path(node_runner),
            to_wine_path(sdk_copy),
            to_wine_path(token_path),
            str(int(args.timeout * 1000)),
            to_wine_path(status_path),
            str(start_delay_ms),
        ]
        with wine_log.open("wb") as log_file:
            proc = subprocess.Popen(
                cmd, cwd=str(run_dir), env=env, stdout=log_file, stderr=subprocess.STDOUT
            )

        ready_deadline = time.time() + max(15.0, start_delay_ms / 1000 + 8)
        ready = False
        while time.time() < ready_deadline:
            st = read_status(status_path)
            if st.get("stage") == "ready":
                ready = True
                break
            if st.get("stage") == "error" or proc.poll() is not None:
                break
            time.sleep(0.1)
        if not ready:
            err = read_status(status_path).get("error") or f"Wine/Node 未就绪；日志：{wine_log}"
            if proc.poll() is None:
                proc.kill()
            print(f"生成失败：{err}", file=sys.stderr)
            return 1

        pid = find_wine_node_pid(status_path)
        if not pid:
            if proc.poll() is None:
                proc.kill()
            print(f"生成失败：找不到 Wine 的 node.exe 进程；日志：{wine_log}", file=sys.stderr)
            return 1

        try:
            bcrypt_base, bcrypt_path = find_wine_bcrypt(pid)
            rvas = pe_export_rvas(bcrypt_path, ["BCryptEncrypt", "BCryptGenerateSymmetricKey"])
            js = build_wine_frida_script(
                compressed.hex(),
                bcrypt_base + rvas["BCryptEncrypt"],
                bcrypt_base + rvas["BCryptGenerateSymmetricKey"],
            )
        except Exception as exc:  # noqa: BLE001
            if proc.poll() is None:
                proc.kill()
            print(f"生成失败：Wine PE hook 初始化失败：{exc}", file=sys.stderr)
            return 1

        try:
            session = device.attach(pid)
            script = session.create_script(js)
            script.on("message", on_message)
            script.load()
        except Exception as exc:  # noqa: BLE001
            if proc.poll() is None:
                proc.kill()
            print(f"生成失败：Frida 附加 Wine node.exe 失败：{exc}", file=sys.stderr)
            return 1

        token_deadline = time.time() + args.timeout + 15
        while time.time() < token_deadline:
            if token_path.is_file() and token_path.stat().st_size > 10:
                break
            st = read_status(status_path)
            if st.get("stage") == "error" or proc.poll() is not None:
                break
            time.sleep(0.2)

    if session is not None:
        try:
            session.detach()
        except Exception:
            pass
    if proc is not None:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

    status: dict[str, Any] = {}
    if status_path.is_file():
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            status = {"ok": False, "error": f"invalid status file: {exc}"}

    if not token_path.is_file():
        error = status.get("error") or "Node 子进程没有写出 Token"
        if wine_log is not None and wine_log.is_file():
            tail = wine_log.read_text(encoding="utf-8", errors="replace")[-600:].strip()
            if tail:
                error = f"{error}; wine log: {tail}"
        print(f"生成失败：{error}", file=sys.stderr)
        return 1

    token = token_path.read_text(encoding="utf-8").strip()
    patches = [e for e in events if e.get("event") == "patch"]
    patch_fail = [e for e in events if e.get("event") == "patchfail"]
    keys = [bytes.fromhex(e["hex"]) for e in events if e.get("event") == "key" and e.get("hex")]

    if patch_fail:
        print(f"画像替换失败：{patch_fail[0].get('error')}", file=sys.stderr)
        return 3
    if not patches:
        print("画像替换未生效：没有捕获到目标 BCryptEncrypt 调用", file=sys.stderr)
        return 3

    verified, verify_error = verify_profile(token, keys, profile_text)
    if args.require_verified and not verified:
        print(f"Token 本地校验失败：{verify_error}", file=sys.stderr)
        return 4

    result = {
        "ok": True,
        "backend": backend,
        "verified": verified,
        "verify_error": verify_error,
        "account": account or None,
        "binding_path": str(binding_path) if binding_path else None,
        "seed": seed,
        "profile_path": str(profile_path),
        "profile_bytes": len(profile_text.encode("utf-8")),
        "profile_compressed_bytes": len(compressed),
        "token_path": str(token_path),
        "token_length": len(token),
        "token_prefix": token[:12],
        "patches": len(patches),
        "keys_captured": len(keys),
        "generated_at": int(time.time()),
        "token": token,
    }

    out_path = Path(args.out) if args.out else token_dir / f"{safe_seed}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(out_path, 0o600)
    except OSError:
        pass

    if args.print_token:
        print(token)
    else:
        print(f"ok: true")
        print(f"backend: {backend}")
        print(f"verified: {verified}" + (f" ({verify_error})" if verify_error else " (Token B 解密后与伪造画像一致)"))
        if account:
            print(f"account: {account}")
        print(f"seed: {seed}")
        print(f"profile: {profile_path} ({len(profile_text.encode('utf-8'))} bytes, zlib {len(compressed)} bytes)")
        print(f"token: {len(token)} chars, prefix {token[:12]}...")
        print(f"patches: {len(patches)}; keys_captured: {len(keys)}")
        print(f"saved: {out_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="用官方 WorkBuddy AI Turing SDK 为合成设备画像生成 X-Device-Token")
    parser.add_argument("--account", default="", help="账号标识；首次自动生成并持久绑定独立画像，之后长期复用")
    parser.add_argument("--seed", default="", help="显式设备画像种子；相同 seed 生成相同静态字段")
    parser.add_argument("--profile", default="", help="使用已有画像 JSON（仍会更新字段 16 时间）")
    parser.add_argument("--sdk", default="", help=r"官方 native\turing-sdk 目录；默认读取 WorkBuddy AI 5.12.5 国际版")
    parser.add_argument("--wine", default="", help="Linux/Wine 后端使用的 wine64 可执行文件")
    parser.add_argument("--node-win", default="", help="Linux/Wine 后端使用的 Windows 版 node.exe")
    parser.add_argument("--wineprefix", default="", help="Linux/Wine 后端使用的 WINEPREFIX 目录")
    parser.add_argument("--start-delay-ms", type=int, default=0, help="Node 配置完成后等待 Frida 安装 hook 的毫秒数；默认 Windows 2500 / Wine 6000")
    parser.add_argument("--out", default="", help="结果 JSON 输出路径")
    parser.add_argument("--timeout", type=float, default=20.0, help="SDK fetchDeviceToken 超时秒数")
    parser.add_argument("--verbose", action="store_true", help="打印 Frida 事件")
    parser.add_argument("--print-token", action="store_true", help="只输出 Token 字符串")
    parser.add_argument("--require-verified", action="store_true", help="本地解密校验失败时返回非零")
    args = parser.parse_args()
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
