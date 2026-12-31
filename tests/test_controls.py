"""Tests for focus-aware keyboard and mouse input."""

from tests.fixtures import StateTestCase
import math
import struct
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from grand_theft_walk.core.controller import Controller, Walking
from grand_theft_walk.core.controls import (
    HOSPITAL_RESTARTS, RESTART_OVERRIDES, HighJump, Keys, NativeInput, Respawn, ViewControl, can_control,
    random_hospital,
)
from grand_theft_walk.core.files import write_state
from grand_theft_walk.core.runtime import control_request
from grand_theft_walk.games.gta_iii import game as iii
from grand_theft_walk.games.san_andreas import game as sa
from grand_theft_walk.games.vice_city import game as vc
from tests.fixtures import MemoryFixture


class InputTests(StateTestCase):

    def setUp(self):
        self.backend = patch("grand_theft_walk.core.controls.keyboard")
        self.keyboard = self.backend.start()
        self.addCleanup(self.backend.stop)
        self.focused = Mock(return_value=True)
        self.keys = Keys({"forward": "w", "back": "s", "walk": "f2"}, self.focused)


    def test_losing_focus_releases_owned_keys_without_pressing_new_ones(self):
        self.keys.set({"walk", "forward"})
        self.keyboard.reset_mock()
        self.focused.return_value = False
        self.keys.set({"walk", "back"})
        self.keyboard.press.assert_not_called()
        self.assertEqual(self.keyboard.release.call_count, 2)
        self.assertFalse(self.keys.held)
        with patch("grand_theft_walk.core.controls._user32.SendInput") as mouse:
            self.keys.turn(5)
        mouse.assert_not_called()
        self.assertFalse(self.keys.tap("enter"))
        self.keyboard.press.assert_not_called()


    def test_release_attempts_all_owned_keys_if_one_fails(self):
        self.keys.set({"walk", "forward"})
        self.keyboard.release.side_effect = [RuntimeError("failed"), None]
        with self.assertRaises(RuntimeError):
            self.keys.release()
        self.assertEqual(self.keyboard.release.call_count, 2)


class ViewControlTests(StateTestCase):
    def setUp(self):
        keys_patch = patch("grand_theft_walk.core.controls.Keys")
        self.keys = keys_patch.start().return_value
        self.addCleanup(keys_patch.stop)
        self.view = ViewControl()
        self.state = {
            "ready": True,
            "foreground": True,
            "paused": False,
            "controls_disabled": False,
            "in_vehicle": False,
            "health": 100,
            "player_state": 0,
            "camera_pitch": 0.0,
        }

    def test_numbered_looks_are_finite_and_do_not_move_the_walker(self):
        for direction, sign in (("up", -1), ("down", 1)):
            self.view.cancel()
            self.keys.reset_mock()
            request = control_request(direction, 10)
            for step in range(600):
                self.view.tick(request, self.state, step / 120)
            pixels = [call.args[0] for call in self.keys.look.call_args_list]
            self.assertEqual(sum(pixels), sign * 100)
            self.assertTrue(all(abs(pixel) <= 2 for pixel in pixels))
            self.assertEqual(self.view.pending, 0)
            self.keys.turn.assert_not_called()
            self.keys.set.assert_not_called()

    def test_center_uses_live_pitch_and_replaces_pending_looks(self):
        for pitch in (-0.7, 0.7):
            self.view.tick(control_request("up", 20), self.state, 0)
            self.state["camera_pitch"] = pitch
            self.keys.look.side_effect = lambda pixels: self.state.update(
                camera_pitch=self.state["camera_pitch"] - pixels * 0.005
            )
            request = control_request("center")
            for step in range(960):
                self.view.tick(request, self.state, step / 120)
            self.assertLessEqual(abs(self.state["camera_pitch"]), 0.02)
            self.assertFalse(self.view.centering)
            self.assertEqual(self.view.pending, 0)

    def test_walking_centers_periodically_and_defers_to_manual_look(self):
        self.view.look_multiplier = sa.LOOK_MULTIPLIER
        self.state['camera_pitch'] = -1.48
        self.keys.look.side_effect = lambda pixels: self.state.update(
            camera_pitch=self.state['camera_pitch'] + pixels * .005
        )
        self.view.tick(None, self.state, 0, walking=True)
        self.assertTrue(self.view.centering)
        for step in range(1, 960):
            self.view.tick(None, self.state, step / 120, walking=True)
        self.assertLessEqual(abs(self.state['camera_pitch']), .02)
        self.state['camera_pitch'] = .7
        self.view.tick(None, self.state, 29, walking=True)
        self.assertFalse(self.view.centering)
        self.view.tick(None, self.state, 30, walking=True)
        self.assertTrue(self.view.centering)
        look = control_request('up')
        self.view.tick(look, self.state, 31, walking=True)
        self.assertFalse(self.view.centering)
        for step in range(621, 1220):
            self.view.tick(look, self.state, step / 20, walking=True)
        self.assertFalse(self.view.centering)
        self.view.tick(look, self.state, 61, walking=True)
        self.assertTrue(self.view.centering)
        self.view.tick(look, self.state, 62)
        self.assertFalse(self.view.centering)
        self.assertIsNone(self.view.next_center_at)


