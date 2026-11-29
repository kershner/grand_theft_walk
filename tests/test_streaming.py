"""Managed launch behavior without starting games, OBS, or a live stream."""

from tests.fixtures import StateTestCase
import tempfile
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from streaming import launch as launcher
from streaming.launch import OBS
from streaming.obs import poster_message


class ReadinessTests(StateTestCase):
    def test_empty_capture_cannot_start_gameplay(self):
        obs = OBS({'scenes': {'san_andreas': 'SA'}})
        obs.client = Mock()
        capture = {'inputKind': 'window_capture', 'sceneItemEnabled': True,
                   'sceneItemTransform': {'sourceWidth': 0, 'sourceHeight': 0}}
        obs.client.get_scene_item_list.return_value.scene_items = [capture]
        self.assertFalse(obs.capture_ready('san_andreas'))
        capture['sceneItemTransform'].update(sourceWidth=1920, sourceHeight=1080)
        self.assertTrue(obs.capture_ready('san_andreas'))
        capture['sceneItemEnabled'] = False
        self.assertFalse(obs.capture_ready('san_andreas'))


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
    @patch('streaming.launch.configure_backgrounds')
    def test_reloading_owned_live_broadcast_preserves_on_air_scene_and_text(self, backgrounds):
        client = Mock()
        client.get_stream_status.return_value.output_active = True
        obs = OBS({'scheduled': True, 'recover_owned': True})
        with patch('streaming.launch.psutil.process_iter', return_value=[SimpleNamespace(info={'name': 'obs64.exe'})]), \
                patch('streaming.launch.obsws_python.ReqClient', return_value=client):
            obs.prepare('san_andreas')
        self.assertTrue(obs.started_stream)
        backgrounds.assert_not_called()
        client.set_current_program_scene.assert_not_called()
        client.set_input_settings.assert_not_called()
        client.start_stream.assert_not_called()
        client.stop_stream.assert_not_called()

    @patch('streaming.launch.configure_backgrounds')
    def test_existing_live_stream_is_never_stopped(self, backgrounds):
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

    @patch('streaming.launch.configure_backgrounds')
    def test_scene_selected_before_stream_and_owned_stream_stops(self, backgrounds):
        client = Mock()
        client.get_stream_status.return_value.output_active = False
        obs = OBS({"scenes": {"vice_city": "VC"}, "settle_seconds": 0})
        with patch("streaming.launch.psutil.process_iter", return_value=[SimpleNamespace(info={"name": "obs64.exe"})]), \
                patch("streaming.launch.obsws_python.ReqClient", return_value=client):
            obs.prepare("vice_city")
        client.set_current_program_scene.assert_called_once_with("VC")
        client.start_stream.assert_not_called()
        client.get_stream_status.side_effect = [SimpleNamespace(output_active=False), SimpleNamespace(output_active=True),
                                               SimpleNamespace(output_active=False)]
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

    def test_sessions_and_two_hour_breaks_continue_across_midnight(self):
        schedule = self.schedule()
        plan = schedule.upcoming(self.now)
        self.assertEqual([item['start'] for item in plan[:5]], [self.at(value) for value in (
            '2026-11-25T09:00:00','2026-11-25T13:00:00','2026-11-25T17:00:00',
            '2026-11-25T21:00:00','2026-11-26T01:00:00')])
        self.assertEqual([item['game'] for item in plan[:4]], ['san_andreas','vice_city','gta_iii','san_andreas'])
        self.assertTrue(schedule.start(self.now))
        schedule.finish(self.now + 7200)
        self.assertEqual(schedule.data['game'], 'vice_city')
        self.assertEqual(schedule.data['next_start_at'], self.now + 14400)

    def test_late_night_and_early_morning_sessions_start_immediately(self):
        for timestamp in ('2026-11-25T23:59:00', '2026-11-26T01:00:00', '2026-11-26T08:00:00'):
            with self.subTest(timestamp=timestamp):
                now = self.at(timestamp)
                schedule = self.schedule(now)
                self.assertTrue(schedule.start(now))
                self.assertEqual(schedule.data['deadline'], now + 7200)
                self.assertEqual(schedule.data['next_start_at'], now + 14400)
                plan = schedule.upcoming(now, count=20)
                self.assertEqual([p['start'] for p in plan],
                                 [now + 14400 * i for i in range(1, 21)])

    def test_start_command_skips_break_and_stale_retry_but_keeps_opening_countdown(self):
        schedule = self.schedule()
        schedule.data.update(deadline=self.now + 7200, resume_seconds=123, retry_at=self.now + 60)
        schedule.request_start(self.now, 'vice_city')
        self.assertEqual(schedule.data['game'], 'vice_city')
        self.assertEqual(schedule.data['next_start_at'], self.now)
        self.assertNotIn('resume_seconds', schedule.data)
        schedule.starting(self.now)
        self.assertEqual(schedule.data['next_start_at'], self.now + schedule.poster_seconds)
        schedule.start(self.now + schedule.poster_seconds)
        self.assertEqual(schedule.data['session_seconds'], 7200)

    def test_start_command_leaves_active_broadcast_untouched(self):
        schedule = self.schedule()
        schedule.start(self.now)
        original = dict(schedule.data)
        schedule.request_start(self.now + 60, 'vice_city')
        self.assertEqual(schedule.data, original)

    def test_old_overnight_wait_becomes_a_normal_break(self):
        from core.files import write_state
        now = self.at('2026-11-26T00:30:00')
        write_state(self.path, dict(game='vice_city', phase='overnight',
                                   deadline=now + 1800, next_start_at=self.at('2026-11-26T09:00:00'),
                                   slot_id='previous'))
        schedule = self.schedule(now)
        self.assertEqual(schedule.data['phase'], 'break')
        self.assertEqual(schedule.data['next_start_at'], now + 1800)
        self.assertEqual(schedule.data['game'], 'vice_city')

    def test_resuming_live_session_removes_morning_deferral_without_resetting_gameplay(self):
        from core.files import read_state, write_state
        now = self.at('2026-11-25T21:00:00')
        schedule = self.schedule(now)
        schedule.start(now)
        data = read_state(self.path)
        data['next_start_at'] = self.at('2026-11-26T09:00:00')
        write_state(self.path, data)
        restored = self.Schedule({}, now=now + 3600, path=self.path, resume_live=True)
        self.assertEqual(restored.data['started_at'], now)
        self.assertEqual(restored.data['deadline'], now + 7200)
        self.assertEqual(restored.data['next_start_at'], now + 14400)


    def test_uninterrupted_live_stream_retains_its_original_end_time(self):
        schedule = self.schedule()
        schedule.start(self.now)
        with patch('core.config.time.time', return_value=self.now + 900):
            restored = self.Schedule({}, now=self.now + 900, path=self.path, resume_live=True)
        self.assertEqual(restored.data['phase'], 'live')
        self.assertEqual(restored.data['started_at'], self.now)
        self.assertEqual(restored.data['deadline'], self.now + 7200)

    def test_recovery_preserves_remaining_time_without_repeating_countdown(self):
        schedule = self.schedule()
        schedule.start(self.now)
        schedule.retry(self.now + 1800, 'Controller disconnected')
        self.assertEqual(schedule.data['resume_seconds'], 5400)
        self.assertEqual(schedule.data['retry_at'], self.now + 1805)
        self.assertEqual(poster_message('starting', schedule.data['next_start_at'], self.now + 1801),
                         "Walkin' starting soon...")
        schedule.start(self.now + 1810)
        self.assertEqual(schedule.data['session_seconds'], 5400)
        self.assertEqual(schedule.data['deadline'], self.now + 7210)

    def test_shared_duration_controls_opening_and_closing(self):
        schedule = self.Schedule({'SCHEDULE': {'poster_minutes': 3}}, now=self.now, path=self.path)
        schedule.starting(self.now)
        self.assertEqual(poster_message('starting', schedule.data['next_start_at'], self.now),
                         "Walkin' starting soon: 3m00s")
        schedule.start(self.now + 180)
        schedule.ending(self.now + 7380)
        self.assertEqual(schedule.data['deadline'], self.now + 7560)
        schedule.finish(self.now + 7560)
        self.assertEqual(schedule.data['next_start_at'], self.now + 14580)

    def test_countdown_precedes_launch_and_closing_precedes_stream_stop(self):
        self.check_countdown_and_closing()

    def test_launcher_runs_full_session_through_midnight(self):
        self.now = self.at('2026-11-25T23:00:00')
        self.check_countdown_and_closing()

    def check_countdown_and_closing(self):
        from copy import deepcopy
        from chat import twitch
        records, events, clock = {}, [], [self.now]
        store, obs, games, service, worker = Mock(), Mock(), Mock(), Mock(), Mock()
        def read(key):
            if key not in records:
                raise FileNotFoundError(key)
            return deepcopy(records[key])
        store.read.side_effect = read
        store.write.side_effect = lambda key, value: records.update({key: deepcopy(value)})
        store.delete.side_effect = lambda key: records.pop(key, None)
        obs.started_stream = False
        obs.client.get_stream_status.return_value = SimpleNamespace(output_active=True, output_reconnecting=False)
        obs.capture_ready.return_value = True
        games.active.snapshot.return_value = {'ready': True}
        def note(name):
            return lambda *args: events.append((name, clock[0]))
        for method in ('start_stream', 'stop_stream', 'show_poster', 'show_game'):
            getattr(obs, method).side_effect = note(method)
        games.walking.side_effect = lambda enabled: events.append(('walking', clock[0])) if enabled else None
        games.close.side_effect = note('game_close')
        def prepare(game):
            events.append(('game_launch', clock[0]))
            clock[0] += 30  # Loading time must not consume the two-hour session.
        games.prepare.side_effect = prepare
        service.poll.return_value = None
        def spawn(args, **kwargs):
            service.args = args
            return service
        def tick(_):
            if clock[0] >= self.now + 7590:
                raise KeyboardInterrupt
            clock[0] += 5
        worker.submit.return_value.done.return_value = False
        replacements = [
            patch('core.files.StateStore', return_value=store),
            patch.object(launcher, 'ROOT', self.root),
            patch.object(launcher.time, 'time', side_effect=lambda: clock[0]),
            patch.object(launcher.time, 'monotonic', side_effect=lambda: clock[0]),
            patch.object(launcher.time, 'sleep', side_effect=tick),
            patch.object(launcher, 'OBS', return_value=obs),
            patch.object(launcher, 'ManagedGames', return_value=games),
            patch.object(launcher, 'ThreadPoolExecutor', return_value=worker),
            patch.object(launcher.subprocess, 'Popen', side_effect=spawn),
            patch.object(launcher, 'wait_for_chat'),
            patch.object(launcher, 'state_exists', return_value=True),
            patch.object(launcher, 'twitch_settings'),
            patch('chat.oauth.OAuthTokens'), patch.object(twitch, 'StreamMetadata'),
            patch('core.winmemory.process_mutex', return_value=nullcontext())]
        with ExitStack() as stack:
            for replacement in replacements:
                stack.enter_context(replacement)
            with self.assertRaises(KeyboardInterrupt):
                launcher.run_session({'SCHEDULE': {'poster_minutes': 3}}, self.root/'parameters.json', None)
        self.assertIn(('start_stream', self.now), events)
        self.assertIn(('game_launch', self.now + 180), events)
        self.assertLess(events.index(('show_game', self.now + 180)), events.index(('game_launch', self.now + 180)))
        self.assertIn(('walking', self.now + 210), events)
        self.assertIn(('game_close', self.now + 7410), events)
        self.assertIn(('stop_stream', self.now + 7590), events)
        self.assertLess(events.index(('show_poster', self.now + 7410)), events.index(('game_close', self.now + 7410)))


