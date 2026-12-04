# screenrec 架构深化说明

本文件记录对 screenrec 代码库所做的六项**模块深化**（deepening）整体变化。六项深化遵循同一脉络：**把浅模块变成深模块**——缩小接口、把复杂性收进接缝（seam）之后，恢复**局部性**（locality，一个概念、一个所有者、一个测面），并让接缝成为**真实接缝**（两种适配器）。

词汇遵循 `/codebase-design`：module（模块）、interface（接口）、depth（深度）、seam（接缝）、adapter（适配器）、leverage（杠杆）、locality（局部性）。领域概念沿用 `GLOSSARY.md`。

---

## 一、总体变化一览

| # | 深化 | 涉及模块 | 核心动作 | 收益 |
|---|------|---------|---------|------|
| 1 | 会话统一持有音频排空 | `session` | 两处内联排空 → 单一 `_drain_audio` | 排空不变式单一所有者；错误策略统一（fail-fast） |
| 2 | 编码器音频混流剥离 | `encoder` | `FrameEncoder` 退回纯视频；混流移入 `AudioMuxer` 接缝 | 接口收缩；接缝真实可测（ffmpeg + 空操作两适配器） |
| 3 | 窗口匹配独立成模块 | `capture` | 窗口匹配从捕获后端剥离到 `window_matching` | 捕获后端与窗口匹配各守一个模块，各测各的 |
| 4 | Windows 光标捕获加接缝 | `cursor.platform` | `_cursor_windows` → `WinCursor` 注入接缝 | 镜像 `X11Cursor`，位图捕获逻辑脱离真屏可测 |
| 5 | 会话停止契约收归单所有者 | `session`、`cli` | `run()` 内部停 + `main()` 再调 `stop()` 双入口 → `run()` 唯一驱动 + `request_stop()` 触发接缝 | 停止契约单一所有者；拆除中断韧性，结果保证可测 |
| 6 | 监控表值对象化 | `capture`、`preview` | 原始 mss 监控 dict 跨接缝泄漏 → `Monitor`/`MonitorTable` 值类型，索引惯例封在接缝后 | 监控几何单一定义；预览放置策略不再依赖库内部数据结构 |
| 7 | 解开 encoder↔muxer 纠缠 | `encoder` | 私有导入 + noqa 顺序技巧维系双向环 → 共享接缝 `encoder.ffmpeg`（错误类型/进程隔离/二进制解析） | 共享词汇单一所有者；muxer 独立可导入；环消除 |
| 8 | 失败策略提升为纯决策 | `session` | `_stop()` 内三处分支编码失败策略 → `decide_stop(error, phase)` 纯决策 + 编排执行 | 规则脱离线程时序可测；编排退化为查表执行 |
| 9 | AudioMuxer 拆为角色接口 | `encoder`、`session` | 一个 4 方法宽接口服务两个调用方 → `AudioSink`/`MuxStep` 角色接口，实现双角色继承 | 调用方类型恰述依赖；假体随角色收缩 |
| 10 | 预览排除同步收归 capture | `capture`、`session` | 排除重接决策在 session 显示循环、状态在 capture → `sync_exclude` 幂等同步，逻辑与状态、擦除同归 capture | 不变量逻辑单所有者；显示循环退化为纯泵送 |

**累计改动**：58 个文件，+1871 / −680（含测试）。**校验**：完整测试 130 passed / 2 skipped；全项目 `ruff check` 通过；本次触及的文件 `ruff format` 全部合规。

---

## 二、模块地图：深化前 → 深化后

### 深化前（摩擦所在）

```
capture/__init__.py      →  捕获后端（WindowSource 抓像素）+ 窗口匹配（list/find_window）
                               两个领域概念挤在一个模块
encoder/__init__.py      →  FrameEncoder（push_audio + audio_format）
                               视频帧、音频块两股数据流挤在一个接口；混流逻辑内联
session/__init__.py      →  音频排空内联写在 _write_loop 与 stop() 两处，错误处理不一致
cursor/platform.py       →  X11Cursor（有注入接缝）+ _cursor_windows（无接缝的密集 ctypes）
                               两侧不对称：一侧可测，一侧只能在真屏上跑
```

### 深化后

