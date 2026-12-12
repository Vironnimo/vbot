"""The wake phrase model catalog and the multi-phrase engine.

Scripted tests replace the openWakeWord feature stream and phrase heads
through the engine's model factories; the real-audio tests at the end run the
bundled models on recorded phrases.
"""

from __future__ import annotations

import hashlib
import json
import wave
from collections.abc import Callable, Iterable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import numpy as np
import pytest

from core.utils import model_files
from desktop.wakeword import engine as engine_module
from desktop.wakeword._speech_detection import SpeechDetector, SpeechGate
from desktop.wakeword.config import MAX_ACTIVE_PHRASES, PhraseConfig
from desktop.wakeword.engine import (
    DETECTOR_KIND_TFLITE_HEAD,
    MAX_CUSTOM_WAKEWORD_MODEL_BYTES,
    REFRACTORY_CHUNKS,
    MockWakewordEngine,
    MultiWakewordEngine,
    WakewordEngine,
    WakewordMatch,
    WakewordModelCatalog,
    WakewordModelDescriptor,
    WakewordModelError,
)

BUILTIN_IDS = [
    "builtin/okay_nabu",
    "builtin/hey_nabu",
    "builtin/hey_jarvis",
    "builtin/hey_mycroft",
    "builtin/hey_rhasspy",
    "builtin/alexa",
]
OKAY, HEY = "builtin/okay_nabu", "builtin/hey_nabu"
NABU_IDS = (OKAY, HEY)
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "wakeword"


class ScriptedFeatures:
    """Feature stream double: every chunk yields ``frames`` feature frames."""

    def __init__(self, frames: int = 1) -> None:
        self.frames = frames
        self.chunks: list[bytes] = []
        self.closed = False
        self.resets = 0

    def process(self, chunk: bytes, *, active: bool) -> list[str]:
        self.chunks.append(chunk)
        return [f"features-{len(self.chunks)}-{frame}" for frame in range(self.frames)]

    def close(self) -> None:
        self.closed = True

    def reset(self) -> None:
        self.resets += 1


class ScriptedHead:
    """Phrase head double answering each feature frame with the next scripted score."""

    def __init__(self, scores: Iterable[float] = (), *, constant: float | None = None) -> None:
        self._scores = iter(scores)
        self._constant = constant
        self.frames: list[str] = []
        self.closed = False
        self.window_size = 16

    def scores(self, frames: list[str]) -> list[float]:
        self.frames.extend(frames)
        return [
            self._constant if self._constant is not None else next(self._scores) for _ in frames
        ]

    def close(self) -> None:
        self.closed = True


