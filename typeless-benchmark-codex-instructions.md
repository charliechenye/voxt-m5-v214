# Codex 实施指令：Typeless benchmark v2（安全隔离、正确性与精简）

## 0. 任务与不可变约束

在 Mac 本地 `~/code/voxt-m5-v214` 修改现有 E1 benchmark。源码以当前 checkout 为准；本设计已核对用户上传的 `voxt-m5-v214.zip`。如果本地文件已变化，先对照现有实现，不要覆盖用户修改。目标是 Typeless Part 6：同一台 Mac 上实时回放公开录音，测从结束录音快捷键到最终文字写入的用户等待时间及文字质量。不是优化 Typeless 模型，也不是重新开发通用 benchmark 框架。

- 只实现以下设计、编译、执行无真实听写的测试。不要启动真实 pilot/full benchmark，不要消耗 Typeless 配额，不要自动申请 Accessibility/Microphone 权限、改系统设置、改应用偏好、安装软件或使用 sudo。不要读取私人文件或扫描用户目录验证安全性；所有安全测试用合成 fixture。不要 commit/push，除非用户另行要求。
- 保留 `data/e1/aasr-test.jsonl` 原样（150 条，67 en / 83 zh；原顺序、样本 ID、语言、内容不变），数据集 `Andrew0425/AASR-Bench` revision `802577d4ee1424653b0152e9e37b7b4a1fa5efbf`。保留原始播放速度、声道处理、1.5s 前置静音、0.5s 后置静音、同一 MachClock 时间域。不要改变文本 normalization 或自动纠正文案。
- 失焦属于真实实验干扰：用户确认上次测试期间主动切换了界面。不能删除 `focus_lost` 判定，也不能据此判定 Typeless 不支持 fn。Hold/Toggle 必须由用户手动确认后明确配置，不可自动猜测、轮流尝试或 fallback。
- 不改变 Parts 1/2/3 原有 Voxt、VoiceInk、Wispr Flow、macOS Dictation 的实验行为；公共 Swift 变更采用显式严格模式或向后兼容的接口。不要重构 ASR、LLM、其他实验设置路径。已有 v1 数据不可自动删除、覆盖、伪造迁移或与 v2 混算。
- 标准库 + 现有 Swift 系统框架即可，不引入依赖、通用插件架构、权限 broker、多层 wrapper、复杂重试状态机。不要为了所谓健壮性添加没有明确失败场景的检查。必须修好下列确定问题，但不要自行扩大范围。

## 1. 独立 Typeless 入口与最小权限（P0）

新增 `code/e1/hardware/typeless.py` 作为 Part 6 唯一执行实现。它直接复用 `aasr_sample.py`、`score.py` 的纯数据函数、现有 Swift driver/sink 和 build.sh；不 import `m5.py`、`app_settings.py`、`run_cells.py` 或 Voxt settings/history/log 模块。不要复制 Swift playback、hotkey、MachClock 或 normalization 代码。只提取确实共享的小型纯函数，不为了复用抽象整个 runner。

原 `hardware/v214.py` CLI 在完整源码树中保持兼容：`prepare/pilot/llmcheck/run/pack W --part 6` 在进入任何 legacy prepare/run/pack/check 之前委托新入口；增加 `smoke` 对 Part 6 的分发，透传新入口明确支持的选项。移除旧 Part 6 plan generation（`OTHER` 里从 `wispr-flow` 继承的配置）及旧 Part 6 运行路径，不能保留两套可执行实现。必要时将 legacy import 延后，但不必重写其他部分。共享 `run_one()` 的 `finally` 内 `voxt_log()` 也改为仅 Voxt systems（`SETS[kind]`）调用，所有 `OTHER` 均不读 Voxt 日志。保留真正 Voxt 实验的日志能力。

Typeless 入口只允许下列实际访问：

