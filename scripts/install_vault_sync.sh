#!/bin/bash
# ============================================================
# 安装/卸载「札记库 → Obsidian vault」自动同步的 launchd 用户代理
#
# 用法:
#   bash scripts/install_vault_sync.sh                        # 装（默认 ~/Documents/ScholarVault）
#   bash scripts/install_vault_sync.sh ~/path/to/MyVault      # 指定 vault
#   bash scripts/install_vault_sync.sh --uninstall
#
# 触发方式：监视 output/scholar_notes/literature_index.json，一变就同步（非定时）。
#
# ⚠️ macOS TCC：仓库或 vault 在 ~/Documents 下时，launchd 后台任务需要一次性
#    「完全磁盘访问权限」授权。授权绑定 python 实体二进制、与参数无关，所以
#    weekly digest 已授权过的话这里无需再授权（脚本结尾会判断并提示）。
#
# 安装后验证:
#   launchctl kickstart gui/$(id -u)/com.xlbd.scholar-vault
#   tail -f ~/Library/Logs/xlbd-scholar-digest/cron_vault.log
# ============================================================
set -euo pipefail

LABEL="com.xlbd.scholar-vault"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PLIST_TEMPLATE="${REPO_ROOT}/config/launchd/${LABEL}.plist"
PLIST_TARGET="${HOME}/Library/LaunchAgents/${LABEL}.plist"
LOG_DIR="${HOME}/Library/Logs/xlbd-scholar-digest"   # 与 weekly/monthly 同一日志目录
GUI_DOMAIN="gui/$(id -u)"

if [[ "${1:-}" == "--uninstall" ]]; then
    launchctl bootout "${GUI_DOMAIN}/${LABEL}" 2>/dev/null || true
    rm -f "${PLIST_TARGET}"
    echo "✅ 已卸载 ${LABEL}（vault 内容与 git 历史都不动）"
    exit 0
fi

VAULT_DIR="$(cd "${1:-${HOME}/Documents/ScholarVault}" 2>/dev/null && pwd || true)"
if [[ -z "${VAULT_DIR}" ]]; then
    echo "❌ vault 目录不存在：${1:-${HOME}/Documents/ScholarVault}" >&2
    echo "   先手工跑一次生成：PYTHONPATH=. python scripts/build_vault.py --vault-dir <目录>" >&2
    exit 1
fi

# 监视的是索引文件；它不存在说明札记库还没建索引，装了也只会空转
INDEX="${REPO_ROOT}/output/scholar_notes/literature_index.json"
if [[ ! -f "${INDEX}" ]]; then
    echo "❌ 找不到索引：${INDEX}" >&2
    echo "   先跑：PYTHONPATH=. python scripts/notes_index.py" >&2
    exit 1
fi

# 解析真实 python 二进制（穿透 symlink：TCC 授权认实际可执行文件）
PYTHON_BIN="${PYTHON_BIN:-$(command -v python3 || true)}"
if [[ -z "${PYTHON_BIN}" ]]; then
    echo "❌ 未找到 python3，请设置 PYTHON_BIN 环境变量" >&2
    exit 1
fi
PYTHON_REAL="$(readlink -f "${PYTHON_BIN}")"

echo "仓库路径: ${REPO_ROOT}"
echo "vault:    ${VAULT_DIR}"
echo "Python:   ${PYTHON_REAL}"
echo "日志目录: ${LOG_DIR}"

if [[ ! -d "${VAULT_DIR}/.git" ]]; then
    echo ""
    echo "⚠️ vault 未 git init：自动同步会写盘但没有回滚点。强烈建议先执行"
    echo "   git -C \"${VAULT_DIR}\" init && git -C \"${VAULT_DIR}\" add -A && git -C \"${VAULT_DIR}\" commit -m 基线"
fi

mkdir -p "${HOME}/Library/LaunchAgents" "${LOG_DIR}"

sed -e "s|__REPO_ROOT__|${REPO_ROOT}|g" \
    -e "s|__PYTHON_BIN__|${PYTHON_REAL}|g" \
    -e "s|__LOG_DIR__|${LOG_DIR}|g" \
    -e "s|__VAULT_DIR__|${VAULT_DIR}|g" \
    "${PLIST_TEMPLATE}" > "${PLIST_TARGET}"
plutil -lint "${PLIST_TARGET}" >/dev/null   # 占位符替换出语法错时，早于 bootstrap 报出来

# 重新加载（幂等：先卸载旧的再装载）
launchctl bootout "${GUI_DOMAIN}/${LABEL}" 2>/dev/null || true
launchctl bootstrap "${GUI_DOMAIN}" "${PLIST_TARGET}"

echo ""
echo "✅ 已安装 ${LABEL}（索引一变即同步 vault，节流 120s）"
echo ""
if [[ -f "${HOME}/Library/LaunchAgents/com.xlbd.scholar-digest.plist" ]]; then
    echo "   ℹ️ 检测到 weekly digest 已安装：TCC 授权绑定 python 二进制，此处无需重复授权。"
elif [[ "${REPO_ROOT}" == "${HOME}/Documents/"* || "${VAULT_DIR}" == "${HOME}/Documents/"* ]]; then
    echo "   ⚠️ 仓库或 vault 位于受 macOS 隐私保护的目录，需一次性授权："
    echo "      系统设置 > 隐私与安全性 > 完全磁盘访问权限 > ➕ 添加："
    echo "      ${PYTHON_REAL}"
    echo "      （对话框中按 Cmd+Shift+G 粘贴上面的路径）"
fi
echo "   验证:     launchctl kickstart ${GUI_DOMAIN}/${LABEL}"
echo "   看日志:   tail -f ${LOG_DIR}/cron_vault.log"
echo "   手工同步: PYTHONPATH=. python scripts/sync_vault.py --vault-dir \"${VAULT_DIR}\""
echo "   卸载:     bash scripts/install_vault_sync.sh --uninstall"
