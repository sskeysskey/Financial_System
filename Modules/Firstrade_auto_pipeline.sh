#!/bin/bash
# 串联执行：Firstrade_auto → Backup_Syncing → sync_to_server
# 每一步的输出同时显示在终端，并写入日志文件

set -o pipefail

PY="/Library/Frameworks/Python.framework/Versions/Current/bin/python3"
FT_PY="/Users/yanzhang/Coding/Financial_System/Modules/Firstrade_auto.py"
BACKUP_PY="/Users/yanzhang/Coding/Financial_System/Operations/Backup_Syncing.py"
SYNC_SH="/Users/yanzhang/Coding/sh/sync_to_server.sh"

LOG_DIR="/Users/yanzhang/Coding/Logs/pipeline"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/pipeline_$(date +%Y%m%d_%H%M%S).log"

log() {
    echo "[$(date '+%H:%M:%S')] $*" | tee -a "$LOG"
}

# 用法：run_step "步骤名" 命令 参数...
# 返回该命令的真实退出码
run_step() {
    local name="$1"; shift
    log "===== 开始：$name ====="
    "$@" 2>&1 | tee -a "$LOG"
    local rc=${PIPESTATUS[0]}
    log "===== 结束：$name（退出码 $rc）====="
    return "$rc"
}

log "流水线开始，日志文件：$LOG"

# 第 1 步：Firstrade 自动化（原样传递参数，例如 --force）
run_step "1/3 Firstrade 自动化" "$PY" "$FT_PY" "$@"
rc=$?
if [ $rc -ne 0 ]; then
    log "❌ Firstrade 步骤失败（退出码 $rc），后续步骤已跳过"
    exit $rc
fi

# 第 2 步：备份（必须先于同步，因为它会更新 LocalServer 里的文件）
run_step "2/3 备份同步 Backup_Syncing" "$PY" "$BACKUP_PY"
rc=$?
if [ $rc -ne 0 ]; then
    log "❌ 备份步骤失败（退出码 $rc），跳过服务器同步"
    exit $rc
fi

# 第 3 步：同步到云服务器并重启服务
run_step "3/3 同步到服务器 sync_to_server" /bin/bash "$SYNC_SH"
rc=$?
if [ $rc -ne 0 ]; then
    log "❌ 服务器同步步骤失败（退出码 $rc）"
    exit $rc
fi

log "🎉 全部步骤完成"
exit 0