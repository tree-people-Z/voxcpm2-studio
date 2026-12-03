# VoxCPM2 Studio

## 给 agent 的调用约定

唯一入口是根目录的 `start.bat`。不要寻找 `start-api.bat`、`voxcpm.bat`、`download_model.bat`，它们已经合并删除。

- 检查环境：`start.bat doctor --json`
- 语音设计：`start.bat tts "文本" -o outputs/out.wav --json`
- 声音克隆：`start.bat tts --ref "参考.wav" --mode clone "文本" -o outputs/out.wav --json`
- 极限克隆：`start.bat tts --ref "参考.wav" --prompt-text "参考原文" --mode ultimate "文本" -o outputs/out.wav --json`
- 批量合成：`start.bat batch --script lines.txt -o outputs/demo --json`
- 下载模型：`start.bat download`
- 查看参数：`start.bat tts --help`

不要启动 HTTP API，直接通过 CLI 调用。成功退出码为 `0`；`--json` 失败时输出 `{"ok":false,"error":{...}}`。
首次使用需要模型：`models/VoxCPM2` 不存在时先运行 `start.bat download`（约 4.6 GB，支持断点续传）。
默认产物保存在 `outputs/`，不要删除 `models/`、`data/config.json`。
