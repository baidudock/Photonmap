/* 一键重拍《使用说明书》的界面截图。
 *
 *   node tools/run_manual_shots.mjs [--port 8877] [--quality 72]
 *
 * 一条命令完成：起测试服务 → 起无头 Chrome → **逐字节确认服务是当前代码**
 * → 跑 shoot_manual.mjs 拍 8 张 → 压缩成 WebP → 校验说明书里的引用 →
 * 停掉服务与浏览器、删掉临时 profile。不留孤儿进程。
 *
 * 为什么不让人手动起服务 + Chrome（2026-12-09 踩过的两个坑）：
 *   1. serve_fixed.py 启动时才把当前模板复制进工作目录，端口上残留的
 *      旧进程提供的是**旧前端** —— 拍出来的图与代码不符，肉眼看不出来。
 *   2. 手动步骤多（起服务、挑端口、开 Chrome、验模板、拍图、压缩、停进程），
 *      跨会话极易漏一步，或者留下占着 8877/9402 的孤儿进程。
 *
 * 端口：服务默认 8877（被占用时 serve_fixed.py 自动改空闲端口，
 * 以它自报的 URL 为准）；Chrome 用 --remote-debugging-port=0 让系统分配，
 * 再从 profile 的 DevToolsActivePort 读回来 —— 绝不连到身份不明的旧实例。
 *
 * **必须给 serve_fixed.py 传 --online**：端到端测试默认把底图换成 1x1
 * 透明图（CI runner 连不上高德瓦片 CDN），但说明书截图要有真实地图。
 * 少了这个开关，拍出来的 8 张图全是白板，而且文件会从约 300 KB 缩到
 * 十几 KB —— 肉眼不逐张看根本发现不了。
 */
import { spawn, execFileSync } from 'node:child_process';
import {
  mkdirSync, mkdtempSync, readFileSync, readdirSync, rmSync, existsSync,
} from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = dirname(dirname(fileURLToPath(import.meta.url)));
const TOOLS = join(ROOT, 'tools');
const IMAGE_DIR = join(ROOT, 'docs', 'images', 'manual');
const RAW_DIR = join(IMAGE_DIR, '_raw');
const MANUAL = join(ROOT, 'docs', '使用说明书.md');

const EXPECTED_WEBP = [
  '01-overview.webp', '02-settings.webp', '03-trash.webp', '04-locate.webp',
  '05-activity.webp', '06-stats.webp', '07-timeline.webp', '08-moving.webp',
];
/* 服务提供的静态资源必须与工作区逐字节一致，否则说明端口上是旧进程 */
const STATIC_FILES = ['shell.js', 'photo_map.js', 'geo_import.js', 'photo_map.css'];

function arg(name, fallback) {
  const i = process.argv.indexOf(name);
  return i >= 0 && process.argv[i + 1] ? process.argv[i + 1] : fallback;
}

function findPython() {
  const given = arg('--python', process.env.PYTHON || '');
  if (given) return given;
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
    } catch { /* 还没起来 */ }
    await sleep(200);
  }
  throw new Error(label + ' 在 ' + timeoutMs + 'ms 内没就绪：' + url);
}

async function readDevToolsPort(file, timeoutMs, child) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (child && child.exitCode !== null) {
      throw new Error('Chrome 启动即退出（exit=' + child.exitCode + '）');
    }
    try {
      const first = readFileSync(file, 'utf8').split('\n')[0].trim();
      if (/^\d+$/.test(first)) return Number(first);
    } catch { /* 还没写出来 */ }
    await sleep(100);
  }
  throw new Error('Chrome 在 ' + timeoutMs + 'ms 内没写出 DevToolsActivePort');
}

function stop(child) {
  if (!child || child.exitCode !== null) return;
  if (process.platform === 'win32') {
    /* 只结束父进程会留下渲染/GPU 子进程，按进程树结束 */
    try {
      execFileSync('taskkill', ['/PID', String(child.pid), '/T', '/F'], { stdio: 'ignore' });
      return;
    } catch { /* 落到通用路径 */ }
  }
  try { child.kill('SIGTERM'); } catch { /* 已退出 */ }
}

function run(command, args, label) {
  return new Promise((resolve, reject) => {
    const p = spawn(command, args, { cwd: ROOT, stdio: 'inherit' });
    p.on('exit', (code) => {
      if (code === 0) resolve();
      else reject(new Error(label + ' 失败（exit=' + code + '）'));
    });
    p.on('error', (err) => reject(new Error(label + ' 启动失败：' + err.message)));
  });
}

async function startServer(py, port) {
  const state = { url: '' };
  let buf = '';
  const child = spawn(py, [
    join(TOOLS, 'serve_fixed.py'), String(port), '--online',
  ], {
    cwd: ROOT, stdio: ['ignore', 'pipe', 'pipe'],
  });
  child.stdout.on('data', (d) => {
    process.stdout.write('[serve] ' + d);
    buf += String(d);
    const m = /URL=(\S+)/.exec(buf);
    if (m) state.url = m[1];
  });
  child.stderr.on('data', (d) => process.stderr.write('[serve] ' + d));
  const deadline = Date.now() + 45000;
  while (!state.url && Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error('测试服务进程退出了（exit=' + child.exitCode + '）');
    }
    await sleep(200);
  }
  if (!state.url) throw new Error('测试服务 45 秒内没报出 URL');
  await waitFor(state.url, 45000, '测试服务');
  return { child, base: state.url };
}

