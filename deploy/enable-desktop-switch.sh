#!/usr/bin/env bash
# ============================================================
# 自动设置 WorkBuddy 桌面端账号切换的 auth 目录到 .env
#
# 背景：compose 文件本身没有 platform.system()，无法按平台自动选路径；
# 但运行脚本的机器知道自己是 mac/Windows/Linux，所以由脚本检测系统、
# 算出桌面 auth 目录，写进 .env 的 WB_DESKTOP_AUTH_HOST（Docker 用）与
# WB_DESKTOP_AUTH_DIR（原生用），compose 与 service 各自读取。
#
# 用法：
#   bash deploy/enable-desktop-switch.sh            # 检测系统并启用（默认）
#   bash deploy/enable-desktop-switch.sh --disable  # 关闭（移除配置）
#   bash deploy/enable-desktop-switch.sh --path "/some/other/auth"  # 手动指定路径
#
# 目标 .env 默认是项目根的 .env；可用 ENV_FILE=/path/to/.env 覆盖（便于测试 / 自定义部署）。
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
      sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//'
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

# 检测系统 + 当前用户，算出桌面 auth 目录。
# 关键：桌面 WorkBuddy 属于运行脚本的用户（sudo 时用 SUDO_USER），不是 root。
detect_auth_dir() {
  local uname_s user home
  uname_s="$(uname -s 2>/dev/null || echo unknown)"
  user="${SUDO_USER:-$(id -un)}"

  case "$uname_s" in
    Darwin)
      # macOS 无 getent；桌面用户 home 固定 /Users/<name>
      home="/Users/${user}"
      printf '%s\n' "${home}/Library/Application Support/CodeBuddyExtension/Data/Public/auth"
      ;;
    MINGW*|MSYS*|CYGWIN*)
      # Windows shell：优先 USERPROFILE / LOCALAPPDATA，反斜杠转正斜杠
      local base="${LOCALAPPDATA:-}"
      if [ -z "$base" ] && [ -n "${USERPROFILE:-}" ]; then
        base="${USERPROFILE}/AppData/Local"
      fi
      if [ -n "$base" ]; then
        base="${base//\\//}"          # C:\Users\x -> C:/Users/x
        base="${base%/}"              # 去尾斜杠
        printf '%s\n' "${base}/CodeBuddyExtension/Data/Public/auth"
      else
        printf '%s\n' "/c/Users/${user}/AppData/Local/CodeBuddyExtension/Data/Public/auth"
      fi
      ;;
    Linux)
      home="$(getent passwd "$user" 2>/dev/null | cut -d: -f6)"
      [ -n "$home" ] || home="/home/${user}"
      printf '%s\n' "${home}/.local/share/CodeBuddyExtension/Data/Public/auth"
      ;;
    *)
      printf '%s\n' ""
      ;;
  esac
}

# 幂等写 .env 的一个键：存在则替换，不存在则追加，值为空则删除该行。
upsert_env() {
  local key="$1" value="$2" file="$ENV_FILE"
  [ -f "$file" ] || touch "$file"
  local tmp
  tmp="$(mktemp)"
  local found=0
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      "$key="*|"# $key="*)
        if [ -n "$value" ]; then
          printf '%s=%s\n' "$key" "$value" >> "$tmp"
        fi
        found=1
        ;;
      *) printf '%s\n' "$line" >> "$tmp" ;;
    esac
  done < "$file"
  if [ -n "$value" ] && [ "$found" -eq 0 ]; then
    printf '\n# WorkBuddy 桌面端账号切换（由 enable-desktop-switch.sh 自动设置）\n' >> "$tmp"
  fi
  if [ -n "$value" ] && [ "$found" -eq 0 ]; then
    printf '%s=%s\n' "$key" "$value" >> "$tmp"
  fi
  mv "$tmp" "$file"
}

if [ "$MODE" = "disable" ]; then
  upsert_env WB_DESKTOP_AUTH_HOST ""
  upsert_env WB_DESKTOP_AUTH_DIR ""
  ok "已从 ${ENV_FILE} 移除桌面切换配置（compose 将挂 /dev/null，界面置灰）"
  info "若正在运行容器，请执行：docker compose up -d 重建后生效"
  exit 0
fi

AUTH_DIR="$CUSTOM_PATH"
if [ -z "$AUTH_DIR" ]; then
  AUTH_DIR="$(detect_auth_dir)"
fi

if [ -z "$AUTH_DIR" ]; then
  warn "未能识别当前系统，无法自动设置；请用 --path 手动指定 auth 目录。"
  exit 1
fi

if [ ! -d "$AUTH_DIR" ]; then
  warn "检测到的桌面 auth 目录不存在：${AUTH_DIR}"
  warn "本机可能未安装 WorkBuddy 桌面端，或桌面端属于别的用户。"
  warn "确认路径后可用 --path 指定；装好桌面端后重跑本脚本即可。"
  exit 1
fi

upsert_env WB_DESKTOP_AUTH_HOST "$AUTH_DIR"
upsert_env WB_DESKTOP_AUTH_DIR "$AUTH_DIR"
ok "检测到桌面 auth 目录：${AUTH_DIR}"
ok "已写入 ${ENV_FILE}:"
ok "  WB_DESKTOP_AUTH_HOST=${AUTH_DIR}  (Docker compose 挂载)"
ok "  WB_DESKTOP_AUTH_DIR=${AUTH_DIR}   (原生 service 直读)"
echo ""
info "下一步：docker compose up -d 重建容器，然后打开账号页即可看到切换按钮。"
