# video-digest-skill

一个给 Claude 用的 skill：给它视频链接、笔记链接或本地音视频文件，它把内容读出来，再由 Claude 整理成总结或可通读的教案。

脚本只负责取数据，**不调用任何大模型**，所以不需要额外的 API key。

## 能做什么

### 脚本自动完成（`video-digest/scripts/digest.py`）

| 来源 | 能拿到什么 | 测试情况 |
| --- | --- | --- |
| YouTube | 元数据、章节、带时间戳的字幕或语音识别、关键帧 | 测通 |
| B站 | 字幕，按分P生成原样讲稿 | 测过多分P合集；单P、b23.tv 短链、无字幕视频没测过 |
| 小红书 | 标题、正文、标签、互动数、图片；视频笔记可转写 | 图文、视频各测过一条 |
| 本地音视频 | 语音识别、抽帧 | 测通 |
| X（Twitter） | 公开视频 | 没有用真实视频推文测过 |

另有 `verify` 命令，检查引用的原话是否真的出现在转写里。

抖音、TikTok 不直接读取；在 App 里保存到本地后，按本地文件处理。

### Claude 按 [SKILL.md](video-digest/SKILL.md) 完成（没有写进脚本）

- 提炼要点、提到的商品、"方面 + 情感 + 原话"
- 把 B站课程字幕重写成教案，开头放闭环总结（流程图 + 章节跳转）
- 按字幕时间戳到画面截帧，把代码录进文档
- 通过飞书官方 CLI 写进飞书文档
- 经用户同意后并入个人 Markdown 知识库

这一层依赖模型按说明执行，结果不像脚本那样每次一致。

## 安装

需要 Python 3.13 和系统里的 `yt-dlp`。

```bash
python3.13 -m venv ~/.cache/video-digest-venv
```

```bash
~/.cache/video-digest-venv/bin/pip install faster-whisper "av<17" imageio-ffmpeg requests
```

把 skill 链接到 Claude Code 的目录（在仓库根目录运行）：

```bash
ln -s "$PWD/video-digest" ~/.claude/skills/video-digest
```

`av` 必须小于 17，新版和 faster-whisper 不兼容；Python 3.14 下 `av` 编译不过。

可选依赖：

- **B站**：需要 `opencli`（命令行驱动 Chrome 的工具）及其浏览器扩展，并在 Chrome 里自己登录 B站。
- **飞书**：[larksuite/cli](https://github.com/larksuite/cli)。

本机路径、账号配置等写在 `video-digest/local.md`（可选，不进 git）。

## 用法

在 Claude 对话里直接贴链接即可。也可以单独跑脚本：

```bash
~/.cache/video-digest-venv/bin/python video-digest/scripts/digest.py fetch "<链接或分享文字>"
```

常用参数：

- `--frames 6`：同时抽 6 张关键帧
- `--asr off`：没有字幕时不做语音识别
- `--parts 1-5`：B站取第 1 到 5 个分P（一次最多 20 个）

校验原话：

```bash
~/.cache/video-digest-venv/bin/python video-digest/scripts/digest.py verify <video_id> "原话"
```

结果缓存在 `~/.cache/video-digest/`，B站讲稿写到 `~/Desktop/视频讲稿/`。首次语音识别会下载 Whisper 模型（small 约 460MB）。

## 几个设计取舍

- **脚本不调模型。** 早期版本在脚本里调另一个大模型做总结。做成 skill 后总结交给 Claude，脚本只取数据，少一个 API key，也少一层二次转述。
- **B站只取字幕。** 直接下载音视频会被拒绝（403/567），到此为止，不绕过。代价是没有字幕的视频做不了。
- **失败如实报告。** 哪一步没成功会写进输出的 `degraded`，不用编造内容补上。
- **"文档"不等于加了标点的字幕。** 第一版整理稿按分集顺序转写，读不下去；改为按知识结构重写，补充和存疑处单独标记。

## 使用边界

- 只读，不做点赞、关注、发布等写操作。
- 需要登录的内容，登录由用户本人完成；工具不接触密码，不要求提供 cookie。
- 低频使用，遇到验证码或风控就停止。
- 抓到的内容版权归原作者，仅供个人学习，请勿转发或公开发布。

## 已知限制

- 语音识别和自动字幕常认错专有名词。
- 画面截帧是手工流程，还没写进脚本；PPT 截图文档还没做。
- 照画面录入的代码没有实际运行过。
- 平台页面或接口改版会导致读取失败。
