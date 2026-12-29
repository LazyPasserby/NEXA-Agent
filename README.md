# NEXA Agent

一个面向 Windows 11 的个人桌面语音助手：叫一声“猫河”，说出要求，它会控制电脑、回答问题；需要干活时把任务交给本机的 **DeepSeek Harness（DSH）Agent**，并把完整对话留在可以拖选、复制和搜索的记录窗里。

> 这是一个持续迭代的个人项目。界面与语音在 Windows 11 实机开发、测试；当前**不是一键安装包**，也没有内置模型、密钥或 DSH 运行时。想运行需要按下面的步骤准备依赖。

![NEXA Agent 猫河标准界面](docs/NEXA-Agent-猫河.png)

## 能做什么

- **语音唤醒与对话**：默认唤醒词“猫河”“猫河同学”；本地语音识别把话转成文字，再用语音回答。默认猫河音色由 Edge TTS 合成；离线时可走 Windows SAPI 备用发音。
- **真正操作电脑**：打开应用、网址或文件夹，查找网页，输入文字、按键、点击、滚动、聚焦窗口、截图、调音量、控制媒体、查询时间或系统状态、记便签；也支持更自由的对话。
- **连续交流**：助手反问后不用再喊唤醒词，可以直接接着回答；默认继续等 30 秒。回答完成或超时后回到待命。
- **任务执行中插话**：它在做事时也能喊“猫河”补充或修改要求，例如“猫河，顺便查一下明天天气”。插话通过真实的 DSH steer 进入**同一次运行**；它会在下一步看到，不等于立即停止当前工具。要马上中止，仍用停止任务按钮、Ctrl+Alt+Space 或双击鼠标中键。
- **完整的对话记录窗（新增）**：主 HUD 只保留精简的三行摘要；点顶部“记录”就能打开一个普通、可激活、可移动、可缩放的窗口，查看每一轮完整原文，鼠标拖选并复制。支持搜索、导出与清空，见下一节。
- **更紧凑的说话节奏（新增）**：猫河默认语速为 `+20%`，并自动缩短逗号、句号后的长静音；只裁静音，不改文字、不改人格。开发机同一句示例从约 7.5 秒缩短到约 4.9 秒。
- **可调外观**：透明玻璃 HUD、悬浮球模式、可拖动位置、界面大小与置顶等设置。

本次对话记录窗预览（合成对话示例）：

![NEXA 对话记录窗](docs/NEXA-对话记录.png)

## 对话记录窗怎么用

打开方式有三种：点完整面板顶部“记录”；在主面板或悬浮球上右键，选“打开对话记录”；或在系统托盘图标右键菜单里选它。

- **移动与缩放**：它有自己的标题栏和边框，不是底下那块透明 HUD。拖标题栏移动，拖边缘改变大小；位置、大小和“置顶”开关下次会记住。最小 460×320，默认 720×640。右上角关闭只隐藏窗口，不会删除记录。
- **看全原文**：每条按“你 / NEXA / 提示”分组，保留完整文字与原始换行、Markdown 符号；文字框本身是只读的，滚动条或滚轮查看旧消息。向上翻时新消息不会抢走滚动位置，底部会出现“有新内容↓”。
- **选取与复制**：按住鼠标左键拖选文字，Ctrl+C 或“复制选中”；Ctrl+A 全选，“复制全部”复制整份可读记录。右键还有“复制这条发言”。复制的是完整正文，不受 HUD 三行截断影响。
- **查找**：Ctrl+F 或点查找框，输入普通关键词，不区分大小写。所有命中浅黄高亮，当前命中橙色；显示“第 n/N 处”或“没有找到”，支持上一个 / 下一个回绕。
- **导出与清空**：“导出 TXT”写出带 UTF-8 BOM 的纯文本，Windows 记事本可直接打开；格式为“[月-日 时:分] 角色”加正文。“清空”会先确认，清空的是本机保存的全部历史。
- **记录范围**：最终走过的用户原话、NEXA 的最终答复和有意义的提示（如超时回待命、听写失败）会记录。成功送入的插话也算用户消息，并记一条“已转告”的提示；正在思考等临时占位、失败回执不写入。仅喊唤醒词但没有后续指令不算一轮对话。
- **只在本机**：默认保存到 `data/transcript.json`，UTF-8 JSON，最多保留最近 400 条，重启仍在。这个文件、日志和密钥都被 Git 忽略，**不会**随公开仓库上传。公开使用的一方也要把它当作含隐私的本地记录保管。

记录窗是普通 Tk 文本界面：纯文本而非浏览器，不渲染 Markdown 富文本、不显示图片，也没有云端同步。

## 语速和停顿怎么调

默认配置已经打开语速加快与静音裁剪。相关项在 `config.json` 的 `tts` 里：

