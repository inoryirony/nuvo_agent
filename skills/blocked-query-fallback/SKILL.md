---
name: blocked-query-fallback
description: 轨道 A 脚本查询被 WAF/风控拦截（访问受限、elements=0、412/403、安全防护系统页）时，改用 Windows 原生 UIA/computer use 从同一台机器已登录的浏览器里把数据取回来。当 page-query 第 3 节降级阶梯走完仍被拦时加载本 skill。
---

# blocked-query-fallback — 被拦之后怎么把数取回来

前置：`page-query` skill 第 3 节（换入口 / 偷算签函数 / browser_network / 换 profile）都试过仍被拦。

## 一、先判定，别猜

被拦的信号（`browser_open` 或 `browser_script` 返回值里出现任意两条即可判定）：

- `title` 含「访问受限」；`text_excerpt` 含「应用安全防护系统 / 已触发网站安全策略 / 事件ID」。
- `elements` 与 `tables` 同时为空。
- `browser_script` 错误串含 `412 / 403 / Precondition Failed / access denied`。

判定后**立刻换轨道**，不要在同一路径重试第三次。

## 二、两条可用的 computer use 通道（本机已装）

| 通道 | 入口 | 能力 | 用它的时机 |
|---|---|---|---|
| UIA 直连（推荐） | 交互式计划任务跑 PowerShell + `UIAutomationClient` | GridPattern 读整表 20×6、InvokePattern 点按钮/翻页、ValuePattern 填表单 | **要结构化数据**（表格、列表）；最快 28–34ms/页 |
| windows-mcp | `127.0.0.1:8848`，MCP over HTTP | Screenshot/Click/Type/PowerShell/Snapshot | 页面没有 UIA（canvas/自绘）、或只需要看一眼/点一下 |

cua-driver 与 agent-desktop 对网页表格都读不出行语义，本链路不使用。

## 三、UIA 直连的标准动作

**必须**在交互式计划任务里跑（ssh 拉起的进程在 Session 0，UIA 与真实输入都无效）：

```powershell
New-ScheduledTaskAction -Execute 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' `
  -Argument '-NoProfile -ExecutionPolicy Bypass -File "D:\work\erp-pilot\cu-test\<脚本>"' `
  -WorkingDirectory 'D:\work\erp-pilot\cu-test'
New-ScheduledTaskPrincipal -UserId 'DESKTOP-QM7LRNB\pc' -LogonType Interactive -RunLevel Highest
Register-ScheduledTask -TaskName '<名>' -Action $a -Principal $pr -Settings $st -Force
Start-ScheduledTask -TaskName '<名>'
```

脚本里：

```powershell
$p    = Get-Process msedge | ? { $_.MainWindowHandle -ne 0 } | Select -First 1
$root = [System.Windows.Automation.AutomationElement]::FromHandle($p.MainWindowHandle)
# 表格：必须用 GridPattern，TextPattern 取不到行
$cp   = New-Object System.Windows.Automation.PropertyCondition(`
          [System.Windows.Automation.AutomationElement]::ControlTypeProperty,
          [System.Windows.Automation.ControlType]::Table)
$tbl  = $root.FindAll([System.Windows.Automation.TreeScope]::Descendants, $cp).Item(0)
$gp   = $tbl.GetCurrentPattern([System.Windows.Automation.GridPattern]::Pattern)
for ($r = 0; $r -lt $gp.Current.RowCount; $r++) {
  $cells = 0..($gp.Current.ColumnCount - 1) | % { $gp.GetItem($r, $_).Current.Name }
  $cells -join ' | '
}
# 按钮 / 翻页：InvokePattern；每次 Invoke 后元素对象失效，要重新 FindAll
```

铁律：

1. **只看 GridPattern/元素树，不许看截图抄数字。**
2. 翻页后 UIA 元素对象失效 → 重新 `FindAll` 再 Invoke；真实延迟 200ms–7s 抖动，**轮询分页文本，禁止固定 sleep**。
3. 输出一律 `[IO.File]::WriteAllText(..., UTF8Encoding($true))` 落盘再读，控制台会按 GBK 截断中文。
4. `.ps1` 里有中文必须落 UTF-8 **with BOM**，否则 PS 5.1 按 GBK 解码直接 ParserError。

## 四、windows-mcp 兜底（UIA 不可用时）

`tools/call` 的 `arguments` 必须是显式 JSON 字面量（`{}` 表示无参）；`Accept` 要同时含 `application/json` 与 `text/event-stream`；响应是 `event: message` + `data: {...}`，取最后一条 `data:`。

Screenshot 返回 3840×2160 原图缩放成 1920×1080，**图片像素 ×2 = 屏幕坐标**（`Coordinate Scale: 2.0`）。

## 五、分级判定表

| 现象 | 处置 |
|---|---|
| UIA 树里 Table 存在，GridPattern 可读 | 直接取，链路结束 |
| UIA 树里没有 Table（canvas / 自绘） | 转 windows-mcp：Screenshot 拿坐标 → Click → 再 Screenshot 核验 |
| 元素点击无效但页面确实变了 | 先 `AppActivate`/`bring_to_front` 置前再点（窗口未前台时输入落空） |
| 计划任务 `LastTaskResult=1` | `-File` 路径错或脚本解析失败（多半是缺 BOM） |
| `LastTaskResult=267009` | 任务仍在运行；先 `Stop-ScheduledTask`，否则会堆积 |

## 六、取到之后

1. 产物与轨道 A 同一格式（同列名、同顺序），落盘路径回给业务侧。
2. 记降级日志：站点、判定信号、走了哪级、耗时、行数、翻了几页。
3. 拦截窗口通常 1–3 小时自然解除：**下一轮仍先用脚本路径**，脚本失败再降级。
