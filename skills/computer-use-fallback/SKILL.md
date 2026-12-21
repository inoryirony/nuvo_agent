---
name: computer-use-fallback
description: 轨道 A（Patchright 脚本化查询）被 WAF/风控拦截时，用 Windows 原生 computer use 接手：UIA 结构化取数为主，截图坐标点击只做最后手段。当页面出现"访问受限"、elements=0/tables=0、HTTP 412/403/405、瑞数或证书控件弹窗时加载本 skill。
---

# computer-use-fallback — 被拦住之后怎么把数取回来

前置：`page-query` skill 已经走过第 1 级（换脚本入口、换 tab/profile、走 browser_network 拿真实 XHR）仍然失败。

## 一、激活工具

`computer_*` 是 **deferred** 工具，必须先加载：

```
tool_search("computer")
```

可用族：`computer_session / computer_open / computer_window / computer_view / computer_wait / computer_click / computer_hover / computer_drag / computer_type / computer_press / computer_scroll / computer_select / computer_browser / computer_clipboard / computer_files / computer_display / computer_record / computer_timeline / computer_delete`。

## 二、铁律：UIA 取数，绝不用眼睛抄表

| 场景 | 做法 |
|---|---|
| Chromium / Edge 页面里的表格 | `computer_view` 拿元素树 → 定位表格区域 → `Ctrl+A` + `Ctrl+C` → `desktop_clipboard_read(save_to_file="table.tsv")` |
| 原生 Win32 列表控件 | `computer_view` 的元素树（UIA GridPattern 语义）逐行读，不要逐格截图 |
| canvas / 自绘表格 / 截图里才有数据 | 才允许 `computer_view` 截图 + `computer_click` 坐标点击；越界就 `computer_scroll` 后再点 |
| 需要勾选/下拉 | `computer_select`（优先）> `computer_click` 展开再点（次选）> 键盘 `computer_press` |

**看截图手抄数字会错行错列，一律禁止。** 宁可多两次 clipboard 往返。

## 三、标准动作序列

```
1. computer_session        → 确认当前会话/显示器
2. computer_window         → 选中目标窗口并置前（不置前输入会落空）
3. computer_view           → 读当前界面，拿到元素与坐标
4. 填条件：
     computer_click        → 聚焦输入框
     computer_type         → 输入（不要用 press 逐字打）
     computer_press        → Enter / Tab 触发
5. computer_wait           → 等结果刷新（等元素变化，不等固定时长）
6. 取数：
     computer_press        → "Ctrl+A"
     computer_press        → "Ctrl+C"
     desktop_clipboard_read(save_to_file="<业务名>.tsv")
7. 翻页：computer_click 下一页 → computer_wait → 重复第 6 步，直到最后一页或达到 maxPages
8. 合并：所有页落到同一批文件中，最后统一解析
```

## 四、常见失败与处置

| 报错 / 现象 | 处置 |
|---|---|
| 输入没生效、值没变化 | 窗口不在前台 → `computer_window` 重新置前，再 `computer_click` 聚焦 |
| 点击落空 | 坐标来自旧的 `computer_view` → 重新 view 再点；元素可能在滚动区外 |
| 剪贴板为空 | 目标区域没被选中 → 先 `computer_click` 到内容区再 Ctrl+A |
| 元素树里没有目标控件 | 页面是 canvas/Flash → 降级为截图 + 坐标 |
| 权限/焦点被拒 | 该应用在 Session 0 或非交互会话 → 必须让目标窗口跑在登录用户的交互会话里（Windows 计划任务 LogonType=Interactive，或用户桌面上直接开） |

## 五、会话与权限（Windows 实测结论）

- 通过 SSH / 服务拉起的进程在 **Session 0**，没有可交互输入桌面：`SetCursorPos` 返回 False、`GetForegroundWindow` 为 0、`OpenInputDesktop` 为 0。
- 必须在 **Session 1（登录用户的交互会话）** 里跑才能真实点击与输入。从 ssh 侧要投递 GUI 任务，用交互式计划任务：
  ```
  New-ScheduledTaskAction -Execute <exe/脚本> -Argument ...
  New-ScheduledTaskPrincipal -UserId '<MACHINE>\\<user>' -LogonType Interactive -RunLevel Highest
  Register-ScheduledTask -Force; Start-ScheduledTask
  ```
- `computer_record` / `computer_timeline` 可回看动作序列，排查"点了但没反应"。

## 六、取到之后

1. 把文件路径回给业务侧，格式与轨道 A 取数一致（同样列名、同样顺序）。
2. 记一条降级日志：哪个站点、什么信号判定的拦截、走的哪级降级、耗时、最终行数。
3. 不要就此放弃轨道 A：拦截窗口通常 1–3 小时后自然解除，下一轮仍先用脚本路径，脚本失败再降级。
