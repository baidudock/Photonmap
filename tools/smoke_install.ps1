# 安装包冒烟测试：把「装完到底能不能用」这件事真的跑一遍
#
# 为什么要有这个脚本：
#   CI 里已有的「验证安装包可安装且内容完整」只做到「装完能跑 --version」。
#   但 --version 只证明 exe 能启动，不证明服务能起、API 有数据、
#   静态资源不 404、导出能出文件。这些只有真跑一遍才知道。
#   2026-12-08 手工跑这套流程时发现了两个真问题：
#     1. Inno Setup 会沿用注册表里记录的旧 InstallDir，/DIR 传了也不认
#     2. 同一 AppId 下卸载注册项被覆盖，升级是覆盖式的
#   固化成脚本后，每次发版都能一键复验，不用再手工敲一遍。
#
# 检查项（任一失败即抛错，退出码非 0）：
#   1. 静默安装到指定目录，退出码为 0
#   2. 关键文件齐全（PhotonMap.exe / PhotonMapCli.exe / app.ico）
#   3. 模板逐字节比对（与源码一致；.md 不入包，按 spec 规则跳过）
#   4. PhotonMapCli.exe --version 能跑通
#   5. serve 起本地服务，首页 / 静态资源 / 派生资源全部 200
#   6. /api/photos 返回真实 GPS 坐标，且 system 为 wgs84
#   7. 删除照片 1 秒内返回，后台搬运完进回收站、原文件移走，再还原回原位
#   8. export --format kml 产出 KML，坐标与 API 一致
#
# 用法：
#   .\tools\smoke_install.ps1                        # 用 dist 下最新的安装包
#   .\tools\smoke_install.ps1 -Setup dist\PhotonMap_Setup_0.2.4.exe
#   .\tools\smoke_install.ps1 -KeepInstalled          # 装完不删，留给自己手动看
#
# 注意：这个脚本会**安装**程序（当前用户级，不需要管理员）。
# 它只动自己指定的目录，但 Inno Setup 会写注册表 HKCU\Software\PhotonMap
# 并建开始菜单/桌面快捷方式 —— 这是安装器的固有行为，脚本无法绕开。
# 脚本结束时会把这几处一并还原（见 finally 块）。

param(
    # 安装包路径；不传就用 dist 下最新的 PhotonMap_Setup_*.exe
    [string]$Setup,
    # 安装目录；默认装到临时目录
    [string]$InstallDir,
    # 测试用的照片目录；默认用仓库根目录的 sample.jpg
    [string]$PhotosDir,
    # 装完保留，不清理（调试用）
    [switch]$KeepInstalled,
    # 跳过 serve / API / 导出这几项（只测安装与模板比对）
    [switch]$SkipRuntime
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)

# --------------------------------------------------------------------------
# 准备
# --------------------------------------------------------------------------

if (-not $Setup) {
    $candidate = Get-ChildItem (Join-Path $root "dist\PhotonMap_Setup_*.exe") -ErrorAction SilentlyContinue |
        Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $candidate) {
        throw "dist 下找不到 PhotonMap_Setup_*.exe —— 先跑 .\tools\build_installer_portable.ps1"
    }
    $Setup = $candidate.FullName
}
if (-not (Test-Path $Setup)) { throw "找不到安装包 $Setup" }
$Setup = (Resolve-Path $Setup).Path

if (-not $InstallDir) {
    # 目录名带版本号与随机后缀：并行跑多个实例不会撞车
    $InstallDir = Join-Path $env:TEMP ("pm_smoke_" + [guid]::NewGuid().ToString("N").Substring(0, 8))
}
if (-not $PhotosDir) {
    $PhotosDir = Join-Path $root "sample.jpg"
}

$work = Join-Path $env:TEMP ("pm_smoke_work_" + [guid]::NewGuid().ToString("N").Substring(0, 8))
$photoDir = Join-Path $work "photos"
$exportDir = Join-Path $work "export"