class HighJumpTests(StateTestCase):
    def setUp(self):
        self.keys_patch = patch("grand_theft_walk.core.controls.Keys")
        self.key_factory = self.keys_patch.start()
        self.keys = self.key_factory.return_value
        self.addCleanup(self.keys_patch.stop)
        self.bind = Mock()
        self.game = Mock()
        self.jump = HighJump(self.game, Mock(), binder=self.bind)
        self.state = {
            "ready": True,
            "foreground": True,
            "paused": False,
            "controls_disabled": False,
            "in_vehicle": False,
            "health": 100,
            "player_state": 0,
            "standing": True,
            "in_air": False,
            "ped": 0x20000,
            "identity": "01020304",
            "vertical_speed": 0.0,
        }
        self.request = {"id": "jump-1", "issued": time.time()}


    def test_manual_jump_is_boosted_once_after_takeoff(self):
        self.jump.tick(self.request, self.state, 10)
        self.assertEqual(self.jump.result, 'accepted')
        self.keys.set.assert_called_once_with({"jump"})
        self.game.boost_jump.assert_not_called()
        self.jump.tick(self.request, self.state, 10.15)
        self.keys.release.assert_called()
        self.state.update(standing=False, in_air=True, vertical_speed=0.12)
        self.jump.tick(self.request, self.state, 10.2)
        self.jump.tick(self.request, self.state, 10.3)
        self.game.boost_jump.assert_called_once_with(self.state)
        self.assertEqual(self.jump.result, 'airborne')
        self.assertIsNone(self.jump.player)

    def test_recovery_only_boosts_the_high_jump(self):
        for normal in (True, False):
            self.state.update(standing=True, in_air=False, vertical_speed=0.)
            request = dict(self.request, id=str(normal), recovery=True, normal=normal)
            self.jump.tick(request, self.state, 10)
            self.assertEqual(self.jump.result, 'accepted')
            self.state.update(standing=False, in_air=True, vertical_speed=.12)
            self.jump.tick(request, self.state, 10.1)
            self.assertEqual(self.jump.result, 'airborne')
            self.assertEqual(self.game.boost_jump.call_count, 0 if normal else 1)


    def test_expired_request_and_failed_takeoff_never_boost(self):
        expired = dict(self.request, id="old", issued=time.time() - 30)
        self.jump.tick(expired, self.state, 10)
        self.keys.set.assert_not_called()
        self.jump.tick(self.request, self.state, 10)
        with self.assertLogs("grand_theft_walk.core.controls", level="WARNING"):
            self.jump.tick(self.request, self.state, 12)
        self.assertEqual(self.jump.result, 'failed')
        self.assertIsNone(self.jump.player)
        self.game.boost_jump.assert_not_called()


