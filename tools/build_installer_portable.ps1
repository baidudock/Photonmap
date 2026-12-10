<#
.SYNOPSIS
  构建 PhotonMap 安装包 —— 便携版 Inno Setup 流程，不需要管理员权限。

.DESCRIPTION
  为什么不用 packaging\build_installer.ps1：
    那个脚本把 Inno Setup **装进系统**（Program Files），需要管理员权限，
    而且末尾有 Read-Host 等待回车 —— 在 CI、后台任务、非交互环境里都会卡住。

  这里改成便携流程：
    1. 从发行方自己的 GitHub 发布页下载官方安装器（版本与 SHA-256 写死）；
    2. 校验 SHA-256 + 数字签名（发布者必须是 Pyrsys / JR Software）；
    3. 用 /PORTABLE=1 把它**展开**到用户目录（不注册、不写注册表、不碰 Program Files）；
    4. 用展开出来的 ISCC.exe 编译 packaging\photonmap.iss。

  依据是 Inno Setup 官方作者在 StackOverflow 的说明：命令行编译器不依赖
  注册表或任何注册，整份目录拷到哪儿都能跑；官方安装器也支持 /PORTABLE=1
  展开模式。所需文件 ISCC.exe / ISCmplr.dll / ISPP.dll / ISPPBuiltins.iss /
  Setup.e32 / SetupLdr.e32 / Default.isl / islzma*.exe / Languages\*.isl
  都会随展开一并带出。

  好处：不用管理员、不污染系统、能进 CI、结果可复现。

.EXAMPLE
  .\tools\build_installer_portable.ps1
  # 先跑 .\build_exe.ps1，再跑这个

.EXAMPLE
  # 强制重新下载并展开 Inno Setup（本地缓存损坏时用）
  .\tools\build_installer_portable.ps1 -Force
#>
[CmdletBinding()]
param(
    [switch]$Force,
    [switch]$SkipDownload
)

$ErrorActionPreference = "Stop"
$root = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $root

# ---- 官方发行物（版本与摘要写死，不从第三方镜像取）----
# 发布 tag 里的点是下划线：6.7.4 → is-6_7_4
$innoVersion = "6.7.4"
$innoTag = "is-" + $innoVersion.Replace(".", "_")
$downloadUrl = "https://github.com/jrsoftware/issrc/releases/download/$innoTag/innosetup-$innoVersion.exe"
$expectedSha256 = "a549929319f9120716677c685535ca4671e4b937b5fdc87e2585f32d8eb30e8c"
$signerKeywords = @("Pyrsys", "JR Software")

# 展开到用户目录：%LOCALAPPDATA% 只有自己和管理员能动，
# 不用 %TEMP%（临时目录常对别的账户开放 Modify/DeleteSubdirectoriesAndFiles）。
$toolsDir = Join-Path $env:LOCALAPPDATA "PhotonMap\buildtools"
$innoDir = Join-Path $toolsDir "innosetup-$innoVersion"
$iscc = Join-Path $innoDir "ISCC.exe"

# ---- 1. 找到或准备 ISCC ----
function Get-LocalISCC {
    # 系统里已装就直接用
    $cmd = Get-Command iscc -ErrorAction SilentlyContinue
    if ($cmd -and (Test-Path $cmd.Source)) { return $cmd.Source }
    if (Test-Path $iscc) { return $iscc }
    return $null
}

$isccPath = Get-LocalISCC

if ($Force -and (Test-Path $innoDir)) {
    Write-Host "[inno] -Force：清除旧的展开目录" -ForegroundColor Cyan
    Remove-Item $innoDir -Recurse -Force -ErrorAction SilentlyContinue
    $isccPath = $null
}