- runner 源码、固定 sample manifest、指定工作目录内的实验数据，以及明确的 `/Applications/Typeless.app/Contents/Info.plist` 和该 plist 指定且位于 app bundle 内的 executable（版本/Build/hash）。验证 bundle ID 为 `now.typeless.desktop`；不要读取 Typeless 的账户、历史、preferences、词典数据库、缓存、日志。其他应用的文件一概不访问。
- CoreAudio 中指定 BlackHole 的输入/输出能力及绑定状态，最小化硬件/OS 元数据，自己的 Sink 文本框与 socket，指定快捷键的合成按键。禁止捕获麦克风、截屏、键盘监听、全局剪贴板读取、其他应用 UI 扫描、全系统进程采样。`list-devices` 可留作用户主动诊断，但 Part 6 自动日志/结果不得保存其他设备的名称、UID、序列号。
- `prepare` 只允许从固定 Hugging Face 数据集 HTTPS 下载公开 metadata/WAV；其他阶段 runner 不主动进行网络请求。Typeless 自身的云请求不在 runner 控制范围内，不拦截或抓包。无自动上传、遥测、远程代码下载执行、token 读取、默认 LLM endpoint。

Part 6 不调用 `configure/save_settings/reset_settings/restore_settings/voiceink_prefs/history/voxt_log/installed_revisions`。不传 `--mem-app/--mem-out/--mem-hz`，不构造 MemorySampler，不导出内存样本。可保留有意义的 thermal_state、low_power_mode。不要为了验证“其他程序是否运行”遍历系统进程；让操作者手动退出其他听写应用。

不主动 launch/quit/kill Typeless 或其他既有应用。Typeless 由用户启动、登录、设置；出现需要重置的错误时由用户手动退出重开。取消 Part 6 的 `quit_all()`、`osascript`、`pkill -f` 和 `open -b local.e1.sink`。Runner 只启动、清理自己创建的 E1 Sink/driver 进程，用 `subprocess.Popen` 持有子进程 handle；优先直接启动指定 app bundle 内的 Sink executable，验证正常激活和 IPC 握手。若直接启动不适用，报告具体原因，不用全局进程匹配作为 fallback。清理先请求自己的 Sink 正常退出，超时只 terminate 自己的子进程；Ctrl-C/SIGTERM 先安全停止 driver，再清理 Sink。不要用 killall/pkill，也不要关闭所有同名 Sink。

## 2. 文件、下载、IPC 和分发边界（P0）

### 工作目录与分发

- 用户给定 `W` 是唯一实验工作区。沿用 `W/audio` 中已有的公开缓存（每次验证），新协议的 plan、配置、pilot、run、zip 全部写入 `W/v2/`。不读旧 v1 的结果/Voxt 日志，不自动迁移；不修改旧 pilot/main/zip。新建目录 0700、文件 0600，runner 设置 umask 077。已存在的工作目录检查 owner/type/权限，不是私有目录则报出手动处理建议；不得递归 chmod 用户目录。所有生成的文件/目录拒绝工作区内部的符号链接及越界目标；工作区显式选择后以解析后的 root 为边界。避免原地覆盖正在跑的实验，使用独占运行锁（标准库 flock 即可），不留常驻进程。
- 新增一个小型 source-only 分发脚本或 build target，明确 allowlist：README、`hardware/typeless.py`、`aasr_sample.py`、`score.py`/`hanzi.py`（及实际用到的纯 helper）、`build.sh`、必要 Swift sources、固定样本 manifest、必要的本地测试文件。分发包不包括 legacy Voxt runner/settings 模块、long dictation、build/、Mach-O、pyc、`__pycache__`、`.DS_Store`、`__MACOSX`、音频、已有结果、日志、环境配置、密钥。不要 zip 整个目录。完整源码树的 v214 兼容入口不要求放入独立包，独立包 README 使用 `hardware/typeless.py`。
- Part 6 使用本地源码 clean build（例如独立 `build/typeless` 目录；保留原 build 默认输出供其他 parts 使用），不执行 ZIP 附带旧 binaries/pyc。对已存在的 build 路径不要沿 symlink 删除，优先构建到新目录并原子替换自己生成的产物。Python 文档用 `python3 -B`；独立包不携带缓存（`-B` 单独不能阻止读取已有 pyc）。不需要重写 macOS 27 deprecated API；目前它们只是 warnings。保留现有 VFS overlay workaround，不能改 toolchain 文件。