async function verifyFreshCode(base) {
  const stale = [];
  for (const name of STATIC_FILES) {
    const local = readFileSync(join(ROOT, 'photonmap', 'templates', name));
    let served = null;
    try {
      const res = await fetch(base + 'files/' + name, { cache: 'no-store' });
      served = Buffer.from(await res.arrayBuffer());
    } catch { served = null; }
    if (!served || !served.equals(local)) {
      stale.push(name + '（服务 ' + (served ? served.length : '取不到')
        + ' 字节 / 工作区 ' + local.length + ' 字节）');
    }
  }
  /* shell.html 只作首页渲染，/files/shell.html 返回的是 404 错误页，
     逐字节比它会误报。改为检查首页含当前模板才有的活动状态条。 */
  const html = await (await fetch(base, { cache: 'no-store' })).text();
  if (!html.includes('id="activity"')) {
    stale.push('首页缺少 id="activity"（服务提供的是旧 shell.html）');
  }
  if (stale.length) {
    throw new Error(
      '测试服务不是当前代码，拒绝在旧前端上拍图：\n  ' + stale.join('\n  ')
      + '\n 多半是端口上还有上一轮留下的 PhotonMap 进程。'
    );
  }
  console.log('  ✓ 服务提供的前端与工作区一致');
}

async function startChrome(chrome, profile) {
  const args = [
    '--headless=new', '--disable-gpu', '--no-first-run',
    '--no-default-browser-check', '--remote-debugging-port=0',
    '--user-data-dir=' + profile, 'about:blank',
  ];
  if (process.platform !== 'win32') args.unshift('--no-sandbox');
  const browser = spawn(chrome, args, { stdio: 'ignore' });
  const port = await readDevToolsPort(join(profile, 'DevToolsActivePort'), 30000, browser);
  const cdp = 'http://127.0.0.1:' + port;
  await waitFor(cdp + '/json/version', 30000, 'Chrome CDP');
  return { child: browser, cdp };
}

function verifyArtifacts() {
  const missing = EXPECTED_WEBP.filter((f) => !existsSync(join(IMAGE_DIR, f)));
  if (missing.length) throw new Error('缺少截图：' + missing.join(', '));
  /* 说明书里每一处 images/manual/ 引用都要有对应文件 */
  const text = readFileSync(MANUAL, 'utf8');
  const refs = [...text.matchAll(/!\[[^\]]*\]\(([^)]+)\)/g)].map((m) => m[1]);
  const broken = refs.filter((p) => !existsSync(join(ROOT, 'docs', p)));
  if (broken.length) throw new Error('说明书引用了不存在的图片：' + broken.join(', '));
  console.log('  ✓ ' + EXPECTED_WEBP.length + ' 张 WebP 齐全，'
    + refs.length + ' 处说明书引用全部有效');
}

async function main() {
  const py = findPython();
  const chrome = findChrome();
  if (!chrome) throw new Error('找不到 Chrome/Chromium，请用 --chrome 或 CHROME_PATH 指定');
  const port = arg('--port', '8877');
  const quality = arg('--quality', '72');

  mkdirSync(RAW_DIR, { recursive: true });
  /* 清掉上次残留的 PNG，免得压缩脚本把过期图一起压进来 */
  for (const f of readdirSync(RAW_DIR)) {
    if (f.endsWith('.png')) rmSync(join(RAW_DIR, f));
  }

  const profile = mkdtempSync(join(tmpdir(), 'pm_shots_'));
  let server = null;
  let browser = null;
  try {
    console.log('1/5 起测试服务（' + py + '）');
    const s = await startServer(py, port);
    server = s.child;
    console.log('  ✓ ' + s.base);

    console.log('2/5 确认服务是当前代码');
    await verifyFreshCode(s.base);

    console.log('3/5 起无头 Chrome 并拍 8 张');
    const b = await startChrome(chrome, profile);
    browser = b.child;
    await run(process.execPath, [
      join(TOOLS, 'shoot_manual.mjs'), s.base, b.cdp, RAW_DIR,
    ], '拍图');

    console.log('4/5 压缩成 WebP（quality=' + quality + '）');
    await run(py, [join(TOOLS, 'compress_manual_images.py'), '--quality', quality], '压缩');

    console.log('5/5 校验产物');
    verifyArtifacts();
    console.log('\n完成：' + IMAGE_DIR);
  } finally {
    stop(browser);
    await sleep(300);
    stop(server);
    try { rmSync(profile, { recursive: true, force: true }); } catch { /* 忽略 */ }
  }
}

main().catch((err) => {
  console.error('\n截图失败：' + err.message);
  process.exitCode = 1;
});
