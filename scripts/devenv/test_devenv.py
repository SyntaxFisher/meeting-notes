import argparse
import array
import math
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
import wave

import devenv


class PassageTests(unittest.TestCase):
    def setUp(self):
        self.segments = [
            dict(start=1, end=2, speaker="A", text="Am ersten"),
            dict(start=2, end=3, speaker="A", text="Tag."),
            dict(start=3, end=4, speaker="B", text="Genau!"),
            dict(start=6, end=7, speaker="A", text="Genau."),
        ]
        self.checks = [["same", [1, 3, "ersten Tag"], [6, 7, "genau"]],
                       ["different", [1, 2, "am"], [3, 4, "genau"]]]

    def test_segmentation_and_label_numbers_do_not_matter(self):
        self.assertEqual(list(devenv.check_passages(self.segments, self.checks)), [])
        for segment in self.segments:
            segment["speaker"] = "S2" if segment["speaker"] == "A" else "S1"
        self.assertEqual(list(devenv.check_passages(self.segments, self.checks)), [])

    def test_regressions_and_ambiguous_evidence_fail(self):
        self.segments[1]["speaker"] = "B"
        self.segments[2]["speaker"] = "A"
        self.checks.extend([["same", [3, 7, "genau"], [6, 7, "genau"]],
                            ["same", [4, 6, "genau"], [6, 7, "genau"]]])
        errors = list(devenv.check_passages(self.segments, self.checks))
        self.assertEqual(len(errors), 4)
        for error, expected in zip(errors, ["no single speaker", "different", "found 2", "found 0"]):
            self.assertIn(expected, error)


