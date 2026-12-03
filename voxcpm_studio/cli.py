"""命令行 / 无头接口：一条命令出语音，不起界面、不起 HTTP 服务。

和界面、HTTP API 共用 ``engine`` 这一层，所以音色、参数、分段行为完全一致，
区别只在外壳：

- stdout 只放结果（成品路径，或 ``--json`` 的 JSON），进度和日志一律走 stderr，
  这样 ``out=$(voxcpm tts ...)`` 与 ``| jq`` 都不会被日志污染；
- ``batch`` 整批只加载一次模型（每行重载 10 秒是最容易犯的错）；
- 退出码区分参数错 / 没模型 / 生成失败 / 用户取消，脚本可以据此分支。

用法与示例见 ``docs/CLI.md``。
"""

from __future__ import annotations

import argparse
import io
import json
import os
import platform
import shutil
import signal
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .config import APP_ROOT, MODES, AppConfig
from .engine import (GenerationCancelled, GenerationParams, GenerationResult,
                     TTSEngine, save_wav)
from .presets import CLONE_TAGS, DESIGN_TAGS, QUICK_COMBOS, compose

# 退出码：脚本靠它分支，别随手改
EXIT_OK = 0
EXIT_FAIL = 1          # 通用失败（doctor 体检不通过也用它）
EXIT_USAGE = 2         # 参数 / 文件不存在
EXIT_MODEL = 3         # 没有可用模型，或模型加载失败
EXIT_GEN = 4           # 合成失败
EXIT_IO = 5            # 写不出成品
EXIT_CANCELED = 130    # Ctrl+C

COMMANDS = {"tts", "say", "batch", "presets", "doctor", "ops"}
FORMATS = ("wav", "flac", "ogg", "mp3")
TAG_GROUPS = {"design": DESIGN_TAGS, "clone": CLONE_TAGS}

# 解析完参数后 sys.stdout 会被让给第三方库（统一丢到 stderr），
# 真正的结果统一写这两个句柄，保证 stdout 只有结果。
_OUT = None
_BIN = None