class PosterTitleTests(StateTestCase):
    def setUp(self):
        from chat.twitch import StreamMetadata
        self.metadata = StreamMetadata({}, Mock(), 'san_andreas')
        self.metadata.broadcaster_id = 'broadcaster'
        self.metadata.game_id = 'game'
        self.metadata.request = Mock()

    def test_opening_title_matches_poster_each_second(self):
        schedule = {'phase': 'starting', 'next_start_at': 430}
        for now, remaining in ((100, '5m30s'), (101, '5m29s')):
            with patch('chat.twitch.time.time', return_value=now):
                self.assertTrue(self.metadata.update({}, now=now, schedule=schedule))
            title = self.metadata.request.call_args.kwargs['json']['title']
            self.assertEqual(title, poster_message('starting', 430, now))
            self.assertEqual(title, "Walkin' starting soon: " + remaining)

    def test_closing_title_promises_two_hour_break_even_across_midnight(self):
        for next_start in (8200, 100000):
            schedule = {'phase': 'ending', 'next_start_at': next_start}
            with patch('chat.twitch.time.time', return_value=1000):
                self.metadata.update({}, now=1000, schedule=schedule)
            self.assertEqual(self.metadata.request.call_args.kwargs['json']['title'],
                             poster_message('ending', next_start, 1000))
            self.assertEqual(poster_message('ending', next_start, 1000),
                             "Taking a break!  Back in two hours.")

    def test_waiting_title_matches_poster_when_capture_is_missing(self):
        self.metadata.update({}, schedule={'phase': 'starting', 'next_start_at': 100,
                                          'waiting_for_capture': True})
        self.assertEqual(self.metadata.request.call_args.kwargs['json']['title'], poster_message('waiting'))

    def test_twitch_rate_limit_honors_the_reset_window(self):
        from chat.twitch import StreamMetadata, TwitchRateLimit
        self.metadata.params = {'CLIENT_ID': 'test'}
        self.metadata.tokens.ensure_fresh.return_value = {'access_token': 'test'}
        response = SimpleNamespace(status_code=429, headers={'Ratelimit-Reset': '1090'})
        with patch('chat.twitch.requests.request', return_value=response), \
                patch('chat.twitch.time.time', return_value=1000):
            with self.assertRaises(TwitchRateLimit) as error:
                StreamMetadata.request(self.metadata, 'PATCH', 'channels')
        self.assertEqual(error.exception.retry_after, 91)
