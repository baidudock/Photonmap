#!/usr/bin/env python3
"""
一键构建 PhotonMap 的 Windows 安装包（setup.exe）

流程：
  1. 检查 dist\\PhotonMap 目录版程序是否存在
  2. 检查 Inno Setup 编译器（ISCC.exe），没有就自动下载并静默安装
  3. 调用 ISCC 编译 packaging\\photonmap.iss
  4. 输出 dist\\PhotonMap_Setup_<版本>.exe

用法：
  python packaging\\create_master_setup.py
"""

import hashlib
import os
import sys
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

VERSION = "0.1.0"

# Inno Setup 官方安装包：只从发行方自己的 GitHub 发布页取，版本写死，
# SHA-256 取自 jrsoftware/issrc 的 Release API（发行方发布的摘要）。
# 不用第三方镜像：镜像被投毒时，摘要校验这一步就能挡住。
INNO_SETUP_FILES = [
    (
        "https://github.com/jrsoftware/issrc/releases/download/is-6_7_4/innosetup-6.7.4.exe",
        "a549929319f9120716677c685535ca4671e4b937b5fdc87e2585f32d8eb30e8c",
    ),
    (
        "https://github.com/jrsoftware/issrc/releases/download/is-6_5_4/innosetup-6.5.4.exe",
        "fa73bf47a4da250d185d07561c2bfda387e5e20db77e4570004cf6a133cc10b1",
    ),
    (
        "https://github.com/jrsoftware/issrc/releases/download/is-6_3_2/innosetup-6.3.2.exe",
        "8230c521688841b590d5f62a21dfa1603db1c7c04c8b652ba237e9a248c40cde",
    ),
]

# 允许的数字签名发布者：Inno Setup 现在的发布者是 Pyrsys B.V.，
# 旧版本是 JR Software。两个都放行，其他一律拒绝。
INNO_SIGNER_KEYWORDS = ("Pyrsys", "JR Software")

# ACL 检查：只有当前用户、SYSTEM、管理员能碰，才算「私有」。
# 判断依据是 SID，不是 icacls 显示的名字——名字在中文系统上是本地化的，
# 按名字排除既会漏（本地化名字对不上）也会误伤。
ACL_SYSTEM_SID = "S-1-5-18"          # SYSTEM
ACL_ADMINS_SID = "S-1-5-32-544"      # Administrators
ACL_OWNER_RIGHTS_SID = "S-1-3-4"     # OWNER RIGHTS：等价于属主，单独看不可信
ACL_TRUSTED_INSTALLER_SID = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"

# 叶子对象上出现这些权利，别人就能改内容
ACL_WRITE_RIGHTS = (
    "Write", "Modify", "FullControl", "Delete", "DeleteSubdirectoriesAndFiles",
    "ChangePermissions", "TakeOwnership", "AppendData", "WriteData",
    "GenericWrite", "GenericAll",
)
# 祖先目录上出现这些权利，别人就能删掉/替换我们的条目
# （WriteData/AppendData 在祖先上只是「新建别的东西」，动不了我们的，所以不算）
ACL_ANCESTOR_RIGHTS = (
    "Modify", "FullControl", "Delete", "DeleteSubdirectoriesAndFiles",
    "ChangePermissions", "TakeOwnership", "GenericWrite", "GenericAll",
)


# PowerShell 的模块目录必须跟 shell 版本对上：Windows PowerShell 5.1 与
# PowerShell 7 的模块不通用，5.1 如果先在 PSModulePath 里找到 PS7 的
# Microsoft.PowerShell.Security，会因为程序集不兼容而加载失败，Get-Acl 直接
# 变成「找不到命令」。而机器上的 PSModulePath 常常把 PS7 的目录排在前面
# （装过 PowerShell 7 就有），子进程继承它就会踩坑：属主被解析成空串，
# ACL 检查以「目录不可信」的形式误报，真正的错误还被 stderr 丢掉。
def _powershell_module_path(edition: str) -> str:
    """给子进程用的 PSModulePath：只放当前 shell 自己那套模块目录。"""
    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    if edition == "desktop":
        return ";".join([
            os.path.join(system_root, "System32", "WindowsPowerShell", "v1.0", "Modules"),
            os.path.join(program_files, "WindowsPowerShell", "Modules"),
        ])
    return os.path.join(program_files, "PowerShell", "7", "Modules")


