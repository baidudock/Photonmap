# 用 PyInstaller 把 PhotonMap 打成单文件 exe（dist\PhotonMap.exe）
$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    throw "找不到虚拟环境解释器：$python"
}

Push-Location $root
try {
    & $python -m pip install -q "pyinstaller>=6.22"
    if ($LASTEXITCODE -ne 0) { throw "安装 PyInstaller 失败" }

    # imageio-ffmpeg 自带 ffmpeg 二进制，要打进 exe 里：
    # HEVC 的 livp（vivo 的动图）得转成 H.264 浏览器才播得出来
    & $python -m pip install -q "imageio-ffmpeg"
    if ($LASTEXITCODE -ne 0) { throw "安装 imageio-ffmpeg 失败" }

    # piexif 同理：spec 里列了 hiddenimports=["piexif", ...]，
    # 但缺了它 PyInstaller 只在 warn 文件里留一行「not found」，打包照样成功 ——
    # 打出来的程序少了「把定位写回照片」功能，却没有任何报错提示。
    # 所以这里显式装上，别指望开发机的 venv 里碰巧已经有了。
    & $python -m pip install -q "piexif>=1.1.3"
    if ($LASTEXITCODE -ne 0) { throw "安装 piexif 失败" }

    # 正在运行的 PhotonMap.exe 会锁住 dist\PhotonMap 里的 .pyd 等文件，
    # PyInstaller 删旧产物时只会报一句「拒绝访问」，看不出是谁锁的
    $running = Get-Process -Name PhotonMap -ErrorAction SilentlyContinue
    if ($running) {
        $ids = ($running | ForEach-Object { $_.Id }) -join ", "
        throw "有 PhotonMap.exe 正在运行（PID $ids），请先关掉再打包：它锁着 dist\PhotonMap 里的文件"
    }

    & $python -m PyInstaller --noconfirm --clean "packaging\photonmap.spec"
    if ($LASTEXITCODE -ne 0) { throw "打包失败" }

    # 现在的产物是 onedir：dist\PhotonMap\PhotonMap.exe
    # （根目录那个 dist\PhotonMap.exe 是旧的单文件版本，别拿它当结果）
    $exe = Join-Path $root "dist\PhotonMap\PhotonMap.exe"
    if (-not (Test-Path $exe)) { throw "没有生成 $exe" }

    # 命令行版：同一个包里还有一个带控制台的 PhotonMapCli.exe
    $cli = Join-Path $root "dist\PhotonMap\PhotonMapCli.exe"
    if (-not (Test-Path $cli)) { throw "没有生成 $cli" }

    $mb = [math]::Round((Get-Item $exe).Length / 1MB, 1)
    Write-Host "已生成：$exe（$mb MB）"
    Write-Host "已生成：$cli（命令行版，带控制台）"
}
finally {
    Pop-Location
}
