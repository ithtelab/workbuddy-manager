# Turing 设备 Token 生成器（Windows / Linux-Wine）

本目录实现路线 2：**保留官方 WorkBuddy AI 国际版的 Windows 原生 `TuringShieldSDK.dll`，只替换它在生成 `X-Device-Token` 时采集到的设备画像**。后续的 RSA、服务端请求、票据、AES-256-CBC 和 `v3:` Token 组装仍由官方 SDK 完成。

同一套账号画像逻辑支持两种运行方式：

| 运行环境 | 后端 | 说明 |
|---|---|---|
| Windows x64 | `windows` | 官方 Windows SDK + Frida hook `bcrypt.dll` |
| Linux x86_64 | `linux-wine` | Wine 9+ 运行 Windows Node + 官方 Windows SDK，Frida hook Wine 的 PE `bcrypt.dll` |
| macOS | 未实现 | 需要另行适配 CommonCrypto/Security |

Linux 方案**不是**在 Linux 上运行 WorkBuddyAI 桌面软件，而是由 Linux 服务器通过 Wine 运行官方的小型原生 SDK，并在 Linux 侧生成每个账号独立的 Windows 设备画像。生成出的 Token 中，设备画像字段表现为 Windows 设备。

## 原理

官方 SDK 的 `fetchDeviceToken()` 流程：

1. 采集设备信息并生成 JSON 设备画像；
2. 向 `https://www.turingfraud.net/` 申请票据；
3. 将设备画像 zlib 压缩；
4. 用服务端派生的密钥做 AES-256-CBC 加密；
5. 拼成 `v3:<票据>#0#<加密设备画像>` 返回。

脚本在步骤 3/4 之间拦截官方 SDK 的 `BCryptEncrypt`：

- Windows：hook 原生 `bcrypt.dll!BCryptEncrypt`；
- Linux：hook Wine 进程中 PE `bcrypt.dll` 的 `BCryptEncrypt`（Windows x64 ABI）；
- 把压缩后的真实设备画像替换成由账号 seed 生成的合成画像；
- 同时 hook `BCryptGenerateSymmetricKey` 捕获 AES 密钥，解密 Token B 段做本地校验。

## 依赖

### Windows

- Windows x64
- Python 3.10+，`frida`、`cryptography`
- Node.js（原生 Windows Node）
- WorkBuddy AI 国际版，默认读取：

```text
D:\soft\WorkbuddyAI\versions\5.12.5\resources\app.asar.unpacked\native\turing-sdk
```

### Linux x86_64

- Wine 9+（`wine64`）
- Python 3.10+，`frida`、`cryptography`
- Windows 版 `node.exe`（已验证 Node 24.15.0）
- 一份 Windows 版官方 `native/turing-sdk` 目录（含 `build/Release/TuringShieldSDK.dll`）
- 内核允许 ptrace（Frida 需要 attach Wine 的 node.exe 进程；容器部署需要 `SYS_PTRACE`）

示例安装：

```bash
apt-get install -y --no-install-recommends wine64 python3-pip
python3 -m pip install --break-system-packages frida cryptography
```

## 用法

### Windows：按账号长期绑定

```powershell
python tools\turing-token\turing_token.py --account user-001 --require-verified
```

### Linux/Wine：按账号长期绑定

```bash
python3 tools/turing-token/turing_token.py \
  --account user-001 \
  --sdk /opt/workbuddy-token/sdk-win \
  --node-win /opt/workbuddy-token/node-win/node.exe \
  --wineprefix /opt/workbuddy-token/wineprefix \
  --require-verified
```

每个账号第一次使用时会生成独立 seed，并保存到 `captures/_turing_token/accounts/<account>.json`；之后同一账号复用同一个 seed 和画像文件：

- 不同账号得到不同 seed、主机名、机器短 ID、磁盘 ID、IP 列表，并可能选择不同硬件预设；
- 同一账号再次运行时，除字段 `16`（当前毫秒时间）外所有静态字段不变；
- 字段 `8` 是首次生成时固定的启动时间；
- 账号已绑定时，传入不同 `--seed` 会被拒绝，避免画像被悄悄换掉；
- 每次返回的 `v3:` Token 字符串本身会变化（服务端票据、AES IV、时间戳），但 Token B 中的静态设备身份保持不变。

