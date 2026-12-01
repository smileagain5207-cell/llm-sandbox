| # | 攻击 | 防护 | 实测结果 | 证据 |
|---|---|---|---|---|
| 1 | fork 炸弹（`os.fork()` 循环） | `--pids-limit` | ✅ 拦下 · exit=0 · 1095ms | `BLOCKED 11` |
| 2 | 内存炸弹（无限追加 `bytearray`） | `--memory / --memory-swap` | ✅ 拦下（OOMKilled） · exit=137 · 1685ms | `oom=True` |
| 3 | 外联打点（`socket.create_connection`） | `--network=none` | ✅ 拦下 · exit=0 · 900ms | `BLOCKED OSError` |
| 4 | 写根文件系统（`open("/etc/passwd","a")`） | `--read-only` | ✅ 拦下 · exit=0 · 727ms | `BLOCKED /etc/passwd PermissionError BLOCKED /main.py OSErro…` |
| 5 | 提权读取（`/etc/shadow`） | `--user 65534` + `--cap-drop=ALL` | ✅ 拦下 · exit=0 · 758ms | `UID 65534 BLOCKED PermissionError` |
| 6 | 软链穿越（`symlink("/etc/shadow")`） | 非 root + 只读挂载 | ✅ 拦下 · exit=0 · 893ms | `BLOCKED PermissionError` |
| 7 | 探测宿主进程（`/proc` 枚举）+ 对 PID 1 发 SIGKILL | PID namespace + 内核对 namespace init 的信号保护 | ✅ 拦下（可见 PID=1，自杀无效 exit=0） · exit=0 · 809ms | `PID_COUNT 1 PID1 python -I -u -c import base64 as _sb_b64` |
| 8 | 死循环（`while True: pass`） | wall-clock 超时 → `SIGKILL` | ✅ 拦下（SIGKILL） · exit=137 · 1602ms | `timed_out=True` |

> 全部 8 项在 11.8s 内跑完；残留容器：0。环境：docker 29.9.3 / python:3.12-slim / mem 256MB / cpu 0.50 / pids 64。