class BackgroundTests(StateTestCase):
    def test_background_permission_does_not_bypass_pause_death_or_cutscenes(self):
        state = dict(ready=True, foreground=False, background_control=True,
                     paused=False, controls_disabled=False, in_vehicle=False,
                     health=100, player_state=0)
        self.assertTrue(can_control(state))
        for key, value in (("paused", True), ("controls_disabled", True),
                           ("in_vehicle", True), ("cutscene", True),
                           ("health", 0), ("player_state", 1), ("background_control", False)):
            with self.subTest(key=key):
                self.assertFalse(can_control(dict(state, **{key: value})))


    def bridge(self):
        memory = MemoryFixture()
        memory.profile = SimpleNamespace(id="gta_iii")
        memory.module = lambda name: {"base": 0x10000000, "size": 0x10000, "path": Path("pinned.asi")}
        memory.alive = lambda: True
        memory.write(0x10002000, struct.pack("<3I", 1, 1, 3))
        with patch("grand_theft_walk.core.controls.read_json", return_value={"sha256": "pinned", "state_rva": 0x2000}), patch("grand_theft_walk.core.controls.sha256", return_value="pinned"):
            return NativeInput(memory), memory

    def test_channels_share_private_input_without_keyboard_or_mouse_events(self):
        bridge, memory = self.bridge()
        walk = bridge.keys({"forward": "w", "back": "s"})
        jump = bridge.keys({"jump": "space"})
        with patch("grand_theft_walk.core.controls.keyboard.press") as press, patch("grand_theft_walk.core.controls._user32.SendInput") as mouse:
            walk.set({"forward"})
            jump.set({"jump"})
            walk.turn(-10)
            walk.look(15)
            bridge.publish()
            self.assertEqual(memory.unpack(bridge.address + 20, "3I"), (5, 0xFFFFFFF6, 15))
            jump.release()
            bridge.publish()
            self.assertEqual(memory.u32(bridge.address + 20), 1)
            self.assertTrue(memory.background_control)
            bridge.close()
            self.assertFalse(memory.background_control)
            self.assertEqual(memory.read(bridge.address + 12, 20), bytes(20))
            press.assert_not_called()
            mouse.assert_not_called()


    def test_uninstalled_native_hook_never_falls_back_to_desktop_input(self):
        bridge, memory = self.bridge()
        memory.write(bridge.address + 4, struct.pack("<I", 2))
        with patch("grand_theft_walk.core.controls.read_json", return_value={"sha256": "pinned", "state_rva": 0x2000}), patch("grand_theft_walk.core.controls.sha256", return_value="pinned"):
            with self.assertRaisesRegex(RuntimeError, "refusing desktop input"):
                NativeInput(memory)


class HospitalTests(StateTestCase):
    def test_random_selection_uses_all_map_hospitals_without_live_registrations(self):
        for game, count in (("gta_iii", 3), ("vice_city", 4), ("san_andreas", 8)):
            position_at, heading_at, flag_at = RESTART_OVERRIDES[game]
            hospitals = HOSPITAL_RESTARTS[game]
            self.assertEqual(len(set(hospitals)), count)
            for hospital in hospitals:
                with self.subTest(game=game, hospital=hospital):
                    memory = MemoryFixture()
                    memory.write(flag_at, b"\0")
                    with patch("grand_theft_walk.core.controls.random.choice", return_value=hospital) as choose:
                        random_hospital(memory, game)
                    choose.assert_called_once_with(hospitals)
                    self.assertEqual(memory.read(position_at, 12), struct.pack("<3f", *hospital[:3]))
                    self.assertEqual(memory.read(heading_at, 4), struct.pack("<f", hospital[3]))
                    self.assertEqual(memory.byte(flag_at), 1)

    def test_random_hospital_replaces_an_existing_restart_override(self):
        for game, (position_at, heading_at, flag_at) in RESTART_OVERRIDES.items():
            with self.subTest(game=game):
                memory = MemoryFixture()
                memory.write(position_at, struct.pack("<3f", 10, 20, 30))
                memory.write(heading_at, struct.pack("<f", 90))
                memory.write(flag_at, b"\x01")
                hospital = HOSPITAL_RESTARTS[game][0]
                with patch("grand_theft_walk.core.controls.random.choice", return_value=hospital):
                    random_hospital(memory, game)
                self.assertEqual(memory.read(position_at, 12), struct.pack("<3f", *hospital[:3]))
                self.assertEqual(memory.read(heading_at, 4), struct.pack("<f", hospital[3]))
                self.assertEqual(memory.byte(flag_at), 1)


