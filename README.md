<h1 align="center">video-digest</h1>

<p align="center"><strong>让 AI Agent 读懂视频和图文笔记</strong></p>

<p align="center">贴一个链接，拿回带时间戳的转写、关键帧和笔记图片，由你的 Agent 总结、提炼、写成文档。</p>

<p align="center">
  <img src="https://img.shields.io/badge/Agent_Skill-SKILL.md-blue" alt="Agent Skill">
  <img src="https://img.shields.io/badge/Python-3.13-green" alt="Python 3.13">
  <img src="https://img.shields.io/badge/LLM_API_key-不需要-brightgreen" alt="不需要 LLM API key">
</p>

<p align="center">
  <a href="#快速开始">快速开始</a> · <a href="#支持的平台">支持的平台</a> · <a href="#常见问题">常见问题</a>
</p>

---

## 为什么需要它

能读网页、写代码的 Agent，遇到视频链接往往只能看到标题。内容在声音和画面里，图文笔记的内容则在图片里。

video-digest 是一个 [Agent Skill](https://agentskills.io)：一份 `SKILL.md` 说明加一个 Python 脚本。脚本负责把内容取下来，理解和写作交给调用它的 Agent，所以**不绑定某一家模型，也不需要额外的 LLM API key**。

## 装好之后可以这么说

- "这个视频讲了什么？列出要点和提到的产品"
- "评价类视频：按方面整理优缺点，每条附原话"
- "这条小红书笔记的图里写了什么？"
- "把这门 B站课程的第 1 到 5 集整理成能通读的教案"

## 支持的平台

| 来源 | 能拿到什么 | 需要什么 | 状态 |
| --- | --- | --- | --- |
| YouTube | 元数据、章节、字幕或语音识别、关键帧 | 无 | 可用 |
| 本地音视频文件 | 语音识别、关键帧 | 无 | 可用 |
| 小红书 | 标题、正文、标签、互动数、图片；视频笔记可转写 | 无（只读公开页面） | 可用，测试样本少 |
| B站 | 字幕，按分P生成讲稿文件 | [opencli](https://github.com/jackwener/opencli)，Chrome 里已登录 B站 | 可用；无字幕视频不支持 |
| X（Twitter） | 公开视频 | 无 | 实验性，未用真实视频推文测过 |

抖音、TikTok 不直接读取：在 App 里保存视频，把文件路径交给 Agent。

## 快速开始

**让 Agent 自己装**：把这句话发给它。

```text
帮我安装这个 skill：https://github.com/kirkland86/video-digest
```

**手动安装**：

1. 装好 Python 3.13 和 [yt-dlp](https://github.com/yt-dlp/yt-dlp)。

2. 下载仓库：

```bash
git clone https://github.com/kirkland86/video-digest.git ~/video-digest
```

3. 建运行环境：

```bash
python3.13 -m venv ~/.cache/video-digest-venv
```

```bash
~/.cache/video-digest-venv/bin/pip install faster-whisper "av<17" imageio-ffmpeg requests
```

4. 把 `video-digest/` 目录链接到你的 Agent 读取 skill 的位置。以 Claude Code 为例：

```bash
mkdir -p ~/.claude/skills && ln -s ~/video-digest/video-digest ~/.claude/skills/video-digest
```

其他 Agent 换成对应目录（路径来自 [vercel-labs/skills](https://github.com/vercel-labs/skills/blob/main/docs/agents.md)）：

| Agent | 全局 skill 目录 |
| --- | --- |
| Claude Code | `~/.claude/skills/` |
| Codex | `~/.agents/skills/` |
| Cursor | `~/.cursor/skills/` |
| Gemini CLI | `~/.gemini/skills/` |
| OpenCode | `~/.config/opencode/skills/` |

Agent 需要能执行命令和联网；看关键帧和笔记图片还需要模型支持读图。**目前只在 macOS 上的 Claude Code 里实测过**，其他 Agent 欢迎反馈。

## 工作方式

```mermaid
flowchart LR
  A[链接或本地文件] --> B[digest.py]
  B --> C[元数据、转写、关键帧、图片]
  C --> D[Agent 按 SKILL.md 提炼]
  D --> E[总结、教案、笔记]
```

转写按这个顺序取：人工字幕，自动字幕，本地 Whisper 语音识别。某一步没成功会在输出里标 `⚠` 和原因。

除了总结，`SKILL.md` 还定义了几个进阶流程，由 Agent 按说明完成：

- **课程转教案**：按知识结构重写字幕，开头放流程总结和章节跳转
- **写进飞书**：配合 [larksuite/cli](https://github.com/larksuite/cli)
- **个人知识库**：经你同意后整理进 Markdown 笔记库

## 直接用命令行

```bash
~/.cache/video-digest-venv/bin/python ~/video-digest/video-digest/scripts/digest.py fetch "<链接或整段分享文字>"
```

| 参数 | 作用 |
| --- | --- |
| `--frames 6` | 同时抽 6 张关键帧 |
| `--asr off` | 没有字幕时不做语音识别 |
| `--parts 1-5` | B站取第 1 到 5 个分P（一次最多 20 个） |
| `--format json` | 输出 JSON |

检查一句引用是否真的出现在转写里：

```bash
~/.cache/video-digest-venv/bin/python ~/video-digest/video-digest/scripts/digest.py verify <video_id> "原话"
```

## 隐私与安全

- 脚本不调用任何 LLM。内容给到哪个模型，取决于你用的 Agent。
- 除 B站外默认不使用任何登录态。B站字幕借用你自己 Chrome 里的登录，登录由你本人完成，工具不接触密码。
- 只读，不点赞、不关注、不发布。遇到验证码或风控就停止，不绕过。
- 缓存和下载的文件都在本机：`~/.cache/video-digest/`，B站讲稿在 `~/Desktop/视频讲稿/`。

请只用于个人学习和研究。内容版权归原作者；自动读取可能不符合部分平台的服务条款，使用前请自行确认。

## 常见问题

**第一次运行很慢？** 没有字幕时要下载 Whisper 模型（small 约 460MB）。

**安装 `av` 报错？** 用 Python 3.13，并保持 `av<17`。

**专有名词识别错了？** 语音识别和自动字幕都常见，让 Agent 结合上下文纠正，并以原视频为准。

**突然读不到了？** 平台页面和接口会改版，欢迎提 issue。
