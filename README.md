# AGC 盯屏守护（agc-watch）

对 AGC（自动发电控制）上位机画面做**非侵入式外部视觉监测**：不装软件、不接数据接口，只靠"采集画面 + 比对外部画面变化"判断画面是否卡死、压板状态是否变化、指定文字是否出现，异常时立刻报警。

面向的场景是集控室里 7×24 小时值守的 AGC 主机——调度指令按分钟下发，一旦上位机画面冻结、收不到新指令却没人发现，后果很直接。

---

## 为什么只能这么做

被监测的 AGC 主机在内网，**不允许安装任何第三方软件**，也无法接入厂商数据接口。因此方案在架构上就只允许两条通道：

1. **采集**：USB 采集卡 / 桌面截屏 / 指定窗口 / 视频回放 / RTSP 流，全部在"外部机器"完成；
2. **分析**：对采集到的画面做 ROI 裁剪 + 图像/OCR 判据，不触碰主机本身。

所以本项目的全部复杂度都在"怎么从一张图里可靠地判断出'它卡住了'"，而不是"怎么读它的数据"。

---

## 三类判据

同一块 ROI 可以任意勾选组合，各类独立冷却、独立告警，共用一次 ROI 裁剪。

| 判据 | 名称 | 判什么 | 手段 |
|---|---|---|---|
| `freeze` | 数据卡死 | 画面是否停止变化 | 帧差状态机：相邻采样灰度差分、减均值抵消曝光漂移 |
| `state` | 状态 | 压板/指示灯是不是变了样 | **外观基线**：学一次"正常长什么样"，之后只看变没变（不挑颜色，绿变灰、变黄、灭灯都算）；可叠加状态文字（如"闭锁"）联合表决。另保留绿/红颜色判别与"正确状态"参考图比对 |
| `text` | 文字 | 某个关键字是否存在 | 模板比对，或 OCR 关键字（含形近字还原与长词容错） |

**为什么状态判据不按颜色枚举**：现场压板退出不止"绿变红"一种——有的变灰、变黄、变蓝，有的灯直接灭，换主题连投入色都变。按颜色加规则永远加不完。改成"学一次正常外观、只看变没变"，同时把旁边的状态文字（未闭锁 → 闭锁）作为第二个证据：任一路变了就报警，两路都没变才放行。颜色可能会变灰、变暗，但状态文字一定会变。

### 时间口径（设计红线）

- 判定时长 `D` 与采样周期 `T_s` **解耦**，两者都可调；
- **告警不延迟**：判定一成立立即报警，`trigger_t` 回溯到"最后一次变化 + D"。采样周期只决定"多久发现一次"，绝不叠加到报警时间上；
- 核心机制是**跨多次采样做状态对比**，不是单帧判断；
- `T_s` 命中 60 秒整数倍会在参数入口自动挪开（60→59、120→119），并写 `timing.T_s_note` 留痕——避免与整分钟下发的调度周期共振，导致每次都采到同一相位。

---

## 采集模式与任务隔离

采集方式切换（USB 信号 / 桌面）对应**两套互不干扰的任务清单**，任务带 `scope` 字段（`video` / `desk`），界面、判据线程、徽标、标题一律只看当前这套。

桌面模式有三种范围：

| 模式 | 说明 |
|---|---|
| `full` 整屏 | 采整屏原帧，任务框就是整屏上的 0~1 坐标 |
| `regions` 多块区域 | **一块框选区域 = 一个任务**；采集帧仍是整屏原帧，界面按区域裁块**分屏显示**（只显示框选到的画面） |
| `window` 指定窗口 | 抓指定窗口（`PrintWindow` + 全黑检测回落整屏裁剪），避免旁边软件干扰 |

多块区域模式**没有"整幅"视图**：视图在"分屏 / 放大看细节"之间切换，且不允许在画面里二次框选——框选只在桌面上做。

### 桌面虚线框

在桌面框选后，框选区域会**留在桌面上**成为一个可拖动的虚线框（半透明、内部鼠标穿透、不遮挡内容）：

- 四角拖动 = 改变大小，边框段拖动 = 整体移动；
- 松手才回写 0~1 坐标并同步任务，**不重启采集**；
- 运行中蓝虚线、停止后灰虚线；
- 用 `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)` 防止自己被抓进采集画面；
- 开关：设置 → 采集 → "桌面上留边框"（`window.screen_frames`，默认开）。

---

## 获取代码

```bat
git clone ssh://git@ssh.github.com:443/mudonghuang184-byte/AGC_watch.git
```

⚠️ 开发这台机器到 `github.com` 的 HTTPS 通道是**不通的**：走本地代理报 `CONNECT tunnel failed, response 502`，直连 20 秒超时。所以 `git clone https://...` 一定会失败，只能走 **SSH over 443**。