```json
"maohe_edge": { "voice": "zh-CN-YunxiNeural", "rate": "+20%", "pitch": "-3Hz", "volume": "+0%" },
"pacing": { "enabled": true, "max_pause_ms": 240, "lead_ms": 90, "tail_ms": 180, "threshold": 0.03 }
```

- `maohe_edge.rate`：语速，越大越快，默认已设为 `+20%`。它主要让每个字读得更快，但不会自己消除标点后的长静音。
- `pacing.enabled`：是否裁短长静音，默认 `true`。
- `pacing.max_pause_ms`：句子中间允许保留的最长静音（毫秒），默认 `240`；想更紧凑可调到 `200`，太小会显得急促。
- `pacing.lead_ms` / `pacing.tail_ms`：开头、结尾最多保留多少静音，默认 `90` / `180` 毫秒。
- `pacing.threshold`：判断“有没有在说话”的相对音量线，通常不用改。

改完保存，**退出并重新启动 NEXA** 才生效。裁剪在最终语音生成后统一进行（RVC 音色也适用）；只压缩长的无声段，不动有声的字。某个音频处理失败会自动保留原音继续播放，不会因此没有声音。

## 环境与准备

开发和实测环境是 **Windows 11 + Python 3.13**。需要麦克风；有可用扬声器更好（也可看屏幕文字）。主要依赖见 [requirements.txt](requirements.txt)。

以下资源体积较大、带本机路径或许可限制，**不在仓库中**，需要自行准备：

| 资源 | 用途 | 放置与配置 |
| --- | --- | --- |
| SenseVoice 语音识别模型 | 把麦克风声音转成文字 | 将 `model.int8.onnx` 和 `tokens.txt` 放在 `models/sensevoice/`（由 sherpa-onnx 加载） |
| DeepSeek Harness 安装 | 复杂任务、Agent 工具、steer 插话 | 自行安装兼容的 DSH NEXT，创建并登录可用的 `headless` profile，然后改 `config.json` 的 DSH 路径 |
| DeepSeek API Key | DSH 对话/Agent 使用的大模型 | 写到本机 `.env`，不要提交；具体变量名见 `.env.example` |
| 初音/洛天依本地 RVC 音色 | 可选音色，需要较新显卡与单独环境 | 需要自己的 `rvc_venv`、模型权重与 `models/miku_rvc` 或 `models/luotianyi_rvc`；仓库只含调用代码 |

**只想先看界面或试猫河语音**：在配置里把 `dsh.enabled` 设为 false，就能用本地指令和界面；猫河的 Edge TTS 需要联网，断网会回退到系统 SAPI（`tts.fallback_sapi=true`）。初音/洛天依的本地 RVC 模型未附带，建议先保持 `active_voice: "maohe"`。**想用 DSH 大脑/插话**：必须另装 DSH 并把路径改成你机器上的真实位置。仓库里的 `dsh_steer_plugin.mjs` 只在运行时临时挂载，不需要复制进 DSH 安装目录。

## 从源码启动

在 PowerShell 中获取源码并进入仓库目录：

```powershell
git clone https://github.com/LazyPasserby/NEXA-Agent.git
cd NEXA-Agent

# 1. 创建并启用独立 Python 环境
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt

# 2. 准备本机配置（config.json 被 .gitignore 忽略，必须自己复制）
Copy-Item config.example.json config.json

# 3. 准备密钥模板，填入自己的值（不要把真实密钥发到聊天或提交）
Copy-Item .env.example .env
notepad .env

# 4. 下载并放置 SenseVoice 模型到 models\sensevoice\，然后启动
.\.venv\Scripts\python.exe main.py
```

若激活脚本被 PowerShell 策略拦住，可以不改系统策略，直接用 `.venv\Scripts\python.exe` 执行命令。后台启动向导用 `.venv\Scripts\pythonw.exe main.py`。

### 三张配置表要改什么

- **`dsh.runtime_exe`、`dsh.bin_js`、`dsh.install_dir`**：改成那台电脑上 DSH 的实际安装路径。`bin_js` 指向安装目录中实际的 `dsh\lib\bin*.js` 入口；`bin_js` 和运行时版本会随 DSH 更新变化，示例中的占位路径不能直接运行。`dsh.home` 是 NEXA 给 Agent 的 DSH_HOME；也可以改成你自己的绝对路径，首次用独立目录更安全。`dsh.workdir` 是 Agent 的工作目录，按需要改。
- **`tts.miku_rvc` / `tts.luotianyi_rvc`**：若不用本地 RVC，保持 `active_voice: "maohe"`，不必准备。想用则安装独立 RVC 环境、准备授权的声源权重，并修改模型名、`models_dir`、`python`、`device` 等。
- **音频设备与界面**：`mic_device`、`tts_output_device` 默认 null 自动选择；可在实际运行时选择设备。首次启动不需要手填窗口坐标，位置由程序自己保存。`auto_start` 示例为 false，不擅自在你的电脑上加开机启动项。

