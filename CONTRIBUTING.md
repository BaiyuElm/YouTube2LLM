# 一起做 YouTube2LLM

想先帮忙试用？请从 README 的四秒样片开始。告诉我们你用的系统、Python 和 FFmpeg 版本，哪条命令让你停了下来，预期与实际结果分别是什么。即使只是纠正一条会让人误解的说明，也欢迎发 PR。

## 第一次改代码

1. Fork 仓库，从最新的 `main` 建立一个分支。一次解决一个问题。
2. 按 README 安装依赖。用本地合成素材或模拟接口复现问题，先补回归测试，再改实现。
3. 运行下列命令，说明通过和跳过的测试。缺少工作室专用的 Knowledge 依赖时，上游集成用例会跳过。

```sh
.venv/bin/python -m unittest discover -v
.venv/bin/python -m pip install ruff
.venv/bin/ruff check .
git diff --check
```

4. 向 `BaiyuElm/YouTube2LLM:main` 提交 PR，简述改动动机和验证方法。文档修正只需核对相关命令或链接。

## 保护你的数据

请勿提交 API 密钥、OAuth 文件、Cookie、观看记录、个人笔记或未获授权的视频。报告问题前先检查日志，删去账号信息、本机路径和敏感参数。上传流程请使用模拟服务测试。