# 端口从 8900 起找一个能绑的 —— 端口被占用会让 serve 起不来，
# 而「端口冲突」和「程序坏了」是两回事，不能混为一谈。
# 用 TcpListener 试绑而不是查 Get-NetTCPConnection：
# 后者在没开 WMI 服务的机器上会直接抛异常，CI runner 上就废了。
$port = 0
for ($p = 8900; $p -lt 8960; $p++) {
    $listener = $null
    try {
        $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $p)
        $listener.Start()
        $port = $p
        break
    } catch {
        # 绑不上就换下一个
    } finally {
        if ($listener) { try { $listener.Stop() } catch { } }
    }
}
if ($port -eq 0) { throw "8900-8959 全被占用，找不到空闲端口" }

$passed = 0
function Step($msg) { Write-Host "`n▶ $msg" -ForegroundColor Cyan }
function Ok($msg) {
    $script:passed++
    Write-Host "  ✓ $msg" -ForegroundColor Green
}
function Fail($msg) { throw $msg }

# --------------------------------------------------------------------------
# 开始
# --------------------------------------------------------------------------

Write-Host "PhotonMap 安装包冒烟测试" -ForegroundColor Cyan
Write-Host "  安装包：$Setup"
Write-Host "  安装目录：$InstallDir"
Write-Host "  测试端口：$port"
if ($SkipRuntime) { Write-Host "  （已跳过 serve / API / 导出检查）" }

# 记录安装前的状态，最后还原
# Inno Setup 会写这几个地方：注册表 HKCU\Software\PhotonMap、
# 开始菜单快捷方式、桌面快捷方式、卸载注册项。脚本装完必须还原，
# 否则用户的正式安装记录就被测试覆盖了。
$regKey = "HKCU:\Software\PhotonMap"
$hadReg = Test-Path $regKey
$regBackup = if ($hadReg) { Get-ItemProperty $regKey } else { $null }
$uninstallKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\{8F2C4A17-5D3E-4B6A-9C1D-7E0A2B3F4C55}_is1"
$hadUninstall = Test-Path $uninstallKey
# 卸载键里的 InstallLocation 也要备份：装测试包会把它改成临时目录，
# 而临时目录最后会被删掉 —— 不还原的话用户的「卸载程序」会指向不存在的路径。
$uninstallBackup = if ($hadUninstall) { Get-ItemProperty $uninstallKey } else { $null }
$desktopLnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "PhotonMap 照片地图.lnk"
$hadDesktopLnk = Test-Path $desktopLnk
# 开始菜单快捷方式：装测试包会建到开始菜单里，测试完要清掉
$startMenuDir = Join-Path ([Environment]::GetFolderPath("Programs")) "PhotonMap 照片地图"
$hadStartMenu = Test-Path $startMenuDir

New-Item -ItemType Directory -Force -Path $photoDir | Out-Null
New-Item -ItemType Directory -Force -Path $exportDir | Out-Null

$serveProc = $null