if (-not $isccPath) {
    if ($SkipDownload) {
        throw "没有可用的 ISCC，且指定了 -SkipDownload。请先跑一次不带 -SkipDownload 的完整流程。"
    }

    $workDir = Join-Path $toolsDir ("innosetup_dl_" + [guid]::NewGuid().ToString("N").Substring(0, 8))
    $installerPath = Join-Path $workDir "innosetup_install.exe"

    Write-Host "[inno] 下载 Inno Setup $innoVersion …" -ForegroundColor Cyan
    New-Item -ItemType Directory -Path $workDir -Force | Out-Null
    # 用 curl.exe 而不是 Invoke-WebRequest：后者在跟随 GitHub 的跨域重定向时
    # 偶发「连接被意外关闭」，curl 自带重试与断点续传。
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    $downloaded = $false
    if ($curl) {
        & $curl.Source -L --fail --retry 3 --retry-delay 2 --connect-timeout 30 `
            -o $installerPath $downloadUrl
        if ($LASTEXITCODE -eq 0) { $downloaded = $true }
    }
    if (-not $downloaded) {
        try {
            Invoke-WebRequest -Uri $downloadUrl -OutFile $installerPath -ErrorAction Stop
            $downloaded = $true
        } catch {
            Remove-Item $workDir -Recurse -Force -ErrorAction SilentlyContinue
            throw "下载失败：$($_.Exception.Message)`n手动下载：$downloadUrl"
        }
    }
    if (-not (Test-Path $installerPath) -or (Get-Item $installerPath).Length -lt 1000000) {
        Remove-Item $workDir -Recurse -Force -ErrorAction SilentlyContinue
        throw "下载的文件太小，多半没下全：$downloadUrl"
    }

    # 校验 SHA-256：不符就删掉，绝不执行
    $actual = (Get-FileHash -Path $installerPath -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($actual -ne $expectedSha256) {
        Remove-Item $workDir -Recurse -Force -ErrorAction SilentlyContinue
        throw "SHA-256 校验失败，已删除下载文件，绝不执行！`n期望: $expectedSha256`n实际: $actual"
    }
    Write-Host "[inno] SHA-256 校验通过" -ForegroundColor Green

    # 再验数字签名，发布者必须是 Pyrsys / JR Software
    #
    # 这里刻意不把 Status="Valid" 当唯一门槛：CI runner 上吊销列表（CRL/OCSP）
    # 经常连不上，Get-AuthenticodeSignature 会返回 UnknownError 或 NotTrusted，
    # 于是明明是官方文件却被判失败 —— 这种失败没法区分"被篡改"和"查不到"。
    # 真正的防篡改保证是上面那道 SHA-256（摘要写死在脚本里）。
    # 所以这里用「签名者 Subject 匹配官方」做硬门槛：
    #   · 被改过内容 → 签名对不上，Subject 也对不上 → 拒绝
    #   · 没签名/签名损坏 → 直接拒绝
    #   · 只是查不到吊销状态、但签名者确实是官方 → 放行并说明
    $sig = Get-AuthenticodeSignature -FilePath $installerPath
    $signerOk = $false
    $signerSubject = ""
    if ($sig.SignerCertificate) {
        $signerSubject = $sig.SignerCertificate.Subject
        foreach ($kw in $signerKeywords) {
            if ($signerSubject -like "*$kw*") { $signerOk = $true }
        }
    }
    if (-not $signerOk) {
        Remove-Item $workDir -Recurse -Force -ErrorAction SilentlyContinue
        throw "数字签名校验失败（状态 $($sig.Status) / 签名者 '$signerSubject' 不是 Pyrsys / JR Software），已删除下载文件！"
    }
    if ($sig.Status -eq "Valid") {
        Write-Host "[inno] 数字签名校验通过：$signerSubject" -ForegroundColor Green
    } else {
        # 内容已被 SHA-256 钉死，签名者也是官方的，只是吊销状态查不到
        Write-Host "[inno] 签名者为官方（$signerSubject），但吊销状态未能确认（$($sig.Status)）：$($sig.StatusMessage)" -ForegroundColor Yellow
        Write-Host "[inno] 内容已由 SHA-256 校验通过，继续。" -ForegroundColor Yellow
    }

    # 展开（便携模式）：不注册、不写注册表、不需要管理员
    Write-Host "[inno] 以便携模式展开到 $innoDir …" -ForegroundColor Cyan
    $p = Start-Process -FilePath $installerPath `
        -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/PORTABLE=1", "/CURRENTUSER", "/DIR=`"$innoDir`"" `
        -Wait -PassThru
    if ($p.ExitCode -ne 0) {
        Write-Host "[inno] 展开失败（退出码 $($p.ExitCode)），改用普通安装到用户目录" -ForegroundColor Yellow
        $p = Start-Process -FilePath $installerPath `
            -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CURRENTUSER", "/DIR=`"$innoDir`"" `
            -Wait -PassThru
        if ($p.ExitCode -ne 0) {
            Remove-Item $workDir -Recurse -Force -ErrorAction SilentlyContinue
            throw "Inno Setup 安装失败（退出码 $($p.ExitCode)）"
        }
    }

    Remove-Item $workDir -Recurse -Force -ErrorAction SilentlyContinue

    if (-not (Test-Path $iscc)) {
        throw "展开完成但没找到 $iscc"
    }
    $isccPath = $iscc
}

