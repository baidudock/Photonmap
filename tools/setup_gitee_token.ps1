<#
.SYNOPSIS
  把 Gitee 私人令牌存进 Windows 凭据管理器 —— 设一次，之后永不再问。

.DESCRIPTION
  为什么需要这个脚本：
    release_sync.py 原先只读进程环境变量 GITEE_TOKEN。但从「双击的 exe」
    或从别的工作台启动的进程，继承的是启动那一刻的环境块快照 ——
    你随后在自己终端里设的变量，那个进程永远看不到。于是每次发版都要
    重新授权一次，令牌还得经手对话。

    这个脚本把令牌写进 Windows 凭据管理器（由 Windows 用 DPAPI 加密，
    当前用户 + 当前机器才解得开），之后任何进程启动时都能自动取到：
      - 你自己的终端
      - 双击的 PhotonMap.exe
      - 我在 WorkBuddy 里跑的脚本

  令牌全程不落明文文件、不进仓库、不进命令行参数、不进日志。

  凭据条目：protocol=https / host=gitee-token.photonmap.local / username=photonmap-release-sync
  （刻意不用 host=gitee.com —— 那个 host 下有你自己的 gitee 密码条目，共用会互相覆盖）

.EXAMPLE
  .\tools\setup_gitee_token.ps1
  # 粘贴令牌（屏幕不显示）→ 回车

.EXAMPLE
  # 查看当前令牌来源，不改任何东西
  .\tools\setup_gitee_token.ps1 -Show

.EXAMPLE
  # 删除已存的令牌
  .\tools\setup_gitee_token.ps1 -Remove
#>
[CmdletBinding()]
param(
    [switch]$Show,
    [switch]$Remove
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $root

$py = Join-Path $root ".venv/Scripts/python.exe"
if (-not (Test-Path $py)) { $py = "python" }

# ---- 查看来源 ----
if ($Show) {
    & $py tools/release_sync.py --show-token-source
    exit $LASTEXITCODE
}

# ---- 删除 ----
if ($Remove) {
    try {
        "protocol=https`nhost=gitee-token.photonmap.local`nusername=photonmap-release-sync`n`n" |
            & git credential reject 2>$null
        Write-Host "已请求删除凭据管理器里的 gitee.com 条目。" -ForegroundColor Green
    } catch {
        Write-Host "删除失败：$_" -ForegroundColor Red
        exit 1
    }
    exit 0
}

# ---- 存入 ----
Write-Host ""
Write-Host "请粘贴 Gitee 私人令牌（屏幕不显示）" -ForegroundColor Cyan
Write-Host "在 Gitee 网页端获取：头像 → 设置 → 私人令牌" -ForegroundColor DarkGray
Write-Host ""

$sec = Read-Host "令牌" -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
try { $token = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }

$token = $token.Trim()
if (-not $token) {
    Write-Host "没有输入内容，未做改动。" -ForegroundColor Yellow
    exit 1
}

# 交给 python 写凭据管理器：统一走 git credential 这一套接口，
# 别在 PowerShell 里另搞一套 —— 两边行为会不一致。
$env:PM_TOKEN_TO_STORE = $token
try {
    & $py tools/release_sync.py --store-token
    $code = $LASTEXITCODE
} finally {
    Remove-Item Env:\PM_TOKEN_TO_STORE -ErrorAction SilentlyContinue
}
if ($code -ne 0) { exit $code }

Write-Host ""
Write-Host "已存入 Windows 凭据管理器（DPAPI 加密）。" -ForegroundColor Green
Write-Host "以后任何进程都能自动取到，不必再粘贴令牌。" -ForegroundColor Green
& $py tools/release_sync.py --show-token-source
