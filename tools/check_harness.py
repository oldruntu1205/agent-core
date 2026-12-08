"""在你自己的电脑上运行: python tools/check_harness.py
检查各 harness 是否装好、在 PATH 里，以及版本"""
import shutil, subprocess

CHECKS = {
    "node":      ["node", "--version"],
    "codex":     ["codex", "--version"],
    "openclaw":  ["openclaw", "--version"],
    "hermes":    ["hermes", "acp", "--check"],
    "dsh":       ["dsh", "--version"],
    "codebuddy": ["codebuddy", "--version"],
}
for name, cmd in CHECKS.items():
    path = shutil.which(cmd[0])
    if not path:
        print(f"❌ {name:10} 未找到（没装或不在 PATH）")
        continue
    try:
        out = subprocess.run([path, *cmd[1:]], capture_output=True, text=True, timeout=30)
        msg = (out.stdout or out.stderr).strip().splitlines()
        print(f"✅ {name:10} {path}  {msg[0] if msg else ''}")
    except Exception as e:
        print(f"⚠️ {name:10} {path}  运行失败: {e}")
