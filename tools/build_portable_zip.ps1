# 生成「绿色版」zip：把 dist\PhotonMap 整个目录压成
#   dist\PhotonMap-<版本>-win32-x64-portable.zip
#
# 为什么要有这个脚本：tools/release_sync.py 的 ASSET_TEMPLATES 里列了
# 这个 zip 名字，发版时直接上传 dist 下现成的文件 —— 但仓库里**没有**
# 任何脚本生成它（packaging/build_installer.ps1 只出安装包 Setup.exe）。
# 也就是说绿色版此前只能手工打包，产物一不慎就会漏进旧构建。
#
# 版本号只从 packaging\photonmap.iss 的 MyAppVersion 读一处，
# 与 release_sync.py / AGENTS.md 的约定一致，不在别处再写一份。
#
# 用法：
#   .\tools\build_portable_zip.ps1            # 打包
#   .\tools\build_portable_zip.ps1 -Force     # 覆盖已有的同名 zip
param(
    [switch]$Force
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$iss = Join-Path $root "packaging\photonmap.iss"
$srcDir = Join-Path $root "dist\PhotonMap"
$distDir = Join-Path $root "dist"
# 自检要用 check_templates.py 读 git，走同一个解释器
$python = Join-Path $root ".venv\Scripts\python.exe"

if (-not (Test-Path $iss)) { throw "找不到 $iss" }
if (-not (Test-Path $srcDir)) {
    throw "找不到 $srcDir —— 先跑 .\build_exe.ps1 生成目录版程序"
}
if (-not (Test-Path $python)) {
    throw "找不到虚拟环境解释器：$python —— 自检需要它来读 git"
}

# 版本号只认 iss 里的 MyAppVersion
$issText = Get-Content $iss -Raw
$m = [regex]::Match($issText, '#define\s+MyAppVersion\s+"([^"]+)"')
if (-not $m.Success) { throw "没能从 packaging\photonmap.iss 读到 MyAppVersion" }
$version = $m.Groups[1].Value

$zipPath = Join-Path $distDir "PhotonMap-$version-win32-x64-portable.zip"
if (Test-Path $zipPath) {
    if (-not $Force) {
        throw "已存在 $zipPath；要覆盖请加 -Force"
    }
    Remove-Item -LiteralPath $zipPath -Force
}

Write-Host "打包绿色版：$version" -ForegroundColor Cyan

# 临时目录名带版本号，避免和别的版本/并行的打包任务撞车
$stage = Join-Path $env:TEMP ("photonmap_portable_" + $version + "_" + [guid]::NewGuid().ToString("N").Substring(0, 8))
try {
    # zip 里的顶层目录名固定为 PhotonMap，解压后直接就是程序目录
    $stageRoot = Join-Path $stage "PhotonMap"
    New-Item -ItemType Directory -Path $stageRoot -Force | Out-Null

    Copy-Item -Path (Join-Path $srcDir "*") -Destination $stageRoot -Recurse -Force

    # 图标：安装包会把 app.ico 一起装，绿色版也给上，右键能看图标
    $icon = Join-Path $root "packaging\app.ico"
    if (Test-Path $icon) {
        Copy-Item -LiteralPath $icon -Destination (Join-Path $stageRoot "app.ico") -Force
    }

    # LICENSE 一起带上（安装包也会带，见 iss 的 [Files]）
    $license = Join-Path $root "LICENSE"
    if (Test-Path $license) {
        Copy-Item -LiteralPath $license -Destination (Join-Path $stageRoot "LICENSE") -Force
    }

    Compress-Archive -Path $stageRoot -DestinationPath $zipPath -CompressionLevel Optimal

    # 产物自检：zip 里的模板必须与**已提交的状态**一致。
    #
    # 这个 zip 是真正发出去的文件（release_sync.py 就是校验它的）。
    # PyInstaller 复制模板时是从**工作区**拿的 —— 同一个仓库被另一个会话
    # 同时改时，它可能正拿着一份没提交的中间版本。2026-12-09 就这么把
    # 一份带 bug 的 shell.js 打进了发布候选。
    #
    # 基准是 Git HEAD，不是工作区 —— 工作区恰恰是「出问题」的那个版本。
    & $python "tools\check_templates.py" --check-head --wheel $zipPath
    if ($LASTEXITCODE -ne 0) {
        throw "产物自检失败：zip 里的代码与已提交的代码不一致（详见上面的错误）。不要拿这个包发版。"
    }

    $mb = [math]::Round((Get-Item $zipPath).Length / 1MB, 1)
    Write-Host ""
    Write-Host "已生成：$zipPath（$mb MB）" -ForegroundColor Green
}
finally {
    if (Test-Path $stage) {
        Remove-Item -LiteralPath $stage -Recurse -Force -ErrorAction SilentlyContinue
    }
}