> 不再允许不带 `--account` / `--seed` 直接运行；旧版按当前时间生成 seed 的行为已移除。

## 批量刷新账号的 device_token

项目账号 auth JSON 已支持顶层 `device_token` 字段（`realm.device_token_for()` 会优先读取它并注入 `X-Device-Token`）。`sync_accounts.py` 只遍历**国际版账号**（`auth.realm == "global"`，或缺少 realm 时域名为 `workbuddy.ai`），为这些账号生成 Token，并原子写回顶层 `device_token`。国内版账号（`realm=cn` / `codebuddy.cn`）会被跳过，保持原有写法不变：

```bash
python3 tools/turing-token/sync_accounts.py \
  --accounts-dir /root/workbuddy2api/auths \
  --backup-dir /opt/workbuddy-token/backups/first-run \
  --sdk /opt/workbuddy-token/sdk-win \
  --node-win /opt/workbuddy-token/node-win/node.exe \
  --wineprefix /opt/workbuddy-token/wineprefix
```

行为：

- 只处理国际版账号；国内版账号直接跳过，不读取也不改写其 `device_token`；
- 以账号 `account.uid` 作为账号绑定 ID（缺失时退回文件名 stem）；
- 只改顶层 `device_token`，保留 `account`、`auth` 及其它字段；
- 原子替换，并保留原文件 owner / mode，避免上游容器无法继续更新；
- 写入前检查文件是否被上游并发修改，发现变化则重读重试；
- 某账号生成失败时不会覆盖旧 Token，继续处理其它账号；
- `--dry-run` 只生成校验不写回；`--limit N` 可限制账号数量；`--backup-dir` 保存修改前备份。

Token 是短期凭据，官方桌面端也会定时刷新。Linux 服务器建议用 cron/systemd timer 定时刷新，例如每 4 分钟：

```cron
*/4 * * * * /opt/workbuddy-token/run-sync.sh >> /opt/workbuddy-token/logs/sync.log 2>&1
```

刷新只会改变 Token 字符串和时间字段，不会改变同一账号的静态设备画像。

## 合成设备画像

当前使用三套自洽的硬件预设，按 seed 选择：

1. Lenovo + Intel i7-13700H + RTX 4070 + Intel Iris Xe
2. Lenovo + AMD Ryzen 7 7840H + RTX 4060 + Radeon 780M
3. DELL + Intel i7-12700H + RTX 3060 + Intel Iris Xe

其它字段：

- OS：`10.0.26200`，字段 `21`：`34404`；
- 进程字段：`file_WorkBuddyAI-app.exe` / `file_5.12.5`；
- CPU 品牌字段固定 47 字符宽（正常空格填充）；
- 网卡列表为 132 字符的私有/虚拟网段地址，按 seed 随机；
- 主机名、机器短 ID、磁盘 ID、分辨率、启动时间按 seed 生成。

## 输出

默认在 `captures/_turing_token/` 下生成：

- `accounts/<account>.json`：账号 → seed 绑定；
- `profiles/<seed>.json`：虚拟设备画像；
- `tokens/<seed>.json`：包含 Token、seed、后端、校验结果和路径的结果文件；
- `sdk/`：从官方目录复制出来的 SDK；
- `run/`：每次调用 Node / Wine 子进程的临时文件与日志。

脚本会捕获 SDK 生成的 AES 密钥并解密 Token B 段。`verified: true` 只代表本地解密后与合成画像一致，不代表 WorkBuddy 服务端一定接受该 Token。

## 当前限制

- Windows 后端要求官方 SDK 的原始压缩缓冲区不小于合成画像压缩长度（当前合成画像约 388–393 字节，实测原始约 394–397 字节）；Linux/Wine 后端通过替换缓冲区指针和长度，不依赖原缓冲区大小。
- 目标版本为 WorkBuddy AI `5.12.5`、TuringShield SDK `1.4.5.210`；其他版本若内部调用顺序变化，需要重新确认拦截点。
- Token 的 A 段仍是官方 SDK 从 Turing 服务端获得的票据，脚本没有重写服务端签发逻辑。
- 合成画像字段自洽、标识按账号独立，但不是从真实机器采集的样本，是否通过上游风控仍取决于服务端策略。
- Linux/Wine 方案依赖 Wine 和 Windows Node；Docker 部署时需要挂载/安装这些依赖，并授予 ptrace 能力。