### 下载修复：`aasr_sample.py`

- 固定 sample 的 150 条 `audio` 实际都符合 `audio/<filename>.wav`，可用明确语法校验。对远程 metadata 的所有将使用的 audio 路径统一校验：只能是 `audio/` 下安全单文件 WAV 名，拒绝 `..`、绝对路径、反斜杠、URL query/fragment、控制字符、编码路径穿越、非 WAV、重复 ID/path。先验证所有待下载项再提交并发任务。metadata 的 id/audio/language/scene/voice_id 与固定 sample 逐项核对，不允许远程 metadata 静默替换样本。
- 对所有 metadata、WAV、manifest、临时文件统一使用受限根目录及路径验证；拒绝 symlink 组件及非普通文件。下载用目标同目录的独占临时文件，校验 SHA256 后 `os.replace`，失败只清理本次创建的临时文件，不 unlink 任意缓存文件（缓存损坏则明确报错或重新下载到安全临时文件替换）。现有缓存也重新校验；不要相信仅仅“文件存在”。限制下载大小（WAV 每个 128 MiB、metadata 每个 128 MiB 足够；超过直接报错），校验 WAV 头及有限、正数的 duration，避免损坏文件导致无限循环/异常分配。
- Part 6 固定官方 `https://huggingface.co` origin/revision，不隐式使用 `HF_ENDPOINT`，不发送 Authorization/用户凭证；允许官方请求的正常 HTTPS CDN 重定向，禁止重定向降级成 HTTP 或 file 等非 HTTPS 协议。不要自动切换第三方 mirror。其他 parts 可保留原来显式 mirror 的兼容行为。校验和与 metadata 来源相同，仅代表传输/内容一致性，不能宣称为独立签名验证。记录 sample/metadata/checksums/每条 WAV 的 hash。

### IPC：`Sources/Sink/main.swift`, `Sources/Common/JSONLines.swift`, `UnixSocket.swift`, `SinkLink.swift`

- 每个 cell/session 创建短的、不可预测的、权限 0700 的私有临时目录（在 macOS `sockaddr_un.sun_path` 103-byte 限制内），其中创建唯一 socket；socket chmod 0600，检查同 UID peer（`getpeereid`），不使用 `~/.e1-sink.sock`。不 unlink 其他进程的 socket。握手确认是本次启动的 PID。正常退出/异常清理只删除本次创建的 socket/目录。私有目录提供用户间隔离，不声称能防住相同 UID 的恶意程序。
- 严格模式只保留 `ping/clear/mark/status/focus/quit`，其中 focus 只能初始化使用，status 只返回本窗口/文本框焦点布尔值；移除/禁用 `type/text` 命令（测试注入如确有需要，用单独 fixture，不开放给真实 runner）。限制 IPC 行长度并设置合理 socket 读写超时（例如 2s），避免挂死；限制 label 为受控的样本 ID/标记，拒绝 newline 注入。非严格 legacy 模式兼容已有用途。
- `LineAppender` 新文件默认 0600，在严格模式对文件类型/路径作基本检查，不通过符号链接写入；不要让 LaunchServices 的默认 umask 破坏权限。只监听本 Sink 的文本变化，不接触其他窗口或全局剪贴板。可保留本地原始文本事件以排错，但结果导出不包含这些原始日志。

## 3. Setup、操作界面与快捷键安全（P0/P1）

新增/保留以下 CLI（所有失败返回非零，简洁打印实际原因）：

```bash
cd "$HOME/code/voxt-m5-v214/code/e1"
export W6="$HOME/code/typeless-run"
# 操作者先手动确认真实 Typeless 的快捷键模式；这里只是 hold 示例。
python3 -B hardware/v214.py prepare "$W6" --part 6 --key fn --trigger hold
caffeinate -dimsu python3 -B hardware/v214.py smoke "$W6" --part 6 --lang en
caffeinate -dimsu python3 -B hardware/v214.py pilot "$W6" --part 6
python3 -B hardware/v214.py llmcheck "$W6" --part 6
caffeinate -dimsu python3 -B hardware/v214.py run "$W6" --part 6 --confirm-pilot
python3 -B hardware/v214.py pack "$W6" --part 6
```