```
capture/__init__.py          →  纯捕获后端边界（WindowSource、捕获源、WindowRect、Monitor/MonitorTable 值类型、ensure_dpi_aware）
capture/window_matching.py   →  窗口匹配（WindowMatch、list_windows/find_window、平台适配器）
encoder/__init__.py          →  FrameEncoder 纯视频接口（push / finalize / abort）
encoder/muxer.py             →  AudioMuxer 接缝（FfmpegAudioMuxer + NullAudioMuxer）
session/__init__.py          →  _drain_audio：音频→编码器排空不变式的唯一所有者；停止契约单所有者（run() 驱动，request_stop() 触发）
cursor/platform.py           →  X11Cursor + WinCursor：两侧对称的注入接缝
```

每个概念现在都有自己的模块/接缝与测面，接口与实现之间重新拉开**深度**。

---

## 三、逐项深化

### 候选 1：会话统一持有音频排空

**文件**：`src/screenrec/session/__init__.py`、`tests/test_session_drain.py`

**摩擦（before）**：把已捕获音频推入编码器的不变式，写在 `_write_loop` 与 `stop()` 两处，两处循环结构相同但**错误处理不一致**（一处靠外层 try 兜底，一处逐块 `_fail`）。改一处易漏另一处。

**深化（after）**：抽出私有方法 `_drain_audio()`，作为该不变式的**唯一所有者**。两处调用点都改为调用它。

- **签名**：返回 `None`，通过 `_fail` 改状态；不检查 `_stop_event`（保证停止前的尾部音频不丢失）；唯一提前终止是 push 出错（fail-fast）。
- **门控留在调用点**：`_write_loop` 每帧后无条件排空；`stop()` 仅在优雅路径排空。

**收益**：locality——排空逻辑只维护一份；leverage——一处改、两处生效；错误策略统一；聚焦测试 `test_session_drain.py` 守住"全部块被 push""一次出错即 fatal""排空不检查 `_stop_event`"三条不变式。

---

### 候选 2：编码器音频混流剥离到 `AudioMuxer` 接缝

**文件**：`src/screenrec/encoder/__init__.py`、`src/screenrec/encoder/muxer.py`（新）、`src/screenrec/session/__init__.py`、`src/screenrec/cli/main.py`、`tests/test_muxer.py`（新）及迁移的测试

**摩擦（before）**：`FrameEncoder` 接口为了适配两段式 ffmpeg 混流，长出了 `push_audio` 与 `audio_format`——视频帧与音频块两股数据流挤在一个接口后；预览用的 `NoopFrameEncoder` 还得假装能接收、然后忽略音频半边，属于跨接缝泄漏。

**深化（after）**：

- `FrameEncoder` 退回**纯视频接口**（`push` / `finalize` / `abort`），移除 `push_audio`。
- 音频混流移入新接缝 `AudioMuxer`（`encoder/muxer.py`）：
  - `FfmpegAudioMuxer(audio_format, output)`：持有 `audio_tmp`，`push_audio` 追加块并置 `used`，`mux(video_tmp, output)` 跑第二段 ffmpeg（`-c:v copy`）并清理，`abort()` 清理。
  - `NullAudioMuxer()`：无音频时的空操作适配器。**两个适配器使接缝成为真实接缝**。
- 编码器始终使用 `video_tmp` 中间文件（去掉按音频分支的特例）；`finalize` 按 `muxer.used` 决定"跑混流"还是"重命名视频中间文件"。
- 会话的 `_drain_audio` 改向 **muxer** 排空（而非编码器），音频路径彻底脱离编码器接口。
- `assemble` 构造 muxer（有音频→`FfmpegAudioMuxer`，否则 `NullAudioMuxer`），同一实例传给编码器与会话。

**收益**：接口收缩回视频帧关注点；`NoopFrameEncoder` 不再忽略外来方法；混流逻辑在自身接缝上可测（`test_muxer.py` 守住 `used` 跟踪、`audio_tmp` 生命周期、编码器按 `used` 决定 mux vs. 重命名）；两段式约束仍封在模块内部。

---

### 候选 3：窗口匹配从捕获后端剥离

**文件**：`src/screenrec/capture/__init__.py`、`src/screenrec/capture/window_matching.py`（新）、`src/screenrec/cli/main.py`、`tests/test_window_matching.py`（新）及迁移的测试

**摩擦（before）**：`capture` 模块身兼两职——**捕获后端**（`WindowSource` 抓像素）与**窗口匹配**（`list_windows` / `find_window` 及平台适配器）。想搞懂"怎么录某个窗口"，要在两套逻辑间来回跳。

**深化（after）**：

