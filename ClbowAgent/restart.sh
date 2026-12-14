#!/bin/bash
# ClbowAgent（全豆包版）服务器重启脚本 —— 部署目录 /root/work
#
# 为什么重启逻辑放在脚本里、而不是 ssh 单行命令里：
#   ssh 单行命令由远端 bash -c 执行，命令串里若含 "src.run_websocket" 字样，
#   pkill -f 会匹配到 bash 自己并把它杀掉（nohup 段就不执行了）。
#   本脚本进程 cmdline 只有 "bash .../restart.sh"，不含该字样，pkill 安全。
#
# ⚠ 只在 /root/work 范围内操作；不触碰 8000（orchard_pet）与 8080（smart_pet）。

APP_DIR=/root/work
cd "$APP_DIR" || exit 1
mkdir -p logs

# 1) 先按 pid 文件杀旧进程
if [ -f logs/service.pid ]; then
    OLD_PID=$(cat logs/service.pid)
    if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
        kill -9 "$OLD_PID" 2>/dev/null
    fi
    rm -f logs/service.pid
fi

# 2) 兜底：按进程名杀本项目 venv 起的 run_websocket。
#    用 [s]rc.run_websocket 方括号写法，避免正则匹配到脚本/命令行自身。
pkill -9 -f '/root/work/.*[s]rc.run_websocket' 2>/dev/null
sleep 1

# 3) 启动：nohup 把 stdout/stderr 落到 logs/service.log（崩溃堆栈在这）
nohup .venv/bin/python -m src.run_websocket > logs/service.log 2>&1 &
echo $! > logs/service.pid
echo "restarted pid=$(cat logs/service.pid) app_dir=$APP_DIR"
