#!/usr/bin/env bash
# ============================================================
# WorkBuddy Manager 一键部署脚本
#
# 管理端与上游 workbuddy2api（账号池 / OpenAI 兼容接口）作为一个安装单元：
# 上游源码由本项目维护，随管理端 Release 包分发，不再单独 clone 外部仓库。
#
# 用法：
#   sudo bash deploy/install.sh                # 完整安装（含上游）
#   sudo bash deploy/install.sh --skip-upstream  # 已自备 workbuddy2api
#   sudo bash deploy/install.sh --enable-desktop-switch   # 启用 WorkBuddy 桌面端账号切换
#   sudo bash deploy/install.sh --skip-desktop-switch    # 不启用桌面端账号切换（默认）
#   sudo APP_DIR=/opt/custom UPSTREAM_PORT=7980 bash deploy/install.sh  # 指定安装目录和宿主端口
#
# 上游源码从哪来（按优先级）：
#   1) 发布包里自带的 upstream/             官方 Release 已内嵌，离线可装
#   2) UPSTREAM_SRC=<本地目录或 tar.gz>     用你自己那份源码
#   3) 目标目录里已有完整源码               老部署复用
#
# 说明：workbuddy2api 的账号登录（扫码）是交互式的，无法自动化；
#       安装完成后通过本管理端的「添加账号」扫码即可。
#
# 桌面端账号切换（可选）：把账号池里的账号一键切到 WorkBuddy 桌面端登录态。
#   --enable-desktop-switch 时，脚本自动检测当前系统、算出桌面 auth 目录并写入
#   APP_DIR/.env 的 WB_DESKTOP_AUTH_DIR，同时放宽 systemd 的 ProtectHome 以便
#   服务能读写该目录。默认不启用；也可用 WBM_DESKTOP_SWITCH=1/0 环境变量指定。
# ============================================================
set -euo pipefail

# ── 可配置项（均可用环境变量覆盖）─────────────────────────
APP_DIR="${APP_DIR:-/opt/workbuddy-manager}"
UPSTREAM_DIR="${UPSTREAM_DIR:-/opt/workbuddy2api}"
UPSTREAM_SRC="${UPSTREAM_SRC:-}"
REQUESTED_UPSTREAM_PORT="${UPSTREAM_PORT:-}"
REQUESTED_MANAGER_PORT="${MANAGER_PORT:-}"
UPSTREAM_PORT="${UPSTREAM_PORT:-7863}"
MANAGER_PORT="${MANAGER_PORT:-7864}"
PY="${PY:-/usr/bin/python3}"
SKIP_UPSTREAM=0
# 桌面端账号切换：默认关闭；--enable/--skip 参数优先，其次环境变量 WBM_DESKTOP_SWITCH。
DESKTOP_SWITCH="${WBM_DESKTOP_SWITCH:-0}"

for arg in "$@"; do
  case "$arg" in
    --skip-upstream) SKIP_UPSTREAM=1 ;;
    --enable-desktop-switch) DESKTOP_SWITCH=1 ;;
    --skip-desktop-switch) DESKTOP_SWITCH=0 ;;
    -h|--help)
      sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
  esac
done

# ── 输出helpers ───────────────────────────────────────────
info()  { printf '\033[1;34m[·]\033[0m %s\n' "$*"; }
ok()    { printf '\033[1;32m[✓]\033[0m %s\n' "$*"; }
warn()  { printf '\033[1;33m[!]\033[0m %s\n' "$*"; }
die()   { printf '\033[1;31m[✗]\033[0m %s\n' "$*" >&2; exit 1; }
step()  { printf '\n\033[1;36m══ %s\033[0m\n' "$*"; }

valid_port() {
  [[ "$1" =~ ^[1-9][0-9]{0,4}$ ]] && [ "$1" -le 65535 ]
}
for port in "$UPSTREAM_PORT" "$MANAGER_PORT"; do
  valid_port "$port" || die "端口必须是 1 到 65535 的整数"
done

SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# ── 0. 预检 ───────────────────────────────────────────────
step "0/4 环境预检"

[ "$(id -u)" -eq 0 ] || die "请用 root 运行（sudo bash deploy/install.sh）"

# APP_DIR 会被 `chown -R` 交给服务账号（见第 2 步）。指到 /opt、/home 这类
# 公共目录会把无关文件的所有权一起改掉，所以先拒绝明显过宽的路径。
case "$APP_DIR" in
  /|/bin|/boot|/dev|/etc|/home|/lib|/lib64|/media|/mnt|/opt|/proc|/root|/run|/sbin|/srv|/sys|/tmp|/usr|/var)
    die "APP_DIR=${APP_DIR} 太宽（chown -R 会波及整个目录）；请用 /opt/workbuddy-manager 这类专用目录"
    ;;
