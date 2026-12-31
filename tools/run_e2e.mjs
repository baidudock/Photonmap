/* 端到端测试 runner：起服务 + 逐个跑 tools/e2e_*.mjs，汇总退出码。
 *
 * 为什么每个脚本要开一个全新的 headless Chrome：
 *   这些脚本共享 origin（同一个服务地址），浏览器 localStorage 也就共享。
 *   实测把 9 个脚本连着在同一个 Chrome 里跑，e2e_sidebar_groups 会因为
 *   前面的脚本把「文件夹折叠块」展开写进 localStorage 而失败（断言默认收起）。
 *   每个脚本一个临时 profile，隔离最彻底，脚本本身不用改。
 *
 * 用法：
 *   node tools/run_e2e.mjs [--chrome <路径>]
 *   --chrome 省略时按 CHROME_PATH 环境变量、常见安装位置依次探测。
 * CI 里 ubuntu-latest 预装 google-chrome，直接探测得到。
 */
import { spawn, execFileSync } from 'node:child_process';
import { mkdtempSync, readdirSync, readFileSync, rmSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
const TOOLS = join(ROOT, 'tools');

function arg(name, fallback) {
  const i = process.argv.indexOf(name);
  return i >= 0 && process.argv[i + 1] ? process.argv[i + 1] : fallback;
}

function findPython() {
  const given = arg('--python', process.env.PYTHON || '');
  if (given) return given;
  // Windows 本地开发用项目虚拟环境；CI/其它平台用系统 python（setup-python 已装好）
  const venv = join(ROOT, '.venv', 'Scripts', 'python.exe');
  if (process.platform === 'win32' && existsSync(venv)) return venv;
  for (const name of ['python3', 'python']) {
    try {
      execFileSync(name, ['--version'], { stdio: 'ignore' });
      return name;
    } catch { /* 试下一个 */ }
  }
  return 'python';
}

const PY = findPython();

function findChrome() {
  const given = arg('--chrome', process.env.CHROME_PATH || '');
  const candidates = given ? [given] : [
    '/usr/bin/google-chrome',
    '/usr/bin/google-chrome-stable',
    '/usr/bin/chromium',
    '/usr/bin/chromium-browser',
    'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
    'C:\\Program Files\\Microsoft\\Edge\\Application\\msedge.exe',
  ];
  for (const c of candidates) {
    if (c && existsSync(c)) return c;
  }
  // 最后试 PATH
  try {
    const which = process.platform === 'win32' ? 'where' : 'which';
    const name = process.platform === 'win32' ? 'chrome.exe' : 'google-chrome';
    return execFileSync(which, [name], { encoding: 'utf8' }).split(/\r?\n/)[0].trim();
  } catch {
    return '';
  }
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function waitFor(url, timeoutMs, label) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(url);
      if (res.ok) return;
    } catch {
      /* 还没起来，继续等 */
    }
    await sleep(200);
  }
  throw new Error(label + ' 在 ' + timeoutMs + 'ms 内没就绪：' + url);
}

/* Chrome 用 `--remote-debugging-port=0` 让系统挑端口，实际值写在 profile 下的
   `DevToolsActivePort`（第一行端口、第二行 ws 路径）。等它出现再连。 */
async function readDevToolsPort(file, timeoutMs, child) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (child && child.exitCode !== null) {
      throw new Error('Chrome 启动即退出（exit=' + child.exitCode + '）');
    }
    try {
      const first = readFileSync(file, 'utf8').split('\n')[0].trim();
      if (/^\d+$/.test(first)) return Number(first);
    } catch {
      /* 还没写出来，继续等 */
    }
    await sleep(100);
  }
  throw new Error('Chrome 在 ' + timeoutMs + 'ms 内没写出 DevToolsActivePort：' + file);
}

function stop(child) {
  if (!child || child.exitCode !== null) return;
  if (process.platform === 'win32') {
    /* 只结束父进程会把渲染/GPU 子进程留下（实测残留几十个），
       后面几轮内存吃紧，Chrome 起不来就报 exit=13。按进程树结束。 */
    try {
      execFileSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], { stdio: 'ignore' });
      return;
    } catch {
      /* 进程可能已经没了，落到下面的通用路径 */
    }
  }
  try {
    child.kill('SIGTERM');
  } catch {
    /* 已经退出了 */
  }
}

const chrome = findChrome();
if (!chrome) {
  console.error('找不到 Chrome/Chromium，请用 --chrome 或 CHROME_PATH 指定');
  process.exit(2);
}

