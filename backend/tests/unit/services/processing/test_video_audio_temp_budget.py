"""Video audio decoding must have a finite work budget and always clean up."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.services.processing import video_processing_service as mod
from src.services.processing.audio_processing_service import AudioProcessingService

pytestmark = pytest.mark.unit


def _metadata(duration: float = 30.0) -> dict:
    return {
        "duration": duration,
        "duration_verified": True,
        "audio_streams": [{}],
    }


def _temporary_wavs_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    named_temp = mod.tempfile.NamedTemporaryFile
    monkeypatch.setattr(
        mod.tempfile,
        "NamedTemporaryFile",
        lambda **kwargs: named_temp(dir=tmp_path, **kwargs),
    )


@pytest.mark.parametrize("duration", [3600.1, float("inf"), float("nan")])
def test_invalid_duration_stops_before_video_analysis(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, duration: float
) -> None:
    video = tmp_path / "upload.mp4"
    video.write_bytes(b"video")
    service = mod.VideoProcessingService()
    monkeypatch.setattr(
        service, "_extract_video_metadata", lambda _path: _metadata(duration)
    )
    analyze = Mock(side_effect=AssertionError("video work must not start"))
    monkeypatch.setattr(service, "_analyze_video_content", analyze)

    with pytest.raises(ValueError):
        service.process_video(str(video))

    analyze.assert_not_called()


def test_unverified_duration_does_not_create_audio_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _temporary_wavs_in(tmp_path, monkeypatch)
    service = mod.VideoProcessingService()

    result = service._extract_and_analyze_audio(
        "upload.mp4", {**_metadata(), "duration_verified": False}
    )

    assert "could not be verified" in result["error"]
    assert list(tmp_path.glob("*.wav")) == []


def test_ffprobe_duration_is_verified_with_string_sample_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "upload.mp4"
    video.write_bytes(b"video")
    probe = {
        "format": {"duration": "3.5", "bit_rate": "1000", "size": "5"},
        "streams": [{"codec_type": "audio", "sample_rate": "44100", "channels": 1}],
    }
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps(probe), stderr=""
        ),
    )

    metadata = mod.VideoProcessingService()._extract_video_metadata(str(video))

    assert metadata["duration_verified"] is True
    assert metadata["duration"] == 3.5
    assert metadata["audio_streams"][0]["sample_rate"] == 44100


def test_optional_ffprobe_fields_do_not_invalidate_verified_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "upload.mp4"
    video.write_bytes(b"video")
    probe = {
        "format": {"duration": "3.5", "bit_rate": "N/A", "size": "N/A"},
        "streams": [{"codec_type": "audio", "sample_rate": "N/A"}],
    }
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps(probe), stderr=""
        ),
    )

    service = mod.VideoProcessingService()
    metadata = service._extract_video_metadata(str(video))

    service._validate_duration(metadata)
    assert metadata["duration_verified"] is True
    assert metadata["bit_rate"] == 0
    assert metadata["size"] == 0
    assert metadata["audio_streams"][0]["sample_rate"] == 0


def test_malformed_optional_chapter_does_not_invalidate_verified_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "upload.mp4"
    video.write_bytes(b"video")
    probe = {
        "format": {"duration": "3.5"},
        "chapters": [{"start": "0.0", "end": "3.5"}],
    }
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps(probe), stderr=""
        ),
    )

    service = mod.VideoProcessingService()
    metadata = service._extract_video_metadata(str(video))

    service._validate_duration(metadata)
    assert metadata["duration_verified"] is True
    assert metadata["duration"] == 3.5


@pytest.mark.parametrize(
    ("frame_rate", "bit_rate", "expected_rate", "expected_bit_rate"),
    [
        ("25/1", "100000", 25.0, 100000),
        ("30000/1001", "8000000", 30000 / 1001, 8000000),
        ("0/0", "N/A", 0.0, 0),
        ("N/A", "-10", 0.0, 0),
        ("1e999", "1e999", 0.0, 0),
        ("9" * 200, "9" * 200, 0.0, 0),
    ],
)
def test_video_stream_numeric_fields_reach_content_and_audio_analysis(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    frame_rate: str,
    bit_rate: str,
    expected_rate: float,
    expected_bit_rate: int,
) -> None:
    video = tmp_path / "upload.mp4"
    video.write_bytes(b"video")
    probe = {
        "format": {"duration": "3.5"},
        "streams": [
            {
                "codec_type": "video",
                "width": 1920,
                "height": 1080,
                "r_frame_rate": frame_rate,
                "bit_rate": bit_rate,
            },
            {"codec_type": "audio", "sample_rate": "44100"},
        ],
    }
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(
            returncode=0, stdout=json.dumps(probe), stderr=""
        ),
    )
    service = mod.VideoProcessingService()
    audio = Mock(return_value={"transcribed": True})
    monkeypatch.setattr(service, "_extract_and_analyze_audio", audio)
    monkeypatch.setattr(service, "_extract_keyframes", lambda _path: {"keyframes": []})

    result = service.process_video(str(video))

    assert result["metadata"]["duration_verified"] is True
    assert result["metadata"]["video_streams"][0]["frame_rate"] == pytest.approx(
        expected_rate
    )
    assert result["metadata"]["video_streams"][0]["bit_rate"] == expected_bit_rate
    assert result["content_analysis"]["video_type"] == "1080p_standard"
    assert isinstance(result["quality_score"], (int, float))
    audio.assert_called_once()


def test_ffprobe_failure_does_not_trust_size_based_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = tmp_path / "upload.mp4"
    video.write_bytes(b"video")
    monkeypatch.setattr(
        mod.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=1, stderr="bad file"),
    )
    service = mod.VideoProcessingService()

    metadata = service._extract_video_metadata(str(video))

    assert metadata["duration_verified"] is False
    with pytest.raises(ValueError, match="could not be verified"):
        service._validate_duration(metadata)


@pytest.mark.parametrize("failure", ["nonzero", "timeout"])
def test_failed_ffmpeg_removes_partial_wav(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    _temporary_wavs_in(tmp_path, monkeypatch)
    service = mod.VideoProcessingService()

    def failed_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        Path(cmd[-2]).write_bytes(b"partial decoded audio")
        assert cmd[cmd.index("-fs") + 1] == str(service.max_audio_bytes)
        assert cmd[cmd.index("-t") + 1] == str(service.max_video_duration)
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 120)
        return SimpleNamespace(returncode=1, stderr="invalid stream")

    monkeypatch.setattr(mod.subprocess, "run", failed_run)
    result = service._extract_and_analyze_audio("upload.mp4", _metadata())

    assert result["extracted"] is False
    assert result["error"]
    assert list(tmp_path.glob("*.wav")) == []


def test_decoded_size_cap_prevents_transcription_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _temporary_wavs_in(tmp_path, monkeypatch)
    service = mod.VideoProcessingService()
    service.max_audio_bytes = 8
    transcribe = Mock(side_effect=AssertionError("oversized WAV must not be read"))
    monkeypatch.setattr(AudioProcessingService, "process_audio", transcribe)

    def oversized_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        Path(cmd[-2]).write_bytes(b"x" * 8)
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(mod.subprocess, "run", oversized_run)
    result = service._extract_and_analyze_audio("upload.mp4", _metadata())

    assert result["extracted"] is False
    assert "exceeds the processing limit" in result["error"]
    transcribe.assert_not_called()
    assert list(tmp_path.glob("*.wav")) == []


def test_short_video_transcribes_and_removes_wav(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _temporary_wavs_in(tmp_path, monkeypatch)
    service = mod.VideoProcessingService()
    monkeypatch.setattr(AudioProcessingService, "__init__", lambda _self: None)
    monkeypatch.setattr(
        AudioProcessingService,
        "process_audio",
        lambda _self, _path: {
            "transcription": "hello",
            "metadata": {"duration": 1},
            "quality_analysis": {},
        },
    )

    def successful_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        Path(cmd[-2]).write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(mod.subprocess, "run", successful_run)
    result = service._extract_and_analyze_audio("upload.mp4", _metadata())

    assert result["transcribed"] is True
    assert result["transcription_results"] == "hello"
    assert list(tmp_path.glob("*.wav")) == []


def test_transcription_failure_removes_wav(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _temporary_wavs_in(tmp_path, monkeypatch)
    service = mod.VideoProcessingService()
    monkeypatch.setattr(AudioProcessingService, "__init__", lambda _self: None)
    monkeypatch.setattr(
        AudioProcessingService,
        "process_audio",
        Mock(side_effect=RuntimeError("transcriber failed")),
    )

    def successful_run(cmd: list[str], **_kwargs: object) -> SimpleNamespace:
        Path(cmd[-2]).write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(mod.subprocess, "run", successful_run)
    result = service._extract_and_analyze_audio("upload.mp4", _metadata())

    assert result["transcribed"] is False
    assert "transcriber failed" in result["transcription_error"]
    assert list(tmp_path.glob("*.wav")) == []
