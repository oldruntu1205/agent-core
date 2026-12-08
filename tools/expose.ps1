<#
  把本机控制台暴露给「你自己的设备」（走 Tailscale，不映射公网端口）。

  安全边界：
    - 只有同一个 tailnet 里的设备能访问；不开放公网、不改路由器端口
    - 必须带口令：CONSOLE_TOKEN 写在 .env（gitignored），页面首次打开输入一次即记住
    - 这个控制台能提交会在本机执行命令的任务，所以「谁能访问」只有你决定

  用法：
    powershell -ExecutionPolicy Bypass -File tools\expose.ps1            # 生成/复用口令 + 起 serve + 打印地址
    powershell -ExecutionPolicy Bypass -File tools\expose.ps1 -Rotate    # 轮换口令（旧口令立即失效）
    powershell -ExecutionPolicy Bypass -File tools\expose.ps1 -Stop      # 撤销暴露

  幂等：重复执行只会确认口令存在、服务在跑、serve 已配置。
#>
param(
    [int]$Port = 8787,
    [switch]$Stop,
    [switch]$Rotate
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$envFile = Join-Path $root ".env"
$tsExe = "C:\Program Files\Tailscale\tailscale.exe"

function Get-TokenFromEnv {
    if (-not (Test-Path $envFile)) { return $null }
    $line = Get-Content $envFile -Encoding UTF8 | Where-Object { $_ -match '^\s*CONSOLE_TOKEN\s*=' } | Select-Object -First 1
    if (-not $line) { return $null }
    return ($line -replace '^\s*CONSOLE_TOKEN\s*=', '').Trim().Trim('"')
}

function Set-TokenInEnv([string]$value) {
    $lines = @()
    if (Test-Path $envFile) { $lines = @(Get-Content $envFile -Encoding UTF8) }
    $hit = $false
    $out = foreach ($l in $lines) {
        if ($l -match '^\s*CONSOLE_TOKEN\s*=') { $hit = $true; "CONSOLE_TOKEN=$value" } else { $l }
    }
    if (-not $hit) { $out = @($out) + "CONSOLE_TOKEN=$value" }
    Set-Content -Path $envFile -Value $out -Encoding UTF8
}

function Restart-Console {
    $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    foreach ($c in $conns) {
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$($c.OwningProcess)" -ErrorAction SilentlyContinue
        if ($p -and $p.CommandLine -match 'main\.py\s+serve') {
            Write-Host "  停止旧控制台 PID=$($c.OwningProcess)"
            Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
        } elseif ($p) {
            throw "端口 $Port 被别的进程占用（PID=$($c.OwningProcess)：$($p.CommandLine)），先处理它再跑本脚本"
        }
    }
    Start-Sleep -Milliseconds 800
    $out = Join-Path $env:TEMP "agent_core_serve.out.log"
    $err = Join-Path $env:TEMP "agent_core_serve.err.log"
    Start-Process -FilePath "python" -ArgumentList "main.py", "serve" -WorkingDirectory $root `
        -RedirectStandardOutput $out -RedirectStandardError $err -WindowStyle Hidden
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 500
        if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) {
            Write-Host "  控制台已启动：http://127.0.0.1:$Port/"
            return
        }
    }
    throw "控制台没起来，看日志：$err"
}

function Get-TailnetHost {
    $json = & $tsExe status --json | ConvertFrom-Json
    return $json.Self.DNSName.TrimEnd('.')
}

if ($Stop) {
    & $tsExe serve reset
    Write-Host "已撤销 Tailscale serve（控制台仍只在本机 127.0.0.1:$Port 可用）"
    exit 0
}

# 1) 口令：没有就生成，-Rotate 强制换
$token = if ($Rotate) { $null } else { Get-TokenFromEnv }
if (-not $token -or $token.Length -lt 16) {
    $token = (& python -c "import secrets;print(secrets.token_urlsafe(32))").Trim()
    Set-TokenInEnv $token
    Write-Host "  已写入新口令到 .env（CONSOLE_TOKEN，长度 $($token.Length)）"
}
$env:CONSOLE_TOKEN = $token      # 让随后启动的子进程继承

# 2) 本机确认服务可用（带口令）
Restart-Console
$hdr = @{ Authorization = "Bearer $token" }
try {
    $st = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/api/status" -Headers $hdr -TimeoutSec 10
    Write-Host ("  自检：执行器 {0}/{1} 可用；今日 ¥{2}" -f `
        (($st.harnesses | Where-Object { $_.healthy -ne $false }).Count), $st.harnesses.Count, $st.today_cost)
} catch {
    throw "带口令访问 /api/status 失败：$($_.Exception.Message)"
}

# 3) Tailscale serve（HTTPS，仅 tailnet 内可见）
Write-Host "  配置 tailscale serve ..."
& $tsExe serve --bg --https=443 "http://127.0.0.1:$Port"
if ($LASTEXITCODE -ne 0) {
    Write-Host "⛔ tailscale serve 失败：需要在 Tailscale 管理台为该 tailnet 开启 HTTPS/MagicDNS 后重试" -ForegroundColor Red
    exit 2
}
$hostName = Get-TailnetHost

Write-Host ""
Write-Host "========== 对外入口已就绪（仅你的 tailnet 可访问）==========" -ForegroundColor Green
Write-Host "  地址： https://$hostName/"
Write-Host "  口令： 见 .env 的 CONSOLE_TOKEN（本脚本不回显）"
Write-Host "  其它设备：装 Tailscale 并用同一账号登录 → 打开上面的地址 → 粘贴口令"
Write-Host "  撤销： powershell -ExecutionPolicy Bypass -File tools\expose.ps1 -Stop"
Write-Host "=========================================================="
