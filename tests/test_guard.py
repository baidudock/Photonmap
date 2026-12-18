# -*- coding: utf-8 -*-
"""回归门禁入口自身的测试（防止门禁被悄悄削薄）。"""

from tools import guard


def test_fast_tier_has_behavior_js_templates_only():
    names = [name for name, _cmd, _hint in guard._build_steps("fast")]
    assert any("行为基线" in name for name in names)
    assert any("模板" in name for name in names)
    assert not any("pytest" in name for name in names)
    assert not any("端到端" in name for name in names)


def test_standard_tier_adds_pytest():
    names = [name for name, _cmd, _hint in guard._build_steps("standard")]
    assert any("pytest" in name for name in names)
    assert not any("端到端" in name for name in names)


def test_full_tier_adds_e2e_and_secrets():
    names = [name for name, _cmd, _hint in guard._build_steps("full")]
    assert any("pytest" in name for name in names)
    assert any("端到端" in name for name in names)
    assert any("密钥" in name for name in names)


def test_js_step_expands_test_files_list():
    cmd = guard._step_js()
    assert cmd[:2] == [guard._node(), "--test"]
    assert len(cmd) > 2
    assert all(item.endswith(".test.mjs") for item in cmd[2:])


def test_summary_line_prefers_tap_pass_fail():
    out = "ok 1 - x\n# pass 277\n# fail 0\n# duration_ms 12.3\n"
    assert guard._summary_line(out) == "# pass 277 / # fail 0"
