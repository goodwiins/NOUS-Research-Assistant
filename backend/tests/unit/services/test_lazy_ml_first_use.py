"""GOO-1181: the lazily imported ML packages still work, and degrade, on first use.

A ``None`` entry in ``sys.modules`` makes ``import x`` raise ImportError. An
installed package can also fail with another error, such as OSError for a
missing shared library; ``_break_import`` covers both.
"""

import asyncio
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, List, Tuple

import pytest

from src.services.embedding import embedding_service as emb
from src.services.processing import entity_extraction_service as ent
from src.services.processing import multimodal_processing_service as mm

pytestmark = pytest.mark.unit


class _StubTransformer:
    built: List[Tuple[str, str]] = []

    def __init__(self, name: str, device: str) -> None:
        self.built.append((name, device))

    def get_sentence_embedding_dimension(self) -> int:
        return 7


def _stub_torch(cuda: bool) -> SimpleNamespace:
    return SimpleNamespace(cuda=SimpleNamespace(is_available=lambda: cuda))


def _break_import(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, package: str, error: str
) -> None:
    """Make ``import package`` raise ``error``, once per import attempt."""
    if error == "ImportError":
        monkeypatch.setitem(sys.modules, package, None)
        return
    (tmp_path / f"{package}.py").write_text(f"raise {error}('broken install')\n")
    monkeypatch.syspath_prepend(tmp_path)
    monkeypatch.delitem(sys.modules, package, raising=False)


_BROKEN = pytest.mark.parametrize("error", ["ImportError", "OSError", "RuntimeError"])


@pytest.mark.parametrize("cuda, device", [(True, "cuda"), (False, "cpu")])
def test_first_local_use_builds_the_sentence_transformer(
    monkeypatch: pytest.MonkeyPatch, cuda: bool, device: str
) -> None:
    monkeypatch.setattr(_StubTransformer, "built", [])
    monkeypatch.setattr(emb, "_MODEL_CACHE", {})
    monkeypatch.setitem(sys.modules, "torch", _stub_torch(cuda))
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=_StubTransformer),
    )

    service = emb.EmbeddingService()
    assert _StubTransformer.built == []
    service._ensure_local_model()

    assert _StubTransformer.built == [(service.model_name, device)]
    assert service._local_dimension == 7
    assert service.use_simple_fallback is False


@_BROKEN
@pytest.mark.parametrize("broken", ["torch", "sentence_transformers"])
def test_unimportable_package_falls_back_to_the_simple_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    broken: str,
    error: str,
) -> None:
    emb._warn_import_failed.cache_clear()
    monkeypatch.setitem(sys.modules, "torch", _stub_torch(False))
    monkeypatch.setitem(
        sys.modules,
        "sentence_transformers",
        SimpleNamespace(SentenceTransformer=_StubTransformer),
    )
    _break_import(monkeypatch, tmp_path, broken, error)

    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            service = emb.EmbeddingService()
            service._ensure_local_model()
            assert service.use_simple_fallback is True
            assert service.device == "cpu"

    warnings = [r for r in caplog.records if "failed to import" in r.getMessage()]
    assert len(warnings) == 1
    assert warnings[0].exc_info is None


def test_model_info_does_not_import_torch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Semantic search calls it on the event loop to resolve the provider."""

    def _fail(_self: emb.EmbeddingService) -> str:
        raise AssertionError("get_model_info resolved the device")

    monkeypatch.setattr(emb.EmbeddingService, "device", property(_fail))

    assert emb.EmbeddingService().get_model_info()["device"] is None


def test_first_entity_service_loads_the_spacy_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(
        sys.modules, "spacy", SimpleNamespace(load=lambda name: f"nlp:{name}")
    )

    assert ent.EntityExtractionService().nlp == "nlp:en_core_web_sm"


def _run_video(service: mm.MultimodalProcessingService, path: str) -> Any:
    document: Any = SimpleNamespace(file_path=path, id="d")
    return asyncio.run(service.process_video(document, None))  # type: ignore[arg-type]


def test_video_step_imports_cv2_on_first_use(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    opened: List[str] = []

    class _Capture:
        def __init__(self, path: str) -> None:
            opened.append(path)

        def isOpened(self) -> bool:
            return False

        def release(self) -> None:
            return None

    video = tmp_path / "clip.mp4"
    video.write_bytes(b"x")
    monkeypatch.setattr(mm, "VIDEO_PROCESSING_AVAILABLE", True)
    monkeypatch.setitem(sys.modules, "cv2", SimpleNamespace(VideoCapture=_Capture))
    service = object.__new__(mm.MultimodalProcessingService)

    assert _run_video(service, str(video))["format"] == "MP4"
    assert opened == [str(video)]


@_BROKEN
def test_unimportable_cv2_reports_the_steps_as_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    error: str,
) -> None:
    mm._warn_cv2_import_failed.cache_clear()
    monkeypatch.setattr(mm, "VIDEO_PROCESSING_AVAILABLE", True)
    monkeypatch.setattr(mm, "IMAGE_PROCESSING_AVAILABLE", True)
    _break_import(monkeypatch, tmp_path, "cv2", error)
    service = object.__new__(mm.MultimodalProcessingService)
    document: Any = SimpleNamespace(file_path="unused", id="d")
    job: Any = None

    assert _run_video(service, "unused") == {
        "error": "Video processing libraries not available"
    }
    assert asyncio.run(service.extract_video_frames(document, job)) == {
        "error": "Video processing not available"
    }
    assert asyncio.run(service.process_image(document, job)) == {
        "error": "Image processing libraries not available"
    }
    warnings = [r for r in caplog.records if "failed to import" in r.getMessage()]
    assert [r.levelname for r in warnings] == ["WARNING"]
