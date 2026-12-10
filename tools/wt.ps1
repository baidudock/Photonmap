# 并行会话的隔离检出工具。
#
#   .\tools\wt.ps1 new <名字>        开一个独立检出（基于当前 HEAD）
#   .\tools\wt.ps1 list              列出所有检出
#   .\tools\wt.ps1 clean <名字>      删掉一个检出（先确认没未提交改动）
#   .\tools\wt.ps1 clean-all         删掉全部「已合入 main」的残留检出
#
# 为什么需要它
# ------------
# 这个仓库可能被**多个会话同时改**。主工作区是共享的：一个会话改了文件
# 但还没提交，另一个会话会看到那份半成品 —— 2026-12-09 就这么出了事：
# 对方在 shell.js 里故意注入了一个 bug（用它的新测试验证），这边在它提交
# 之前打了包，把那份**带 bug 的未提交版本**装进了发布产物。
# 打完包对方提交并撤销了 bug，工作区又变干净 —— 事后完全看不出来。
#
# 所以约定是：**并行会话各自用 worktree 开独立检出**，主工作区只用来
# 合并与发版。检出之间不共享工作树，一个会话的未提交改动不会漏到
# 另一个会话眼前。
#
# 隔离不是万能的：合并回主分支时仍然要小心（别用 git stash，
# 见 AGENTS.md）。但它能消除「误把别人的中间状态打进包」这一类问题。
param(
    [Parameter(Position = 0)]
    [string]$Command = "list",
    [Parameter(Position = 1)]
    [string]$Name = ""
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)

function Get-WtRoot { return (Join-Path $root "tmp\worktrees") }

function Get-WtPaths {
    $base = Get-WtRoot
    if (-not (Test-Path $base)) { return @() }
    return @(Get-ChildItem $base -Directory -ErrorAction SilentlyContinue)
}

function Invoke-Git {
    param([string[]]$GitArgs)
    Push-Location $root
    try {
        $out = & git @GitArgs 2>&1
        if ($LASTEXITCODE -ne 0) {
            throw "git $($GitArgs -join ' ') 失败：`n$out"
        }
        return $out
    }
    finally { Pop-Location }
}

switch ($Command) {
    "new" {
        if (-not $Name) { throw "用法：wt.ps1 new <名字>" }
        $base = Get-WtRoot
        New-Item -ItemType Directory -Path $base -Force | Out-Null
        $target = Join-Path $base $Name
        if (Test-Path $target) {
            throw "已经存在：$target"
        }
        # 基于当前 HEAD 开独立分支。分支名带 wt/ 前缀，合并时一眼能认出来。
        Invoke-Git @("worktree", "add", "-b", "wt/$Name", $target, "HEAD") | Out-Null
        Write-Host "已开隔离检出：$target" -ForegroundColor Green
        Write-Host "  分支：wt/$Name（基于当前 HEAD）"
        Write-Host "  在这个目录里干活，主工作区看不到你的未提交改动。"
        Write-Host "  做完合并回 main：git -C <检出目录> ... 然后在主工作区 git merge wt/$Name"
    }

    "list" {
        $paths = Get-WtPaths
        if (-not $paths) {
            Write-Host "没有隔离检出（$((Get-WtRoot))）"
            break
        }
        Write-Host "隔离检出（$((Get-WtRoot))）：" -ForegroundColor Cyan
        foreach ($p in $paths) {
            $dirty = @(git -C $p.FullName status --porcelain 2>$null)
            $branch = (git -C $p.FullName rev-parse --abbrev-ref HEAD 2>$null)
            $head = (git -C $p.FullName rev-parse --short HEAD 2>$null)
            $state = if ($dirty.Count) { "有未提交改动（$($dirty.Count) 个文件）" } else { "干净" }
            Write-Host "  $($p.Name)  分支=$branch  HEAD=$head  $state"
        }
    }

    "clean" {
        if (-not $Name) { throw "用法：wt.ps1 clean <名字>" }
        $target = Join-Path (Get-WtRoot) $Name
        if (-not (Test-Path $target)) { throw "找不到：$target" }
        $dirty = @(git -C $target status --porcelain 2>$null)
        if ($dirty.Count) {
            Write-Host "拒绝清理：$Name 里有未提交改动：" -ForegroundColor Red
            $dirty | ForEach-Object { Write-Host "  $_" }
            throw "先提交或手动处理掉这些改动"
        }
        Invoke-Git @("worktree", "remove", $target) | Out-Null
        Invoke-Git @("branch", "-D", "wt/$Name") 2>$null | Out-Null
        Write-Host "已删除：$target" -ForegroundColor Green
    }

    "clean-all" {
        # 只删「已合入 main」且工作树干净的 —— 有价值的东西不能被误删
        $paths = Get-WtPaths
        if (-not $paths) {
            Write-Host "没有隔离检出"
            break
        }
        foreach ($p in $paths) {
            $dirty = @(git -C $p.FullName status --porcelain 2>$null)
            if ($dirty.Count) {
                Write-Host "跳过 $($p.Name)：有未提交改动"
                continue
            }
            $head = (git -C $p.FullName rev-parse HEAD 2>$null)
            Invoke-Git @("merge-base", "--is-ancestor", $head, "main") 2>$null
            if ($LASTEXITCODE -ne 0) {
                Write-Host "跳过 $($p.Name)：提交还没合入 main"
                continue
            }
            $branch = (git -C $p.FullName rev-parse --abbrev-ref HEAD 2>$null)
            Invoke-Git @("worktree", "remove", $p.FullName) | Out-Null
            if ($branch -like "wt/*") {
                Invoke-Git @("branch", "-D", $branch) 2>$null | Out-Null
            }
            Write-Host "已删除：$($p.Name)（已合入 main）" -ForegroundColor Green
        }
    }

    default {
        throw "未知命令：$Command（可用：new / list / clean / clean-all）"
    }
}