class CliError(Exception):
    """带退出码和修复建议的命令行错误。"""

    def __init__(self, code: str, message: str, exit_code: int = EXIT_FAIL,
                 hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code
        self.hint = hint

    def payload(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hint:
            error["hint"] = self.hint
        return {"ok": False, "error": error}


@dataclass
class Request:
    """一次合成需要的全部输入；与 argparse 解耦，方便测试。"""

    text: str = ""
    mode: str = "design"
    control: str | None = None
    reference: str | None = None
    prompt_text: str | None = None
    params: GenerationParams = field(default_factory=GenerationParams)
    model_dir: Path = field(default_factory=lambda: APP_ROOT / "models" / "VoxCPM2")
    device: str = "auto"
    denoise: bool = False
    optimize: bool = False
    warmup: bool = False
    notes: list[str] = field(default_factory=list)


# ------------------------------------------------------------------ #
# 文本与参数
# ------------------------------------------------------------------ #
def read_text(source: str) -> str:
    """``-`` = stdin，其余按 UTF-8 文件读（带 BOM 也能吃）。"""
    if source == "-":
        return sys.stdin.read()
    path = Path(source).expanduser()
    try:
        return path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        raise CliError("file_not_found", f"找不到文件：{path}", EXIT_USAGE) from None
    except OSError as exc:
        raise CliError("file_unreadable", f"读不了文件：{path}（{exc}）", EXIT_USAGE) from None


def read_lines(source: str) -> list[str]:
    """批量脚本：一行一条，空行与 # 开头的注释跳过。"""
    lines = []
    for line in read_text(source).splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


def _text_from_args(ns: argparse.Namespace) -> str:
    arg = getattr(ns, "text", None)
    file = getattr(ns, "file", None)
    if arg and file:
        raise CliError("bad_args", "位置参数文本与 -f/--file 只能二选一", EXIT_USAGE)
    if file:
        return read_text(file)
    if arg:
        return arg
    if not sys.stdin.isatty():
        return sys.stdin.read()
    raise CliError("missing_text", "没有文本", EXIT_USAGE,
                   '写法：voxcpm tts "要念的文字"；或 -f 脚本.txt；或从管道读入')


def compose_tags(pairs: list[str], mode: str) -> str | None:
    """``--tag 性别年龄=年轻女性`` → 按维度固定顺序拼成描述（与界面一致）。"""
    if not pairs:
        return None
    groups = TAG_GROUPS.get(mode)
    if groups is None:
        raise CliError("bad_tag", f"{mode} 模式不接受 --tag", EXIT_USAGE,
                       "极限克隆的音色由参考音频决定，用 --control 无法生效")
    selected: dict[str, str] = {}
    for raw in pairs:
        key, sep, value = raw.partition("=")
        key, value = key.strip(), value.strip()
        hint = "可用维度：" + " / ".join(groups)
        if not sep or not key or not value:
            raise CliError("bad_tag", f"--tag 需要「维度=标签」，收到 {raw!r}", EXIT_USAGE, hint)
        if key not in groups:
            raise CliError("bad_tag", f"「{key}」不是 {mode} 模式的维度", EXIT_USAGE, hint)
        if value not in groups[key]:
            raise CliError("bad_tag", f"「{value}」不在「{key}」里", EXIT_USAGE,
                           "可选：" + " / ".join(groups[key]))
        selected[key] = value
    return compose(selected, list(groups)) or None


def infer_mode(mode: str | None, reference: str | None, prompt_text: str | None) -> str:
    """没写 --mode 时按「给没给参考音频 / 逐字文本」推断，省掉一条必经参数。"""
    if mode is not None and mode not in MODES:
        raise CliError("bad_mode", f"mode 必须是 {'/'.join(MODES)}", EXIT_USAGE)
    if mode is None:
        mode = "ultimate" if (reference and prompt_text) else "clone" if reference else "design"
    if mode in ("clone", "ultimate") and not reference:
        raise CliError("missing_reference", f"{mode} 模式需要 --ref 参考音频", EXIT_USAGE,
                       "只想用文字描述造音色：--mode design")
    if mode != "ultimate" and prompt_text:
        raise CliError("bad_args", "--prompt-text 只用于 ultimate 模式", EXIT_USAGE,
                       "clone 只靠参考音频；要逐字对齐请加 --mode ultimate")
    if mode == "ultimate" and not prompt_text:
        raise CliError("missing_prompt_text",
                       "ultimate 模式需要 --prompt-text（参考音频里逐字对应的文本）", EXIT_USAGE)
    return mode


def _pick(ns: argparse.Namespace, name: str, cfg_value: Any) -> Any:
    value = getattr(ns, name, None)
    return cfg_value if value is None else value


def build_params(ns: argparse.Namespace, cfg: AppConfig) -> GenerationParams:
    """配置里的默认值打底，命令行给什么覆盖什么，最后按官方区间校验。"""
    params = GenerationParams(
        cfg_value=float(_pick(ns, "cfg", cfg.cfg_value)),
        inference_timesteps=int(_pick(ns, "steps", cfg.inference_timesteps)),
        max_len=int(cfg.max_len),
        min_len=int(cfg.min_len),
        normalize=bool(_pick(ns, "normalize", cfg.normalize)),
        denoise=bool(_pick(ns, "denoise", cfg.denoise)),
        retry_badcase=bool(_pick(ns, "retry", cfg.retry_badcase)),
        split_chars=int(_pick(ns, "split", 0) or 0),
    )
    if getattr(ns, "stream", False):
        # 流式生成不能重试（官方限制），这里如实关掉，避免用户以为勾了
        params.retry_badcase = False
    if not 1.0 <= params.cfg_value <= 3.0:
        raise CliError("bad_params", f"CFG 需要在 1.0–3.0，收到 {params.cfg_value}", EXIT_USAGE)
    if not 4 <= params.inference_timesteps <= 30:
        raise CliError("bad_params", f"扩散步数需要在 4–30，收到 {params.inference_timesteps}",
                       EXIT_USAGE)
    if not 0 <= params.split_chars <= 500:
        raise CliError("bad_params", f"分段长度需要在 0–500，收到 {params.split_chars}",
                       EXIT_USAGE)
    return params


def resolve_model_dir(cli_value: str | None, cfg: AppConfig) -> tuple[Path, str]:
    """命令行 > 环境变量 > 配置 > 项目自带 models/；配置失效时静默回退。"""
    if cli_value:
        candidates = [Path(cli_value).expanduser()]
        origin = "--model-dir"
    elif os.environ.get("VOXCPM_MODEL_DIR"):
        candidates = [Path(os.environ["VOXCPM_MODEL_DIR"]).expanduser()]
        origin = "VOXCPM_MODEL_DIR"
    else:
        candidates = [Path(cfg.model_dir).expanduser() if cfg.model_dir else None,
                      APP_ROOT / "models" / "VoxCPM2"]
        origin = "配置"
    valid = [p for p in candidates if p and (p / "config.json").is_file()]
    if not valid:
        shown = candidates[0] if candidates and candidates[0] else APP_ROOT / "models" / "VoxCPM2"
        raise CliError("model_missing", f"模型目录无效：{shown}（缺少 config.json）", EXIT_MODEL,
                       "先下载：python download_model.py；或用 --model-dir 指向已有权重目录")
    chosen = valid[0]
    note = ""
    if origin != "--model-dir" and cfg.model_dir and chosen != Path(cfg.model_dir):
        note = f"配置里的模型路径已失效，改用 {chosen}"
    return chosen, note


def resolve_output_dir(cfg: AppConfig) -> Path:
    """配置的 output_dir 指向已经不存在的项目时回退到本项目 outputs/。"""
    raw = (cfg.output_dir or "").strip()
    if raw:
        path = Path(raw).expanduser()
        if path.is_dir() or path.parent.is_dir():
            return path
    return APP_ROOT / "outputs"


def resolve_format(ns: argparse.Namespace) -> str:
    fmt = (getattr(ns, "format", None) or "").lower()
    if not fmt:
        out = getattr(ns, "out", None)
        if out and out != "-":
            fmt = Path(out).suffix.lstrip(".").lower()
    fmt = "ogg" if fmt == "vorbis" else (fmt or "wav")
    if fmt not in FORMATS:
        raise CliError("bad_format", f"不支持的格式：{fmt}", EXIT_USAGE,
                       "可选：" + " / ".join(FORMATS))
    return fmt


def _default_stem(mode: str) -> str:
    return f"cli_{mode}_{datetime.now():%Y%m%d_%H%M%S}"


def resolve_out(ns: argparse.Namespace, cfg: AppConfig, fmt: str,
                mode: str) -> Path | None:
    """``-o -`` = 二进制写 stdout（便于直接管道给播放器）。"""
    raw = getattr(ns, "out", None)
    if raw == "-":
        return None
    if raw:
        path = Path(raw).expanduser().resolve()
        if path.is_dir():
            path = path / f"{_default_stem(mode)}.{fmt}"
        elif not path.suffix:
            path = path.with_suffix("." + fmt)
        return path
    base = resolve_output_dir(cfg)
    stem = _default_stem(mode)
    path = base / f"{stem}.{fmt}"
    n = 2
    while path.exists():
        path = base / f"{stem}_{n}.{fmt}"
        n += 1
    return path


# ------------------------------------------------------------------ #
# 合成与落盘
# ------------------------------------------------------------------ #
def synth_once(engine: Any, req: Request, on_progress: Callable | None = None,
               should_stop: Callable[[], bool] | None = None,
               log: Callable[[str], None] | None = None) -> GenerationResult:
    """与 api.ApiServer._generate 同一套映射：设计 / 克隆 / 极限克隆三条路。"""
    return engine.generate(
        text=req.text,
        control=req.control,
        prompt_wav=req.reference if req.mode == "ultimate" else None,
        prompt_text=req.prompt_text if req.mode == "ultimate" else None,
        reference_wav=req.reference if req.mode in ("clone", "ultimate") else None,
        params=req.params,
        on_progress=on_progress,
        should_stop=should_stop,
        log=log,
    )


def write_audio(path: Path, result: GenerationResult, fmt: str) -> Path:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if fmt == "wav":
            save_wav(path, result.wav, result.sample_rate)
        else:
            import soundfile as sf

            sf.write(str(path), result.wav, result.sample_rate, format=fmt.upper())
    except OSError as exc:
        raise CliError("write_failed", f"写不出成品：{path}（{exc}）", EXIT_IO) from None
    return path


def audio_bytes(result: GenerationResult, fmt: str) -> bytes:
    import soundfile as sf

    buffer = io.BytesIO()
    sf.write(buffer, result.wav, result.sample_rate, format=fmt.upper())
    return buffer.getvalue()


def payload_for(req: Request, result: GenerationResult, path: Path | None,
                engine: Any) -> dict[str, Any]:
    return {
        "ok": True,
        "file": str(path) if path else None,
        "mode": req.mode,
        "seconds": round(float(result.audio_seconds), 2),
        "elapsed": round(float(result.elapsed), 2),
        "rtf": round(float(result.rtf), 2),
        "sample_rate": int(result.sample_rate),
        "segments": int(result.segments),
        "chars": len(req.text),
        "device": str(getattr(engine, "torch_device", "?")),
    }


class Progress:
    """行内进度：终端用 \\r 刷新，重定向时只在整段结束时落一行。"""

    def __init__(self, stream=None, quiet: bool = False) -> None:
        self.stream = stream or sys.stderr
        self.quiet = quiet
        try:
            self.tty = bool(self.stream.isatty())
        except Exception:
            self.tty = False
        self._dirty = False

    def __call__(self, segment: int, total: int, seconds: float) -> None:
        if self.quiet:
            return
        line = f"  段 {segment}/{total} · 已生成 {seconds:.1f}s"
        if self.tty:
            self.stream.write("\r" + line.ljust(48))
            self._dirty = True
        elif total and segment == total:
            self.stream.write(line + "\n")
        self.stream.flush()

    def clear(self) -> None:
        if self._dirty:
            self.stream.write("\r" + " " * 48 + "\r")
            self.stream.flush()
            self._dirty = False


def install_sigint(stop: threading.Event, stream=None) -> Callable[[], None]:
    """第一次 Ctrl+C 让生成干净收尾，第二次直接中断进程。"""
    stream = stream or sys.stderr
    previous = None

    def handler(_signum, _frame):
        if stop.is_set():
            raise KeyboardInterrupt
        stop.set()
        stream.write("\n  正在停止…（再按一次 Ctrl+C 强制退出）\n")
        stream.flush()

    try:
        previous = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, handler)
    except (ValueError, OSError):
        return lambda: None

    def restore() -> None:
        try:
            signal.signal(signal.SIGINT, previous)
        except Exception:
            pass

    return restore


def load_engine(engine: Any, req: Request, stream, quiet: bool = False) -> None:
    if getattr(engine, "is_loaded", False):
        return

    def log(message: str) -> None:
        if not quiet:
            stream.write(f"  {message}\n")
            stream.flush()

    if not quiet:
        stream.write(f"加载模型：{req.model_dir}\n")
        stream.flush()
    try:
        engine.load(str(req.model_dir), device=req.device, use_denoiser=req.denoise,
                    optimize=req.optimize, warmup=req.warmup, log=log)
    except FileNotFoundError as exc:
        raise CliError("model_missing", str(exc), EXIT_MODEL,
                       "先下载：python download_model.py") from None
    except Exception as exc:  # noqa: BLE001  （显存不足也走这里，报出原始信息更有用）
        raise CliError("model_load_failed", f"模型加载失败：{exc}", EXIT_MODEL) from None


def _log_to(stream) -> Callable[[str], None]:
    def log(message: str) -> None:
        stream.write(f"  {message}\n")
        stream.flush()

    return log


def build_request(ns: argparse.Namespace, cfg: AppConfig | None = None,
                  text: str | None = None, require_text: bool = True) -> Request:
    cfg = cfg or AppConfig.load()
    if text is None:
        text = _text_from_args(ns)
    if require_text and not text.strip():
        raise CliError("missing_text", "文本不能为空", EXIT_USAGE)

    reference = None
    raw_ref = getattr(ns, "ref", None)
    if raw_ref:
        reference = str(Path(raw_ref).expanduser().resolve())
        if not Path(reference).is_file():
            raise CliError("missing_reference", f"找不到参考音频：{reference}", EXIT_USAGE,
                           "clone / ultimate 模式需要本地音频文件")

    mode = infer_mode(getattr(ns, "mode", None), reference,
                      (getattr(ns, "prompt_text", None) or "").strip() or None)

    tags = [t for t in (getattr(ns, "tag", None) or []) if t]
    control = (getattr(ns, "control", None) or "").strip()
    if control and tags:
        raise CliError("bad_args", "--control 与 --tag 只能二选一", EXIT_USAGE,
                       "--tag 按预设维度拼描述，--control 直接写整句描述")
    if mode == "ultimate" and (control or tags):
        raise CliError("bad_args", "ultimate 模式不支持 --control / --tag", EXIT_USAGE,
                       "极限克隆的风格由参考音频决定")
    if tags:
        control = compose_tags(tags, mode) or ""

    model_dir, note = resolve_model_dir(getattr(ns, "model_dir", None), cfg)
    denoise = bool(_pick(ns, "denoise", cfg.use_denoiser))
    request = Request(
        text=text,
        mode=mode,
        control=control or None,
        reference=reference,
        prompt_text=(getattr(ns, "prompt_text", None) or "").strip() or None,
        params=build_params(ns, cfg),
        model_dir=model_dir,
        device=getattr(ns, "device", None) or cfg.device or "auto",
        denoise=denoise,
        optimize=bool(getattr(ns, "optimize", False) or cfg.optimize),
        warmup=bool(getattr(ns, "warmup", False)),
    )
    if note:
        request.notes.append(note)
    return request


# ------------------------------------------------------------------ #
# 子命令
# ------------------------------------------------------------------ #
def cmd_tts(ns: argparse.Namespace, engine: Any = None) -> int:
    cfg = AppConfig.load()
    req = build_request(ns, cfg)
    fmt = resolve_format(ns)
    out = resolve_out(ns, cfg, fmt, req.mode)
    quiet = bool(ns.quiet or ns.json)
    err = sys.stderr

    if out is None and ns.json:
        raise CliError("bad_args", "-o - 与 --json 不能一起用", EXIT_USAGE,
                       "stdout 只能装二进制或 JSON 其中之一")
    for note in req.notes:
        err.write(f"提示：{note}\n")

    tts = engine or TTSEngine()
    stop = threading.Event()
    restore = install_sigint(stop, err)
    progress = Progress(err, quiet=quiet)
    try:
        load_engine(tts, req, err, quiet=quiet)
        try:
            result = synth_once(tts, req, progress, stop.is_set,
                                None if quiet else _log_to(err))
        except GenerationCancelled:
            raise CliError("canceled", "已取消，未写出文件", EXIT_CANCELED) from None
        finally:
            progress.clear()

        if out is None:
            data = audio_bytes(result, fmt)
            _BIN.write(data)
            _BIN.flush()
            err.write(f"已写出 {result.audio_seconds:.1f}s {fmt} 到 stdout\n")
            return EXIT_OK

        path = write_audio(out, result, fmt)
        if ns.json:
            _print_json(payload_for(req, result, path, tts))
        else:
            if not quiet:
                err.write(f"完成：{result.audio_seconds:.1f}s 音频 / {result.elapsed:.1f}s 耗时"
                          f"（RTF {result.rtf:.2f}）\n")
            _write(str(path) + "\n")
        return EXIT_OK
    finally:
        restore()


def cmd_batch(ns: argparse.Namespace, engine: Any = None) -> int:
    cfg = AppConfig.load()
    req = build_request(ns, cfg, text="", require_text=False)
    fmt = resolve_format(ns)
    lines = read_lines(ns.script)
    if not lines:
        raise CliError("empty_script", "脚本里没有可合成的行", EXIT_USAGE,
                       "每行一条文本，空行与 # 开头的行会被跳过")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = (Path(ns.out_dir).expanduser() if ns.out_dir
               else resolve_output_dir(cfg) / f"batch_{stamp}")
    out_dir.mkdir(parents=True, exist_ok=True)

    quiet = bool(ns.quiet or ns.json)
    err = sys.stderr
    for note in req.notes:
        err.write(f"提示：{note}\n")

    tts = engine or TTSEngine()
    stop = threading.Event()
    restore = install_sigint(stop, err)
    progress = Progress(err, quiet=quiet)
    total = len(lines)
    done = skipped = 0
    failures: list[dict[str, Any]] = []
    canceled = False
    started = datetime.now()
    try:
        load_engine(tts, req, err, quiet=quiet)
        for index, line in enumerate(lines, 1):
            if stop.is_set():
                canceled = True
                break
            target = out_dir / f"{ns.prefix or ''}{index:03d}.{fmt}"
            if ns.skip_existing and target.is_file() and target.stat().st_size > 0:
                skipped += 1
                if ns.json:
                    _print_json({"ok": True, "skipped": True, "index": index,
                                 "total": total, "file": str(target)})
                elif not quiet:
                    err.write(f"[{index}/{total}] 跳过（已存在）：{target.name}\n")
                continue

            if not quiet:
                preview = line if len(line) <= 24 else line[:24] + "…"
                err.write(f"[{index}/{total}] {preview}\n")
                err.flush()
            req.text = line
            try:
                result = synth_once(tts, req, progress, stop.is_set,
                                    None if quiet else _log_to(err))
                path = write_audio(target, result, fmt)
            except GenerationCancelled:
                canceled = True
                break
            except CliError as exc:
                failures.append({"index": index, "file": str(target), **exc.payload()["error"]})
                if ns.stop_on_error:
                    raise
                if not quiet:
                    err.write(f"      失败：{exc.message}\n")
            except Exception as exc:  # noqa: BLE001
                failures.append({"index": index, "file": str(target),
                                 "code": "generation_failed", "message": str(exc)})
                if ns.stop_on_error:
                    raise CliError("generation_failed", f"第 {index} 条失败：{exc}", EXIT_GEN) from None
                if not quiet:
                    err.write(f"      失败：{type(exc).__name__}: {exc}\n")
            else:
                done += 1
                payload = payload_for(req, result, path, tts)
                payload.update({"index": index, "total": total})
                if ns.json:
                    _print_json(payload)
                elif not quiet:
                    err.write(f"      → {path.name}  {result.audio_seconds:.1f}s\n")
            finally:
                progress.clear()
    finally:
        restore()

    summary = {
        "ok": not failures and not canceled,
        "summary": True,
        "done": done,
        "skipped": skipped,
        "failed": len(failures),
        "total": total,
        "canceled": canceled,
        "out_dir": str(out_dir),
        "seconds": round((datetime.now() - started).total_seconds(), 1),
        "failures": failures,
    }
    if ns.json:
        _print_json(summary)
    else:
        err.write(f"完成 {done} 条（跳过 {skipped}，失败 {len(failures)}）"
                  f" · {summary['seconds']}s\n")
        _write(str(out_dir) + "\n")
    if canceled:
        return EXIT_CANCELED
    return EXIT_GEN if failures else EXIT_OK


def cmd_presets(ns: argparse.Namespace) -> int:
    if ns.json:
        _print_json({"ok": True, "design": DESIGN_TAGS, "clone": CLONE_TAGS,
                     "quick_combos": QUICK_COMBOS, "version": __version__})
        return EXIT_OK
    modes = [ns.mode] if getattr(ns, "mode", None) else ["design", "clone"]
    for mode in modes:
        groups = TAG_GROUPS[mode]
        _write(f"\n{'语音设计' if mode == 'design' else '声音克隆'}（--mode {mode}）"
               f" —— 用 --tag 维度=标签 组合\n")
        for dimension, tags in groups.items():
            _write(f"  {dimension:<6} {' / '.join(tags)}\n")
    _write("\n常用组合（可直接 --control \"...\"）\n")
    for group, combos in QUICK_COMBOS.items():
        for combo in combos:
            _write(f"  [{group}] {combo}\n")
    _write("\n")
    return EXIT_OK


def collect_checks(model_dir: Path, runtime: bool = True) -> list[dict[str, Any]]:
    """体检项：critical=False 的项只提示，不影响退出码。"""
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str, hint: str = "",
            critical: bool = True) -> None:
        item = {"name": name, "ok": bool(ok), "detail": detail, "critical": critical}
        if hint and not ok:
            item["hint"] = hint
        checks.append(item)

    add("python", sys.version_info[:2] >= (3, 10), platform.python_version(),
        "需要 Python 3.10 及以上")
    add("voxcpm2-studio", True, __version__)

    weights = list(model_dir.glob("*.safetensors")) if model_dir.is_dir() else []
    size_gb = 0.0
    if model_dir.is_dir():
        size_gb = sum(f.stat().st_size for f in model_dir.rglob("*")
                      if f.is_file()) / 1024 ** 3
    add("模型", (model_dir / "config.json").is_file() and bool(weights),
        f"{model_dir} · {len(weights)} 个权重 · {size_gb:.2f} GB",
        "python download_model.py（约 4.6 GB），或用 --model-dir 指定目录")

    output_dir = resolve_output_dir(AppConfig.load())
    probe_ok = False
    probe_error = ""
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        probe = output_dir / ".write_probe"
        probe.write_bytes(b"1")
        probe.unlink()
        probe_ok = True
    except OSError as exc:
        probe_error = str(exc)
    add("输出目录", probe_ok, str(output_dir) if probe_ok else probe_error, "换一个可写的输出目录")

    if runtime:
        try:
            import torch

            add("PyTorch", True, torch.__version__)
            if torch.cuda.is_available():
                free, total = torch.cuda.mem_get_info()
                add("CUDA", True,
                    f"{torch.cuda.get_device_name(0)} · 显存 {total / 1024 ** 3:.1f} GB"
                    f"（空闲 {free / 1024 ** 3:.1f}）", "至少 8 GB 显存更稳")
            else:
                add("CUDA", False, "未检测到可用显卡", "CPU 也能跑，但慢一个数量级以上",
                    critical=False)
        except Exception as exc:  # noqa: BLE001
            add("PyTorch", False, f"{type(exc).__name__}: {exc}",
                "pip install torch torchaudio --index-url https://download.pytorch.org/whl/cu128")
        try:
            import soundfile

            add("soundfile", True, soundfile.__version__)
        except Exception as exc:  # noqa: BLE001
            add("soundfile", False, str(exc), "pip install soundfile")
        try:
            import voxcpm  # noqa: F401

            add("voxcpm", True, getattr(voxcpm, "__version__", "已安装"))
        except Exception as exc:  # noqa: BLE001
            add("voxcpm", False, str(exc), "pip install -r requirements.txt")
        ffmpeg = shutil.which("ffmpeg")
        add("ffmpeg", bool(ffmpeg), ffmpeg or "未找到（只处理 wav 时不需要）",
            "把 ffmpeg.exe 放进 bin/ 或加进 PATH", critical=False)

    return checks