首次使用加一次配置即可：

```ini
# ~/.ssh/config
Host github-agc
  HostName ssh.github.com
  Port 443
  User git
  IdentityFile ~/.ssh/agc_watch_ed25519
  IdentitiesOnly yes
```

公钥通过 GitHub → Settings → SSH and GPG keys 添加，之后可直接 `git clone github-agc:mudonghuang184-byte/AGC_watch.git`。

完整的托管说明（密钥配置、日常命令、新机器克隆、令牌权限、报错对照表）见 [`GITHUB.md`](GITHUB.md)。

## 安装与运行

要求 Windows 10/11 + Python 3.10+。OCR 用 RapidOCR（PP-OCR 本地模型，随包内嵌、不联网下载），装不上时自动退回系统自带的 `Windows.Media.Ocr`。

```bat
install_deps.bat      :: 建 .venv 并装依赖（约 535MB，PySide6 200 + OCR 95）
start_gui.bat         :: 用 pythonw 启动，无控制台窗口
```

或手动：

```bat
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m agc_watch.gui
```

依赖取舍：`PySide6-Essentials`（不是全量 PySide6，省 300MB）、`opencv-python-headless`（不需要 cv2 窗口）、`rapidocr` + `onnxruntime`（约 95MB，OCR 主力）、`winrt-*` 几个绑定（约 1.5MB，OCR 兜底）。

**内网离线部署**：把 `rapidocr` 和 `onnxruntime` 的 wheel 放进项目根的 `vendor\`，`install_deps.bat` 会优先从本地装（模型在 wheel 里，装完即可离线识别）。

**为什么 OCR 换成了 RapidOCR**：Windows 系统 OCR 在 1920×1080 桌面文字上实测字符错误率 18.1%，RapidOCR 是 1.4%。系统 OCR 的错是成系统的——连字符认成汉字「一」、小数点认成全角逗号、数字间插空格，`2026-12-12 15:03:22` 会读成 `2026 一 12 一 12 1 5 ：03 ：22`，指令时间判据基本没法用。

---

## 自测

```bat
.venv\Scripts\python.exe -m agc_watch.tools.selftest         :: 19 项判据自测
.venv\Scripts\python.exe -m agc_watch.tools.ui_smoke         :: 33 项界面冒烟（约 4min）
```

OCR 状态可以直接查：

```bat
.venv\Scripts\python.exe -c "from agc_watch.vision import ocr;print(ocr.status())"
```

跑界面冒烟请带 `-u`（`python -u`）：Qt 线程若在退出时没停干净会硬退，stdout 缓冲随进程丢掉，看起来像"什么都没打"。

---

## 目录结构

```
agc_watch/
  source/    采集：usb / screen / winsnap / stream / replay / canvas
  vision/    判据：freeze / state / appearance / blob / color / text / textsnap / ocr / tstack / roi / refcmp
  ui/        界面：main_window / side_panel / region_wall / screen_frame / preview / task_dialog …
  alarm/     报警：声音 + 弹窗 + 截图
  tools/     selftest / ui_smoke / frame_check / make_testvideo
  app.py     编排：采集 → 判据 → 事件
  runner.py  任务执行与调度
  config.py  配置默认值、迁移、校验
  store.py   事件/日志落盘
```

- `agc_config.json`：现场配置（坐标一律归一化 0~1，换分辨率不失效）
- `DESIGN-SPEC.md`：界面设计规格（色板、间距、字号、状态映射）
- `GITHUB.md`：代码托管说明（SSH over 443、密钥配置、常用命令、报错对照）
- `AGC界面改版预览.html`：高保真视觉预览
- `AGC盯屏应用技术方案.py`：技术报告生成脚本（输出 `.docx`）

---

## 已知限制

- **画面糊 = 源就糊**：判据吃的是原始分辨率 ROI，全程不降采样。软件侧唯一有效手段是时域中位数叠加（`judge.stack_frames`，默认 5 帧，按 0.6s 跨度限制）——实测能把 OCR 抽取率从 1/12 提到 3/12，但根治要靠现场给 1080p 且**一块 ROI 只框一行**。
- **OCR 对钟表类字段零容错**：`15:03:22 → 15:03:23` 是一格之差，用相似度阈值判"没变"会造成活画面误报。时刻字段的 tolerance 在参数入口被强制清零。
- **读不出值是安全的**：OCR 失败时不推进"最后一次变化"，静默照旧累加，不会掩盖卡死。
- 桌面截屏依赖窗口置顶与显示亲和性，多显示器缩放（`devicePixelRatio ≠ 1`）下坐标已按物理像素映射，但极端混合缩放未充分验证。

---

## 许可

内部工程项目，暂未开源授权。如需引用请先联系作者。
