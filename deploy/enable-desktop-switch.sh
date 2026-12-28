#!/usr/bin/env bash
# ============================================================
# 自动设置 WorkBuddy 桌面端账号切换的 auth 目录到 .env
#
# 背景：compose 文件本身没有 platform.system()，无法按平台自动选路径；
# 但运行脚本的机器知道自己是 mac/Windows/Linux。且 WorkBuddy 5.13.1+ 把
# 登录态从 CodeBuddyExtension/Data/Public/auth 迁到了产品配置目录/auth，
# 所以脚本同时检测并写入【老路径 + 新路径】，兼容新旧版本。
#
# 只写入检测到的目录：
#   WB_DESKTOP_AUTH_HOST              老路径（<=5.13.0）→ /host-workbuddy-auth
#   WB_DESKTOP_NEW_AUTH_HOST          新路径 CN（5.13.1+ ~/.workbuddy/auth）
#   WB_DESKTOP_NEW_AUTH_GLOBAL_HOST   新路径 global（~/.workbuddy-ai/auth）
#   WB_DESKTOP_AUTH_DIR               原生部署的老路径
#   WB_DESKTOP_CONFIG_DIR             原生部署的产品配置根目录（桌面用户主目录）
#
# 用法：
#   bash deploy/enable-desktop-switch.sh            # 检测并启用（默认）
#   bash deploy/enable-desktop-switch.sh --disable  # 关闭（移除配置）
#   bash deploy/enable-desktop-switch.sh --path "/custom/auth"  # 手动指定，跳过自动探测
#
# 目标 .env 默认项目根 .env；ENV_FILE=/path/to/.env 可覆盖（测试/自定义部署）。
# 默认关闭：无配置或只有 /dev/null 占位时，账号页不显示桌面切换或警告。
# ============================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$ROOT/.env}"

MODE="enable"
CUSTOM_PATH=""
while [ $# -gt 0 ]; do
  case "$1" in
    --disable) MODE="disable" ;;
    --enable) MODE="enable" ;;
    --path)
      shift
      CUSTOM_PATH="${1:-}"
      [ -n "$CUSTOM_PATH" ] || { echo "ERROR: --path 需要一个路径参数" >&2; exit 2; }
      ;;
    -h|--help)
      sed -n '2,23p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "ERROR: 未知参数：$1（用 --help 查看用法）" >&2
      exit 2
      ;;
  esac
  shift
done

info() { printf '[·] %s\n' "$*"; }
ok()   { printf '[✓] %s\n' "$*"; }
warn() { printf '[!] %s\n' "$*"; }

# 桌面用户 home（sudo 时用 SUDO_USER，不是 root 的 $HOME）
desktop_home() {
  local uname_s user home
  uname_s="$(uname -s 2>/dev/null || echo unknown)"
  user="${SUDO_USER:-$(id -un)}"
  case "$uname_s" in
    Darwin) printf '%s\n' "/Users/${user}" ;;
    MINGW*|MSYS*|CYGWIN*)
      local up="${USERPROFILE:-}"
      up="${up//\\//}"; up="${up%/}"
      [ -n "$up" ] && printf '%s\n' "$up" || printf '%s\n' "/c/Users/${user}"
      ;;
    *)
      home="$(getent passwd "$user" 2>/dev/null | cut -d: -f6 || true)"
      if [ -z "$home" ] && [ -z "${SUDO_USER:-}" ]; then home="${HOME:-}"; fi
      [ -n "$home" ] && printf '%s\n' "$home" || printf '%s\n' "/home/${user}"
      ;;
  esac
}

# 老路径（<=5.13.0）：CodeBuddyExtension/Data/Public/auth
detect_legacy_auth_dir() {
  local uname_s home
  uname_s="$(uname -s 2>/dev/null || echo unknown)"
  home="$(desktop_home)"
  case "$uname_s" in
    Darwin) printf '%s\n' "${home}/Library/Application Support/CodeBuddyExtension/Data/Public/auth" ;;
    MINGW*|MSYS*|CYGWIN*)
      local base="${LOCALAPPDATA:-${home}/AppData/Local}"
      base="${base//\\//}"; base="${base%/}"
      printf '%s\n' "${base}/CodeBuddyExtension/Data/Public/auth" ;;
    Linux) printf '%s\n' "${home}/.local/share/CodeBuddyExtension/Data/Public/auth" ;;
    *) printf '%s\n' "" ;;
  esac
}

