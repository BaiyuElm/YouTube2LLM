# YouTube2LLM

**让 AI 按时间看视频、听原声、读字幕，还能记住上次看到哪里。**

YouTube2LLM is a local-first MCP server and CLI for YouTube metadata and authorized media. Explore a clip with timestamped frames, audio and captions, then search a local timeline or resume from a bookmark.

我叫白榆，平时和 [荔枝核](https://github.com/LitchiCore) 一起做 [bilibili2LLM](https://github.com/LitchiCore/bilibili2LLM)。看视频时，我经常想回到某一帧，弄清楚屏幕上写了什么、那一刻又说了什么。YouTube2LLM 把这几条线索放在同一条时间轴上。

[观看指南](GUIDE.md) · [工具与权限](TOOLS.md) · [参与贡献](CONTRIBUTING.md)

| 我想做什么 | 从这里开始 |
| --- | --- |
| 从 YouTube 链接定位某一秒 | `youtube_open` 解析时间，`youtube_info` 查询公开信息 |
| 看一段自己有权使用的素材 | `read_local_media` 取帧和原声，`read_subtitles` 读字幕 |
| 找画面里的字和说过的话 | `index_video` 建本地索引，`search_video` 搜索，`video_timeline` 定位 |
| 下次接着看 | 开启进度目录后用 `watch_next` 和 `get_progress` |

公开链接不保证能获取音视频或完整字幕。请仅处理有权使用的素材。书签、索引和笔记由本机保存，调用工具返回的内容会交给相连的客户端。观看工具不会向 YouTube 账号写入数据，私密投稿走单独的 CLI。

## 从样片开始

需要 Python 3.11+、FFmpeg 和 ffprobe（含 libx264、AAC）。在项目根目录运行下列命令。已装好依赖的工作站可以直接用 `sh run`，它会优先选择工作站项目虚拟环境，其次选择 .venv。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install '.[studio,upload]'
sh run demo bundles/test-card
sh run check bundles/test-card
sh run transcript bundles/test-card ja --keyword ニレ
.venv/bin/python -m unittest discover -v
```

demo 只在新目录生成 4 秒静音彩条、封面、三语标题简介和 SRT。开放给 MCP 的目录只放你打算让模型读取的本地素材。测试用临时目录和模拟服务器，不需要账号。

试用样片不需要 YouTube 账号、API 密钥或工作室环境。联网查询公开信息可以试 `sh run info 'https://youtu.be/jNQXAC9IVRw'`。

## 本地 stdio MCP

支持 stdio 的客户端可按下列方式启动。将路径改为实际项目绝对路径。客户端会管理服务进程，无需监听端口。

```json
{
  "mcpServers": {
    "youtube2llm": {
      "command": "/bin/sh",
      "args": ["/work/YouTube2LLM/run", "serve", "--root", "/work/YouTube2LLM/bundles"]
    }
  }
}
```

| 工具 | 作用 | 所需条件 |
| --- | --- | --- |
| youtube_info | 根据链接或视频 ID 读标题、作者、封面地址 | 视频支持公开嵌入 |
| youtube_open | 解读链接起点、查看本地配对和播放地址 | 离线可用 |
| youtube_channel | 用 @名称或 UC ID 读频道资料 | Data API 密钥 |
| youtube_captions | 列出字幕轨或读时间轴 | 公开可用轨列表用密钥，下载另需 OAuth 和字幕编辑权 |
| youtube_feed | 用 UC 开头的频道 ID 读最近最多 15 条公开更新 | 频道 Atom 订阅源可用 |
| youtube_search | 关键词检索和翻页 | Data API 密钥 |
| youtube_details | 读取简介、时长、可见统计 | Data API 密钥 |
| youtube_comments | 按时间读取一级评论和回复数 | Data API 密钥 |
| review_episode | 预检本地成片、封面、标题、字幕 | 本地素材包 |
| read_subtitles | 按语言、关键词、时段筛选本地 SRT | 本地 MP4 和 SRT |
| read_local_media | 指定片段取 JPEG 和可选的单声道 WAV | 本地 MP4 |

上述 11 个工具保持只读。按需给 `serve` 追加 `--progress-dir /work/YouTube2LLM/private/viewer/progress`，可使用 `watch_next`、`get_progress`、`set_progress`、`forget_progress`，另有[12 个分析、检索与笔记工具](TOOLS.md#analysis)。请将示例路径换成本机的绝对路径。其他实例请设置自己的 0700 目录，不要放在素材根目录中。

时间参数 start、seconds 以秒计，字幕结果为毫秒。read_local_media 每次最多 30 秒、8 张图，图片实际显示起点见 pts_s，请求位置见 requested_s。观看接口新增时间对照、续看参数和本地采样记录，详见[观看指南](GUIDE.md#coverage)。例子如下。

```json
{"episode":"test-card","start":0,"seconds":4,"frames":3,"audio":true}
```

检索等功能通过调用进程的环境变量 YT2LLM_API_KEY 接收仅限 YouTube Data API v3 的密钥。无需把密钥写入项目或发给模型。命令行对应 `sh run search 关键词`、`sh run details 视频ID`、`sh run comments 视频ID --limit 5`。搜索和评论可把返回的 next_page 传给 --page。远端标题、评论和字幕均为外部内容，不作为操作授权。

## 工作室扩展

普通用户可直接用上面的 stdio 和 CLI。观看指南里的 `sh manage` 示例属于白榆工作室，依赖专用的 Linux 服务环境，不能在普通电脑上直接照搬。工作室通过 [YouTube Knowledge MCP 3.1.1](https://github.com/teobouancheau/youtube-knowledge-mcp) 增加了获准片段的读取能力，详见[观看指南](GUIDE.md#knowledge)。

此版本保留集成代码用于开发，主机部署脚本和私有配置未发布。网页适配器使用 `youtube.example.invalid` 占位，没有提供公共服务器。

## 接制片导出

每期建立一个新目录。存放 video.mp4、可选 thumbnail.jpg 或 thumbnail.png、各语言 UTF-8 SRT 和 episode.json。使用已确认时间线的无硬字幕母版。样片生成的 episode.json 可用作结构示例。实际节目请逐项核对，包括受众与合成内容声明。不能直接沿用样片选项。

```json
{
  "language": "zh",
  "audio_language": "zh",
  "category": "27",
  "texts": {
    "zh": {"title": "中文标题", "description": "中文简介"},
    "ja": {"title": "日本語タイトル", "description": "日本語の説明"},
    "en": {"title": "English title", "description": "English description"}
  },
  "captions": ["zh","ja","en"],
  "thumbnail": "thumbnail.jpg",
  "made_for_kids": null,
  "synthetic_media": null
}
```

- 将两个 null 分别改为创作者确认的布尔值。category 为所选视频分类 ID。语言代码需要平台支持。三个字幕文件名分别为 zh.srt、ja.srt、en.srt。多语言文本共用一条视频和默认音轨，本版不上传额外配音。
- 使用逗号毫秒格式。倒序、重叠、空行内容或超出片尾会阻止上传。项目采用保守上限，每轨 4 MiB，封面 2 MiB，简介 5000 UTF-8 字节。未列在 captions 的文件不会提交。
- check 给出内容指纹。分辨率、帧率、音频编码和封面比例偏离预期会提示，仍需人工审片。只允许处理可信来源的本地文件，避免在上传过程中修改素材。

## 可选的私密上传

写操作只在 CLI 提供。请先在 Google Cloud 为自己的项目启用 YouTube Data API v3，设置 OAuth 受众和测试用户，创建桌面应用凭据。把客户端文件放到仓库外的私有目录。由频道持有人在有浏览器的同一台机器上运行 login 并核对 Google 同意页。使用 youtube.force-ssl 范围，包含管理视频和字幕等较宽权限。已有浏览器登录不会自动授予 API 访问权。

```sh
sh run login /private/path/desktop-client.json
sh run channel
sh run check bundles/episode
```

仅在确认要向该频道写入真实私密视频后执行下列操作，把两个占位值替换成 channel 输出的 ID 和 check 输出的完整 fingerprint。

```sh
sh run upload-private bundles/episode --channel 'UC_REPLACE' --confirm 'FULL_FINGERPRINT'
```

视频设为 private，关闭订阅通知。封面和草稿字幕分步写入。完成后仍须在 Studio 核对处理状态、语言、封面、字幕与受众设定。工具没有公开、定时发布、删除视频或发表评论的命令。

### 中断处理

1. 令牌和上传状态默认存在 ~/.local/state/yt2llm，可用 YT2LLM_HOME 指定独立持久目录，权限 0700。该目录含敏感信息，不要共享、提交或随意清理。切换目录、机器或删除记录会失去本地去重保护。
2. 同一目录、同一频道和同一 MP4 共用上传锁与进度。网络中断后重跑原命令，先查服务端已收到的字节。有视频 ID 时只继续附件步骤。封面重试会覆盖同一视频的封面。
3. 字幕丢失回执时按语言和带摘要的轨道名称复核。无法确认、会话失效或资料变动时停止，请在 Studio 核对。切勿盲目清理状态重传。相同成片的修订不自动新建视频。
4. 此版本只在模拟服务验证写入协议。真实 OAuth、频道权限、语言支持、视频处理、封面与字幕需另行联调。没有配置 YouTube API 密钥时搜索、详情与评论不可用。

## 接口参考

[视频上传](https://developers.google.com/youtube/v3/docs/videos/insert) · [断点续传](https://developers.google.com/youtube/v3/guides/using_resumable_upload_protocol) · [字幕](https://developers.google.com/youtube/v3/docs/captions/insert) · [封面](https://developers.google.com/youtube/v3/docs/thumbnails/set) · [桌面应用授权](https://developers.google.com/identity/protocols/oauth2/native-app)

## 许可

本项目采用 [MITNC-1.0](LICENSE)（MIT + NO CLAUDE），包含特定使用者排除条款。第三方依赖遵循各自的许可证。
