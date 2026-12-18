# -*- coding: utf-8 -*-
"""CI workflow 文件的静态检查。

**为什么要有这个**：2026-12-18 发 v0.2.18 时，`test` job（Windows + PowerShell）
里内联了 `python - <<'PY'` —— 那是 bash 的 heredoc 语法，PowerShell 直接报
「ParserError: Missing file specification after redirection operator」，
三个 Python 版本的 job 全红，而本地（Git Bash）跑得好好的。

这类问题只有 CI 才暴露，所以要在提交前就挡住。
"""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
CI = WORKFLOWS / "ci.yml"


def _jobs() -> dict:
    data = yaml.safe_load(CI.read_text(encoding="utf-8"))
    return data.get("jobs", {})


def _steps_of(job: dict) -> list[tuple[str, str]]:
    """返回 [(step 名, run 脚本文本), ...]。"""
    out = []
    for step in job.get("steps", []) or []:
        if isinstance(step, dict) and step.get("run"):
            out.append((str(step.get("name") or ""), str(step["run"])))
    return out


def test_ci_yaml_is_valid():
    """YAML 能解析（顶层 `on:` 被 PyYAML 解析成 True 是正常的，别去「修」）。"""
    data = yaml.safe_load(CI.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    assert "jobs" in data


def test_no_bash_heredoc_in_windows_jobs():
    """Windows runner 的 job 里不许出现 `python - <<'PY'`（PowerShell 不支持）。

    2026-12-18 实测：v0.2.18 第一次推送时三个 Python 版本全红在这上面。
    要在 Windows job 里跑多行 Python，请写成独立 .py 脚本再调用。
    """
    for name, job in _jobs().items():
        if "windows" not in str(job.get("runs-on", "")):
            continue
        for step_name, script in _steps_of(job):
            assert not re.search(r"python\s+-\s*<<", script), (
                f"job「{name}」的步骤「{step_name}」里用了 bash heredoc "
                "(python - <<'PY')，但这个 job 跑在 Windows + PowerShell 上，"
                "会报 ParserError。写成独立 .py 脚本再调用。"
            )


def test_behavior_guard_runs_in_ci():
    """CI 必须跑行为基线 —— 既有功能冻结靠它守住。"""
    test_job = _jobs().get("test", {})
    names = " ".join(step_name for step_name, _script in _steps_of(test_job))
    assert "行为基线" in names, "CI 的 test job 没有跑行为基线"


def test_build_stamp_selfcheck_is_a_script_file():
    """指纹自检必须是独立脚本（Windows job 跑不了内联 heredoc）。"""
    script = WORKFLOWS.parent.parent / "tools" / "selfcheck_build_stamp.py"
    assert script.exists(), "缺少 tools/selfcheck_build_stamp.py"
    test_job = _jobs().get("test", {})
    for step_name, body in _steps_of(test_job):
        if "指纹" in step_name:
            assert "selfcheck_build_stamp.py" in body
            assert "<<'PY'" not in body