class ScriptedModels:
    """Installs scripted features and heads; heads are keyed by model id."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.features = ScriptedFeatures()
        self.heads: dict[str, ScriptedHead] = {}
        self.created: list[WakewordModelDescriptor] = []
        monkeypatch.setattr(engine_module, "_create_feature_stream", self._features)
        monkeypatch.setattr(engine_module, "_create_phrase_head", self._head)

    def _features(self, window_size: int) -> ScriptedFeatures:
        assert window_size == max(head.window_size for head in self.heads.values())
        return self.features

    def _head(self, descriptor: WakewordModelDescriptor) -> ScriptedHead:
        self.created.append(descriptor)
        return self.heads.setdefault(descriptor.id, ScriptedHead(constant=0.0))


@pytest.fixture
def models(monkeypatch: pytest.MonkeyPatch) -> ScriptedModels:
    return ScriptedModels(monkeypatch)


@pytest.fixture
def catalog(tmp_path: Path) -> WakewordModelCatalog:
    return WakewordModelCatalog(tmp_path / "settings.json")


def _started(
    catalog: WakewordModelCatalog,
    phrases: list[PhraseConfig],
    score_listener: Callable[[dict[str, float]], None] | None = None,
) -> MultiWakewordEngine:
    engine = catalog.create_engine(phrases, score_listener=score_listener)
    engine.start()
    return engine


# -- Catalog -------------------------------------------------------------------------


def test_catalog_lists_downloads_and_one_offline_starter(catalog: WakewordModelCatalog) -> None:
    models = [model.to_dict() for model in catalog.list_models()]
    assert set(BUILTIN_IDS) <= {model["id"] for model in models}
    assert [model["id"] for model in models if model["installed"]] == [HEY]
    assert [model["id"] for model in models if model["bundled"]] == [HEY]
    for model in models:
        assert (model["source"], model["format"], model["removable"]) == (
            "catalog",
            "tflite",
            False,
        )
        assert model["kind"] == DETECTOR_KIND_TFLITE_HEAD
        assert "target" not in model and "url" not in model
    overlaps = {model["id"]: model["overlaps"] for model in models}
    assert overlaps[OKAY] == [HEY]
    assert overlaps[HEY] == [OKAY]


def test_bundled_hey_nabu_model_has_pinned_checksum(catalog: WakewordModelCatalog) -> None:
    model_path = Path(catalog.resolve(HEY).target)

    assert model_path.name == "hey_nabu_v2.tflite"
    assert hashlib.sha256(model_path.read_bytes()).hexdigest() == (
        "ce18b69e1bddfb56e70fe739d6ca0f423f70a6e710f05b376baf6a3625689234"
    )


@pytest.mark.parametrize(
    "response",
    ["valid", "busy-staging", "checksum", "short", "oversized", "http-error", "invalid-model"],
)
def test_catalog_installs_verified_models_atomically_and_reuses_downloads(
    catalog: WakewordModelCatalog,
    models: ScriptedModels,
    monkeypatch: pytest.MonkeyPatch,
    response: str,
) -> None:
    model_id = "catalog/computer"
    content = b"a-compatible-model"
    entry = engine_module._CATALOG_BY_ID[model_id]
    monkeypatch.setitem(entry, "sha256", hashlib.sha256(content).hexdigest())
    monkeypatch.setitem(entry, "size_bytes", len(content))
    monkeypatch.setattr(engine_module, "_legacy_model_directories", lambda *_args: ())
    monkeypatch.setattr(model_files, "_RETRY_PAUSE_S", 0.0)
    target = Path(catalog.resolve(model_id).target)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"previous-incomplete-download")
    requests: list[httpx.Request] = []

    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        bodies = {
            "checksum": b"x" * len(content),
            "short": content[:-1],
            "oversized": content + b"!",
        }
        return httpx.Response(
            503 if response == "http-error" else 200, content=bodies.get(response, content)
        )

    client = httpx.Client
    monkeypatch.setattr(
        engine_module, "_download_client", lambda: client(transport=httpx.MockTransport(serve))
    )
    if response == "invalid-model":

        def invalid(_descriptor: Any) -> Any:
            raise ValueError("incompatible shape")

        monkeypatch.setattr(engine_module, "_create_phrase_head", invalid)
    if response == "busy-staging":
        staging = target.parent / ".downloads" / entry["sha256"]
        staging.mkdir(parents=True)
        (staging / "busy").touch()
    if response in {"valid", "busy-staging"}:
        assert catalog.install_model(model_id).installed
        assert catalog.resolve(model_id).installed
        assert target.read_bytes() == content
        assert catalog.install_model(model_id).installed
    else:
        with pytest.raises(WakewordModelError):
            catalog.install_model(model_id)
        assert target.read_bytes() == b"previous-incomplete-download"
        assert not catalog.resolve(model_id).installed
    assert len(requests) == (4 if response in {"short", "http-error"} else 1)
    assert str(requests[0].url) == entry["url"]
    assert list(target.parent.glob("*.tflite")) == [target]


@pytest.mark.parametrize("source", ["current-runtime", "previous-version", "corrupt"])
def test_catalog_adopts_selected_legacy_heads_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
) -> None:
    content = b"pinned-model"
    entry = engine_module._CATALOG_BY_ID[OKAY]
    monkeypatch.setitem(entry, "sha256", hashlib.sha256(content).hexdigest())
    monkeypatch.setitem(entry, "size_bytes", len(content))
    versions = tmp_path / "versions"
    legacy = versions / "previous/runtime/Lib/site-packages/pyopen_wakeword/models"
    legacy.mkdir(parents=True)
    (legacy / "okay_nabu.tflite").write_bytes(content if source != "corrupt" else b"wrong-bytes")
    monkeypatch.setattr(
        engine_module,
        "_legacy_model_directories",
        lambda _id: (legacy,) if source == "current-runtime" else (),
    )

    def refuse(*_args: Any) -> Any:
        pytest.fail("Local migration must not open HTTP or load the native stack")

    monkeypatch.setattr(engine_module, "_download_client", refuse)
    monkeypatch.setattr(engine_module, "_create_phrase_head", refuse)
    catalog = WakewordModelCatalog(
        tmp_path / "settings.json",
        versions_directory=versions if source != "current-runtime" else None,
    )

    catalog.adopt_existing_models([OKAY])

    assert catalog.resolve(OKAY).installed == (source != "corrupt")
    assert not catalog.resolve("builtin/hey_jarvis").installed


@pytest.mark.parametrize("corrupt", [False, True])
def test_catalog_never_runs_an_unverified_cached_head(
    catalog: WakewordModelCatalog,
    monkeypatch: pytest.MonkeyPatch,
    corrupt: bool,
) -> None:
    target = Path(catalog.resolve(OKAY).target)
    if corrupt:
        target.parent.mkdir(parents=True)
        target.write_bytes(Path(catalog.resolve(HEY).target).read_bytes())
    monkeypatch.setattr(engine_module, "_create_feature_stream", ScriptedFeatures)
    engine = catalog.create_engine([PhraseConfig(OKAY)])
    with pytest.raises(WakewordModelError) as error:
        engine.start()
    assert error.value.error_code == "wakeword_model_unavailable"


def test_catalog_imports_validates_and_resolves_a_custom_model(
    catalog: WakewordModelCatalog, models: ScriptedModels
) -> None:
    imported = catalog.import_model(r"C:\downloads\hey_computer-v1.tflite", b"tflite-bytes")

    assert imported.id.startswith("custom/")
    assert (imported.label, imported.format, imported.removable) == (
        "hey computer v1",
        "tflite",
        True,
    )
    assert Path(imported.target).read_bytes() == b"tflite-bytes"
    assert catalog.resolve(imported.id) == imported
    metadata = json.loads(Path(imported.target).with_suffix(".json").read_text(encoding="utf-8"))
    assert metadata["id"] == imported.id
    assert metadata["filename"] == Path(imported.target).name
    assert metadata["format"] == "tflite"
    # The import loaded the file once as a detector before storing it, then released it.
    [validated] = models.created
    assert validated.builtin is False
    assert Path(validated.target).parent == Path(imported.target).parent
    assert models.heads[validated.id].closed
    listed = {model.id: model.to_dict() for model in catalog.list_models()}
    assert listed[imported.id]["kind"] == DETECTOR_KIND_TFLITE_HEAD
    assert listed[imported.id]["overlaps"] == []


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("model.onnx", b"data"),
        ("model.tflite", b""),
        ("", b"data"),
        ("large.tflite", b"x" * (MAX_CUSTOM_WAKEWORD_MODEL_BYTES + 1)),
    ],
    ids=["not-tflite", "empty", "no-name", "oversized"],
)
def test_catalog_rejects_invalid_imports(
    catalog: WakewordModelCatalog, models: ScriptedModels, filename: str, content: bytes
) -> None:
    with pytest.raises(WakewordModelError):
        catalog.import_model(filename, content)

    assert models.created == []


def test_catalog_cleans_up_a_model_that_fails_validation(
    tmp_path: Path, catalog: WakewordModelCatalog, monkeypatch: pytest.MonkeyPatch
) -> None:
    def reject(_descriptor: WakewordModelDescriptor) -> None:
        raise WakewordModelError("bad model")

    monkeypatch.setattr(engine_module, "_create_phrase_head", reject)

    with pytest.raises(WakewordModelError, match="not a compatible TFLite wakeword model"):
        catalog.import_model("bad.tflite", b"not-tflite")

    assert list((tmp_path / "wakewords").iterdir()) == []


@pytest.mark.parametrize(
    ("input_type", "output_type", "accepted"),
    [(1, 1, True), (2, 1, False), (1, 2, False)],
    ids=["float32", "integer-input", "integer-output"],
)
def test_catalog_requires_float32_phrase_tensors(
    tmp_path: Path,
    catalog: WakewordModelCatalog,
    monkeypatch: pytest.MonkeyPatch,
    input_type: int,
    output_type: int,
    accepted: bool,
) -> None:
    from desktop.wakeword import _openwakeword

    closed: list[bool] = []
    # int32 and float32 have the same byte width: shape and byte counts alone
    # cannot validate an imported model's input and output contract.
    interpreter = SimpleNamespace(
        input_shape=lambda: (1, 16, 96),
        input_bytes=16 * 96 * 4,
        output_bytes=4,
        input_type=input_type,
        output_type=output_type,
        close=lambda: closed.append(True),
    )
    monkeypatch.setattr(_openwakeword, "_tflite", lambda: None)
    monkeypatch.setattr(_openwakeword, "_Interpreter", lambda *_args: interpreter)

    if accepted:
        imported = catalog.import_model("phrase.tflite", b"model")
        assert catalog.resolve(imported.id) == imported
    else:
        with pytest.raises(WakewordModelError) as error:
            catalog.import_model("phrase.tflite", b"model")
        assert error.value.error_code == "wakeword_model_invalid"
        assert list((tmp_path / "wakewords").iterdir()) == []
    assert closed == [True]


@pytest.mark.parametrize("metadata_kind", ["obsolete-format", "invalid-json", "invalid-utf8"])
def test_catalog_ignores_obsolete_or_tampered_custom_metadata(
    tmp_path: Path, metadata_kind: str
) -> None:
    model_dir = tmp_path / "wakewords"
    model_dir.mkdir()
    token = "a" * 32
    (model_dir / f"{token}.tflite").write_bytes(b"model")
    (model_dir / f"{token}.json").write_text(
        json.dumps(
            {
                "id": f"custom/{token}",
                "label": "Legacy",
                "filename": f"{token}.tflite",
                "format": "onnx",
            }
        ),
        encoding="utf-8",
    )

    if metadata_kind == "invalid-json":
        (model_dir / f"{token}.json").write_text("{", encoding="utf-8")
    elif metadata_kind == "invalid-utf8":
        (model_dir / f"{token}.json").write_bytes(b"\xff")

    catalog = WakewordModelCatalog(tmp_path / "settings.json")
    assert all(model.source == "catalog" for model in catalog.list_models())
    assert catalog.resolve(OKAY).id == OKAY
    with pytest.raises(WakewordModelError) as error:
        catalog.resolve(f"custom/{token}")
    assert error.value.error_code == "wakeword_model_unavailable"


def test_catalog_deletes_only_imported_models(
    catalog: WakewordModelCatalog, models: ScriptedModels
) -> None:
    imported = catalog.import_model("computer.tflite", b"tflite")

    catalog.delete_model(imported.id)

    assert all(model.source == "catalog" for model in catalog.list_models())
    assert not Path(imported.target).exists()
    with pytest.raises(WakewordModelError) as rejected:
        catalog.delete_model(OKAY)
    assert rejected.value.error_code == "wakeword_model_delete_failed"


@pytest.mark.parametrize(
    ("phrases", "message"),
    [
        ([], None),
        ([PhraseConfig(OKAY), PhraseConfig(OKAY)], None),
        ([PhraseConfig(OKAY), PhraseConfig(HEY), PhraseConfig("builtin/unknown")], None),
        (
            [PhraseConfig(f"custom/{index}") for index in range(MAX_ACTIVE_PHRASES + 1)],
            f"between 1 and {MAX_ACTIVE_PHRASES}",
        ),
        ([7], None),
    ],
    ids=["none", "duplicate", "unknown", "over-the-limit-before-resolving", "not-a-phrase"],
)
def test_catalog_rejects_invalid_active_phrase_sets(
    catalog: WakewordModelCatalog, phrases: list[Any], message: str | None
) -> None:
    with pytest.raises(WakewordModelError, match=message):
        catalog.create_engine(phrases)


def test_catalog_hosts_the_maximum_number_of_phrases_with_own_sensitivities(
    catalog: WakewordModelCatalog, models: ScriptedModels
) -> None:
    imported = [catalog.import_model(f"phrase{index}.tflite", b"tflite") for index in range(2)]
    model_ids = [*BUILTIN_IDS, *(model.id for model in imported)]
    assert len(model_ids) == MAX_ACTIVE_PHRASES
    phrases = [
        PhraseConfig(model_id, 0.1 * (index + 1)) for index, model_id in enumerate(model_ids)
    ]
    # A higher raw score (0.7 over threshold 0.4) loses to the better
    # score-to-threshold ratio (0.5 over threshold 0.2).
    models.heads.clear()
    models.heads[model_ids[5]] = ScriptedHead(constant=0.7)
    models.heads[imported[1].id] = ScriptedHead(constant=0.5)
    models.heads[imported[1].id].window_size = 24

    engine = _started(catalog, phrases)

    assert engine.active_model_ids == tuple(model_ids)
    assert engine.thresholds == pytest.approx(
        {phrase.model_id: 1.0 - phrase.sensitivity for phrase in phrases}
    )
    match = engine.detect(b"audio")
    assert match is not None
    assert (match.model_id, match.score, match.threshold) == (
        imported[1].id,
        0.5,
        pytest.approx(0.2),
    )
    engine.stop()
    assert all(models.heads[model_id].closed for model_id in model_ids)
    assert models.features.closed


# -- Engine scoring --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("okay_scores", "hey_scores", "sensitivities", "match"),
    [
        ([0.2, 0.8], [0.5, 0.1], (0.5, 0.75), WakewordMatch(HEY, 0.5, 0.25)),
        ([0.75, 0.75], [0.75, 0.75], (0.5, 0.5), WakewordMatch(OKAY, 0.75, 0.5)),
        ([0.3, 0.4], [0.1, 0.2], (0.5, 0.5), None),
    ],
    ids=["threshold-normalized-winner", "tie-keeps-phrase-order", "no-crossing"],
)
def test_engine_scores_shared_features_and_reports_the_best_phrase(
    catalog: WakewordModelCatalog,
    models: ScriptedModels,
    okay_scores: list[float],
    hey_scores: list[float],
    sensitivities: tuple[float, float],
    match: WakewordMatch | None,
) -> None:
    models.features.frames = 2
    models.heads[OKAY] = ScriptedHead(okay_scores)
    models.heads[HEY] = ScriptedHead(hey_scores)
    observed: list[dict[str, float]] = []
    engine = _started(
        catalog,
        [PhraseConfig(OKAY, sensitivities[0]), PhraseConfig(HEY, sensitivities[1])],
        score_listener=observed.append,
    )

    assert engine.detect(b"\0" * 2560) == match
    engine.stop()

    # One feature pass per chunk feeds every head; a chunk scores its best frame.
    assert models.features.chunks == [b"\0" * 2560]
    assert models.heads[OKAY].frames == models.heads[HEY].frames == ["features-1-0", "features-1-1"]
    assert observed == [{OKAY: max(okay_scores), HEY: max(hey_scores)}]
    assert models.heads[OKAY].closed and models.heads[HEY].closed and models.features.closed


def test_engine_matches_nothing_before_start_or_without_features(
    catalog: WakewordModelCatalog, models: ScriptedModels
) -> None:
    models.features.frames = 0
    engine = catalog.create_engine([PhraseConfig(OKAY)])

    assert engine.detect(b"audio") is None
    engine.start()
    assert engine.detect(b"audio") is None


def test_engine_rejects_an_unsupported_detector_kind_and_releases_loaded_heads(
    catalog: WakewordModelCatalog,
    models: ScriptedModels,
) -> None:
    descriptor = WakewordModelDescriptor(
        id="custom/verifier",
        label="Verifier",
        source="imported",
        format="onnx",
        removable=True,
        target="verifier.onnx",
        kind="speaker_verifier",
    )
    engine = MultiWakewordEngine((catalog.resolve(HEY), descriptor), {})

    with pytest.raises(WakewordModelError) as raised:
        engine.start()

    assert raised.value.error_code == "wakeword_model_unavailable"
    assert models.heads[HEY].closed
    assert engine.detect(b"audio") is None


# Each case scripts one raw score per chunk and whether the speech gate admits it.
# A match reports the score; the score listener always sees gated scores.
@pytest.mark.parametrize(
    ("scores", "speech", "matches"),
    [
        ([0.68], [True], [0.68]),
        ([0.55, 0.0, 0.0, 0.0, 0.0, 0.0], [True] * 6, [None] * 6),
        ([0.55, 0.0, 0.55], [True] * 3, [None, None, 0.55]),
        ([0.55, 0.0, 0.0, 0.0, 0.0, 0.55], [True] * 6, [None] * 6),
        ([0.9, 0.9], [False, False], [None, None]),
        ([float("nan"), float("inf"), -float("inf")], [True] * 3, [None] * 3),
        ([0.55, 0.9, 0.55], [True, False, True], [None, None, 0.55]),
        ([0.8, 0.9, 0.1, 0.7], [True] * 4, [0.8, None, None, None]),
        (
            [0.8, *[0.1] * REFRACTORY_CHUNKS, 0.7],
            [True] * (REFRACTORY_CHUNKS + 2),
            [0.8, *[None] * REFRACTORY_CHUNKS, 0.7],
        ),
        (
            [0.9] * (REFRACTORY_CHUNKS + 2) + [0.1, 0.9],
            [True, *[False] * REFRACTORY_CHUNKS, True, True, True],
            [0.9, *[None] * (REFRACTORY_CHUNKS + 2), 0.9],
        ),
        (
            [0.8, *[0.7] * REFRACTORY_CHUNKS, 0.1, 0.55, 0.55],
            [True] * (REFRACTORY_CHUNKS + 4),
            [0.8, *[None] * (REFRACTORY_CHUNKS + 2), 0.55],
        ),
    ],
    ids=[
        "confident-single-window",
        "isolated-marginal-spike",
        "repeated-marginal-score",
        "marginal-beyond-confirmation-window",
        "no-speech-zeroes-scores",
        "non-finite-scores-do-not-trigger",
        "gated-chunks-do-not-confirm",
        "no-refire-within-the-refractory-period",
        "rearms-after-the-score-drops",
        "rearms-on-raw-scores-across-a-gated-pause",
        "rearm-discards-confirmations-from-before-the-dip",
    ],
)
def test_engine_confirms_marginal_scores_and_rearms_after_a_phrase(
    catalog: WakewordModelCatalog,
    models: ScriptedModels,
    scores: list[float],
    speech: list[bool],
    matches: list[float | None],
) -> None:
    models.heads[OKAY] = ScriptedHead(scores)
    observed: list[dict[str, float]] = []
    engine = _started(catalog, [PhraseConfig(OKAY)], score_listener=observed.append)

    results = [engine.detect(b"audio", speech_present=present) for present in speech]

    assert results == [
        None if score is None else WakewordMatch(OKAY, score, 0.5) for score in matches
    ]
    assert [frame[OKAY] for frame in observed] == [
        score if present and np.isfinite(score) else 0.0
        for score, present in zip(scores, speech, strict=True)
    ]


@pytest.mark.parametrize("score", [0.55, 0.9], ids=["marginal-history", "disarmed-phrase"])
def test_engine_reset_forgets_a_disconnected_stream_without_reloading_models(
    catalog: WakewordModelCatalog, models: ScriptedModels, score: float
) -> None:
    models.heads[OKAY] = ScriptedHead(constant=score)
    engine = _started(catalog, [PhraseConfig(OKAY)])
    expected = None if score == 0.55 else WakewordMatch(OKAY, score, 0.5)
    assert engine.detect(b"before the gap") == expected

    engine.reset()

    assert engine.detect(b"after the gap") == expected
    assert len(models.created) == 1
    assert models.features.resets == 1
    assert not models.features.closed and not models.heads[OKAY].closed


def test_engine_rearms_each_phrase_independently(
    catalog: WakewordModelCatalog, models: ScriptedModels
) -> None:
    jarvis, alexa = "builtin/hey_jarvis", "builtin/alexa"
    models.heads[jarvis] = ScriptedHead([0.9, 0.9, 0.9, *[0.1] * REFRACTORY_CHUNKS, 0.9])
    models.heads[alexa] = ScriptedHead([0.1, *[0.9] * (REFRACTORY_CHUNKS + 3)])
    engine = _started(catalog, [PhraseConfig(jarvis), PhraseConfig(alexa)])

    # jarvis fires; alexa still fires while jarvis stays above its threshold.
    # Neither re-fires until its own score drops below its threshold.
    assert [engine.detect(b"audio") for _ in range(REFRACTORY_CHUNKS + 4)] == [
        WakewordMatch(jarvis, 0.9, 0.5),
        WakewordMatch(alexa, 0.9, 0.5),
        *[None] * (REFRACTORY_CHUNKS + 1),
        WakewordMatch(jarvis, 0.9, 0.5),
    ]


@pytest.mark.parametrize("next_model", [OKAY, HEY])
def test_engine_rearms_overlapping_phrases_together(
    catalog: WakewordModelCatalog, models: ScriptedModels, next_model: str
) -> None:
    for model_id, initial in [(OKAY, 0.1), (HEY, 0.9)]:
        next_score = 0.55 if model_id == next_model else 0.1
        models.heads[model_id] = ScriptedHead(
            [initial, *[0.8] * REFRACTORY_CHUNKS, 0.1, next_score, next_score]
        )
    engine = _started(catalog, [PhraseConfig(OKAY), PhraseConfig(HEY)])

    # One utterance: hey peaks first, then okay rises before both are quiet.
    # A window with both below their thresholds re-arms the pair and clears
    # both histories: either model needs two fresh marginal crossings.
    assert [engine.detect(b"audio") for _ in range(REFRACTORY_CHUNKS + 4)] == [
        WakewordMatch(HEY, 0.9, 0.5),
        *[None] * (REFRACTORY_CHUNKS + 2),
        WakewordMatch(next_model, 0.55, 0.5),
    ]


def test_mock_engine_cycles_its_scores_between_start_and_stop() -> None:
    engine = MockWakewordEngine(score_sequence=[0.2, 0.5, 0.9], model_id=HEY)
    assert engine.detect(b"audio") is None  # not started

    engine.start()
    assert [engine.detect(b"audio") for _ in range(4)] == [
        None,
        WakewordMatch(HEY, 0.5, 0.5),
        WakewordMatch(HEY, 0.9, 0.5),
        None,
    ]

    engine.set_score_sequence([0.1, 1.0])
    assert [engine.detect(b"audio") for _ in range(2)] == [None, WakewordMatch(HEY, 1.0, 0.5)]
    engine.stop()
    assert engine.detect(b"audio") is None


# -- Bundled models on real audio ----------------------------------------------------

_CHUNK_BYTES = 1280 * 2
_SAMPLE_RATE = 16000


@pytest.fixture(scope="module")
def real_models(tmp_path_factory: pytest.TempPathFactory) -> WakewordModelCatalog:
    pytest.importorskip("pyopen_wakeword")
    catalog = WakewordModelCatalog(tmp_path_factory.mktemp("wakeword-models") / "settings.json")
    for model_id in BUILTIN_IDS:
        if model_id == HEY:
            continue
        target = Path(catalog.resolve(model_id).target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_pyopen_model_bytes(model_id.split("/", 1)[1] + ".tflite"))
    return catalog


def _speech_gate() -> SpeechGate:
    pytest.importorskip("onnxruntime")
    detector = SpeechDetector.create()
    assert detector is not None
    return SpeechGate(detector)


def _read_pcm16_mono(path: Path) -> bytes:
    with wave.open(str(path), "rb") as wav_file:
        sample_rate = wav_file.getframerate()
        channels = wav_file.getnchannels()
        assert wav_file.getsampwidth() == 2
        samples = np.frombuffer(wav_file.readframes(wav_file.getnframes()), dtype=np.int16)
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1).astype(np.int16)
    if sample_rate != _SAMPLE_RATE:
        source_positions = np.linspace(0.0, 1.0, num=len(samples), endpoint=False)
        target_length = round(len(samples) * _SAMPLE_RATE / sample_rate)
        target_positions = np.linspace(0.0, 1.0, num=target_length, endpoint=False)
        samples = np.interp(target_positions, source_positions, samples).astype(np.int16)
    return samples.tobytes()


def _detect_file(
    engine: WakewordEngine, path: Path, gate: SpeechGate | None, *, delay_ms: int = 0
) -> list[str]:
    padding = np.zeros(_SAMPLE_RATE, dtype=np.int16).tobytes()
    stream = padding + bytes(delay_ms * _SAMPLE_RATE // 1000 * 2) + _read_pcm16_mono(path) + padding
    matches: list[str] = []
    engine.start()
    try:
        for offset in range(0, len(stream), _CHUNK_BYTES):
            chunk = stream[offset : offset + _CHUNK_BYTES].ljust(_CHUNK_BYTES, b"\0")
            speech_present = gate.admits(chunk) if gate is not None else True
            match = engine.detect(chunk, speech_present=speech_present)
            if match is not None:
                matches.append(match.model_id)
    finally:
        engine.stop()
    return matches


# The delayed speech gate must admit the peak even when the phrase starts
# between strides. Also check activations during continuous speech (open gate).
@pytest.mark.parametrize(
    ("model_ids", "fixture_name", "gated", "expected"),
    [
        ([OKAY], "okay_nabu.wav", True, [OKAY]),
        ([HEY], "hey_nabu.wav", True, [HEY]),
        (["builtin/hey_jarvis"], "unrelated_hey_jarvis.wav", True, ["builtin/hey_jarvis"]),
        (NABU_IDS, "okay_nabu.wav", True, 1),
        (NABU_IDS, "hey_nabu.wav", True, 1),
        (NABU_IDS, "okay_nabu.wav", False, 1),
        (NABU_IDS, "hey_nabu.wav", False, 1),
        (NABU_IDS, "unrelated_hey_jarvis.wav", False, 0),
    ],
    ids=[
        "okay-gated",
        "hey-gated",
        "jarvis-gated",
        "both-okay-gated",
        "both-hey-gated",
        "both-okay-open",
        "both-hey-open",
        "both-unrelated-open",
    ],
)
def test_models_activate_once_per_phrase_on_real_audio(
    real_models: WakewordModelCatalog,
    model_ids: list[str],
    fixture_name: str,
    gated: bool,
    expected: list[str] | int,
) -> None:
    engine = real_models.create_engine([PhraseConfig(model_id) for model_id in model_ids])

    delays = (0, 16, 32, 48, 64) if len(model_ids) == 1 else (0,)
    for delay_ms in delays:
        matches = _detect_file(
            engine, FIXTURES / fixture_name, _speech_gate() if gated else None, delay_ms=delay_ms
        )
        if isinstance(expected, int):
            assert len(matches) == expected
            assert set(matches) <= set(NABU_IDS)
        else:
            assert matches == expected, delay_ms


def test_import_and_catalog_share_scores_across_pauses_and_offsets(tmp_path: Path) -> None:
    pytest.importorskip("pyopen_wakeword")
    catalog = WakewordModelCatalog(tmp_path / "settings.json")
    imported = catalog.import_model("copy.tflite", Path(catalog.resolve(HEY).target).read_bytes())
    observed: list[dict[str, float]] = []
    engine = catalog.create_engine(
        [PhraseConfig(HEY), PhraseConfig(imported.id)], score_listener=observed.append
    )
    _detect_file(engine, FIXTURES / "hey_nabu.wav", _speech_gate(), delay_ms=32)
    assert max(frame[HEY] for frame in observed) > 0.65
    assert all(frame[HEY] == pytest.approx(frame[imported.id]) for frame in observed)


# okay_nabu sustains its score for about a second and dips below high
# thresholds within it. With speech continuing after the phrase, one
# utterance must still activate at most once.
@pytest.mark.parametrize("model_ids", [[OKAY], NABU_IDS], ids=["okay", "both"])
def test_bundled_nabu_model_activates_at_most_once_at_every_sensitivity(
    real_models: WakewordModelCatalog, model_ids: list[str]
) -> None:
    catalog = real_models
    for step in range(1, 20):
        sensitivity = round(step * 0.05, 2)
        engine = catalog.create_engine(
            [PhraseConfig(model_id, sensitivity) for model_id in model_ids]
        )

        matches = _detect_file(engine, FIXTURES / "okay_nabu.wav", None)

        assert len(matches) <= 1, sensitivity


_PHRASE_FIXTURES = ("okay_nabu.wav", "hey_nabu.wav", "unrelated_hey_jarvis.wav")


def _reference_scores(fixture_name: str) -> list[dict[str, float]]:
    """Per-chunk scores of pyopen-wakeword's own streaming, which the thresholds were tuned on."""
    from pyopen_wakeword import Model, OpenWakeWord, OpenWakeWordFeatures

    features = OpenWakeWordFeatures.from_builtin()
    heads = {
        OKAY: OpenWakeWord.from_builtin(Model("okay_nabu")),
        HEY: OpenWakeWord.from_model(engine_module._BUNDLED_HEY_NABU_PATH),
    }
    scores: list[dict[str, float]] = []
    try:
        for chunk in _chunks(FIXTURES / fixture_name):
            batches = list(features.process_streaming(chunk))
            scores.append(
                {
                    model_id: max(
                        (
                            min(1.0, max(0.0, score))
                            for batch in batches
                            for score in head.process_streaming(batch)
                        ),
                        default=0.0,
                    )
                    for model_id, head in heads.items()
                }
            )
    finally:
        features.close()
        for head in heads.values():
            head.close()
    return scores


