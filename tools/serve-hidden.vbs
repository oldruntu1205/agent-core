' 独立启动本机控制台：进程不随调用它的终端/工具退出（真·后台）
' 用法：wscript //nologo tools\serve-hidden.vbs
' 继承调用者的环境变量（CONSOLE_HOST / CONSOLE_PORT / CONSOLE_TOKEN）
Option Explicit
Dim fso, sh, root, log
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
root = fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName))
sh.CurrentDirectory = root
log = sh.ExpandEnvironmentStrings("%TEMP%") & "\agent_core_serve.log"
sh.Run "cmd /c python main.py serve >> """ & log & """ 2>&1", 0, False