- 窗口匹配整体迁入新模块 `capture/window_matching.py`：`WindowMatch` 数据类、公共函数 `list_windows` / `find_window`、平台适配器（`_list_windows_*`、`_find_window_*`、`_parse_wmctrl_output`、`_first_match`、`_multiple_match_warning`）。从 `screenrec.capture` 导入 `WindowRect`（单向依赖，无循环）。
- `capture/__init__.py` 退回**纯捕获后端边界**：保留 `WindowRect`、`WindowSource`、三个捕获源、`_open_mss`、`_erase_excluded_window`、`ensure_dpi_aware`；移除 `WindowMatch` 与全部窗口匹配函数，删掉随之无用的 `subprocess` 导入。
- CLI 从 `screenrec.capture.window_matching` 导入 `find_window` / `list_windows`；`test_region_window.py` 保留 CLI/端到端测试，窗口匹配纯函数测试迁入 `test_window_matching.py`。

**收益**：locality——每个概念一个模块；捕获后端接口不再携带窗口发现职责；窗口匹配的纯逻辑（wmctrl 解析、首匹配、告警）有了专属测面；删除安全（迁移是集中而非分散）。

---

### 候选 4：Windows 光标捕获加注入接缝

**文件**：`src/screenrec/capture/cursor/platform.py`、`tests/test_cursor_platform.py`

**摩擦（before）**：X11 侧的 `X11Cursor` 有注入接缝（可注入 library/display），好测；Windows 侧的 `_cursor_windows` 是一长段硬编码 ctypes，无接缝，只能在真 Windows 上跑。两侧不对称。

**深化（after）**：

- 抽出 `WinCursor` 类，**镜像 `X11Cursor` 的注入接缝**：构造注入 `win32gui` / `user32` / `gdi32`；`capture()` 内**惰性解析**真实依赖（未注入时才 `import win32gui` / 取 `ctypes.windll`），保持模块在无 pywin32 时可加载。
- 无 `close()`——与缓存打开 display 的 `X11Cursor` 不同，Windows 路径在单次 `capture()` 内获取/释放 DC，无持久资源。
- 模块级单例 `_WIN_CURSOR = WinCursor()`；`_cursor_windows()` 退化为薄包装 `_WIN_CURSOR.capture()`；`current_cursor` 分发不变。
- 单色光标 alpha 修正抽成纯函数 `_correct_monochrome_alpha(data)`，可脱离伪造依赖直接测。
- `test_cursor_platform.py` 新增 `_FakeWin32Gui` / `_FakeUser32` / `_FakeGdi32` 与 6 个测试，覆盖正常取图、无句柄仅位置、`GetCursorInfo` 失败、`GetDIBits` 失败、单色 alpha 修正、纯函数直测。

**收益**：leverage——X11 与 Windows 两侧获得一致的可测形态；locality——win32 ctypes 封装在接缝之后；`current_cursor` 接口保持轻薄。

---