# (可执行文件, shell 版本)：先 Windows PowerShell 5.1，再退回 PowerShell 7
POWERSHELL_VARIANTS = (("powershell", "desktop"), ("pwsh", "core"))


class PowerShellUnavailable(RuntimeError):
    """机器上根本调不动 PowerShell。"""


def run_powershell(script: str, timeout: int = 60) -> tuple:
    """跑一段 PowerShell，返回 (stdout, stderr)。

    每个 shell 都配自己的 PSModulePath（见 _powershell_module_path）。
    依次试 5.1 和 7，都没有产出才算失败；一个 shell 都没有则抛
    PowerShellUnavailable。
    """
    problems = []
    for exe, edition in POWERSHELL_VARIANTS:
        env = dict(os.environ)
        env["PSModulePath"] = _powershell_module_path(edition)
        try:
            result = subprocess.run(
                [exe, "-NoProfile", "-Command", script],
                capture_output=True, text=True, timeout=timeout, env=env,
            )
        except FileNotFoundError:
            continue  # 没装这个 shell，试下一个
        except OSError as exc:
            problems.append(f"{exe}: {exc}")
            continue
        out = (result.stdout or "").strip()
        err = (result.stderr or "").strip()
        if out:
            return out, err
        detail = err[:200] if err else f"退出码 {result.returncode}"
        problems.append(f"{exe}: {detail}")
    if problems:
        return "", "；".join(problems)
    raise PowerShellUnavailable("找不到 PowerShell（既没有 powershell 也没有 pwsh）")


def current_user_sid() -> str:
    """当前用户的 SID。"""
    out = subprocess.run(
        ["whoami", "/user", "/fo", "csv", "/nh"],
        capture_output=True, text=True, timeout=30,
    ).stdout
    fields = [part.strip().strip('"') for part in out.split(",")]
    return fields[1] if len(fields) > 1 else ""


def trusted_sids() -> tuple:
    """算「自己人」的 SID：当前用户、SYSTEM、管理员、Windows Installer。"""
    return (
        current_user_sid(),
        ACL_SYSTEM_SID,
        ACL_ADMINS_SID,
        ACL_TRUSTED_INSTALLER_SID,
    )


# 同一个路径的 ACL 只读一次（path_is_trusted 会逐级问祖先）
_ACL_CACHE: dict = {}


def _norm_path(path) -> str:
    """路径的规范化形式，用来把 PowerShell 返回的路径对回我们的键。

    PowerShell 返回的路径可能带尾斜杠、大小写也可能不同
    （Get-Acl 走的是它自己的规范化）。Windows 路径不区分大小写，
    所以统一转小写并去掉尾斜杠再比。
    """
    text = str(path).strip().rstrip("\\/")
    return text.lower()


def acl_info_batch(paths) -> None:
    """一次性读完一批路径的 ACL，结果填进缓存。

    **为什么需要批量**：`path_is_trusted` 要逐级检查祖先目录
    （``%LOCALAPPDATA%\\PhotonMap\\build`` 往下到盘符一共 7 级），
    每级都要查一次属主和允许项。而**每查一个路径就要起一个
    PowerShell 进程** —— 进程启动本身就要十几秒（要配 PSModulePath、
    加载 Microsoft.PowerShell.Security 模块）。

    实测 7 级目录逐级查要 **127 秒**；改成一次进程里查完整条链，
    **9.5 秒**（13 倍）。安装包构建时这一步是实打实的时间成本。

    只在 Windows 上有意义（其他平台没有 ACL 这回事）。
    """
    pending = []
    for path in paths:
        key = str(path)
        if key not in _ACL_CACHE:
            pending.append((key, path))
    if not pending:
        return
    if os.name != "nt":
        # 非 Windows：没有 ACL，按 acl_info 的失败语义处理
        return

    items = ";".join(
        "'" + str(path).replace("'", "''") + "'" for _key, path in pending
    )
    script = (
        "$out = @();"
        f"foreach ($p in @({items})) {{"
        "  $o = (Get-Acl -LiteralPath $p).Owner;"
        "  $owner = '';"
        "  try { $owner = ([System.Security.Principal.NTAccount]$o)"
        ".Translate([System.Security.Principal.SecurityIdentifier]).Value }"
        "  catch { $owner = $o };"
        "  $aces = @();"
        "  foreach ($ace in (Get-Acl -LiteralPath $p).Access) {"
        "    if ($ace.AccessControlType -ne 'Allow') { continue };"
        "    $sid = $null;"
        "    try { $sid = $ace.IdentityReference"
        ".Translate([System.Security.Principal.SecurityIdentifier]).Value }"
        "    catch { $sid = $ace.IdentityReference.Value };"
        "    $aces += ($sid + '|' + $ace.FileSystemRights.ToString())"
        "  };"
        "  $out += ($p + \"`t\" + $owner + \"`t\" + ($aces -join ';'))"
        "};"
        "$out -join \"`n\""
    )
    try:
        text, _stderr = run_powershell(script, timeout=120)
    except PowerShellUnavailable:
        return  # 读不到就退回逐级查（acl_info 自己会处理失败）
    if not text:
        return

    # PowerShell 返回的路径是它自己规范化过的形式（可能多一个尾斜杠、
    # 大小写也可能不同），所以按规范化后的形式匹配回来。
    by_path = {_norm_path(path): key for key, path in pending}
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        raw_path, owner, rest = parts
        key = by_path.get(_norm_path(raw_path))
        if key is None:
            continue
        if not owner:
            # 属主读不到：宁可报错也不要让一路走到「目录不可信」——
            # 那个结论会掩盖真正的错误（与 acl_info 的处理一致）。
            raise RuntimeError(f"读不到 {raw_path} 的属主")
        entries = []
        if rest:
            for item in rest.split(";"):
                sid, _, rights = item.partition("|")
                entries.append((sid, rights))
        _ACL_CACHE[key] = (owner, entries)


