"""Managed launch behavior without starting games, OBS, or a live stream."""

from tests.fixtures import StateTestCase
import tempfile
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from grand_theft_walk.games import get_game
from grand_theft_walk.streaming import launch as launcher
from grand_theft_walk.streaming.launch import OBS
from grand_theft_walk.streaming.obs import poster_message


class ReadinessTests(StateTestCase):
    def test_recovery_replaces_obs_socket_after_failed_request(self):
        schedule = Mock(data={'game': 'gta_v', 'next_start_at': 100})
        obs = OBS({})
        stale_client, fresh_client = Mock(), Mock()
        obs.client = stale_client
        obs.show_poster = Mock(side_effect=[AttributeError('wrong OBS reply'), None])
        obs.start_stream = Mock()

        with patch.object(launcher.obsws_python, 'ReqClient', return_value=fresh_client):
            launcher.recover_session(schedule, Mock(), obs, 'OBS reply mismatch', 90)
            self.assertIsNone(obs.client)
            launcher.recover_session(schedule, Mock(), obs, 'Reconnect OBS', 95)

        stale_client.disconnect.assert_called_once()
        fresh_client.get_version.assert_called_once()
        self.assertIs(obs.client, fresh_client)
        obs.start_stream.assert_called_once()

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


    def test_game_preparation_polls_without_blocking_the_countdown(self):
        process = Mock(returncode=None)
        process.poll.return_value = None
        control = Mock()
        control.snapshot.side_effect = [{"ready": False}, {"ready": False}, {"ready": True, "pid": 123}]
        games = launcher.ManagedGames({})
        with patch.object(launcher, 'WalkerControl', return_value=control), \
                patch('grand_theft_walk.core.winmemory.game_pids', return_value=[]), \
                patch('grand_theft_walk.core.manager.session_command', return_value=(['launcher'], Path('.'))), \
                patch.object(launcher.subprocess, 'Popen', return_value=process) as spawn, \
                patch.object(games, 'focus') as focus, patch.object(games, 'walking') as walking:
            self.assertFalse(games.prepare('san_andreas'))
            self.assertFalse(games.prepare('san_andreas'))
            self.assertTrue(games.prepare('san_andreas'))
        spawn.assert_called_once()
        self.assertIn('--wait-to-walk', spawn.call_args.args[0])
        focus.assert_called_once_with(123)
        walking.assert_called_once_with(False)

    def test_gta_iii_can_stage_capture_when_focus_is_denied(self):
        games = launcher.ManagedGames({})
        control = Mock()
        control.snapshot.return_value = {'ready': True, 'pid': 123, 'background_control': True}
        with (
            patch.object(launcher, 'WalkerControl', return_value=control),
            patch.object(games, 'walking'),
            patch.object(games, 'focus', side_effect=RuntimeError('Could not activate game')),
        ):
            self.assertTrue(games.prepare('gta_iii'))
            self.assertIs(games.active, control)
            control.snapshot.return_value['background_control'] = False
            control.game.id = 'gta_iii'
            with self.assertRaisesRegex(RuntimeError, 'Could not activate game'):
                games.prepare('gta_iii')

    def test_chat_exit_prevents_stream_start(self):
        with tempfile.TemporaryDirectory() as folder:
            child = Mock()
            child.poll.return_value = 1
            with self.assertRaisesRegex(RuntimeError, "exited"):
                launcher.wait_for_chat([child], Path(folder) / "ready.json")