esac
case "$APP_DIR" in
  /*) ;;
  *) die "APP_DIR 必须是绝对路径（当前 ${APP_DIR}）" ;;
esac
case "$UPSTREAM_DIR" in
  /|/bin|/boot|/dev|/etc|/home|/lib|/lib64|/media|/mnt|/opt|/proc|/root|/run|/sbin|/srv|/sys|/tmp|/usr|/var)
    die "UPSTREAM_DIR=${UPSTREAM_DIR} 太宽（chown -R 会波及整个目录）；请用 /opt/workbuddy2api 这类专用目录"
    ;;
esac
case "$UPSTREAM_DIR" in
  /*) ;;
  *) die "UPSTREAM_DIR 必须是绝对路径（当前 ${UPSTREAM_DIR}）" ;;
esac

command -v "$PY" >/dev/null 2>&1 || die "未找到 python3（$PY）"
PYVER="$("$PY" -c 'import sys;print("%d.%d"%sys.version_info[:2])')"
"$PY" -c 'import sys;sys.exit(0 if sys.version_info>=(3,9) else 1)' \
  || die "Python 版本过低（需 ≥3.9，当前 ${PYVER}）"
ok "Python ${PYVER}"

# 重跑安装或启用桌面切换时，保留本安装目录由脚本生成的端口。
# 只比对固定字段，绝不执行单元或 .env 的内容。重复值、非标准命令和反代地址不推断。
reuse_service_ports() {
  local unit=/etc/systemd/system/workbuddy-web.service
  local manager command args base previous published
  [ -d "$APP_DIR" ] && [ -f "$unit" ] && [ ! -L "$unit" ] || return 0
  [ "$(sed -n '/^WorkingDirectory=/p' "$unit")" = "WorkingDirectory=$APP_DIR" ] || return 0
  [ "$(sed -n '/^EnvironmentFile=/p' "$unit")" = "EnvironmentFile=-$APP_DIR/.env" ] || return 0
  manager="$(sed -n '/^Environment=WB_MANAGER_PORT=/p' "$unit")"
  manager="${manager#Environment=WB_MANAGER_PORT=}"
  valid_port "$manager" || return 0
  command="$(sed -n '/^ExecStart=/p' "$unit")"
  args="-m uvicorn server.main:app --host 127.0.0.1 --port $manager"
  [[ "$command" = "ExecStart=/usr/bin/python3 $args" ||
     "$command" = "ExecStart=$APP_DIR/venv/bin/python $args" ]] || return 0
  if [ -z "$REQUESTED_MANAGER_PORT" ]; then
    MANAGER_PORT="$manager"
    info "沿用已有管理端端口 ${MANAGER_PORT}"
  fi
  [ "$(sed -n '/^Environment=WB_UPSTREAM_CONFIG=/p' "$unit")" = "Environment=WB_UPSTREAM_CONFIG=$UPSTREAM_DIR/config.json" ] || return 0
  base="$(sed -n '/^Environment=WB2API_BASE=/p' "$unit")"
  previous="${base#Environment=WB2API_BASE=http://127.0.0.1:}"
  valid_port "$previous" || return 0
  # v2.19.0 的单元只有回环地址。新单元的两个端口必须一致。
  published="$(sed -n '/^Environment=WB_UPSTREAM_PORT=/p' "$unit")"
  [[ -z "$published" || "$published" = "Environment=WB_UPSTREAM_PORT=$previous" ]] || return 0
  if [ -z "$REQUESTED_UPSTREAM_PORT" ]; then
    UPSTREAM_PORT="$previous"
    info "沿用已有上游端口 ${UPSTREAM_PORT}"
  elif [ "$UPSTREAM_PORT" != "$previous" ] && [ -f "$UPSTREAM_DIR/config.json" ]; then
    warn "面板将改连上游端口 ${UPSTREAM_PORT}，本次不会重建已有上游。若网关仍发布在 ${previous}，面板将无法连接。"
    warn "请在 Compose 或 1Panel 中核对宿主端口映射并按原部署方式更新网关，或使用 UPSTREAM_PORT=${previous} 重装管理端。"
  fi
}
reuse_service_ports

# 安装包摘要提示（不判断、不阻断）────────────────────────────
# 本脚本运行时包**已经在磁盘上**了，所以它拦不住「装了一个别处来的包」——
# 想核对就在解压前跑：bash deploy/verify-release.sh <包> <Releases 页面的 sha256>。
# 这里只把同目录里的官方包摘要打出来，方便和 Releases 页面对一眼。
for _pkg in $(find . -maxdepth 1 -name 'workbuddy-manager-*.tar.gz' -print 2>/dev/null); do
  if command -v sha256sum >/dev/null 2>&1; then
    info "$(basename "${_pkg}")  sha256=$(sha256sum "${_pkg}" | cut -d' ' -f1)"
  fi
done

HAVE_DOCKER=0
if command -v docker >/dev/null 2>&1; then
  HAVE_DOCKER=1
  DOCKER_VER="$(docker --version | awk '{print $3}' | tr -d ,)"
  ok "Docker ${DOCKER_VER}"
  # 优先 compose v2，退化到 docker-compose v1
  if docker compose version >/dev/null 2>&1; then
    COMPOSE="docker compose"
  elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE="docker-compose"
  else
    die "未找到 docker compose（请安装 docker-compose-plugin）"
  fi
  ok "Compose: ${COMPOSE}"
else
  warn "未检测到 Docker"
fi

check_port() {
  local port="$1" name="$2"
  if command -v ss >/dev/null 2>&1 && ss -ltn 2>/dev/null | grep -q ":${port}\b"; then
    warn "端口 ${port}（${name}）已被占用，稍后可能冲突"
  fi
}
check_port "$UPSTREAM_PORT" "上游 workbuddy2api"
check_port "$MANAGER_PORT" "管理端"

# ── 1. 安装上游 workbuddy2api ─────────────────────────────
step "1/4 上游 workbuddy2api"

HEALTH_STATUS=""
if [ "$SKIP_UPSTREAM" -eq 1 ]; then
  info "按参数要求跳过（--skip-upstream）"
elif [ "$HAVE_DOCKER" -eq 0 ]; then
  warn "无 Docker，跳过上游安装。请自行部署 workbuddy2api 于 :${UPSTREAM_PORT}"
elif [ -f "${UPSTREAM_DIR}/config.json" ]; then
  ok "已存在上游部署（${UPSTREAM_DIR}），保留现有配置与账号"
  info "本次只启动已有上游。如需同步随包上游，请在面板「系统更新」中执行「全部更新」。"
  # 确保容器在运行，重装管理端时不重建已有上游。
  ( cd "$UPSTREAM_DIR" && $COMPOSE up -d --no-recreate ) >/dev/null 2>&1 || \
    warn "上游容器启动失败，请检查：cd ${UPSTREAM_DIR} && ${COMPOSE} logs"
else
  info "未检测到上游部署，开始安装到 ${UPSTREAM_DIR}"

  # 上游源码的来源，按优先级：
  #   1) UPSTREAM_SRC 显式指定（目录 / .tar.gz / .zip）
  #   2) 发布包内自带的 upstream/（唯一官方来源）
  #   3) 目标目录里已有完整的上游源码（老部署复用）
  # 不再从外部 git 仓库克隆：上游已由本项目维护，随管理端 Release 分发。
  FRESH_BUNDLE=0
  if [ -z "$UPSTREAM_SRC" ]; then
    BUNDLED="$SRC_DIR/upstream"
    if [ -f "${BUNDLED}/docker-compose.yml" ]; then
      UPSTREAM_SRC="$BUNDLED"
      if [ -f "$BUNDLED/.upstream-id" ] && [ ! -L "$BUNDLED/.upstream-id" ] &&
         [ ! -e "$UPSTREAM_DIR/docker-compose.yml" ] && [ ! -e "$UPSTREAM_DIR/.upstream-id" ] &&
         [ ! -L "$UPSTREAM_DIR/.upstream-id" ] && [ ! -e "$UPSTREAM_DIR/.wb-rebuild-required" ] &&
         [ ! -L "$UPSTREAM_DIR/.wb-rebuild-required" ]; then
        FRESH_BUNDLE=1
      fi
      info "使用发布包内自带的上游源码：${BUNDLED}"
    elif [ -f "${UPSTREAM_DIR}/docker-compose.yml" ]; then
      info "沿用 ${UPSTREAM_DIR} 里已有的上游源码"
    else
      die "发布包里没有 upstream/，目标目录也没有上游源码。

  请使用官方 Release 包（内含 upstream/）重跑，或显式指定源码：

    sudo UPSTREAM_SRC=/path/to/upstream bash deploy/install.sh

  已经手工装好上游、只想跳过这一步时用：

    sudo bash deploy/install.sh --skip-upstream"
    fi
  fi

  if [ -n "$UPSTREAM_SRC" ]; then
    [ -e "$UPSTREAM_SRC" ] || die "UPSTREAM_SRC 指向的路径不存在：${UPSTREAM_SRC}"
    info "使用本地源码：${UPSTREAM_SRC}"
    mkdir -p "$UPSTREAM_DIR"
    if [ "$(cd "$UPSTREAM_SRC" 2>/dev/null && pwd -P)" = "$(cd "$UPSTREAM_DIR" && pwd -P)" ]; then
      # 源码本来就在目标目录（典型情形：复用已有的 /opt/workbuddy2api）
      info "源码已在 ${UPSTREAM_DIR}，无需复制"
    else
      case "$UPSTREAM_SRC" in
        *.tar.gz | *.tgz)
          tar -xzf "$UPSTREAM_SRC" -C "$UPSTREAM_DIR" --strip-components=1 ;;
        *.zip)
          command -v unzip >/dev/null 2>&1 || die "解压 .zip 需要 unzip，或改用 .tar.gz"
          tmp="$(mktemp -d)"
          unzip -q -o "$UPSTREAM_SRC" -d "$tmp"
          # 压缩包里通常有一个顶层目录，把它**连同点文件**一起搬进去
          inner="$(find "$tmp" -mindepth 1 -maxdepth 1 -type d | head -1)"
          src="$tmp"
          [ -n "$inner" ] && src="$inner"
          cp -a "$src"/. "$UPSTREAM_DIR"/
          rm -rf "$tmp" ;;
        *)
          [ -d "$UPSTREAM_SRC" ] || die "UPSTREAM_SRC 既不是目录也不是 .tar.gz/.zip：${UPSTREAM_SRC}"
          cp -a "$UPSTREAM_SRC"/. "$UPSTREAM_DIR"/ ;;
      esac
    fi
    [ -f "${UPSTREAM_DIR}/docker-compose.yml" ] || \
      die "本地源码里没有 docker-compose.yml，确认 UPSTREAM_SRC 指的是上游根目录"
  fi

  cd "$UPSTREAM_DIR"

  # 全新安装随包网关时，复制源码不等于构建成功。失败后仍可在面板重试。
  if [ "$FRESH_BUNDLE" -eq 1 ]; then
    mv .upstream-id .wb-rebuild-required
  fi

  # UPSTREAM_PORT 只改宿主端口。容器内的 listen 与健康检查仍用 7863。
  # 与升级共用同一套规则，避免重新同步时恢复默认端口或误改其他服务。
  if [ -f "${UPSTREAM_DIR}/docker-compose.yml" ]; then
    [ ! -L "${UPSTREAM_DIR}/docker-compose.yml" ] || die "请使用常规 docker-compose.yml 文件"
    WB_UPSTREAM_DIR="$UPSTREAM_DIR" WB_UPSTREAM_PORT="$UPSTREAM_PORT" WB_UPSTREAM_BIND=127.0.0.1 \
      "$PY" -I -B - "$SRC_DIR/deploy/update.py" <<'PYEOF'
import runpy, sys
runpy.run_path(sys.argv[1])['enforce_local_bind']()
PYEOF
  fi

  # 生成配置：绝不覆盖已有 config.json（含 api_key 与账号状态）
  if [ ! -f config.json ]; then
    if [ -f config.example.json ]; then
      cp config.example.json config.json
    else
      die "缺少 config.example.json，无法生成配置"
    fi
    # 生成强随机 api_key
    API_KEY="$("$PY" -c 'import secrets;print(secrets.token_hex(16))')"
    "$PY" - "$API_KEY" <<'PYEOF'
import json, sys
p = 'config.json'
cfg = json.load(open(p, encoding='utf-8'))
cfg['api_key'] = sys.argv[1]
json.dump(cfg, open(p, 'w', encoding='utf-8'), ensure_ascii=False, indent=2)
PYEOF
    ok "已生成配置（api_key 随机）"
  else
    info "已存在 config.json，保留不动"
  fi

  # 容器内以 uid 10001 运行，bind-mount 的目录需归属该 uid，否则无写权限
  mkdir -p auths data
  chown -R 10001:10001 auths data
  ok "账号目录已就绪（属主 10001）"

  info "构建并启动上游容器（首次构建需数分钟）"
  $COMPOSE up -d --build

  info "等待上游就绪…"
  # 新安装尚未添加账号，网关会返回带身份和计数的 503。与升级共用校验，
  # 既不白等空池，也不把反代登录页或普通 503 当成网关启动成功。
  HEALTH_STATUS="$("$PY" -I -B - "$SRC_DIR/deploy/update.py" "http://127.0.0.1:${UPSTREAM_PORT}/healthz" <<'PYEOF'
import runpy, sys
print(runpy.run_path(sys.argv[1])['wait_health'](sys.argv[2], 60))
PYEOF
)"
  case "$HEALTH_STATUS" in
    200) ok "上游已就绪（http://127.0.0.1:${UPSTREAM_PORT}）" ;;
    503) warn "上游已启动，账号池暂时无法接单。请在面板添加账号或检查账号状态。" ;;
    *) warn "未能确认上游启动，请查看：cd ${UPSTREAM_DIR} && ${COMPOSE} logs" ;;
  esac
  if [ "$FRESH_BUNDLE" -eq 1 ] && [[ "$HEALTH_STATUS" = 200 || "$HEALTH_STATUS" = 503 ]]; then
    mv .wb-rebuild-required .upstream-id
  fi
fi

# ── 2. 安装管理端 ─────────────────────────────────────────
step "2/4 管理端 WorkBuddy Manager"

mkdir -p "${APP_DIR}/data"

# 服务账号：uid 10001 与容器形态对齐（上游容器内的进程就是这个 uid，双方才能
# 共享 auths/ 与 config.json 的写权限）。uid 被占时退回 root 运行并明说，不硬凑
# 别的 uid（那会让管理端写不了上游目录，问题更隐蔽）。
RUN_USER=""
if id workbuddy >/dev/null 2>&1; then
  RUN_USER=workbuddy
  ok "服务账号已存在：workbuddy"
elif getent passwd 10001 >/dev/null 2>&1; then
  warn "uid 10001 已被用户 $(id -un 10001) 占用，管理端将继续以 root 运行（沙箱降级）"
else
  useradd --system --uid 10001 --user-group \
          --home-dir "${APP_DIR}" --shell /usr/sbin/nologin workbuddy
  RUN_USER=workbuddy
  ok "已创建服务账号 workbuddy（uid 10001）"
fi

if [ ! "${SRC_DIR}" -ef "${APP_DIR}" ]; then
  # 外部发布包重装时，不能用旧前端来掩盖发布包不完整。
  if [ -f "${SRC_DIR}/.version" ] && [ ! -f "${SRC_DIR}/web/out/index.html" ] && [ ! -f "${SRC_DIR}/web/package.json" ]; then
    die "发布包缺少 web/out/index.html，请检查发布包是否完整"
  fi
  for target in "${APP_DIR}/web" "${APP_DIR}/web/out" "${APP_DIR}/.version"; do
    [ ! -L "$target" ] || die "重装目标是符号链接，请核对路径：${target}"
  done
  info "同步代码到 ${APP_DIR}"
  cp -r "${SRC_DIR}/server" "${APP_DIR}/"
  cp -r "${SRC_DIR}/deploy" "${APP_DIR}/"
  cp "${SRC_DIR}/.env.example" "${APP_DIR}/" 2>/dev/null || true
  # 文档：界面的「更新日志」页直接读它（server/ 内另有一份副本兜底）
  cp "${SRC_DIR}/CHANGELOG.md" "${APP_DIR}/" 2>/dev/null || true
  cp "${SRC_DIR}/README.md" "${APP_DIR}/" 2>/dev/null || true
  cp "${SRC_DIR}/README.en.md" "${APP_DIR}/" 2>/dev/null || true
fi

# 静态前端：优先用发布包内的 web/out；否则尝试本地构建
mkdir -p "${APP_DIR}/web"
if [ "${SRC_DIR}" -ef "${APP_DIR}" ] && [ -f "${APP_DIR}/web/out/index.html" ]; then
  ok "已包含构建好的前端（web/out）"
elif [ -f "${SRC_DIR}/web/out/index.html" ]; then
  # 与一键更新一样，先完整复制再替换。使用独立的暂存目录，避免触碰已有备份。
  "$PY" -I -B - "$SRC_DIR/deploy/update.py" "$SRC_DIR/web/out" "$APP_DIR/web/out" <<'PYEOF'
import runpy, sys, tempfile
from pathlib import Path
target = Path(sys.argv[3])
with tempfile.TemporaryDirectory(dir=target.parent) as staging:
    runpy.run_path(sys.argv[1])['swap_dir'](Path(sys.argv[2]), target, work_dir=Path(staging))
PYEOF
  ok "已同步发布包前端"
elif [ -f "${SRC_DIR}/web/package.json" ]; then
  warn "未找到前端产物，尝试本地构建"
  if command -v npm >/dev/null 2>&1; then
    ( cd "${SRC_DIR}/web" && npm ci && npm run build:export )
    if [ ! "${SRC_DIR}" -ef "${APP_DIR}" ]; then
      cp -r "${SRC_DIR}/web/out" "${APP_DIR}/web/"
    fi
    ok "前端构建完成"
  else
    die "需要 Node.js 构建前端；或下载 Release 包（内含已构建的 web/out）"
  fi
else
  die "源码目录里既没有前端产物、也没有前端源码（${SRC_DIR}/web 不存在）——请确认源码完整，或改用 Release 包"
fi

# 写入版本标记（供界面显示当前版本）
if [ ! "${SRC_DIR}" -ef "${APP_DIR}" ] && [ -f "${SRC_DIR}/.version" ]; then
  cp "${SRC_DIR}/.version" "${APP_DIR}/.version"
fi
if [ -f "${APP_DIR}/.version" ]; then
  ok "版本标记：$(cat "${APP_DIR}/.version")"
fi

info "安装 Python 依赖"
"$PY" -m venv "${APP_DIR}/venv" 2>/dev/null || true
if [ -x "${APP_DIR}/venv/bin/pip" ]; then
  "${APP_DIR}/venv/bin/pip" install -q --upgrade pip
  "${APP_DIR}/venv/bin/pip" install -q -r "${APP_DIR}/server/requirements.txt"
  RT_PY="${APP_DIR}/venv/bin/python"
  ok "依赖已装入 venv"
else
  "$PY" -m pip install -q --break-system-packages -r "${APP_DIR}/server/requirements.txt" 2>/dev/null \
    || "$PY" -m pip install -q -r "${APP_DIR}/server/requirements.txt"
  RT_PY="$PY"
  ok "依赖已装入系统 Python"
fi

info "注册 systemd 服务"
sed -e "s#/opt/workbuddy-manager#${APP_DIR}#g" \
    -e "s#--port 7864#--port ${MANAGER_PORT}#g" \
    -e "s#WB_MANAGER_PORT=7864#WB_MANAGER_PORT=${MANAGER_PORT}#g" \
    -e "/^Environment=WB2API_BASE=/a Environment=WB_UPSTREAM_PORT=${UPSTREAM_PORT}" \
    -e "s#WB2API_BASE=http://127.0.0.1:7863#WB2API_BASE=http://127.0.0.1:${UPSTREAM_PORT}#g" \
    -e "s#WB_AUTH_DIR=/opt/workbuddy2api/auths#WB_AUTH_DIR=${UPSTREAM_DIR}/auths#g" \
    -e "s#WB_UPSTREAM_CONFIG=/opt/workbuddy2api/config.json#WB_UPSTREAM_CONFIG=${UPSTREAM_DIR}/config.json#g" \
    "${APP_DIR}/deploy/workbuddy-web.service" > /etc/systemd/system/workbuddy-web.service

# ── 桌面端账号切换（可选）─────────────────────────────────
# 把账号池里的账号一键切到 WorkBuddy 桌面端登录态。原生（systemd）部署时
# 服务直接跑在宿主，service 的 platform.system() 会自动探测各平台路径；
# 这里做两件事：检测系统算出明确的 auth 路径写进 .env（便于覆盖/排查），
# 并放宽 systemd 的 ProtectHome 让服务能读写用户 home 下的 auth 目录。
if [ "$DESKTOP_SWITCH" = "1" ]; then
  step "附加：启用 WorkBuddy 桌面端账号切换"
  _UNAME="$(uname -s 2>/dev/null || echo unknown)"
  # 桌面 WorkBuddy 属于执行 sudo 的登录用户，不是 root。用 SUDO_USER 的 home；
  # 没有 sudo（直接 root 跑）时退回 $HOME。
  _DESKTOP_USER="${SUDO_USER:-$(id -un)}"
  case "$_UNAME" in
    Darwin)
      # macOS 没有 getent；桌面用户 home 固定是 /Users/<name>
      _DESKTOP_HOME="/Users/${_DESKTOP_USER}" ;;
    *)
      _DESKTOP_HOME="$(getent passwd "$_DESKTOP_USER" 2>/dev/null | cut -d: -f6)"
      [ -n "$_DESKTOP_HOME" ] || _DESKTOP_HOME="/home/${_DESKTOP_USER}" ;;
  esac
  case "$_UNAME" in
    Darwin)
      DESKTOP_AUTH_DIR="${_DESKTOP_HOME}/Library/Application Support/CodeBuddyExtension/Data/Public/auth" ;;
    Linux)
      DESKTOP_AUTH_DIR="${_DESKTOP_HOME}/.local/share/CodeBuddyExtension/Data/Public/auth" ;;
    MINGW*|MSYS*|CYGWIN*)
      DESKTOP_AUTH_DIR="${LOCALAPPDATA:-${_DESKTOP_HOME}/AppData/Local}/CodeBuddyExtension/Data/Public/auth" ;;
    *)
      DESKTOP_AUTH_DIR="" ;;
  esac

  if [ -n "$DESKTOP_AUTH_DIR" ] && [ -d "$DESKTOP_AUTH_DIR" ]; then
    ok "检测到桌面登录态目录：${DESKTOP_AUTH_DIR}"
    # .env 可能不存在（原地安装时不会复制 .env.example），先确保有文件
    [ -f "${APP_DIR}/.env" ] || touch "${APP_DIR}/.env"
    # 幂等写入 .env：已有则替换，没有则追加
    if grep -q '^WB_DESKTOP_AUTH_DIR=' "${APP_DIR}/.env" 2>/dev/null; then
      sed -i "s#^WB_DESKTOP_AUTH_DIR=.*#WB_DESKTOP_AUTH_DIR=${DESKTOP_AUTH_DIR}#" "${APP_DIR}/.env"
    else
      printf '\n# WorkBuddy 桌面端登录态目录（切换账号功能）\nWB_DESKTOP_AUTH_DIR=%s\n' \
        "$DESKTOP_AUTH_DIR" >> "${APP_DIR}/.env"
    fi
    ok "已写入 ${APP_DIR}/.env 的 WB_DESKTOP_AUTH_DIR"

    # systemd 默认 ProtectHome=true 会让 /home 完全不可达；改成 read-only
    # 再用 ReadWritePaths 精确放行 auth 目录，既可用又不放开整个 home。
    if grep -q '^ProtectHome=true' /etc/systemd/system/workbuddy-web.service; then
      sed -i 's#^ProtectHome=true#ProtectHome=read-only#' /etc/systemd/system/workbuddy-web.service
    fi
    if ! grep -q '^ReadWritePaths=' /etc/systemd/system/workbuddy-web.service; then
      sed -i "/^PrivateTmp=true/a ReadWritePaths=${DESKTOP_AUTH_DIR}" \
        /etc/systemd/system/workbuddy-web.service
    fi
    ok "已放宽 systemd 对该目录的写权限（ProtectHome=read-only + ReadWritePaths）"

    # 服务以 workbuddy(uid 10001) 运行，而桌面 auth 目录属主是登录用户；
    # 用 ACL 精确给该用户读写权限（不改动原属主、不影响桌面端自己访问）。
    if [ -n "$RUN_USER" ] && command -v setfacl >/dev/null 2>&1; then
      setfacl -R -m "u:${RUN_USER}:rwx" "$DESKTOP_AUTH_DIR" 2>/dev/null && \
        ok "已给 ${RUN_USER} 授予该目录的 ACL 读写权限" || \
        warn "ACL 授权失败，切换时可能提示不可写；可手动：setfacl -R -m u:${RUN_USER}:rwx '${DESKTOP_AUTH_DIR}'"
    elif [ -n "$RUN_USER" ]; then
      warn "宿主没有 setfacl，无法给 ${RUN_USER} 授权该目录；"
      warn "切换功能可能提示不可写。可安装 acl 包后重跑，或手动 chown/chmod（注意别破坏桌面端访问）。"
    fi
  else
    warn "未找到桌面登录态目录（${DESKTOP_AUTH_DIR:-当前系统未识别}）。"
    warn "已按用户 ${_DESKTOP_USER} 的 home（${_DESKTOP_HOME}）探测；若桌面端属于别的账号，"
    warn "请手动把 WB_DESKTOP_AUTH_DIR 写进 ${APP_DIR}/.env。装好桌面端后重跑本脚本即可。"
  fi
else
  info "未启用桌面端账号切换（需要时加 --enable-desktop-switch 重跑）"
fi

# 若 venv 可用，改写 ExecStart 指向 venv（监听地址维持模板里的 127.0.0.1：
# 公网访问一律经反向代理，直接暴露管理面是被打穿的常见入口）
if [ "$RT_PY" != "$PY" ]; then
  sed -i "s#^ExecStart=.*#ExecStart=${APP_DIR}/venv/bin/python -m uvicorn server.main:app --host 127.0.0.1 --port ${MANAGER_PORT}#" \
    /etc/systemd/system/workbuddy-web.service
fi

# 降权与 docker 组：
#   · root 回退（uid 冲突）时，去掉 unit 里的 User/Group 行，服务才能启动；
#   · 上游为容器形态时管理端要访问 docker.sock（docker 组等同宿主 root，
#     native 形态的用户可用 WBM_NO_DOCKER_GROUP=1 跳过，install 会顺手删掉
#     unit 里的 SupplementaryGroups 行）。
if [ -z "$RUN_USER" ]; then
  sed -i '/^User=/d;/^Group=/d;/^SupplementaryGroups=/d' /etc/systemd/system/workbuddy-web.service
  warn "服务以 root 运行：建议释放 uid 10001 后重跑本脚本"
elif [ "${WBM_NO_DOCKER_GROUP:-0}" = "1" ]; then
  sed -i '/^SupplementaryGroups=/d' /etc/systemd/system/workbuddy-web.service
  info "按要求未加入 docker 组：容器形态上游的「重载 / 更新」界面功能将不可用"
elif getent group docker >/dev/null 2>&1; then
  usermod -aG docker "$RUN_USER"
  warn "已将 ${RUN_USER} 加入 docker 组（等同宿主 root，仅用于操作上游容器）"
else
  sed -i '/^SupplementaryGroups=/d' /etc/systemd/system/workbuddy-web.service
  warn "宿主无 docker 组（native 部署？），已去掉 SupplementaryGroups"
fi

# 目录属主交给服务账号：代码只读即可，data/ 要可写。
# 上游目录也要交给它：面板的「一键更新」会把新源码写进 UPSTREAM_DIR
# （auths/data 在步骤 1 已 chown 为 10001，与服务账号同一 uid，不受影响）。
if [ -n "$RUN_USER" ]; then
  chown -R "$RUN_USER:$RUN_USER" "${APP_DIR}"
  if [ "$SKIP_UPSTREAM" -eq 0 ] && [ -d "${UPSTREAM_DIR}" ]; then
    chown -R "$RUN_USER:$RUN_USER" "${UPSTREAM_DIR}"
  fi
  [ -f "${UPSTREAM_DIR}/config.json" ] && \
    chown "$RUN_USER:$RUN_USER" "${UPSTREAM_DIR}/config.json" 2>/dev/null || true
fi

# polkit 授权：面板「一键更新」在宿主形态下由服务进程执行
# `systemctl restart workbuddy-web`，非 root 需要显式授权。只放行这一个
# unit 的管理动作，不给任何其他权限。没有 polkit 的精简系统不写
# （那种环境一键更新会在重启一步提示手动执行，新代码本身已就位）。
if [ -n "$RUN_USER" ] && [ -d /etc/polkit-1/rules.d ]; then
  cat > /etc/polkit-1/rules.d/49-workbuddy-web.rules <<'POLKIT'
// WorkBuddy Manager：允许服务账号重启自己的 unit（见 deploy/install.sh）。
polkit.addRule(function(action, subject) {
    if (action.id == "org.freedesktop.systemd1.manage-units" &&
        subject.user == "workbuddy") {
        var unit = action.lookup("unit");
        if (unit == "workbuddy-web.service") {
            return polkit.Result.YES;
        }
    }
});
POLKIT
  ok "已写入 polkit 规则：${RUN_USER} 可重启 workbuddy-web.service（一键更新需要）"
fi

systemctl daemon-reload
systemctl enable workbuddy-web >/dev/null 2>&1
# enable --now 不会让已经运行的管理端重新加载新代码和端口。
info "启动或重启管理端 workbuddy-web"
systemctl restart workbuddy-web

# 等初始密码那几行真正出现在日志里，而不是死等固定秒数。
#
# 之前是 `sleep 3` 然后直接 grep（issue #179）。3 秒是拍的：慢 VPS 上 uvicorn
# import 完 FastAPI/httpx 常常要更久，那时bootstrap_users() 还没跑，grep 抓空
# → 安装完成页只能打印一句「见下方命令」，而那条补救命令翻几屏日志也已经
# 过去了，用户就此卡在登录页外面。
#
# 改成有上限的轮询：等到就等到，最多 ADMIN_PWD_WAIT 秒（默认 30）后放弃 ——
# 首次启动本来就该几秒内出结果，30 秒还没出说明是别的问题，不该无限等下去。
ADMIN_PWD_WAIT="${ADMIN_PWD_WAIT:-30}"
_admin_pwd_log() {
  journalctl -u workbuddy-web --no-pager --since "-${ADMIN_PWD_WAIT}s" 2>/dev/null \
    | grep -A3 '初始管理员' | tail -n +2 | head -3
}
_admin_pwd=""
for _i in $(seq 1 "$ADMIN_PWD_WAIT"); do
  _admin_pwd="$(_admin_pwd_log || true)"
  [ -n "$_admin_pwd" ] && break
  systemctl is-active --quiet workbuddy-web || break   # 服务已挂，等下去也没意义
  sleep 1
done

systemctl is-active --quiet workbuddy-web && ok "服务已启动" || {
  warn "服务未正常运行，最近日志："
  journalctl -u workbuddy-web -n 20 --no-pager || true
}

# ── 3. 验证 ───────────────────────────────────────────────
step "3/4 验证"

# 管理端 /healthz 即使连不上网关也会返回 200。每个端点只查一次，
# 只信本机管理端的明确布尔值，不跟随跳转，也不把响应正文写到终端。
panel_probe() {
  curl -q --noproxy '*' -s -m 5 --max-filesize 4096 -w '\n%{http_code}' \
    "http://127.0.0.1:${MANAGER_PORT}$1" | "$PY" -I -B -c '
import json, sys

def unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError
    return data

body, _, status = sys.stdin.buffer.read(4101).rpartition(b"\n")
if status != b"200" or len(body) > 4096:
    sys.exit(1)
try:
    data = json.loads(body.decode("utf-8"), object_pairs_hook=unique)
except (ValueError, RecursionError):
    sys.exit(1)
if not isinstance(data, dict) or data.get("service") != "workbuddy-manager":
    sys.exit(1)
flag = data.get(sys.argv[1])
if type(flag) is not bool:
    sys.exit(1)
print("ready" if flag else "unavailable")
' "$2"
}

if MANAGER_STATUS="$(panel_probe /api/healthz ok)" && [ "$MANAGER_STATUS" = ready ]; then
  ok "管理端 http://127.0.0.1:${MANAGER_PORT} 可访问"
  if ! GATEWAY_STATUS="$(panel_probe /healthz upstream_ok)"; then
    warn "未能核实管理端返回的网关状态，请检查管理端日志和网关地址"
  elif [ "$GATEWAY_STATUS" = ready ]; then
    ok "管理端已连通上游，网关健康检查通过"
  elif [ "$HEALTH_STATUS" = 503 ]; then
    warn "网关启动时已响应，当前仍未就绪。请先检查账号池和网关状态"
  else
    warn "管理端报告上游暂不可用，请检查网关连接和账号池状态"
  fi
else
  warn "未能确认管理端已就绪，请查看：journalctl -u workbuddy-web -n 50"
fi

# ── 4. 完成 ───────────────────────────────────────────────
step "4/4 完成"

# 优先读服务端落盘的那份（0600），journal 只作备份来源。
#
# 落盘文件是服务端 bootstrap 时写的，与「日志被轮转 / grep 竞态 / 用户翻不过
# 日志」这些全都无关 —— 正是 issue #179 里用户彻底看不到密码的原因。
INITIAL_PW_FILE="${APP_DIR}/data/initial-admin-password.txt"
ADMIN_PWD_LINE="$_admin_pwd"
if [ -z "$ADMIN_PWD_LINE" ] && [ -r "$INITIAL_PW_FILE" ]; then
  _pw="$(tr -d '\r\n' < "$INITIAL_PW_FILE")"
  [ -n "$_pw" ] && ADMIN_PWD_LINE="  用户名: admin
  密码  : ${_pw}"
fi

cat <<EOF

  ┌──────────────────────────────────────────────────────┐
  │  部署完成                                            │
  └──────────────────────────────────────────────────────┘

  管理端      http://127.0.0.1:${MANAGER_PORT}   （仅监听 127.0.0.1；公网访问请走反向代理）
  上游        http://127.0.0.1:${UPSTREAM_PORT}   （workbuddy2api，仅监听 127.0.0.1）
  配置目录    ${APP_DIR}
  账号目录    ${UPSTREAM_DIR}/auths
EOF

if [ -n "$ADMIN_PWD_LINE" ]; then
  echo ""
  echo "  初始管理员密码（仅首次生成）："
  echo "$ADMIN_PWD_LINE" | sed 's/^/    /'
else
  echo ""
  echo "  登录账号：admin"
  echo "  初始密码由服务端随机生成，只打印一次。三个地方都能取回："
  echo "    cat ${INITIAL_PW_FILE}"
  echo "    journalctl -u workbuddy-web | grep -A3 '初始管理员'"
  echo "  登录后请立即在「设置 → 管理用户」里改掉它（改完这份明文会自动删除）。"
fi

cat <<EOF

  下一步：
    1. 浏览器打开管理端（公网访问请先配置 HTTPS 反向代理，见 deploy/README.md）
    2. 登录后进入「账号」→「添加账号」，用微信 / QQ 扫码授权
    3. 授权后自动签到并纳管，即可在「密钥」页创建调用密钥

  常用命令：
    journalctl -u workbuddy-web -f          # 管理端日志
    cd ${UPSTREAM_DIR} && ${COMPOSE} logs -f  # 上游日志
    systemctl restart workbuddy-web         # 重启管理端
    cd ${UPSTREAM_DIR} && ${COMPOSE} restart  # 重启上游

EOF