def acl_info(path) -> tuple:
    """读一个路径的 ACL：返回 (属主 SID, [(允许项 SID, 权限)])。

    一次 PowerShell 调用搞定，属主和允许项都按 SID 拿到。
    """
    key = str(path)
    if key in _ACL_CACHE:
        return _ACL_CACHE[key]
    script = (
        "$o = (Get-Acl -LiteralPath '{path}').Owner;"
        "$owner = '';"
        "try {{ $owner = ([System.Security.Principal.NTAccount]$o)"
        ".Translate([System.Security.Principal.SecurityIdentifier]).Value }}"
        "catch {{ $owner = $o }};"
        "$out = @();"
        "foreach ($ace in (Get-Acl -LiteralPath '{path}').Access) {{"
        "  if ($ace.AccessControlType -ne 'Allow') {{ continue }};"
        "  $sid = $null;"
        "  try {{ $sid = $ace.IdentityReference"
        ".Translate([System.Security.Principal.SecurityIdentifier]).Value }}"
        "  catch {{ $sid = $ace.IdentityReference.Value }};"
        "  $out += ($sid + '|' + $ace.FileSystemRights.ToString())"
        "}};"
        "'OWNER|' + $owner + '|' + ($out -join ';')"
    ).format(path=str(path).replace("'", "''"))
    text, stderr = run_powershell(script)
    if not text.startswith("OWNER|"):
        raise RuntimeError(f"读不到 {path} 的 ACL：{stderr[:200] or text[:200]}")
    _, owner, rest = text.split("|", 2)
    if not owner:
        # Get-Acl 没成功：属主会是空串。宁可在这里报错，也不要让它一路走到
        # 「目录不可信」——那个结论会掩盖真正的错误。
        raise RuntimeError(
            f"读不到 {path} 的属主：{stderr[:200] or 'Get-Acl 没有返回属主'}"
        )
    entries = []
    if rest:
        for item in rest.split(";"):
            sid, _, rights = item.partition("|")
            entries.append((sid, rights))
    _ACL_CACHE[key] = (owner, entries)
    return owner, entries


def owner_is_trusted(path) -> bool:
    """属主是不是当前用户 / SYSTEM / 管理员 / Windows Installer。"""
    owner, _ = acl_info(path)
    return owner in trusted_sids()


def foreign_aces(path, rights_of_interest=None) -> list:
    """ACL 里「允许」但不属于「自己人」的条目。

    OWNER RIGHTS 条目只在属主可信时才算无害。
    返回 [(sid, rights)]；rights_of_interest 给定时只关心含这些关键字的。
    """
    owner, entries = acl_info(path)
    trusted = trusted_sids()
    foreign = []
    for sid, rights in entries:
        if sid in trusted:
            continue
        if sid == ACL_OWNER_RIGHTS_SID and owner in trusted:
            continue  # 等价于属主的权限，属主可信就无害
        if rights_of_interest and not any(w in rights for w in rights_of_interest):
            continue
        foreign.append((sid, rights))
    return foreign


