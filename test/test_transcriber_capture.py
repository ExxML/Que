"""Tests for starting, stopping and failing audio capture.

Recording must start and stop exactly when asked, and every device failure must be reported
and still close the other source, so audio is never captured without the user knowing.
"""

import queue
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import numpy as np
import pyaudiowpatch  # type: ignore[import-untyped]
from numpy.typing import NDArray
from qt_application import application

from core.settings import SettingsStore
from core.transcriber import (
    DEVICE_DESCRIPTION,
    ECHO_LEAD,
    ENDPOINT_NAME,
    FORM_FACTOR,
    RENDER_DEVICES,
    SAMPLE_RATE,
    Transcriber,
    _CaptureState,
    _echo_processor,
    _EchoCanceller,
    _headphones,
)


class TranscriberTestCase(unittest.TestCase):
    """Create a transcriber over temporary settings, recording its failure reports."""

    def setUp(self) -> None:
        """Create the transcriber."""
        application()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.transcriber = Transcriber(
            SettingsStore(Path(directory.name) / "config.json")
        )
        self.failures: list[str] = []
        self.transcriber.session_failed.connect(
            lambda message, *_: self.failures.append(message)
        )
        self.stop_event = threading.Event()
        self.utterances: queue.Queue[tuple[str, Any] | None] = queue.Queue()

    def markers(self) -> int:
        """Count the completion markers queued for the transcription worker.

        Returns:
            int: The number of None entries.
        """
        count = 0
        while not self.utterances.empty():
            count += self.utterances.get_nowait() is None
        return count


class ToggleTests(TranscriberTestCase):
    """Start and stop recording on request."""

    def test_toggle_starts_then_stops(self) -> None:
        """Start both capture workers, then stop and announce it."""
        changes: list[bool] = []
        self.transcriber.recording_changed.connect(changes.append)
        with (
            patch.object(self.transcriber, "active_model", return_value="tiny"),
            patch("core.transcriber.threading.Thread") as thread,
        ):
            self.transcriber.toggle()
            self.transcriber.start()  # Already recording: nothing new starts
            self.transcriber.toggle()
        self.assertEqual(thread.call_count, 2)
        self.assertEqual(changes, [True, False])
        self.assertTrue(self.transcriber.stop_event.is_set())

    def test_no_model_while_downloading_explains_the_wait(self) -> None:
        """Ask the user to wait for a download instead of recording without a model."""
        statuses: list[str] = []
        self.transcriber.status_changed.connect(statuses.append)
        self.transcriber.downloading = "small"
        with patch.object(self.transcriber, "active_model", return_value=""):
            self.transcriber.start()
        self.assertFalse(self.transcriber.recording)
        self.assertIn("small model is still downloading", statuses[-1])

    def test_one_download_at_a_time(self) -> None:
        """Ignore a second download while one is running."""
        self.transcriber.downloading = "small"
        with patch("core.transcriber.threading.Thread") as thread:
            self.transcriber.download("medium")
        thread.assert_not_called()
        self.assertEqual(self.transcriber.downloading, "small")


