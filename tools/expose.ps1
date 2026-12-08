<#
  控制台访问方式切换（不绑定任何特定传输，Tailscale 只是可选项之一）

    powershell -ExecutionPolicy Bypass -File tools\expose.ps1                  # 默认：仅本机 127.0.0.1
    ... -Mode lan                                                             # 局域网：手机/AirPlay 同 Wi-Fi 可访问
    ... -Mode lan -OpenFirewall                                               # 同时放行 Windows 防火墙（需管理员）
    ... -Mode tailscale                                                       # 可选：Tailscale 私有网 HTTPS
    ... -Mode local  或  -Stop                                                # 收起，回到仅本机
    ... -Rotate                                                               # 轮换口令（旧口令立即失效）

  安全边界：非本机访问一律要求口令（.env 的 CONSOLE_TOKEN，≥16 位），否则拒绝启动。
  口令不回显；页面首次打开用 #t=<token> 或登录框粘贴一次即可。
#>
param(
    [ValidateSet("local", "lan", "tailscale")]
    [string]$Mode = "local",
    [int]$Port = 8787,
    [switch]$OpenFirewall,
    [switch]$Rotate,
    [switch]$Stop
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

function Stop-Console {
    $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    foreach ($c in $conns) {
        $p = Get-CimInstance Win32_Process -Filter "ProcessId=$($c.OwningProcess)" -ErrorAction SilentlyContinue
        if ($p -and $p.CommandLine -match 'main\.py\s+serve') {
            Write-Host "  停止旧控制台 PID=$($c.OwningProcess)"
            Stop-Process -Id $c.OwningProcess -Force -ErrorAction SilentlyContinue
        } elseif ($p) {
            throw "端口 $Port 被别的进程占用（PID=$($c.OwningProcess)：$($p.CommandLine)）"
        }
    }
    Start-Sleep -Milliseconds 800
}

function Start-Console([string]$hostAddr) {
    $env:CONSOLE_HOST = $hostAddr
    $env:CONSOLE_PORT = "$Port"
    & cmd /c "`"$(Join-Path $root 'tools\serve.cmd')`"" | Out-Null
    for ($i = 0; $i -lt 24; $i++) {
        Start-Sleep -Milliseconds 500
        if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) {
            Write-Host "  已启动：监听 $hostAddr`:$Port（日志 $env:TEMP\agent_core_serve.log）"
            return
        }
    }
    throw "控制台没起来，看日志：$env:TEMP\agent_core_serve.log"
}

function Test-Local {
    param([string]$url, [string]$token)
    $code = (curl.exe -s -o NUL -w "%{http_code}" --max-time 10 -H "Authorization: Bearer $token" "$url/api/status")
    if ($code -eq "200") { return "OK（带口令 200）" }
    return "HTTP $code"
}

function Get-LanIps {
    # 只列「真局域网」：过滤回环、Tailscale、虚拟网卡（VirtualBox/WSL/TUN 之类）
    Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object {
            $_.IPAddress -notmatch '^(127\.|169\.254\.)'
            $_.InterfaceAlias -notmatch 'Tailscale|vEthernet|VirtualBox|Loopback|TUN|WSL|Clash'
        } |
        ForEach-Object { "$($_.IPAddress)  [$($_.InterfaceAlias)]" } |
        Select-Object -Unique
}

# ---- 口令 ----
$token = if ($Rotate) { $null } else { Get-TokenFromEnv }
if (-not $token -or $token.Length -lt 16) {
    $token = (& python -c "import secrets;print(secrets.token_urlsafe(32))").Trim()
    Set-TokenInEnv $token
    Write-Host "  已写入新口令到 .env（CONSOLE_TOKEN）"
}
$env:CONSOLE_TOKEN = $token

# ---- 收起 ----
if ($Stop -or $Mode -eq "local") {
    if (Test-Path $tsExe) { & $tsExe serve reset *> $null }
    Stop-Console
    Start-Console "127.0.0.1"
    Write-Host "`n========== 仅本机 ==========" -ForegroundColor Green
    Write-Host "  地址： http://127.0.0.1:$Port/"
    Write-Host "  自检： $(Test-Local "http://127.0.0.1:$Port" $token)"
    Write-Host "  对外： tools\expose.ps1 -Mode lan  或  -Mode tailscale"
    Write-Host "============================"
    exit 0
}

# ---- 局域网 ----
if ($Mode -eq "lan") {
    Stop-Console
    Start-Console "0.0.0.0"
    $ips = @(Get-LanIps)
    if ($OpenFirewall) {
        try {
            $ruleName = "Agent Core Console $Port"
            if (-not (Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue)) {
                New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Action Allow `
                    -Protocol TCP -LocalPort $Port -Profile Private | Out-Null
                Write-Host "  已添加入站规则（仅「专用网络」）：$ruleName"
            } else { Write-Host "  入站规则已存在：$ruleName" }
        } catch { Write-Host "  ⚠ 防火墙规则添加失败（可能不是管理员）：$($_.Exception.Message)" }
    }
    Write-Host "`n========== 局域网可访问（需口令）==========" -ForegroundColor Green
    foreach ($item in $ips) {
        $ip = ($item -split '\s+')[0]
        $desc = ($item -replace '^\S+\s*', '')
        $u = "http://${ip}:$Port"
        Write-Host ("  {0}   {1}   自检：{2}" -f $u, $desc, (Test-Local $u $token))
    }
    if (-not $ips) { Write-Host "  ⚠ 没找到局域网 IPv4 地址（先连上 Wi-Fi）" }
    Write-Host "  口令： .env 的 CONSOLE_TOKEN（页面首次打开粘贴一次）"
    if (-not $OpenFirewall) {
        Write-Host "  手机打不开时多半是防火墙：再跑一次加 -OpenFirewall（需管理员）"
    }
    Write-Host "  收起： tools\expose.ps1 -Mode local"
    Write-Host "=========================================="
    exit 0
}

# ---- Tailscale（可选）----
if ($Mode -eq "tailscale") {
    if (-not (Test-Path $tsExe)) {
        Write-Host "⛔ 本机没装 Tailscale。可以改用：" -ForegroundColor Red
        Write-Host "   tools\expose.ps1 -Mode lan          （手机同一 Wi-Fi，无需任何额外软件）"
        Write-Host "   或自建反代（nginx/caddy）到 127.0.0.1:$Port 并自带证书"
        exit 2
    }
    Stop-Console
    Start-Console "127.0.0.1"
    & $tsExe serve --bg --https=443 "http://127.0.0.1:$Port"
    if ($LASTEXITCODE -ne 0) {
        Write-Host "⛔ tailscale serve 失败：确认管理台已开启 HTTPS/MagicDNS；或改用 -Mode lan" -ForegroundColor Red
        exit 2
    }
    $dns = (& $tsExe status --json | ConvertFrom-Json).Self.DNSName.TrimEnd('.')
    Write-Host "`n========== Tailscale 私有网 ==========" -ForegroundColor Green
    Write-Host "  地址： https://$dns/"
    Write-Host "  自检： $(Test-Local "https://$dns" $token)"
    Write-Host "  收起： tools\expose.ps1 -Stop"
    Write-Host "====================================="
    exit 0
}