### 候选 5：录制会话停止契约收归单所有者
**文件**：`src/screenrec/session/__init__.py`、`src/screenrec/cli/main.py`、`tests/test_audio_mic.py`、`tests/test_audio_stub.py`、`tests/test_failure_policy.py`、`tests/test_preview.py`
**摩擦（before）**：停止契约有两个公开入口——`run()` 内部自行停止并返回结果，而 `cli.main()` 丢弃该返回值，又在 `finally` 中再调一次 `stop()`，进程上报的结果取决于最后一次调用。`start()`/`stop()` 留在公开接口上：对已停止的会话再次 `run()` 会重启录制、而 `stop()` 仍返回陈旧结果；拆除期间的 `KeyboardInterrupt` 落在 `_started=False` 与结果缓存之间时，未 finalize 的文件会被静默报告为 graceful。
**深化（after）**：
- `RecordingSession` 公开接口收缩为两个方法：`run()`（唯一驱动：启动 → 等待停止请求 → 停止 → 返回 `SessionOutcome`）与 `request_stop()`（唯一触发接缝）。`start()`/`stop()` 退为 `run()` 内部的私有步骤——停止是被触发的，不是被调用的。
- `run()` 对已产出结果的会话再次调用抛 `RuntimeError("session is already stopped")`，兑现"会话停止后不可重启"的既有承诺。
- 拆除具备中断韧性：`_join_threads()` 吸收拆除中的 `KeyboardInterrupt` 重试 join；排空与收尾处的中断经 `_interrupt_as_error` 包装为明确的领域错误（保留 cause 链）走 fail-fast——中断不再静默跳过 finalization，结果保证成立。
- `cli.main()` 在驱动**之前**安装信号处理（`run()` 自动启动，消除原先 start→handler 的竞态窗口），消费 `run()` 返回的结果，不再二次调用 `stop()`。
**收益**：locality——停止契约一个所有者、一次计算、一个调用方；leverage——失败策略只经 `run()` 一个测面驱动；接口收缩（4 个公开方法 → 2 个）；会话级测试全部改为经单一入口驱动，行为断言不变；黑盒 CLI 测试与白盒排空测试不动。
---
### 候选 6：监控表值对象化，mss 数据结构封在捕获接缝后
**文件**：`src/screenrec/capture/__init__.py`、`src/screenrec/preview/__init__.py`、`tests/test_preview.py`、`tests/test_region_window.py` 及各会话测试的假体
**摩擦（before）**：`WindowSource.monitors()` 返回原始 mss 监控 dict（`list[dict]`），监控几何没有名字、没有所有者，形状是捕获库的意外。`preview` 的放置策略直接按 dict 键取值，还得用 `monitors[1:]` 跳过 mss 的 0 号虚拟全屏项——库的索引惯例泄漏进了预览放置逻辑。
**深化（after）**：
- 新增值类型 `Monitor`（冻结数据类：`left/top/width/height`）与 `MonitorTable`（`all_screen` + `monitors` 元组），定义在捕获边界（`capture/__init__.py`，与 `WindowRect` 并列）。
- 纯函数 `_monitor_table(raw)` 在 `_MssFrameSource` 初始化时把 mss dict 解析为 `MonitorTable` 一次并缓存；`WindowSource.monitors()` 接口签名改为返回 `MonitorTable`。**索引 0 惯例被封在接缝后**：`all_screen` 是虚拟全屏项，`monitors` 只含真实显示器。
- 反向转换收敛在 grab 边界：`_grab_dict(monitor)` 把 `Monitor` 渲染回 mss grab dict，是唯一把值还原成库原始形状的地方。`FullscreenSource` 内部只持有一个 `Monitor` 值（不再存 dict），范围校验与 `capture_rect()` 都用值；`RegionSource` 的边界校验改用 `table.all_screen`。
- `preview.resolve_placement(capture_rect, monitors: MonitorTable)` 遍历 `monitors.monitors`，`monitors[1:]` 跳过逻辑删除；`_monitor_overlaps(monitor: Monitor, rect)` 按值取字段。`cli.assemble` 调用点不变。
- `GLOSSARY.md` 新增术语 **Monitor**（显示器）与 **Monitor table**（显示器表）。
**收益**：locality——监控几何一处定义、一种表示；leverage——预览放置与未来任何消费者不再依赖 mss 的 dict 形状与索引惯例；转换本身（解析、grab 反向渲染）成为可脱离真屏测的聚焦测面；模拟 mss 的假体保持 dict 形状、模拟 WindowSource 的假体返回值类型，两层测试各测接缝的一侧。
---
### 候选 7：解开 encoder ↔ muxer 纠缠，共享 ffmpeg 词汇收归单一所有者
**文件**：`src/screenrec/encoder/ffmpeg.py`（新）、`src/screenrec/encoder/__init__.py`、`src/screenrec/encoder/muxer.py`、`tests/test_muxer.py`、`tests/test_ffmpeg_seam.py`（新）
**摩擦（before）**：编码管线两段（stage-1 帧编码、stage-2 音频混流）共用的 ffmpeg 词汇没有自己的家——`EncoderError` 定义在 encoder，muxer 反过来导入它；`_child_isolation_kwargs` 是 encoder 的私有函数，却跨接缝被 muxer 使用；encoder 为了组合 muxer 不得不在定义 `EncoderError` 之后延迟导入并挂上 `# noqa: E402`。双向依赖靠导入顺序维系，私有符号跨接缝。
**深化（after）**：
- 新共享接缝 `encoder/ffmpeg.py`，作为 ffmpeg 调用词汇的**唯一所有者**：`EncoderError`（管线错误类型）、`child_isolation_kwargs()`（子进程隔离策略，去掉下划线成为公开词汇）、`get_ffmpeg_exe()`（二进制解析，从 imageio_ffmpeg 的两处直接导入收敛到一处）。
- `encoder/__init__.py` 删除本地定义，改为从共享接缝导入并**再导出**（`__all__` 不变，`from screenrec.encoder import EncoderError` 对全部既有调用点稳定）；muxer 导入回到模块顶部的常规导入，`# noqa: E402` 顺序技巧删除。
- `encoder/muxer.py` 改为从 `screenrec.encoder.ffmpeg` 导入——**不再依赖 `screenrec.encoder` 模块本身**，可独立导入。
- ADR-0002 依赖方向修订：`encoder.muxer` 依赖 `audio` 与共享接缝 `encoder.ffmpeg`，不再依赖 `encoder`；模块地图补充 `ffmpeg.py`。
**收益**：locality——错误类型、隔离策略、二进制解析一处定义、一种导入面；leverage——两段管线共享同一份词汇，muxer 独立可测；环消除后导入顺序不再约束模块组织；`test_ffmpeg_seam.py` 钉住共享词汇（错误类型同一性、两平台隔离分支、二进制解析）。
---
### 候选 8：失败策略提升为纯决策
**文件**：`src/screenrec/session/__init__.py`、`tests/test_failure_policy.py`
**摩擦（before）**：失败策略——何时优雅、排空失败如何翻转为致命、何时中止编码管线而非收尾——编码在 `_stop()` 约 60 行的分支里，共享 `_error` 状态由三个循环写入、结尾重读。规则是模块最深的概念，测面却是线程时序。
**深化（after）**：
- 纯决策 `decide_stop(error, phase) -> StopDecision`，与 `StopPhase`（三个决策点：排空前/排空后/收尾后）、`StopAction`（DRAIN/ABORT/FINALIZE/NONE）、`StopDecision`（动作 + 结果）类型一起定义在 `session` 模块级——失败策略是 recording session 概念的一部分，深化留在模块内部。
- 六种 (错误 × 阶段) 组合构成规则表：任何阶段有错误即致命，收尾前还须中止编码管线（保留部分输出）；无错误则排空→收尾，结果只在收尾后确定（收尾失败翻转为致命）。
- `_stop()` 退化为编排：拆除不变，循环在每个阶段边界咨询策略、机械执行返回的动作；排空与收尾抽出为 `_drain_phase()`/`_finalize_phase()` 助手，错误检测（`_fail`、`_interrupt_as_error`）仍在编排层——检测与决策分离。
- 新增 6 个纯决策测试，直接枚举规则表，钉住三条不变式（排空失败翻转致命、致命即中止/优雅即收尾、收尾失败翻转致命）；既有线程时序测试不动，行为断言不变。
**收益**：locality——失败策略是一份纯规则表，不是拆除分支里的散点；leverage——规则测试不再依赖线程与时序；接口不变，深化完全在接缝内。
---
### 候选 9：AudioMuxer 拆为角色接口
**文件**：`src/screenrec/encoder/muxer.py`、`src/screenrec/encoder/__init__.py`、`src/screenrec/session/__init__.py`、`src/screenrec/cli/main.py`、`tests/test_muxer.py`、`tests/test_session_drain.py`、`tests/test_audio_mic.py`
**摩擦（before）**：`AudioMuxer` 一个 ABC 承载四个方法（`used`/`push_audio`/`mux`/`abort`），服务两个关注点不同的调用方——session 只调 `push_audio`，encoder 只读 `used` 并调 `mux`/`abort`。每个调用方被类型化到它从不调用的方法上，接口几乎等于两个职责的并集。
**深化（after）**：
- 删除 `AudioMuxer`，拆为两个角色 ABC：`AudioSink`（`push_audio`，session 的推入面）与 `MuxStep`（`used`/`mux`/`abort`，encoder 的收尾/中止面）。
- `FfmpegAudioMuxer`、`NullAudioMuxer` 双角色继承（`AudioSink, MuxStep`），实现不变——**一个适配器，两个真实角色**；cli 共享同一实例的装配不变。
- session 构造参数收缩为 `muxer: AudioSink | None`；`FfmpegFrameEncoder` 参数为 `muxer: MuxStep`——每个调用方的类型恰好陈述它依赖的那一半。
- ADR-0002 模块地图 muxer 行修订为两个角色接口。
- 新增角色边界测试：session 用仅实现 `AudioSink` 的假体驱动（排空照常），适配器同时满足两个角色。既有接缝契约测试（`used` 跟踪、临时文件生命周期、编码器按 `used` 分流）不变。
**收益**：leverage——session 的依赖收缩到一个方法，encoder 的依赖恰是它用的三个成员；locality——每个调用方的契约只陈述它依赖的职责；测试假体随角色收缩。
---
### 候选 10：递归预览排除的同步逻辑收归 capture
**文件**：`src/screenrec/capture/__init__.py`、`src/screenrec/session/__init__.py`、`tests/test_preview.py`
**摩擦（before）**：递归预览排除的不变量分居三处——rect 来自 `preview.refresh_rect()`，可变状态 `_exclude` 与擦除 `_erase_excluded_window` 在 capture，而"何时重接排除"的决策逻辑在 `session._preview_loop`（维护 `last_exclude` 比较）。搞懂不变量要在三个模块间来回跳。
**深化（after）**：
- `WindowSource.set_exclude` → **`sync_exclude`**：内部与当前 `_exclude` 比较，仅在变化时写入（幂等），传 None 清除。排除同步的决策与不变量的状态、擦除同归 capture 模块——一个概念、一个所有者。
- session 两处调用点改走 `sync_exclude`：`start()` 的一次性接线（首次同步必然写入，行为不变）；`_preview_loop` 退化为纯泵送——刷新 rect → 同步排除 → 泵帧，session 内的 `last_exclude` 跟踪消失，显示循环回到驱动显示的本来职责。
- `preview` 不变：`refresh_rect` 继续提供 rect（GUI 调用须在主线程，方向不变）。
- 新增 capture 侧聚焦测面：同 rect 重复同步幂等、rect 变化时重接、传 None 清除；`test_preview.py` 的排除假体与断言随方法改名，行为不变。
**收益**：locality——不变量的逻辑、状态、擦除同处一个模块；leverage——排除同步的幂等契约在 capture 侧直接测，不经 session 显示循环；session 的显示循环职责收窄。
---
## 四、贯穿四条深化的共同手法