独立 source 包用 `hardware/typeless.py ACTION W`（不需要 `--part 6`），同一实现。prepare 第一次必须显式选择 key/trigger；后续无参数读取已固定配置，不静默改动。只允许 `fn/right_option/right_command/right_control` 与 `hold/toggle`（toggle 固定 presses=1，press-ms=40；若用户需要其他触发键，报告而非尝试任意 keycode/chord）。保留原来的 stop key-up 时间定义；不继承 Wispr Flow 配置。设置、样本或协议变化使用新实验目录，绝不复用旧 pilot/main。

- prepare 先检查 App/Info.plist/bundle/executable、编译、BlackHole 双向通道且默认输入为 BlackHole、Accessibility post-event preflight，再下载数据。新增 Swift `preflight` 子命令（不发键、不打开麦克风、不请求权限），调用 `CGPreflightPostEventAccess` 和 BlackHole 检查，给出明确错误及设置位置。检查不能证明 Typeless 自身的麦克风权限或响应合成事件，README 明确由操作者手动验证。不要写 TCC、defaults 或自动切换系统输入/输出。用 `AudioPlayer.boundDevice()` 在 engine.start 后、schedule 前验证实际输出仍绑定 BlackHole，不得在失败时回退扬声器。
- 启动 Sink 后检查 ping、窗口和文本框焦点。只允许初始激活本次自己的 Sink，失败即停止，不反复抢焦点。每次录音开始前、播放中、结束快捷键前及等待最终输出时监控焦点与 BlackHole 默认输入/绑定。`windowDidResignKey`/`applicationDidResignActive` 记事件；用 `status` 检查实际 first responder。不得读其他 app 名称/窗口标题/内容。播放中使用 `AudioPlayer.play` 的可选检查回调：在原 completion semaphore 上以短间隔（例如 50ms）等待并检查 Sink 事件，不再整段阻塞后才发现失焦；设备检查可在段边界及监听设备变更实现，不必每 50ms 枚举所有设备。保持实际播放调度不变。
- 在 strict 模式发现失焦或设备路由异常立即停止音频、释放本脚本已经按下的键（仅 release，不发送新的 key-down）、记录中止原因并结束 cell。Toggle 录音如可能仍打开，不向已经失焦的窗口发送第二次 tap；提示操作者手动停止/重启 Typeless。原 `stopOpenDictation()` 不得在失焦时盲目发送 stop。禁止自动重聚焦并继续请求。Ctrl-C/SIGTERM 同样释放按键、停止播放、清理自己的进程；确保不会把用户物理按住的其他键当成自己的键释放。SIGKILL 无法保证清理，README 明确这一限制。焦点检查和全局按键之间仍存在 OS 调度竞态，不能宣称绝对不可能误触。
- 退出码固定：0=本次请求均达到对应阶段完成条件；1=初始化/配置/不可恢复错误；2=driver fault；3=操作干扰/失焦/路由中止；4=测量阶段产品无输出/未稳定（warm-up/pilot/full 均停止当前 session）；130=用户中止。将结果写入本次 attempt 目录，terminal 打印具体 driver 错误/日志路径，不只打印 code。Part 6 删除 `MAX_RESUMES` 自动重试；一次失败即停，不开启下一 cell。Legacy 路径至少不对 exit 1 盲目恢复（不改变其对 exit 2 的已有有限恢复行为）。

## 4. Pilot、隔离与恢复协议（P1）

