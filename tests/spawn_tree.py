"""被监督的测试进程：自己再拉起一个孙进程，两者都持续写同一个标记文件。

用法：python spawn_tree.py <marker_path> [pid_path]
"""
import os
import subprocess
import sys
import time

MARKER = sys.argv[1]
PIDFILE = sys.argv[2] if len(sys.argv) > 2 else ""
HERE = os.path.dirname(os.path.abspath(__file__))

child = subprocess.Popen([sys.executable, os.path.join(HERE, "spawn_tree_grand.py"), MARKER, PIDFILE])
while True:
    with open(MARKER, "a", encoding="utf-8") as f:
        f.write("p\n")
    time.sleep(0.05)
