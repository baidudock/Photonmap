/* 端到端辅助：驱动「右键导出 → 选保存文件夹」的面板（2026-12-31）。
 *
 * 用户反馈：「右键导出，文件直接下载到了某人文件夹，
 * 我希望可以让我选择文件夹再下载」。
 *
 * 右键导出现在会先弹目录浏览面板（#browse），用户选好文件夹才落盘。
 * 这个模块提供两个动作：
 *   - pickFolderInPanel(dir)：把面板导航到 dir 并点「保存到这个文件夹」
 *   - cancelFolderPanel()：点「取消」，这次导出不落盘
 *
 * 面板里的「↑ 上一级 / 盘符 / 粘路径」是给用户用的；测试只走最直接的一条：
 * 在路径输入框里填目标目录 → 回车 → 点「保存到这个文件夹」。
 */

/* 面板当前所在目录（browseCurrent 在页面里是模块内变量，读不到，
   所以从「路径输入框」的值拿 —— browseTo 每次都会写它）。 */
export const panelState = `(() => {
  const dialog = window.top.document.getElementById('browse');
  const path = window.top.document.getElementById('browse-path');
  const pick = window.top.document.getElementById('browse-pick');
  return {
    open: !!dialog && !dialog.hidden,
    title: dialog ? (dialog.querySelector('.head') || {}).textContent : '',
    pickLabel: pick ? pick.textContent : '',
    current: path ? path.value : '',
  };
})()`;

/* 导航到指定目录并等它真的加载完。

   注意：不能只看「路径输入框的值 == 目标目录」——navigateTo 自己就往输入框里
   填了目标路径，那个条件在请求返回之前就成立，等于自己骗自己。
   真正的判据是**服务端的目录列表响应回来了**：所以在页面里挂一个
   /api/browse 的响应计数器，等计数涨过 navigateTo 之前的基线。 */
export async function navigateTo(evaluate, dir, waitUntil) {
  /* 先装计数器（只装一次），并记下当前计数作为基线 */
  const base = await evaluate(`(() => {
    if (!window.top.__pmBrowseCount) {
      window.top.__pmBrowseCount = 0;
      const orig = window.top.fetch;
      window.top.fetch = function (url, opts) {
        const r = orig.apply(this, arguments);
        if (String(url).indexOf('/api/browse') >= 0) {
          r.then(() => { window.top.__pmBrowseCount += 1; })
            .catch(() => {});
        }
        return r;
      };
    }
    return window.top.__pmBrowseCount;
  })()`);

  await evaluate(`(() => {
    const input = window.top.document.getElementById('browse-path');
    if (!input) return { ok: false, why: '没有路径输入框' };
    input.value = ${JSON.stringify(dir)};
    input.dispatchEvent(new KeyboardEvent('keydown', {
      key: 'Enter', bubbles: true, cancelable: true,
    }));
    return { ok: true };
  })()`);

  if (!waitUntil) return true;
  return waitUntil(async () => {
    const state = await evaluate(`(() => ({
      count: window.top.__pmBrowseCount || 0,
      current: (window.top.document.getElementById('browse-path') || {}).value || '',
    }))()`);
    return state.count > base &&
      String(state.current).toLowerCase() === dir.toLowerCase();
  }, 15000, '目录浏览面板加载到 ' + dir);
}

/* 点「保存到这个文件夹」。 */
export function confirmPick(evaluate) {
  return evaluate(`(() => {
    const pick = window.top.document.getElementById('browse-pick');
    if (!pick) return { ok: false, why: '没有选择按钮' };
    pick.click();
    return { ok: true };
  })()`);
}

/* 点「取消」。 */
export function cancelPick(evaluate) {
  return evaluate(`(() => {
    const btn = window.top.document.getElementById('browse-cancel');
    if (!btn) return { ok: false, why: '没有取消按钮' };
    btn.click();
    return { ok: true };
  })()`);
}

/* 完整的「导航到 dir → 选中」流程。 */
export async function pickFolderInPanel(evaluate, dir, waitUntil, sleep) {
  /* 先等面板把「初始目录」读回来（面板打开时会 browseTo(当前导出目录)）。
     这一步等完，后面的导航就不会跟初始那次请求抢。 */
  await waitUntil(async () => {
    const state = await evaluate(panelState);
    return !!state.current;
  }, 15000, '目录浏览面板完成初始加载');

  const navigated = await navigateTo(evaluate, dir, waitUntil);
  if (navigated !== true) return false;
  await sleep(200);
  await confirmPick(evaluate);
  return true;
}