def cmd_doctor(ns: argparse.Namespace) -> int:
    cfg = AppConfig.load()
    model_dir = Path(ns.model_dir).expanduser() if ns.model_dir else Path(cfg.model_dir or "")
    if not ns.model_dir and not (model_dir / "config.json").is_file():
        model_dir = APP_ROOT / "models" / "VoxCPM2"
    checks = collect_checks(model_dir)
    healthy = all(item["ok"] for item in checks if item["critical"])
    if ns.json:
        _print_json({"ok": healthy, "version": __version__, "checks": checks})
        return EXIT_OK if healthy else EXIT_FAIL
    _write(f"VoxCPM2 Studio {__version__} · 环境体检\n\n")
    for item in checks:
        mark = "✓" if item["ok"] else ("✗" if item["critical"] else "·")
        _write(f"  {mark} {item['name']:<14} {item['detail']}\n")
        if item.get("hint"):
            _write(f"    {' ' * 14} → {item['hint']}\n")
    _write("\n")
    return EXIT_OK if healthy else EXIT_FAIL


def cmd_ops(ns: argparse.Namespace) -> int:
    path = APP_ROOT / "ops.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CliError("missing_ops", f"缺少 {path}", EXIT_DEPS) from None
    except json.JSONDecodeError as exc:
        raise CliError("bad_ops", f"ops.json 不是合法 JSON：{exc}", EXIT_DEPS) from None
    if ns.json:
        _print_json({"ok": True, **data})
        return EXIT_OK
    for op in data.get("ops", []):
        _write(f"{op.get('id'):<22} {op.get('title', '')}  —  {op.get('summary', '')}\n")
    return EXIT_OK