- 从同一固定 revision 的公开 metadata 确定性选取每语言 8 条非正式样本：3 warm-up、5 pilot；按 scene round-robin，组内按 source_record_id 的 SHA256 排序，排除正式 150 条的所有 ID/path，pilot 与 warm-up 互不重叠。不改正式 test sample。记录这 16 条清单、SHA、时长、场景。尽可能覆盖不同场景，按实际时长报告覆盖情况，不为了凑长度引入新数据集。smoke 使用该语言已下载的最短 pilot clip，仅测 1 次、无 warm-up、15s stop 后 deadline、3s settle；smoke 不作为正式数据或 pilot PASS，可重复执行用于排错。
- 每次正式 cell 和 pilot cell 先运行 3 条独立 warm-up。Pilot 两个语言都测（5 en + 5 zh），不再只执行 `cells_of` 的首个英文 cell。warm-up 任一无文字、超时、失焦、driver fault 或污染立即停止，禁止进入正式/pilot scored 样本。不得把 3 次 warm-up 当作 3 次成功听写。
- 同一个 cell/session 的 warm-up + scored segments 使用同一个 driver 与 Sink、一个连续事件流。为 Driver 增加可选严格模式以及 warm-up count/phase 入口即可；Python 生成这次 session 的 manifest（warm-up 在前，未处理的 scored IDs 在后），给每个 attempt 写独立文件，不重用旧 append 文件。每个 session UUID，row 带 `session_id/run_id/phase/id/attempt`；phase 不得靠重复 ID 猜测。对于 pilot，新的执行生成新 attempt，不删旧目录；`llmcheck` 检查明确的最新完整 pilot，而不是拼凑多个历史部分。
- 在 warm-up/scored 和普通相邻请求之间保留事件读取 cursor，记录 clear 前的 late text、clear 后至 keydown 的变化。`LineTail` 现有实现从 EOF 开始，跨 driver 重启会丢掉历史事件；严格模式禁止在一个活跃 Sink 上重启 Driver 继续测量。切换 cell 或 resume 前必须新建 Sink、操作者确认没有遗留录音/输出；发生失败须用户手动重启 Typeless，不能将未知状态下的输出归给下一条。
- `empty/timeout` 不再允许直接开始下一请求，保留失败行并结束 session。对 late write 或非预期 focus 事件，明确标记受影响的前后行 contaminated/invalid，不能把晚到文字算作新请求成功。发现 late write 及时中止；无法确认文字归属时保守标记，不能靠语言匹配就认定是当前录音。黑盒没有 request ID，无法完全证明不存在晚到输出，因此保留质量审查和有限观察窗说明。
- 正式 run 在出现空输出/超时/操作干扰后需要显式 `--resume` 并手动重置 Typeless（不要自动 retry）。对于实际已测且没有操作/driver 污染的产品 `empty/timeout`，它就是失败 outcome，保留在分母，resume 只测其余未尝试样本；不得重测取最快/最佳。`driver_fault/contaminated/operator_abort` 是无效实验 attempt，保留记录，允许在新 session 重测该 ID；记录所有尝试并在最终报告披露无效/重测次数。若后续检测出前一行 contaminated，不能保留为有效成功。一个 ID 最终只能对应一个有效产品 outcome；重复有效 outcome 报错而非 last-one-wins。
- `llmcheck`（兼容命令名，文档称 pilot validation）要求恰好 5 个预期 ID/语言、所有 warm-up 已通过、没有缺失/额外/重复/driver fault/dry_run/焦点污染，所有 pilot 输出非空且时间字段/观察窗正确。英文无明显语言错位、中文包含合理中文作为提示检查（混合语言按 manifest 处理，不能用 Han regex 当质量证明）。输出 pilot 文本及对应公开参考供人工核对；不以任意 WER 门槛强制通过，也不上传 LLM 打分。`llmcheck` 返回 0/1，不能只打印 NOT OK。`run --confirm-pilot` 要求匹配当前配置的完整 PASS 及用户确认已核对内容。若没有 PASS、版本/配置变化、pilot 出现 late rewrite 风险，禁止 full run。不要因为脚本跑完 150 条就显示“成功率 100%”。

## 5. 时间测量与统计正确性（P1）

### Driver