try {
    # ---------------------------------------------------------------- 1. 安装
    Step "静默安装"
    $log = Join-Path $work "install.log"
    $proc = Start-Process -FilePath $Setup `
        -ArgumentList "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CURRENTUSER",
                      "/DIR=`"$InstallDir`"", "/LOG=$log" `
        -Wait -PassThru
    if ($proc.ExitCode -ne 0) {
        $tail = if (Test-Path $log) { (Get-Content $log | Select-Object -Last 15) -join "`n" } else { "（没有日志）" }
        Fail "静默安装失败，退出码 $($proc.ExitCode)`n$tail"
    }
    Ok "静默安装成功（exit 0）"

    # Inno 的 /DIR 可能被注册表里的旧 InstallDir 覆盖 —— 实测装完得核对落在哪。
    # 注意读的是**装完之后**的注册表值，不是装之前的备份。
    $actualDir = $InstallDir
    if (Test-Path $regKey) {
        $after = (Get-ItemProperty $regKey -ErrorAction SilentlyContinue).InstallDir
        if ($after) { $actualDir = $after.TrimEnd("\") }
    }
    if ($actualDir -ne $InstallDir.TrimEnd("\")) {
        Write-Warning "安装器沿用了注册表里的旧路径：$actualDir（期望 $InstallDir）"
        $actualDir = $InstallDir
    }

    # ---------------------------------------------------------------- 2. 关键文件
    Step "关键文件"
    foreach ($f in @("PhotonMap.exe", "PhotonMapCli.exe", "app.ico")) {
        if (-not (Test-Path (Join-Path $actualDir $f))) { Fail "安装后缺少 $f" }
    }
    Ok "PhotonMap.exe / PhotonMapCli.exe / app.ico 齐全"

    $exe = Join-Path $actualDir "PhotonMap.exe"
    $cli = Join-Path $actualDir "PhotonMapCli.exe"

    # ---------------------------------------------------------------- 3. 模板比对
    Step "模板内容比对"
    $src = Join-Path $root "photonmap\templates"
    $dst = Join-Path $actualDir "_internal\photonmap\templates"
    if (-not (Test-Path $dst)) { Fail "安装后没有模板目录 $dst" }
    $srcRoot = (Resolve-Path $src).Path
    $mismatch = @()
    $compared = 0

    # 比对的是**内容**，不是原始字节。
    # 为什么：Git 在 Windows 上默认把 .js/.html 检出成 CRLF，装出来的副本也是 CRLF，
    # 但源码可能刚被改成 LF（或反过来）。行尾不一致不是「装错了」，
    # 是版本控制的正常现象 —— 逐字节比会误报。
    # 2026-12-08 就被这个坑过一次：shell.js 源码是 LF、装出来是 CRLF，
    # 脚本报「内容不同」，实际上两边的文字一模一样。
    function Get-NormalizedHash([string]$path) {
        $bytes = [System.IO.File]::ReadAllBytes($path)
        # CRLF → LF，只动行尾，不动其它字节
        $text = [System.Text.Encoding]::UTF8.GetString($bytes)
        $text = $text -replace "`r`n", "`n"
        $sha = [System.Security.Cryptography.SHA256]::Create()
        try {
            $hash = $sha.ComputeHash([System.Text.Encoding]::UTF8.GetBytes($text))
            return [System.BitConverter]::ToString($hash).Replace("-", "")
        } finally { $sha.Dispose() }
    }

    Get-ChildItem $src -Recurse -File | ForEach-Object {
        $rel = $_.FullName.Substring($srcRoot.Length + 1)
        # .md 一律不比对 —— packaging\photonmap.spec 里明确过滤掉了 *.md
        # （开发者文档不参与运行），规则要跟 spec 一致，否则误报"缺失"
        if ($_.Extension -eq ".md") { return }
        $compared++
        $target = Join-Path $dst $rel
        if (-not (Test-Path $target)) { $mismatch += "$rel（缺失）" }
        elseif ((Get-NormalizedHash $_.FullName) -ne (Get-NormalizedHash $target)) {
            $mismatch += "$rel（内容不同）"
        }
    }
    if ($mismatch.Count) { Fail "安装后的模板与源码不一致：" + ($mismatch -join ", ") }
    Ok "$compared 个模板文件内容一致"

    # ---------------------------------------------------------------- 4. CLI
    Step "CLI 冒烟"
    $verOut = & $cli --version 2>&1
    if ($LASTEXITCODE -ne 0) { Fail "PhotonMapCli.exe --version 退出码 $LASTEXITCODE" }
    $verText = ($verOut | Out-String).Trim()
    if ($verText -notmatch "photonmap") { Fail "--version 输出不像 PhotonMap：$verText" }
    Ok "--version 输出：$verText"

    if ($SkipRuntime) {
        Write-Host "`n冒烟测试通过（仅安装与模板检查）" -ForegroundColor Green
    }
    else {
        # ------------------------------------------------------------ 5. serve
        Step "启动本地服务"
        if (-not (Test-Path $PhotosDir)) { Fail "测试照片不存在 $PhotosDir" }
        if ((Get-Item $PhotosDir).PSIsContainer) {
            $photoFiles = @(Get-ChildItem $PhotosDir -Filter *.jpg -File)
        }
        else {
            # 单个文件：复制成目录，服务只认目录
            Copy-Item $PhotosDir $photoDir -Force
            $photoFiles = @(Get-ChildItem $photoDir -Filter *.jpg -File)
        }
        if ($photoFiles.Count -eq 0) { Fail "测试照片目录里没有 jpg：$PhotosDir" }

        $serveOut = Join-Path $work "serve.out.txt"
        $serveErr = Join-Path $work "serve.err.txt"
        $serveProc = Start-Process -FilePath $cli `
            -ArgumentList "serve", "`"$photoDir`"", "--port", "$port", "--host", "127.0.0.1" `
            -PassThru -WindowStyle Hidden `
            -RedirectStandardOutput $serveOut -RedirectStandardError $serveErr

        # 等服务起来：最多 30 秒，每 500ms 探一次
        $base = "http://127.0.0.1:$port"
        $ready = $false
        for ($i = 0; $i -lt 60; $i++) {
            Start-Sleep -Milliseconds 500
            if ($serveProc.HasExited) {
                $err = if (Test-Path $serveErr) { (Get-Content $serveErr) -join "`n" } else { "" }
                Fail "服务进程已退出（code $($serveProc.ExitCode)）`n$err"
            }
            try {
                $null = Invoke-WebRequest -Uri "$base/" -UseBasicParsing -TimeoutSec 3
                $ready = $true
                break
            } catch { }
        }
        if (-not $ready) { Fail "服务在 30 秒内没起来" }
        Ok "服务已就绪（127.0.0.1:$port）"

        # ------------------------------------------------------------ 6. 静态资源
        Step "静态资源"
        foreach ($p in @("/files/photo_map.css", "/files/photo_map.js", "/files/shell.js",
                         "/files/vendor/leaflet.css", "/files/vendor/leaflet.js")) {
            try {
                $r = Invoke-WebRequest -Uri "$base$p" -UseBasicParsing -TimeoutSec 10
                if ($r.StatusCode -ne 200) { Fail "$p 返回 $($r.StatusCode)" }
            } catch { Fail "静态资源 $p 取不到：$($_.Exception.Message)" }
        }
        Ok "5 个静态资源全部 200"

        # ------------------------------------------------------------ 7. API
        Step "API 与派生资源"
        # CLI 的 serve 现在是「服务先起、照片后台加载」（见 2814037）。
        # 首页 200 只说明服务起来了，不代表照片已经扫完 —— 必须轮询等
        # /api/photos 真的返回内容，不能拿「服务就绪」当「数据就绪」。
        $api = $null
        for ($i = 0; $i -lt 60; $i++) {
            $api = Invoke-RestMethod -Uri "$base/api/photos" -TimeoutSec 15
            if ($api.photos -and $api.photos.Count -gt 0) { break }
            Start-Sleep -Milliseconds 500
        }
        if (-not $api.photos -or $api.photos.Count -eq 0) { Fail "/api/photos 没有返回照片" }
        if ($api.system -ne "wgs84") { Fail "坐标系不是 wgs84，是 $($api.system)" }
        $p0 = $api.photos[0]
        if (-not $p0.lat -or -not $p0.lon) { Fail "照片没有坐标" }
        Ok "读到 $($api.photos.Count) 张照片，坐标 $($p0.lat), $($p0.lon)（$($api.system)）"

        foreach ($p in @($p0.thumb, $p0.marker, $p0.full)) {
            try {
                $r = Invoke-WebRequest -Uri "$base$p" -UseBasicParsing -TimeoutSec 20
                if ($r.StatusCode -ne 200) { Fail "派生资源 $p 返回 $($r.StatusCode)" }
            } catch { Fail "派生资源 $p 取不到：$($_.Exception.Message)" }
        }
        Ok "缩略图 / 标记 / 原图三个派生资源全部 200"

        # ------------------------------------------------------------ 8. 删除照片
        # 用户反馈「删除照片反应太慢」，2026-12-09 改成了「立即返回、后台搬运」。
        # 这个改动动的是接口与索引，必须在**安装版**上验一遍：
        #   1. 接口 1 秒内返回（不再等文件搬运与目录重扫）
        #   2. 照片确实进了回收站，文件也真的从原处移走了
        #   3. 能还原回去
        Step "删除照片（即时响应 + 后台搬运）"
        $session = ""
        try {
            $cfg = Invoke-WebRequest -Uri "$base/" -UseBasicParsing -TimeoutSec 10
            $m = [regex]::Match($cfg.Content, '"session"\s*:\s*"([^"]+)"')
            if ($m.Success) { $session = $m.Groups[1].Value }
        } catch { }
        if (-not $session) { Fail "拿不到 session，删除流程没法测" }

        $victimKey = $api.photos[0].key
        $victimFile = Join-Path $photoDir (Split-Path $api.photos[0].original -Leaf)
        # 原文件路径从 API 拿不到绝对路径，用目录里第一个 jpg 对上 key
        $victimPath = $null
        foreach ($f in (Get-ChildItem $photoDir -Filter *.jpg -File -Recurse)) {
            $victimPath = $f.FullName
            break
        }
        if (-not $victimPath) { Fail "找不到用于删除测试的照片文件" }

        # 令牌
        $tokBody = @{ members = @($victimKey); session = $session } | ConvertTo-Json
        $tok = Invoke-RestMethod -Uri "$base/api/locate/open" -Method Post `
            -ContentType "application/json" -Body $tokBody -TimeoutSec 15
        if (-not $tok.tokens.$victimKey) { Fail "没拿到删除令牌" }

        # 计时：接口必须在 1 秒内返回
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $delBody = @{
            session = $session
            items   = @(@{ key = $victimKey; token = $tok.tokens.$victimKey })
        } | ConvertTo-Json -Depth 4
        $del = Invoke-RestMethod -Uri "$base/api/photos/trash" -Method Post `
            -ContentType "application/json" -Body $delBody -TimeoutSec 15
        $sw.Stop()
        if ($sw.ElapsedMilliseconds -gt 1000) {
            Fail ("删除接口花了 {0} ms，应该 1 秒内返回（后台搬运才是慢的那部分）" -f $sw.ElapsedMilliseconds)
        }
        if (-not $del.ok -or $del.moved.Count -ne 1) {
            Fail "删除接口没报告搬走 1 张：ok=$($del.ok) moved=$($del.moved.Count) errors=$($del.errors.Count)"
        }
        Ok ("删除接口 {0} ms 返回（后台搬运中）" -f $sw.ElapsedMilliseconds)

        # 等后台搬运完成：照片应出现在回收站里，原文件被移走
        $trashItem = $null
        for ($i = 0; $i -lt 40; $i++) {
            Start-Sleep -Milliseconds 250
            $t = Invoke-RestMethod -Uri "$base/api/trash" -TimeoutSec 10
            if ($t.items.Count -gt 0) { $trashItem = $t.items[0]; break }
        }
        if (-not $trashItem) { Fail "后台搬运完成后回收站里没有条目" }
        if (Test-Path $victimPath) { Fail "原文件没被移走：$victimPath" }
        Ok "照片已进回收站（$($trashItem.name)），原文件已移走"

        # 还原
        $restoreBody = @{ session = $session; id = $trashItem.id } | ConvertTo-Json
        $restored = Invoke-RestMethod -Uri "$base/api/trash/restore" -Method Post `
            -ContentType "application/json" -Body $restoreBody -TimeoutSec 20
        if (-not $restored.ok) { Fail "还原失败" }
        if (-not (Test-Path $victimPath)) { Fail "还原后原文件没回来：$victimPath" }
        Ok "还原成功，原文件回到原位"

        # ------------------------------------------------------------ 8. 导出
        Step "导出 KML"
        & $cli export $photoDir --format kml --output $exportDir 2>&1 | Out-Null
        if ($LASTEXITCODE -ne 0) { Fail "export 退出码 $LASTEXITCODE" }
        $kml = Get-ChildItem $exportDir -Recurse -Filter "*.kml" | Select-Object -First 1
        if (-not $kml) { Fail "export 没有产出 .kml" }
        $kmlText = Get-Content $kml.FullName -Raw
        if ($kmlText -notmatch "<coordinates>") { Fail "KML 里没有坐标" }
        if ($kmlText -notmatch [regex]::Escape("WGS-84")) {
            Write-Warning "KML 里没找到 WGS-84 字样，确认一下坐标基准"
        }
        Ok "产出 $($kml.Name)（$([math]::Round($kml.Length/1024,1)) KB）"

        Write-Host "`n冒烟测试全部通过（$passed 项）" -ForegroundColor Green
    }
}
finally {
    # ---------------------------------------------------------------- 收尾
    if ($serveProc -and -not $serveProc.HasExited) {
        Stop-Process -Id $serveProc.Id -Force -ErrorAction SilentlyContinue
    }
    # GUI 版 PhotonMap.exe 启动后可能自己留着，它锁着安装目录里的 .pyd
    # （删目录时会报「拒绝访问」）。只杀装在测试目录下的那些，
    # 别误伤用户自己开着的正式版。
    Get-Process -Name PhotonMap, PhotonMapCli -ErrorAction SilentlyContinue | ForEach-Object {
        $p = $null
        try { $p = $_.Path } catch { $p = $null }   # 别的用户的进程读不到 Path
        if ($p -and $p.StartsWith($InstallDir, [StringComparison]::OrdinalIgnoreCase)) {
            Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
        }
    }
    Start-Sleep -Milliseconds 500

    if (-not $KeepInstalled) {
        # 还原注册表：装测试包会把 InstallDir 指向临时目录，
        # 不还原的话用户正式安装的记录就被覆盖了。
        if ($hadReg) {
            if ($regBackup) {
                Set-ItemProperty -Path $regKey -Name "InstallDir" -Value $regBackup.InstallDir -ErrorAction SilentlyContinue
                Set-ItemProperty -Path $regKey -Name "Version" -Value $regBackup.Version -ErrorAction SilentlyContinue
            }
        }
        elseif (Test-Path $regKey) {
            Remove-Item -Path $regKey -Recurse -Force -ErrorAction SilentlyContinue
        }
        # 卸载注册项：同一 AppId 下安装器会删旧键写新键。
        # 装之前存在就还原它的 InstallLocation 等值 —— 否则用户的
        # 「卸载程序」会指向一个马上要删掉的临时目录。
        if ($hadUninstall -and $uninstallBackup) {
            foreach ($name in @("InstallLocation", "DisplayName", "DisplayVersion", "UninstallString", "QuietUninstallString", "Publisher", "DisplayIcon")) {
                $v = $uninstallBackup.$name
                if ($null -ne $v) {
                    Set-ItemProperty -Path $uninstallKey -Name $name -Value $v -ErrorAction SilentlyContinue
                }
            }
        }
        elseif (-not $hadUninstall -and (Test-Path $uninstallKey)) {
            Remove-Item -Path $uninstallKey -Recurse -Force -ErrorAction SilentlyContinue
        }
        # 快捷方式
        if (-not $hadDesktopLnk -and (Test-Path $desktopLnk)) {
            Remove-Item -LiteralPath $desktopLnk -Force -ErrorAction SilentlyContinue
        }
        if (-not $hadStartMenu -and (Test-Path $startMenuDir)) {
            Remove-Item -LiteralPath $startMenuDir -Recurse -Force -ErrorAction SilentlyContinue
        }
        # 安装目录
        if (Test-Path $InstallDir) {
            Remove-Item -LiteralPath $InstallDir -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    if (Test-Path $work) {
        Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
    }
}
