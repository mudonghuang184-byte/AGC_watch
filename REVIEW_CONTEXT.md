# AGC 盯屏守护 · 评审说明（给评审方的事实底数）

> 这份文件是**给评审方（模型）看的背景说明**，不是产品文档。
> 第 2 节的约束是既定前提，第 9 节是已知未完成项——**不要把它们当成"新发现的缺陷"重复报告**，
> 请把力气花在代码本身：架构合理性、功能闭环、并发/资源/异常路径、输入校验、安全。

---

## 1. 产品是什么

对 AGC（自动发电控制）上位机画面做**非侵入式外部视觉监测**：不装软件、不接数据接口，
只用"外部机器采集画面 + 图像/OCR 判据"判断三件事——画面是否卡死、状态是否变化、指定文字是否出现，
异常时报警（本机弹窗/声音/托盘 + 可选手机推送）。

使用场景：集控室 7×24 值守，调度指令一分钟一条。软件在**一台普通 Windows 工程机上常驻**，
旁边放一台被监测的 AGC 主机；不是服务器程序，没有域名、没有公网 IP、不开监听端口。

一个场站装一套、互不相干；**没有账号系统、没有中心平台**，手机推送用公共服务 ntfy（每场站自建 topic）。

---

## 2. 硬约束（评审时不可违背，不要建议突破）

1. 被监测主机在内网，**禁止安装任何第三方软件**、禁止接数据接口 → 只能外部采集画面。
2. 工程机可能**只能访问内网**；外部通知属于"可选功能"，配了才发，公网不通不能影响监测本身。
3. **合规**：告警截图**只能留在本机**，任何外发内容（webhook/ntfy）都只允许纯文字，
   不得包含图片、路径、场站敏感信息。这是硬红线。
4. 必须是**绿色免安装**：解压即用，不进注册表、不装服务；出厂配置 **0 个任务**（用户自己框区域建任务）。
5. 现场值班人员不是开发人员：**能点按钮解决的不要写配置文件**，报错要写人话（中文、指出下一步动作）。
6. 判据要吃**原始分辨率 ROI、不降采样**（小字号是关键，降采样先丢掉的就是字）。

---

## 3. 技术栈与运行形态

- Python 3.13 + PySide6（桌面 GUI）+ OpenCV(headless) + numpy
- OCR：RapidOCR（PP-OCR，onnxruntime，模型随 wheel 内嵌、不联网），装不上时自动退回 Windows 系统 OCR
- 纯本地单进程。线程模型：

| 线程 | 干什么 |
| --- | --- |
| GUI 主线程 | 只做绘制与交互，不取帧、不跑判据 |
| `ui/worker.py` 采集/判据线程 | 取帧 → 逐区域裁剪 ROI → 逐判据判定 → 出事件 → 存图/落盘 → 发信号给界面 |
| `alarm/notify` 内部线程 | 外部 HTTP 推送（队列 + 独立线程，网络卡住不阻塞判据与界面） |

- 判据周期 `T_s`（2~600s，任务级）；同一条异常成立的那一刻立刻报警，之后持续中按"下一次报警间隔"重复弹窗。
- 无数据库：事件日志按天写 `logs/AGC-YYYY-MM-DD.log`（tab 分隔纯文本），截图写 `events/`，按天淘汰。

---

## 4. 模块地图（约 21,000 行）

| 路径 | 行数 | 职责 |
| --- | --- | --- |
| `agc_watch/ui/main_window.py` | 2972 | 主窗口：工具栏、任务清单、16:9 画面区、侧栏、底部三栏（日志/任务与判定/区域文字）、告警编排 |
| `agc_watch/ui/test_dialog.py` | 1284 | 测试台：同一块 ROI 上实时试判据、调阈值、保存参数 |
| `agc_watch/ui/task_dialog.py` | 1273 | 新建/编辑任务：判据勾选、阈值、周期、作用域（视频/桌面） |
| `agc_watch/vision/ocr.py` | 1042 | OCR 后端封装：多区域、缓存、预算控制、引擎回退 |
| `agc_watch/ui/settings_dialog.py` | 870 | 全局设置四页：采集来源 / 判据参数 / 通知 / 系统 |
| `agc_watch/config.py` | 809 | 配置默认值、迁移（CFG_VERSION=9）、校验、时间下限归一 |
| `agc_watch/runner.py` | 662 | 监测编排：一帧 → 多区域 → 多判据 → 各自状态机/冷却 → 事件 |
| `agc_watch/ui/preview.py` | 572 | 画面预览控件：框选 ROI、拖动、缩放、锁定 |
| `agc_watch/ui/side_panel.py` | 554 | 右侧设置面板，按采集来源/作用域显隐对应项 |
| `agc_watch/vision/state.py` | 468 | 状态判据：外观基线(appear) + 颜色(blob) + 图片(refcmp) + 关键字(OCR) 多通道联合 |
| `agc_watch/ui/zoom_wall.py` | 446 | 分块放大视图（每块 ROI 放大摆一排，值班能看清小字） |
| `agc_watch/ui/worker.py` | 404 | 采集+判据工作线程（live / replay 两种模式） |
| `agc_watch/ui/region_wall.py` | 378 | 桌面多区域拼接显示（纯切片，一块一格） |
| `agc_watch/ui/screen_frame.py` | 328 | 桌面上的虚线框（穿透、四角缩放、边框拖动） |
| `agc_watch/vision/appearance.py` | 297 | 外观基线学习与差异度量（median + 4×MAD 噪声门槛、面积/位置/形状） |
| `agc_watch/alarm/notify.py` | 289 | 外部通知：企微/钉钉/自定义 JSON/ntfy，队列+线程，地址规整与校验 |
| `agc_watch/ui/shots_dialog.py` | 284 | 历史截图/对比图浏览 |
| `agc_watch/source/*` | ~1100 | 来源适配：USB 采集卡、桌面、指定窗口、RTSP 流、视频回放、外部推流 |
| `agc_watch/vision/*`（其余） | ~1800 | freeze 卡死、text 文字、color/blob 颜色、refcmp 参考图、roi 裁剪、tstack 时域叠加、textsnap 区域文字、pairshot 对比图 |
| `agc_watch/tools/selftest.py` | 1017 | 判据/配置/通知自测（20 项，含合成视频回归） |
| `agc_watch/tools/ui_smoke.py` | 1923 | 界面冒烟（37 项，覆盖交互与显隐规则） |

