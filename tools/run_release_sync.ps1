<#
.SYNOPSIS
  PhotonMap 发版同步「一键」入口。

.DESCRIPTION
  解决两个反复踩到的问题：
  1) 工具进程拿不到你终端里设置的 GITEE_TOKEN（进程隔离）——本脚本由你在
     自己的 PowerShell 里运行，令牌只留在当前进程，不落盘、不回显、不进日志。
  2) 不必记 release_sync.py 的一长串参数。

  令牌读取顺序：环境变量 GITEE_TOKEN → tmp/.gitee_token（被 gitignore）→
  Windows 凭据管理器 → 用户级注册表。凭据管理器那条是根治办法：
  存一次（.\tools\setup_gitee_token.ps1），以后任何进程都能自动取到，
  不用每次发版都重新授权。--dry-run 完全离线，不需要令牌。

.EXAMPLE
  # 第 0 步：一次性配置（只需做一次，令牌由 Windows 用 DPAPI 加密保存）
  .\tools\setup_gitee_token.ps1

.EXAMPLE
  # 第 1 步：完全离线预览（不联网、不写任何东西）
  .\tools\run_release_sync.ps1 -Version 0.2.1 -DryRun

.EXAMPLE
  # 第 2 步：已授权的真跑——跳过 git，覆盖两端 v0.2.1 资产
  .\tools\run_release_sync.ps1 -Version 0.2.1 -SkipGit -Force

.EXAMPLE
  # 真跑并顺手把 Gitee Release 从预发布改为正式发布（与 GitHub 对齐）
  # 只需输入一次令牌，两项一起完成
  .\tools\run_release_sync.ps1 -Version 0.2.1 -SkipGit -Force -FixGiteePrerelease

.EXAMPLE
  # 只把源码快进同步到 gitee 镜像（不碰任何 Release 资产）
  .\tools\run_release_sync.ps1 -SyncSource
#>
[CmdletBinding()]
param(
  [string]$Version,
  [switch]$Force,
  [switch]$SkipGit,
  [switch]$SkipGithub,
  [switch]$SkipGitee,
  [switch]$SkipVerify,
  [switch]$AllowDirty,
  [switch]$DryRun,
  [switch]$SyncSource,
  [switch]$FixGiteePrerelease
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $root

# ---- 仅同步源码（fast-forward），不碰资产 ----
if ($SyncSource) {
  Write-Host "[sync] 检查 gitee / origin 源码状态…"
  git fetch gitee main
  git fetch origin main
  if ($LASTEXITCODE -ne 0) { throw "git fetch 失败，请检查网络 / SSH。" }
  $gitee = (git rev-parse gitee/main).Trim()
  $origin = (git rev-parse origin/main).Trim()
  $head = (git rev-parse HEAD).Trim()
  Write-Host "HEAD=$head"
  Write-Host "origin/main=$origin"
  Write-Host "gitee/main =$gitee"
  if ($gitee -eq $origin) { Write-Host "[sync] gitee 已是最新，无需推送。"; return }
  # 只允许快进：origin/main 必须包含 gitee/main，杜绝强推覆盖别人的提交
  git merge-base --is-ancestor $gitee $origin
  if ($LASTEXITCODE -ne 0) { throw "gitee/main 不是 origin/main 的祖先（存在分叉），请人工处理，不要强推。" }
  git push gitee "$origin`:refs/heads/main"
  if ($LASTEXITCODE -ne 0) { throw "git push gitee 失败。" }
  Write-Host "[sync] gitee/main 已快进到 $origin。"
  return
}

$py = Join-Path $root ".venv/Scripts/python.exe"
if (-not (Test-Path $py)) { $py = "python" }

# ---- 令牌：优先自动发现，找不到才提示输入 ----
# 令牌来源顺序与 release_sync.py 一致：
#   环境变量 → Windows 凭据管理器 → 用户级注册表 → tmp/.gitee_token
# 凭据管理器那条是根治办法：存一次，之后任何进程（含双击的 exe）都能自动取到，
# 不用每次发版都重新授权。用 tools\setup_gitee_token.ps1 存一次即可。
$token = $env:GITEE_TOKEN
if (-not $token) {
    $tf = Join-Path $root "tmp/.gitee_token"
    if (Test-Path $tf) { $token = (Get-Content $tf -Raw).Trim() }
}
if (-not $token -and -not $DryRun) {
    # 让 release_sync.py 自己去找（凭据管理器 / 注册表）——它找到就直接用
    $found = & $py tools/release_sync.py --show-token-source 2>&1
    if ($found -match "已找到令牌") {
        Write-Host "[info] $found"
        # 不把令牌值带出脚本：让 release_sync.py 自己再取一次
        $token = "__AUTO__"
    }
}
if (-not $token -and -not $DryRun) {
    Write-Host "[info] 未找到已存的令牌。运行 .\tools\setup_gitee_token.ps1 存一次，之后永不再问。" -ForegroundColor Yellow
    $sec = Read-Host "请粘贴 Gitee 私人令牌（屏幕不显示）" -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
    try { $token = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
}
if (-not $token -and -not $DryRun) { throw "未取得令牌，无法执行。" }

# ---- 组装参数 ----
$pyargs = @("tools/release_sync.py")
if ($Version)    { $pyargs += @("--version", $Version) }
if ($Force)      { $pyargs += "--force" }
if ($SkipGit)    { $pyargs += "--skip-git" }
if ($SkipGithub) { $pyargs += "--skip-github" }
if ($SkipGitee)  { $pyargs += "--skip-gitee" }
if ($SkipVerify) { $pyargs += "--skip-verify" }
if ($AllowDirty) { $pyargs += "--allow-dirty" }
if ($DryRun)     { $pyargs += "--dry-run" }
if ($FixGiteePrerelease) { $pyargs += "--fix-gitee-prerelease" }

Write-Host "[run] $py $($pyargs -join ' ')"
if ($token -eq "__AUTO__") {
    Write-Host "[info] 令牌由 release_sync.py 自行发现（凭据管理器/注册表），不经本进程传递。"
} else {
    Write-Host "[info] 令牌只在当前进程环境，脚本结束即消失；未写入任何文件。"
}

$old = $env:GITEE_TOKEN
try {
    if ($token -eq "__AUTO__") {
        # 不注入哨兵值：让子进程自己去找。注入假令牌反而会盖掉自动发现。
        # 直接置空而不是 Remove-Item：后者在变量不存在时会报错。
        $env:GITEE_TOKEN = ""
    } else {
        $env:GITEE_TOKEN = $token
    }
    & $py @pyargs
    $code = $LASTEXITCODE
} finally {
    $env:GITEE_TOKEN = $old
}
if ($code -ne 0) { throw "release_sync.py 退出码 $code" }
Write-Host "[done] 发版同步完成。"