class LivePlaybackTests(unittest.TestCase):
    def test_scoring_rejects_split_and_truncated_recordings(self):
        first = {"id": "first", "started_at": "2026-01-01T12:00:00+00:00",
                 "ended_at": "2026-01-01T12:00:10+00:00", "status": "complete"}
        second = {**first, "id": "second", "started_at": "2026-01-01T12:00:12+00:00",
                  "ended_at": "2026-01-01T12:01:00+00:00"}
        from datetime import datetime
        expected_end = datetime.fromisoformat(second["ended_at"]).timestamp()
        with self.assertRaisesRegex(SystemExit, "split into multiple recordings"):
            devenv.check_recording_continuity([first, second], expected_end)
        with self.assertRaisesRegex(SystemExit, "before playback finished"):
            devenv.check_recording_continuity([first], expected_end)
        devenv.check_recording_continuity([{**first, "ended_at": second["ended_at"]}],
                                         expected_end)
        devenv.check_recording_continuity([{**first, "status": "recording"}], expected_end)

    def test_unmute_ignores_another_windows_stale_button(self):
        live = "Unmute mic"
        stale = "Mute mic"

        def control(action, pattern, *_):
            nonlocal live
            if action == "press":
                if re.search(pattern, live):
                    live = "Mute mic"
                    return argparse.Namespace(returncode=0)
                return argparse.Namespace(returncode=1)
            found = any(re.search(pattern, label) for label in (live, stale))
            return argparse.Namespace(returncode=0 if found else 1)

        with patch.object(devenv, "teams_control", side_effect=control):
            devenv.desktop_set_muted(False)
        self.assertEqual(live, "Mute mic")

    def test_actions_reach_the_desktop_and_guests(self):
        class Button:
            def __init__(self):
                self.pressed = "false"
                self.clicks = 0

            @property
            def first(self):
                return self

            def get_attribute(self, name):
                return self.pressed if name == "aria-pressed" else None

            def click(self, timeout=None):
                self.clicks += 1
                self.pressed = "true" if self.pressed == "false" else "false"

        class Page:
            def __init__(self):
                self.button = Button()

            def get_by_role(self, role, name):
                assert role == "button" and name.match("Raise")
                return self.button

        page = Page()
        calls = []
        screen = {"fullscreen": False, "desktop": "first"}

        def control(*args, **_):
            calls.append(args)
            if args == ("fullscreen", "--meeting"):
                screen.update(fullscreen=True, desktop="meeting")
            elif args == ("raise", "--main", "--all-desktops"):
                screen["desktop"] = "first"
            elif args == ("fullscreen", ".", "off", "--all-desktops"):
                screen["fullscreen"] = False
            # macOS lists only the current desktop's windows.
            listed = {"--main": screen["desktop"] == "first",
                      "--meeting": screen["desktop"] == "meeting" or not screen["fullscreen"]}
            return subprocess.CompletedProcess(args, int(args[0] == "has" and not listed[args[1]]))

        with patch.object(devenv, "teams_control", side_effect=control), \
                patch.object(devenv, "desktop_set_muted",
                                  side_effect=lambda muted: calls.append(("muted", muted))):
            devenv.run_action({"action": "raise-hand", "speaker": "kim"}, {"kim": page})
            devenv.run_action({"action": "raise-hand", "speaker": "kim"}, {"kim": page})
            devenv.run_action({"action": "teams-view", "view": "chat"}, {})
            with patch.object(devenv.time, "sleep"):
                devenv.run_action({"action": "teams-view", "view": "other-desktop"}, {})
                devenv.run_action({"action": "teams-view", "view": "meeting"}, {})
            devenv.run_action({"action": "lower-hand", "speaker": "kim"}, {"kim": page})
            devenv.run_action({"action": "mute"}, {})
        self.assertEqual(page.button.clicks, 2, "Raising a raised hand changes nothing")
        self.assertEqual(page.button.pressed, "false")
        self.assertEqual([call for call in calls if call[0] != "has"], [
            ("raise", "--main"),
            ("fullscreen", "--meeting"), ("raise", "--main", "--all-desktops"),
            ("fullscreen", ".", "off", "--all-desktops"),
            ("minimize", "--meeting", "off"), ("raise", "--meeting"),
            ("muted", True)])
        truth = {"events": [{"at": 1, "clip": "a.wav", "speaker": "kim"},
                            {"at": 2, "action": "raise-hand", "speaker": "kim"}]}
        self.assertEqual(devenv.guest_plan(truth, "kim"), [{"id": "a.wav", "at": 1}])

    def test_only_a_covered_meeting_window_may_lack_a_compact_view(self):
        clock = [0.0]
        missing = subprocess.CompletedProcess([], 1)
        action = {"action": "teams-view", "view": "compact-minimized"}
        with patch.object(devenv, "teams_control", return_value=missing), \
                patch.object(devenv.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(devenv.time, "sleep",
                             side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds)):
            with patch.object(devenv, "COVERS", [object()]), patch("builtins.print"):
                devenv.run_action(action, {})
            self.assertLess(clock[0], 2.5, "The next turn must not start late")
            with patch.object(devenv, "COVERS", []), self.assertRaises(SystemExit):
                devenv.run_action(action, {})

    def test_a_guest_shares_and_stops_sharing_once(self):
        class Buttons:
            def __init__(self, page, label):
                self.page, self.label = page, label

            def count(self):
                return int(self.page.sharing == (self.label == "stop"))

            @property
            def first(self):
                return self

            def click(self, timeout):
                self.page.clicks += 1
                self.page.sharing = self.label == "share"

        class Page:
            sharing, clicks = False, 0

            def get_by_role(self, role, name):
                return Buttons(self, "stop" if name.match("Stop sharing") else "share")

        page = Page()
        for action in ("share-screen", "share-screen", "stop-sharing", "stop-sharing"):
            devenv.run_action({"action": action, "speaker": "lena"}, {"lena": page})
        self.assertFalse(page.sharing)
        self.assertEqual(page.clicks, 2, "Sharing twice or stopping twice changes nothing")

    def test_muted_speech_plays_but_is_absent_from_the_expected_recording(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            clip = directory / "tone.wav"
            rate = 8000
            with wave.open(str(clip), "wb") as audio:
                audio.setparams((1, 2, rate, 0, "NONE", "not compressed"))
                audio.writeframes(array.array("h", (
                    int(9000 * math.sin(2 * math.pi * 440 * n / rate)) for n in range(rate)
                )).tobytes())
            truth = {"duration": 4, "events": [
                {"clip": str(clip), "muted": False, "at": 0},
                {"clip": str(clip), "muted": True, "at": 2},
            ]}
            for include_muted in (False, True):
                output = directory / f"{include_muted}.wav"
                devenv.mix(truth, output, include_muted=include_muted)
                with wave.open(str(output)) as audio:
                    samples = array.array("h", audio.readframes(audio.getnframes()))
                    rate = audio.getframerate()
                audible = max(map(abs, samples[rate // 10:rate // 2]))
                muted = max(map(abs, samples[rate * 2 + rate // 10:rate * 2 + rate // 2]))
                self.assertGreater(audible, 5000)
                self.assertEqual(muted > 5000, include_muted)

    def test_failed_playback_closes_guests_before_leaving_the_desktop(self):
        page = Mock()
        page.get_by_role.return_value.count.return_value = 1
        browser = Mock(contexts=[Mock(pages=[page])])
        playwright = Mock()
        playwright.chromium.launch.return_value = browser
        order = []
        browser.close.side_effect = lambda: order.append("browser")
        args = argparse.Namespace(headed=False, leave=True, no_desktop=False)
        with patch.object(devenv, "teams_control", return_value=argparse.Namespace(returncode=0)), \
                patch.object(devenv, "desktop_leave", side_effect=lambda: order.append("desktop")):
            with self.assertRaisesRegex(RuntimeError, "playback failed"):
                with devenv.guest_browser(playwright, args):
                    raise RuntimeError("playback failed")
        self.assertEqual(order, ["browser", "desktop"])
        page.get_by_role.return_value.first.click.assert_called_once()


if __name__ == "__main__":
    unittest.main()
