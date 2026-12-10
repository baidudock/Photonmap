/* 加载进度的显示与轮询：三个缺陷的回归保护。
 *
 * 背景（2026-12-10 用户报的现象）：
 * 侧栏一直显示「处理中…」，既没有总数、也没有「已处理几张」。
 *
 * 三个独立的根因：
 *
 * 1. **CSS 覆盖了 hidden 属性**
 *    ``#activity { display: flex; }`` 会盖掉 HTML 的 ``hidden``
 *    （hidden 靠浏览器默认样式表的 ``display: none`` 生效）。
 *    于是 JS 设了 ``el.hidden = true`` 也藏不住，活动条永远转圈。
 *
 * 2. **轮询的守卫写错了**
 *    原来是 ``if (LOADING_STATE.active)``。页面打开时扫描往往还没开始
 *    （服务先起来、浏览器后打开），服务端此时报 ``active=false`` ——
 *    于是这一轮不查、下一轮也因为 active 还是 false 而不查，
 *    **轮询永远不会开始**。
 *
 * 3. **「扫描还没开始」与「已经扫完」分不开**
 *    两者都表现为 ``active=false``、``elapsed=null``，
 *    前端没法判断还要不要继续问。
 *    现在用三个正交标志：``active``（正在处理）、
 *    ``started``（曾经开始）、``finished``（已经结束）。
 *
 * 这里**从 shell.js 的真实源码里抠出函数**来测（不复制逻辑）——
 * 脚本改了这里会跟着变；复制一份的话，改了实现测试还照样过，等于没保护。
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.join(HERE, '..', '..');
const SHELL_JS = path.join(ROOT, 'photonmap', 'templates', 'shell.js');
const SHELL_HTML = path.join(ROOT, 'photonmap', 'templates', 'shell.html');

const SRC = fs.readFileSync(SHELL_JS, 'utf8');
const HTML = fs.readFileSync(SHELL_HTML, 'utf8');

/* 从源码里抠出 etaText 的定义 */
function extractFunction(marker) {
  const start = SRC.indexOf(marker);
  assert.ok(start > 0, 'shell.js 里找不到 ' + marker);
  const braceAt = SRC.indexOf('{', start);
  let depth = 0;
  let i = braceAt;
  for (; i < SRC.length; i += 1) {
    if (SRC[i] === '{') depth += 1;
    else if (SRC[i] === '}') {
      depth -= 1;
      if (depth === 0) break;
    }
  }
  return SRC.slice(start, i + 1);
}

/* 造一个最小 DOM 沙箱：只提供 updateActivity 用到的东西 */
function makeSandbox(state) {
  const el = { hidden: true };
  const text = { textContent: '' };
  const sandbox = {
    LOADING_STATE: state,
    document: {
      getElementById(id) {
        if (id === 'activity') return el;
        if (id === 'activity-text') return text;
        return null;
      },
    },
    console,
  };
  vm.createContext(sandbox);
  return { sandbox, el, text };
}

/* 把 LOADING_STATE 声明与 etaText / updateActivity 一起抠出来跑。
 *
 * LOADING_STATE 的声明要从源码里抠（这样改了字段名测试会跟着失败），
 * 但**初始值要用测试自己的** —— 源码里那个是全 false 的默认值。 */
function runUpdateActivity(state) {
  const { sandbox, el, text } = makeSandbox(state);
  const stateDecl = /const LOADING_STATE = \{[\s\S]*?\};/.exec(SRC);
  assert.ok(stateDecl, 'shell.js 里找不到 LOADING_STATE 声明');
  const code = [
    'var LOADING_STATE = ' + JSON.stringify(state) + ';',
    extractFunction('function etaText('),
    extractFunction('function updateActivity('),
    'updateActivity({});',
  ].join('\n');
  vm.runInContext(code, sandbox);
  return { el, text };
}

test('CSS：#activity 的 hidden 属性必须真正生效', () => {
  /* 缺陷 1：``#activity { display: flex; }`` 覆盖了 hidden。
   * 同一个文件里的 #browse / #photo-preview / #locate 都是这么写的 ——
   * 说明作者知道这个坑，只是 #activity 漏了。 */
  assert.ok(
    /#activity\[hidden\]\s*\{[^}]*display:\s*none/.test(HTML),
    'CSS 里缺 #activity[hidden] { display: none } —— '
    + 'hidden 属性会被 #activity 的 display:flex 覆盖掉，活动条永远转圈',
  );
});

