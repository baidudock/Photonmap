/* e2e 脚本里的 waitUntil：轮询等待必须容忍表达式的中间态异常。
 *
 * 背景（2026-12-09 在 CI 上真实挂过一次）：Page.reload 之后立刻查 DOM，
 * 元素还没渲染出来 → getElementById 返回 null → 读 .textContent 抛
 * TypeError。旧版 waitUntil 直接把异常抛出去，整个脚本崩掉 ——
 * 不是「等待超时」，而是未捕获异常退出，前面几十项断言的成果全丢。
 *
 * 这里**从 e2e 脚本的真实源码里抠出 waitUntil** 来测（不复制逻辑），
 * 脚本改了这里会跟着变 —— 复制一份的话，改了脚本测试还照样过，等于没保护。
 *
 * 涉及两个脚本：e2e_geo_trash.mjs 与 e2e_photo_trash.mjs
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const TOOLS = path.join(HERE, '..', '..', 'tools');
const SCRIPTS = ['e2e_geo_trash.mjs', 'e2e_photo_trash.mjs'];

/* 从脚本源码里抠出 waitUntil 的定义 */
function extractWaitUntil(scriptName) {
  const src = fs.readFileSync(path.join(TOOLS, scriptName), 'utf8');
  const marker = 'async function waitUntil(';
  const start = src.indexOf(marker);
  assert.ok(start > 0, scriptName + ' 里找不到 waitUntil');
  /* 函数体结束于下一个顶格的 '}' */
  const rest = src.slice(start + marker.length);
  const end = rest.indexOf('\n}\n');
  assert.ok(end > 0, scriptName + ' 的 waitUntil 结尾没找到');
  return src.slice(start, start + marker.length + end + 2);
}

/* 把抠出来的 waitUntil 放进一个沙箱，evaluate 由测试注入。
 *
 * 抠出来的代码里调的是脚本自己定义的 evaluate（真发 CDP 请求）。
 * 沙箱里没有它，会 ReferenceError —— 而那恰好也会被 waitUntil 的
 * try/catch 接住，测的就不是我们要的东西了。
 * 所以在沙箱里放一个同名 evaluate 桩件，正好被闭包捕获。
 */
function loadWaitUntil(scriptName, evaluate) {
  const code = extractWaitUntil(scriptName);
  const context = vm.createContext({
    console,
    setTimeout,
    clearTimeout,
    Date,
    JSON,
    evaluate,
  });
  vm.runInContext(code, context);
  return vm.runInContext('waitUntil', context);
}

for (const scriptName of SCRIPTS) {
  test(scriptName + '：中间态抛异常时继续等，不中断轮询', async () => {
    let calls = 0;
    const evaluate = async () => {
      calls += 1;
      if (calls < 3) {
        /* 模拟元素还没渲染出来：getElementById 返回 null，
           读 .textContent 就抛 TypeError */
        throw new TypeError("Cannot read properties of null (reading 'textContent')");
      }
      return 'ok';
    };
    const waitUntil = loadWaitUntil(scriptName, evaluate);
    /* 真实签名是 waitUntil(expression, label, timeoutMs) ——
       evaluate 不是参数，是脚本作用域里的闭包变量（沙箱里注入的那份）。 */
    const result = await waitUntil('expr', '等条件', 3000);
    assert.equal(result, 'ok');
    assert.equal(calls, 3, '异常不能中断轮询');
  });

  test(scriptName + '：一直抛异常时报「等待超时」，而不是冒出未捕获异常', async () => {
    const evaluate = async () => {
      throw new TypeError("Cannot read properties of null (reading 'textContent')");
    };
    const waitUntil = loadWaitUntil(scriptName, evaluate);
    await assert.rejects(
      () => waitUntil('expr', '等条件', 300),
      (err) => {
        /* 必须是「等待超时」，且带上最后一次异常的信息 —— 便于定位 */
        assert.match(err.message, /等待超时/);
        assert.match(err.message, /最后一次抛异常/);
        assert.match(err.message, /textContent/);
        return true;
      }
    );
  });

  test(scriptName + '：条件一直不成立（返回 false）时也报等待超时', async () => {
    const evaluate = async () => false;
    const waitUntil = loadWaitUntil(scriptName, evaluate);
    await assert.rejects(
      () => waitUntil('expr', '等条件', 200),
      /等待超时/
    );
  });
}
