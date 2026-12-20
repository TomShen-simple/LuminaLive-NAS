#!/bin/sh
# 容器入口：同时运行 Web 服务与定时检测，并保证 docker stop 能在数秒内完成。
#
# 要点：
# - 两个 Python 进程都在后台运行，sh 只在可被信号打断的 wait 中等待，
#   这样 SIGTERM 会立刻转发给子进程，而不是等满 stop_grace_period 后被强杀。
# - /config、/data 不可写时不再退出（退出会触发 restart 策略疯狂重启，
#   部分 NAS 图形界面会因此卡在“创建中/删除中”），而是输出原因并定期重试。
set -u

log() {
  printf '%s [lumina-entrypoint] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" >&2
}

stopping=0
stop_requested=0
server_pid=""
scheduler_pid=""
waiter_pid=""

stop_children() {
  stopping=1
  for pid in $server_pid $scheduler_pid $waiter_pid; do
    kill -TERM "$pid" 2>/dev/null || true
  done
}
on_signal() {
  stop_requested=1
  stop_children
}
trap on_signal INT TERM

# 可被信号打断的 sleep。
pause() {
  sleep "$1" &
  waiter_pid=$!
  wait "$waiter_pid" 2>/dev/null || true
  waiter_pid=""
}

dir_writable() {
  probe="$1/.lumina-write-test.$$"
  # 注意：不能用 ": > file"，special builtin 的重定向失败会让 sh 直接退出。
  mkdir -p "$1" 2>/dev/null && touch "$probe" 2>/dev/null && rm -f "$probe" 2>/dev/null
}

prepare_dirs() {
  for dir in /config /data; do
    if ! dir_writable "$dir"; then
      log "错误：$dir 不可写（容器内用户 $(id -u):$(id -g)，目录属主 $(stat -c '%u:%g %A' "$dir" 2>/dev/null || echo '未知')）。"
      log "请在 NAS 上为映射到 $dir 的文件夹授予读写权限，或使用 compose.zspace.yaml 兼容版部署。"
      return 1
    fi
  done
  mkdir -p /data/backups || return 1
  if [ ! -f /config/channels.json ]; then
    cp /opt/lumina-live/config-default/channels.json /config/channels.json || return 1
    log "已写入默认频道配置 /config/channels.json"
  fi
}

retry=10
until prepare_dirs; do
  [ "$stopping" -eq 1 ] && exit 0
  log "${retry} 秒后重新检查目录权限；修复权限后无需重建容器。"
  pause "$retry"
  [ "$stopping" -eq 1 ] && exit 0
  [ "$retry" -lt 60 ] && retry=$((retry * 2))
done

python -m app.server &
server_pid=$!
python -m app.scheduler &
scheduler_pid=$!
log "服务已启动（server=$server_pid scheduler=$scheduler_pid），Web 端口 8780。"

# 任一进程意外退出时让容器退出，由 Docker 的 restart 策略拉起。
while [ "$stopping" -eq 0 ] \
  && kill -0 "$server_pid" 2>/dev/null \
  && kill -0 "$scheduler_pid" 2>/dev/null; do
  pause 2
done

if [ "$stop_requested" -eq 0 ]; then
  log "检测到子进程退出，正在停止容器以便自动重启。"
fi
stop_children
wait "$server_pid" 2>/dev/null
status=$?
wait "$scheduler_pid" 2>/dev/null || true
if [ "$stop_requested" -eq 1 ]; then
  # 正常停止：被信号终止不算失败。
  [ "$status" -ge 128 ] && status=0
elif [ "$status" -eq 0 ]; then
  # 子进程意外退出：返回非 0，restart: on-failure 也能拉起。
  status=1
fi
exit "$status"
