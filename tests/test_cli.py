"""命令行契约测试：不需要 GPU、不加载模型。

覆盖 AGENT.md 里 agent 真正依赖的部分：JSON 信封、stdout 纪律、退出码、批量跳过。
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from voxcpm_studio import cli  # noqa: E402
from voxcpm_studio.config import AppConfig  # noqa: E402
from voxcpm_studio.engine import GenerationCancelled, GenerationResult  # noqa: E402


class FakeEngine:
    """按 TTSEngine 的调用形状返回固定波形。"""

    is_loaded = False
    torch_device = "cpu"

    def __init__(self, seconds: float = 0.1, fail: Exception | None = None) -> None:
        self.seconds = seconds
        self.fail = fail
        self.calls: list[dict] = []

    def load(self, model_dir, device="auto", use_denoiser=False, optimize=False,
             warmup=True, log=None):
        self.is_loaded = True
        self.device = device

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail is not None:
            raise self.fail
        callback = kwargs.get("on_progress")
        if callback:
            callback(1, 1, self.seconds)
        sample_rate = 48000
        frames = int(sample_rate * self.seconds)
        wav = (np.sin(np.linspace(0, 50, frames)) * 0.05).astype(np.float32)
        return GenerationResult(wav=wav, sample_rate=sample_rate, elapsed=1.0,
                                audio_seconds=self.seconds, segments=1)


@pytest.fixture
def model_dir(tmp_path: Path) -> Path:
    path = tmp_path / "model"
    path.mkdir()
    (path / "config.json").write_text("{}", encoding="utf-8")
    return path


def ns_for(argv: list[str]):
    return cli.build_parser().parse_args(argv)


def read_json_lines(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


# ------------------------------------------------------------------ #
# 参数映射
# ------------------------------------------------------------------ #
def test_omitted_subcommand_defaults_to_tts():
    assert cli._with_default_command(["你好"]) == ["tts", "你好"]
    assert cli._with_default_command(["batch"]) == ["batch"]
    assert cli._with_default_command(["--help"]) == ["--help"]


def test_mode_is_inferred_from_inputs():
    assert cli.infer_mode(None, None, None) == "design"
    assert cli.infer_mode(None, "ref.wav", None) == "clone"
    assert cli.infer_mode(None, "ref.wav", "原文") == "ultimate"
    with pytest.raises(cli.CliError) as exc:
        cli.infer_mode("clone", None, None)
    assert exc.value.exit_code == cli.EXIT_USAGE


def test_ultimate_requires_prompt_text():
    with pytest.raises(cli.CliError) as exc:
        cli.infer_mode("ultimate", "ref.wav", None)
    assert exc.value.code == "missing_prompt_text"


def test_tags_follow_dimension_order():
    tags = ["口音=台湾腔", "性别年龄=年轻女性", "音色=温柔甜美"]
    assert cli.compose_tags(tags, "design") == "年轻女性，温柔甜美，台湾腔"


def test_tags_reject_unknown_dimension_and_value():
    with pytest.raises(cli.CliError) as exc:
        cli.compose_tags(["音色=不存在"], "design")
    assert exc.value.code == "bad_tag"
    with pytest.raises(cli.CliError):
        cli.compose_tags(["性别年龄=年轻女性"], "clone")


def test_params_are_validated_against_official_range():
    cfg = AppConfig()
    with pytest.raises(cli.CliError):
        cli.build_params(ns_for(["tts", "x", "--steps", "2"]), cfg)
    with pytest.raises(cli.CliError):
        cli.build_params(ns_for(["tts", "x", "--cfg", "5"]), cfg)
    params = cli.build_params(ns_for(["tts", "x", "--stream"]), cfg)
    assert params.retry_badcase is False


# ------------------------------------------------------------------ #
# 单条合成
# ------------------------------------------------------------------ #
def test_tts_writes_file_and_single_json_line(tmp_path, model_dir, capsys):
    out = tmp_path / "a.wav"
    ns = ns_for(["tts", "你好", "-o", str(out), "--json",
                 "--model-dir", str(model_dir)])
    assert cli.cmd_tts(ns, engine=FakeEngine()) == cli.EXIT_OK

    captured = capsys.readouterr()
    assert captured.out.count("\n") == 1
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert Path(payload["file"]) == out
    assert payload["seconds"] == 0.1
    assert out.is_file() and out.stat().st_size > 0


def test_tts_text_mode_prints_only_the_path(tmp_path, model_dir, capsys):
    out = tmp_path / "b.wav"
    ns = ns_for(["tts", "你好", "-o", str(out), "--model-dir", str(model_dir)])
    assert cli.cmd_tts(ns, engine=FakeEngine()) == cli.EXIT_OK
    assert capsys.readouterr().out.strip() == str(out)


def test_tts_json_error_still_returns_json(tmp_path, capsys):
    code = cli.main(["tts", "你好", "--json", "-o", str(tmp_path / "x.wav"),
                     "--model-dir", str(tmp_path / "missing")])
    assert code == cli.EXIT_MODEL
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == "model_missing"


def test_tts_cancel_returns_130(tmp_path, model_dir, capsys):
    out = tmp_path / "c.wav"
    ns = ns_for(["tts", "你好", "-o", str(out), "--json",
                 "--model-dir", str(model_dir)])
    with pytest.raises(cli.CliError) as exc:
        cli.cmd_tts(ns, engine=FakeEngine(fail=GenerationCancelled(0.0)))
    assert exc.value.exit_code == cli.EXIT_CANCELED
    assert not out.exists()


def test_output_format_follows_suffix(tmp_path, model_dir, capsys):
    out = tmp_path / "d.flac"
    ns = ns_for(["tts", "你好", "-o", str(out), "--json",
                 "--model-dir", str(model_dir)])
    assert cli.cmd_tts(ns, engine=FakeEngine()) == cli.EXIT_OK
    import soundfile as sf

    info = sf.info(str(out))
    assert info.format == "FLAC"


def test_audio_bytes_is_decodable():
    result = FakeEngine().generate()
    data = cli.audio_bytes(result, "wav")
    import soundfile as sf

    wav, rate = sf.read(io.BytesIO(data))
    assert rate == result.sample_rate
    assert len(wav) == len(result.wav)


# ------------------------------------------------------------------ #
# 批量
# ------------------------------------------------------------------ #
def test_batch_writes_one_file_per_line(tmp_path, model_dir, capsys):
    script = tmp_path / "lines.txt"
    script.write_text("第一句。\n\n# 注释\n第二句。\n第三句。\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    ns = ns_for(["batch", "--script", str(script), "-o", str(out_dir), "--json",
                 "--model-dir", str(model_dir)])
    engine = FakeEngine()

    assert cli.cmd_batch(ns, engine=engine) == cli.EXIT_OK
    rows = read_json_lines(capsys.readouterr().out)
    items = [r for r in rows if not r.get("summary")]
    summary = rows[-1]

    assert len(items) == 3 and len(engine.calls) == 3
    assert summary["summary"] is True
    assert summary["done"] == 3 and summary["failed"] == 0
    assert [p.name for p in sorted(out_dir.iterdir())] == ["001.wav", "002.wav", "003.wav"]


def test_batch_skip_existing_resumes(tmp_path, model_dir, capsys):
    script = tmp_path / "lines.txt"
    script.write_text("一。\n二。\n", encoding="utf-8")
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    (out_dir / "001.wav").write_bytes(b"done")

    ns = ns_for(["batch", "--script", str(script), "-o", str(out_dir), "--json",
                 "--skip-existing", "--model-dir", str(model_dir)])
    engine = FakeEngine()
    assert cli.cmd_batch(ns, engine=engine) == cli.EXIT_OK

    rows = read_json_lines(capsys.readouterr().out)
    assert rows[-1]["skipped"] == 1 and rows[-1]["done"] == 1
    assert len(engine.calls) == 1


def test_batch_continues_after_failure(tmp_path, model_dir, capsys):
    script = tmp_path / "lines.txt"
    script.write_text("一。\n二。\n", encoding="utf-8")

    class Flaky(FakeEngine):
        def generate(self, **kwargs):
            if len(self.calls) == 0:
                self.calls.append(kwargs)
                raise RuntimeError("boom")
            return super().generate(**kwargs)

    ns = ns_for(["batch", "--script", str(script), "-o", str(tmp_path / "o"),
                 "--json", "--model-dir", str(model_dir)])
    assert cli.cmd_batch(ns, engine=Flaky()) == cli.EXIT_GEN
    rows = read_json_lines(capsys.readouterr().out)
    assert rows[-1]["failed"] == 1 and rows[-1]["done"] == 1


# ------------------------------------------------------------------ #
# 元信息
# ------------------------------------------------------------------ #
def test_ops_matches_ops_json(capsys):
    assert cli.main(["ops", "--json"]) == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    expected = json.loads((ROOT / "ops.json").read_text(encoding="utf-8"))
    assert payload["ops"] == expected["ops"]


def test_presets_json_is_complete(capsys):
    assert cli.main(["presets", "--json"]) == cli.EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["design"] and payload["clone"] and payload["quick_combos"]