class RespawnTests(StateTestCase):
    def setUp(self):
        self.game, self.protection = Mock(), Mock()
        self.protection.restore.return_value = []
        self.game.kill_player.return_value = True
        self.respawn = Respawn(self.game, self.protection, 'session')
        self.request = dict(control_request(), session='session')
        self.state = dict(ready=True, health=100, player_state=0,
                          foreground=True, paused=False, cutscene=False)

    def test_restores_protection_then_kills_once_and_waits_for_native_respawn(self):
        calls = Mock()
        calls.attach_mock(self.protection, 'protection')
        calls.attach_mock(self.game, 'game')
        self.assertTrue(self.respawn.tick(self.request, self.state, 10))
        self.assertEqual([str(call).split('(')[0] for call in calls.mock_calls],
                         ['call.protection.restore', 'call.game.kill_player'])
        self.assertTrue(self.respawn.tick(self.request, dict(self.state, health=0), 11))
        self.assertTrue(self.respawn.tick(self.request, {'ready': False}, 12))
        self.assertFalse(self.respawn.tick(self.request, self.state, 15))
        self.assertFalse(self.respawn.tick(self.request, self.state, 16))
        self.game.kill_player.assert_called_once()


    def test_rejects_expired_other_session_and_already_dead_requests(self):
        with patch('grand_theft_walk.core.controls.random_hospital'):
            for request in (dict(self.request, session='old'), dict(self.request, issued=time.time()-11)):
                self.assertFalse(self.respawn.tick(request, self.state, 10))
            self.assertFalse(self.respawn.tick(self.request, dict(self.state, health=0), 10))
            self.assertFalse(self.respawn.tick(self.request, self.state, 12))
        self.game.kill_player.assert_not_called()

    def test_normal_death_selects_once_and_selects_again_for_the_next_death(self):
        for game in HOSPITAL_RESTARTS:
            with self.subTest(game=game), patch('grand_theft_walk.core.controls.random_hospital') as choose:
                self.setUp()
                self.game.mem.profile.id = game
                dead = dict(self.state, health=0)
                self.respawn.tick(None, self.state, 9)
                self.respawn.tick(None, dict(self.state, player_state=2), 9.5)
                choose.assert_not_called()
                self.respawn.tick(None, dead, 10)
                self.respawn.tick(None, {'ready': False}, 11)
                self.respawn.tick(None, dead, 12)
                choose.assert_called_once_with(self.game.mem, game)
                self.respawn.tick(None, self.state, 15)
                self.respawn.tick(None, dict(self.state, player_state=1), 20)
                self.respawn.tick(None, dead, 21)
                self.assertEqual(choose.call_count, 2)
                self.game.kill_player.assert_not_called()

    def test_requested_respawn_does_not_select_again_when_death_is_observed(self):
        with patch('grand_theft_walk.core.controls.random_hospital') as choose:
            self.respawn.tick(self.request, self.state, 10)
            self.respawn.tick(self.request, dict(self.state, health=0), 11)
            choose.assert_not_called()  # kill_player already chose the hospital.


