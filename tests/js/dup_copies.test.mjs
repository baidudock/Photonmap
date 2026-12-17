/* 重复照片的折叠。
 *
 * 背景：同一张照片常有多个副本（IMG_0001.jpg 与 IMG_0001.jpeg、
 * 转存压缩版、原图与微信保存版……）。服务端按图像指纹把它们分组，
 * 给副本行打了 `dup_of`（指向代表行）与 `dup_count`（副本数）。
 *
 * 侧栏默认把副本收起来，只留代表并标出「还有 N 份重复」，
 * 用户点「显示重复」后全部铺开。
 *
 * 这里把 shell.js 里负责分组的那几个函数抠出来跑一遍，重点验：
 *   1. 副本归到代表名下，代表自己不被当成副本
 *   2. 没有标记的行全部当代表（向后兼容旧数据）
 *   3. 副本数优先用服务端的 dup_count，没给就现数
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.js');

function loadFns() {
  const html = fs.readFileSync(SHELL, 'utf8');
  const start = html.indexOf('let showDuplicates = false;');
  const end = html.indexOf('/* 设置筛选词。');
  assert.ok(start > 0 && end > start, 'shell.js 里找不到重复折叠那一段');

  const source = html.slice(start, end);
  const context = vm.createContext({
    console,
    localStorage: {
      getItem() { return null; },
      setItem() {},
    },
  });
  vm.runInContext(source, context);
  return vm.runInContext(
    '({ isDuplicate, splitDuplicates, duplicateCount })',
    context
  );
}

test('副本归到代表名下，代表自己不算副本', () => {
  const { splitDuplicates } = loadFns();
  const rows = [
    { key: 'a', name: 'IMG_0001.jpg', dup_count: 1 },
    { key: 'b', name: 'IMG_0001.jpeg', dup_of: 'a' },
    { key: 'c', name: 'IMG_0002.jpg' },
  ];
  const { representatives, copies } = splitDuplicates(rows);
  /* vm 里的数组来自另一个 realm，原型不同 —— 用 JSON 取普通值再比 */
  assert.deepEqual(JSON.parse(JSON.stringify(representatives.map((r) => r.key))), ['a', 'c']);
  assert.equal(copies.get('a').length, 1);
  assert.equal(copies.get('a')[0].key, 'b');
});

test('没有标记的行都当代表', () => {
  const { splitDuplicates } = loadFns();
  const rows = [{ key: 'a' }, { key: 'b' }, { key: 'c' }];
  const { representatives, copies } = splitDuplicates(rows);
  assert.equal(representatives.length, 3);
  assert.equal(copies.size, 0);
});

test('副本数优先用服务端的 dup_count', () => {
  const { duplicateCount } = loadFns();
  const copies = new Map([['a', [{ key: 'b' }]]]);
  // 服务端给了 3 份，就信服务端的（现数只数到眼前这些）
  assert.equal(duplicateCount({ key: 'a', dup_count: 3 }, copies), 3);
  // 没给就现数一遍
  assert.equal(duplicateCount({ key: 'a' }, copies), 1);
  // 都没有就是 0
  assert.equal(duplicateCount({ key: 'z' }, copies), 0);
});

test('isDuplicate 只认有 dup_of 的行', () => {
  const { isDuplicate } = loadFns();
  assert.equal(isDuplicate({ key: 'a', dup_of: 'x' }), true);
  assert.equal(isDuplicate({ key: 'a' }), false);
  assert.equal(isDuplicate({ key: 'a', dup_of: '' }), false);
  assert.equal(isDuplicate(null), false);
});

test('多份副本都挂到同一个代表下', () => {
  const { splitDuplicates } = loadFns();
  const rows = [
    { key: 'a', dup_count: 2 },
    { key: 'b', dup_of: 'a' },
    { key: 'c', dup_of: 'a' },
  ];
  const { representatives, copies } = splitDuplicates(rows);
  assert.equal(representatives.length, 1);
  assert.equal(copies.get('a').length, 2);
});
