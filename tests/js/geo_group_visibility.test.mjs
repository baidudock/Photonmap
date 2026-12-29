/* 侧栏目录树的「整组显隐」：一个目录下面到底藏着哪些点位。
 *
 * 用户要的是「能控制整个文件夹的隐藏」——点一下目录行，
 * 这个目录（含子目录）里的地图项全部隐藏。地图页收到的是一批 id，
 * 所以侧栏这边算 id 的规则必须准：一个都不漏、一个都不多。
 *
 * 这里把 shell.js 里的 geoIdsUnder 抠出来单独跑（纯函数，不碰 DOM），
 * 钉住三件事：
 *   1. 目录里的文件、文件里的点位全都在；
 *   2. 子目录里的点位也算进来（不漏）；
 *   3. 别的目录、别的文件的点位一个都不带（不多）。
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.js');

function extractIdsUnder() {
  const src = fs.readFileSync(SHELL, 'utf8');
  const start = src.indexOf('function geoIdsUnder(node) {');
  assert.ok(start > 0, 'shell.js 里找不到 geoIdsUnder');
  /* 函数体到下一个顶层 function 为止 */
  const rest = src.slice(start);
  const end = rest.indexOf('\nfunction ');
  return end > 0 ? rest.slice(0, end) : rest;
}

const geoIdsUnder = vm.runInNewContext('(' + extractIdsUnder() + ')');

/* vm 里的数组与本文件的数组不是同一个 realm，深比较前先搬过来 */
function ids(node) {
  return Array.from(geoIdsUnder(node));
}

/* 目录树节点：{ files: [文件组], dirs: Map(目录名 → 节点) } */
function dir(name, files, dirs) {
  return {
    name: name || '',
    path: name || '',
    files: files || [],
    dirs: new Map((dirs || []).map((d) => [d.name, d]))
  };
}

function group(...ids) {
  return { items: ids.map((id) => ({ id })) };
}

test('geoIdsUnder: 目录里的点位全都在', () => {
  const node = dir('旅行', [group('a', 'b')], []);
  assert.deepEqual(ids(node), ['a', 'b']);
});

test('geoIdsUnder: 子目录里的点位也算进来', () => {
  const node = dir('旅行', [group('a')], [
    dir('2024', [group('b')], [
      dir('西湖', [group('c')], [])
    ])
  ]);
  assert.deepEqual(ids(node), ['a', 'b', 'c']);
});

test('geoIdsUnder: 别的目录的点位不会混进来', () => {
  const node = dir('旅行', [group('a')], [
    dir('2024', [group('b')], [])
  ]);
  const other = dir('归档', [group('z')], []);
  /* 两个目录挂到同一个根上：各取各的，不能互相带出点位 */
  const root = dir('', [group('root')], []);
  root.dirs.set('旅行', node);
  root.dirs.set('归档', other);
  assert.deepEqual(ids(root.dirs.get('旅行')), ['a', 'b']);
  assert.deepEqual(ids(root.dirs.get('归档')), ['z']);
});

test('geoIdsUnder: 空目录不报错', () => {
  assert.deepEqual(ids(dir('空', [], [])), []);
});