# 一次替换所需的键，保留其它设置、注释和文件权限。关闭时不探测桌面目录。
write_config() {
  local line
  if [ ! -f "$ENV_FILE" ] && [ "$MODE" = disable ]; then return 0; fi
  tmp="$(mktemp "${ENV_FILE}.wb-desktop.XXXXXX")"
  trap 'rm -f -- "$tmp"' EXIT
  if [ -f "$ENV_FILE" ]; then
    cp -p "$ENV_FILE" "$tmp"
    while IFS= read -r line || [ -n "$line" ]; do
      if [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?WB_DESKTOP_(AUTH_HOST|NEW_AUTH_HOST|NEW_AUTH_GLOBAL_HOST|AUTH_DIR|CONFIG_DIR)[[:space:]]*= ]]; then
        continue
      fi
      if [ "$MODE" = disable ] && [[ "$line" =~ ^[[:space:]]*(export[[:space:]]+)?WB_DESKTOP_MOUNT_DIR[[:space:]]*= ]]; then
        continue
      fi
      [ "$line" = '# WorkBuddy 桌面端账号切换（由 enable-desktop-switch.sh 自动设置）' ] || printf '%s\n' "$line"
    done < "$ENV_FILE" > "$tmp"
  fi
  if [ "$MODE" = enable ]; then
    {
      echo '# WorkBuddy 桌面端账号切换（由 enable-desktop-switch.sh 自动设置）'
      if [ -d "$LEGACY" ]; then
        printf 'WB_DESKTOP_AUTH_HOST=%s\nWB_DESKTOP_AUTH_DIR=%s\n' "$LEGACY" "$LEGACY"
      fi
      if [ -d "$NEW_CN" ]; then printf 'WB_DESKTOP_NEW_AUTH_HOST=%s\n' "$NEW_CN"; fi
      if [ -d "$NEW_GLOBAL" ]; then printf 'WB_DESKTOP_NEW_AUTH_GLOBAL_HOST=%s\n' "$NEW_GLOBAL"; fi
      if [ -d "$NEW_CN" ] || [ -d "$NEW_GLOBAL" ]; then
        printf 'WB_DESKTOP_CONFIG_DIR=%s\n' "$DESKTOP_HOME"
      fi
    } >> "$tmp"
  fi
  mv "$tmp" "$ENV_FILE"
  trap - EXIT
}

if [ "$MODE" = "disable" ]; then
  write_config
  ok "已移除桌面切换配置。重启后账号页将隐藏桌面操作和提示。"
  info "原生部署请重启管理端服务。Compose 部署请用原来的 compose 文件执行 up -d 重建容器。"
  exit 0
fi

if [ -n "$CUSTOM_PATH" ]; then
  # 手动指定的目录可能属于另一账号，不要再附带运行脚本用户的桌面登录态。
  case "$CUSTOM_PATH" in [a-zA-Z]:\\*) CUSTOM_PATH="${CUSTOM_PATH//\\//}" ;; esac
  CUSTOM_PATH="${CUSTOM_PATH%/}"
  LEGACY=""; DESKTOP_HOME=""; NEW_CN=""; NEW_GLOBAL=""
  case "$CUSTOM_PATH" in
    */.workbuddy/auth) NEW_CN="$CUSTOM_PATH"; DESKTOP_HOME="${CUSTOM_PATH%/.workbuddy/auth}" ;;
    */.workbuddy-ai/auth) NEW_GLOBAL="$CUSTOM_PATH"; DESKTOP_HOME="${CUSTOM_PATH%/.workbuddy-ai/auth}" ;;
    *) LEGACY="$CUSTOM_PATH" ;;
  esac
else
  LEGACY="$(detect_legacy_auth_dir)"
  DESKTOP_HOME="$(desktop_home)"
  NEW_CN="${DESKTOP_HOME}/.workbuddy/auth"
  NEW_GLOBAL="${DESKTOP_HOME}/.workbuddy-ai/auth"
fi

for path in "$LEGACY" "$DESKTOP_HOME" "$CUSTOM_PATH"; do
  case "$path" in
    *$'\n'*|*$'\r'*|*' #'*|*'${'*) warn "路径不能安全写入 .env，请手动配置。"; exit 2 ;;
    ""|/*|[a-zA-Z]:/*) ;;
    *) warn "请使用绝对路径。"; exit 2 ;;
  esac
done
if [ -n "$CUSTOM_PATH" ] && [ ! -d "$CUSTOM_PATH" ]; then
  warn "--path 指定的目录不存在，未修改配置。"
  exit 1
fi

# 至少要有一个真实存在的目录（新版本通常只有新路径，老版本只有老路径）。
if [ ! -d "$LEGACY" ] && [ ! -d "$NEW_CN" ] && [ ! -d "$NEW_GLOBAL" ]; then
  warn "未找到 WorkBuddy 桌面端 auth 目录。"
  warn "本机可能未安装 WorkBuddy 桌面端，或桌面端属于别的用户。"
  warn "确认路径后可用 --path 指定；装好桌面端后重跑本脚本即可。"
  exit 1
fi

write_config
ok "已将检测到的桌面端目录写入 ${ENV_FILE}。"
info "原生部署请确认管理端有权读写 auth 目录并重启服务。"
info "Compose 部署请用原来的 compose 文件执行 up -d 重建容器。"