1. **缩小接口、收拢实现**：每条都把"接口接近实现"的浅模块，变成"接口小、实现深"的深模块（`FrameEncoder` 去掉音频方法、`capture` 去掉窗口匹配函数、`WinCursor` 把密集 ctypes 收进类）。
2. **恢复局部性**：一个不变式/概念只在一个所有者处维护（`_drain_audio`、`AudioMuxer`、`window_matching`、`WinCursor`），不再散落或重复。
3. **让接缝真实**：每个新接缝都有两个适配器（`FfmpegAudioMuxer` + `NullAudioMuxer`），或明确的注入点（`X11Cursor`/`WinCursor` 的依赖注入），而非只有一个实现的"假设性接缝"。
4. **测试跟着接缝走**：每条深化都补了聚焦测面（`test_session_drain`、`test_muxer`、`test_window_matching`、`test_cursor_platform` 的 Windows 侧），与既有集成测试互补。

---

## 五、验证与遗留

**验证**

- 完整测试套件：**130 passed, 2 skipped**。
- 全项目 `ruff check`：**All checks passed**。
- 本次触及的 4 个文件：`ruff format` **全部合规**。

**提交历史**

```
0813a94 重构：Windows 光标捕获抽成 WinCursor 注入接缝，镜像 X11Cursor 可测性
dmuba 重构：录制会话停止契约收归单所有者，run() 唯一驱动、request_stop() 触发
ttium 重构：监控表值对象化，Monitor/MonitorTable 封住捕获接缝，预览放置改吃值类型
modkn 重构：解开 encoder↔muxer 纠缠，共享 ffmpeg 词汇收归 encoder.ffmpeg 单一所有者
diccu 重构：失败策略提升为纯决策，decide_stop 规则表脱离 _stop() 分支
fyera 重构：AudioMuxer 拆为 AudioSink/MuxStep 角色接口，调用方类型恰述依赖
重构：预览排除同步收归 capture，sync_exclude 幂等同步取代 session 侧重接决策
b8b3c5f 重构：窗口匹配从捕获后端剥离到独立模块，捕获模块退回纯捕获边界
42f62fa 重构：编码器音频混流剥离到 AudioMuxer 接缝，FrameEncoder 退回纯视频接口
32a1cf3 chore：ruff 格式化音频与编码器相关文件
73ab1b7 重构：会话统一持有音频排空不变式，抽出 _drain_audio 收拢两处内联循环
```

**遗留（非本次深化引入）**

- 格式债务已清：`tests/open_window.py`、`tests/test_cursor.py` 的债务由 commit `2a9a725` 清理；`tests/test_preview.py` 的债务在本次深化编辑过程中由工具重排与 `ruff format` 一并清理，全项目 `ruff format --check` 通过。
- 领域模型：候选 1–5 均为模块内部/接缝层面的重构，未引入新的领域概念；候选 6 引入 **Monitor**（显示器）与 **Monitor table**（显示器表）两个术语，已补入 `GLOSSARY.md`。
