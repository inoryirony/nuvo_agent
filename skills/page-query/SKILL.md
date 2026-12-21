# page-query — 用脚本查页面，被拦了才换路径

## 1. 先决定走哪条路

1. `browser_open` 打开目标页。
2. 看返回：`elements` / `tables` 为空、`title` 含「访问受限 / 验证 / 安全」、正文出现「已触发网站安全策略」→ **不要停，直接按第 3 节降级**。
3. 正常情况下你有 `tables` 或 `elements` 就别写脚本，直接 `browser_extract mode=tables`。
4. 页面需要**点、填、翻页、等异步渲染**才有数据 → `browser_script`。

## 2. browser_script 铁律

- `js` 传**函数源码**，如 `async (args) => { ... return {...} }`；`args` 是对象，原样作为**第一个实参**传进函数（守护进程走 `page.evaluate(js, args)`）。
- 返回值必须是**可 JSON 化的对象**。不要返回 DOM 节点。
- **默认：一次调用 = 一页**。函数里可以点、填、轮询，但只要触发整页跳转，函数会被中止并返回：
  `{"__page_navigated__": true, "url": "...", "title": "..."}` —— 这是**约定行为**，不是错误。
- **进阶：页面内用 `fetch` 自己翻页（首选，实测可用）**。同源 `fetch + DOMParser` 不会触发导航，可以在**一次调用**里翻完所有页：
  ```js
  async (args) => {
    const out = []; let url = args.start;
    for (let i = 0; i < args.limit && url; i++) {
      const r = await fetch(url, { credentials: 'include' });
      const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
      [...doc.querySelectorAll('table tbody tr')].forEach(tr => out.push([...tr.children].map(td => td.innerText.trim())));
      const nx = doc.querySelector('a.next');
      url = nx ? new URL(nx.getAttribute('href'), url).href : null;
    }
    return { rows: out.length, data: out };
  }
  ```
  实测：同源 10 页 5.1s、60 页上限 4.1s 只取到存在的页面就停；cookie 与会话自动带上。
  **前提**：分页是 `<a href>` 或 URL 参数，且接口不做额外签名。做了签名（瑞数 / `checkCode` 之类）就只能退回 `browser_open` 逐页打开。
- 页面内**绝对禁止固定 sleep**：一律 `while (Date.now() - t0 < 8000) { await wait(120); if (ready()) break; }`。
- 结果超过 28000 字符一定带 `save_to_file`，工具会写进 `D:\work\erp-pilot\browser\downloads\` 并把路径回给你。
- 表单里的**隐藏域与可见框是两个东西**：`#apanageName` 是给用户看的，真正提交的是隐藏的 `#apanage`。两个都要写。
- 冷启动保护：`browser_open` 之后**第一次 eval 要等页面加载完**（先跑一句 `async () => ({u: location.href, n: document.querySelectorAll('tr').length})` 确认），否则会撞上 `Execution context was destroyed`。

### 单页取数骨架

```js
async (args) => {
  const wait = (ms) => new Promise(r => setTimeout(r, ms));
  const t0 = Date.now();
  while (Date.now() - t0 < 10000 && document.querySelectorAll('table tbody tr').length < 2) await wait(120);
  const rows = [...document.querySelectorAll('table tbody tr')].map(tr =>
    [...tr.children].map(td => td.innerText.trim()));
  const pager = document.querySelector('.pagination, .layui-laypage-em, #pager')?.innerText || '';
  return { rows, rowCount: rows.length, pager, url: location.href };
}
```

### 多页取数：两条路线，按需选

1. **同源 fetch 自翻页（首选）**：见上面进阶骨架，一次调用收全量，最快最稳。
2. **agent 侧逐页打开**：函数返回 `{ rows, nextHref }` → `browser_open(nextHref)` → 再 `browser_script`，直到 `nextHref` 为空。每页独立，可断点续跑，适合需要真实渲染的页面。

### 页面内点击翻页（只在翻页是纯 JS 渲染、URL 不变时用）

翻页是 `<a href>` 真跳转时，函数会被中止，**不要指望它在一次调用里点完**；只有无 URL 变化的局部刷新，才用下面写法循环：

```js
async (args) => {
  const wait = (ms) => new Promise(r => setTimeout(r, ms));
  const out = [];
  for (let p = 1; p <= (args.maxPages || 5); p++) {
    const before = document.querySelector('table tbody')?.innerText || '';
    out.push(...[...document.querySelectorAll('table tbody tr')].map(tr =>
      [...tr.children].map(td => td.innerText.trim())));
    const btn = document.querySelector('.layui-laypage-next:not(.layui-disabled)');
    if (!btn) break;
    btn.click();
    const t0 = Date.now(); let changed = false;
    while (Date.now() - t0 < 8000) {
      await wait(150);
      if ((document.querySelector('table tbody')?.innerText || '') !== before) { changed = true; break; }
    }
    if (!changed) break;
  }
  return { pages: out.length, rows: out };
}
```

## 3. 被拦截时的降级阶梯

`browser_script` 报错里出现 `412 / 403 / 访问受限 / access denied` 时，按顺序试：

1. **换脚本入口**：不要 reload 打同一个 URL。改成在页面里 `fetch` 同源接口（通常带签名参数，页面自己有算签函数）：
   ```js
   async () => { const r = await fetch('/api/list?page=1', { headers: { 'x-requested-with': 'XMLHttpRequest' } }); return { status: r.status, body: (await r.text()).slice(0, 4000) }; }
   ```
2. **偷页面的算签函数**：`Object.keys(window).filter(k => typeof window[k] === 'function')` 找可疑函数，直接在页面里调它构造请求，而不是自己拼 URL。
3. **看真实 XHR**：`browser_network action=list` 拿到页面自己打过的接口与响应体，照着复现。
4. **换 profile**：`browser_open { url, profile: "另一个名字" }` 换一套 cookie 重走一次。
5. **以上都不行 → 加载 `blocked-query-fallback` skill，用 computer use 从交互桌面取数**（含 UIA GridPattern 取表和 windows-mcp 截图兜底两条通道）。

判定拦截 **只认工具返回的错误分类**，不要靠猜；命中拦截时工具已经会在错误前面打印「【判定：已被风控拦截】」。

## 4. 转 computer use

1. `tool_search("computer")` 激活 `computer_*` 工具（它们是 deferred 的，不激活直接调会失败）。
2. 之后**严格执行 `computer-use-fallback` skill**：先 `computer_session` → `computer_window` → `computer_view`，用 UIA 树里的元素点击，不许看截图抄表。
3. 取回的数据用 `Ctrl+A` / `Ctrl+C` + `desktop_clipboard_read` 落到文本，再写进同一个结果文件。

## 5. 收尾

- 每页产物立即 `save_to_file`，最后合并成一份 JSON/CSV 交回。
- 回报里必须写清：走了哪条路（script / fallback）、翻了几页、总行数、哪一页用了兜底。
- 中途被拦就**立刻切换**，不要在同一路径上重试第三次。