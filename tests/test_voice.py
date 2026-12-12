"""Offline voice smoke test using generated samples only (no microphone/output)."""

import unittest
import asyncio
import re
import tempfile
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np

from home_config import use_config
from nori.voice import MODEL_DIR, SAMPLE_RATE, Voice, tts_model


class CaptureLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def test_fast_release_closes_a_recorder_that_is_still_starting(self):
        spawning = asyncio.Event()
        allow_start = asyncio.Event()
        terminated = asyncio.Event()

        class Recorder:
            returncode = None

            def terminate(self):
                self.returncode = 0
                terminated.set()

            async def communicate(self):
                await terminated.wait()
                return None, b""

        async def spawn(command, *args, **kwargs):
            self.assertEqual(command, "pw-record")
            self.assertNotIn("--sample-count", args)
            spawning.set()
            await allow_start.wait()
            return Recorder()

        async def ding():
            await asyncio.Event().wait()

        with tempfile.TemporaryDirectory() as directory, patch("nori.voice.RUNTIME_DIR", Path(directory)):
            voice = Voice()
            with patch("asyncio.create_subprocess_exec", spawn), patch.object(voice, "_play_ding", ding):
                starting = asyncio.create_task(voice.start(bounded=False))
                await asyncio.wait_for(spawning.wait(), 1)
                releasing = asyncio.create_task(voice.finish())
                await asyncio.sleep(0)
                self.assertFalse(releasing.done())
                allow_start.set()
                await asyncio.wait_for(starting, 1)
                self.assertEqual(await asyncio.wait_for(releasing, 1), ("", False))
            self.assertTrue(terminated.is_set())
            self.assertEqual(list(Path(directory).iterdir()), [])

    async def test_status_one_requires_expected_stop_and_complete_audio(self):
        cases = [
            ("key release", 200, False, b"", False, True),
            ("sample limit", SAMPLE_RATE, True, b"", False, True),
            ("early exit", 200, True, b"", False, False),
            ("stream error during release", 200, False, b"stream node 1 error: disconnected", False, False),
            ("truncated data", 200, False, b"", True, False),
            ("empty data", 0, False, b"", False, False),
        ]
        for label, frames, already_exited, diagnostic, truncate, transcribes in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                runtime = Path(directory)

                class Recorder:
                    returncode = 1 if already_exited else None

                    def terminate(self):
                        self.returncode = 1

                    async def communicate(self):
                        return None, diagnostic

                async def spawn(command, *args, **kwargs):
                    self.assertEqual(command, "pw-record")
                    self.assertEqual(args[-3:-1], ("--sample-count", str(SAMPLE_RATE)))
                    self.assertEqual(kwargs["stderr"], asyncio.subprocess.PIPE)
                    path = Path(args[-1])
                    with wave.open(str(path), "wb") as wav:
                        wav.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
                        wav.writeframes(b"\x00\x00" * frames)
                    if truncate:
                        path.write_bytes(path.read_bytes()[:-2])
                    return Recorder()

                with patch("nori.voice.RUNTIME_DIR", runtime):
                    voice = Voice()
                voice.capture_seconds = 1
                with (patch("nori.voice.RUNTIME_DIR", runtime),
                      patch("asyncio.create_subprocess_exec", spawn),
                      patch.object(voice, "_play_ding", return_value=None),
                      patch.object(voice, "_transcribe", return_value=("fixture audio", False)) as transcribe):
                    await voice.start()
                    if transcribes:
                        self.assertEqual(await voice.finish(), ("fixture audio", False))
                        transcribe.assert_called_once()
                        self.assertEqual(len(transcribe.call_args.args[0]), frames)
                    else:
                        with self.assertRaisesRegex(OSError, "status 1"):
                            await voice.finish()
                        transcribe.assert_not_called()
                self.assertEqual(list(runtime.iterdir()), [])


