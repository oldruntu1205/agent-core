"""控制台监听地址解析（访问方式可切换、不绑定任何传输）：python tests/test_console_bind.py

覆盖：默认本机 / 环境变量优先于 config / 非回环必须带口令（≥16）/ 回环无口令可跑 /
端口来自环境变量 / 非法端口报错。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core.console import resolve_bind          # noqa: E402


def clean_env():
    for k in ("CONSOLE_HOST", "CONSOLE_PORT"):
        os.environ.pop(k, None)


def main():
    clean_env()

    h, p, t = resolve_bind({"console": {"host": "127.0.0.1", "port": 8787, "token": ""}})
    assert (h, p) == ("127.0.0.1", 8787), (h, p)
    print("✅ 默认：仅本机 127.0.0.1:8787，无口令也能跑")

    os.environ["CONSOLE_HOST"] = "0.0.0.0"
    os.environ["CONSOLE_PORT"] = "9000"
    h, p, _ = resolve_bind({"console": {"host": "127.0.0.1", "port": 8787, "token": "x" * 24}})
    assert (h, p) == ("0.0.0.0", 9000), (h, p)
    print("✅ 环境变量 CONSOLE_HOST/CONSOLE_PORT 优先于 config.yaml（不改配置文件即可切换访问方式）")

    try:
        resolve_bind({"console": {"port": 8787, "token": "short"}})
        raise AssertionError("非回环 + 短口令必须拒绝启动")
    except SystemExit as e:
        assert ("token" in str(e)) or ("口令" in str(e)), str(e)
    print("✅ 非回环地址 + 口令不足 16 位 → 拒绝启动（不会裸奔）")

    clean_env()
    os.environ["CONSOLE_HOST"] = "0.0.0.0"
    h, p, _ = resolve_bind({"console": {"port": 8787, "token": "x" * 16}})
    assert h == "0.0.0.0" and p == 8787, (h, p)
    print("✅ 非回环 + 口令达标 → 放行")

    clean_env()
    try:
        resolve_bind({"console": {"host": "0.0.0.0", "port": 8787, "token": "short"}})
        raise AssertionError("config 写了 0.0.0.0 且口令短，也必须拒绝")
    except SystemExit:
        pass
    print("✅ config.yaml 里直接写 0.0.0.0 但口令不足 → 同样拒绝（两条路径同一把锁）")

    try:
        os.environ["CONSOLE_PORT"] = "not-a-port"
        resolve_bind({"console": {}})
        raise AssertionError("非法端口应报错")
    except ValueError:
        pass
    finally:
        clean_env()
    print("✅ 非法端口 → 明确报错，不静默回落")


main()
print("\n✅ 控制台监听解析用例全部通过")