Write-Host "[inno] ISCC: $isccPath" -ForegroundColor Green

# ---- 2. 检查 PyInstaller 输出 ----
if (-not (Test-Path "dist\PhotonMap\PhotonMap.exe")) {
    throw "未找到 dist\PhotonMap\PhotonMap.exe —— 请先运行 .\build_exe.ps1"
}

# ---- 2.5 编译前的输入自检 ----
#
# 安装包的内容来自 dist\PhotonMap\，而那里装的是**工作区**的模板。
# build_exe.ps1 已经自检过一次，但那是「打包那一刻」的状态 ——
# 中间如果有人在同一仓库里改了文件（并行会话），编译进去的就是
# 另一份代码。发布物与 tag 对不上是最难查的问题，所以在编译前再确认一次。
#
# 基准是 Git HEAD：工作区恰恰是可能出问题的地方。
$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    throw "找不到虚拟环境解释器：$python —— 自检需要它来读 git"
}
Write-Host "[inno] 校验编译输入与已提交的代码一致…" -ForegroundColor Cyan
& $python "tools\check_templates.py" --check-head
if ($LASTEXITCODE -ne 0) {
    throw "输入自检失败：dist\PhotonMap 里的代码与已提交的代码不一致（详见上面的错误）。不要编译这个包。"
}

# ---- 3. 编译 ----
Write-Host "[inno] 开始编译安装包…" -ForegroundColor Cyan
& $isccPath "packaging\photonmap.iss"
if ($LASTEXITCODE -ne 0) {
    throw "安装包编译失败（退出码 $LASTEXITCODE）"
}

# 版本号只从 .iss 里读一处，避免脚本和安装脚本各写一份、升级时对不上
$issText = Get-Content "packaging\photonmap.iss" -Raw
$issVersion = [regex]::Match($issText, '#define MyAppVersion "([^"]+)"').Groups[1].Value
if (-not $issVersion) {
    throw "没能从 packaging\photonmap.iss 读到 MyAppVersion"
}
$outputFile = Join-Path $root "dist\PhotonMap_Setup_$issVersion.exe"

if (-not (Test-Path $outputFile)) {
    throw "编译结束但没找到 $outputFile"
}

$mb = [math]::Round((Get-Item $outputFile).Length / 1MB, 1)
$sha = (Get-FileHash -Path $outputFile -Algorithm SHA256).Hash.ToLowerInvariant()
Write-Host ""
Write-Host "安装包构建完成！" -ForegroundColor Green
Write-Host "输出: $outputFile（$mb MB）" -ForegroundColor Green
Write-Host "sha256: $sha" -ForegroundColor Green