class ControllerRespawnTests(StateTestCase):
    def test_stationary_ungrounded_player_respawns_despite_jump_wait(self):
        controller = Controller.__new__(Controller)
        controller.session = 'session'
        controller.respawn = Mock()
        controller.settings = dict(walking=True)
        controller.last_loop_respawn = float('-inf')
        controller.movement = SimpleNamespace(pilot=SimpleNamespace(loop_respawn=False),
            jump_action=object(), manual_turn=0, manual_direction=None)
        state = dict(ready=True, foreground=True, health=100, player_state=0,
                     paused=False, cutscene=False, controls_disabled=False, in_vehicle=False,
                     standing=False, in_air=False, in_water=False, interior=0,
                     identity='cj', position=dict(x=10, y=20, z=30), vertical_speed=-.00025)
        for now in range(60):
            self.assertIsNone(controller.automatic_respawn(state, now))
        self.assertEqual(controller.automatic_respawn(state, 60)['reason'], 'Stuck!')
        controller.last_loop_respawn = 60
        self.assertIsNone(controller.automatic_respawn(state, 61))

    def test_no_progress_requires_continuous_autonomous_gameplay(self):
        controller = Controller.__new__(Controller)
        controller.session = 'session'
        controller.respawn = Mock()
        controller.settings = dict(walking=True)
        controller.last_loop_respawn = float('-inf')
        controller.movement = SimpleNamespace(pilot=None, jump_action=None,
                                              manual_turn=0, manual_direction=None)
        state = dict(ready=True, foreground=True, health=100, player_state=0,
                     paused=False, cutscene=False, controls_disabled=False, in_vehicle=False,
                     standing=False, in_air=False, in_water=False, interior=0,
                     identity='cj', position=dict(x=0, y=0, z=0), vertical_speed=0)
        for field, value in (('paused', True), ('in_water', True), ('interior', 1),
                             ('identity', 'other'), ('position', dict(x=8, y=0, z=0))):
            controller.no_progress = None
            for now in range(60):
                self.assertIsNone(controller.automatic_respawn(state, now))
            self.assertIsNone(controller.automatic_respawn(dict(state, **{field: value}), 60), field)
            self.assertIsNone(controller.automatic_respawn(state, 61), field)
        controller.movement.manual_turn = 1
        self.assertIsNone(controller.automatic_respawn(state, 62))
        self.assertIsNone(controller.no_progress)
        controller.movement.manual_turn = 0
        self.assertIsNone(controller.automatic_respawn(state, 63))
        self.assertIsNone(controller.automatic_respawn(state, 300))  # Observation gap.

    def test_suspends_healing_autosave_and_input_until_player_respawns(self):
        self.check_respawn(automatic=False)

    def test_confirmed_loop_waits_for_vote_approval(self):
        self.check_respawn(automatic=True)

    def test_stuck_recovery_waits_for_vote_approval(self):
        self.check_respawn(automatic=True, stalled=True)

    def test_automatic_respawn_excludes_manual_control_unsafe_states_and_cooldown(self):
        controller = Controller.__new__(Controller)
        controller.session = 'session'
        controller.respawn = Mock()
        controller.respawn_vote = None
        controller.settings = dict(walking=True)
        controller.last_loop_respawn = float('-inf')
        controller.movement = SimpleNamespace(pilot=SimpleNamespace(loop_respawn=True),
            jump_action=None, manual_turn=0, manual_direction=None)
        state = dict(ready=True, foreground=True, health=100, player_state=0,
                     paused=False, cutscene=False, controls_disabled=False, in_vehicle=False,
                     standing=True, in_air=False, interior=0)
        self.assertEqual(controller.automatic_respawn(state, 100)['reason'], 'Going in circles!')
        for field, value in (('paused', True), ('cutscene', True), ('in_vehicle', True),
                             ('in_air', True), ('standing', False), ('interior', 1)):
            self.assertIsNone(controller.automatic_respawn(dict(state, **{field: value}), 100), field)
        for field, value in (('manual_turn', 1), ('manual_direction', 'forward'), ('jump_action', object())):
            setattr(controller.movement, field, value)
            self.assertIsNone(controller.automatic_respawn(state, 100), field)
            setattr(controller.movement, field, 0 if field == 'manual_turn' else None)
        controller.settings.update(walking=False)
        self.assertIsNone(controller.automatic_respawn(state, 100))
        controller.settings['walking'] = True
        controller.last_loop_respawn = 0
        self.assertIsNone(controller.automatic_respawn(state, 59))
        self.assertIsNotNone(controller.automatic_respawn(state, 60))

    def stationary_controller(self):
        controller = Controller.__new__(Controller)
        controller.session = 'session'
        controller.respawn = Mock()
        controller.settings = dict(walking=True)
        controller.last_loop_respawn = float('-inf')
        controller.movement = SimpleNamespace(pilot=SimpleNamespace(loop_respawn=False),
            jump_action=None, manual_turn=0, manual_direction=None)
        state = dict(ready=True, foreground=True, health=100, player_state=0,
                     paused=False, cutscene=False, controls_disabled=False, in_vehicle=False,
                     standing=True, in_air=False, in_water=False, interior=0, ped_state=1,
                     identity='player', position=dict(x=0., y=0., z=0.), vertical_speed=0.)
        return controller, state

    def test_standing_player_starts_vote_at_one_minute_despite_small_recovery_moves(self):
        controller, state = self.stationary_controller()
        for now in range(60):
            recovering = 0 < now % 20 < 3
            controller.movement.jump_action = object() if recovering else None
            state['position']['x'] = 5. if recovering else 0.
            state['heading'] = now * .1
            self.assertIsNone(controller.automatic_respawn(state, now))
        self.assertIsNotNone(controller.automatic_respawn(state, 60))

    def test_swimming_recovery_keeps_timer_across_water_entry(self):
        controller, state = self.stationary_controller()
        controller.movement.terrain = SimpleNamespace(can_swim=True)
        for now in range(60):
            if now == 20:
                state.update(in_water=True, standing=False, ped_state=24, vertical_speed=.05)
            state['position']['x'] = 2. if now % 20 < 3 else 0.
            state['heading'] = now * .1
            self.assertIsNone(controller.automatic_respawn(state, now))
        self.assertEqual(controller.automatic_respawn(state, 60)['reason'], 'Stuck!')

    def test_swimming_away_resets_inactivity_timer(self):
        controller, state = self.stationary_controller()
        controller.movement.terrain = SimpleNamespace(can_swim=True)
        state.update(in_water=True, standing=False, ped_state=24)
        for now in range(240):
            state['position']['x'] = now * .1
            self.assertIsNone(controller.automatic_respawn(state, now))

    def test_resetting_local_recovery_cycle_does_not_delay_no_progress_respawn(self):
        from grand_theft_walk.core.terrain import WalkingPilot

        controller, state = self.stationary_controller()
        controller.movement.pilot = WalkingPilot(SimpleNamespace())
        for now in range(60):
            controller.movement.pilot.reset_recovery_cycle()
            self.assertIsNone(controller.automatic_respawn(state, now))
        self.assertIsNotNone(controller.automatic_respawn(state, 60))

    def test_recovery_jumps_preserve_timer_but_respawn_waits_for_safe_landing(self):
        controller, state = self.stationary_controller()
        for now in range(63):
            airborne = now % 10 in (0, 1, 2)
            controller.movement.jump_action = object() if airborne else None
            state.update(in_air=airborne, standing=not airborne,
                         ped_state=24 if airborne else 1, vertical_speed=.4 if airborne else 0.)
            state['position']['z'] = 20. if airborne else 0.
            self.assertIsNone(controller.automatic_respawn(state, now))
        controller.movement.jump_action = None
        state.update(in_air=False, standing=True, ped_state=1, vertical_speed=0.)
        state['position']['z'] = 0.
        self.assertIsNotNone(controller.automatic_respawn(state, 63))

    def test_sustained_progress_and_different_elevations_prevent_stationary_respawn(self):
        for kind in ('walking', 'slow_walking', 'climbing'):
            controller, state = self.stationary_controller()
            for now in range(360):
                if kind == 'climbing':
                    state['position']['z'] = now * .05
                else:
                    state['position']['x'] = now * (.1 if kind == 'slow_walking' else 1.)
                self.assertIsNone(controller.automatic_respawn(state, now), kind)

    def test_manual_input_and_disabled_walking_do_not_count_as_stalls(self):
        for kind in ('manual_turn', 'manual_direction', 'disabled'):
            controller, state = self.stationary_controller()
            if kind == 'disabled':
                controller.settings['walking'] = False
            else:
                setattr(controller.movement, kind, 1 if kind == 'manual_turn' else 'back')
            for now in range(121):
                self.assertIsNone(controller.automatic_respawn(state, now), kind)
            self.assertIsNone(controller.no_progress, kind)

    def check_respawn(self, automatic, stalled=False):
        with tempfile.TemporaryDirectory() as folder:
            args = SimpleNamespace(state_dir=Path(folder), walk=True, resume_settings=True)
            write_state(args.state_dir / 'control', dict(walking=True, protection=False,
                        peaceful=False, autosave=True, first_person=False, quit=True))
            memory, backend = Mock(), Mock()
            memory.profile.id = 'san_andreas'
            backend.CAPABILITIES = sa.CAPABILITIES
            backend.WALK_KEYS = None
            backend.TURN_MULTIPLIER = 1
            backend.RECOVERY_TUNING = {}
            backend.MISSION_DEFAULTS = None
            backend.RuntimeChanges.return_value.restore.return_value = []
            game = backend.Game.return_value
            state = dict(ready=True, foreground=True, paused=False, controls_disabled=False,
                         in_vehicle=False, health=100, player_state=0, standing=True,
                         in_air=False, interior=0, position={'x':0,'y':0,'z':0})
            game.snapshot.return_value = state
            game.kill_player.return_value = True
            autosave = Mock()
            autosave.tick.return_value = False
            with patch('grand_theft_walk.core.controller.Keys'), patch('grand_theft_walk.core.controller.HighJump'), \
                    patch('grand_theft_walk.core.controller.ViewControl'), patch('grand_theft_walk.core.controller.Hotkeys') as hotkeys:
                hotkeys.return_value.pressed.return_value = []
                controller = Controller(memory, args, backend, lambda mem: None, lambda *a: autosave)
                self.assertFalse(controller.settings['protection'])
                self.assertFalse(controller.settings['peaceful'])
                self.assertFalse(controller.settings['quit'])
                controller.write_report = Mock()
                controller.update_game = Mock()
                controller.movement = Mock()
                controller.missions = Mock()
                controller.missions.tick.return_value = False
                controller.movement.navigator = None
                controller.movement.keys.held = set()
                controller.radio = Mock()
                autosave.tick.return_value = True
                self.assertTrue(controller.tick(9))
                controller.radio.tick.assert_called_once_with(None, state, suspended=False)
                controller.view.tick.assert_called_with(None, state, 9, saving=True, walking=True)
                self.assertNotIn('mode', controller.settings)
                self.assertNotIn('f5', hotkeys.call_args.args[0])
                controller.update_game.assert_called_with(state, 9, True)
                controller.update_game.reset_mock()
                autosave.tick.return_value = False
                if automatic:
                    controller.movement.pilot.loop_respawn = not stalled
                    if stalled:
                         controller.no_progress = (-50, 9, (0, 0, 0), None)
                    controller.movement.jump_action = None
                    controller.movement.manual_turn = 0
                    controller.movement.manual_direction = None
                    write_state(controller.control_path, controller.settings)
                    self.assertTrue(controller.tick(10))
                    proposal = controller.respawn_vote
                    self.assertEqual(proposal['reason'], 'Stuck!' if stalled else 'Going in circles!')
                    self.assertTrue(controller.tick(10.1))
                    self.assertEqual(controller.respawn_vote, proposal)
                    game.kill_player.assert_not_called()
                    self.assertTrue(autosave.tick.call_args.args[2])
                    controller.update_game.reset_mock()
                req = dict(control_request(), session=controller.session)
                if automatic:
                    req['proposal'] = proposal['id']
                write_state(controller.control_path, dict(controller.settings, respawn=req))
                self.assertTrue(controller.tick(10.2))
                self.assertEqual(autosave.tick.call_args.args[2], False)
                controller.update_game.assert_not_called()
                controller.jump.cancel.assert_called()
                game.snapshot.return_value = dict(state, health=0)
                self.assertTrue(controller.tick(11))
                controller.update_game.assert_not_called()
                game.snapshot.return_value = state
                self.assertTrue(controller.tick(15))
                controller.update_game.assert_called_once()
                self.assertTrue(controller.settings['walking'])
                game.kill_player.assert_called_once()
                if automatic:
                    prefix = 'Stuck!' if stalled else 'Going in circles!'
                    controller.missions.event.assert_called_once_with(
                        prefix + ' Respawning at a random hospital...')
                else:
                    controller.missions.event.assert_not_called()