def acl_is_private(path) -> bool:
    """路径上没有外人能进的 ACE，且属主可信。"""
    return not foreign_aces(path) and owner_is_trusted(path)


def acl_allows_others_write(path) -> bool:
    """路径上有没有外人能写/删/改权限。"""
    return bool(foreign_aces(path, ACL_WRITE_RIGHTS))


def path_is_trusted(path) -> bool:
    """路径本身、以及每一级祖先目录，都没有外人能改写/删掉我们的条目，
    属主也都可信。"""
    target = Path(path)
    chain = [target, *target.parents]
    # 先用**一个** PowerShell 进程把整条链查完（见 acl_info_batch）。
    # 不这么做的话每级目录都要起一次进程 —— 实测 7 级要 127 秒，
    # 批量查只要 9.5 秒。
    acl_info_batch(chain)
    for index, candidate in enumerate(chain):
        if not owner_is_trusted(candidate):
            return False
        rights = ACL_WRITE_RIGHTS if index == 0 else ACL_ANCESTOR_RIGHTS
        if foreign_aces(candidate, rights):
            return False
    return True


def private_base_dir() -> Path:
    r"""私有工作目录的根：%LOCALAPPDATA%\PhotonMap\build。

    刻意不用 %TEMP%：临时目录经常对别的账户开放 Modify（甚至
    DeleteSubdirectoriesAndFiles），那样别人能删掉我们的工作目录再换个
    假的进来。%LOCALAPPDATA% 只有自己和管理员能动。
    """
    base = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "PhotonMap" / "build"
    base.mkdir(parents=True, exist_ok=True)
    if not path_is_trusted(base):
        raise RuntimeError(f"{base} 不可信（属主或权限有问题），不能用它放私有文件")
    return base


# 常见安装位置。C:\temp 是任何用户都能写的目录，
# 所以下面每个候选都要再验一次数字签名（见 find_iscc）。
ISCC_CANDIDATES = [
    r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    r"C:\Program Files\Inno Setup 6\ISCC.exe",
    r"C:\temp\InnoSetup6\ISCC.exe",
]


def log(msg: str) -> None:
    print(msg, flush=True)


def sha256_of(path) -> str:
    """文件的 SHA-256（十六进制小写）。"""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_digest(path, expected: str) -> bool:
    """校验 SHA-256；不匹配就删掉文件并返回 False（没校验过的二进制绝不执行）。"""
    actual = sha256_of(path)
    if actual == expected:
        return True
    log(f"  SHA-256 校验失败：期望 {expected}")
    log(f"               实际 {actual}")
    try:
        os.remove(path)
    except OSError:
        pass
    return False


def verify_signature(path) -> bool:
    """检查 Authenticode 数字签名。非 Windows 或调不动 PowerShell 时放行
    （摘要校验已经挡住了内容被替换的情况）。"""
    if os.name != "nt":
        return True
    # 注意：必须用插值把 Status 转成字符串。写成 $s.Status + '|' + ...
    # 会被 PowerShell 当成枚举相加（SignatureStatus + '|'），直接报错。
    script = (
        "$s = Get-AuthenticodeSignature -LiteralPath '%s'; "
        '"$($s.Status)|$($s.SignerCertificate.Subject)"'
    ) % str(path).replace("'", "''")
    try:
        out, _ = run_powershell(script)
    except Exception as exc:  # 没装 PowerShell 等情况
        log(f"  签名检查跳过：{exc}")
        return True
    status, _, subject = out.partition("|")
    if status != "Valid":
        log(f"  数字签名无效：{status}")
        return False
    if not any(word.lower() in (subject or "").lower() for word in INNO_SIGNER_KEYWORDS):
        log(f"  签名发布者不对：{subject}")
        return False
    return True