test('轮询条件不能只看 active', () => {
  /* 缺陷 2：页面打开时扫描还没开始，服务端报 active=false。
   * 只看 active 的话轮询永远不会开始。 */
  const pollBlock = /if \(([^)]*LOADING_STATE[^)]*)\) \{[\s\S]{0,400}?fetch\('\/api\/loading'/.exec(SRC);
  assert.ok(pollBlock, 'shell.js 里找不到加载状态的轮询分支');

  const condition = pollBlock[1];
  assert.ok(
    condition.includes('LOADING_STATE.started') || condition.includes('!LOADING_STATE.finished'),
    '轮询条件只看 ' + condition + ' —— 扫描还没开始时（active=false）'
    + '轮询永远不会开始，活动条会一直停在「处理中…」',
  );
});

test('加载状态有 started / finished 两个正交标志', () => {
  /* 缺陷 3：「扫描还没开始」与「已经扫完」都表现为 active=false，
   * 分不开就没法判断还要不要继续问。 */
  const stateDecl = /const LOADING_STATE = \{[\s\S]*?\};/.exec(SRC);
  assert.ok(stateDecl, 'shell.js 里找不到 LOADING_STATE 声明');
  assert.ok(stateDecl[0].includes('started'), 'LOADING_STATE 少了 started');
  assert.ok(stateDecl[0].includes('finished'), 'LOADING_STATE 少了 finished');
});

test('加载中显示 N/M、剩余张数与预计时间', () => {
  const state = { active: true, done: 120, total: 500, elapsed: 30, checked: true,
                  finished: false, started: true };
  const { el, text } = runUpdateActivity(state);
  assert.equal(el.hidden, false, '加载中活动条应该显示');
  assert.ok(text.textContent.includes('120'), '没显示已加载张数：' + text.textContent);
  assert.ok(text.textContent.includes('500'), '没显示总数：' + text.textContent);
  assert.ok(text.textContent.includes('380'), '没显示剩余张数：' + text.textContent);
  assert.ok(text.textContent.includes('预计'), '没显示预计时间：' + text.textContent);
});

test('加载完成后活动条收起', () => {
  /* 加载完还杵着一条「已加载 N 张」的提示条是多余的 ——
   * 侧栏的计数行已经写了总数。 */
  const state = { active: false, done: 500, total: 500, elapsed: 60, checked: true,
                  finished: true, started: true };
  const { el } = runUpdateActivity(state);
  assert.equal(el.hidden, true, '加载完成后活动条应该收起');
});

test('扫描还没开始时活动条收起（没有活要显示）', () => {
  const state = { active: false, done: 0, total: 0, elapsed: null, checked: true,
                  finished: false, started: false };
  const { el } = runUpdateActivity(state);
  assert.equal(el.hidden, true, '没有加载任务时不该显示活动条');
});

test('etaText：没数据或已完成时不估时间', () => {
  const sandbox = { console };
  vm.createContext(sandbox);
  vm.runInContext(extractFunction('function etaText('), sandbox);

  assert.equal(sandbox.etaText(0, 100, 30), '', '还没开始处理不该估时间');
  assert.equal(sandbox.etaText(100, 100, 30), '', '已经完成不该估时间');
  assert.equal(sandbox.etaText(50, 0, 30), '', '不知道总数不该估时间');
  assert.equal(sandbox.etaText(50, 100, null), '', '没有 elapsed 不该估时间');

  const eta = sandbox.etaText(50, 100, 30);
  assert.ok(eta.includes('预计'), '应该给出预计时间：' + eta);
});

test('etaText：剩余不足一秒时说「即将完成」', () => {
  const sandbox = { console };
  vm.createContext(sandbox);
  vm.runInContext(extractFunction('function etaText('), sandbox);
  /* done=999, total=1000, elapsed=1 → 剩余约 0.001 秒 */
  assert.equal(sandbox.etaText(999, 1000, 1), '即将完成');
});