class TranscriptionPreparationTest(unittest.IsolatedAsyncioTestCase):
    def fake_recognizer(self, text):
        seen = {}

        class Stream:
            result = type("Result", (), {"text": text, "tokens": ["a"], "ys_log_probs": [-0.01]})()

            def accept_waveform(self, rate, audio):
                seen["audio"] = audio

        class Recognizer:
            def create_stream(self):
                return Stream()

            def decode_stream(self, stream):
                pass

        return Recognizer(), seen

    def test_audio_is_padded_with_silence_and_the_name_and_place_are_corrected(self):
        use_config(self)
        recognizer, seen = self.fake_recognizer("Nori what's the weather in berth")
        with tempfile.TemporaryDirectory() as directory, patch("nori.voice.RUNTIME_DIR", Path(directory)):
            voice = Voice()
        audio = np.full(SAMPLE_RATE // 2, 0.5, dtype=np.float32)
        with patch.object(voice, "_get_recognizer", return_value=recognizer):
            text, confident = voice._transcribe(audio)
        self.assertEqual(text, "Nori what's the weather in Perth")
        self.assertTrue(confident)
        padded = seen["audio"]
        gap = int(0.4 * SAMPLE_RATE)
        self.assertEqual(len(padded), len(audio) + 2 * gap)
        self.assertFalse(padded[:gap].any() or padded[-gap:].any())
        np.testing.assert_array_equal(padded[gap:-gap], audio)

    def test_preload_loads_and_runs_both_models_under_their_locks(self):
        with tempfile.TemporaryDirectory() as directory, patch("nori.voice.RUNTIME_DIR", Path(directory)):
            voice = Voice()
        held = []

        class Recognizer:
            def create_stream(inner):
                held.append(("recognizer", voice._recognition_lock.locked()))

                class Stream:
                    def accept_waveform(self, rate, audio):
                        pass

                return Stream()

            def decode_stream(self, stream):
                pass

        class Tts:
            def synthesize(inner, text):
                held.append(("tts", voice._synthesis_lock.locked()))
                return iter(())

        with patch.object(voice, "_get_recognizer", return_value=Recognizer()), \
                patch.object(voice, "_get_tts", return_value=Tts()):
            voice.preload()
        self.assertEqual(held, [("recognizer", True), ("tts", True)])
        self.assertFalse(voice._recognition_lock.locked() or voice._synthesis_lock.locked())

    def test_audio_stats_show_whether_speech_touches_either_edge(self):
        audio = np.zeros(SAMPLE_RATE, dtype=np.float32)
        audio[1600:8000] = 0.3
        stats = Voice._audio_stats(audio)
        self.assertEqual((stats["ms"], stats["lead_ms"], stats["tail_ms"]), (1000, 100, 500))
        self.assertEqual(stats["peak"], 0.3)
        silent = Voice._audio_stats(np.zeros(SAMPLE_RATE, dtype=np.float32))
        self.assertEqual((silent["lead_ms"], silent["tail_ms"]), (None, None))

    async def test_release_keeps_recording_for_the_tail_before_stopping(self):
        stopped_at = []

        class Recorder:
            returncode = None

            def terminate(self):
                stopped_at.append(asyncio.get_running_loop().time())
                self.returncode = 0

            async def communicate(self):
                while self.returncode is None:
                    await asyncio.sleep(0.005)
                return None, b""

        async def spawn(*args, **kwargs):
            return Recorder()

        with tempfile.TemporaryDirectory() as directory, patch("nori.voice.RUNTIME_DIR", Path(directory)):
            voice = Voice()
            voice.tail_seconds = 0.1
            with patch("asyncio.create_subprocess_exec", spawn), patch.object(voice, "_play_ding", return_value=None):
                await voice.start(bounded=False)
                released = asyncio.get_running_loop().time()
                await voice.finish()
        self.assertGreaterEqual(stopped_at[0] - released, 0.09)


@unittest.skipUnless(
    (MODEL_DIR / "stt/model.int8.onnx").is_file()
    and tts_model().is_file(),
    "run bin/setup-voice first",
)
class OfflineVoiceSmokeTest(unittest.TestCase):
    def test_finish_without_capture_is_empty(self):
        self.assertEqual(asyncio.run(Voice().finish()), ("", False))

    def test_synthetic_speech_transcribes(self):
        voice = Voice()
        try:
            samples, rate = voice._synthesize("Hello there.")
            generated = samples.astype(np.float32) / 32768.0
            if rate != 16_000:
                old_time = np.arange(len(generated), dtype=np.float32) / rate
                new_time = np.arange(round(len(generated) * 16_000 / rate), dtype=np.float32) / 16_000
                generated = np.interp(new_time, old_time, generated).astype(np.float32)
            result, confident = voice._transcribe(generated)
            self.assertEqual(re.sub(r"[^a-z ]", "", result.lower()).split(), ["hello", "there"])
            self.assertFalse(confident)  # The bundled NeMo CTC decoder returns no token scores.
            self.assertEqual(voice._transcribe(np.zeros(16_000, dtype=np.float32)), ("", False))
        finally:
            # No playback is started by this test.
            asyncio.run(voice.close())



class VoiceChoiceTest(unittest.TestCase):
    def test_default_voice_is_the_installed_piper_voice(self):
        use_config(self, '')
        self.assertEqual(tts_model(), MODEL_DIR / "piper/en_US-ryan-medium.onnx")

    def test_a_voice_set_in_config_is_used(self):
        use_config(self, 'voice = "~/voices/en_GB-alba-medium.onnx"\n')
        self.assertEqual(tts_model(), Path.home() / "voices/en_GB-alba-medium.onnx")

if __name__ == "__main__":
    unittest.main()