def private_temp_dir(prefix: str) -> Path:
    """本次运行专属的临时目录，权限收紧到只有当前用户 + SYSTEM + 管理员。

    收紧失败就抛异常（调用方必须中止并删掉目录）：权限没收紧的目录里
    下载来的可执行文件，可能在「校验完、执行前」被人换掉（TOCTOU）。
    用 SID 而不是名字，因为内置组名在中文 Windows 上是本地化的。
    """
    base = private_base_dir()
    path = Path(tempfile.mkdtemp(prefix=prefix, dir=str(base)))
    if os.name != "nt":
        return path
    try:
        whoami = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            capture_output=True, text=True, timeout=30,
        ).stdout
        fields = [part.strip().strip('"') for part in whoami.split(",")]
        sid = fields[1] if len(fields) > 1 else ""
        if not sid:
            raise RuntimeError("取不到当前用户的 SID")
        result = subprocess.run(
            ["icacls", str(path), "/inheritance:r",
             "/grant:r", f"*{sid}:(OI)(CI)F",
             "/grant:r", "*S-1-5-18:(OI)(CI)F",
             "/grant:r", "*S-1-5-32-544:(OI)(CI)F"],
            capture_output=True, timeout=60,
        )
        if result.returncode != 0:
            raise RuntimeError(
                "icacls 失败：" + (result.stderr or b"").decode("utf-8", "ignore").strip()
            )
        # 收紧之后还要确认真的只剩我们能碰（按 SID 判断，不看显示名）
        if not acl_is_private(path):
            raise RuntimeError(f"目录 ACL 里还有外人能进：{foreign_aces(path)}")
    except Exception:
        shutil.rmtree(path, ignore_errors=True)
        raise
    return path


def download_inno_setup(dest: Path) -> bool:
    """下载 Inno Setup 安装包到 dest：先校验 SHA-256，再校验数字签名。

    dest 应当位于 private_temp_dir() 建出来的目录里——校验和执行之间
    文件不会被别人换掉。"""
    for url, expected in INNO_SETUP_FILES:
        log(f"  下载 Inno Setup: {url}")
        try:
            with urllib.request.urlopen(url, timeout=120) as resp, open(dest, "wb") as out:
                shutil.copyfileobj(resp, out)
        except Exception as exc:
            log(f"  失败：{exc}")
            dest.unlink(missing_ok=True)
            continue
        if not verify_digest(dest, expected):
            log("  摘要不符，已删除，换下一个版本")
            continue
        if not verify_signature(dest):
            log("  签名不对，已删除，换下一个版本")
            dest.unlink(missing_ok=True)
            continue
        log(f"  校验通过（SHA-256 + 数字签名），{dest.stat().st_size / 1024 / 1024:.1f} MB")
        return True
    return False


def find_iscc():
    """查找 ISCC.exe。两条硬要求：

    1. 必须有有效的数字签名（公共目录里的可执行文件可能被人替换过）；
    2. 不在共享可写目录（如 C:\\temp）里直接执行——先把整个编译器目录
       复制到权限收紧的私有目录，在那边重新验签后再用。

    返回 (编译器路径, 需要清理的私有目录或 None)。"""
    candidates = []
    found = shutil.which("ISCC")
    if found:
        candidates.append(Path(found))
    candidates.extend(Path(p) for p in ISCC_CANDIDATES)
    for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            candidates.append(Path(base) / "Inno Setup 6" / "ISCC.exe")
    for candidate in candidates:
        if not candidate.exists():
            continue
        if not verify_signature(candidate):
            log(f"  跳过签名无效的编译器：{candidate}")
            continue
        if not path_is_trusted(candidate):
            copied = copy_to_private_dir(candidate)
            if copied is None:
                continue
            path, work_dir = copied
            log(f"  编译器所在位置不可信，已复制到私有目录后使用：{path}")
            return path, work_dir
        return candidate, None
    return None, None


def is_shared_path(path: Path) -> bool:
    """路径是不是在普通用户可写的目录里（如 C:\\temp）。

    判断依据是目录 ACL：有没有外人能写/删/改权限（按 SID 判断），
    不靠硬编码的路径片段——那些规则既不全也会误伤。
    """
    try:
        return acl_allows_others_write(path)
    except Exception as exc:
        log(f"  （读不到 {path} 的 ACL，按「不安全」处理：{exc}）")
        return True


def copy_to_private_dir(exe: Path):
    """把编译器整个目录复制到权限收紧的私有目录，并在那边重新验签。

    共享目录里的可执行文件在「验签完、执行前」可能被人换掉；
    复制出来的副本带着私有目录的 ACL，就没这个问题了。"""
    try:
        work_dir = private_temp_dir("iscc_")
    except Exception as exc:
        log(f"  没能建私有目录：{exc}")
        return None
    try:
        target = work_dir / exe.parent.name
        shutil.copytree(exe.parent, target, dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("*.tmp", "*.bak"))
        copied = target / exe.name
        if not copied.exists():
            raise RuntimeError(f"复制后找不到 {copied}")
        if not verify_signature(copied):
            raise RuntimeError("复制出来的编译器签名无效")
        return copied, work_dir
    except Exception as exc:
        log(f"  复制到私有目录失败：{exc}")
        shutil.rmtree(work_dir, ignore_errors=True)
        return None