---

## 5. 数据流

```
Source(USB/桌面/窗口/RTSP/回放/外部)
   → frame(BGR, 原始分辨率)
   → 逐任务 ROI 裁剪（归一化 0~1 坐标，裁原图）
   → 逐判据判定：freeze / state(appear|color|ref|keyword) / text(template|ocr)
        · 各自独立状态机、去抖、冷却、恢复判定
   → Event(level, task, kind, text, time, shot_path?)
   → ① 界面（弹窗/横幅/托盘/日志表） ② 落盘（logs/*.log、events/*.jpg） ③ notify（只发文字）
```

---

## 6. 配置模型（`agc_config.json`）

- 单文件 JSON，`CFG_VERSION = 9`；`load_config()` 做默认值深合并 + 版本迁移（幂等）
- `timing`（周期/帧率）、`judge`（阈值）、`notify`（弹窗/声音/托盘/webhook/kind/token/repeat_push/cooldown）、
  `source`（type + 各来源参数）、`tasks[]`（每任务：id/name/scope/rect/各判据开关与参数）、`window`（界面状态）
- `DEFAULT_TASKS = []`：出厂 0 任务，用户自己建
- 时间下限在 `normalize_timing()` 里逐任务修正：卡死 `D≥121s`、任何判据 `D≥3×T_s`、冷却 `≥60s`

---

## 7. 判据要点（避免误判"这是什么算法"）

- **freeze（卡死）**：帧差；时间下限 121s（调度指令间隔决定），不吃时域叠加
- **state（状态）**：默认"外观基线"——学一次正常外观，之后只看变没变（不枚举颜色），
  噪声门槛用 median+4×MAD；可选叠加 颜色(blob) / 参考图(refcmp) / 关键字(OCR) 三条通道，
  任一报异常即报警，全不变才算正常；缺参考图按"未配置"fail-safe，不静默放行
- **text（文字）**：模板匹配 or OCR 关键字，字高 14px 视频流下 OCR 上限约 25%（已知限制）
- **tstack（时域叠加）**：ROI 上取 0.6s 跨度多帧中位数，压拍屏噪声；卡死判据不用
- 坐标一律归一化 0~1，换分辨率不失效

---

## 8. 测试与验证

```bash
./.venv/Scripts/python.exe -u -m agc_watch.tools.selftest    # 20 项：判据 + 配置迁移 + 通知口径
./.venv/Scripts/python.exe -u -m agc_watch.tools.ui_smoke    # 37 项：界面交互/显隐/隔离/告警弹窗
```

`ui_smoke` 用自己的 `smoke_config.json`，但历史上有污染 `agc_config.json` 的情况，跑完要还原。
测试里判断控件显隐用 `isHidden()`（父级 QStackedWidget 隐藏时 `isVisible()` 恒 False）。

---

## 9. 已知未完成 / 有意取舍（**不要当缺陷重复报**）

1. **分发打包脚本还没做**：目前靠手动复制项目目录；计划排除 `.venv/events/logs/tests_data/agc_config.json`。
2. **README 缺"分发给其他场站"章节**；教程是独立 Word/Markdown 文档。
3. **通知里没有场站名**（计划加 `notify.station`，未做）。
4. **手机通知默认只发首报**（`repeat_push=False`），有意如此：持续中 5 分钟一次响铃会被值班直接关通知。
5. **没有自动更新、没有安装器、没有账号/多机同步**——设计上就不要中心平台。
6. **OCR 小字号上限**是物理限制（源分辨率不够），不打算用超分弥补。
7. **技术报告文档停在旧版本口径**（V5.2），新版功能未写进报告——有意暂缓，不是遗漏。
8. 探索性/一次性脚本（`_backup_*`、`tools/frame_check.py`、`make_testvideo.py`）不在交付范围。

---

## 10. 希望评审重点回答的问题

见随附的评审提示词（`docs/GPT评审提示词.md`）。核心四问：
架构是否撑得住"多场站、长期无人值守"；功能是否有断链（UI 有入口但逻辑没接、配置项没人读）；
并发/资源/异常路径是否会在连续跑 30 天后崩；输入校验与安全边界是否足够（尤其 webhook、配置、路径）。
