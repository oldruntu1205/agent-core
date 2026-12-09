"""路径与标识符的安全边界（P0-03）。

模型能影响两类落盘路径，历史实现都只做了"看起来像路径"的假设：

  1. 子任务 ID —— 由规划模型生成，历史实现（core/team.py 旧版）直接
     `os.path.join(base, run.id, "tasks", f"{t.id}.md")`，于是 `id="../../x"` 就能写到
     工作区之外，也能覆盖别的任务/别的 run 的交付物。
  2. 交付物目录 —— 由 run_id 拼出来，同样没有做"解析后仍在授权根内"的校验。

本模块给出两条确定性规则，**只做校验，不做修复**：

  - `validate_id()`：外部（模型/外部 API）给的 ID 必须是严格格式；不可信就拒绝，
    不由系统"猜一个能用的名字"——猜出来的名字会让调用方以为它给的 ID 生效了。
  - `safe_join()`：解析（含符号链接/Junction/`..`）后的绝对路径必须仍在授权根内，
    否则拒绝。Windows 上额外拒绝保留设备名与以点/空格结尾的名字（`con.md`、
    `foo.` 在 Windows 会被 API 规范化成别的路径）。

失败一律抛 `PathSecurityError`（fail-closed），调用方按"拒绝执行"处理。
"""
from __future__ import annotations

import os
import re
import unicodedata

# 严格 ID：首字符必须是字母/数字，其后只允许字母、数字、`.`、`_`、`-`。
# 不含路径分隔符、空格、控制字符、Windows 保留字符（: * ? " < > |）。
ID_MAX_LEN = 64
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,%d}$" % (ID_MAX_LEN - 1))

# Windows 保留设备名（大小写不敏感；带扩展名同样被占用，如 con.md）
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
_WIN_RESERVED |= {f"COM{i}" for i in range(1, 10)}
_WIN_RESERVED |= {f"LPT{i}" for i in range(1, 10)}


class PathSecurityError(PermissionError):
    """路径或标识符越界/非法。调用方必须拒绝执行，不得降级为"换个名字继续"。"""


def _is_windows() -> bool:
    return os.name == "nt"


def validate_id(value, field: str = "id") -> str:
    """校验外部提供的 ID（任务 ID / run ID / 归档 ID），返回原值，非法即拒绝。

    接受：`t1`、`run-old`、`a.b_c-1`（与既有交付物目录命名兼容）
    拒绝：绝对路径、含分隔符、`.`/`..`、父目录引用、保留字符/设备名、
          以点或空格结尾、Unicode 控制字符、超长。
    """
    s = "" if value is None else str(value)
    if not s:
        raise PathSecurityError(f"{field} 为空")
    if len(s) > ID_MAX_LEN:
        raise PathSecurityError(f"{field} 过长（>{ID_MAX_LEN}）: {s[:80]!r}")
    if any(unicodedata.category(ch)[0] == "C" for ch in s):
        raise PathSecurityError(f"{field} 含控制字符: {s!r}")
    # 绝对路径 / 盘符 / UNC / 分隔符（先于正则判断，错误信息更明确）
    if os.path.isabs(s) or s.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", s):
        raise PathSecurityError(f"{field} 不能是绝对路径: {s!r}")
    if "/" in s or "\\" in s:
        raise PathSecurityError(f"{field} 不能包含路径分隔符: {s!r}")
    if ".." in s:                        # 单段内也不允许，避免任何"父目录"联想被当作合法
        raise PathSecurityError(f"{field} 不能包含父目录引用（..）: {s!r}")
    if not ID_RE.match(s):
        raise PathSecurityError(f"{field} 含非法字符（仅允许字母数字 . _ -）: {s!r}")
    # 保留名/结尾点空格按 Windows 规则**在所有平台**校验：同一份计划在 Win/Linux 上必须
    # 得到同样的接受/拒绝结论（否则 CI 与本地行为不一致，归档包名也会因平台而异）。
    if s.endswith(".") or s.endswith(" "):
        raise PathSecurityError(f"{field} 不能以点或空格结尾（Windows 会改写）: {s!r}")
    base = s.split(".", 1)[0].upper()
    if base in _WIN_RESERVED:
        raise PathSecurityError(f"{field} 是 Windows 保留设备名: {s!r}")
    return s


def resolve_user_path(path) -> str:
    """`~` 展开 + 规范化为绝对路径（不要求存在）。"""
    return os.path.abspath(os.path.expanduser(str(path)))


def _real(path: str) -> str:
    """解析符号链接 / Junction / `..` 后的真实路径；路径不存在时也能工作。"""
    return os.path.realpath(os.path.abspath(os.path.expanduser(str(path))))


def _norm(path: str) -> str:
    # Windows 文件系统大小写不敏感：比较前统一 case，避免 "C:\\A" 与 "c:\\a" 被当成两处
    return os.path.normcase(os.path.normpath(_real(path)))


def is_inside(base, path) -> bool:
    """path（解析符号链接后）是否等于 base 或位于 base 之内。"""
    b, p = _norm(str(base)), _norm(str(path))
    return p == b or p.startswith(b + os.sep)


def safe_join(base, *parts, field: str = "path") -> str:
    """把不可信的若干段拼到 base 下，并保证解析后仍在 base 内。

    每个 part 必须是**单段**：含有 `/` 或 `\\` 一律拒绝。
    反斜杠在 POSIX 上是合法文件名字符 —— 只在 Windows 上才当分隔符；如果按平台判断，
    同一份输入在 Win/Linux 会得到不同结论（CI 上就是这样暴露的：`"..\\x"` 在 Linux
    被当普通文件名接受，在 Windows 被拒绝）。这里统一按最严的跨平台语义处理。

    返回**解析后**的绝对路径（调用方拿它落盘就不会再被链接改写）。
    """
    for p in parts:
        s = str(p)
        if os.path.isabs(s) or s.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", s):
            raise PathSecurityError(f"{field} 不能是绝对路径: {s!r}")
        if "/" in s or "\\" in s:
            raise PathSecurityError(f"{field} 必须是单段路径（不允许分隔符）: {s!r}")
    target = os.path.join(_real(str(base)), *[str(p) for p in parts])
    if not is_inside(base, target):
        raise PathSecurityError(f"{field} 越出授权根 {base}: {target}")
    return _real(target)


def assert_inside(base, path, field: str = "path") -> str:
    """校验一个已有路径仍在 base 内（不拼接），返回解析后的绝对路径。"""
    rp = _real(str(path))
    if not is_inside(base, path):
        raise PathSecurityError(f"{field} 越出授权根 {base}: {rp}")
    return rp


def sanitize_filename(name: str, *, fallback: str = "untitled", max_len: int = 120) -> str:
    """把任意字符串压成一个安全的单段文件名（保留可读性，不用于外部 ID）。"""
    s = unicodedata.normalize("NFKC", str(name or "")).replace("\\", "/").split("/")[-1]
    s = re.sub(r'[<>:"|?*\x00-\x1f]', "_", s).strip(" .")
    if len(s) > max_len:
        s = s[:max_len].rstrip(" .")
    if not s or s in (".", ".."):
        s = fallback
    if _is_windows() and s.split(".", 1)[0].upper() in _WIN_RESERVED:
        s = "_" + s
    return s
