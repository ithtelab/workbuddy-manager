#!/usr/bin/env bash
# ============================================================
# 自动设置 WorkBuddy 桌面端账号切换的 auth 目录到 .env
#
# 背景：compose 文件本身没有 platform.system()，无法按平台自动选路径；
# 但运行脚本的机器知道自己是 mac/Windows/Linux。且 WorkBuddy 5.13.1+ 把
# 登录态从 CodeBuddyExtension/Data/Public/auth 迁到了产品配置目录/auth，
# 所以脚本同时检测并写入【老路径 + 新路径】，兼容新旧版本。
#
# 写入的变量（compose 里都有对应挂载）：
#   WB_DESKTOP_AUTH_HOST              老路径（<=5.13.0）→ /host-workbuddy-auth
#   WB_DESKTOP_NEW_AUTH_HOST          新路径 CN（5.13.1+ ~/.workbuddy/auth）
#   WB_DESKTOP_NEW_AUTH_GLOBAL_HOST   新路径 global（~/.workbuddy-ai/auth）
#   WB_DESKTOP_AUTH_DIR               原生部署直读（新路径 CN）
#
# 用法：
#   bash deploy/enable-desktop-switch.sh            # 检测并启用（默认）
#   bash deploy/enable-desktop-switch.sh --disable  # 关闭（移除配置）
#   bash deploy/enable-desktop-switch.sh --path "/custom/auth"  # 手动指定老路径
#
# 目标 .env 默认项目根 .env；ENV_FILE=/path/to/.env 可覆盖（测试/自定义部署）。
# 默认关闭：本脚本不运行就没有任何配置，compose 挂 /dev/null、界面置灰引导。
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
      sed -n '2,22p' "$0" | sed 's/^# \{0,1\}//'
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
      home="$(getent passwd "$user" 2>/dev/null | cut -d: -f6)"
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

# 新路径（5.13.1+）：产品配置目录/auth
detect_new_auth_dir() {
  local home
  home="$(desktop_home)"
  printf '%s\n' "${home}/.workbuddy/auth"
}

# 幂等写 .env 的一个键：存在则替换/删除，不存在则追加。
upsert_env() {
  local key="$1" value="$2" file="$ENV_FILE"
  [ -f "$file" ] || touch "$file"
  local tmp found=0 line
  tmp="$(mktemp)"
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      "$key="*|"# $key="*)
        [ -n "$value" ] && printf '%s=%s\n' "$key" "$value" >> "$tmp"
        found=1
        ;;
      *) printf '%s\n' "$line" >> "$tmp" ;;
    esac
  done < "$file"
  if [ -n "$value" ] && [ "$found" -eq 0 ]; then
    printf '\n# WorkBuddy 桌面端账号切换（由 enable-desktop-switch.sh 自动设置）\n' >> "$tmp"
    printf '%s=%s\n' "$key" "$value" >> "$tmp"
  fi
  mv "$tmp" "$file"
}

if [ "$MODE" = "disable" ]; then
  for k in WB_DESKTOP_AUTH_HOST WB_DESKTOP_NEW_AUTH_HOST \
           WB_DESKTOP_NEW_AUTH_GLOBAL_HOST WB_DESKTOP_AUTH_DIR; do
    upsert_env "$k" ""
  done
  ok "已从 ${ENV_FILE} 移除桌面切换配置（compose 将挂 /dev/null，界面置灰）"
  info "若正在运行容器，请执行：docker compose up -d 重建后生效"
  exit 0
fi

LEGACY="$(detect_legacy_auth_dir)"
NEW_CN="$(detect_new_auth_dir)"
NEW_GLOBAL="${NEW_CN/.workbuddy\//.workbuddy-ai/}"
[ -n "$CUSTOM_PATH" ] && LEGACY="$CUSTOM_PATH"

if [ -z "$LEGACY" ] && [ -z "$NEW_CN" ]; then
  warn "未能识别当前系统，无法自动设置；请用 --path 手动指定。"
  exit 1
fi

# 至少要有一个真实存在的目录（新版本通常只有新路径，老版本只有老路径）。
FOUND=0
[ -n "$LEGACY" ] && [ -d "$LEGACY" ] && FOUND=1
[ -n "$NEW_CN" ] && [ -d "$NEW_CN" ] && FOUND=1
if [ "$FOUND" -eq 0 ]; then
  warn "未找到桌面 auth 目录（新：${NEW_CN:-?}；老：${LEGACY:-?}）。"
  warn "本机可能未安装 WorkBuddy 桌面端，或桌面端属于别的用户。"
  warn "确认路径后可用 --path 指定；装好桌面端后重跑本脚本即可。"
  exit 1
fi

# 只写真实存在的路径（不存在的挂 /dev/null，不误判为已挂载）
[ -n "$LEGACY" ] && [ -d "$LEGACY" ] && upsert_env WB_DESKTOP_AUTH_HOST "$LEGACY" || upsert_env WB_DESKTOP_AUTH_HOST ""
[ -n "$NEW_CN" ] && [ -d "$NEW_CN" ] && upsert_env WB_DESKTOP_NEW_AUTH_HOST "$NEW_CN" || upsert_env WB_DESKTOP_NEW_AUTH_HOST ""
[ -n "$NEW_GLOBAL" ] && [ -d "$NEW_GLOBAL" ] && upsert_env WB_DESKTOP_NEW_AUTH_GLOBAL_HOST "$NEW_GLOBAL" || upsert_env WB_DESKTOP_NEW_AUTH_GLOBAL_HOST ""
# 原生部署直读：新路径优先（当前版本生效），没有则用老路径
NATIVE="$NEW_CN"; [ -d "$NATIVE" ] || NATIVE="$LEGACY"
upsert_env WB_DESKTOP_AUTH_DIR "$NATIVE"

ok "已写入 ${ENV_FILE}:"
ok "  WB_DESKTOP_AUTH_HOST=${LEGACY:-（未检测到，留空）}  (老版本 compose 挂载)"
ok "  WB_DESKTOP_NEW_AUTH_HOST=${NEW_CN:-（未检测到，留空）}  (5.13+ CN compose 挂载)"
ok "  WB_DESKTOP_NEW_AUTH_GLOBAL_HOST=${NEW_GLOBAL:-（未检测到，留空）}  (5.13+ global)"
ok "  WB_DESKTOP_AUTH_DIR=${NATIVE:-（未检测到）}  (原生 service 直读)"
echo ""
info "下一步：docker compose up -d 重建容器，然后打开账号页即可看到切换按钮。"