# ------------------------------------------------------------------ #
# 参数解析
# ------------------------------------------------------------------ #
def _add_synth_options(parser: argparse.ArgumentParser, with_text: bool = True) -> None:
    if with_text:
        parser.add_argument("text", nargs="?", help="要合成的文字；传 - 从 stdin 读")
        parser.add_argument("-f", "--file", help="从 UTF-8 文本文件读（与位置参数二选一）")
        parser.add_argument("-o", "--out", help="输出文件；传 - 把音频写 stdout；目录则自动命名")
    else:
        parser.add_argument("-o", "--out-dir", help="输出目录（默认 outputs/batch_<时间>）")
        parser.add_argument("--prefix", default="", help="文件名前缀，默认 001.wav")
        parser.add_argument("--skip-existing", action="store_true", help="已存在的跳过（断点续跑）")
        parser.add_argument("--stop-on-error", action="store_true", help="第一条失败就退出")
    parser.add_argument("--mode", choices=list(MODES), help="不写则按是否给参考音频自动推断")
    parser.add_argument("--control", "--desc", dest="control",
                        help='整句声音描述，如 "年轻女性，温柔甜美，欢快带笑意"')
    parser.add_argument("--tag", action="append", metavar="维度=标签",
                        help="用预设维度拼描述，可重复；与 --control 二选一")
    parser.add_argument("--ref", "--reference", dest="ref", help="参考音频（clone / ultimate）")
    parser.add_argument("--prompt-text", "--ref-text", dest="prompt_text",
                        help="参考音频的逐字文本（ultimate）")
    parser.add_argument("--cfg", type=float, help="CFG 强度 1.0–3.0（默认取配置）")
    parser.add_argument("--steps", "--timesteps", dest="steps", type=int,
                        help="扩散步数 4–30（默认取配置）")
    parser.add_argument("--split", type=int, help="长文本分段字数，0=按标点自动")
    parser.add_argument("--normalize", action=argparse.BooleanOptionalAction, default=None,
                        help="文本正则化（数字/日期）")
    parser.add_argument("--denoise", action=argparse.BooleanOptionalAction, default=None,
                        help="参考音频降噪（需另下 ZipEnhancer）")
    parser.add_argument("--retry", action=argparse.BooleanOptionalAction, default=None,
                        help="异常重试（会改成非流式）")
    parser.add_argument("--stream", action="store_true", help="流式生成：取消更快，但不能重试")
    parser.add_argument("--format", choices=list(FORMATS), help="音频格式，默认按输出后缀")
    parser.add_argument("--model-dir", help="模型目录（默认读配置，再退到 models/VoxCPM2）")
    parser.add_argument("--device", choices=("auto", "cuda", "cpu"), help="推理设备")
    parser.add_argument("--warmup", action="store_true", help="加载后先预热一次（一次性命令不建议）")
    parser.add_argument("--optimize", action="store_true", help="尝试 torch.compile（Windows 通常跳过）")
    parser.add_argument("--json", action="store_true", help="stdout 输出 JSON（batch 为 JSONL）")
    parser.add_argument("-q", "--quiet", action="store_true", help="不打印进度与日志")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="voxcpm",
        description="VoxCPM2 Studio 命令行：本地语音合成，不启动界面与 HTTP 服务",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            '  voxcpm tts "你好，欢迎使用。" -o hi.wav\n'
            "  voxcpm tts 长文.txt --tag 性别年龄=年轻女性 --tag 音色=温柔甜美\n"
            "  voxcpm tts --ref 参考.wav --mode clone 文本.txt --json\n"
            "  Get-Content lines.txt | voxcpm batch --script - --json\n\n"
            "省略子命令时默认 tts：voxcpm \"你好\" -o hi.wav"
        ),
    )
    parser.add_argument("-V", "--version", action="version", version=f"voxcpm {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<命令>")

    p = sub.add_parser("tts", aliases=["say"], help="合成一段语音")
    _add_synth_options(p, with_text=True)
    p.set_defaults(func=cmd_tts)

    p = sub.add_parser("batch", help="批量合成：脚本里一行一条")
    p.add_argument("--script", required=True, help="UTF-8 文本文件；- 表示 stdin")
    _add_synth_options(p, with_text=False)
    p.set_defaults(func=cmd_batch)

    p = sub.add_parser("presets", help="列出声音描述标签与常用组合")
    p.add_argument("--mode", choices=list(MODES), help="只看某一套维度")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.set_defaults(func=cmd_presets)

    p = sub.add_parser("doctor", help="检查模型、显卡、依赖与输出目录")
    p.add_argument("--model-dir", help="检查指定模型目录")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("ops", help="列出能力（读 ops.json）")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.set_defaults(func=cmd_ops)

    return parser


