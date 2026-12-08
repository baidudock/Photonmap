/* 照片回收站的剩余天数：hint 行里多了一段「N 天后自动清理」。
 *
 * 服务端（photonmap/trash.py）会在载入索引时把超过 30 天的照片真删掉，
 * 这里只负责把「还剩几天」算给用户看。算错不会删错东西，但会误导人，
 * 所以边界要钉住：
 *   - 刚删的显示 30（向上取整，与地点回收站一致）
 *   - 剩不足一天显示 1
 *   - 已过期显示 0（界面显示「即将自动清理」）
 *   - 时间戳读不懂返回 null（不显示期限，不猜）
 */

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));
const SHELL = path.join(HERE, '..', '..', 'photonmap', 'templates', 'shell.js');

function loadDaysLeft() {
  const source = fs.readFileSync(SHELL, 'utf8');
  const start = source.indexOf('const PHOTO_TRASH_TTL_DAYS');
  const end = source.indexOf('async function renderTrash()');
  assert.ok(start > 0 && end > start, 'shell.js 里找不到回收站保留期那段');
  const context = vm.createContext({ Date, Number });
  vm.runInContext(source.slice(start, end), context);
  return vm.runInContext('trashDaysLeft', context);
}

const daysAgo = (days) => new Date(Date.now() - days * 86400000).toISOString();

test('刚删的显示 30 天（向上取整）', () => {
  const left = loadDaysLeft();
  assert.equal(left(new Date().toISOString()), 30);
});

test('删了 10 天还剩 20 天', () => {
  const left = loadDaysLeft();
  assert.equal(left(daysAgo(10)), 20);
});

test('删了 29 天半还剩 1 天', () => {
  const left = loadDaysLeft();
  assert.equal(left(new Date(Date.now() - 29.5 * 86400000).toISOString()), 1);
});

test('超过 30 天返回 0（界面显示即将自动清理）', () => {
  const left = loadDaysLeft();
  assert.equal(left(daysAgo(31)), 0);
});

test('时间戳读不懂返回 null，不瞎算', () => {
  const left = loadDaysLeft();
  assert.equal(left('昨天'), null);
  assert.equal(left(''), null);
  assert.equal(left(null), null);
  assert.equal(left(undefined), null);
});

test('保留期与服务端一致（30 天）', () => {
  /* 两处各写一个常量，改一处忘另一处就会显示与实际不符。
     这里直接读 Python 源码核对，别靠记忆。 */
  const py = fs.readFileSync(
    path.join(HERE, '..', '..', 'photonmap', 'trash.py'),
    'utf8'
  );
  const match = py.match(/^TRASH_TTL_DAYS\s*=\s*(\d+)/m);
  assert.ok(match, 'trash.py 里找不到 TRASH_TTL_DAYS');
  assert.equal(Number(match[1]), 30, 'trash.py 的保留期改了，前端也要跟着改');
});