class OBSOwnershipTests(StateTestCase):
    def test_prepare_launches_obs_if_the_old_process_exits_during_connection_retry(self):
        obs = OBS({"settle_seconds": 0})
        client = obs.client = Mock()
        client.get_stream_status.return_value.output_active = False
        old = SimpleNamespace(info={"name": "obs64.exe"})
        with (
            patch.object(launcher.psutil, "process_iter", side_effect=[[old], []]),
            patch.object(obs, "connect", side_effect=[ConnectionRefusedError(), None]),
            patch.object(obs, "disconnect"),
            patch.object(launcher.time, "sleep"),
            patch.object(launcher.Path, "is_file", return_value=True),
            patch.object(launcher, "configure_backgrounds"),
            patch.object(launcher.subprocess, "Popen") as popen,
        ):
            obs.prepare("gta_v")
        popen.assert_called_once()

    def test_poweroff_disconnects_and_requests_normal_obs_exit_even_if_stop_fails(self):
        obs = OBS({})
        client = obs.client = Mock()
        obs.started_stream = True
        client.stop_stream.side_effect = RuntimeError('unavailable')
        with patch.object(obs, 'exit_app') as exit_app:
            obs.close(exit_app=True)
        client.disconnect.assert_called_once()
        exit_app.assert_called_once()

    def test_remote_obs_is_not_closed_at_local_poweroff(self):
        with patch.object(launcher.psutil, 'process_iter') as processes:
            OBS({'host': '192.0.2.10'}).exit_app()
        processes.assert_not_called()

    def test_local_obs_gets_window_close_and_time_to_exit(self):
        executable = 'C:/Program Files/obs-studio/bin/64bit/obs64.exe'
        process = Mock(pid=42, info={'name': 'obs64.exe', 'exe': executable})
        unrelated = Mock(pid=43, info={'name': 'obs64.exe', 'exe': 'C:/other/obs64.exe'})
        user32 = Mock()
        def window_pid(window, pid):
            pid._obj.value = 42
        def window_title(window, title, length):
            title.value = 'OBS 32 - Profile: Managed'
        user32.GetWindowThreadProcessId.side_effect = window_pid
        user32.GetWindowTextW.side_effect = window_title
        user32.EnumWindows.side_effect = lambda callback, data: callback(123, data)
        with patch.object(launcher.psutil, 'process_iter', return_value=[process, unrelated]), \
                patch.object(launcher.ctypes, 'WinDLL', return_value=user32), \
                patch.object(launcher.psutil, 'wait_procs', return_value=([process], [])) as wait:
            OBS({}).exit_app()
        user32.PostMessageW.assert_called_once_with(123, 0x0010, 0, 0)
        wait.assert_called_once_with([process], timeout=30)
        process.terminate.assert_not_called()
        process.kill.assert_not_called()

    @patch('grand_theft_walk.streaming.launch.configure_backgrounds')
    def test_reloading_owned_live_broadcast_preserves_on_air_scene_and_text(self, backgrounds):
        client = Mock()
        client.get_stream_status.return_value.output_active = True
        obs = OBS({'scheduled': True, 'recover_owned': True})
        with patch('grand_theft_walk.streaming.launch.psutil.process_iter', return_value=[SimpleNamespace(info={'name': 'obs64.exe'})]), \
                patch('grand_theft_walk.streaming.launch.obsws_python.ReqClient', return_value=client):
            obs.prepare('san_andreas')
        self.assertTrue(obs.started_stream)
        backgrounds.assert_not_called()
        client.set_current_program_scene.assert_not_called()
        client.set_input_settings.assert_not_called()
        client.start_stream.assert_not_called()
        client.stop_stream.assert_not_called()

    @patch('grand_theft_walk.streaming.launch.configure_backgrounds')
    def test_existing_live_stream_is_never_stopped(self, backgrounds):
        client = Mock()
        client.get_stream_status.return_value.output_active = True
        obs = OBS({"profile": "Managed", "scene_collection": "Games",
                   "scenes": {"vice_city": "VC"}, "settle_seconds": 0})
        with patch("grand_theft_walk.streaming.launch.psutil.process_iter", return_value=[SimpleNamespace(info={"name": "obs64.exe"})]), \
                patch("grand_theft_walk.streaming.launch.obsws_python.ReqClient", return_value=client), \
                patch("grand_theft_walk.streaming.launch.subprocess.Popen") as popen:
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

    @patch('grand_theft_walk.streaming.launch.configure_backgrounds')
    def test_scene_selected_before_stream_and_owned_stream_stops(self, backgrounds):
        client = Mock()
        client.get_stream_status.return_value.output_active = False
        obs = OBS({"scenes": {"vice_city": "VC"}, "settle_seconds": 0})
        with patch("grand_theft_walk.streaming.launch.psutil.process_iter", return_value=[SimpleNamespace(info={"name": "obs64.exe"})]), \
                patch("grand_theft_walk.streaming.launch.obsws_python.ReqClient", return_value=client):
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
        from grand_theft_walk.core.config import BroadcastSchedule
        self.Schedule = BroadcastSchedule
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch('grand_theft_walk.core.files.DATABASE', self.root / 'runtime/app.sqlite3'))
        self.stack.enter_context(patch('grand_theft_walk.core.config.ROOT', self.root))
        self.path = self.root / 'runtime/schedule-prod.json'
        self.now = self.at('2026-11-25T09:00:00')

    def at(self, value):
        from datetime import datetime
        return datetime.fromisoformat(value).replace(tzinfo=self.Schedule.ZONE).timestamp()

    def schedule(self, now=None):
        now = self.now if now is None else now
        with patch('grand_theft_walk.core.config.time.time', return_value=now):
            return self.Schedule({}, now=now, path=self.path)

    def test_seven_full_blocks_then_overnight_rotation(self):
        schedule = self.schedule()
        plan = schedule.upcoming(self.now)
        self.assertEqual([item['start'] for item in plan], [self.at(value) for value in (
            '2026-11-25T09:03:00', '2026-11-25T11:06:00', '2026-11-25T13:09:00',
            '2026-11-25T15:12:00', '2026-11-25T17:15:00', '2026-11-25T19:18:00',
            '2026-11-25T21:21:00', '2026-11-26T09:03:00')])
        games = [item['game'] for item in plan[:7]]
        self.assertCountEqual(games[:3], schedule.games)
        self.assertEqual(games, games[:3] * 2 + games[:1])
        self.assertTrue(schedule.starting(self.now))
        for i, slot in enumerate(plan[:7]):
            self.assertEqual(schedule.data['phase'], 'starting')
            self.assertEqual(schedule.data['game'], slot['game'])
            self.assertEqual(schedule.data['next_start_at'], slot['start'])
            self.assertTrue(schedule.start(slot['start']))
            self.assertEqual(schedule.data['deadline'], slot['start'] + 7200)
            self.assertEqual(schedule.upcoming(slot['start'])[0], plan[i + 1])
            schedule.advance(schedule.data['deadline'])
        self.assertEqual(schedule.data['phase'], 'ending')
        end = self.at('2026-11-25T23:24:00')
        self.assertEqual(schedule.data['deadline'], end)
        schedule.finish(end)
        restored = self.schedule(end + 180)
        self.assertEqual(restored.data['phase'], 'overnight')
        self.assertEqual(restored.data['game'], plan[-1]['game'])
        self.assertEqual(restored.upcoming(end + 180)[0], plan[-1])

    def test_shuffled_lineup_survives_midnight_and_uses_config_changes_next_day(self):
        start = self.at('2026-11-25T23:59:00')
        schedule = self.schedule(start)
        schedule.start(start)
        saved = schedule.data['lineup']
        now = self.at('2026-11-26T00:30:00')
        params = {'ROTATION': {'games': ['gta_v']}}
        restored = self.Schedule(params, now=now, path=self.path, resume_live=True)
        self.assertEqual(restored.data['lineup'], saved)
        self.assertEqual(restored.data['game'], schedule.data['game'])
        self.assertEqual(restored.data['next_game'], schedule.data['next_game'])
        for _ in range(7):
            restored.advance(restored.data['deadline'])
            if restored.data['phase'] == 'starting':
                restored.start(restored.data['next_start_at'])
        self.assertEqual(restored.data['next_game'], 'gta_v')
        restored.finish(restored.data['deadline'])
        self.assertEqual(restored.data['lineup']['date'], '2026-11-26')
        self.assertEqual(restored.data['lineup']['games'], ['gta_v'])
        self.assertEqual(restored.data['blocks_completed'], 0)

    def test_unplayed_games_get_the_first_slots_of_the_next_lineup(self):
        with patch.object(self.Schedule, 'BLOCKS_PER_DAY', 2):
            schedule = self.schedule()
            plan = schedule.upcoming(self.now, count=4)
            self.assertCountEqual([slot['game'] for slot in plan[:3]], schedule.games)
            schedule.start(self.now)
            schedule.advance(schedule.data['deadline'])
            schedule.start(schedule.data['next_start_at'])
            schedule.advance(schedule.data['deadline'])
            schedule.finish(schedule.data['deadline'])
            restored = self.schedule(schedule.data['deadline'])
            self.assertEqual(restored.data['game'], plan[2]['game'])
            self.assertEqual(restored.data['lineup']['priority'], [plan[2]['game']])

    def test_saved_vice_city_slot_previews_gta_v_after_gta_iii(self):
        from grand_theft_walk.core.files import write_state

        now = self.at('2026-12-10T19:00:00')
        order = ['san_andreas', 'vice_city', 'gta_iii', 'gta_v']
        write_state(self.path, dict(game='vice_city', phase='live', deadline=now + 3600,
                                   broadcast_started_at=now - 3600, blocks_completed=5, slot_id='vice-city',
                                   lineup={'date': '2026-12-10', 'games': order, 'priority': []},
                                   next_game='gta_iii', later_game='vice_city'))
        params = {'ROTATION': {'games': order}}
        restored = self.Schedule(params, now=now, path=self.path, resume_live=True)

        self.assertEqual(restored.data['game'], 'vice_city')
        self.assertEqual(restored.data['next_game'], 'gta_iii')
        self.assertEqual(restored.data['later_game'], 'gta_v')
        self.assertEqual([slot['game'] for slot in restored.upcoming(now, count=2)], ['gta_iii', 'gta_v'])
        restored.advance(restored.data['deadline'])
        self.assertEqual(restored.data['game'], 'gta_iii')
        restored.start(restored.data['next_start_at'])
        restored.advance(restored.data['deadline'])
        restored.finish(restored.data['deadline'])
        self.assertEqual(restored.data['game'], 'gta_v')

    def test_preview_preserves_full_cycles_across_multiple_broadcast_days(self):
        games = ['san_andreas', 'vice_city', 'gta_iii', 'gta_v']
        schedule = self.Schedule({'ROTATION': {'games': games}}, now=self.now, path=self.path)
        preview = [slot['game'] for slot in schedule.upcoming(self.now, count=32)]

        for start in range(0, len(preview), len(games)):
            self.assertCountEqual(preview[start:start + len(games)], games)
        for first, second in zip(preview, preview[1:]):
            self.assertNotEqual(first, second)

    def test_interrupted_broadcast_rolls_over_when_restarted_at_the_next_opening(self):
        schedule = self.schedule()
        schedule.start(self.now)
        schedule.advance(schedule.data['deadline'])
        schedule.start(schedule.data['next_start_at'])
        schedule.interrupt(schedule.data['started_at'] + 60)
        self.assertEqual(schedule.data['blocks_completed'], 1)
        restored = self.schedule(self.at('2026-11-26T09:00:00'))
        self.assertEqual(restored.data['lineup']['date'], '2026-11-26')
        self.assertEqual(restored.data['blocks_completed'], 0)
        self.assertEqual(restored.data['lineup']['priority'], schedule.data['lineup']['games'][1:])

    def test_2359_broadcast_runs_full_session_across_midnight(self):
        now = self.at('2026-11-25T23:59:00')
        schedule = self.schedule(now)
        schedule.data['blocks_completed'] = 6
        self.assertTrue(schedule.starting(now))
        self.assertTrue(schedule.start(now + schedule.poster_seconds))
        self.assertEqual(schedule.data['deadline'], now + schedule.poster_seconds + 7200)
        self.assertTrue(schedule.data['final_stream'])
        schedule.advance(schedule.data['deadline'])
        self.assertTrue(schedule.data['final_stream'])
        self.assertEqual(schedule.data['next_start_at'], self.at('2026-11-26T09:03:00'))

    def test_chat_announces_next_game_once_at_each_slot_midpoint(self):
        from grand_theft_walk.chat.bot import ChatBot, schedule_countdown
        schedule = self.Schedule({'SCHEDULE': {'poster_minutes': 22}}, now=self.now, path=self.path)
        plan = schedule.upcoming(self.now)
        _, next_slot, later_slot = plan[:3]
        next_title = get_game(next_slot['game']).title
        later_title = get_game(later_slot['game']).title
        tomorrow_title = get_game(plan[-1]['game']).title
        schedule.start(self.now)
        control = Mock(snapshot=Mock(return_value={}))
        bot = ChatBot(control=control, schedule_record=self.path)
        midpoint = self.now + 3600
        with patch('grand_theft_walk.chat.bot.time.time', return_value=midpoint - 1):
            self.assertEqual(bot.poll_announcements(), [])
        with patch('grand_theft_walk.chat.bot.time.time', return_value=midpoint):
            expected = f'{next_title} in 1h22m • Later: {later_title}'
            self.assertEqual(schedule_countdown(bot._schedule()), expected)
            self.assertEqual(bot.poll_announcements(), [expected])
            self.assertEqual(bot.poll_announcements(), [])
            restarted = ChatBot(control=control, schedule_record=self.path)
            self.assertEqual(restarted.poll_announcements(), [])

        schedule.advance(schedule.data['deadline'])
        schedule.data['blocks_completed'] = schedule.BLOCKS_PER_DAY - 1
        start = schedule.data['next_start_at']
        schedule.start(start)
        with patch('grand_theft_walk.chat.bot.time.time', return_value=start + 3600):
            self.assertEqual(bot.poll_announcements(), [f'Stream ending in 1h22m.  Back tomorrow with {tomorrow_title}'])

    def test_chat_final_slot_says_later_today_after_midnight(self):
        from grand_theft_walk.chat.bot import ChatBot
        start = self.at('2026-11-25T23:59:00')
        schedule = self.schedule(start)
        schedule.data['blocks_completed'] = schedule.BLOCKS_PER_DAY - 1
        schedule.start(start)
        next_title = get_game(schedule.upcoming(start)[0]['game']).title
        bot = ChatBot(control=Mock(snapshot=Mock(return_value={})), schedule_record=self.path)
        with patch('grand_theft_walk.chat.bot.time.time', return_value=start + 3600):
            self.assertEqual(bot.poll_announcements(), [f'Stream ending in 1h3m.  Back later today with {next_title}'])

    def test_chat_midpoint_preserves_elapsed_gameplay_after_retry(self):
        from grand_theft_walk.chat.bot import ChatBot
        schedule = self.schedule()
        plan = schedule.upcoming(self.now)
        next_title = get_game(plan[1]['game']).title
        later_title = get_game(plan[2]['game']).title
        schedule.start(self.now)
        schedule.retry(self.now + 1800, 'Reconnect')
        resumed_at = self.now + 1860
        schedule.start(resumed_at)
        bot = ChatBot(control=Mock(snapshot=Mock(return_value={})), schedule_record=self.path)
        with patch('grand_theft_walk.chat.bot.time.time', return_value=resumed_at + 1799):
            self.assertEqual(bot.poll_announcements(), [])
        with patch('grand_theft_walk.chat.bot.time.time', return_value=resumed_at + 1800):
            self.assertEqual(bot.poll_announcements(), [f'{next_title} in 1h3m • Later: {later_title}'])

    def test_midnight_and_early_morning_starts_are_deferred_even_when_requested(self):
        for timestamp in ('2026-11-26T00:00:00', '2026-11-26T01:00:00', '2026-11-26T08:59:59'):
            with self.subTest(timestamp=timestamp):
                now = self.at(timestamp)
                schedule = self.schedule(now)
                schedule.request_start(now)
                self.assertFalse(schedule.starting(now))
                self.assertFalse(schedule.start(now))
                obs = Mock()
                launcher.recover_session(schedule, Mock(), obs, 'Offline retry', now)
                obs.start_stream.assert_not_called()
                self.assertEqual(schedule.data['phase'], 'overnight')
                self.assertEqual(schedule.data['next_start_at'], self.at('2026-11-26T09:03:00'))

    def test_configurable_cutoff_and_recovery_of_existing_final_stream(self):
        now = self.at('2026-11-25T21:59:00')
        schedule = self.Schedule({'SCHEDULE': {'cutoff_time': '22:00', 'poster_minutes': 5}}, now=now, path=self.path)
        schedule.data['blocks_completed'] = 6
        self.assertTrue(schedule.starting(now))
        schedule.start(now + 300)
        self.assertTrue(schedule.data['final_stream'])
        schedule.retry(now + 1800, 'Reconnect')
        self.assertTrue(schedule.start(now + 1810))
        self.assertEqual(schedule.data['session_seconds'], 5700)
        self.assertTrue(schedule.data['final_stream'])
        self.assertFalse(schedule.starting(self.at('2026-11-25T22:00:00')))

    def test_existing_stream_recovery_after_midnight_is_not_deferred(self):
        now = self.at('2026-11-25T23:59:00')
        schedule = self.schedule(now)
        schedule.data['blocks_completed'] = 6
        schedule.starting(now)
        schedule.start(now + 180)
        schedule.retry(now + 1800, 'Reconnect')
        restored = self.Schedule({}, now=now + 1801, path=self.path, resume_live=True)
        self.assertEqual(restored.data['next_start_at'], now + 1800)
        self.assertTrue(restored.start(now + 1810))
        self.assertTrue(restored.data['final_stream'])

    def test_daily_times_reject_invalid_values(self):
        for cutoff in ('24:00', '09:00', '00:00+01:00', None):
            with self.subTest(cutoff=cutoff), self.assertRaises(ValueError):
                self.Schedule.daily_times({'SCHEDULE': {'cutoff_time': cutoff}})

    def test_start_command_skips_break_and_stale_retry_but_keeps_opening_countdown(self):
        schedule = self.schedule()
        schedule.data.update(deadline=self.now + 7200, resume_seconds=123, retry_at=self.now + 60)
        schedule.request_start(self.now, 'vice_city')
        self.assertEqual(schedule.data['game'], 'vice_city')
        self.assertEqual(schedule.data['next_start_at'], self.now + schedule.poster_seconds)
        self.assertNotIn('resume_seconds', schedule.data)
        schedule.starting(self.now)
        self.assertEqual(schedule.data['next_start_at'], self.now + schedule.poster_seconds)
        schedule.start(self.now + schedule.poster_seconds)
        self.assertEqual(schedule.data['session_seconds'], 7200)

    def test_start_command_adds_a_newly_configured_game_to_a_saved_lineup(self):
        schedule = self.schedule()
        schedule.start(self.now)
        now = schedule.data['deadline']
        schedule.advance(now)
        schedule.interrupt(now)
        previous_order = schedule.data['lineup']['games'][:]
        schedule.games = [*schedule.games, 'gta_iv']

        schedule.request_start(now, 'gta_iv')

        self.assertEqual(schedule.data['game'], 'gta_iv')
        self.assertEqual(schedule.data['lineup']['games'], [previous_order[0], 'gta_iv', *previous_order[1:]])
        self.assertTrue(schedule.starting(now))
        self.assertEqual(schedule.data['next_start_at'], now + schedule.poster_seconds)

    def test_start_command_cannot_repeat_a_game_in_the_unfinished_cycle(self):
        schedule = self.schedule()
        first_game = schedule.data['game']
        schedule.start(self.now)
        now = schedule.data['deadline']
        schedule.advance(now)
        next_game = schedule.data['game']
        schedule.interrupt(now)
        schedule.request_start(now, first_game)

        self.assertEqual(schedule.data['game'], next_game)

    def test_start_command_leaves_active_broadcast_untouched(self):
        schedule = self.schedule()
        schedule.start(self.now)
        original = dict(schedule.data)
        schedule.request_start(self.now + 60, 'vice_city', skip_countdown=True)
        self.assertEqual(schedule.data, original)

    def test_skip_countdown_advances_an_opening_in_progress(self):
        schedule = self.schedule()
        schedule.starting(self.now)
        now = self.now + 60
        original = dict(schedule.data)
        other_game = next(game for game in schedule.games if game != schedule.data['game'])
        schedule.request_start(now, other_game, skip_countdown=True)
        self.assertEqual(schedule.data, original)
        schedule.request_start(now, skip_countdown=True)
        self.assertEqual(schedule.data['next_start_at'], now)
        self.assertEqual(schedule.data['deadline'], now)
        self.assertEqual(schedule.data['slot_id'], original['slot_id'])

    def test_overnight_skip_waits_until_opening_time(self):
        now = self.at('2026-11-26T01:00:00')
        opening = self.at('2026-11-26T09:00:00')
        schedule = self.schedule(now)
        schedule.request_start(now, skip_countdown=True)
        self.assertEqual(schedule.data['next_start_at'], opening)
        self.assertFalse(schedule.starting(now))
        self.assertEqual(schedule.upcoming(now)[0]['start'], opening)
        self.assertTrue(schedule.starting(opening))
        self.assertTrue(schedule.start(opening))
        self.assertEqual(schedule.opening_seconds, schedule.poster_seconds)

    def test_force_start_skips_overnight_wait_and_opening_countdown(self):
        now = self.at('2026-11-26T01:00:00')
        opening = self.at('2026-11-26T09:00:00')
        schedule = self.schedule(now)
        schedule.request_start(now, force_start=True)
        self.assertTrue(schedule.can_start_now(now))
        self.assertEqual(schedule.data['next_start_at'], now)
        self.assertEqual(schedule.opening_seconds, 0)
        schedule.preparing(now)
        self.assertTrue(schedule.starting(now))
        self.assertTrue(schedule.start(now))
        self.assertNotIn('force_start', schedule.data)
        self.assertFalse(schedule.can_start_now(now))
        self.assertEqual(schedule.allowed_start(now), opening)

    def test_saved_overnight_wait_is_preserved(self):
        from grand_theft_walk.core.files import write_state
        now = self.at('2026-11-26T00:30:00')
        write_state(self.path, dict(game='vice_city', phase='overnight',
                                   deadline=now + 1800, next_start_at=self.at('2026-11-26T09:00:00'),
                                   slot_id='previous'))
        schedule = self.schedule(now)
        self.assertEqual(schedule.data['phase'], 'overnight')
        self.assertEqual(schedule.data['next_start_at'], self.at('2026-11-26T09:03:00'))
        self.assertIn(schedule.data['game'], schedule.games)

    def test_resuming_final_stream_preserves_gameplay_and_morning_deferral(self):
        from grand_theft_walk.core.files import read_state, write_state
        now = self.at('2026-11-25T21:00:00')
        schedule = self.schedule(now)
        schedule.data['blocks_completed'] = 6
        schedule.start(now)
        data = read_state(self.path)
        data['next_start_at'] = self.at('2026-11-26T09:00:00')
        write_state(self.path, data)
        restored = self.Schedule({}, now=now + 3600, path=self.path, resume_live=True)
        self.assertEqual(restored.data['started_at'], now)
        self.assertEqual(restored.data['deadline'], now + 7200)
        self.assertEqual(restored.data['next_start_at'], self.at('2026-11-26T09:03:00'))
        self.assertTrue(restored.data['final_stream'])


    def test_uninterrupted_live_stream_retains_its_original_end_time(self):
        schedule = self.schedule()
        schedule.start(self.now)
        with patch('grand_theft_walk.core.config.time.time', return_value=self.now + 900):
            restored = self.Schedule({}, now=self.now + 900, path=self.path, resume_live=True)
        self.assertEqual(restored.data['phase'], 'live')
        self.assertEqual(restored.data['started_at'], self.now)
        self.assertEqual(restored.data['deadline'], self.now + 7200)

    def test_recovery_preserves_remaining_time_without_repeating_countdown(self):
        schedule = self.schedule()
        title = get_game(schedule.data['game']).title
        schedule.start(self.now)
        schedule.retry(self.now + 1800, 'Controller disconnected')
        self.assertEqual(schedule.data['resume_seconds'], 5400)
        self.assertEqual(schedule.data['retry_at'], self.now + 1805)
        self.assertEqual(poster_message('starting', schedule.data['next_start_at'], self.now + 1801,
                                        game=schedule.data['game']),
                         f"{title} walkin' soon...")
        schedule.start(self.now + 1810)
        self.assertEqual(schedule.data['session_seconds'], 5400)
        self.assertEqual(schedule.data['deadline'], self.now + 7210)

    def test_shared_duration_controls_opening_and_closing(self):
        schedule = self.Schedule({'SCHEDULE': {'poster_minutes': 4}}, now=self.now, path=self.path)
        schedule.data['blocks_completed'] = 6
        schedule.starting(self.now)
        title = get_game(schedule.data['game']).title
        self.assertEqual(poster_message('starting', schedule.data['next_start_at'], self.now,
                                        game=schedule.data['game']),
                         f"{title} walkin' soon: 4m")
        schedule.start(self.now + 240)
        schedule.advance(self.now + 7440)
        self.assertEqual(schedule.data['deadline'], self.now + 7680)
        schedule.finish(self.now + 7680)
        self.assertEqual(schedule.data['next_start_at'], self.at('2026-11-26T09:04:00'))

    def test_countdowns_precede_walking_and_only_final_countdown_stops_stream(self):
        self.check_countdown_and_closing()

    def test_manual_launch_skips_countdown_and_keeps_closing_duration(self):
        self.check_countdown_and_closing(skip_countdown=True)

    def test_launcher_runs_full_session_through_midnight(self):
        self.now = self.at('2026-11-25T23:00:00')
        self.check_countdown_and_closing()

    def test_failed_stream_stop_cannot_prevent_poweroff(self):
        self.now = self.at('2026-11-25T23:00:00')
        self.check_countdown_and_closing(stop_fails=True)

    def test_failed_game_cleanup_cannot_prevent_poweroff(self):
        self.now = self.at('2026-11-25T23:00:00')
        self.check_countdown_and_closing(cleanup_fails=True)

    def check_countdown_and_closing(self, stop_fails=False, cleanup_fails=False, skip_countdown=False):
        from copy import deepcopy
        from logging import NullHandler
        from grand_theft_walk.chat import twitch
        from grand_theft_walk.streaming import social
        records, events, clock = {}, [], [self.now]
        games_in_order = [slot['game'] for slot in self.schedule().upcoming(self.now)]
        opening = self.now + (0 if skip_countdown else 180)
        first_walk = self.now + (35 if skip_countdown else 180)
        block_length = self.Schedule.LIVE_SECONDS + 180
        walks = [first_walk + i * block_length for i in range(7)]
        closing = first_walk + 6 * block_length + self.Schedule.LIVE_SECONDS
        end = closing + 180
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
        staged_at = {}
        obs.capture_ready.side_effect = lambda game: (
            (skip_countdown and staged_at[game] == first_walk) or clock[0] >= staged_at[game] + 20)
        games.active.snapshot.return_value = {'ready': True}
        def note(name):
            return lambda *args, **kwargs: events.append((name, clock[0]))
        for method in ('start_stream', 'stop_stream', 'show_poster', 'stage_game', 'show_game'):
            getattr(obs, method).side_effect = note(method)
        def stage(game):
            staged_at[game] = clock[0]
            events.append(('stage_game', clock[0]))
        obs.stage_game.side_effect = stage
        if stop_fails:
            def failed_stop():
                events.append(('stop_stream', clock[0]))
                raise RuntimeError('OBS did not stop')
            obs.stop_stream.side_effect = failed_stop
        games.walking.side_effect = lambda enabled: events.append(('walking', clock[0])) if enabled else None
        def close_game():
            events.append(('game_close', clock[0]))
            prepare_times.clear()
            if cleanup_fails and clock[0] >= closing:
                raise RuntimeError('Game did not close')
        games.close.side_effect = close_game
        def close_obs(*, exit_app=False):
            events.append(('exit_obs' if exit_app else 'disconnect_obs', clock[0]))
            try:
                obs.stop_stream()
            except RuntimeError:
                pass
        obs.close.side_effect = close_obs
        prepare_times = {}
        def prepare(game):
            if game not in prepare_times:
                prepare_times[game] = clock[0]
                events.append(('game_launch', clock[0]))
            return clock[0] >= prepare_times[game] + 30
        games.prepare.side_effect = prepare
        service.poll.return_value = None
        def spawn(args, **kwargs):
            service.args = args
            return service
        def tick(_):
            if clock[0] > end:
                raise KeyboardInterrupt
            clock[0] += 1 if any(0 < start - clock[0] <= 5 for start in walks) else 5
        worker.submit.return_value.done.return_value = False
        social_log = NullHandler()
        replacements = [
            patch('grand_theft_walk.core.files.StateStore', return_value=store),
            patch.object(launcher, 'ROOT', self.root),
            patch.object(social, 'ROOT', self.root),
            patch.object(social, 'RotatingFileHandler', return_value=social_log),
            patch.object(launcher.time, 'time', side_effect=lambda: clock[0]),
            patch.object(launcher.time, 'monotonic', side_effect=lambda: clock[0]),
            patch.object(launcher.time, 'sleep', side_effect=tick),
            patch.object(launcher, 'OBS', return_value=obs),
            patch.object(launcher, 'ManagedGames', return_value=games),
            patch.object(launcher, 'ThreadPoolExecutor', return_value=worker),
            patch.object(launcher.subprocess, 'Popen', side_effect=spawn),
            patch.object(launcher.subprocess, 'run', side_effect=note('poweroff')),
            patch.object(launcher, 'wait_for_chat'),
            patch.object(launcher, 'state_exists', return_value=True),
            patch.object(launcher, 'twitch_settings'),
            patch('grand_theft_walk.chat.oauth.OAuthTokens'), patch.object(twitch, 'StreamMetadata'),
            patch('grand_theft_walk.core.winmemory.process_mutex', return_value=nullcontext())]
        with ExitStack() as stack:
            stack.callback(social.logger.removeHandler, social_log)
            for replacement in replacements:
                stack.enter_context(replacement)
            with self.assertRaisesRegex(RuntimeError, 'Game did not close') if cleanup_fails else nullcontext():
                launcher.run_session({}, self.root/'parameters.json', None, skip_countdown=skip_countdown)
            launcher.subprocess.run.assert_called_once_with(['shutdown.exe', '/s', '/f', '/t', '90'], check=True)
            obs.close.assert_called_once_with(exit_app=True)
            self.assertEqual(service.terminate.call_count, 2)
            self.assertEqual(service.wait.call_count, 2)
            worker.shutdown.assert_called_once_with(wait=False, cancel_futures=False)
        self.assertEqual([at for name, at in events if name == 'start_stream'], [self.now])
        self.assertEqual([at for name, at in events if name == 'stop_stream'], [end])
        self.assertLess(events.index(('poweroff', end)), events.index(('stop_stream', end)))
        posters = obs.show_poster.call_args_list
        self.assertEqual([at for name, at in events if name == 'walking'], walks)
        fades = [walk - 3 for walk in walks]
        if skip_countdown:
            fades[0] = walks[0]
        self.assertEqual([at for name, at in events if name == 'show_game'], fades)
        stages = [at for name, at in events if name == 'stage_game']
        self.assertEqual(len(stages), 7)
        self.assertTrue(all(stage <= fade for stage, fade in zip(stages, fades)))
        self.assertEqual([call.args for call in posters[:-1]],
                         [(game, 'starting', start) for game, start in zip(games_in_order, [opening, *walks[1:]])])
        self.assertEqual(posters[-1].args, (games_in_order[-2], 'ending'))
        self.assertEqual(posters[-1].kwargs, dict(deadline=end, final_stream=True, next_game=games_in_order[-1]))
        self.assertLess(events.index(('show_poster', closing)), events.index(('game_close', closing)))
        self.assertIn((games_in_order[1], 2), [call.args for call in obs.fade_poster_music.call_args_list])
        self.assertIn((games_in_order[1], 0), [call.args for call in obs.fade_poster_music.call_args_list])


