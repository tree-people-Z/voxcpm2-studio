# VoxCPM2 Studio 命令行

入口统一为根目录的 `start.bat`（agent 约定见 [../AGENTS.md](../AGENTS.md)）。不启动界面、不占端口，一次调用加载一次模型。

## 合成

```bash
start.bat tts "你好，欢迎使用。" -o hi.wav
start.bat "省略子命令也行" -o hi.wav
start.bat tts 长文.txt --tag 性别年龄=年轻女性 --tag 音色=温柔甜美
start.bat tts --ref 参考.wav --mode clone 文本.txt --json
start.bat tts --ref 参考.wav --prompt-text 参考音频原文 --mode ultimate 文本.txt
Get-Content 文本.txt | start.bat tts - -o hi.wav
start.bat tts "hi" -o - > hi.wav          # 二进制写 stdout
```

| 参数 | 说明 |
| --- | --- |
| `text` / `-f 文件` / `-` | 三种文本来源，只能选一个 |
| `-o, --out` | 输出文件；目录则自动命名；`-` 写 stdout |
| `--mode` | `design` / `clone` / `ultimate`，不写则按输入推断 |
| `--control` / `--tag 维度=标签` | 整句描述 / 预设维度组合，二选一 |
| `--ref` / `--prompt-text` | 参考音频 / 逐字文本 |
| `--cfg` / `--steps` / `--split` | CFG 1–3 / 步数 4–30 / 分段字数 |
| `--normalize` / `--denoise` / `--retry` | 布尔参数均支持 `--no-…` 关闭 |
| `--stream` | 流式生成：取消更快，但官方不支持重试 |
| `--format` | `wav` / `flac` / `ogg` / `mp3`，默认按后缀 |
| `--json` / `-q` | JSON 输出 / 静音 |

输出（stdout 只有这一行）：

```json
{"ok": true, "file": "…\\outputs\\cli_design_20261111_222158.wav", "mode": "design",
 "seconds": 2.6, "elapsed": 16.4, "rtf": 6.41, "sample_rate": 48000,
 "segments": 1, "chars": 14, "device": "cuda"}
```

## 批量

```bash
start.bat batch --script lines.txt -o outputs/demo --json
start.bat batch --script lines.txt --prefix take_ --skip-existing --json
```

每行一条，空行与 `#` 开头跳过。JSONL：每条一个对象，最后一行 `"summary": true`。
`--skip-existing` 用于断点续跑，序号不因跳过而错位。

## 其它

```bash
start.bat presets --json     # 标签维度与常用组合
start.bat ops --json         # 能力声明（与 ops.json 一致）
start.bat doctor --json      # 模型 / 显卡 / 依赖 / 输出目录
```

## 退出码

`0` 成功 · `1` 体检不通过 · `2` 参数/文件错 · `3` 缺模型 · `4` 合成失败
· `5` 写盘失败 · `130` 中断。

> 首次生成会编译 CUDA kernel（RTF 偏高）；批量和常驻调用只付一次。一次性命令不建议 `--warmup`。