const port = Number(arg('--port', '8799'));
const workdirs = [];
let server;
try {
  // 1) 起服务。**基础地址以服务自报的 URL 为准**：端口被占用时
  //    serve_fixed.py 会改用一个空闲端口（见该文件头部的教训）。
  const serverUrl = { value: '' };
  let serverBuf = '';
  const readServerLine = (chunk) => {
    serverBuf += chunk;
    const m = /URL=(\S+)/.exec(serverBuf);
    if (m) serverUrl.value = m[1];
  };
  /* 测试服务写设置（launcher.json 等）时也必须用隔离的 LOCALAPPDATA，
     绝不能碰开发机用户真实的 %LOCALAPPDATA%\\photonmap\\launcher.json
     （否则 e2e 保存一次密钥/目录就会把真实配置改掉）。 */
  const serverLocalAppData = mkdtempSync(join(tmpdir(), 'pm_e2e_lapp_'));
  workdirs.push(serverLocalAppData);
  server = spawn(PY, [join(TOOLS, 'serve_fixed.py'), String(port)], {
    cwd: ROOT,
    stdio: ['ignore', 'pipe', 'pipe'],
    env: {
      ...process.env,
      LOCALAPPDATA: serverLocalAppData,
      XDG_CACHE_HOME: serverLocalAppData,
    },
  });
  server.stdout.on('data', (d) => {
    process.stdout.write('[serve] ' + d);
    readServerLine(String(d));
  });
  server.stderr.on('data', (d) => process.stderr.write('[serve] ' + d));
  // 首次启动要扫一遍测试照片并生成缩略图：实测在 12–16 秒之间浮动
  // （磁盘缓存冷的时候更慢）。20 秒会偶发超时，放宽到 45 秒。
  const readyDeadline = Date.now() + 45000;
  while (!serverUrl.value && Date.now() < readyDeadline) {
    if (server.exitCode !== null) {
      throw new Error('测试服务进程退出了（exit=' + server.exitCode + '），见上面的 [serve] 输出');
    }
    await sleep(200);
  }
  if (!serverUrl.value) throw new Error('测试服务 45 秒内没报出 URL');
  const base = serverUrl.value;
  console.log('[runner] 测试服务：' + base);
  await waitFor(base, 45000, '测试服务');

  /* 连上了还不算数：端口上可能蹲着上一轮跑批留下的孤儿进程，
     它提供的是当时的静态资源副本 —— 那套 e2e 测的就是旧代码，
     跑出来的红绿与工作区无关（2026-12-08 就这么被骗了大半天）。
     所以开跑前先逐字节比对服务提供的 JS/CSS 与工作区模板。 */
  const servedStale = [];
  for (const name of ['shell.js', 'photo_map.js', 'geo_import.js', 'photo_map.css']) {
    const local = readFileSync(join(ROOT, 'photonmap', 'templates', name));
    let served = null;
    try {
      const res = await fetch(base + 'files/' + name, { cache: 'no-store' });
      served = Buffer.from(await res.arrayBuffer());
    } catch {
      served = null;
    }
    if (!served || !served.equals(local)) {
      servedStale.push(name + '（服务 ' + (served ? served.length : '取不到') + ' 字节 / 工作区 ' + local.length + ' 字节）');
    }
  }
  if (servedStale.length) {
    throw new Error(
      '测试服务提供的静态资源与工作区不一致，拒绝在旧代码上跑 e2e：\n  '
      + servedStale.join('\n  ')
      + '\n 多半是端口上还有上一轮留下的 PhotonMap 进程，结束它再跑。'
    );
  }

  // 2) 找脚本
  /* e2e_*.mjs 里的辅助模块（被别的脚本 import 的）要排除，
     否则它会被当成测试脚本跑一遍 —— 它没有 BASE 参数，会直接退出码 2。
     约定：辅助模块文件名以 _helper.mjs 结尾。 */
  const only = arg('--only', '');
  const scripts = readdirSync(TOOLS)
    .filter((f) => /^e2e_.*\.mjs$/.test(f))
    .filter((f) => !/_helper\.mjs$/.test(f))
    .filter((f) => !only || f.includes(only))
    .sort();
  if (!scripts.length) throw new Error('没有找到 e2e_*.mjs' + (only ? '（--only ' + only + ' 没匹配上）' : ''));

  const failed = [];
  let index = 0;
  for (const script of scripts) {
    const profile = mkdtempSync(join(tmpdir(), 'pm_e2e_'));
    workdirs.push(profile);
    console.log('\n=== ' + script + ' ===');

    let browser;
    let cdp = '';
    async function launchBrowser() {
      /* 调试端口让 Chrome 自己分配（`=0`），再从 profile 里的
         `DevToolsActivePort` 读出来。以前是按 `--cdp-base` 逐个递增的固定端口：
         上一轮没死透的浏览器还占着 9340，新浏览器绑不上，而 `waitFor` 会连上
         那个**旧实例** —— 脚本在一个身份不明的浏览器里跑，中途 ws 断开就报
         exit=13（「unsettled top-level await」），看着像是用例自己挂了。
         2026-12-08 全量跑批 6 个脚本同时这么挂，就是这么来的。 */
      const pdir = mkdtempSync(join(tmpdir(), 'pm_e2e_'));
      workdirs.push(pdir);
      const chromeArgs = [
        '--headless=new',
        '--disable-gpu',
        '--no-first-run',
        '--no-default-browser-check',
        '--remote-debugging-port=0',
        '--user-data-dir=' + pdir,
        'about:blank',
      ];
      // CI/容器里以受限用户跑 Chrome 时常要关沙箱；Windows 本地不需要
      if (process.platform !== 'win32') chromeArgs.unshift('--no-sandbox');
      browser = spawn(chrome, chromeArgs, { stdio: 'ignore' });
      const cdpPort = await readDevToolsPort(join(pdir, 'DevToolsActivePort'), 30000, browser);
      // 注意 CDP 地址不带尾斜杠：脚本内部是 `CDP + '/json/version'`，
      // 带尾斜杠会拼成 `//json/version`，fetch 拿到空响应 → JSON.parse 报错。
      cdp = `http://127.0.0.1:${cdpPort}`;
      await waitFor(cdp + '/json/version', 30000, 'Chrome CDP');
    }
    try {
      index += 1;
      await launchBrowser();

      /* 偶发 Chrome 渲染器挂起会让脚本里某个 CDP evaluate 永远不返回
         （脚本只设了 process.exitCode、ws 还开着时进程也不会退出）。
         给个 150 秒兜底杀掉脚本进程，并**仅对超时**重试一次：
         断言失败不重试（不掩盖真 bug），超时必须换掉整台浏览器——若上一次
         卡在模态弹窗/渲染器死锁，同一浏览器的新标签页照样跑不动。 */
      let code = 1;
      for (let attempt = 1; attempt <= 2; attempt++) {
        let timedOut = false;
        code = await new Promise((resolve) => {
          const p = spawn(process.execPath, [join(TOOLS, script), base, cdp], {
            cwd: ROOT,
            stdio: 'inherit',
          });
          const timer = setTimeout(() => {
            timedOut = true;
            console.error('  runner: ' + script + ' 超过 150 秒未结束，终止该脚本进程');
            try { p.kill('SIGKILL'); } catch { /* 已退出 */ }
          }, 150000);
          const finish = (c) => { clearTimeout(timer); resolve(c); };
          p.on('exit', (c) => finish(c ?? 1));
          p.on('error', () => finish(1));
        });
        if (!timedOut || attempt === 2) break;
        console.error('  runner: ' + script + ' 因超时重试一次（重启全新 Chrome）');
        stop(browser);
        await sleep(300);
        await launchBrowser();
      }
      if (code !== 0) failed.push({ script, code });
    } catch (err) {
      console.error('  runner 错误：' + err.message);
      failed.push({ script, code: -1 });
    } finally {
      stop(browser);
      // 给 Chrome 一点时间释放 profile，免得 rm 撞上
      await sleep(300);
      try { rmSync(profile, { recursive: true, force: true }); } catch { /* 忽略 */ }
    }
  }

  console.log('\n========== 端到端汇总 ==========');
  console.log('共 ' + scripts.length + ' 个脚本，失败 ' + failed.length + ' 个');
  failed.forEach((f) => console.log('  FAIL ' + f.script + '（exit=' + f.code + '）'));
  process.exitCode = failed.length ? 1 : 0;
} catch (err) {
  console.error('runner 启动失败：' + err.message);
  process.exitCode = 2;
} finally {
  stop(server);
  workdirs.forEach((d) => {
    try { rmSync(d, { recursive: true, force: true }); } catch { /* 忽略 */ }
  });
}
