"""Exercise HTTP chat commands through to the walker's file protocol."""

from tests.fixtures import StateTestCase
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from grand_theft_walk.chat.dev import create_app
from grand_theft_walk.core.files import write_state, read_state
from grand_theft_walk.games import Capabilities
from grand_theft_walk.games.gta_v.game import CAPABILITIES as GTA_V_CAPABILITIES


class ChatFixture(StateTestCase):
    game = "san_andreas"

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)
        self.settings = {
            "walking": False,
            "first_person": False,
            "protection": True,
            "autosave": True,
            "quit": False,
        }
        self.write("control", self.settings)
        self.state = {
            "game": self.game,
            "protocol": 1,
            "controller": "running",
            "updated": time.time(),
            "ready": True,
            "startup_ready": True,
            "session": "session-a",
            "walking": "stopped",
            "settings": self.settings,
            "position": {"x": 1, "y": 2, "z": 3},
            "interior": 0,
            "capabilities": {name: True for name in Capabilities().report()},
        }
        self.write("state", self.state)
        self.app = create_app(self.root, start_runtime=False, game=self.game)
        self.client = self.app.test_client()
        self.voting = self.app.extensions["gtw_bot"].command_voting
        self.timer = Mock()
        self.voting.timer_factory = self.timer

    def tearDown(self):
        self.app.extensions["gtw_bot"].close()
        self.folder.cleanup()

    def write(self, name, value):
        write_state(self.root / name, value)

    def control(self):
        return read_state(self.root / "control")

    def command(self, text):
        response = self.client.get("/cmd/" + text)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["ok"])


class ChatProtocolContract:
    """Game identity, capability discovery, and session isolation for each adapter."""

    def test_removed_mode_commands_do_not_change_controls_or_appear_in_help(self):
        before = self.control()
        for command in ('mode free', 'mode explore', 'free', 'explore'):
            self.command(command)
            self.assertEqual(self.control(), before)
        self.assertEqual(self.client.get('/chat').json['messages'], [])
        self.command('more')
        message = self.client.get('/chat').json['messages'][-1]
        for command in ('!mode', '!free', '!explore'):
            self.assertNotIn(command, message)

    def test_legacy_mode_is_ignored_and_removed_on_next_command(self):
        self.write('control', dict(self.settings, mode='explore'))
        self.command('walk')
        self.assertTrue(self.control()['walking'])
        self.assertNotIn('mode', self.control())

    def test_navigation_panel_keeps_status_without_a_mode(self):
        self.state['navigation'] = {'terrain': {'status': 'avoiding known wedged terrain'}}
        self.write('state', self.state)
        data = self.client.get('/navigation').json
        self.assertNotIn('mode', data)
        self.assertEqual(data['navigation']['terrain']['status'], 'avoiding known wedged terrain')
        with self.client.get('/') as response:
            page = response.get_data(as_text=True)
        self.assertIn('Walking progress', page)
        self.assertNotIn('data.mode', page)

    def test_mission_reports_status_without_changing_controls(self):
        self.state['missions'] = {'active': {'name': 'Ocean Beach', 'position': [1, 102, 3]}}
        self.write('state', self.state)
        before = self.control()
        self.command('mission')
        message = self.client.get('/chat').json['messages'][-1]
        self.assertEqual(message, 'Mission: Travel to Ocean Beach • 328 ft away')
        self.assertEqual(self.control(), before)
        self.command('info')
        self.assertIn(message, self.client.get('/chat').json['messages'][-1])
        self.state['camera_heading'] = 0.
        self.write('state', self.state)
        self.command('mission')
        self.assertIn('\u2191 328 ft away', self.client.get('/chat').json['messages'][-1])
        self.assertFalse(self.voting.vote.active)

    def test_mission_without_active_destination(self):
        self.command('mission')
        self.assertEqual(self.client.get('/chat').json['messages'][-1], 'Mission: None active.')

    def test_all_radio_actions_apply_immediately_without_a_vote(self):
        for action in ('on', 'off', 'next', 'prev', 'random'):
            with self.subTest(action=action):
                self.command('radio ' + action)
                request = self.control()['radio']
                self.assertEqual(request['action'], action)
                self.assertEqual(request['session'], 'session-a')
                self.assertFalse(self.voting.vote.active)
        self.timer.assert_not_called()

    def test_radio_does_not_interrupt_an_active_respawn_vote(self):
        self.command('respawn')
        vote = self.voting.vote
        timers = self.timer.call_count
        for action in ('on', 'off', 'next', 'prev', 'random'):
            self.command('radio ' + action)
            self.assertEqual(self.control()['radio']['action'], action)
            self.assertIs(self.voting.vote, vote)
            self.assertTrue(vote.active)
        self.assertEqual(self.timer.call_count, timers)

    def test_radio_rejects_invalid_arguments_and_unavailable_bridge(self):
        for suffix in ('', 'shuffle', 'on off', 'next 2'):
            self.command('radio ' + suffix)
        self.timer.assert_not_called()
        self.assertEqual(self.control(), self.settings)
        self.command('more')
        self.assertIn('!radio', self.client.get('/chat').json['messages'][-1])
        self.state['capabilities']['radio'] = False
        self.write('state', self.state)
        self.command('radio on')
        self.assertIn('not available', self.client.get('/chat').json['messages'][-1])
        self.timer.assert_not_called()

    def test_radio_requests_use_the_current_game_session(self):
        self.command('radio random')
        request = self.control()['radio']
        self.state['session'] = 'replacement'
        self.write('state', self.state)
        self.command('radio next')
        self.assertEqual(self.control()['radio']['session'], 'replacement')
        self.assertNotEqual(self.control()['radio']['id'], request['id'])
        self.timer.assert_not_called()

    def test_directions_are_silent_and_preserve_autowalk(self):
        for walking in (False, True):
            settings = dict(self.control(), walking=walking)
            self.write('control', settings)
            for alias, direction in (('l', 'left'), ('r', 'right'), ('f', 'forward'), ('b', 'back')):
                self.command(f'{alias} 20')
                updated = self.control()
                self.assertEqual(updated['steering']['direction'], direction)
                self.assertEqual(updated['steering']['amount'], 20)
                self.assertEqual(updated['walking'], walking)
        self.assertEqual(self.client.get('/chat').json['messages'], [])


    def test_other_game_state_cannot_receive_commands_or_votes(self):
        self.state["game"] = "vice_city" if self.game == "san_andreas" else "san_andreas"
        self.write("state", self.state)
        for command in ("walk", "camera first", "vote 1"):
            self.command(command)
        self.assertEqual(self.control(), self.settings)
        self.assertFalse(self.voting.vote.active)
        self.assertFalse((self.root / "mission_votes").exists())


