"""Managed launch behavior without starting games, OBS, or a live stream."""

from tests.fixtures import StateTestCase
import tempfile
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from streaming import launch as launcher
from streaming.launch import OBS


class ReadinessTests(StateTestCase):


    def test_old_controller_session_cannot_satisfy_startup(self):
        process = Mock(returncode=None)
        process.poll.return_value = None
        control = Mock()
        control.snapshot.side_effect = [
            {"ready": True, "session": "old"}, {"ready": False, "session": "new"},
            {"ready": True, "session": "new"}]
        with patch.object(launcher.time, "sleep"):
            self.assertEqual(launcher.wait_for_game(process, control, "old", 10)["session"], "new")

    def test_chat_exit_prevents_stream_start(self):
        with tempfile.TemporaryDirectory() as folder:
            child = Mock()
            child.poll.return_value = 1
            with self.assertRaisesRegex(RuntimeError, "exited"):
                launcher.wait_for_chat([child], Path(folder) / "ready.json")


class OBSOwnershipTests(StateTestCase):
    def test_existing_live_stream_is_never_stopped(self):
        client = Mock()
        client.get_stream_status.return_value.output_active = True
        obs = OBS({"profile": "Managed", "scene_collection": "Games",
                   "scenes": {"vice_city": "VC"}, "settle_seconds": 0})
        with patch("streaming.launch.psutil.process_iter", return_value=[SimpleNamespace(info={"name": "obs64.exe"})]), \
                patch("streaming.launch.obsws_python.ReqClient", return_value=client), \
                patch("streaming.launch.subprocess.Popen") as popen:
            obs.prepare("vice_city")
            obs.start_stream()
            obs.close()
        popen.assert_not_called()
        client.set_current_profile.assert_not_called()
        client.set_current_scene_collection.assert_not_called()
        client.set_current_program_scene.assert_called_once_with("VC")
        client.start_stream.assert_not_called()
        client.stop_stream.assert_not_called()
        client.disconnect.assert_called_once()
        self.assertFalse(obs.started_stream)

    def test_scene_selected_before_stream_and_owned_stream_stops(self):
        client = Mock()
        client.get_stream_status.return_value.output_active = False
        obs = OBS({"scenes": {"vice_city": "VC"}, "settle_seconds": 0})
        with patch("streaming.launch.psutil.process_iter", return_value=[SimpleNamespace(info={"name": "obs64.exe"})]), \
                patch("streaming.launch.obsws_python.ReqClient", return_value=client):
            obs.prepare("vice_city")
        client.set_current_program_scene.assert_called_once_with("VC")
        client.start_stream.assert_not_called()
        client.get_stream_status.side_effect = [SimpleNamespace(output_active=False), SimpleNamespace(output_active=True)]
        obs.start_stream()
        obs.close()
        client.start_stream.assert_called_once()
        client.stop_stream.assert_called_once()


class ScheduledBroadcastTests(StateTestCase):
    def setUp(self):
        from core.config import BroadcastSchedule
        self.Schedule = BroadcastSchedule
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('core.files.DATABASE', self.root / 'runtime/app.sqlite3'))
        self.stack.enter_context(patch('core.config.ROOT', self.root))
        self.path = self.root / 'runtime/schedule-prod.json'
        self.now = self.at('2026-11-25T09:00:00')

    def at(self, value):
        from datetime import datetime
        return datetime.fromisoformat(value).replace(tzinfo=self.Schedule.ZONE).timestamp()

    def schedule(self, now=None):
        now = self.now if now is None else now
        with patch('core.config.time.time', return_value=now):
            return self.Schedule({}, now=now, path=self.path)

    def test_normal_day_has_four_full_sessions_and_two_hour_breaks(self):
        schedule = self.schedule()
        plan = schedule.upcoming(self.now)
        self.assertEqual([item['start'] for item in plan[:5]], [self.at(value) for value in (
            '2026-11-25T09:00:00','2026-11-25T13:00:00','2026-11-25T17:00:00',
            '2026-11-25T21:00:00','2026-11-26T09:00:00')])
        self.assertEqual([item['game'] for item in plan[:4]], ['san_andreas','vice_city','gta_iii','san_andreas'])
        self.assertTrue(schedule.start(self.now))
        schedule.finish(self.now + 7200)
        self.assertEqual(schedule.data['game'], 'vice_city')
        self.assertEqual(schedule.data['next_start_at'], self.now + 14400)


    def test_uninterrupted_live_stream_retains_its_original_end_time(self):
        schedule = self.schedule()
        schedule.start(self.now)
        with patch('core.config.time.time', return_value=self.now + 900):
            restored = self.Schedule({}, now=self.now + 900, path=self.path, resume_live=True)
        self.assertEqual(restored.data['phase'], 'live')
        self.assertEqual(restored.data['started_at'], self.now)
        self.assertEqual(restored.data['deadline'], self.now + 7200)
