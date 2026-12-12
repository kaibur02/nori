"""Private, local speech capture, recognition, and synthesis for Nori."""

from __future__ import annotations

import asyncio
import math
import os
import signal
import tempfile
import threading
import time
import wave
from pathlib import Path

import numpy as np
import sherpa_onnx

from . import desk_check, transcript, userconfig


MODEL_DIR = Path.home() / ".local/share/nori/models"
SAMPLE_RATE = 16_000
PAD_SECONDS = 0.4
SPEECH_LEVEL = 0.02
MIN_APPROVAL_LOG_PROB = math.log(0.9)
RUNTIME_DIR = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "nori" / "audio"
DEFAULT_VOICE = "piper/en_US-ryan-medium.onnx"


def tts_model() -> Path:
    """The Piper voice to speak with: the one set in config.toml, or the installed default."""
    return userconfig.voice() or MODEL_DIR / DEFAULT_VOICE


class Voice:
    """Offline speech services. Construct without opening devices or models."""

    capture_seconds = 45
    # Keep recording briefly after the key goes up so a trailing syllable is not cut off.
    tail_seconds = 0.2

    def __init__(self) -> None:
        self._recorder: asyncio.subprocess.Process | None = None
        self._recording_path: Path | None = None
        self._recording_bounded = True
        self._record_task: asyncio.Task[tuple[bytes | None, bytes | None]] | None = None
        self._recognizer = None
        self._tts = None
        self._recognition_lock = threading.Lock()
        self._synthesis_lock = threading.Lock()
        self._speak_proc: asyncio.subprocess.Process | None = None
        self._ding_proc: asyncio.subprocess.Process | None = None
        self._ding_task: asyncio.Task[None] | None = None
        self._state_lock = asyncio.Lock()
        self._speech_generation = 0
        RUNTIME_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(RUNTIME_DIR, 0o700)

    @staticmethod
    def cleanup_stale_audio() -> None:
        """Remove Nori's stale private WAVs; call only after the service lock is held."""
        RUNTIME_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(RUNTIME_DIR, 0o700)
        for path in RUNTIME_DIR.iterdir():
            if path.name.startswith(("nori-voice-", "nori-ding-", "nori-tts-")) and path.name.endswith(".wav"):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _get_recognizer(self):
        if self._recognizer is None:
            self._recognizer = sherpa_onnx.OfflineRecognizer.from_nemo_ctc(
                model=str(MODEL_DIR / "stt/model.int8.onnx"),
                tokens=str(MODEL_DIR / "stt/tokens.txt"),
                num_threads=max(1, min(4, os.cpu_count() or 1)),
                sample_rate=SAMPLE_RATE,
                feature_dim=80,
                decoding_method="greedy_search",
                provider="cpu",
            )
        return self._recognizer

    def _get_tts(self):
        if self._tts is None:
            from piper import PiperVoice

            model = tts_model()
            self._tts = PiperVoice.load(
                str(model),
                config_path=str(model) + ".json",
                espeak_data_dir=str(MODEL_DIR / "piper/espeak-ng-data"),
            )
        return self._tts

    def preload(self) -> None:
        """Load both models and run each once, so the first reply after a start is not slow.

        Holds the same locks as use, so a request made meanwhile waits instead of loading twice.
        """
        with self._recognition_lock:
            recognizer = self._get_recognizer()
            stream = recognizer.create_stream()
            stream.accept_waveform(SAMPLE_RATE, np.zeros(SAMPLE_RATE, dtype=np.float32))
            recognizer.decode_stream(stream)
        with self._synthesis_lock:
            list(self._get_tts().synthesize('Hi.'))

    async def start(self, *, bounded: bool = True) -> None:
        """Start capture, then schedule its ding without delaying readiness."""
        async with self._state_lock:
            if self._recorder is not None:
                return
            self._speech_generation += 1
            await self._stop_speech()
            fd, name = tempfile.mkstemp(prefix="nori-voice-", suffix=".wav", dir=RUNTIME_DIR)
            os.close(fd)
            os.chmod(name, 0o600)
            self._recording_path = Path(name)
            self._recording_bounded = bounded
            limit = ("--sample-count", str(self.capture_seconds * SAMPLE_RATE)) if bounded else ()
            try:
                self._recorder = await asyncio.create_subprocess_exec(
                    "pw-record", "--rate", str(SAMPLE_RATE), "--channels", "1",
                    "--format", "s16", *limit, name,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.PIPE,
                    # Keep pw-record's own error messages separate from library logging.
                    env={**os.environ, "PIPEWIRE_DEBUG": "0"},
                )
                self._record_task = asyncio.create_task(self._recorder.communicate())
                self._ding_task = asyncio.create_task(self._play_ding())
            except BaseException:
                proc, self._recorder = self._recorder, None
                task, self._record_task = self._record_task, None
                if proc is not None:
                    self._terminate(proc)
                    await (task if task else proc.communicate())
                self._remove_recording()
                raise

    async def finish(self) -> tuple[str, bool]:
        """Stop capture first, then return the transcript and approval confidence."""
        async with self._state_lock:
            path = self._recording_path
            bounded = self._recording_bounded
            proc = self._recorder
            if proc is not None and proc.returncode is None and self.tail_seconds:
                await asyncio.sleep(self.tail_seconds)
            stopping = proc is not None and self._terminate(proc)
            await self._stop_ding()
            self._recorder = None
            self._recording_path = None
            task, self._record_task = self._record_task, None
        if proc is None or path is None:
            return "", False
        try:
            _, stderr = await (task if task else proc.communicate())
            code = proc.returncode
            normal_exit = code == 0 or (stopping and code == -signal.SIGTERM)
            diagnostic = (stderr or b"").strip()
            # pw-record can return 1 after a normal stop because capture never drains.
            if not normal_exit and (code != 1 or diagnostic):
                reason = diagnostic[:400].decode(errors="replace")
                raise OSError(f"Audio capture exited with status {code}. {reason}".rstrip())
            try:
                audio, rate = await asyncio.to_thread(self._read_wav, path)
            except (FileNotFoundError, RuntimeError, ValueError, wave.Error, EOFError) as exc:
                if normal_exit:
                    return "", False
                raise OSError("Audio capture exited with status 1 without a readable WAV.") from exc
            valid_audio = rate == SAMPLE_RATE and len(audio) > 0
            reached_limit = bounded and len(audio) == self.capture_seconds * SAMPLE_RATE
            if not normal_exit and not (valid_audio and (stopping or reached_limit)):
                raise OSError("Audio capture exited with status 1 before completing the recording.")
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        if not valid_audio:
            return "", False
        desk_check.trace('capture', **self._audio_stats(audio))
        try:
            return await asyncio.to_thread(self._transcribe, audio)
        except (RuntimeError, ValueError):
            return "", False

    @staticmethod
    def _read_wav(path: Path) -> tuple[np.ndarray, int]:
        with wave.open(str(path), "rb") as wav:
            if wav.getnchannels() != 1 or wav.getsampwidth() != 2:
                return np.empty(0, dtype=np.float32), wav.getframerate()
            frames = wav.getnframes()
            data = wav.readframes(frames)
            if len(data) != frames * 2:
                raise wave.Error("Truncated audio data.")
            data = np.frombuffer(data, dtype="<i2")
            return data.astype(np.float32) / 32768.0, wav.getframerate()

    @staticmethod
    def _audio_stats(audio: np.ndarray) -> dict:
        """Levels and timing only. Audio itself is never kept. Shows whether speech touches either edge."""
        loud = np.flatnonzero(np.abs(audio) >= SPEECH_LEVEL)
        ms = lambda frames: round(1000 * frames / SAMPLE_RATE)
        return {'ms': ms(len(audio)), 'peak': round(float(np.max(np.abs(audio))), 3),
                'rms': round(float(np.sqrt(np.mean(np.square(audio)))), 4),
                'lead_ms': ms(loud[0]) if len(loud) else None,
                'tail_ms': ms(len(audio) - 1 - loud[-1]) if len(loud) else None}

    def _transcribe(self, audio: np.ndarray) -> tuple[str, bool]:
        # Very short clips decode badly when speech touches the first or last sample.
        gap = np.zeros(int(PAD_SECONDS * SAMPLE_RATE), dtype=np.float32)
        audio = np.concatenate([gap, audio, gap])
        began = time.monotonic()
        with self._recognition_lock:
            recognizer = self._get_recognizer()
            stream = recognizer.create_stream()
            stream.accept_waveform(SAMPLE_RATE, audio)
            recognizer.decode_stream(stream)
            result = stream.result
        desk_check.trace('decode', ms=round(1000 * (time.monotonic() - began)))
        scores = result.ys_log_probs
        confident = bool(scores) and len(scores) == len(result.tokens) and all(
            MIN_APPROVAL_LOG_PROB <= score <= 0 for score in scores
        )
        heard = result.text.strip()
        text = transcript.correct(heard)
        if text != heard:
            desk_check.trace('transcript-fix')
        return text, confident

    @staticmethod
    def _terminate(proc: asyncio.subprocess.Process) -> bool:
        if proc.returncode is not None:
            return False
        try:
            proc.terminate()
        except ProcessLookupError:
            return False
        return True

    async def _play_ding(self) -> None:
        """Play a soft 90 ms 660 Hz confirmation tone, if PipeWire output is available."""
        fd, name = tempfile.mkstemp(prefix="nori-ding-", suffix=".wav", dir=RUNTIME_DIR)
        os.close(fd)
        os.chmod(name, 0o600)
        path = Path(name)
        proc = None
        try:
            count = int(SAMPLE_RATE * 0.09)
            t = np.arange(count, dtype=np.float32) / SAMPLE_RATE
            # A low amplitude envelope avoids an abrupt click at either edge.
            env = np.minimum(1.0, np.minimum(t / 0.012, (0.09 - t) / 0.018))
            tone = 0.10 * np.sin(2 * np.pi * 660 * t) * np.clip(env, 0, 1)
            with wave.open(str(path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(SAMPLE_RATE)
                wav.writeframes((tone * 32767).astype("<i2").tobytes())
            try:
                proc = await asyncio.create_subprocess_exec(
                    "pw-play", str(path), stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
            except OSError:
                return
            self._ding_proc = proc
            await proc.wait()
        except asyncio.CancelledError:
            if proc is not None:
                self._terminate(proc)
                await proc.wait()
            raise
        except OSError:
            return
        finally:
            if self._ding_proc is proc:
                self._ding_proc = None
            path.unlink(missing_ok=True)

    async def _stop_ding(self) -> None:
        task, self._ding_task = self._ding_task, None
        proc = self._ding_proc
        if task is not None:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except OSError:
                pass
        elif proc is not None:
            self._terminate(proc)
            await proc.wait()

    async def cancel(self) -> None:
        """Stop capture and securely discard its temporary audio file."""
        async with self._state_lock:
            proc = self._recorder
            if proc is not None:
                self._terminate(proc)
            await self._stop_ding()
            self._recorder = None
            task, self._record_task = self._record_task, None
            if task:
                await task
            self._remove_recording()

    def _remove_recording(self) -> None:
        path, self._recording_path = self._recording_path, None
        if path:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    async def speak(self, text: str) -> None:
        """Synthesize and play a reply until playback ends or is interrupted."""
        if not text.strip():
            return
        await self._stop_speech()
        self._speech_generation += 1
        generation = self._speech_generation
        fd, name = tempfile.mkstemp(prefix="nori-tts-", suffix=".wav", dir=RUNTIME_DIR)
        os.close(fd)
        os.chmod(name, 0o600)
        path = Path(name)
        proc = None
        try:
            began = time.monotonic()
            audio_bytes, sample_rate = await asyncio.to_thread(self._synthesize, text)
            desk_check.trace('synthesis', ms=round(1000 * (time.monotonic() - began)), chars=len(text))
            if not len(audio_bytes):
                return
            with wave.open(str(path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(sample_rate)
                wav.writeframes(audio_bytes.astype("<i2").tobytes())
            async with self._state_lock:
                if self._recorder is not None or generation != self._speech_generation:
                    return
                proc = await asyncio.create_subprocess_exec(
                    "pw-play", str(path), stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
                self._speak_proc = proc
                trial = desk_check.playback_trial.get()
                if trial is not None:
                    desk_check.trace('speech-player',trial=trial,started=time.monotonic_ns())
            code = await proc.wait()
            if code != 0 and generation == self._speech_generation:
                raise OSError(f"Audio playback exited with status {code}.")
        finally:
            try:
                if proc is not None:
                    self._terminate(proc)
                    await proc.wait()
            finally:
                if self._speak_proc is proc:
                    self._speak_proc = None
                path.unlink(missing_ok=True)

    def _synthesize(self, text: str) -> tuple[np.ndarray, int]:
        with self._synthesis_lock:
            voice = self._get_tts()
            chunks = list(voice.synthesize(text))
        if not chunks:
            return np.empty(0, dtype=np.int16), voice.config.sample_rate
        audio = np.frombuffer(b"".join(chunk.audio_int16_bytes for chunk in chunks), dtype="<i2")
        return audio.copy(), chunks[0].sample_rate

    async def _stop_speech(self) -> None:
        proc = self._speak_proc
        if proc is not None:
            if proc.returncode is None:
                self._speech_generation += 1
            self._terminate(proc)
            await proc.wait()

    async def close(self) -> None:
        await self.cancel()
        await self._stop_speech()