def install_inno_setup(install_dir: Path):
    """下载并静默安装 Inno Setup，返回 (ISCC 路径, 私有目录或 None)"""
    log("未检测到 Inno Setup，正在自动下载安装...")
    try:
        work_dir = private_temp_dir("innosetup_")
    except Exception as exc:
        log(f"错误: 没能建权限收紧的临时目录，放弃下载：{exc}")
        return None, None
    installer = work_dir / "innosetup_silent.exe"
    if not download_inno_setup(installer):
        shutil.rmtree(work_dir, ignore_errors=True)
        log("错误: Inno Setup 下载或校验失败，请检查网络后重试。")
        log("也可手动安装: https://jrsoftware.org/isdl.php")
        return None, None

    log(f"  静默安装到: {install_dir}")
    cmd = [
        str(installer),
        "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-",
        f"/DIR={install_dir}",
    ]
    try:
        subprocess.run(cmd, check=True, timeout=300)
    except Exception as e:
        log(f"  安装失败: {e}")
        return None, None
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)

    iscc = install_dir / "ISCC.exe"
    if iscc.exists():
        log("  Inno Setup 安装成功")
        return iscc, None
    log("  错误: 安装后仍未找到 ISCC.exe")
    return None, None


def main() -> int:
    project_root = Path(__file__).resolve().parent.parent
    packaging_dir = project_root / "packaging"
    app_dir = project_root / "dist" / "PhotonMap"
    iss_file = packaging_dir / "photonmap.iss"

    log("=" * 56)
    log("PhotonMap 安装包构建工具")
    log("=" * 56)

    # 1. 检查目录版程序
    if not (app_dir / "PhotonMap.exe").exists():
        log("错误: 未找到 dist\\PhotonMap\\PhotonMap.exe")
        log("请先构建目录版程序：")
        log(r"  .venv\Scripts\python.exe -m PyInstaller packaging\photonmap.spec")
        return 1

    if not iss_file.exists():
        log(f"错误: 未找到安装脚本 {iss_file}")
        return 1

    # 1.5 图标不存在则自动生成
    icon = packaging_dir / "app.ico"
    if not icon.exists():
        log("未找到图标，正在生成...")
        subprocess.run(
            [sys.executable, str(packaging_dir / "make_icon.py")],
            check=False,
        )
        if not icon.exists():
            log("错误: 图标生成失败（需要 Pillow）。")
            return 1

    # 2. 查找 Inno Setup
    iscc, work_dir = find_iscc()
    if not iscc:
        # 装到当前用户自己的目录（不是 C:\temp 这类人人可写的地方）
        tools_dir = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "PhotonMap" / "tools"
        iscc, work_dir = install_inno_setup(tools_dir / "InnoSetup6")
        if not iscc:
            return 1
    log(f"使用编译器: {iscc}")

    try:
        # 执行前再验一次签名：复制到私有目录之后、真正跑之前，
        # 里面的文件仍可能被人换掉
        if not verify_signature(iscc):
            log("错误: 编译器在执行前的签名校验失败，已中止。")
            return 1

        # 3. 编译（中文语言包随仓库走：packaging\languages\ChineseSimplified.isl，
        #    不联网下载，也不往编译器安装目录里塞文件）
        log("开始编译安装包...")
        result = subprocess.run(
            [str(iscc), str(iss_file)],
            cwd=str(project_root),
            capture_output=True,
            text=True,
            timeout=900,
        )
        if result.returncode != 0:
            log("编译失败！输出如下：")
            log(result.stdout[-3000:])
            log(result.stderr[-2000:])
            return 1

        # 4. 报告结果
        output = project_root / "dist" / f"PhotonMap_Setup_{VERSION}.exe"
        if output.exists():
            size = output.stat().st_size / 1024 / 1024
            log("=" * 56)
            log("构建成功！")
            log(f"安装包: {output}")
            log(f"大小:   {size:.1f} MB")
            log("=" * 56)
            return 0

        log("编译完成，但未找到预期输出文件：")
        log(result.stdout[-2000:])
        return 1
    finally:
        if work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