def _with_default_command(argv: list[str]) -> list[str]:
    if not argv:
        return ["tts"] if not sys.stdin.isatty() else []
    if argv[0] in COMMANDS:
        return argv
    if argv[0] in ("-h", "--help", "-V", "--version"):
        return argv
    return ["tts", *argv]


def _prepare_stdio() -> None:
    """重定向到文件时也用 UTF-8，避免中文在某些控制台变成乱码。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _print_json(payload: dict[str, Any]) -> None:
    _write(json.dumps(payload, ensure_ascii=False) + "\n")


def _write(text: str) -> None:
    stream = _OUT or sys.stdout
    stream.write(text)
    stream.flush()


def _report(exc: CliError, ns: argparse.Namespace | None) -> None:
    if getattr(ns, "json", False):
        _print_json(exc.payload())
    sys.stderr.write(f"错误（{exc.code}）：{exc.message}\n")
    if exc.hint:
        sys.stderr.write(f"  → {exc.hint}\n")
    sys.stderr.flush()


def main(argv: list[str] | None = None) -> int:
    global _OUT, _BIN
    _prepare_stdio()
    raw = _with_default_command(list(sys.argv[1:] if argv is None else argv))
    parser = build_parser()
    if not raw:
        parser.print_help()
        return EXIT_OK
    ns = parser.parse_args(raw)
    # 从这里开始 stdout 只留给结果；第三方库的 print 一律去 stderr
    real_stdout = sys.stdout
    _OUT = real_stdout
    _BIN = getattr(real_stdout, "buffer", real_stdout)
    sys.stdout = sys.stderr
    try:
        return int(ns.func(ns) or EXIT_OK)
    except CliError as exc:
        _report(exc, ns)
        return exc.exit_code
    except GenerationCancelled:
        _report(CliError("canceled", "已取消", EXIT_CANCELED), ns)
        return EXIT_CANCELED
    except KeyboardInterrupt:
        sys.stderr.write("\n已中断\n")
        return EXIT_CANCELED
    except BrokenPipeError:
        return EXIT_OK
    finally:
        sys.stdout = real_stdout
        _OUT = _BIN = None


if __name__ == "__main__":
    raise SystemExit(main())
