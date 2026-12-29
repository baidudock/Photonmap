/* 导入文件夹时的文件挑选：Ctrl / Shift 多选语义 + 相对路径规则。
 *
 * 这两条规则是纯函数，单测里直接钉住：
 *   - applyPickAction：单击只选这一个，Ctrl 加选/减选，Shift 连选一段；
 *   - planImportRels：某个顶层文件夹下的文件全被选中 → 保留完整相对路径（带文件夹）；
 *     只选了一部分 → 不带文件夹（平铺）；平铺后撞名才退回子目录路径，
 *     否则服务端会按同一路径互相覆盖。
 */
import test from 'node:test';
import assert from 'node:assert/strict';
import Geo from '../../photonmap/templates/geo_import.js';

test('applyPickAction: 普通单击只留这一个', () => {
  const r = Geo.applyPickAction({ selected: [0, 1, 2], anchor: 0 }, 1, {});
  assert.deepEqual(r.selected, [1]);
  assert.equal(r.anchor, 1);
});

test('applyPickAction: Ctrl 加选', () => {
  const r = Geo.applyPickAction({ selected: [0], anchor: 0 }, 2, { ctrl: true });
  assert.deepEqual(r.selected, [0, 2]);
  assert.equal(r.anchor, 2);
});

test('applyPickAction: Ctrl 减选（再点一次就取消）', () => {
  const r = Geo.applyPickAction({ selected: [0, 2], anchor: 2 }, 2, { ctrl: true });
  assert.deepEqual(r.selected, [0]);
});

test('applyPickAction: Shift 连选一段，锚点不动', () => {
  const r = Geo.applyPickAction({ selected: [], anchor: 1 }, 4, { shift: true });
  assert.deepEqual(r.selected, [1, 2, 3, 4]);
  /* 锚点保持不变：接着 Shift 还能继续扩选 */
  assert.equal(r.anchor, 1);
  const again = Geo.applyPickAction(r, 6, { shift: true });
  assert.deepEqual(again.selected, [1, 2, 3, 4, 5, 6]);
});

test('applyPickAction: Shift 往前扩选也认', () => {
  const r = Geo.applyPickAction({ selected: [], anchor: 3 }, 1, { shift: true });
  assert.deepEqual(r.selected, [1, 2, 3]);
});

test('applyPickAction: Ctrl+Shift 把一段并进已有选择', () => {
  const r = Geo.applyPickAction({ selected: [0], anchor: 2 }, 4, { ctrl: true, shift: true });
  assert.deepEqual(r.selected, [0, 2, 3, 4]);
});

test('applyPickAction: 没有状态时按单击处理', () => {
  const r = Geo.applyPickAction(null, 3, {});
  assert.deepEqual(r.selected, [3]);
  assert.equal(r.anchor, 3);
});

test('路径小工具：第一段是顶层文件夹', () => {
  assert.equal(Geo.rootOf('旅行/2024/青岛.kml'), '旅行');
  assert.equal(Geo.rootOf('青岛.kml'), '');
  assert.equal(Geo.stripRoot('旅行/2024/青岛.kml'), '2024/青岛.kml');
  assert.equal(Geo.baseName('旅行/2024/青岛.kml'), '青岛.kml');
});

test('planImportRels: 全部选中 → 保留完整相对路径（带文件夹）', () => {
  const rels = ['旅行/2024/青岛.kml', '旅行/2024/西湖.kml'];
  const plan = Geo.planImportRels(rels, [0, 1]);
  assert.equal(plan[0].rel, '旅行/2024/青岛.kml');
  assert.equal(plan[1].rel, '旅行/2024/西湖.kml');
  assert.ok(plan[0].keepFolder);
  assert.ok(plan[1].keepFolder);
  assert.ok(plan[0].selected);
});

test('planImportRels: 只选一部分 → 不带文件夹（平铺）', () => {
  const rels = ['旅行/2024/青岛.kml', '旅行/2024/西湖.kml'];
  const plan = Geo.planImportRels(rels, [0]);
  assert.equal(plan[0].rel, '青岛.kml');
  assert.equal(plan[0].keepFolder, false);
  /* 没选的不带走 */
  assert.equal(plan[1].selected, false);
  assert.equal(plan[1].rel, '旅行/2024/西湖.kml');
});

test('planImportRels: 平铺后撞名才退回子目录路径（否则服务端会互相覆盖）', () => {
  /* 同一个顶层文件夹里有两个同名文件，且这个文件夹没有全选 → 走平铺 */
  const rels = ['旅行/甲/同名.kml', '旅行/乙/同名.kml', '旅行/丙/别的.kml'];
  const plan = Geo.planImportRels(rels, [0, 1]);
  assert.equal(plan[0].rel, '同名.kml');
  assert.equal(plan[1].rel, '乙/同名.kml');
  /* 两个最终路径必须不同 */
  assert.notEqual(plan[0].rel, plan[1].rel);
});

test('planImportRels: 不同顶层文件夹各自判断全选与否', () => {
  const rels = ['甲/a.kml', '甲/b.kml', '乙/c.kml'];
  const plan = Geo.planImportRels(rels, [0, 2]);
  /* 甲只选了一个 → 平铺 */
  assert.equal(plan[0].rel, 'a.kml');
  /* 乙全选了 → 带文件夹 */
  assert.equal(plan[2].rel, '乙/c.kml');
  assert.ok(plan[2].keepFolder);
});

test('planImportRels: 直接选单个文件（没有路径）时原样保留', () => {
  const plan = Geo.planImportRels(['西湖.kml'], [0]);
  assert.equal(plan[0].rel, '西湖.kml');
  assert.ok(plan[0].selected);
});
