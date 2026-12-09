"""孙进程：记录自己的 PID 并持续写标记文件（用来验证"进程树被回收"）。"""
import os
import sys
import time

MARKER = sys.argv[1]
PIDFILE = sys.argv[2] if len(sys.argv) > 2 else ""
if PIDFILE:
    with open(PIDFILE, "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
while True:
    with open(MARKER, "a", encoding="utf-8") as f:
        f.write("g\n")
    time.sleep(0.05)