以上是第一次在 Windows 上从源码运行的步骤；后续直接激活环境并 `.\.venv\Scripts\python.exe main.py` 即可。所有命令和路径都可以按自己的环境调整。安装若报某个包没有适用 wheel 或版本不可用，先检查 Python 版本和 Windows 架构；这些锁版本是开发机实测值，不保证覆盖未来所有 Python/驱动组合。

## DSH 模式与安全边界

NEXA 不重新实现一个 Agent 引擎，而是把复杂任务交给 DSH。开发机验证过的方式是由 `dsh_agent.py` 启动 headless 模式，经本机回环地址的临时认证插件把插话交给同一次运行的 Agent。它**不会**用“取消任务再重新提问”冒充插话；临时 token、端点文件和插件参数都是每次运行独立生成，运行结束清理。DSH 的 `--patch` 挂载方式和 steer 能力需要兼容版本；如果那台机器的 DSH 不支持，可以关掉 `live_steering` 或不使用该功能，其余功能仍可独立使用。

**请特别留意：**

1. `config.example.json` 保留 `dsh.permission_mode: "danger-full-access"` 和 `approval_policy: "never"`，这样 Agent 才不被 NEXA 的进程参数挡住审批，能读写文件、跑命令。它是**强权限**的起点。不要无条件把付款、发消息、删除重要资料、卸载软件等不可逆操作交给语音助手。
2. NEXA 的本地快捷工具有一层硬规则（例如终端前台不模拟键盘、高风险按键或电源操作需要二次确认），但 **DSH 通过终端执行的操作不受这层硬规则约束**；DSH 提示词里的确认要求也不是系统级沙箱。即使说话插话或取消，已经做出的文件修改也不会自动撤销。
3. 不要把真实 API Key、登录凭据、私人对话和含个人信息的截图放进 Issues、README 或任何 Git 提交。仓库没有提供任何作者的真实密钥，也没有附带模型权重。请对克隆后的配置和数据目录进行自己的安全检查。
4. 这是本人项目，目前没有声明开源许可证。公开可见不等于自动授予任意再分发许可；如需复用代码，请先联系仓库所有者确认。

## 主要文件

| 文件 | 作用 |
| --- | --- |
| `main.py` | 控制器、唤醒/追问/插话状态、热键、托盘、麦克风与语音循环 |
| `ui.py`、`ui_assets.py`、`ui_text.py` | 透明玻璃 HUD 与悬浮球、交互命中、文字层 |
| `history_window.py` | 可激活、可移动缩放、可拖选复制的对话记录窗 |
| `transcript.py` | 本地记录、顺序、400 条上限、原子读写 |
| `dsh_agent.py`、`dsh_steer_plugin.mjs` | DSH 子进程、同一 session 续聊、真实 steer 通道 |
| `speech.py`、`wake.py`、`audio_guard.py` | 语音识别、唤醒与播放/录音保护 |
| `engine.py`、`llm.py`、`tools.py`、`personas.py`、`rules.py` | 对话路由、模型接口、本地工具、人格与提示词 |
| `miku_voice.py`、`miku_worker.py` | 可选 RVC 语音桥接 |
| `config.example.json`、`.env.example` | 脱敏模板，不是可直接带密钥运行的配置 |
| `tests/` | 130 项自动化单元/组件测试 |
| `docs/` | 挑过的界面预览；内部开发记录留在本机，不上传 |

更细的本机开发、部署、验收与回退记录在开发机的内部日志中，不随仓库发布。

## 测试与已知限制

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py" -q
```

开发机最近一次全量结果：**130 项通过**（`Ran 130 tests in 7.343s` / `OK`）。除原有的 122 项记录窗、插话、连续对话等测试外，新增 `tests/test_pacing.py` 8 项：验证长停顿被截到上限、短停顿和有声内容不变、首尾静音受限、缓存键随语速/停顿设置变化，以及真实合成的接入流程。真实 Tk 窗口还做过隔离的鼠标消息与剪贴板验证，并生成 720×640、460×320 预览检查布局。

但自动化测试不等同于你的电脑上的完整体验：**真人对着麦克风、在运行中的生产界面上完整点一遍的最终验收仍需实际使用确认**。同时注意：

- 没有云同步、多设备、账号系统或手机端；记录只保存在当前电脑。
- 语音理解受识别准确率、麦克风质量与环境噪声影响；云端 TTS/模型需要联网，离线能力有限。
- HUD 本身为了透明和不抢焦点，仍只显示精简摘要；阅读长文请用“记录”。
- 请仅在合法授权、尊重他人隐私与版权的前提下使用语音、模型与音色。