class CaptureFailureTests(TranscriberTestCase):
    """Report every device failure and keep the other source's stream closed properly."""

    def capture(self, **patches: Any) -> None:
        """Run the capture loop for both sources with the given methods replaced.

        Args:
            **patches (Any): Transcriber methods to replace.
        """
        with (
            patch.object(pyaudiowpatch, "PyAudio"),
            patch.multiple(self.transcriber, **patches),
        ):
            self.transcriber._capture_sources(
                ("you", "them"), self.stop_event, self.utterances
            )

    def test_a_source_that_fails_mid_recording_is_closed_and_reported(self) -> None:
        """Close a failing source, report it, and keep the other until stopped."""
        polls = iter([OSError("unplugged"), None, None])

        def poll(capture: Any, *_args: Any) -> None:
            """Fail the microphone once, then stop the session.

            Args:
                capture (Any): The polled source.
            """
            result = next(polls)
            if capture.source == "you" and isinstance(result, Exception):
                raise result
            self.stop_event.set()

        close = MagicMock(side_effect=[OSError("busy"), None])
        self.capture(
            _open_source=MagicMock(
                side_effect=lambda _a, source, _n: MagicMock(source=source)
            ),
            _poll_source=poll,
            _close_source=close,
        )
        self.assertEqual(
            len(self.failures), 2
        )  # The poll failure, then the close failure
        self.assertIn("unplugged", self.failures[0])
        self.assertIn("busy", self.failures[1])
        self.assertEqual(close.call_count, 2)  # Both sources closed

    def test_finished_speech_goes_to_transcription(self) -> None:
        """Queue each completed utterance, labelled with its source."""

        def poll(capture: Any, *_args: Any) -> Any:
            """Return one utterance, then stop the session.

            Args:
                capture (Any): The polled source.

            Returns:
                Any: An utterance for the microphone, otherwise nothing.
            """
            self.stop_event.set()
            return np.ones(2, np.float32) if capture.source == "you" else None

        self.capture(
            _open_source=MagicMock(
                side_effect=lambda _a, source, _n: MagicMock(source=source)
            ),
            _poll_source=poll,
            _close_source=MagicMock(),
        )
        self.assertEqual(self.utterances.get_nowait()[0], "you")  # type: ignore[index]

    def test_a_source_that_cannot_open_is_reported(self) -> None:
        """Report a device that cannot open, and finish its transcription stream."""
        self.capture(_open_source=MagicMock(side_effect=OSError("no device")))
        self.assertEqual(len(self.failures), 2)
        self.assertEqual(self.markers(), 2)

    def test_audio_host_failure_reports_every_source(self) -> None:
        """Report both sources when the audio host itself fails."""
        with patch.object(pyaudiowpatch, "PyAudio", side_effect=OSError("no host")):
            self.transcriber._capture_sources(
                ("you", "them"), self.stop_event, self.utterances
            )
        self.assertEqual(len(self.failures), 2)
        self.assertEqual(self.markers(), 2)

    def test_missing_echo_cancellation_keeps_recording(self) -> None:
        """Warn that speakers may show up as You, without stopping either source."""
        self.stop_event.set()
        with patch(
            "core.transcriber._echo_processor", side_effect=OSError("no library")
        ):
            self.capture(
                _open_source=MagicMock(
                    side_effect=lambda _a, source, _n: MagicMock(
                        source=source, headphones=False
                    )
                ),
                _close_source=MagicMock(),
            )
        self.assertEqual(len(self.failures), 1)
        self.assertIn("Echo cancellation is unavailable", self.failures[0])
        self.assertIn("no library", self.failures[0])

    def test_echo_cancellation_follows_the_mode_and_device(self) -> None:
        """Skip headphones only in Automatic, and let Always on and Always off override it."""
        for mode, headphones, expected in (
            ("auto", False, True),
            ("auto", True, False),  # Headphones cannot echo
            ("on", True, True),  # A speaker reporting itself as a headset
            ("off", False, False),  # Earbuds reporting themselves as speakers
        ):
            with (
                self.subTest(mode=mode, headphones=headphones),
                patch(
                    "core.transcriber._echo_processor",
                    return_value=(MagicMock(), MagicMock()),
                ),
                patch.object(pyaudiowpatch, "PyAudio"),
            ):
                self.transcriber.echo_processor = None
                captures = {
                    source: MagicMock(source=source, headphones=headphones, echo=None)
                    for source in ("you", "them")
                }
                stop = threading.Event()
                stop.set()
                with patch.multiple(
                    self.transcriber,
                    _open_source=MagicMock(side_effect=captures.values()),
                    _close_source=MagicMock(),
                ):
                    self.transcriber._capture_sources(
                        ("you", "them"), stop, self.utterances, {}, mode
                    )
                self.assertEqual(captures["you"].echo is not None, expected)
                self.assertIs(captures["you"].echo, captures["them"].echo)

    def test_recordings_share_one_adapted_canceller(self) -> None:
        """Reuse the session's canceller with fresh stream timing for each recording."""
        with patch(
            "core.transcriber._echo_processor", return_value=(MagicMock(), MagicMock())
        ) as create:
            first = self.transcriber._echo_canceller()
            second = self.transcriber._echo_canceller()
        create.assert_called_once()
        self.assertIs(first.apm, second.apm)
        self.assertIsNot(first, second)

    def test_close_failure_at_shutdown_is_reported(self) -> None:
        """Report a stream that fails to close when the session ends."""
        self.stop_event.set()
        self.capture(
            _open_source=MagicMock(
                side_effect=lambda _a, source, _n: MagicMock(source=source)
            ),
            _close_source=MagicMock(side_effect=OSError("stuck")),
        )
        self.assertEqual(len(self.failures), 2)


