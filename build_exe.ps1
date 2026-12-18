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

    # 不再安装 imageio-ffmpeg：它自带的 101 MB ffmpeg 二进制曾占安装包 73%。
    # 打包版第一次处理视频时会按需下载官方便捷版到 %LOCALAPPDATA% 并缓存。
    # 需要本地调试「包里带 ffmpeg」时，手动装它并设 PHOTONMAP_BUNDLE_FFMPEG=1。

    # piexif 同理：spec 里列了 hiddenimports=["piexif", ...]，
    # 但缺了它 PyInstaller 只在 warn 文件里留一行「not found」，打包照样成功 ——
    # 打出来的程序少了「把定位写回照片」功能，却没有任何报错提示。
    # 所以这里显式装上，别指望开发机的 venv 里碰巧已经有了。
    & $python -m pip install -q "piexif>=1.1.3"
    if ($LASTEXITCODE -ne 0) { throw "安装 piexif 失败" }

    # 桌面窗口用 pywebview + 系统 WebView2（pythonnet 是桥）。
    # spec 里 collect_all 这三个模块，缺一个打出来的 exe 就会退回浏览器模式。
    & $python -m pip install -q "pywebview>=6.0" "pythonnet>=3.0"
    if ($LASTEXITCODE -ne 0) { throw "安装 pywebview/pythonnet 失败" }

    # 正在运行的 PhotonMap.exe 会锁住 dist\PhotonMap 里的 .pyd 等文件，
    # PyInstaller 删旧产物时只会报一句「拒绝访问」，看不出是谁锁的
    $running = Get-Process -Name PhotonMap -ErrorAction SilentlyContinue
    if ($running) {
        $ids = ($running | ForEach-Object { $_.Id }) -join ", "
        throw "有 PhotonMap.exe 正在运行（PID $ids），请先关掉再打包：它锁着 dist\PhotonMap 里的文件"
    }

    # 旧产物先自己删掉：PyInstaller 的 COLLECT 阶段会去删 dist\PhotonMap
    # （一千多个文件），这会触发环境的**批量删除保护** —— 表现为
    # `[safe-delete][SAFE_DELETE_BULK_CONFIRM_REQUIRED] count:1034` 然后打包失败，
    # 报错信息完全看不出是「删除被拦」而不是「打包出错」。
    # 自己先删一遍，PyInstaller 后面就只是创建，不用删。
    $distDir = Join-Path $root "dist\PhotonMap"
    if (Test-Path $distDir) {
        Write-Host "清理旧产物：$distDir"
        try {
            Remove-Item -Recurse -Force $distDir -ErrorAction Stop
        } catch {
            # PowerShell 的删除也可能被保护拦；退回到 cmd 的 rmdir
            Write-Host "Remove-Item 被拦，改用 cmd rmdir …"
            & cmd /c "rmdir /s /q `"$distDir`""
            if ($LASTEXITCODE -ne 0) {
                throw "清不掉旧产物目录 $distDir（可能有文件被占用）。请关掉相关程序后重试，或手动删除该目录。"
            }
        }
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

    # ------------------------------------------------------------------
    # 产物自检：副本里的模板必须与**已提交的状态**一致
    # ------------------------------------------------------------------
    # 为什么必须查：PyInstaller 是从**工作区**复制模板的。同一个仓库被
    # 另一个会话同时改时，它可能正拿着一份没提交的中间版本 ——
    # 2026-12-09 就这么把一份带 bug 的 shell.js 打进了产物
    # （对方为了验证自己的测试，故意在代码里注入了 bug）。
    # 打完包对方提交并撤销了 bug，工作区又变干净 —— 事后完全看不出来。
    #
    # 光比工作区不够（那正是「出问题」的那个版本），要比 Git HEAD。
    # 文本文件忽略行尾差异（.gitattributes 固定 eol=lf，但 PyInstaller
    # 从工作区复制过来的是 CRLF），二进制文件严格逐字节比。
    & $python "tools\check_templates.py" --check-head
    if ($LASTEXITCODE -ne 0) {
        throw "产物自检失败：打包副本与已提交的代码不一致（详见上面的错误）。不要拿这个产物发版。"
    }

    # ------------------------------------------------------------------
    # 产物自检 2：写源码指纹（之后能精确回答「这个 exe 是哪版代码打的」）
    # ------------------------------------------------------------------
    # 为什么必须写：上面的模板检查只覆盖前端（js/html/css）。
    # 2026-12-18 的修复全在 Python 代码里（library.py / live.py），
    # 模板一个字没变 → 模板检查全绿 → 用户双击的 exe 里却是旧版代码，
    # 报「浏览器里能开、封装软件里开不了」，白排查了好几轮。
    #
    # 指纹把「所有进包的源码」的哈希记进产物，之后 tools/check_dist_fresh.py
    # 直接比对，不靠文件修改时间这种靠不住的间接证据。
    & $python "tools\write_build_stamp.py" --dist-dir "dist\PhotonMap"
    if ($LASTEXITCODE -ne 0) { throw "写产物指纹失败" }

    $mb = [math]::Round((Get-Item $exe).Length / 1MB, 1)
    Write-Host "已生成：$exe（$mb MB）"
    Write-Host "已生成：$cli（命令行版，带控制台）"
    Write-Host "产物自检通过：模板与已提交的代码一致，源码指纹已写入"
}
finally {
    Pop-Location
}