- 保留实际发送结束键后的 `t_stop`（hold 为 key-up，toggle 为最后一次 key-up），保留 `t_end_keydown`，不得把轮询发现文字时刻作为输出时刻；所有文字时间用 Sink 实际 `NSTextStorage` 事件的 `mach_continuous_time` 纳秒。记录 `t_keydown/t_clear/t_audio_start/t_audio_end/t_stop/t_end_keydown/t_first/t_last/observe_end/deadline`、变化次数、状态、run/session ID、focus、late flags、padded/original duration。原 `t_audio_start` 是 scheduled playback start，`t_audio_end` 是整个 padded buffer 的 played-back callback；新增 `t_content_end_est` = scheduled start + (实际 pre-padding frames + WAV frames)/sample rate，明确它是估计的原始 clip 末尾，不是精准用户语音结束时间。不要将其伪装成 VAD timestamp。
- `waitForSettle` 基准定义为 `max(t_last, t_stop) + settle_s`。只有非空输出且完整满足 settle 条件才是 complete；到 deadline 未满足为 timeout，有无文字分别记录。无文字为 empty。现有 2s `stillWritingSeconds` 判定可能与 3s settle 不一致，strict 模式统一使用实际配置的 settle 条件。保留现有 legacy 语义/协议，不能静默修改历史数据解释。只在明确的观测边界后读取/确认 final snapshot；任何 mark 后已看到的 late mutation 不可丢弃。保留真实 timestamp，不把 settle 时间算进 latency。
- 正式默认 settle 3s、deadline 原语义 60s + WAV duration after stop。Pilot 固定使用 15s settle，并且基于记录的完整事件序列重放 3/5/10/15s settle 算法（包含 stop 约束），检查短窗口得到的文本及最后一次 mutation 是否与 15s 观察相同；如果存在差异/晚写，pilot gate FAIL 并列出样本及实际延迟，交给用户决定是否统一延长各产品的协议。不可自动改变 Typeless 正式 settle 或只为它用特殊参数。15s 校准仍是有限观察，不代表服务一定不会再输出。
- 允许在 stop 之前完成的有效 streaming 输出：`early_output = t_last < t_stop` 是标签不是失败。只有通过相同的输出、归属、完整观察、无操作污染校验，才能进入 timing。对原始音频结束估计之前就不再更新的结果额外加 `pre_content_end_output` 审查标记，不自动认定语义完整；通过参考和统一质量评分评估，保留所有证据。不能简单地删掉所有 early，或把所有 early 无条件视为正确。

### Scoring：`score.py` 与新入口

在共享 `score.py` 增加明确的 v2 scoring 路径/函数，复用已有 normalization、compare/Score；不要复制整套文字评分，也不要 silently 改变旧 `outcome()`/legacy CLI 的报告。v2 summary、llmcheck、pack 共用同一套 v2 attempt 分类函数；不要实现三套成功标准。对有效完整输出按同一个 ID 计算：

- `signed_final_ms = (t_last - t_stop)/1e6`，`wait_final_ms = max(0, signed_final_ms)`；first-text 同理；`content_end_to_final_est_ms` 单独报告。允许 signed negative，正式用户等待指标不能为负。
- 每语言及 pooled：有效成功数、产品 empty/timeout 数、无效测量数/原因、重测次数、缺失数、expected count、成功率（成功/已有效测量）、完整 run 的成功率（成功/150）、P50/P95（固定定义：P50 median、P95 nearest-rank）、first/final latency、early count。无有效样本输出 null/-，不能输出 0ms 或宣称快。完整输出的延迟是条件分布；同时公布失败率，不能用失败样本伪造延迟。另报成功交付样本的 normalization 后 WER/CER，以及对已有效测量但空输出按空 hypothesis 计错误的 coverage-aware 指标；timeout 的 partial 单独标记，不混成完整质量。操作干扰/driver fault 不作为产品错误，报告缺失和无效覆盖。中文/英文分别评分，不把中英文 token error 都称 WER。写作质量是后续独立评分，不用 normalization WER/CER 代替。
- 配对比较按固定 source_record_id 对齐，只在共同有效成功 ID 上比较延迟，明确样本数和原始全体成功率；两侧 stop 定义/padding/观察窗不同要报告不可直接比较。可以实现一个接受两个 v2 报告的纯函数和 fixture 验证，不需要在本机读之前 Voxt 结果或做真实跨产品分析。v1 early/late/原始事件不足的样本不能自动升级为 v2；历史资料是否能重算，由用户后续决定。