def _chunks(path: Path) -> list[bytes]:
    padding = np.zeros(_SAMPLE_RATE, dtype=np.int16).tobytes()
    stream = padding + _read_pcm16_mono(path) + padding
    return [
        stream[offset : offset + _CHUNK_BYTES].ljust(_CHUNK_BYTES, b"\0")
        for offset in range(0, len(stream), _CHUNK_BYTES)
    ]


@pytest.fixture(scope="module")
def reference_scores(real_models: WakewordModelCatalog) -> dict[str, list[dict[str, float]]]:
    return {name: _reference_scores(name) for name in _PHRASE_FIXTURES}


# vBot runs openWakeWord on its own interpreters (one thread, XNNPACK when the
# library has it); every chunk must still score like the reference streaming.
# Without XNNPACK only the kernels differ, so one phrase covers that fallback.
@pytest.mark.parametrize(
    ("xnnpack", "fixture_names"),
    [(True, _PHRASE_FIXTURES), (False, ("okay_nabu.wav",))],
    ids=["xnnpack", "builtin-kernels"],
)
def test_engine_scores_real_audio_like_pyopen_wakeword(
    real_models: WakewordModelCatalog,
    reference_scores: dict[str, list[dict[str, float]]],
    xnnpack: bool,
    fixture_names: tuple[str, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from desktop.wakeword import _openwakeword

    # Compare the native 80 ms alignment with upstream on both models.
    monkeypatch.setattr(_openwakeword, "_OFFSETS", (0,))
    if not xnnpack:
        monkeypatch.setattr(_openwakeword._TfLite, "create_xnnpack_delegate", lambda _self: None)
    for fixture_name in fixture_names:
        expected = reference_scores[fixture_name]
        observed: list[dict[str, float]] = []
        engine = real_models.create_engine(
            [PhraseConfig(model_id) for model_id in NABU_IDS],
            score_listener=observed.append,
        )
        engine.start()
        try:
            # A reset after real audio must restore the same scores as a fresh stream.
            for chunk in _chunks(FIXTURES / fixture_name)[:10]:
                engine.detect(chunk)
            observed.clear()
            engine.reset()
            for chunk in _chunks(FIXTURES / fixture_name):
                engine.detect(chunk)
        finally:
            engine.stop()

        assert len(observed) == len(expected)
        for chunk_scores, reference in zip(observed, expected, strict=True):
            assert chunk_scores == pytest.approx(reference, abs=1e-3)


def _pyopen_model_bytes(name: str) -> bytes:
    import pyopen_wakeword

    return (Path(pyopen_wakeword.__file__).parent / "models" / name).read_bytes()


# Only openWakeWord phrase heads (embedding windows in, one probability out) are
# importable; another TFLite model would load but score nonsense at runtime.
@pytest.mark.parametrize(
    ("content", "accepted"),
    [
        (lambda: engine_module._BUNDLED_HEY_NABU_PATH.read_bytes(), True),
        (lambda: _pyopen_model_bytes("melspectrogram.tflite"), False),
        (lambda: b"TFL3" + b"\0" * 64, False),
    ],
    ids=["phrase-head", "other-tflite-model", "corrupt"],
)
def test_catalog_imports_only_real_phrase_models(
    real_models: WakewordModelCatalog, tmp_path: Path, content: Callable[[], bytes], accepted: bool
) -> None:
    catalog = WakewordModelCatalog(tmp_path / "settings.json")

    if accepted:
        imported = catalog.import_model("phrase.tflite", content())
        engine = catalog.create_engine([PhraseConfig(imported.id)])
        engine.start()
        engine.stop()
    else:
        with pytest.raises(WakewordModelError) as error:
            catalog.import_model("phrase.tflite", content())
        assert error.value.error_code == "wakeword_model_invalid"
        assert list((tmp_path / "wakewords").iterdir()) == []