class StreamTests(TranscriberTestCase):
    """Queue device audio without blocking, and flush speech on close."""

    def test_callback_queues_audio_and_keeps_the_stream_running(self) -> None:
        """Queue each callback's audio and tell PortAudio to continue."""
        audio = MagicMock()
        audio.get_default_wasapi_loopback.return_value = {
            "name": "Speakers [Loopback]",
            "maxInputChannels": 2,
            "defaultSampleRate": 48000,
            "index": 3,
        }
        capture = self.transcriber._open_source(audio, "them", "")
        callback = audio.open.call_args.kwargs["stream_callback"]
        self.assertEqual(
            callback(b"\x00" * 8),
            (None, int(pyaudiowpatch.paContinue)),
        )
        self.assertEqual(capture.chunks.get_nowait()[1], b"\x00" * 8)
        self.assertFalse(capture.headphones)  # No such device: treated as speakers

    def test_close_flushes_unfinished_speech(self) -> None:
        """Send speech still in progress to transcription when a source closes."""
        capture = MagicMock(source="you", echo=None)
        capture.segmenter.flush.return_value = np.ones(4, np.float32)
        self.transcriber._close_source(capture, self.utterances)
        source, utterance = self.utterances.get_nowait()  # type: ignore[misc]
        self.assertEqual(source, "you")
        self.assertEqual(len(utterance), 4)
        self.assertIsNone(self.utterances.get_nowait())
        capture.stream.close.assert_called_once()

    def test_close_cleans_microphone_audio_still_waiting(self) -> None:
        """Clean and transcribe the microphone audio held back for its call audio."""
        capture = MagicMock(source="you")
        capture.segmenter.feed.return_value = np.ones(3, np.float32)
        capture.segmenter.flush.return_value = None
        self.transcriber._close_source(capture, self.utterances)
        self.assertEqual(capture.echo.cancel.call_args.args[2], 0.0)  # Nothing held
        source, utterance = self.utterances.get_nowait()  # type: ignore[misc]
        self.assertEqual((source, len(utterance)), ("you", 3))
        self.assertIsNone(self.utterances.get_nowait())

    def test_polling_pairs_call_audio_with_the_microphone(self) -> None:
        """Hand call audio to the canceller and transcribe the cleaned microphone audio."""
        echo = MagicMock()
        echo.cancel.return_value = np.zeros(0, np.float32)
        for source in ("them", "you"):
            capture = _CaptureState(source, 1, SAMPLE_RATE)
            capture.stream = MagicMock()
            capture.echo = echo
            capture.chunks.put((5.0, np.ones(1600, np.float32).tobytes()))
            self.transcriber._poll_source(capture, self.stop_event, 0.0)
        self.assertEqual(echo.add_reference.call_args.args[1], 5.0)
        self.assertEqual(echo.cancel.call_args.args[1], 5.0)