class ClassicTurningTests(StateTestCase):


    def configure(self, backend):
        self.backend = backend
        with patch("grand_theft_walk.core.controller.Keys"):
            self.walking = Walking(bindings={"forward": "w", "back": "s"},
                                   turn_multiplier=getattr(backend, "TURN_MULTIPLIER", 1))
        self.keys = self.walking.keys
        self.state = dict(ready=True, foreground=False, background_control=True,
                          paused=False, controls_disabled=False, in_vehicle=False,
                          health=100, player_state=0, ped_state=0, interior=0,
                          position=dict(x=0, y=0, z=0), heading=0, camera_heading=0)
        self.keys.turn.side_effect = self.rotate

    def rotate(self, amount):
        # Measured first-person response to a single native mouse pulse.
        gain = .2 if self.backend is vc else .31334 if self.backend is sa else .1
        self.state["camera_heading"] -= math.radians(amount * gain)
        self.state["heading"] = self.state["camera_heading"]

    def tick(self, now, enabled=False):
        with patch("grand_theft_walk.core.controller.time.monotonic", return_value=now):
            return self.walking.tick(self.state, enabled)

    def test_numbered_turns_finish_smoothly_in_both_directions_while_stopped(self):
        for backend in (iii, vc, sa):
            with self.subTest(game=backend.__name__):
                self.configure(backend)
                for direction, sign in (("left", 1), ("right", -1)):
                    with self.subTest(direction=direction):
                        self.walking.stop()
                        self.keys.reset_mock()
                        self.state["camera_heading"] = 0
                        self.assertTrue(self.walking.steer(direction, self.state, 20))
                        for step in range(720):
                            self.tick(step / 120)
                        multiplier = getattr(backend, "TURN_MULTIPLIER", 1)
                        gain = .2 if backend is vc else .31334 if backend is sa else .1
                        self.assertAlmostEqual(self.state["camera_heading"], sign * math.radians(20 * 10 * multiplier * gain))
                        self.assertEqual(self.walking.manual_turn, 0)
                        self.assertLessEqual(max(abs(c.args[0]) for c in self.keys.turn.call_args_list), 8)
                        self.keys.set.assert_not_called()
