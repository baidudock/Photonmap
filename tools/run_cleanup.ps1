# 定期清理 PhotonMap 的残留文件
#
# 为什么要有这个包装器：
#   - tools/cleanup.py 要用仓库里的解释器（.venv\Scripts\python.exe），
#     免得用户的全局 Python 缺依赖；
#   - 给「定期」一个落地方式：加到 Windows 任务计划里，
#     每周跑一次预览，看没问题再加 -Apply 真清。
#
# 默认**只报告不删** —— 定期任务先跑预览模式，
# 确认要删的东西没问题了，再改成 -Apply。
#
# 用法：
#   .\tools\run_cleanup.ps1                    # 预览（列出要清的东西）
#   .\tools\run_cleanup.ps1 -Apply            # 真清（文件进回收站）
#   .\tools\run_cleanup.ps1 -WorkdirOnly      # 只清工作目录，不碰仓库
#   .\tools\run_cleanup.ps1 -StaleDays 60     # 照片目录没了的工作目录，闲置 60 天才清
param(
    [switch]$Apply,
    [switch]$WorkdirOnly,
    [int]$StaleDays = 30,
    [double]$TmpHours = 24
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$python = Join-Path $root ".venv\Scripts\python.exe"

if (-not (Test-Path $python)) {
    throw "找不到 $python —— 先建好环境：.venv\Scripts\pip.exe install -e '.[dev]'"
}

$args = @("tools\cleanup.py", "--stale-days", $StaleDays, "--tmp-hours", $TmpHours)
if ($Apply) { $args += "--apply" }
if ($WorkdirOnly) { $args += "--workdir-only" }

Push-Location $root
try {
    & $python @args
    $code = $LASTEXITCODE
} finally {
    Pop-Location
}

if ($code -ne 0) { exit $code }

if (-not $Apply) {
    Write-Host ""
    Write-Host "上面是预览。要真清（文件进回收站，可以捞回来）就加 -Apply。"
}