## 6. Provenance、打包与 README（P1）

- `W/v2/plan.json` 是受限数据配置，而不是通用可执行 plan：不接受自定义 binary、app 路径、DB、LLM endpoint、shell command、任意 manifest 路径。由代码固定 app/driver/sink/sample，只允许规定的 key/trigger、语言和必要协议字段。prepare、pilot、run、resume、pack 都验证同一 schema_version/protocol_version、固定样本和数据 hash、runner 源码/driver/sink binary hash、Typeless bundle/version/build/executable hash、硬件/OS 及明确的配置（key、trigger、press 参数、silence、settle、deadline、mem off）。不要只在 `finished_ids` 命中后直接跳过而不验证。变更即拒绝混跑并提示新工作目录。不要把日期/thermal 这种动态信息当作静态 fingerprint；作为每次 session 观测记录。不要自行读取 Typeless 设置：README 明示账号计划、语言、输入、个性化开关、网络类型/VPN、粗略地区由操作者声明，保存小型枚举/布尔字段；不知道的写 unknown，不能伪造。
- Part 6 继续产生本地 `W/v2/other-apps-part6-results.zip`，不上传。要求有效 outcome 集合覆盖固定 150 条且没有重复/额外 ID/dry_run/协议混杂。产品失败行可以合法打包并如实报告；未完成或 invalid 未重测的 run 不打成正式包（仍保留本地诊断结果）。不得覆盖已有 zip，明确报错或生成明确的新包。打印 zip 内容和 coverage，提醒用户打开检查再分享。
- 导出按字段 allowlist、由结构化记录重新生成，禁止递归打包工作目录。允许：脱敏环境（Mac model/chip/memory/macOS/build；不含机器名中个人信息）、协议和数据 hash、Typeless version/build/hash（不含安装路径）、手工声明的受限配置、两个语言的每条结果（ID/source_record_id/lang、合法完整或部分公开测试文字、状态/flags、run/session/attempt、上述时间戳/次数/时长）、统计报告、coverage，以及按 session/attempt 对齐的净化 timing-only event trail（event type、timestamp、序号、text length/焦点；不含原始 text snapshots）。如需验证 calibration 输出比较，导出结构化布尔结果/差异时间，不导出中间原文。raw Sink/driver/meta/log、argv、绝对路径、设备 UID、PID、其他进程信息、完整设置、历史记录、录音、Voxt 日志/DB/模型缓存、env vars、用户输入都不进入结果包。对 contaminated/operator_abort/driver_fault 的尝试，默认只导出安全的诊断类型和计数，不导出它的文字，也不导出未经净化的异常字符串（可能包含路径）。
- 注意：Sink 不能可靠地区分用户手动在自己文本框输入的文字与 Typeless 插入文字；合法的 Typeless 文本也可能包含意外私人内容。README 不可保证“完全没有个人信息”；明确要求运行时不要使用电脑、使用空白专用 Sink，分享前人工检查最终文字/包。原始文本日志留在本地私有目录；不自动读取 Typeless History 或清理其历史。用户自己决定何时删自己的实验目录/撤销 Terminal 权限/切回真实麦克风。
- README 重写为简洁的：手动设置（Typeless 登录、Pro、快捷键模式确认、系统 fn Do Nothing、麦克风选 BlackHole、仅原生 Terminal 授权、退出其他听写软件、勿使用电脑）→ prepare → 单条 smoke → 双语 pilot → llmcheck 与人工核对 → run → pack。失败提示能直接定位到本次日志；命令用 `&&`，不要用 `rm -rf "$W/pilot"` 作为默认恢复指令。说明真实 full 所需时长取决于产品/观察窗口，不承诺固定时间；提醒 Typeless 本身可能上传测试音频/上下文，这不是 runner 的数据泄露保证。AASR-Bench 的代码注释注明数据集未附 license；本次不重新分发录音，论文使用/分享权限由研究者另行核实，不宣称已获许可。