class EchoCancellationTests(unittest.TestCase):
    """Remove speaker sound from the microphone while keeping your own voice."""

    def test_headphones_are_recognised_from_the_windows_device_type(self) -> None:
        """Match the loopback to its Windows output device and read whether it is headphones."""
        devices: dict[str, dict[str, object] | None] = {
            "0": None,  # Never finished setting up
            "1": {
                ENDPOINT_NAME: "Speakers",
                DEVICE_DESCRIPTION: "Realtek",
                FORM_FACTOR: 1,
            },
            "2": {
                ENDPOINT_NAME: "Headphones",
                DEVICE_DESCRIPTION: "Buds",
                FORM_FACTOR: 3,
            },
        }

        def open_key(_parent: object, path: str) -> MagicMock:
            """Open the device list or one device's properties.

            Args:
                path (str): The registry path.

            Returns:
                MagicMock: A key whose context yields the device's properties.
            """
            if path == RENDER_DEVICES:
                return MagicMock()
            properties = devices[path.split("\\")[0]]
            if properties is None:
                raise OSError("no properties")
            key = MagicMock()
            key.__enter__.return_value = properties
            return key

        registry = MagicMock()
        registry.QueryInfoKey.return_value = (len(devices), 0, 0)
        registry.EnumKey.side_effect = lambda _key, index: str(index)
        registry.OpenKey.side_effect = open_key
        registry.QueryValueEx.side_effect = lambda properties, name: (
            properties[name],
            4,
        )
        with patch("core.transcriber.winreg", registry):
            self.assertTrue(_headphones("Headphones (Buds) [Loopback]"))
            self.assertFalse(_headphones("Speakers (Realtek) [Loopback]"))
            self.assertFalse(_headphones("Unplugged (Gone) [Loopback]"))
            registry.OpenKey.side_effect = OSError("no access")
            self.assertFalse(_headphones("Headphones (Buds) [Loopback]"))

    def test_call_audio_is_placed_by_arrival_time(self) -> None:
        """Pair call audio with the microphone audio heard as it played, skipping what cannot pair."""
        canceller = _EchoCanceller(MagicMock(), MagicMock(), threading.Lock())
        chunk = np.ones(1600, np.float32)
        canceller.add_reference(chunk, 1.0)  # No microphone audio yet
        self.assertEqual(canceller.reference.size, 0)
        canceller.mic = np.zeros(8000, np.float32)  # Waiting, newest sample at 1 s
        canceller.mic_time = 1.0
        canceller.add_reference(chunk, 3.0)  # The microphone stalled
        self.assertEqual(canceller.reference.size, 0)
        canceller.add_reference(chunk, 1.0)
        end = 8000 - round(ECHO_LEAD * SAMPLE_RATE)
        self.assertEqual(canceller.reference.size, end)
        self.assertFalse(
            canceller.reference[: end - 1600].any()
        )  # Nothing played before
        canceller.add_reference(chunk, 1.11)  # A little late: continues unbroken
        self.assertEqual(canceller.reference.size, end + 1600)
        canceller.add_reference(np.ones(end + 2600, np.float32), 1.0)
        self.assertEqual(canceller.reference.size, end)  # Older than any waiting audio
        self.assertTrue(canceller.reference.all())

    def test_speaker_echo_is_removed_and_your_voice_kept(self) -> None:
        """Cancel echo across chunks out of step and silent gaps, and leave speech alone."""
        rng = np.random.default_rng(0)
        times = np.arange(SAMPLE_RATE * 10) / SAMPLE_RATE
        # Syllable-rate bursts of call audio, a pause where nothing plays, then quiet
        call = (
            rng.standard_normal(times.size) * (np.sin(2 * np.pi * 3 * times) > 0) * 0.3
        ).astype(np.float32)
        call[((times >= 2) & (times < 3)) | (times >= 6)] = 0
        delay = int(0.03 * SAMPLE_RATE)  # Speaker to microphone
        mic = np.zeros(times.size, np.float32)
        mic[delay:] = 0.5 * call[:-delay]
        voice = (times >= 7) & (times < 9)
        mic[voice] = rng.standard_normal(int(voice.sum())).astype(np.float32) * 0.1
        chunk = SAMPLE_RATE // 10
        events = [
            (index + chunk + 30, "you", mic[index : index + chunk])
            for index in range(0, times.size, chunk)
        ]
        # The loopback's chunks start elsewhere and arrive only while something plays
        events += [
            (index + chunk + 50, "them", call[index : index + chunk])
            for index in range(750, times.size, chunk)
            if call[index : index + chunk].any()
        ]
        canceller = _EchoCanceller(*_echo_processor(), threading.Lock())
        cleaned = []
        for arrival, source, samples in sorted(events, key=lambda event: event[0]):
            if source == "them":
                canceller.add_reference(samples, arrival / SAMPLE_RATE)
            else:
                cleaned.append(canceller.cancel(samples, arrival / SAMPLE_RATE))
        cleaned.append(canceller.cancel(np.zeros(0, np.float32), 0.0, 0.0))
        output = np.concatenate(cleaned)
        self.assertEqual(output.size, times.size)

        def level(samples: NDArray[np.float32]) -> float:
            """Measure loudness.

            Args:
                samples (NDArray[np.float32]): The audio.

            Returns:
                float: The mean power in decibels.
            """
            return float(10 * np.log10(np.mean(samples**2) + 1e-12))

        echo = (times >= 4) & (times < 6)  # After the pause, once adapted
        self.assertGreater(level(mic[echo]) - level(output[echo]), 25)
        speech = (times >= 7.2) & (times < 8.8)
        self.assertLess(abs(level(mic[speech]) - level(output[speech])), 1)


if __name__ == "__main__":
    unittest.main()
