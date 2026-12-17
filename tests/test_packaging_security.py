"""打包脚本的供应链防护：摘要写死、只用官方源、语言包随仓库走。

这些脚本会下载并**执行**第三方二进制（Inno Setup 安装包），
一旦下载源被投毒，攻击者就能在打包机上执行任意代码。
下面的用例把「固定摘要 + 只用官方源」钉死，防止以后被改回去。
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import shutil
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent
PACKAGING = ROOT / "packaging"

# 仓库里随附的中文语言包（来自 Inno Setup 官方翻译，与 Inno Setup 6 自带的那份一致）
ISL_PATH = PACKAGING / "languages" / "ChineseSimplified.isl"
ISL_SHA256 = "bf0751fa176569c6faa2f6e17ed2734617bef325d5cc06eae030fdd0258ee778"

PY_SCRIPTS = [
    "create_master_setup.py",
    "setup_builder.py",
    "setup_launcher.py",
]
ALL_SCRIPTS = PY_SCRIPTS + [
    "build_installer.ps1",
    "download_inno_setup.ps1",
    "build_installer.bat",
]
# 自己下载安装包的脚本：必须自己写死摘要
DOWNLOADERS = PY_SCRIPTS + ["build_installer.ps1", "download_inno_setup.ps1"]


def _load(name: str):
    """按路径加载 packaging 下的脚本（那目录不是包）。"""
    path = PACKAGING / name
    spec = importlib.util.spec_from_file_location(f"packaging_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except ModuleNotFoundError as exc:
        if exc.name != "requests":
            raise
        # 打包脚本会 import requests，但开发环境不一定装了：塞个假的进去
        stub = ModuleType("requests")
        stub.get = lambda *args, **kwargs: None  # type: ignore[attr-defined]
        sys.modules.setdefault("requests", stub)
        spec.loader.exec_module(module)
    return module


def test_vendored_language_file_matches_pinned_digest():
    assert ISL_PATH.exists(), "中文语言包应随仓库走，不要联网下载"
    # 摘要按 LF 版算：git 的 core.autocrlf=true 会在 checkout 时把工作区文件
    # 写成 CRLF，直接哈希原始字节的话，Windows 上重新 clone 必然对不上。
    raw = ISL_PATH.read_bytes().replace(b"\r\n", b"\n")
    actual = hashlib.sha256(raw).hexdigest()
    assert actual == ISL_SHA256, "语言包内容变了：确认后再更新 ISL_SHA256"


def test_iss_references_vendored_language_file():
    """[Languages] 必须指向仓库内的语言包，而不是编译器的 Languages 目录。"""
    text = (PACKAGING / "photonmap.iss").read_text(encoding="utf-8")
    assert 'MessagesFile: "languages\\ChineseSimplified.isl"' in text
    assert "compiler:Languages\\ChineseSimplified.isl" not in text


def test_no_third_party_download_sources():
    """只允许发行方自己的 GitHub 发布页。"""
    forbidden = ("download.php", "fastgit", "tsinghua", "tuna")
    for name in ALL_SCRIPTS:
        text = (PACKAGING / name).read_text(encoding="utf-8").lower()
        for token in forbidden:
            assert token not in text, f"{name} 里还有第三方下载源：{token}"


@pytest.mark.parametrize("name", DOWNLOADERS)
def test_pinned_digests_look_like_sha256(name):
    """写死的摘要必须是 64 位十六进制。"""
    text = (PACKAGING / name).read_text(encoding="utf-8")
    digests = re.findall(r"[\"']([0-9a-f]{64})[\"']", text)
    assert digests, f"{name} 里没有写死 SHA-256"
    for digest in digests:
        assert len(digest) == 64


def test_bat_delegates_to_verified_download():
    """bat 自己不下载，交给会校验摘要的 download_inno_setup.ps1。"""
    text = (PACKAGING / "build_installer.bat").read_text(encoding="utf-8")
    assert "download_inno_setup.ps1" in text
    assert "Invoke-WebRequest" not in text


@pytest.mark.parametrize("name", DOWNLOADERS)
def test_downloads_land_in_a_private_directory(name):
    """下载的可执行文件必须落在本次运行专属、权限收紧的目录里。

    不能直接往共享 TEMP 里放固定文件名的 exe：校验完到执行之间，
    那个文件可能被人换掉（TOCTOU）。"""
    text = (PACKAGING / name).read_text(encoding="utf-8")
    assert 'Join-Path $env:TEMP "innosetup_install.exe"' not in text
    assert ("NewGuid" in text) or ("mkdtemp" in text) or ("TemporaryDirectory" in text), (
        f"{name} 没有用随机临时目录"
    )
    assert "icacls" in text, f"{name} 没有收紧临时目录权限（icacls）"


@pytest.mark.parametrize("name", PY_SCRIPTS)
def test_python_scripts_verify_before_executing(name):
    """下载之后必须先校验摘要，再校验签名，最后才执行。"""
    text = (PACKAGING / name).read_text(encoding="utf-8")
    assert "sha256" in text.lower(), f"{name} 没有校验 SHA-256"
    assert "AuthenticodeSignature" in text or "verify_signature" in text, (
        f"{name} 没有校验数字签名"
    )


def test_verify_digest_deletes_file_on_mismatch(tmp_path):
    """摘要对不上就把文件删掉——不能留下一个没校验过的可执行文件。"""
    module = _load("create_master_setup.py")
    target = tmp_path / "fake.exe"
    target.write_bytes(b"not the real installer")

    assert module.verify_digest(target, "0" * 64) is False
    assert not target.exists(), "摘要不符的文件应被删除"


def test_verify_digest_accepts_matching_file(tmp_path):
    module = _load("create_master_setup.py")
    target = tmp_path / "fake.exe"
    payload = b"hello"
    target.write_bytes(payload)
    expected = hashlib.sha256(payload).hexdigest()

    assert module.verify_digest(target, expected) is True
    assert target.exists()


def test_inno_setup_pins_cover_multiple_versions():
    """create_master_setup.py 要能退到旧版本，每个版本都得有摘要。"""
    module = _load("create_master_setup.py")
    assert len(module.INNO_SETUP_FILES) >= 2
    for url, digest in module.INNO_SETUP_FILES:
        assert url.startswith("https://github.com/jrsoftware/issrc/releases/download/")
        assert re.fullmatch(r"[0-9a-f]{64}", digest)


def _fake_run(whoami_out: str, icacls_rc: int):
    """造一个假的 subprocess.run：whoami 正常，icacls 返回指定退出码。"""

    class Result:
        def __init__(self, stdout: str = "", returncode: int = 0):
            self.stdout = stdout
            self.stderr = b""
            self.returncode = returncode

    def run(cmd, *args, **kwargs):
        if cmd and cmd[0] == "whoami":
            return Result(whoami_out)
        return Result("", icacls_rc)

    return run


def test_private_temp_dir_fails_closed(monkeypatch):
    """icacls 失败就必须抛异常，不能「警告后继续」。"""
    module = _load("create_master_setup.py")
    monkeypatch.setattr(
        module.subprocess, "run",
        _fake_run('"user","S-1-5-21-1-2-3-1000","COMPUTER"\n', 5),
    )
    with pytest.raises(Exception):
        module.private_temp_dir("pmtest_")


def test_private_temp_dir_needs_sid(monkeypatch):
    """取不到自己的 SID 也要失败。"""
    module = _load("create_master_setup.py")
    monkeypatch.setattr(module.subprocess, "run", _fake_run("", 0))
    with pytest.raises(Exception):
        module.private_temp_dir("pmtest_")


def test_restrict_acl_fails_closed(monkeypatch):
    """setup_builder 的 restrict_acl 同理：失败就抛。"""
    module = _load("setup_builder.py")
    monkeypatch.setattr(
        module.subprocess, "run",
        _fake_run('"user","S-1-5-21-1-2-3-1000","COMPUTER"\n', 5),
    )
    with pytest.raises(Exception):
        module.restrict_acl("/tmp/whatever")


def test_signature_check_uses_string_interpolation():
    """PowerShell 里必须用插值转字符串：$s.Status + '|' 会被当成枚举相加而报错。"""
    for name in PY_SCRIPTS:
        text = (PACKAGING / name).read_text(encoding="utf-8")
        code = "\n".join(
            line for line in text.split("\n") if not line.lstrip().startswith("#")
        )
        assert "$($s.Status)" in code, f"{name} 的签名检查写法有问题"
        assert "$s.Status + '|'" not in code, f"{name} 还在用会报错的写法"


@pytest.mark.parametrize("name", ["build_installer.ps1", "download_inno_setup.ps1"])
def test_powershell_fails_closed_on_acl_error(name):
    """权限收紧失败要中止，不能只是警告一句就继续。"""
    text = (PACKAGING / name).read_text(encoding="utf-8")
    assert "没能收紧临时目录权限" in text
    assert "警告" not in text.split("没能收紧临时目录权限")[0][-200:], "还在用警告后继续的写法"
    assert "icacls" in text


@pytest.mark.parametrize("name", DOWNLOADERS)
def test_acl_check_uses_sids_not_display_names(name):
    """ACL 判断必须按 SID，不能按显示出来的名字。

    名字在中文系统上是本地化的（Builtin\\Users 会显示成别的），按名字
    排除既会漏也会误伤。"""
    text = (PACKAGING / name).read_text(encoding="utf-8")
    assert "S-1-5-18" in text, f"{name} 没按 SID 判断 ACL"
    assert "S-1-5-32-544" in text, f"{name} 没按 SID 判断 ACL"
    # 不该再有「按名字排除」的写法
    assert '"Everyone"' not in text, f"{name} 还在按显示名排除 Everyone"
    assert '"Authenticated"' not in text, f"{name} 还在按显示名排除 Authenticated"


@pytest.mark.parametrize("name", PY_SCRIPTS)
def test_python_scripts_have_acl_helpers(name):
    """三个脚本都要有基于 SID 的 ACL 辅助函数。"""
    module = _load(name)
    for func in ("foreign_aces", "acl_is_private", "acl_allows_others_write",
                 "path_is_trusted", "private_base_dir"):
        assert hasattr(module, func), f"{name} 缺少 {func}"


@pytest.mark.parametrize("name", DOWNLOADERS)
def test_private_work_dir_is_not_in_temp(name):
    """私有工作目录不能放在 %TEMP% 下。

    临时目录经常对别的账户开放 Modify（甚至 DeleteSubdirectoriesAndFiles），
    那样别人能删掉我们的工作目录再换个假的进来。"""
    text = (PACKAGING / name).read_text(encoding="utf-8")
    if "$env:TEMP" in text:
        assert "PhotonMap\\build" in text, f"{name} 还在用 %TEMP% 放私有文件"
    assert "PhotonMap\\build" in text or "PhotonMap\" / \"build" in text, (
        f"{name} 的私有目录基址不对"
    )


@pytest.mark.parametrize("name", PY_SCRIPTS)
def test_python_private_dir_uses_base_dir(name):
    """Python 侧的私有目录必须建在 private_base_dir() 下面。"""
    text = (PACKAGING / name).read_text(encoding="utf-8")
    if "mkdtemp" in text:
        assert "private_base_dir()" in text, f"{name} 的 mkdtemp 没指定 base 目录"
    if "TemporaryDirectory(" in text:
        assert "dir=str(private_base_dir())" in text, (
            f"{name} 的 TemporaryDirectory 没指定 base 目录"
        )


def _get_acl_works() -> bool:
    """这台机器上 PowerShell 5.1 的 Get-Acl 能不能用。

    GitHub 的 Windows runner 上，Microsoft.PowerShell.Security 模块有时加载不了
    （"The 'Get-Acl' command was found in the module ... but the module could not
    be loaded"）。那是环境问题，不是脚本的问题 —— 脚本本身是「读不到就报错」
    的 fail-closed 设计，环境不具备时这条用例没有可断言的对象，跳过即可。

    注意 Owner 返回的是账户名（DOMAIN\\user）而不是 SID，别拿 "S-1-" 去判断。
    """
    import subprocess

    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "(Get-Acl $env:TEMP).Owner"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False
    # 模块加载失败时 stderr 里会有 "could not be loaded"，stdout 为空
    output = (result.stdout or "").strip()
    if not output:
        return False
    return "could not be loaded" not in (result.stderr or "")


@pytest.mark.skipif(os.name != "nt", reason="Windows ACL 相关")
def test_acl_helpers_on_real_paths(tmp_path, monkeypatch):
    """实测：自己建的私有目录没有外人条目，C:\\temp 这种共享目录有。

    **必须把 LOCALAPPDATA 指回真实值**：conftest 的 autouse 隔离把它
    指到了 tmp_path，而 %TEMP% 对别的账户开放 Modify（创建者/管理员组），
    path_is_trusted 逐级查祖先目录时会把这条链判「不可信」——
    私有目录校验本身没错，只是不该拿 %TEMP% 当它的根。
    """
    if not _get_acl_works():
        pytest.skip("这台机器的 PowerShell 5.1 读不到 ACL（模块加载失败）")
    monkeypatch.setenv("LOCALAPPDATA", os.environ.get("REAL_LOCALAPPDATA") or str(Path.home() / "AppData" / "Local"))
    module = _load("create_master_setup.py")
    private = module.private_temp_dir("pmtest_")
    try:
        assert module.foreign_aces(private) == []
        assert module.acl_is_private(private) is True
        assert module.acl_allows_others_write(private) is False
    finally:
        shutil.rmtree(private, ignore_errors=True)

    if Path("C:/temp").exists():
        assert module.acl_allows_others_write(Path("C:/temp")) is True


def test_acl_batch_matches_per_path_lookup(tmp_path):
    """批量查 ACL 的结果必须跟逐级查**一模一样**。

    批量查是为了省进程启动（每级目录各起一次 PowerShell，实测 7 级要
    127 秒；批量只要 9.5 秒）。但它只是换了个取数方式，判定结果不能变 ——
    这里逐条对比属主与允许项，任何一条对不上就说明批量脚本写错了。

    顺带钉住「批量查完，缓存里每级都有结果」—— 否则 path_is_trusted
    还是会退回去逐级查，白白付出一次进程启动。
    """
    if not _get_acl_works():
        pytest.skip("这台机器的 PowerShell 5.1 读不到 ACL（模块加载失败）")
    module = _load("create_master_setup.py")

    chain = [tmp_path, *tmp_path.parents]
    # 先逐级查（走 acl_info 的单路径路径）
    per_path = {str(p): module.acl_info(p) for p in chain}

    # 清掉缓存，再批量查
    module._ACL_CACHE.clear()
    module.acl_info_batch(chain)

    for p in chain:
        key = str(p)
        assert key in module._ACL_CACHE, f"{p} 没进缓存，path_is_trusted 会退回逐级查"
        owner, entries = module._ACL_CACHE[key]
        expected_owner, expected_entries = per_path[key]
        assert owner == expected_owner, f"{p} 的属主对不上"
        # 允许项的顺序可能不同（Get-Acl 的返回顺序不保证），比集合
        assert set(entries) == set(expected_entries), f"{p} 的允许项对不上"

    # path_is_trusted 用批量查之后，结论不能跟逐级查时不一样。
    # 注意别断言它一定是 True —— tmp_path 在 %TEMP% 下（共享目录，
    # 对别的账户开放），返回 False 才是对的。这里比的是两种查法的**一致性**。
    def trusted_by_per_path(target):
        """复刻 path_is_trusted 的判定，但每次都单独查（走缓存外的路径）。"""
        for index, candidate in enumerate([target, *target.parents]):
            module._ACL_CACHE.clear()
            if not module.owner_is_trusted(candidate):
                return False
            rights = (
                module.ACL_WRITE_RIGHTS if index == 0 else module.ACL_ANCESTOR_RIGHTS
            )
            if module.foreign_aces(candidate, rights):
                return False
        return True

    expected = trusted_by_per_path(tmp_path)

    module._ACL_CACHE.clear()
    assert module.path_is_trusted(tmp_path) is expected


@pytest.mark.parametrize("name", PY_SCRIPTS)
def test_powershell_child_uses_own_module_path(name, monkeypatch):
    """子进程必须用自己那套 PSModulePath，不能继承机器上的环境变量。

    机器上的 PSModulePath 常常把 PowerShell 7 的模块目录排在前面
    （装过 PowerShell 7 就有）。Windows PowerShell 5.1 先在那个目录里
    找到 Microsoft.PowerShell.Security，程序集不兼容加载失败，Get-Acl
    直接变成「找不到命令」——属主被解析成空串，ACL 检查误报成
    「目录不可信」，真正的错误还被 stderr 丢掉。
    """
    module = _load(name)
    seen = []

    class Result:
        stdout = "OWNER|S-1-5-18|"
        stderr = ""
        returncode = 0

    def run(cmd, *args, **kwargs):
        seen.append((cmd, kwargs.get("env")))
        return Result()

    monkeypatch.setattr(module.subprocess, "run", run)
    module.run_powershell("Get-Acl")

    assert seen, f"{name} 没有调 PowerShell"
    for cmd, env in seen:
        assert env is not None, f"{name} 的子进程没带 PSModulePath"
        assert "PSModulePath" in env, f"{name} 的子进程没带 PSModulePath"
    # 5.1 的模块目录里不能混进 PowerShell 7 的
    desktop = module._powershell_module_path("desktop")
    assert "PowerShell\\7\\Modules" not in desktop, f"{name} 把 PS7 的模块喂给了 5.1"
    assert "WindowsPowerShell" in desktop, f"{name} 的 5.1 模块目录不对"
    # PowerShell 7 用自己那套
    assert "PowerShell\\7\\Modules" in module._powershell_module_path("core")


@pytest.mark.parametrize("name", PY_SCRIPTS)
def test_acl_owner_empty_is_an_error_not_a_verdict(name, monkeypatch):
    """Get-Acl 没成功时要报错，不能让它变成「目录不可信」。

    空属主一路走到 path_is_trusted() 只会得出「不可信」，把真正的错误
    （模块加载失败、权限不足）盖掉，排查时只能看到一句误导性的结论。
    """
    module = _load(name)

    class Result:
        stdout = "OWNER||"          # 属主是空串：Get-Acl 实际失败了
        stderr = "Get-Acl 失败"
        returncode = 0

    monkeypatch.setattr(module.subprocess, "run", lambda *a, **k: Result())
    module._ACL_CACHE.clear()
    with pytest.raises(RuntimeError) as excinfo:
        module.acl_info(Path("C:/definitely-not-here"))
    assert "属主" in str(excinfo.value), f"{name} 的报错没点名真正的原因"


@pytest.mark.parametrize("name", ["build_installer.ps1", "download_inno_setup.ps1"])
def test_powershell_scripts_fix_module_path(name):
    """PS 脚本自己也要修 PSModulePath：Get-Acl 同样会踩模块加载失败的坑。"""
    text = (PACKAGING / name).read_text(encoding="utf-8")
    assert "PSModulePath" in text, f"{name} 没修 PSModulePath，Get-Acl 可能加载不到"
    assert "PSEdition" in text, f"{name} 没区分 PowerShell 版本"
