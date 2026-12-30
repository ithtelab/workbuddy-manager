# 部署指南

本项目管理端**依赖上游 workbuddy2api**（提供账号池调度与 OpenAI 兼容接口）。
首次部署请使用[正式发布包和包内安装脚本](#一最简单的方式release-包--一键脚本)，同时安装面板和配套上游。

> **重要**：请勿把本项目管理端的数据目录与上游账号目录提交或公开分享，
> 其中含账号授权凭据。

---

## 〇、上游源码从哪来（随发布包分发）

原上游停止维护后，本仓库同时维护面板和配套的 workbuddy2api。请从[正式发布页](https://github.com/ithtelab/workbuddy-manager/releases/latest)
下载同一版本的安装包或镜像。通用发布包中的 `upstream/` 包含配套源码、原作者版权声明和 MIT 许可。

| 场景 | 现在的状态 |
|---|---|
| **新装或脚本管理的本地构建** | 安装脚本自动识别包内源码。一键更新会同步托管的上游源码，有变化时重建。修改过上游源码请先备份。 |
| **Docker 预构建镜像** | 面板和上游都更新到同一版本，重建两个容器，保留原有数据卷和配置挂载。 |
| **Windows 安装器** | 使用新安装器覆盖安装，更新两端。 |
| **自管上游或独立部署的分组** | 从通用包的 `upstream/` 构建并更新每个实例。只升级面板时，旧上游仍按原规则运行。 |

### 包内自带，开箱即用

若看到“发布包里没有 upstream/”，请按[下方安装步骤](#一最简单的方式release-包--一键脚本)重新下载通用包。
GitHub 自动生成的 `Source code` 压缩包和单独的安装脚本都不含配套上游。

要改用你自己那份源码（或机器上已有的 `/opt/workbuddy2api`），按下面的优先级覆盖：

```bash
# 1) 显式指定本地源码（目录 / .tar.gz / .zip 都行）
sudo UPSTREAM_SRC=/opt/workbuddy2api bash deploy/install.sh
sudo UPSTREAM_SRC=/path/to/workbuddy2api-src.tar.gz bash deploy/install.sh

# 2) 上游已手工装好，只想装面板
sudo bash deploy/install.sh --skip-upstream
```

优先级：`UPSTREAM_SRC` → 发布包自带的 `upstream/` → 目标目录里已有的完整源码。
上游已由本项目维护，不再从外部 git 仓库克隆。`UPSTREAM_DIR` 默认 `/opt/workbuddy2api`。

### 以后怎么更新上游代码

对于由安装脚本管理的本地构建，面板里的**一键更新**会把随包上游源码同步进 `/opt/workbuddy2api`
（只增改，不动 `config.json` / `auths/` / `data/`），**有变化才重建容器**。

从 v2.14.0 版更新器起，遇到磁盘写满、配置不可读或上游源码路径包含符号链接时，
同步会停止并显示出错的文件。请检查磁盘余量和权限，源码文件及其子目录用普通文件和目录。
账号和数据目录仍可单独挂载。已写好的源码会保留，**不要手动修改版本标识**。
解决问题后重试「更新上游」，重建成功后面板才会显示新版本。

随包分发的上游没有 `git pull` 可拉；要改代码请改本地那份（或用 `UPSTREAM_SRC`
覆盖一份新的），再：

```bash
cd /opt/workbuddy2api && docker compose up -d --build
```

这三样务必保留：`config.json`（含 `api_key`）、`auths/`（账号授权）、`data/`。

### 直接用预构建的上游镜像（不想本地构建时）

每次发版也会把**上游**构建成镜像推到 GHCR。它和管理端镜像**同源**：都用发布包里
那份源码（= `upstream-src` 资产 + 我们的全部补丁），所以不会出现「第三方上游镜像
与项目上游源码不一致」的版本漂移。

```bash
docker pull ghcr.io/ithtelab/workbuddy2api:<版本>
# latest 指向最近一次发布；长期跑建议钉版本号（理由同管理端镜像）
```

要跑多个上游（分组 / 多号池）时，把各自目录里 compose 的 `build: .` 换成 `image:`，
端口与卷不变。下面的示例沿用全套 Compose 的镜像配置，建议将 `WB_UPSTREAM_IMAGE`
设为与管理端同版本的完整镜像名。线路热加载和带权重的线路表需要 2.12.0 或更新的上游。
若要让上游识别停用的线路，或让独立签到、余额查询工具读取带权重的线路表，
请升级到 2.13.2 或更新版本。

```yaml
services:
  wb2api:
    image: ${WB_UPSTREAM_IMAGE:-ghcr.io/ithtelab/workbuddy2api:latest}
    container_name: workbuddy2api
    restart: unless-stopped
    environment:
      - TZ=Asia/Shanghai
    ports:
      - "127.0.0.1:7863:7863"
    volumes:
      - ./auths:/app/auths
      - ./data:/app/data
      - ./config.json:/app/config.json:ro
```

使用时请注意以下几点。

- 镜像里**不带**真实配置（只有 `config.example.json`），`config.json` 必须自己挂；
  首次使用可从发布包的 `upstream/config.example.json` 复制一份再改。
- 镜像是**多架构**（amd64 / arm64），与管理端镜像一致。
- 用镜像之后，上游就**不再由面板的一键更新维护**（那条路同步源码并
  `docker compose up -d --build`）：升级上游 = 改 `image:` 的版本号 +
  `docker compose up -d`。面板「全部更新」里针对上游源码的那一步对镜像部署无效，
  这是预期行为。
- 镜像自带 `dev.workbuddy.upstream-id` label，面板读运行中容器的这个 label 判断
  「镜像部署且与本次发布同源」，同源时不会提示「随包上游与本机不一致」。读不到
  label 的旧镜像（≤ 2.8.2）仍按部署目录的 `.upstream-id` 判定，行为不变。

### 代理线路与配置挂载

上例把 `config.json` 单独挂给上游。管理端保存线路时用新文件原子替换旧文件，容器
可能仍指向旧文件。典型现象是「设置 → 代理」测试通过，聊天却持续报
`503 no_healthy_account`，且上游日志提示「没有配置任何线路」或找不到绑定的线路。

在**管理端**通过 `WB2API_CONFIG_MOUNT` 指明**上游容器**的挂载方式（#594）。
此变量只影响保存线路后的处理，不更改卷挂载，也不授予 Docker 权限。
如果管理端也在容器里，请给管理端挂载可写的配置目录。只挂一个文件会妨碍
原子替换，表现为保存时就报错，重启上游无法解决写入失败。

| 值 | 适用情况 | 保存线路表后 |
|---|---|---|
| `auto`（默认） | 上游用 Docker，管理端可执行 `docker inspect` | 根据挂载信息选择下列处理方式。无法确认时提示核对。 |
| `file` | 单独挂载 `config.json`，例如上面的 `./config.json:/app/config.json:ro` | 有权限时合并连续改动，安排重启 `WB2API_CONTAINER` 指定的上游容器。 |
| `directory` | 挂载整个配置目录，例如 `docker-compose.full.yml` 中的 `/conf` | 由配套上游约每 5 秒检查文件变化，不需要挂载 Docker 套接字。 |

已部署的全套 Compose 如果沿用旧文件，可在管理端 `environment` 中补上
`WB2API_CONFIG_MOUNT: directory`。请在下次升级镜像时一起应用，单纯
[重启容器不会更新环境变量](https://docs.docker.com/reference/cli/docker/compose/restart/)。
仅修改代理池策略、批量绑定或自动分配账号，不触发线路表重启。

**保存后仍报错时**，在宿主机查看上游的[实际挂载](https://docs.docker.com/engine/storage/bind-mounts/)。
以下命令使用默认容器名，多个实例请逐一核对。确认读取的是管理端写入的同一个文件，
并排除上游用 `WB2A_PROXIES` 覆盖了文件配置的情况。

```bash
docker inspect --format '{{range .Mounts}}{{println .Source "->" .Destination}}{{end}}' workbuddy2api
```

如果单文件挂载在升级前就已失效，或管理端未能自动重启，请有权限的管理员在宿主机
执行一次 `docker restart workbuddy2api`。仅升级管理端不会重新挂载上游的文件。
到上游日志核对「出口线路已加载」或「出口线路表已热重载」中的线路名，再重试聊天。
使用旧版上游时还需确认它支持[代理线路](../docs/account-proxy-routes.md)。

### 完全不准备上游源码：一条命令起全套

如果这台机器上**不想放任何源码**（NAS / 群晖 / 只想拉镜像的场景），用仓库里的
`docker-compose.full.yml`：管理端与上游各一个容器，都用 GHCR 上的官方镜像。

```bash
# 与 docker-compose.yml 放在同一目录（数据默认落在 ./data）
docker compose -f docker-compose.full.yml up -d
```

它替你省掉了三件事：

| 通常要做的 | 这个文件如何免掉 |
|---|---|
| 准备上游源码目录（`../workbuddy2api`） | 上游跑镜像；管理端的任务脚本由**镜像自带**（构建期从同版本上游镜像取） |
| 手工放一份 `config.json` | 管理端首次启动就地生成（自动写入随机 `api_key`），上游直接读 |
| `chown` 数据目录 / 挂 `docker.sock` | 入口脚本按 `PUID`（默认 `10001`，与上游镜像一致）对齐属主，全程不需要 socket |

数据布局与单根部署一致：

```
./data/
├── manager/         管理端数据库、管理员、日志
└── workbuddy2api/   上游 config.json、auths/、data/
```

四点注意：

- **数据根必须是宿主目录**，不能用命名卷 —— 上游服务挂的是
  `<数据根>/workbuddy2api` 这个子路径，命名卷不支持子路径。
- `7863` **不发布到宿主**，只在 compose 网络内供管理端访问；对外只暴露
  `127.0.0.1:7864`（同样要放在反向代理之后）。
- 用这个文件后，上游升级 = 改 `WB_UPSTREAM_IMAGE` 的版本号再 `up -d`；
  面板「一键更新」里的上游源码同步那一步对镜像部署无效，这是预期行为。
- 默认**不挂 `docker.sock`**。本配置共享整个目录，代理线路表会自动热加载，无需此权限。
  请求日志的「账号回填」依赖 `docker logs`，从面板重启上游容器也需要 Docker 权限。
  如需这些功能，取消 `docker-compose.full.yml` 里
  `docker.sock` 挂载那一行的注释并重建管理端容器
  （`docker compose -f docker-compose.full.yml up -d workbuddy-manager`）；
  入口脚本会自动把 socket 的属组授予业务进程，不必手工填 `DOCKER_GID`。
  未挂载时，请求日志的账号列可能留空，需重启容器的配置变更请在宿主机上操作。

### 桌面端账号切换

默认关闭。普通服务器、未配置的桌面安装和只有 `/dev/null` 占位的容器都不会读写登录态，
账号页也不显示切换按钮或警告。已有桌面路径或挂载会继续生效。此前依靠自动探测的用户需要
明确启用一次。只在信任的管理端启用，切换需要读写桌面端登录凭据。

在桌面端所在主机的项目目录运行 `bash deploy/enable-desktop-switch.sh`。脚本检测已有目录，
把配置写入项目的 `.env`。自定义部署可用 `ENV_FILE=/path/to/.env` 指定服务实际读取的文件。
如需选择另一用户的目录，加上 `--path /path/to/auth` 跳过自动探测。只给某一版本挂载了
现代登录目录时，账号页只在对应版本的账号上显示操作。只指定旧版登录目录时，
管理端不会额外读写服务用户主目录下的登录态。
关闭时运行 `bash deploy/enable-desktop-switch.sh --disable`。如另在服务环境中设置了桌面路径，
也要移除这些变量。启用与关闭都需要让管理端重新加载配置。

- **Docker Compose** 请用原来的 Compose 文件执行 `up -d` 重建管理端容器。手动设置时，
  在 `.env` 中只填写宿主机已有且容器有权读写的 `auth` 目录，具体见下方示例。
- **原生服务（含 OpenRC、systemd）** 请确认服务用户可访问目标目录并在修改后重启管理端。
  手动配置时，5.13.1+ 用 `WB_DESKTOP_CONFIG_DIR` 指向桌面用户主目录，旧版用
  `WB_DESKTOP_AUTH_DIR` 指向 `CodeBuddyExtension/Data/Public/auth`。脚本只改配置，
  如服务启用了目录隔离，还需单独允许访问相应的登录目录。旧版 systemd 安装也可使用
  `sudo bash deploy/install.sh --enable-desktop-switch`。
- **Windows 原生部署** 可使用图形安装器的勾选项或下文的 Windows 配置示例。

```dotenv
# Compose 示例。5.13.1+ 根据安装的版本分别填写
WB_DESKTOP_NEW_AUTH_HOST=/Users/you/.workbuddy/auth
WB_DESKTOP_NEW_AUTH_GLOBAL_HOST=/Users/you/.workbuddy-ai/auth
# 旧版（macOS 示例）
WB_DESKTOP_AUTH_HOST=/Users/you/Library/Application Support/CodeBuddyExtension/Data/Public/auth
```

### 许可

上游为 MIT 许可（版权归原作者）。继续使用、修改、再分发都需保留它的 `LICENSE`
与版权声明 —— 源码目录里那份 `LICENSE` 不要删。

---

## 一、最简单的方式：Release 包 + 一键脚本

新装需要 systemd、Bash、Python 3.11+（含 venv 和 pip）、Docker（含 Compose v2）、curl、tar 和 sha256sum。
请在服务器的 Bash 中整段运行。命令会下载[最新正式版](https://github.com/ithtelab/workbuddy-manager/releases/latest)的通用包，
核对 GitHub 提供的 SHA-256，再解压并执行包内脚本。单独下载 `install.sh` 会缺少 `upstream/` 和前端文件。

```bash
(
  set -euo pipefail
  docker compose version
  tmp=$(mktemp -d)
  trap 'rm -rf -- "$tmp"' EXIT
  cd "$tmp"
  repo=ithtelab/workbuddy-manager
  curl -qfsSL --proto '=https' "https://api.github.com/repos/$repo/releases/latest" -o release.json
  IFS=$' \r' read -r tag sha < <(python3 -I -c '
import json, re, sys
with open("release.json", encoding="utf-8") as f:
    release = json.load(f)
tag = release["tag_name"]
if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
    sys.exit("Invalid release tag")
assets = [a for a in release["assets"] if a["name"] == f"workbuddy-manager-{tag}.tar.gz"]
if len(assets) != 1:
    sys.exit("Expected one release archive")
digest = assets[0].get("digest") or ""
if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
    sys.exit("Missing or invalid SHA-256")
print(tag, digest[7:])
')
  name="workbuddy-manager-$tag"
  curl -qfsSL --proto '=https' "https://github.com/$repo/releases/download/$tag/$name.tar.gz" -o package.tar.gz
  printf '%s  package.tar.gz\n' "$sha" | sha256sum -c -
  tar -xzf package.tar.gz
  cd "$name"
  if [[ ! -f upstream/docker-compose.yml || ! -f web/out/index.html || ! -f deploy/install.sh ]]; then
    echo "Incomplete release" >&2
    exit 1
  fi
  if (( EUID == 0 )); then bash deploy/install.sh; else sudo bash deploy/install.sh; fi
)
```

如果 GitHub API 暂时不可用，可在[发布页](https://github.com/ithtelab/workbuddy-manager/releases/latest)手动下载同版本的 `workbuddy-manager-vX.Y.Z.tar.gz`，用 `sha256sum` 核对该附件的 SHA-256。确认一致后解压，进入解压目录执行 `sudo bash deploy/install.sh`。

脚本会自动完成：

1. 环境预检（Python、Docker 和端口占用情况）。旧脚本最低只检查 Python 3.9，当前项目依赖请使用 3.11 或更高版本。
2. **安装上游 workbuddy2api** —— 使用包内或本地指定的源码、生成随机 `api_key`、
   设置目录属主、构建并启动容器、等待就绪
3. 安装管理端 —— 部署代码、装依赖、注册 systemd 服务
4. 验证两条链路并打印访问地址与初始密码

**全程无需手工编辑任何配置文件。**

---

## 二、通过 git clone 部署

仓库不含配套上游。首次安装请先从对应版本的通用包解压 `upstream/`，并将下方路径换成它的绝对路径。已有上游的用户见第三节。

```bash
git clone https://github.com/ithtelab/workbuddy-manager.git
cd workbuddy-manager

# 需先在 web/ 构建前端（git 仓库不含构建产物）
cd web && npm ci && npm run build:export && cd ..

sudo UPSTREAM_SRC=/path/to/upstream bash deploy/install.sh
```

> 源码构建建议使用 Node.js 22.x 最新补丁版或 24.x。没有 Node.js 时可直接使用 Release 包。

---

## 三、已有 workbuddy2api 的情况

若已自行部署上游，用参数跳过安装，脚本不会改动已有配置与账号：

```bash
sudo bash deploy/install.sh --skip-upstream
```

也可用环境变量指定自定义路径与端口：

```bash
sudo APP_DIR=/opt/wbm \
     UPSTREAM_DIR=/srv/workbuddy2api \
     MANAGER_PORT=7864 UPSTREAM_PORT=7863 \
     bash deploy/install.sh
```

| 变量 | 默认值 | 说明 |
|---|---|---|
| `APP_DIR` | `/opt/workbuddy-manager` | 管理端目录 |
| `UPSTREAM_DIR` | `/opt/workbuddy2api` | 上游目录 |
| `MANAGER_PORT` | `7864` | 管理端端口 |
| `UPSTREAM_PORT` | `7863` | 上游端口 |
| `PY` | `/usr/bin/python3` | Python 解释器路径 |

### 上游由 systemd 托管（非 docker）

上游直接以二进制运行、由 systemd 管理时，在管理端 `.env` 里写明，否则「清除冷却 /
设定冷却 / 重启上游」会因为找不到 docker 而失败：

```dotenv
WB2API_MODE=systemd
WB2API_SERVICE=workbuddy2api   # 上游的 unit 名，按实际填写
```

管理端服务账号（install.sh 默认 `workbuddy`）不是 root 时，需要允许它启停这一个
unit、并读取它的日志：

```bash
sudo tee /etc/polkit-1/rules.d/49-workbuddy2api.rules >/dev/null <<'POLKIT'
polkit.addRule(function(action, subject) {
    if (action.id == "org.freedesktop.systemd1.manage-units" &&
        subject.user == "workbuddy" &&
        action.lookup("unit") == "workbuddy2api.service") {
        return polkit.Result.YES;
    }
});
POLKIT
sudo usermod -aG systemd-journal workbuddy
sudo systemctl restart workbuddy-web
```

只是 `11102` 误判造成的模型限流，或面板设的强制冷却，开启上游 `admin.enabled`
（「设置 → 上游」）后会在线清除，不需要上面的授权，也不会重启上游。

---

## 四、部署后

### 1. 获取登录密码

脚本会在末尾打印；也可随时查看：

```bash
journalctl -u workbuddy-web | grep -A3 '初始管理员'
```

默认用户 `admin`。**请登录后立即在「设置 → 管理用户」中修改密码。**

### 2. 添加账号

浏览器打开管理端 → 「账号」页 → 「添加账号」→ 用微信 / QQ 扫码。

授权成功后会自动签到、落盘并重载上游，无需手工操作。
（上游的扫码是交互式的，因此无法在脚本里自动化，必须由你扫码一次。）

### 3. 配置 HTTPS 反向代理

公网访问**务必**走 HTTPS，否则会话 Cookie 与密码可被窃听。

**1Panel**：网站 → 创建反向代理 → 目标 `http://127.0.0.1:7864`
→ 申请 Let's Encrypt 证书 → 开启强制 HTTPS。

**Nginx**（手工）：

```nginx
server {
    listen 443 ssl http2;
    server_name wb.example.com;

    ssl_certificate     /path/fullchain.pem;
    ssl_certificate_key /path/privkey.pem;

    client_max_body_size 16m;   # 需大于管理端 8 MiB 的网关请求体上限

    location / {
        proxy_pass http://127.0.0.1:7864;
        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;   # 必须：真实 IP 来源
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_http_version 1.1;
        proxy_set_header Upgrade    $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 300s;    # 流式对话需较长超时
    }
}
```

> `X-Real-IP` 是管理端判定真实来源 IP 的**首选依据**（`X-Forwarded-For`
> 首段可被客户端伪造）。若前面还叠了 CDN，请把服务端
> `WB_TRUSTED_PROXY_HOPS` 设为 CDN + 反代的层数。

#### 前面是 Cloudflare（或任何 CDN）时**必须**再配一步

只把 `X-Real-IP` 设成 `$remote_addr` 在 CF 后面是不够的：请求经过 CDN 时
`$remote_addr` 是**边缘节点**的地址（`162.159.x` / `172.68.x` …），于是应用侧的
全局 IP 白/黑名单、登录失败锁定、密钥 IP 白名单、审计日志全部按「CDN 的 IP」
记账 —— 所有用户看起来都是同一个来源，IP 类管控既拦不准也锁不准（实测线上：
`request_logs` 访问量前几名全是 CF 网段，单条 1.8 万次）。要用 nginx 自带的
`realip` 模块从 `CF-Connecting-IP` 还原真实来源：

```bash
{
  curl -fsS https://www.cloudflare.com/ips-v4
  curl -fsS https://www.cloudflare.com/ips-v6
  echo
  echo 'real_ip_header CF-Connecting-IP;'
  echo 'real_ip_recursive on;'
} | sed -E '/^[0-9a-fA-F:.]+\/[0-9]+$/ { s/^/set_real_ip_from /; s/$/;/ }' \
  | sudo tee /etc/nginx/conf.d/cloudflare-realip.conf

sudo nginx -t && sudo systemctl reload nginx
```

这个文件由 `nginx.conf` 里 `http {}` 中的 `include conf.d/*.conf` 加载，对所有
站点生效。要点：

- **`set_real_ip_from` 必须限定为 CDN 网段**。绕过 CDN 直连源站的请求，TCP
  对端不匹配这些网段，伪造的 `CF-Connecting-IP` 就不会被采信。
- CF 网段会变（官方列表会增减），建议把上面那段放进 cron（例如每月一次）后
  跟 `nginx -t && systemctl reload nginx`，别只跑一次就忘了。
- 应用侧**不用改**：`X-Real-IP` 仍由 nginx 覆盖成 `$remote_addr`，此时它已是
  真实客户端 IP；`WB_TRUSTED_PROXY_HOPS` 也不必上调 —— 那是给「直接采信
  `X-Forwarded-For`」的场景算层数用的。

验证：`sudo tail -1 /var/log/nginx/access.log` 的第一列应是真实客户端 IP；
或者不带密钥请求一次 `/v1/usage`（会返回 401），管理端「安全 → IP 访问日志」
里新增那条的来源 IP 应是你的公网 IP，而不是 CF 网段。

### 4. 子路径部署（可选）

如果域名根路径已被别的站点占用（例如 `https://example.com/` 是另一个系统），
管理端可以挂在子路径下，例如 `https://example.com/workbuddy-manager/`。

需要**两处**同时配置，缺一不可。

**① 把前缀交给前端构建**

宿主机 / 源码部署：

```bash
cd /opt/workbuddy-manager/web
NEXT_PUBLIC_BASE_PATH=/workbuddy-manager npm run build:export
```

容器部署时前端是**在镜像构建阶段**编译的（宿主机上没有 `web/out`），所以前缀要传给
构建而不是运行时：

```bash
docker compose build --build-arg BASE_PATH=/workbuddy-manager
docker compose up -d
```

也可以直接写进 `docker-compose.yml` 的 `build.args.BASE_PATH`（留空 = 根路径部署，与
改动前一致）。

**② 后端与反代对齐前缀**

加到 **systemd unit 的 `Environment=`** 里（容器部署则把 compose 的 `environment:` 里
那行 `WB_BASE_PATH` 取消注释），取值与上面完全一致：

```
WB_BASE_PATH=/workbuddy-manager
```

> **这一项（`WB_BASE_PATH`）别写在 `.env` 里**：它在构建期与前缀绑定，必须落在
> systemd 的 `Environment=` / compose 的 `environment:` 这类**显式变量**里，
> 症状很隐蔽 —— 配置看起来加了，但前缀没被剥掉，表现为「页面能打开、接口全 404」，
> 容易误判成反代写错了。
>
> 其余可选项（出口代理 `WB_HTTP_PROXY`、更新代理 `WB_UPDATE_PROXY`、GitHub 镜像
> `WB_GITHUB_MIRROR`、新账号默认线路
> `WB_DEFAULT_ACCOUNT_PROXY` 等）**写进安装目录的 `.env` 即可**：容器部署由 compose 的
> `${}` 取过去，systemd 部署由单元里的 `EnvironmentFile=` 读进来，Windows 原生由
> 启动脚本交给面板（`uvicorn --env-file .env`）。

**③ 反向代理：两种 `proxy_pass` 写法都可以**

带尾斜杠（反代自己把前缀剥掉）：

```nginx
location /workbuddy-manager/ {
    proxy_pass http://127.0.0.1:7864/;   # 末尾这个 / 就是「剥掉前缀」
    proxy_set_header Host              $host;
    proxy_set_header X-Real-IP         $remote_addr;
    proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_http_version 1.1;
    proxy_set_header Upgrade    $http_upgrade;
    proxy_set_header Connection "upgrade";
    proxy_read_timeout 300s;
}
```

不带尾斜杠（反代原样转发，前缀由服务端自己剥掉）：

```nginx
location /workbuddy-manager/ {
    proxy_pass http://127.0.0.1:7864;    # 没有尾斜杠：请求带着前缀进来
    ...同样那几个 header 与超时...
}
```

> 第二种写法值得单独说明：**面板类工具（如 1Panel）新建反向代理时，界面拼出来的
> `proxy_pass` 常常是不带尾斜杠的那种**，而手写配置的人也很容易漏掉那个 `/`。
> 两种都能用的意义是——不必先搞清楚「该不该带尾斜杠」才能配通。

> 网关（`/v1`）会一起挂到前缀下：接入地址是
> `https://example.com/workbuddy-manager/v1`。密钥页展示的地址会自动带上前缀。

> 症状好认：页面能打开，但随即跳到域名根的 `/login` 并 404 —— 根路径属于另一个
> 站点，自然没有这个路由。这说明 ① 或 ② 漏了一个：前缀只在前端和后端**都**知道
> 的情况下才成立。

### 5. 加固建议

- 用防火墙或安全组只放行 `22 / 80 / 443`；`7863`、`7864` 保持仅本机
- 可在 1Panel 为站点配置 IP 白名单，或叠加 Cloudflare Access
- 定期轮换管理端密码与网关密钥

---

## 四·五、后续更新

部署后有两种更新方式，**都不需要重新执行安装脚本**。（下面两条都是按**宿主安装**
写的；容器部署请看本节末尾的「容器（Docker Compose）部署的更新」。）

### 方式一：网页一键更新（推荐）

登录后进入 **设置 → 系统更新**，选择：

| 模式 | 作用 | 适用场景 |
|---|---|---|
| **全部更新** | 上游 + 管理端 | 管理端可操作 Docker 且负责维护上游源码 |
| **仅管理端** | 更新控制台 | 管理功能升级，或使用自管的原生上游 |

使用 Docker 上游时，即使选择「仅管理端」，更新器检测到随包上游有变化或本机
缺少上游标记，仍可能同步源码并重建容器。需要保留自管上游时，在管理端环境中设置
`WB_SYNC_UPSTREAM=0` 并选择「仅管理端」。新版更新器在 `WB2API_MODE=native`
或 `systemd` 时会保留自管上游，请自行维护上游二进制。

更新在后台执行，页面实时显示进度与日志；期间服务可能短暂重启
（页面会自动重连）。**账号授权、上游配置、密钥与日志数据都会保留。**

> **低配机器的更新注意（#526）**：部署本身 1 核 1G 可用，但「全部更新 / 仅上游」
> 会在本机编译上游，属于磁盘 IO 密集型操作。建议 **2 核 2G + SSD**，并尽量在低峰
> 执行；1.7G 内存 / 普通云盘在业务繁忙时可能被构建 IO 打满（SSH 也会卡）。
> 这类机器建议改用**镜像模式**：更新只需拉取新镜像，不在本机编译。更新器会在
> 内存/磁盘偏低、或当前磁盘 IO 等待偏高时打印警告，但不会替你自动中止。
> 若重建中途失败（被打断、磁盘写满、整机失去响应），上游标识会保持旧值，界面会
> 继续提示「随包上游与本机不一致」——按日志里的原因处理完重试更新即可，重试时
> 会重新构建容器。
>
> 上游更新会自动把端口绑定重新收敛为 `127.0.0.1`，避免上游仓库里的
> `7863:7863` 覆盖本项目的安全基线。

### 方式二：命令行

```bash
cd /opt/workbuddy-manager
sudo /opt/workbuddy-manager/venv/bin/python deploy/update.py --target both
```

`--target` 取值为 `manager` / `upstream` / `both`。原生上游只支持更新管理端。
独立脚本不自动读取管理端的 `.env`，请在原服务的运行环境中明确设置 `WB2API_MODE`。
下例适用于从发布包安装的管理端和 `native` 上游。自管的 systemd 上游请改用
`WB2API_MODE=systemd`。若未找到 `server/deploy/update.py`，可使用根目录的
`deploy/update.py`。

```bash
cd /opt/workbuddy-manager
WB2API_MODE=native WB_SYNC_UPSTREAM=0 ./venv/bin/python server/deploy/update.py --target manager
```

### 宿主机上的管理端重启

`WB_RUN_MODE` 控制管理端更新后如何重启。`auto`（默认）先识别容器，`host`
指定在宿主机运行。两者在宿主机上均会识别运行中的 systemd 或已配置的 OpenRC。
也可以设 `WB_RUN_MODE=systemd` 或 `WB_RUN_MODE=openrc` 指定服务管理器。

- systemd 默认重启 `workbuddy-web`。
- [OpenRC](https://docs.alpinelinux.org/openrc.html) 需要可用的 `rc-service`。
  更新器依次查找可执行的 `/etc/init.d/workbuddy-manager` 和 `/etc/init.d/workbuddy-web`。
  已有的 Alpine 部署可直接使用自己的服务脚本。
- 使用其他服务名时，请设置 `WB_SERVICE_NAME`，只填管理端服务名。上游仍按
  `WB2API_MODE` 单独管理。

**首次从 v2.13.1 或更早版本升级**时，执行重启的仍是旧更新器。自管上游请先设
`WB_SYNC_UPSTREAM=0`，选择「仅管理端」。如果日志确认管理端文件已替换，最后
仅因找不到 `systemctl` 报错（返回 127），请在宿主机以有权限的账号手动重启
管理端。以下命令适用于服务名为 `workbuddy-manager` 的 OpenRC 部署（#595）。

```bash
rc-service workbuddy-manager restart
rc-service workbuddy-manager status
```

重新打开面板，在「设置 → 系统更新」确认运行版本。面板下次更新会优先使用随
`server/` 替换的 `server/deploy/update.py`。设置了 `WB_SYNC_DEPLOY=0` 时，
根目录的 `deploy/update.py` 仍可能是旧版。

新版更新器在文件已替换、仍需手动重启时会提示管理员，命令行返回 `2`。
请核对服务名和重启权限，按提示重启并确认运行版本。如果下载、依赖安装或
文件替换阶段失败，请先排除对应错误。

### 国内网络：用镜像加速更新

直连 GitHub 超时、发布包下载卡在 0% 时，可以填一个 GitHub 加速服务的基址
（issue #216）。两种填法，任选其一：

```bash
# ① 面板：设置 → 系统更新 → GitHub 镜像加速，填 https://gh-proxy.com/
# ② 命令行 / .env（面板里没填时生效）
WB_GITHUB_MIRROR=https://gh-proxy.com/
```

版本检测与发布包下载都会**先走镜像、失败自动回退直连**，所以镜像临时不可用也
不会把更新卡死。程序会自动拼成 `https://gh-proxy.com/https://github.com/...`
这种「基址 + 完整原始地址」的形式，不用自己拼。

> **镜像会把请求转给第三方**，因此走镜像时**不会发送 GitHub Token**。下载公开
> 仓库的 Release 本身不需要认证；如果你配镜像的目的是绕开 API 限流，请注意这条
> 路径用的是镜像自己的配额。不放心的话，用 `WB_UPDATE_PROXY` 配一个自己能控制的
> 代理，效果类似且流量不经过第三方。
>
> 加速服务的可用性由服务方决定。换了服务只要改基址即可（`gh-proxy.org` 是同一家
> 的另一个域名）；留空 = 全部直连。

### 容器（Docker Compose）部署的更新

上面两种方式都是按宿主安装写的（方式二用的是宿主上的 venv）。容器部署用面板里的
「一键更新」即可；想在容器里跑命令行也行：

```bash
docker compose exec -u app workbuddy-manager python /app/deploy/update.py --target both
```

> `-u app` 不能省。容器入口会先以 root 对齐挂载目录属主、再降权运行，但
> `docker compose exec` **不走入口脚本**，不加这个参数就是 root shell ——
> 用它改出来的文件属主是 root，之后面板以 `app` 身份更新时会写不进去。

> 这条命令结束时**会按设计终止容器**（更新进程发信号给 PID 1，再由 compose 的
> `restart: unless-stopped` 用新代码拉起），所以 `exec` 会跟着断开 —— 这是正常的。

**更新的代码落在哪**（决定了什么操作会让它「退回旧版」）：

| 内容 | 位置 | `docker restart` | 重建容器（`up -d --build`） |
|---|---|---|---|
| 管理端代码 | 容器可写层 `/app/server`、`/app/web/out` | 保留 | **退回镜像里的版本** |
| 更新时新装的依赖 | `/app/.local`（`PYTHONUSERBASE`） | 保留 | **丢失** |
| 数据库 / 日志 / 配置 | 宿主 `./data`（bind mount） | 保留 | 保留 |

所以**更新之后不要对管理端执行 `docker compose up -d`** —— 那会用镜像里的旧代码
重建容器。要重启用 `docker restart workbuddy-manager`；要升级镜像本身，走下面这步。

#### 一次性：离线更新（也是「更新后打不开面板」的救法）

**更新器本身也在被更新的代码里** —— 这一版跑的仍是上一版的更新逻辑。所以这两种
情况必须用发布包重建镜像，面板里的按钮帮不上忙：

- 更新后管理端起不来（例如新版本引入了新依赖，而容器里装不上）；
- 你要升级的是**镜像本身**（Dockerfile / compose / 基础依赖有变化）。

```bash
# 在部署目录（有 docker-compose.yml 的地方）
tar xzf workbuddy-manager-vX.Y.Z.tar.gz
cd workbuddy-manager-vX.Y.Z
docker compose up -d --build workbuddy-manager
```

发布包里带 `Dockerfile`、`docker-compose.yml`、`server/`、`web/out/` 与 `upstream/`，
所以这一步既能救砖、也能把镜像升到最新。`./data` 与 `../workbuddy2api` 都是挂载卷，
不会被覆盖。

#### 容器内操作 docker（账号回填 / 更新上游 / 重载配置）

**默认不挂 docker.sock**：挂上它等于把宿主 root 权限交给管理端容器（`docker run -v /:/host`
即可拿到宿主文件系统），这不该是默认状态。需要「请求日志的账号回填（读上游日志）/
保存设置后自动重载上游容器 / 一键更新上游」这些界面功能时，再显式开启：

1. 在所用 compose 文件（`docker-compose.yml` 或 `docker-compose.full.yml`）里，
   取消 `docker.sock` 挂载那一行的注释；
2. 重建管理端容器：

```bash
docker compose up -d workbuddy-manager
# 用全套部署时：
docker compose -f docker-compose.full.yml up -d workbuddy-manager
```

容器入口脚本在降权前会自动读取 `/var/run/docker.sock` 的属组并授予业务进程，
**不必手工填 `DOCKER_GID`**。如果你想显式使用 `group_add`，取消 compose 里对应
注释并把宿主 socket 的真实 GID 写进 `.env`：

```bash
echo "DOCKER_GID=$(stat -c '%g' /var/run/docker.sock)" >> .env
```

不挂 socket 时相关功能会如实降级：更新上游会提示到宿主机执行
`docker compose ...`，账号回填的诊断会给出上述开启步骤，不会静默失败。

---

## 五、目录与端口

```
管理端   /opt/workbuddy-manager         :7864   仅监听 127.0.0.1（公网访问走反向代理）
  ├─ server/        后端代码
  ├─ web/out/       前端静态产物
  ├─ data/          SQLite、users.json（含会话密钥）
  └─ venv/          Python 虚拟环境

上游     /opt/workbuddy2api             :7863   仅本机（安装脚本把端口映射绑到 127.0.0.1）
  ├─ auths/         账号授权文件（每个账号一个 JSON）
  ├─ data/state.json 账号池状态
  └─ config.json    上游配置（含 api_key）
```

---

## 六、常用运维命令

```bash
# 日志
journalctl -u workbuddy-web -f                    # 管理端
cd /opt/workbuddy2api && docker compose logs -f   # 上游

# 重启
systemctl restart workbuddy-web
cd /opt/workbuddy2api && docker compose restart

# 状态
systemctl status workbuddy-web
curl -s http://127.0.0.1:7864/healthz             # 含上游连通性

# 升级
cd /opt/workbuddy-manager && git pull              # 管理端代码
cd /opt/workbuddy2api && git pull && docker compose up -d --build  # 上游
```

---

## 七、卸载

```bash
systemctl disable --now workbuddy-web
rm -f /etc/systemd/system/workbuddy-web.service && systemctl daemon-reload
rm -rf /opt/workbuddy-manager

cd /opt/workbuddy2api && docker compose down
rm -rf /opt/workbuddy2api        # 注意：会删除账号授权文件
```

---

## 八、常见问题

**Q：脚本提示「未检测到 Docker」**
上游只提供 Docker 部署方式。请先安装 Docker 与 compose 插件，或用
`--skip-upstream` 跳过并自行部署上游。

**Q：管理端显示「反代上游不可用」**
上游容器未运行或端口不通。检查：

```bash
cd /opt/workbuddy2api && docker compose ps
curl -s http://127.0.0.1:7863/healthz
```

**Q：account 目录权限报错（Permission denied）**
容器内以 uid 10001 运行，宿主机目录需归属该 uid：

```bash
chown -R 10001:10001 /opt/workbuddy2api/auths /opt/workbuddy2api/data
```

若管理端跑在宿主机（systemd）而**不是**容器里，建议再给 `auths` 打开 setgid
并把属组对齐服务账号。这样容器里新建的账号文件继承同一个属组，管理端重登时
写回也不会因为「改不到别的组」被拒：

```bash
chgrp -R workbuddy /opt/workbuddy2api/auths
chmod g+s /opt/workbuddy2api/auths
```

**Q：容器反复重启，日志报 `unable to open database file` / 「目录不可写：/app/data」**

这是**权限**问题，不是数据库坏了，也不是路径配错。管理端容器以非 root 用户运行
（镜像里的 `app`，默认 uid 10001），而 compose 默认把宿主 `./data` bind mount 到
`/app/data` —— 这个目录的属主由宿主机决定，Docker 首次自动创建时归 `root`，
容器内的 10001 写不进去，SQLite 连库文件都建不了，启动即失败；配合
`restart: unless-stopped` 就表现为一直重启、页面打不开。

在 docker-compose.yml 所在目录确认一下：

```bash
ls -ld ./data     # drwxr-xr-x root root → 中招
```

**修法一（本版默认行为，什么都不用做）**：镜像入口会探测挂载目录的实际属主，
把容器内用户的 uid/gid 改成它，再对齐属主、降权运行 —— 群晖 / 极空间 / Unraid
这类图形界面设备不用开 SSH。日志里会有一行：

```
[entrypoint] 修正 /app/data 属主 → 1026:100
```

需要固定身份时在 `.env` 里填 `PUID` / `PGID`（值取 `stat -c '%u' ./data` 与
`stat -c '%g' ./data`；留空即自动探测）。填 `0` 不会生效：探测到 root 会回落
10001，业务进程始终不以 root 运行。想关掉这段逻辑（自己用 `user:` 接管容器
身份）就设 `WB_FIX_OWNERSHIP=0`。

**修法二（老镜像，或已设 `WB_FIX_OWNERSHIP=0`）**：只改权限，不动配置，也不用
重建容器：

```bash
sudo chown -R 10001:10001 ./data
docker restart workbuddy-manager
```

> 只 `restart`，不要 `docker compose up -d`：后者会用镜像里的代码重建容器，
> 之前通过面板「一键更新」装进容器的新代码会退回旧版（见上表）。

**修法三（NFS / SMB 上改不了属主）**：换成命名卷。命名卷首次
创建时会继承镜像内 `/app/data` 的属主（10001），不需要 chown。

- 新版 compose（挂载行是 `${WB_DATA_VOLUME:-./data}:/app/data`）：在 compose
  同目录的 `.env` 里加一行 `WB_DATA_VOLUME=wb-manager-data`，再
  `docker compose up -d`。
- 旧版 compose（挂载行是 `- ./data:/app/data`）：把整行改成
  `- wb-manager-data:/app/data`，并在文件末尾加：

  ```yaml
  volumes:
    wb-manager-data:
  ```

  然后 `docker compose up -d --force-recreate workbuddy-manager`。

切过去之后数据库不再落在宿主 `./data`，取备份用
`docker compose cp workbuddy-manager:/app/data/manager.db ./manager.db`。
首次启动就失败时 `./data` 是空的，直接切即可；若里面已有数据，先用
`cp -a ./data/ ./data.bak/` 留一份再操作。

**Q：容器日志太多 / 启动失败看不到原因**

逐请求的 access log 默认关掉了 —— 健康检查每 30 秒一次、前端不断轮询，全打出来
只会把有用的信息淹掉。请求记录没丢：界面「请求日志」记谁、何时、哪个账号、多少
token，「IP 访问日志」记谁被拦、为什么，都能按条件过滤。要临时看原始请求行，
在 `.env` 里设 `WB_ACCESS_LOG=1` 再重启。

启动失败时现在只打印一段精简说明：醒目的失败标题、根因与修法（逐字保留）、以及
出错位置。框架内部那些重复几十层的调用栈不会再出现。需要连项目自身的栈帧一起
看时保持 `WB_STARTUP_FAILURE_STACK=1`（默认），日志空间特别紧才设 0。

```bash
docker compose logs workbuddy-manager --tail=80     # 看最近的日志
```

**Q：首次构建上游很慢**
上游是 Go 项目，首次 `docker compose up --build` 需拉取基础镜像并编译，
视网络情况可能需要几分钟，属正常现象。不想本地编译就把 compose 的 `build: .`
换成预构建镜像（见「〇、上游源码从哪来 → 直接用预构建的上游镜像」）。

**Q：构建管理端镜像失败 / 启动后打开页面显示 ERR_CONNECTION_REFUSED**

先确认容器到底有没有起来——「端口拒绝连接」几乎都是**镜像没构建成功**，
而不是服务本身的问题：

```bash
docker compose ps        # 没有 workbuddy-manager 这一行 = 容器没起来
docker compose build     # 重新构建，看真正的报错
```

构建在国内网络下最常见的失败点是**软件源/依赖源不可达**，典型报错：

```
fetch https://dl-cdn.alpinelinux.org/... 502 Bad Gateway
SSL: UNEXPECTED_EOF_WHILE_READING        # pip 拉 PyPI 时
```

镜像基于 `python:3.12-alpine`。官方源（`dl-cdn.alpinelinux.org` / `pypi.org`）
走国际 CDN，国内偶有卡顿或 502。Dockerfile 内置了一次**自动降级**（pip 官方源
失败后改用清华镜像重试），所以通常能自己建成功；想直接跳过等待，显式指定镜像源：

```bash
docker compose build \
  --build-arg ALPINE_MIRROR=mirrors.aliyun.com \
  --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple

docker compose up -d
```

`ALPINE_MIRROR` 是现在的参数名；老版本用的 `DEBIAN_MIRROR` 仍保留兼容（同样填
`mirrors.aliyun.com` 即可）。也可以把值写进 `docker-compose.yml` 的 `build.args`，
之后 `up --build` 就不必再带参数。
可选镜像：`mirrors.aliyun.com` / `mirrors.tuna.tsinghua.edu.cn` / `mirrors.ustc.edu.cn`。

**Q：扫码后账号没出现**
检查上游日志与账号文件：

```bash
docker compose -f /opt/workbuddy2api/docker-compose.yml logs --tail 50
ls -l /opt/workbuddy2api/auths/
```

**Q：打开 `http://127.0.0.1:7863` 显示「404 page not found」，是不是装坏了？**

**不是，这是正常现象。** 7863 是**上游网关 workbuddy2api**，它是一个**纯 API 服务，
本身没有网页界面**——上游的定位就是「网关核心保持精简，不内嵌 Web 管理面板」，
因此根路径没有任何页面，访问任意非接口路径都会返回 Go 默认的 `404 page not found`。

两个端口的分工：

| 地址 | 是什么 | 怎么用 |
|---|---|---|
| `127.0.0.1:7864` | **WorkBuddy Manager（本管理端）** | 用浏览器打开，账号 / 密钥 / 日志 / 设置都在这里 |
| `127.0.0.1:7863` | 上游网关（workbuddy2api） | 只提供接口，用命令行或下游客户端调用 |

上游真正提供的接口只有这四个：

```bash
# 健康检查（无需鉴权）：healthy / total 即为账号数
curl -s http://127.0.0.1:7863/healthz

# 账号池状态（需带 api_key，脚本部署时由 install.sh 生成）
curl -s -H "Authorization: Bearer <api_key>" http://127.0.0.1:7863/status

# 可用模型
curl -s -H "Authorization: Bearer <api_key>" http://127.0.0.1:7863/v1/models

# 对话补全（OpenAI 兼容，下游客户端用这个）
POST http://127.0.0.1:7863/v1/chat/completions
```

`api_key` 在上游的 `config.json` 里：

```bash
grep api_key /opt/workbuddy2api/config.json
```

> **想看上游状态的话，不需要开 7863**：管理端已经把它可视化了——
> 「仪表盘 → 反代上游」显示连接状态、健康 / 冷却 / 禁用账号数与粘性会话；
> 「设置 → 上游配置 → 服务信息」显示上游地址与接入密钥（已隐藏）。
> 这正是本管理端存在的意义：把上游的命令行能力变成看得见的界面。

> **顺带一提（安全）**：管理端默认只绑 `127.0.0.1:7864`，而上游默认监听
> `0.0.0.0:7863`——也就是**公网可直接访问上游端口**（仍需 api_key，但少一层
> 暴露少一类风险）。
>
> 想收紧的话，**别直接照抄「改成 127.0.0.1」**：上游能不能只绑回环，取决于
> 管理端怎么连它。
>
> - 管理端**跑在宿主机**（systemd 部署，连 `127.0.0.1:7863`）：可以绑回环。
> - 管理端**跑在容器里**（compose 部署，连 `host.docker.internal:7863`）：
>   这个地址并非回环，绑回环后**可能连不上上游**。实测 Docker Desktop
>   （Windows / macOS）会把 `host.docker.internal` 转发到宿主回环、连得上；
>   而 Linux 上容器访问宿主回环通常**不通**。
>
> 一键更新会自动处理这个差异：检测到 `WB2API_BASE` 用的是
> `host.docker.internal` 时，把上游端口绑到宿主网桥地址（如 `172.17.0.1`），
> 容器可达且不对公网开放；Docker Desktop 仍用 `127.0.0.1`。要指定别的地址
> （例如只绑内网网卡），在管理端环境变量里设 `WB_UPSTREAM_BIND=192.168.1.10`
> 后重新执行一次更新。
>
> 更可靠的做法有两条，按你的部署形态选：
>
> **① 让两个容器进同一个 Docker 网络（推荐，最干净）**
> 这样管理端用**服务名**直连上游，上游**根本不需要对外发布端口**：
>
> ```yaml
> # 管理端 compose：把上游地址写成服务名
> WB2API_BASE: http://workbuddy2api:7863
> ```
>
> 然后删掉上游 compose 里的 `ports: ["7863:7863"]`（或改成
> `"127.0.0.1:7863:7863"` 只留给宿主调试）。本仓库 compose 里
> 已经把这个地址作为推荐值写在注释里了。
>
> **② 只绑到内网网卡**
> 把上游的端口映射从 `"7863:7863"` 改成 `"<服务器内网IP>:7863:7863"`，
> 公网访问不到，而管理端仍连得上。
>
> ⚠️ 别指望用 `ufw deny 7863` 之类的**宿主机防火墙规则**去挡：Docker 发布端口
> 走的是 iptables 的 `DOCKER` 链，会绕过 ufw 的 `INPUT` 规则，看着配了实际没生效。
>
> 无论用哪种方式，改完都回管理端「仪表盘 → 反代上游」确认仍是「正常」——
> 别只看端口在监听。

**Q：公网访问点「添加账号」二维码加载不出来**
管理端需要访问腾讯接口生成授权链接，请确认服务器可访问外网。

---

## 附：Windows 原生部署（无需 Docker）

前提：`workbuddy2api` 已在本机运行，并有可用的启停脚本与文件日志。

```powershell
git clone https://github.com/ithtelab/workbuddy-manager.git
cd workbuddy-manager
Copy-Item .env.example .env
```

在 `.env` 中至少设置以下项目（Windows 路径建议使用 `/`）：

```dotenv
WB_MANAGER_HOST=127.0.0.1
WB_SECURE_COOKIE=false
WB2API_MODE=native
WB_UPSTREAM_DIR=C:/path/to/workbuddy2api
WB_AUTH_DIR=C:/path/to/workbuddy2api/auths
WB_UPSTREAM_CONFIG=C:/path/to/workbuddy2api/config.json
WB2API_START_SCRIPT=C:/path/to/workbuddy2api/start-workbuddy2api.cmd
WB2API_STOP_SCRIPT=C:/path/to/workbuddy2api/stop-workbuddy2api.cmd
WB2API_LOG_FILE=C:/path/to/workbuddy2api/data/server.err.log
```

**桌面端账号切换默认关闭。** 图形安装器仅在勾选「启用 WorkBuddy 桌面端账号切换」后
检查目录，覆盖安装保留原有配置。手动启用时按版本在 `.env` 中设置相应路径。

```dotenv
# 5.13.1+，指向包含 .workbuddy 或 .workbuddy-ai 的用户目录
WB_DESKTOP_CONFIG_DIR=C:/Users/<you>
# 旧版
WB_DESKTOP_AUTH_DIR=C:/Users/<you>/AppData/Local/CodeBuddyExtension/Data/Public/auth
```

关闭时移除对应配置。变更后请重启管理端。未配置时，即使本机安装了桌面端也不会访问登录态。

> **两路日志别配混**：上游把日志分成两路，面板也分别读取，所以「某个页面没数据」
> 先看是不是指错了变量：
>
> | 变量 | 内容 | 谁在读 | 默认 |
> | --- | --- | --- | --- |
> | `WB2API_CHAT_LOG_FILE` | **逐单对话行**（每请求一行：账号、模型、TTFB、tok） | 账号回填、请求日志的账号列 | `data/server.out.log` |
> | `WB2API_LOG_FILE` | 业务/任务日志（Go `log` → stderr） | 「任务记录」页 | `data/server.err.log` |
>
> 原生启动脚本用 `>>` 把 stdout/stderr 分别重定向到这两个文件；容器部署里两路都进
> `docker logs`，不落文件。所以把 `WB2API_LOG_FILE` 指向某个文件后只在里面找对话行，
> 是找不到的 —— 它在 `WB2API_CHAT_LOG_FILE`。

安装依赖、构建前端并后台启动：

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r server\requirements.txt
Set-Location web
npm ci
npm run build:export
Set-Location ..
powershell -ExecutionPolicy Bypass -File .\windows\service-tools.ps1 start
```

用 `windows\service-tools.ps1 status|restart|stop` 管理后台进程。

> Windows 的启动脚本都在 `windows\` 目录里，**不要把它们挪出去**：脚本按自己所在
> 目录的上一级当项目根（找 `server/`、`web/out`、`.env`、`upstream/`）。双击
> `windows\start.cmd` 前台启动（关窗口即停）、`stop.cmd` 停止、`update.cmd` 一键更新；
> 后台常驻用 `windows\service-tools.ps1 start`。Windows 原生模式支持
保存配置后重启上游及读取上游日志；网页一键更新依赖 Linux/Docker，当前会明确拒绝，
请手动更新代码后重启服务。

> **启停脚本优先用上游自带的**：上游 `workbuddy2api` 2026-09-18 起自带
> `start/stop/status-workbuddy2api.cmd`（PID 文件 + 进程路径校验，不会误杀同名进程），
> 直接把 `WB2API_START_SCRIPT` / `WB2API_STOP_SCRIPT` 指过去即可。若你的上游目录里
> 没有这三个文件（旧版上游），`windows-native/` 下有一对可直接改用的模板。

> **两个约定必须满足**（上游脚本已满足）：启动脚本要**立即返回**（前台运行会让
> 「重启」等到超时才报失败），日志要写到 `WB2API_LOG_FILE`（否则「任务记录」读不到
> 自动任务日志）。细节见 `windows-native/README.md`。