class ChatIntegrationTests(ChatProtocolContract, ChatFixture):
    """Shared HTTP behavior; run once against the default game."""


    def test_direction_aliases_preserve_autowalk_and_send_amount(self):
        for walking in (False, True):
            for alias, direction in (
                ("l", "left"),
                ("r", "right"),
                ("f", "forward"),
                ("b", "back"),
            ):
                with self.subTest(walking=walking, direction=direction):
                    settings = self.control()
                    settings["walking"] = walking
                    self.write("control", settings)
                    self.command(f"{alias} 20")
                    self.assertEqual(self.control()["walking"], walking)
                    self.assertEqual(self.control()["steering"]["direction"], direction)
                    self.assertEqual(self.control()["steering"]["amount"], 20)
        self.command("f")
        self.assertEqual(self.control()["steering"]["amount"], 1)
        self.assertEqual(self.client.get("/chat").json["messages"], [])


    def test_view_commands_preserve_walking_and_steering(self):
        for walking in (False, True):
            settings = dict(
                self.settings,
                walking=walking,
                steering={"id": "queued-turn", "direction": "left"},
            )
            self.write("control", settings)
            for command, direction, amount in (
                ("up", "up", 1),
                ("u 20", "up", 20),
                ("down 10", "down", 10),
                ("d", "down", 1),
                ("center", "center", 1),
            ):
                self.command(command)
                updated = self.control()
                self.assertEqual(updated["steering"], settings["steering"])
                self.assertEqual(updated["view"]["direction"], direction)
                self.assertEqual(updated["view"]["amount"], amount)
                self.assertEqual(updated["walking"], walking)
        self.assertEqual(self.client.get("/chat").json["messages"], [])
        expected = self.control()
        with self.assertLogs("grand_theft_walk.chat.bot", level="WARNING"):
            for command in ("up 0", "down 21", "center 5", "up nope"):
                self.command(command)
                self.assertEqual(self.control(), expected)


    def test_respawn_vote_waits_sixty_seconds_then_queues_once(self):
        before = self.control()
        self.command("respawn")
        self.assertEqual(self.control(), before)
        self.assertEqual(self.timer.call_args.args[0], 60)
        self.assertIn("60 seconds", self.client.get("/chat").json["messages"][-1])
        halfway = self.timer.call_args_list[-2]
        self.assertEqual(halfway.args[0], 30)
        with patch("grand_theft_walk.core.missions.time.monotonic", return_value=self.voting.closes_at-30):
            halfway.args[1]()
        reminder = self.client.get("/chat").json["messages"][-1]
        self.assertIn("Vote halfway!", reminder)
        self.assertIn("30 seconds remaining", reminder)
        self.assertEqual(self.control(), before)
        other = self.app.test_client()
        other.get("/cmd/no")
        other.get("/cmd/yes")
        self.command("respawn")
        self.assertIn("Vote already in progress", self.client.get("/chat").json["messages"][-1])
        callback = self.timer.call_args.args[1]
        callback()
        request = self.control()["respawn"]
        self.assertEqual(request["session"], self.state["session"])
        self.assertLess(abs(time.time() - request["issued"]), 2)
        callback()
        self.assertEqual(self.control()["respawn"], request)
        self.assertTrue(any("Vote passed! (2-0)" in message for message in self.client.get("/chat").json["messages"]))

    def test_automatic_respawn_starts_with_yes_and_requires_a_current_proposal(self):
        before = self.control()
        for proposal, vote_no, clear in (('first', True, False), ('second', False, True), ('third', False, False)):
            with self.subTest(proposal=proposal):
                self.write('state', dict(self.state, respawn_vote={'id': proposal, 'reason': 'Stuck!'}))
                chat = self.client.get('/chat').json
                self.assertIn('Stuck! Vote started!', chat['messages'][-1])
                self.assertIn('(Yes: 1 | No: 0)', chat['messages'][-1])
                self.assertEqual(self.control(), before)
                if vote_no:
                    self.command('no')
                if clear:
                    self.write('state', self.state)
                self.timer.call_args.args[1]()
                messages = self.client.get(f"/chat?after={chat['cursor']}").json['messages']
                self.assertFalse(any('Vote started!' in message for message in messages))
                if vote_no or clear:
                    self.assertEqual(self.control(), before)
                else:
                    self.assertEqual(self.control()['respawn']['proposal'], proposal)
                self.assertTrue(any(
                    ('Vote failed! (1-1)' if vote_no else 'Vote passed! (1-0)') in message
                    for message in messages
                ))

    def test_automatic_swimming_respawn_starts_with_yes(self):
        self.write('state', dict(self.state, in_water=True))
        bot = self.app.extensions['gtw_bot']
        messages = []
        for now in range(0, 121, 5):
            messages.extend(bot.poll_events(include_announcements=False, now=now))
        self.assertEqual(len(messages), 1)
        self.assertIn('Two minutes swimming', messages[0])
        self.assertIn('(Yes: 1 | No: 0)', messages[0])
        self.assertNotIn('respawn', self.control())
        self.timer.call_args.args[1]()
        self.assertEqual(self.control()['respawn']['session'], self.state['session'])


    def test_offline_stale_and_loading_do_not_write(self):
        unavailable_states = [
            {"controller": "stopped"},
            {"updated": time.time() - 30},
            {"ready": False},
            {"startup_ready": False},
        ]
        for changes in unavailable_states:
            with self.subTest(changes=changes):
                self.write("state", dict(self.state, **changes))
                self.command("walk")
                self.assertEqual(self.control(), self.settings)
        self.assertEqual(
            self.client.get("/chat").json["messages"],
            ["Game loading; please wait."] * len(unavailable_states),
        )

    def test_info_reports_next_game_and_handoff_countdown(self):
        now = time.time()
        schedule = dict(phase='live', deadline=now + 720, next_start_at=now + 900,
                        next_game='vice_city', later_game='gta_iii')
        bot = self.app.extensions['gtw_bot']
        with patch.object(bot, '_schedule', return_value=schedule), patch('grand_theft_walk.chat.bot.time.time', return_value=now):
            self.command('info')
            info = self.client.get('/chat').json['messages'][-1]
            self.assertIn('Vice City in 15m • Later: GTA III', info)
            schedule.update(phase='starting', game='vice_city', next_start_at=now + 82)
            self.command('info')
            self.assertEqual(self.client.get('/chat').json['messages'][-1], 'Walking starts in 1m22s · Vice City')
            schedule['waiting_for_capture'] = True
            self.command('info')
            self.assertEqual(self.client.get('/chat').json['messages'][-1], 'Loading Vice City')


    def test_invalid_movement_is_silent_and_help_remains_available(self):
        with self.assertLogs("grand_theft_walk.chat.bot", level="WARNING"):
            for command in (
                "l 0",
                "r 21",
                "f nope",
                "b -1",
                "f 1.5",
                "f 2 3",
                "w nope",
                "s nope",
            ):
                self.command(command)
                self.assertEqual(self.control(), self.settings)
        self.assertEqual(self.client.get("/chat").json["messages"], [])
        self.command("help f")
        self.assertIn("!forward [1-20]", self.client.get("/chat").json["messages"][0])


    def test_partial_backend_rejects_jump_and_camera_before_writing_or_starting_votes(self):
        self.state["capabilities"].update(jump=False, first_person=False)
        self.write("state", self.state)
        for command in ("jump", "j", "camera", "camera first", "help jump", "help j", "help camera"):
            self.command(command)
            self.assertEqual(self.control(), self.settings)
        messages = self.client.get("/chat").json["messages"]
        self.assertEqual(len(messages), 7)
        self.assertTrue(all("not available" in message for message in messages))
        self.assertFalse(self.voting.vote.active)
        self.timer.assert_not_called()