## 7. 只写必要的测试，Codex 不做真实实验

使用 Python `unittest`/现有测试框架及临时目录、fake driver/sink、合成公开文本 fixture。不引入新的测试依赖。重点覆盖真实边界与故障，不写每个 getter 的测试，不用大量 mock 重复同一分支。至少实现以下行为测试（可以合并参数化）：

1. **Part 6 隔离 + 路径/打包**：prepare/pilot/check/run/pack dry fixture 的 allowed IO/命令检查；将 legacy Voxt 操作 stub 为调用即失败，证明没有调用；无 MemorySampler、无 pkill/osascript、无自动外部网络。恶意 metadata/path（`../`、绝对路径、symlink、远程与 pinned sample 不符）必须在 download/write 前拒绝，checksum mismatch 不破坏原文件；结果 zip 字段白名单，放入合成 secret/log/argv/path/污染文字，验证未导出。源码包检查 entries 不含 build/pyc/legacy 私人相关功能文件。
2. **Preflight 和失败传播**：BlackHole/权限缺失在下载或发键之前报错；driver exit 1 无重复尝试；warm-up empty/timeout 后不进入正式段；llmcheck 缺文件/少 ID/重复/dry_run/失焦均非零；完整双语 fixture PASS；run 未通过 gate 不启动。
3. **焦点/生命周期**：用可控假事件流验证开始前、播放中、等待输出时 focus loss 都中止，释放已持有键、不发新 toggle tap、不开始下一段、不关无关进程；Ctrl-C cleanup；socket 不共享/权限正确；driver 有界等待。Swift 可用测试 Sink/注入的事件与 fake key poster，不发送真实系统按键，不增加 production test IPC 命令。不能无真实 UI 自动验证的部分列为 manual acceptance，不要伪造 PASS。
4. **时间与污染**：stop 前合法输出产生 0 wait 和负 signed；last after stop 计算正确且不包含 settle；末尾 3 秒后又更新能被 15s 校准发现；未满足 settle 的有文字 deadline 为 timeout；empty/timeout 后不进入下一条；late clear/key-down 污染前后；跨 warm-up/scored、跨 session/重启不误归属；手工 resume 保留产品失败，只重测无效 ID；拒绝重复有效行。P95/分母/paired ID/零成功样本用小 fixture 验证。
5. **数据与复现**：固定正式 sample 67+83、顺序和 SHA 不变，16 条 pilot/warmup 独立且确定性；变更 app hash、runner/protocol、sample、key/trigger 时拒绝 resume/pack。legacy Parts 1/2/3 的 plan 构造、原 scoring 结果及 Swift CLI 参数默认行为保持兼容（fixture 即可，不触碰真实 Voxt 设置）。

验证：`python3 -B -m unittest ...`，Python syntax check，Mac 上 `bash build.sh` 对 legacy 和新 target 编译，检查 source-only ZIP 清单。不要用真实 TCC preflight 授权、不要发 fn、不要打开实际 Typeless、不跑 smoke/pilot。若 build/fixture 受限，报告真实错误，不绕过。

最终交付：

- 列出修改的文件和关键函数、删掉的越界行为、与旧协议兼容性及 v2 的明确变化；`git diff --stat`（无 Git 则列实际文件）及精简说明。报告测试命令、实际 PASS/FAIL，不用“预期通过”冒充执行结果。
- 给出完整 Mac 操作命令及实际输出路径。明确哪些是自动验证、哪些仍需用户手动验证（Typeless 实际 shortcut 支持、音频识别、焦点行为、云端延迟、3/15s 校准、旧数据是否可比较）。
- 遇到设计冲突或运行环境无法实现的事项，停止该项并报告，不自行新增权限、扩大访问范围、自动改变测试协议或声称完成。其他可独立实现项继续完成。