class PosterTitleTests(StateTestCase):
    def test_compact_duration_boundaries(self):
        from grand_theft_walk.core.formatting import duration_text
        for seconds, expected in ((-1, '0s'), (0, '0s'), (0.1, '1s'), (19, '19s'),
                                  (60, '1m'), (65, '1m5s'), (3600, '1h'), (3665, '1h1m5s')):
            with self.subTest(seconds=seconds):
                self.assertEqual(duration_text(seconds), expected)

    def test_obs_closing_lines_and_stale_countdown_clearing(self):
        obs = OBS({})
        obs.client = Mock()
        with patch('grand_theft_walk.streaming.launch.time.time', return_value=1000):
            obs.update_poster_text('vice_city', 'ending', deadline=1019, next_game='gta_iii')
            updates = obs.client.set_input_settings.call_args_list
            self.assertEqual(updates[0].args, ('GTW Status - vice_city', {'text': 'Back in a while with GTA III!'}, True))
            self.assertEqual(updates[1].args, ('GTW Countdown - vice_city', {'text': 'Stream ends in 19s'}, True))
            obs.update_poster_text('vice_city', 'starting', 1065)
            self.assertEqual(obs.client.set_input_settings.call_args_list[-2].args[1],
                             {'text': "Vice City walkin' soon: 1m5s"})
            self.assertEqual(obs.client.set_input_settings.call_args.args[1], {'text': ''})

    def test_recovered_broadcast_updates_layout_only_when_poster_is_needed(self):
        obs = OBS({'scenes': {'vice_city': 'VC'}})
        obs.client = Mock()
        obs.client.get_current_preview_scene.return_value.current_preview_scene_name = 'VC'
        obs.poster_layout_pending = True
        obs.show_game('vice_city')
        with patch('grand_theft_walk.streaming.launch.configure_backgrounds') as backgrounds:
            obs.update_poster_text('vice_city', 'waiting')
            obs.update_poster_text('vice_city', 'waiting')
        backgrounds.assert_called_once_with(obs.client, obs.settings)

    def test_poster_music_fades_and_resets_for_the_next_bumper(self):
        obs = OBS({'scenes': {'vice_city': 'VC'}})
        obs.client = Mock()
        obs.client.get_current_preview_scene.return_value.current_preview_scene_name = 'VC'
        for remaining in (3, 2, 1, 0):
            obs.fade_poster_music('vice_city', remaining)
        obs.show_game('vice_city')
        updates = obs.client.set_source_filter_settings.call_args_list
        self.assertEqual(len(updates), 3)
        gains = [call.args[2]['db'] for call in updates]
        self.assertGreater(0, gains[0])
        self.assertGreater(gains[0], gains[1])
        self.assertGreater(gains[1], gains[2])
        self.assertEqual(gains[2], -60)
        obs.client.set_input_settings.assert_not_called()
        obs.show_poster('vice_city', 'starting', 430)
        obs.client.set_source_filter_settings.assert_called_with(
            'GTW Music - vice_city', 'GTW Countdown Fade', {'db': 0.0}, True)

    def test_gameplay_crossfade_uses_preview_and_restores_studio_mode_afterward(self):
        obs = OBS({'scenes': {'vice_city': 'VC'}})
        obs.client = Mock()
        obs.client.get_studio_mode_enabled.return_value.studio_mode_enabled = False
        obs.client.get_current_preview_scene.return_value.current_preview_scene_name = 'VC'
        obs.client.get_current_scene_transition_cursor.side_effect = [
            SimpleNamespace(transition_cursor=.5), SimpleNamespace(transition_cursor=1.0)]

        obs.stage_game('vice_city')
        obs.show_game('vice_city')
        obs.finish_game_transition()
        obs.finish_game_transition()

        self.assertEqual(obs.client.method_calls, [
            call.get_studio_mode_enabled(), call.set_studio_mode_enabled(True),
            call.set_current_preview_scene('VC'), call.get_current_preview_scene(),
            call.trigger_studio_mode_transition(), call.get_current_scene_transition_cursor(),
            call.get_current_scene_transition_cursor(), call.set_studio_mode_enabled(False),
        ])

    def test_changed_preview_cannot_go_live_during_the_gameplay_crossfade(self):
        obs = OBS({'scenes': {'vice_city': 'VC'}})
        obs.client = Mock()
        obs.client.get_current_preview_scene.return_value.current_preview_scene_name = 'Unrelated scene'
        with self.assertRaisesRegex(RuntimeError, 'Preview changed'):
            obs.show_game('vice_city')
        obs.client.trigger_studio_mode_transition.assert_not_called()

    def test_desktop_audio_stays_muted_until_the_crossfade_finishes(self):
        with tempfile.TemporaryDirectory() as folder:
            record = Path(folder) / 'obs-game-audio'
            obs = OBS({}, audio_mute_record=record)
            obs.client = Mock()
            obs.client.get_special_inputs.return_value = SimpleNamespace(
                desktop1='Desktop Audio', desktop2='Already muted desktop')
            obs.client.get_input_mute.side_effect = lambda name: SimpleNamespace(
                input_muted=name == 'Already muted desktop')

            obs.show_poster('vice_city', 'starting', 430)
            obs.client.set_input_mute.assert_called_once_with('Desktop Audio', True)
            calls = obs.client.method_calls
            self.assertLess(calls.index(call.set_input_mute('Desktop Audio', True)),
                            calls.index(call.set_current_program_scene('GTW Poster - vice_city')))

            resumed = OBS({}, audio_mute_record=record)
            resumed.client = Mock()
            resumed.client.get_current_scene_transition_cursor.side_effect = [
                SimpleNamespace(transition_cursor=.5), SimpleNamespace(transition_cursor=1.0)]
            resumed.finish_game_transition()
            resumed.client.set_input_mute.assert_not_called()
            resumed.finish_game_transition()
            resumed.client.set_input_mute.assert_called_once_with('Desktop Audio', False)
            self.assertEqual(OBS({}, audio_mute_record=record).muted_game_inputs, [])

    def setUp(self):
        from grand_theft_walk.chat.twitch import StreamMetadata
        self.metadata = StreamMetadata({}, Mock(), 'san_andreas')
        self.metadata.broadcaster_id = 'broadcaster'
        self.metadata.game_id = 'game'
        self.metadata.request = Mock()

    def test_opening_title_matches_poster_each_second(self):
        from grand_theft_walk.chat.twitch import CATEGORIES
        self.metadata.request.return_value.json.return_value = {
            'data': [{'id': 'gta3', 'name': CATEGORIES['gta_iii']}]}
        schedule = {'phase': 'starting', 'game': 'gta_iii', 'next_start_at': 430}
        for now, remaining in ((100, '5m30s'), (101, '5m29s')):
            with patch('grand_theft_walk.chat.twitch.time.time', return_value=now):
                self.assertTrue(self.metadata.update({}, now=now, schedule=schedule))
            title = self.metadata.request.call_args.kwargs['json']['title']
            self.assertEqual(self.metadata.request.call_args.kwargs['json']['game_id'], 'gta3')
            self.assertEqual(title, poster_message('starting', 430, now, game='gta_iii'))
            self.assertEqual(title, "GTA III walkin' soon: " + remaining)

    def test_closing_title_matches_poster_countdown_and_next_game(self):
        for final, prefix in ((False, 'Back in a while'), (True, 'Back tomorrow')):
            for game, title in (('vice_city', 'Vice City'), ('san_andreas', 'San Andreas'), ('gta_iii', 'GTA III')):
                schedule = dict(phase='ending', next_start_at=8200, deadline=1180, next_game=game, final_stream=final)
                with patch('grand_theft_walk.chat.twitch.time.time', return_value=1000):
                    self.metadata.update({}, now=1000, schedule=schedule)
                expected = f'{prefix} with {title}! Stream ends in 3m'
                self.assertEqual(self.metadata.request.call_args.kwargs['json']['title'], expected)
                self.assertEqual(poster_message('ending', now=1000, deadline=1180, next_game=game, final_stream=final), expected)
        self.assertTrue(poster_message('ending', now=1200, deadline=1180, next_game='vice_city').endswith('0s'))

    def test_chat_warning_and_closing_countdown_use_next_game(self):
        from grand_theft_walk.chat.bot import ChatBot
        bot = ChatBot(control=Mock())
        schedule = dict(phase='live', deadline=1601, next_start_at=1781, slot_id='first', next_game='vice_city',
                        final_stream=False)
        with patch.object(bot, '_schedule', return_value=schedule), patch('grand_theft_walk.chat.bot.time.time', return_value=1000):
            self.assertEqual(bot._schedule_warning(), [])
            schedule['deadline'] = 1600
            self.assertEqual(bot._schedule_warning(), ['Switching to Vice City in 10 minutes!'])
            self.assertEqual(bot._schedule_warning(), [])
            schedule.update(final_stream=True, slot_id='last')
            self.assertEqual(bot._schedule_warning(), ['The closing countdown starts in 10 minutes!  Back tomorrow with Vice City!'])
            self.assertEqual(bot._schedule_warning(), [])
            schedule.update(phase='ending', deadline=1180)
            self.assertEqual(bot._schedule_warning(), ['Back tomorrow with Vice City! Stream ends in 3m'])
            self.assertEqual(bot._schedule_warning(), [])

    def test_waiting_title_matches_poster_when_capture_is_missing(self):
        self.metadata.update({}, schedule={'phase': 'starting', 'next_start_at': 100,
                                          'waiting_for_capture': True})
        title = self.metadata.request.call_args.kwargs['json']['title']
        self.assertEqual(title, poster_message('waiting', game='san_andreas'))
        self.assertEqual(title, "San Andreas walkin' soon...")

    def test_twitch_rate_limit_honors_the_reset_window(self):
        from grand_theft_walk.chat.twitch import StreamMetadata, TwitchRateLimit
        self.metadata.params = {'CLIENT_ID': 'test'}
        self.metadata.tokens.ensure_fresh.return_value = {'access_token': 'test'}
        response = SimpleNamespace(status_code=429, headers={'Ratelimit-Reset': '1090'})
        with patch('grand_theft_walk.chat.twitch.requests.request', return_value=response), \
                patch('grand_theft_walk.chat.twitch.time.time', return_value=1000):
            with self.assertRaises(TwitchRateLimit) as error:
                StreamMetadata.request(self.metadata, 'PATCH', 'channels')
        self.assertEqual(error.exception.retry_after, 91)