class ViceCityChatIntegrationTests(ChatProtocolContract, ChatFixture):
    """Backend-sensitive interaction contract with simulated Vice City controller reports."""

    game = "vice_city"


class GTAIIIChatIntegrationTests(ChatProtocolContract, ChatFixture):
    """Backend-sensitive interaction contract with simulated GTA III controller reports."""

    game = "gta_iii"


class GTAVChatIntegrationTests(ChatFixture):
    game = "gta_v"
    swimming_capabilities = GTA_V_CAPABILITIES

    def test_swimming_vote_waits_for_two_minutes_without_a_command_and_cancels_on_land(self):
        self.state.update(capabilities=self.swimming_capabilities.report(), in_water=True)
        self.write("state", self.state)
        bot = self.app.extensions["gtw_bot"]
        for now in range(0, 150, 5):
            self.assertEqual(bot.poll_events(include_announcements=False, now=now), [])
            if now == 30:
                with patch("grand_theft_walk.chat.bot.time.monotonic", return_value=now):
                    self.command("info")
        messages = bot.poll_events(include_announcements=False, now=150)
        self.assertEqual(len(messages), 1)
        self.assertIn("Two minutes swimming", messages[0])
        self.assertIn("(Yes: 1 | No: 0)", messages[0])
        self.assertEqual(self.timer.call_args.args[0], 60)

        self.write("state", dict(self.state, in_water=False, standing=True))
        self.timer.call_args.args[1]()
        self.assertNotIn("respawn", self.control())
        self.assertIn("Automatic respawn cancelled: player is back on land.", self.client.get("/chat").json["messages"])


class GTAIVChatIntegrationTests(GTAVChatIntegrationTests):
    from grand_theft_walk.games.gta_iv.game import CAPABILITIES as swimming_capabilities

    game = "gta_iv"

    def test_swimming_vote_survives_movement_after_it_starts(self):
        self.state.update(capabilities=self.swimming_capabilities.report(), in_water=True)
        bot = self.app.extensions['gtw_bot']
        for now in range(0, 121, 5):
            self.state['position'] = dict(x=float(now), y=0., z=0.)
            self.write('state', self.state)
            messages = bot.poll_events(include_announcements=False, now=now)
        self.assertIn('Two minutes swimming', messages[0])
        self.state['position']['x'] += 20.
        self.write('state', self.state)
        self.timer.call_args.args[1]()
        self.assertEqual(self.control()['respawn']['session'], self.state['session'])
        self.assertNotIn('proposal', self.control()['respawn'])


if __name__ == "__main__":
    unittest.main()
