"""Local synthesis contracts, independent of SDK installs and model downloads."""

from __future__ import annotations

import asyncio
import io
import json
import subprocess
import sys
import threading
import wave
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import numpy as np
import pytest

from core.model_tasks import _speech_context, _worker_process, local_setup, speech_worker
from core.model_tasks._speech_context import _AUDIO, _PROGRESS
from core.model_tasks._speech_engines import _TtsEngine, _WaitingWorkers
from core.model_tasks.constants import TASK_TEXT_TO_SPEECH
from core.model_tasks.local_targets import LocalTaskTargetDescriptor
from core.model_tasks.options import TaskModelOptionField
from core.model_tasks.speech_local import (
    LocalSpeechError,
    LocalSpeechExecutionError,
    LocalSpeechExecutor,
    SpeechEngineDefinition,
)
from core.model_tasks.speech_models import SPEECH_MODELS
from core.model_tasks.speech_setup import LocalSpeechSetup
from core.model_tasks.speech_types import SpeechAudioChunk, SpeechProgress, SpeechSynthesisResult
from core.utils.model_files import ModelFilesError, PinnedModel


@pytest.mark.asyncio
async def test_installations_queue_only_for_shared_resources_and_stop_on_cancel_or_close(
    tmp_path, monkeypatch
):
    executor = LocalSpeechExecutor(engines_dir=tmp_path)
    first, second, independent = (
        executor.setup_for(target)
        for target in ("local/qwen3-tts-1.7b", "local/qwen3-tts-0.6b", "local/chatterbox")
    )
    entered = asyncio.Event()
    release_environment = asyncio.Event()
    downloading = asyncio.Event()

    async def install_environment():
        entered.set()
        await release_environment.wait()
        return True

    async def download():
        downloading.set()
        await asyncio.Event().wait()

    next_install = AsyncMock(return_value=False)
    unrelated_install = AsyncMock(return_value=False)
    monkeypatch.setattr(first, "_install_tts", install_environment)
    monkeypatch.setattr(first, "_fetch_model", download)
    monkeypatch.setattr(second, "_install_tts", next_install)
    monkeypatch.setattr(independent, "_install_tts", unrelated_install)
    try:
        await first.install()
        await asyncio.wait_for(entered.wait(), 2)
        await second.install()
        await independent.install()
        await asyncio.wait_for(independent._task, 2)
        unrelated_install.assert_awaited_once()
        # The second Model checks its own files before it can queue for the shared environment.
        async with asyncio.timeout(2):
            while not second._task.done() and second.status()["phase"] == "checking":
                await asyncio.sleep(0)
        next_install.assert_not_called()
        activities = {activity["target"]: activity for activity in executor.activities()}
        assert activities["local/qwen3-tts-0.6b"]["state"] == "running"
        assert activities["local/qwen3-tts-0.6b"]["phase"] == "queued"
        assert activities["local/qwen3-tts-0.6b"]["task_type"] == TASK_TEXT_TO_SPEECH
        assert activities["local/qwen3-tts-1.7b"]["state"] == "running"

        # The other Qwen size no longer queues once only the first model's files are in use.
        release_environment.set()
        await asyncio.wait_for(downloading.wait(), 2)
        await asyncio.wait_for(second._task, 2)
        next_install.assert_awaited_once()
        cancelled = await first.cancel()
        assert cancelled["state"] == "missing"
        assert first.activity() is None

        entered.clear()
        await first.install()
        await asyncio.wait_for(entered.wait(), 2)
        await first.aclose()
        assert first.status()["error"] == "interrupted"
        assert first.activity() == {"state": "failed", "error": "interrupted"}
    finally:
        await executor.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase", ["environment", "download", "download_failure", "publication", "receipt"]
)
async def test_cancelled_installation_keeps_its_queue_until_worker_settles(
    tmp_path, monkeypatch, phase
):
    executor = LocalSpeechExecutor(engines_dir=tmp_path / "engines")
    other = LocalSpeechExecutor(engines_dir=tmp_path / "engines")
    first = executor.setup_for("local/qwen3-tts-1.7b")
    second = other.setup_for("local/qwen3-tts-1.7b")
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    signalled = threading.Event()
    next_install = AsyncMock()
    monkeypatch.setattr(second, "_run_install", next_install)
    assert first.model_directory is not None
    first.model_directory.mkdir(parents=True)
    (first.model_directory.parent / "old").mkdir()

    def block(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        if phase.startswith("download"):
            # Cancellation must reach the cooperative downloader before it settles.
            assert kwargs["cancelled"].wait(2)
            signalled.set()
        assert release.wait(2)
        if phase == "download_failure":
            raise ModelFilesError("download_failed")

    if phase.startswith("download"):
        monkeypatch.setattr(local_setup, "fetch_model_files", block)
        operation = first._fetch_model
    elif phase == "receipt":

        def write_marker(marker, content):
            block()
            local_setup.write_receipt(marker, content)

        monkeypatch.setattr(first, "_write_marker", write_marker)
        operation = first._publish_model
    else:
        monkeypatch.setattr(local_setup.shutil, "rmtree", block)
        operation = first._publish_model
        if phase == "environment":
            assert first.directory is not None
            first.directory.mkdir(parents=True)
            operation = first._environment_needed

    monkeypatch.setattr(first, "_perform", operation)
    cancelling = None
    try:
        await first.install()
        await entered.wait()
        await second.install()
        cancelling = asyncio.create_task(first.cancel())
        await asyncio.sleep(0)
        first.close()  # a second owner cancellation while the same worker is admitted
        await asyncio.sleep(0)
        assert not cancelling.done()
        assert second.status()["phase"] == "queued"
        next_install.assert_not_called()
        release.set()
        await cancelling
        await second._task
        next_install.assert_awaited_once()
        assert not (first.model_directory / "verified.json").exists()
        assert first.status()["error"] == "interrupted"
        if phase.startswith("download"):
            assert signalled.is_set()
    finally:
        release.set()
        if cancelling is not None:
            await cancelling
        await executor.aclose()
        await other.aclose()


class _Fetch:
    """Fake model download: reports half the bytes, then all, or fails with *error*."""

    def __init__(self) -> None:
        self.error = ""
        self.models: list[PinnedModel] = []
        self.seen: list[dict] = []
        self.setup: LocalSpeechSetup | None = None

    def __call__(self, model, directory, *, progress, cancelled, reuse=()) -> None:
        self.models.append(model)
        directory.mkdir(parents=True, exist_ok=True)
        progress(model.download_bytes // 2)
        if self.setup is not None:
            self.seen.append(self.setup.status())
        if self.error:
            raise ModelFilesError(self.error)
        progress(model.download_bytes)


@pytest.mark.asyncio
async def test_tts_sizes_share_their_environment_and_install_their_own_model(tmp_path, monkeypatch):
    executor = LocalSpeechExecutor(engines_dir=tmp_path)
    try:
        for name in ("qwen3-tts-1.7b", "qwen3-tts-0.6b", "chatterbox"):
            target = executor._definitions[name].descriptor
            assert target.task_types == (TASK_TEXT_TO_SPEECH,)
            assert not target.can_execute()
        large = executor.setup_for("local/qwen3-tts-1.7b")
        small = executor.setup_for("local/qwen3-tts-0.6b")
        commands = []

        async def command(arguments, **kwargs):
            commands.append(list(arguments))
            if "venv" in arguments:
                large.python.parent.mkdir(parents=True)
                large.python.touch()
            return 0

        fetch = _Fetch()
        fetch.setup = large
        for setup in (large, small):
            monkeypatch.setattr(setup, "_command", command)
            monkeypatch.setattr(setup, "_packaged", lambda: True)
        monkeypatch.setattr(local_setup, "fetch_model_files", fetch)
        assert large.status()["error"] == "python_missing"

        await large.install()
        await large._task

        status = large.status()
        assert status["state"] == "ready" and not status["error"] and "progress" not in status
        assert executor._definitions["qwen3-tts-1.7b"].descriptor.can_execute()
        model = SPEECH_MODELS["qwen3-tts-1.7b"]
        total = model.download_bytes
        assert fetch.models == [model]
        assert fetch.seen == [
            {
                "state": "installing",
                "phase": "downloading",
                "error": "",
                "progress": {"completed": total // 2, "total": total},
            }
        ]
        receipt = json.loads((large.model_directory / "verified.json").read_text())
        assert receipt == {"repo": model.repo, "revision": model.revision}
        # The other size reuses the environment and reports only its missing model.
        assert small.status()["error"] == "model_missing"
        assert not executor._definitions["qwen3-tts-0.6b"].descriptor.can_execute()
        environment_commands = len(commands)
        fetch.error = "checksum_mismatch"
        fetch.setup = small
        await small.install()
        await small._task

        assert len(commands) == environment_commands
        assert small.status() == {
            "state": "failed",
            "phase": "downloading",
            "error": "checksum_mismatch",
        }
        assert not (small.model_directory / "verified.json").exists()
        assert not executor._definitions["qwen3-tts-0.6b"].descriptor.can_execute()
        assert executor._definitions["qwen3-tts-1.7b"].descriptor.can_execute()
        large._state = "installing"
        assert not executor._definitions["qwen3-tts-1.7b"].descriptor.can_execute()
    finally:
        await executor.aclose()


@pytest.mark.asyncio
async def test_synthesis_substitution_cache_voice_changes_and_stt_switch():
    events = []

    class Engine:
        def synthesize(self, text, options):
            events.append((text, options["voice"]))
            assert _PROGRESS.get().snapshot()["phase"] == "synthesizing"
            return SpeechSynthesisResult(b"audio", "audio/wav", "wav")

        def close(self):
            events.append("close")

    factory = Mock(side_effect=lambda _options: Engine())
    entry = SpeechEngineDefinition(
        LocalTaskTargetDescriptor(
            id="custom",
            label="Custom",
            task_types=(TASK_TEXT_TO_SPEECH,),
            availability=lambda: True,
            option_fields=(TaskModelOptionField("voice", "text", "Voice", default="one"),),
        ),
        factory,
        (),
    )
    executor = LocalSpeechExecutor(engines=[entry])
    try:
        # A preload loads the engine the first synthesis then reuses.
        assert await executor.prepare("custom", {}) == "loading"
        for voice in ("one", "two"):
            result = await executor.synthesize(
                "custom", "hello", options={"voice": voice}, progress=SpeechProgress()
            )
            assert result.audio == b"audio"
        assert factory.call_count == 1
        assert await executor.prepare("custom", {}) == "loaded"
        with pytest.raises(LocalSpeechError):
            await executor.transcribe(
                "custom", b"audio", filename="a.wav", media_type="audio/wav", options={}
            )
        with pytest.raises(LocalSpeechError):
            await executor.synthesize("custom", "x" * 5001, options={})
        await executor.release_memory("local/custom")
        assert events == [("hello", "one"), ("hello", "two"), "close"]
        assert _PROGRESS.get() is None
    finally:
        await executor.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("delivered", [False, True])
async def test_synthesis_can_change_gpu_profile_only_before_delivering_pcm(delivered):
    devices = []
    frames = []

    class Model:
        def __init__(self, options):
            devices.append(options["device"])
            self.device_options = {
                "device": "cuda" if options["device"] == "auto" else options["device"],
                "dtype": "",
            }

        def synthesize(self, text, options):
            if delivered or options["device"] == "cpu":
                _AUDIO.get()(SpeechAudioChunk(b"ab", 24000))
            if options["device"] == "auto":
                raise RuntimeError("CUDA out of memory")
            assert "dtype" not in options  # Chatterbox's SDK accepts only a device.
            return SpeechSynthesisResult(b"wav", "audio/wav", "wav")

        def close(self):
            pass

    definition = SpeechEngineDefinition(
        LocalTaskTargetDescriptor(
            id="chat",
            label="Chatterbox",
            task_types=(TASK_TEXT_TO_SPEECH,),
            availability=lambda: True,
            option_fields=(TaskModelOptionField("device", "text", "Device", default="auto"),),
        ),
        Model,
        ("device",),
        environment="chatterbox",
    )
    executor = LocalSpeechExecutor(engines=[definition])

    async def hear(chunk):
        frames.append(chunk.audio)

    try:
        if delivered:
            with pytest.raises(LocalSpeechExecutionError):
                await executor.synthesize("chat", "hello", options={}, on_audio=hear)
            assert devices == ["auto"]
        else:
            await executor.synthesize("chat", "hello", options={}, on_audio=hear)
            assert devices == ["auto", "cpu"]
        assert frames == [b"ab"]
        await executor.synthesize("chat", "next", options={}, on_audio=hear)
        assert devices == ["auto", "cpu"]
        assert frames == [b"ab", b"ab"]
    finally:
        await executor.aclose()


def test_standalone_tts_worker_reports_a_sanitized_gpu_load_failure():
    # The deployed child starts in isolated Python without the vBot package.
    # Its SDK substitute fails in model loading on the effective CUDA device.
    script = """
import runpy,sys
from types import SimpleNamespace as NS
def fail(*args,**kwargs):
    raise RuntimeError("CUDA out of memory: sensitive allocator context")
cuda = NS(is_available=lambda: True, is_bf16_supported=lambda: True)
sys.modules["torch"] = NS(cuda=cuda, bfloat16="bf16")
sys.modules["huggingface_hub.constants"] = NS(HF_HUB_OFFLINE=False)
sys.modules["qwen_tts"] = NS(Qwen3TTSModel=NS(from_pretrained=fail))
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, speech_worker.__file__, "qwen3-tts"],
        input=json.dumps({"load": True, "options": {"device": "auto", "model_path": "installed"}})
        + "\n",
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    error = json.loads(result.stdout.splitlines()[-1])
    assert error == {
        "error": "RuntimeError",
        "code": "gpu_oom",
        "device": "cuda",
        "precision": "bfloat16",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["cancellation", "shutdown"])
async def test_synthesis_waits_for_playback_cleanup_when_request_or_executor_ends(ending):
    heard, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    engine_closed = threading.Event()

    class Engine:
        def synthesize(self, text, options):
            callback = _AUDIO.get()
            assert callback is not None
            callback(SpeechAudioChunk(b"\0\0", 24000))
            return SpeechSynthesisResult(b"audio", "audio/wav", "wav")

        def close(self):
            engine_closed.set()

    async def receive(chunk):
        heard.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await release.wait()

    executor = LocalSpeechExecutor(
        engines=[
            SpeechEngineDefinition(
                LocalTaskTargetDescriptor(
                    id="custom",
                    label="Custom",
                    task_types=(TASK_TEXT_TO_SPEECH,),
                    availability=lambda: True,
                ),
                lambda _options: Engine(),
                (),
            )
        ]
    )
    request = asyncio.create_task(
        executor.synthesize("custom", "hello", options={}, on_audio=receive)
    )
    closing = None
    try:
        await asyncio.wait_for(heard.wait(), 1)
        if ending == "cancellation":
            request.cancel()
        else:
            closing = asyncio.create_task(executor.aclose())
        await asyncio.wait_for(cleaning.wait(), 1)
        assert not request.done()
        if closing is not None:
            assert not closing.done()
        release.set()
        if ending == "cancellation":
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(request, 1)
        else:
            with pytest.raises(LocalSpeechError):
                await asyncio.wait_for(request, 1)
            await asyncio.wait_for(closing, 1)
        assert engine_closed.is_set()
    finally:
        release.set()
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)
        await executor.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["qwen3-tts", "chatterbox"])
@pytest.mark.parametrize("packaged", [False, True])
async def test_managed_setup_never_installs_sdk_in_server_and_verifies_before_ready(
    tmp_path, monkeypatch, engine, packaged
):
    setup = LocalSpeechSetup(engine=engine, directory=tmp_path / engine)
    monkeypatch.setattr(setup, "_packaged", lambda: packaged)
    commands = []

    async def command(arguments, **kwargs):
        commands.append(list(arguments))
        if "venv" in arguments:
            setup.python.parent.mkdir(parents=True)
            setup.python.touch()
        return 0

    monkeypatch.setattr(setup, "_command", command)
    monkeypatch.setattr("core.model_tasks.speech_setup.shutil.which", lambda _name: None)
    await setup.install()
    await setup._task
    assert setup.status()["state"] == "ready" and setup.available()
    host_installs = [cmd for cmd in commands if cmd[:3] == [sys.executable, "-m", "pip"]]
    assert len(host_installs) == (0 if packaged else 1)
    if host_installs:
        assert "uv==0.12.11" in host_installs[0]
    # uv runs without the server's interpreter as its parent, which it would
    # otherwise prefer over a uv-managed Python of the same version.
    uv = [cmd[3:] for cmd in commands if cmd[:3] == [sys.executable, "-c", local_setup._UV]]
    assert uv and not any(cmd[:3] == [sys.executable, "-m", "uv"] for cmd in commands)
    assert commands[-1][:3] == [str(setup.python), "-I", "-B"]
    assert "--verify" in commands[-1]
    for cmd in uv:
        if "install" in cmd:
            assert cmd[cmd.index("--python") + 1] == str(setup.python)
    recipe = setup._config()["tool"]["vbot"]["local-tts"][engine]
    # The environment runs on the recipe's Python, else on the server's.
    server = f"{sys.version_info.major}.{sys.version_info.minor}"
    assert [str(recipe.get("python", server)), "--managed-python"] in [
        cmd[2:4] for cmd in uv if cmd[:2] == ["venv", "--python"]
    ]
    package_stage = next(
        cmd for cmd in commands if "--only-binary=:all:" in cmd and recipe["packages"][0] in cmd
    )
    if engine == "chatterbox":
        reinstall = package_stage.index("--reinstall-package")
        assert package_stage[reinstall : reinstall + 2] == ["--reinstall-package", "chatterbox-tts"]
        assert reinstall < package_stage.index(recipe["packages"][0])
        source_stage = next(cmd for cmd in commands if recipe["source"] in cmd)
        assert "--no-deps" in source_stage
        assert source_stage[source_stage.index("--reinstall-package") + 1] == "chatterbox-tts"
    else:
        assert "--reinstall-package" not in package_stage
    # Incomplete setups and failed verification must not publish availability.
    (setup.directory / "verified.json").unlink()
    fresh = LocalSpeechSetup(engine=engine, directory=setup.directory)
    monkeypatch.setattr(fresh, "_command", AsyncMock(return_value=1))
    await fresh.install()
    await fresh._task
    assert fresh.status()["state"] == "failed" and not fresh.available()
    await setup.aclose()
    await fresh.aclose()


@pytest.mark.parametrize("engine", ["qwen3-tts", "chatterbox"])
def test_worker_loads_the_installed_model_offline(monkeypatch, engine):
    calls = []
    cls = SimpleNamespace(
        from_local=Mock(return_value="model"), from_pretrained=Mock(return_value="model")
    )
    torch = SimpleNamespace(
        float32="float32",
        cuda=SimpleNamespace(is_available=lambda: False),
        backends=SimpleNamespace(mps=SimpleNamespace(is_available=lambda: False)),
    )
    constants = SimpleNamespace(HF_HUB_OFFLINE=False)
    tokenizer = SimpleNamespace()
    modules = {
        "torch": torch,
        "huggingface_hub.constants": constants,
        "chatterbox.models.tokenizers.tokenizer": tokenizer,
    }
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    monkeypatch.setattr(speech_worker.importlib, "import_module", modules.__getitem__)
    monkeypatch.setattr(speech_worker, "sdk", lambda _name: cls)
    assert speech_worker.load(engine, {"model_path": "installed"}, calls.append) == "model"
    assert constants.HF_HUB_OFFLINE
    if engine == "chatterbox":
        cls.from_local.assert_called_once_with("installed", device="cpu", t3_model="v3")
        assert Path(
            tokenizer.hf_hub_download(
                repo_id="ResembleAI/chatterbox", filename="Cangjie5_TC.json", cache_dir="ignored"
            )
        ) == Path("installed/Cangjie5_TC.json")
        with pytest.raises(ValueError):
            tokenizer.hf_hub_download(repo_id="other", filename="other")
    else:
        assert cls.from_pretrained.call_args.args == ("installed",)
        assert cls.from_pretrained.call_args.kwargs["local_files_only"] is True
    assert calls == ["loading"]


@pytest.mark.parametrize("engine", ["qwen3-tts", "chatterbox"])
@pytest.mark.parametrize("streaming", [False, True])
def test_worker_generates_playable_wav_and_keeps_every_text_chunk(tmp_path, engine, streaming):
    text = "Dies ist ein Satz. " * 35
    pieces = speech_worker.chunks(text)
    assert " ".join(pieces).split() == text.split()
    assert max(map(len, pieces)) <= 240
    samples = np.zeros(240, dtype=np.float32)
    model = SimpleNamespace(
        generate_custom_voice=Mock(return_value=([samples], 24000)),
        generate=Mock(
            return_value=SimpleNamespace(
                detach=lambda: SimpleNamespace(cpu=lambda: SimpleNamespace(numpy=lambda: samples))
            )
        ),
        sr=24000,
    )
    output = tmp_path / "voice.wav"
    streamed = []

    def ready(index):
        # Each complete chunk is playable before the SDK is asked for the next part.
        generator = model.generate_custom_voice if engine == "qwen3-tts" else model.generate
        assert generator.call_count == index + 1
        with wave.open(str(output.with_name(f"chunk-{index}.wav")), "rb") as chunk:
            assert chunk.getframerate() == 24000 and chunk.getnchannels() == 1
            assert chunk.getnframes() == 240
            streamed.append(chunk.readframes(chunk.getnframes()))

    speech_worker.generate(
        model, engine, text, {"language": "de"}, str(output), ready if streaming else None
    )
    with wave.open(str(output)) as audio:
        assert audio.getframerate() == 24000 and audio.getnchannels() == 1
        assert audio.getnframes() == 240 * len(pieces)
        if streaming:
            assert audio.readframes(audio.getnframes()) == b"".join(streamed)
    calls = (
        model.generate_custom_voice.call_args_list
        if engine == "qwen3-tts"
        else model.generate.call_args_list
    )
    assert len(calls) == len(pieces)


@pytest.mark.parametrize("delivery", ["buffered", "streamed", "consumer_failure"])
def test_process_adapter_keeps_audio_and_text_off_arguments_and_cleans_up(
    tmp_path, monkeypatch, delivery
):
    streaming = delivery != "buffered"
    failed = delivery == "consumer_failure"
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\0\0" * 100)
    killed = False
    held_open = []

    def kill(*args):
        nonlocal killed
        killed = True
        for handle in held_open:
            handle.close()
        return True

    kill_tree = Mock(side_effect=kill)
    monkeypatch.setattr("core.utils.processes.kill_process_tree", kill_tree)
    process = Mock()
    emitted = []
    responses = iter(
        [
            '{"phase":"loading"}\n',
            '{"loaded":true}\n',
            '{"phase":"synthesizing"}\n',
            *(['{"audio_chunk":0}\n'] if streaming else []),
            '{"done":true}\n',
        ]
    )

    def readline(_size):
        response = next(responses)
        if '"done"' in response and streaming:
            assert len(emitted) == 1
            assert emitted[0].audio == b"\0\0" * 100
            assert emitted[0].sample_rate_hz == 24000
        return response.encode()

    process.stdout.read.side_effect = readline
    process.poll.side_effect = lambda: 0 if killed else None

    def write(line):
        request = json.loads(bytes(line))
        if "output" in request:
            Path(request["output"]).write_bytes(output.getvalue())
            if failed:
                # The real child holds the final WAV open until generation ends.
                # On Windows cleanup must end it before removing this directory.
                held_open.append(Path(request["output"]).open("rb"))  # noqa: SIM115 - kill owns it
            assert request["stream_audio"] is streaming
            if streaming:
                Path(request["output"]).with_name("chunk-0.wav").write_bytes(output.getvalue())
        return len(line)

    process.stdin.write.side_effect = write
    popen = Mock(return_value=process)
    monkeypatch.setattr(_worker_process.subprocess, "Popen", popen)
    monkeypatch.setattr(_worker_process.JsonLineWorker, "_make_nonblocking", lambda _: None)
    setup = LocalSpeechSetup(engine="qwen3-tts", directory=tmp_path)
    token = _PROGRESS.set(SpeechProgress())

    def receive(chunk):
        emitted.append(chunk)
        if failed:
            raise RuntimeError("test playback failure")

    audio_token = _AUDIO.set(receive if streaming else None)
    engine = _TtsEngine(setup, _WaitingWorkers(), {"model_path": "installed"})
    try:
        # Construction returns once the worker loaded the installed model.
        load = json.loads(bytes(process.stdin.write.call_args.args[0]))
        assert load == {"load": True, "options": {"model_path": "installed"}}
        assert _PROGRESS.get().snapshot()["phase"] == "loading"
        if failed:
            with pytest.raises(RuntimeError, match="test playback failure"):
                engine.synthesize("private test text", {})
            assert killed
        else:
            result = engine.synthesize("private test text", {})
            assert result.audio == output.getvalue()
        assert "private test text" not in str(popen.call_args)
        assert _PROGRESS.get().snapshot()["phase"] == "synthesizing"
        assert not Path(json.loads(bytes(process.stdin.write.call_args.args[0]))["output"]).exists()
    finally:
        _PROGRESS.reset(token)
        _AUDIO.reset(audio_token)
        engine.close()
    assert popen.call_args.args[0][:3] == [str(setup.python), "-I", "-B"]
    assert kill_tree.call_count == 1
    process.wait.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["deadline", "cancellation", "shutdown"])
@pytest.mark.parametrize("phase", ["loading", "synthesizing"])
async def test_tts_worker_that_stops_answering_is_ended(tmp_path, monkeypatch, ending, phase):
    from core.model_tasks import _speech_engines as speech_local

    monkeypatch.setattr(
        speech_local, "_LOAD_DEADLINE_S", 0.05 if (ending, phase) == ("deadline", "loading") else 60
    )
    monkeypatch.setattr(
        speech_local,
        "_SYNTHESIS_DEADLINE_S",
        0.05 if (ending, phase) == ("deadline", "synthesizing") else 60,
    )
    monkeypatch.setattr(_speech_context, "_CANCEL_GRACE_S", 0.05)
    asked, killed = threading.Event(), threading.Event()
    armed = Future()

    class Timer:
        def __init__(self, interval, function, args=()):
            self.interval, self.function, self.args = interval, function, args
            self.cancelled = False

        def start(self):
            if self.interval == 0.05:
                armed.set_result(self)

        def cancel(self):
            self.cancelled = True

        def fire(self):
            assert not self.cancelled
            self.function(*self.args)

    monkeypatch.setattr(_worker_process, "Timer", Timer)
    monkeypatch.setattr(_speech_context, "Timer", Timer)

    def kill_tree(*_arguments):
        killed.set()
        return True

    monkeypatch.setattr("core.utils.processes.kill_process_tree", kill_tree)
    # The child stops answering during load or synthesis; killing it ends its output.
    process = Mock()
    process.poll.side_effect = lambda: 0 if killed.is_set() else None
    request_field = '"load"' if phase == "loading" else '"text"'

    def write(line):
        if request_field.encode() in bytes(line):
            asked.set()
        return len(line)

    process.stdin.write.side_effect = write
    loaded = iter([] if phase == "loading" else ['{"loaded":true}\n'])

    def readline(_size):
        if (line := next(loaded, None)) is not None:
            return line.encode()
        return b"" if killed.wait(10) else b"{}\n"

    process.stdout.read.side_effect = readline
    monkeypatch.setattr(_worker_process.subprocess, "Popen", Mock(return_value=process))
    monkeypatch.setattr(_worker_process.JsonLineWorker, "_make_nonblocking", lambda _: None)
    setup = LocalSpeechSetup(engine="qwen3-tts", directory=tmp_path)
    entry = SpeechEngineDefinition(
        LocalTaskTargetDescriptor(
            id="voice", label="Voice", task_types=(TASK_TEXT_TO_SPEECH,), availability=lambda: True
        ),
        lambda options: _TtsEngine(setup, executor._waiting, {**options, "model_path": "m"}),
    )
    executor = LocalSpeechExecutor(engines=[entry])
    try:
        request = asyncio.create_task(executor.synthesize("voice", "hello", options={}))
        assert await asyncio.to_thread(asked.wait, 5)
        if ending == "cancellation":
            request.cancel()
        elif ending == "shutdown":
            await asyncio.wait_for(executor.aclose(), 5)
        if ending != "shutdown":
            timer = await asyncio.wrap_future(armed)
            await asyncio.to_thread(timer.fire)
        done, _pending = await asyncio.wait((request,), timeout=5)
        assert done and killed.is_set()
        if ending == "cancellation":
            assert request.cancelled()
        else:
            error = request.exception()
            assert type(error) is (
                LocalSpeechExecutionError if ending == "deadline" else LocalSpeechError
            )
        assert executor.memory_status()["models"][0]["loaded"] is False
        process.wait.assert_called_once()
        if phase == "loading":
            requests = [
                json.loads(bytes(call.args[0])) for call in process.stdin.write.call_args_list
            ]
            assert all("text" not in request for request in requests)
    finally:
        killed.set()
        await executor.aclose()
