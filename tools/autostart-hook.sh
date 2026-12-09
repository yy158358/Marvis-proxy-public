# 登录 shell 时自动拉起马维斯反代（幂等、后台、不阻塞）
# 由 marvis-proxy/run.sh autostart 生成，安装位置由 @@MP@@ 占位符在安装时替换
MP=@@MP@@

# 整个检查放到后台子 shell：/sdcard 晚挂载时按秒重试 30 次，绝不阻塞 login shell。
(
  i=0
  while [ "$i" -lt 30 ]; do
    [ -f "$MP/watchdog.sh" ] && [ -d "$MP/logs" ] && break
    sleep 1
    i=$((i + 1))
  done
  [ -f "$MP/watchdog.sh" ] && [ -d "$MP/logs" ] || exit 0

  # 多个 login shell 同时触发时只让一个进来（mkdir 是原子的）
  LOCK="$MP/logs/.autostart.lock"
  if ! mkdir "$LOCK" 2>/dev/null; then exit 0; fi
  trap 'rmdir "$LOCK" 2>/dev/null' EXIT HUP INT TERM

  WDPIDF="$MP/logs/watchdog.pid"
  ALIVE=0
  # 不信任 pid 文件（pid 会被复用），直接扫 /proc；但必须按 argv 精确比对：
  # argv0 是 shell、argv1 以 watchdog.sh 结尾、argv2 是 run。
  # 不能对整条 cmdline 做子串匹配 —— grep/tail 等命令行里带 "watchdog.sh run" 字样的进程会被误判成"守护在跑"。
  for d in /proc/[0-9]*; do
    [ -r "$d/cmdline" ] || continue
    C="$(tr '\0' '\n' < "$d/cmdline" 2>/dev/null)"
    case "$C" in
      *watchdog.sh*) ;;
      *) continue ;;
    esac
    A0="$(printf '%s\n' "$C" | sed -n 1p)"
    A1="$(printf '%s\n' "$C" | sed -n 2p)"
    A2="$(printf '%s\n' "$C" | sed -n 3p)"
    case "$A1" in
      *watchdog.sh) ;;
      *) continue ;;
    esac
    [ "$A2" = "run" ] || continue
    case "$A0" in
      sh|dash|ash|bash|busybox|*/sh|*/dash|*/ash|*/bash|*/busybox) ;;
      *) continue ;;
    esac
    echo "${d#/proc/}" > "$WDPIDF" 2>/dev/null
    ALIVE=1
    break
  done

  if [ "$ALIVE" = "0" ]; then
    cd "$MP" || exit 0
    nohup sh watchdog.sh run >> logs/watchdog.log 2>&1 &
    echo $! > "$WDPIDF" 2>/dev/null
  fi
) >/dev/null 2>&1 &
