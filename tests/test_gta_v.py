import math
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from core.controls import HighJump, can_control
from core.controller import Walking
from core.navigation import angle_delta
from core.runtime import control_request
from core.winmemory import module_export
from games import ACTIVE_GAMES, CLASSIC_GAMES, GAMES
from games.gta_v import game
from games.gta_v.checkpoint import Autosave, read_checkpoint
from streaming.launch import poll_live_game
from tests.fixtures import MemoryFixture, StateTestCase, bridge_exports


class GTAVTests(StateTestCase):
    def test_gta_v_is_available_in_production_with_its_steam_profile(self):
        self.assertEqual(GAMES["gta_v"].steam_app_id, 271590)
        self.assertEqual(GAMES["gta_v"].title, "GTA V")
        self.assertIn("gta_v", ACTIVE_GAMES)
        self.assertNotIn("gta_v", CLASSIC_GAMES)

    def test_resolves_a_relocated_pe32_plus_data_export(self):
        memory = MemoryFixture()
        base = 0x7FFE10000000
        bridge_exports(memory, base, {"GTWWorld": 0x3000})
        pe = base + memory.u32(base + 0x3C)
        directory = memory.read(pe + 120, 8)
        memory.write(pe + 4, struct.pack("<H", 0x8664))
        memory.write(pe + 24, struct.pack("<H", 0x20B))
        memory.write(pe + 136, directory)
        module = {"base": base, "size": 0x10000}
        self.assertEqual(module_export(memory, module, "GTWWorld", game.WORLD.size), base + 0x3000)

    def test_switching_and_stale_frames_suspend_the_walker(self):
        memory = Mock(pid=123, background_control=True)
        memory.foreground.return_value = False
        memory.u32.return_value = 4
        adapter = game.Game(memory)
        adapter.world = 0x3000

        def publish(flags, model=0x9B22DBAF, heartbeat=700):
            memory.read.return_value = game.WORLD.pack(
                4, heartbeat, flags, 34, model, 0, 200, 0, 0, 500, 1,
                1.0, 2.0, 3.0, 45.0, 90.0, 0.0, 0.0, b"Mount Chiliad",
            )
            return adapter.snapshot()

        with patch.object(game.k32, "GetTickCount", return_value=1000):
            franklin = publish(game.LOADED)
            self.assertTrue(can_control(franklin))
            self.assertEqual(franklin["character"], "Franklin")
            self.assertAlmostEqual(franklin["camera_heading"], math.pi / 2)
            for flag in (game.PAUSED, game.BLOCKED, game.VEHICLE, game.DEAD):
                self.assertFalse(can_control(publish(game.LOADED | flag)))
            self.assertFalse(publish(game.SWITCHING)["ready"])
            self.assertFalse(publish(game.ONLINE)["ready"])
            michael = publish(game.LOADED, model=0x0D7114C9)
            self.assertEqual(michael["character"], "Michael")
            trevor = publish(game.LOADED, model=0x9B810FA2)
            self.assertEqual(trevor["character"], "Trevor")
            self.assertNotEqual(trevor["identity"], franklin["identity"])
        with patch.object(game.k32, "GetTickCount", return_value=1800):
            self.assertFalse(publish(game.LOADED)["ready"])

    def test_checkpoint_keeps_the_last_safe_position_per_character(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)
            checkpoint = Autosave(None, path)
            state = {
                "ready": True, "foreground": True, "paused": False, "controls_disabled": False,
                "in_vehicle": False, "health": 200, "player_state": 0, "standing": True,
                "interior": 0, "wanted_level": 0, "vertical_speed": 0, "heading": math.pi / 2,
                "character": "Franklin", "position": {"x": 1, "y": 2, "z": 3},
            }
            checkpoint.tick(state, 0, True)
            checkpoint.tick(dict(state, wanted_level=3, position={"x": 7, "y": 8, "z": 9}), 60, True)
            checkpoint.tick(dict(state, character="Michael", position={"x": 4, "y": 5, "z": 6}), 60, True)
            self.assertEqual(read_checkpoint(path, "Franklin"), ((1, 2, 3), 90))
            self.assertEqual(read_checkpoint(path, "Michael"), ((4, 5, 6), 90))
            self.assertIsNone(read_checkpoint(path, "Trevor"))

    def test_in_game_transition_gets_time_to_recover_without_restarting(self):
        controller = Mock()
        suspended = {"ready": False, "startup_ready": True, "gameplay_suspended": True}
        controller.snapshot.return_value = suspended
        self.assertEqual(poll_live_game(controller, 100), (suspended, 100))
        self.assertEqual(poll_live_game(controller, 159, 100), (suspended, 100))
        with self.assertRaises(RuntimeError):
            poll_live_game(controller, 160, 100)
        controller.snapshot.return_value = {"ready": True, "startup_ready": True}
        self.assertEqual(poll_live_game(controller, 159, 100), (controller.snapshot.return_value, None))

    def test_native_jump_uses_shared_takeoff_detection(self):
        with patch("core.controls.Keys") as keys:
            handler = HighJump(game.Game(Mock()), None, binder=None)
        ready = {"ready": True, "foreground": True, "paused": False, "controls_disabled": False,
                 "in_vehicle": False, "health": 200, "player_state": 0, "ped": 2,
                 "identity": "franklin", "standing": True, "in_air": False}
        request = control_request()
        handler.tick(request, ready, 0)
        self.assertEqual(handler.result, "accepted")
        keys.return_value.set.assert_called_once_with({"jump"})
        handler.tick(request, dict(ready, standing=False, in_air=True, vertical_speed=8), .1)
        self.assertEqual(handler.result, "airborne")
        keys.return_value.release.assert_called_once()

    def test_recovery_selects_the_jump_input_and_detects_climb(self):
        ready = {"ready": True, "foreground": True, "paused": False, "controls_disabled": False,
                 "in_vehicle": False, "health": 200, "player_state": 0, "ped": 2,
                 "identity": "franklin", "standing": True, "in_air": False}
        for normal, action in ((True, "normal_jump"), (False, "recovery_jump")):
            with self.subTest(normal=normal), patch("core.controls.Keys") as keys:
                handler = HighJump(game.Game(Mock()), None, binder=None)
                request = dict(control_request(), recovery=True, normal=normal)
                handler.tick(request, ready, 0.)
                keys.return_value.set.assert_called_once_with({action})
                climbing = dict(ready, standing=False, in_air=True, climbing=True, vertical_speed=0.)
                handler.tick(request, climbing, .08)
                self.assertEqual(handler.result, "airborne")

    def test_forward_progress_drives_the_recovery_sequence(self):
        for mode, clear_on in (("free", 1), ("explore", 1), ("explore", 2), ("explore", 3), ("explore", 4)):
            with self.subTest(mode=mode, clear_on=clear_on), patch("core.controller.Keys") as keys:
                walker = Walking(bindings=game.WALK_KEYS, turn_multiplier=game.TURN_MULTIPLIER,
                                 recovery_jump_setup=game.RECOVERY_JUMP_SETUP, turn_alignment=game.TURN_ALIGNMENT)
                walker.terrain = game.make_terrain(None)
                walker.jump_supported = True
                state = {"position": {"x": 0., "y": 0., "z": 0.}, "heading": 0., "camera_heading": 0.,
                         "standing": True, "ped_state": 0, "in_air": False, "ready": True,
                         "foreground": True, "paused": False, "health": 200, "player_state": 0,
                         "controls_disabled": False, "in_vehicle": False}
                now = 0.

                def step(count=1, distance=0., sideways=0.):
                    nonlocal now
                    for _ in range(count):
                        heading = state["camera_heading"]
                        state["position"]["x"] += -math.sin(heading) * distance + math.cos(heading) * sideways
                        state["position"]["y"] += math.cos(heading) * distance + math.sin(heading) * sideways
                        with patch("core.controller.time.monotonic", return_value=now):
                            walker.tick(state, True, mode)
                        now += .25

                def face_course():
                    state.update(heading=walker.pilot.course, camera_heading=walker.pilot.course)

                step()
                walker.pilot.course = walker.pilot.forward_heading = math.pi
                walker.pilot.hazards.append((0., 4., 0.))
                with patch.object(walker.pilot, "repeated_route", return_value=True):
                    step(21, distance=.25)
                self.assertEqual(walker.pilot.attempts, 0)
                self.assertEqual(walker.pilot.route_changes, 0)
                self.assertEqual(keys.return_value.set.call_args.args[0], {"forward"})
                step(12, sideways=.25)
                self.assertEqual(walker.pilot.attempts, 1)
                self.assertEqual(keys.return_value.set.call_args.args[0], {"forward"})
                keys.return_value.turn.assert_not_called()
                request = walker.recovery_jump_request
                self.assertTrue(request["recovery"])
                self.assertTrue(request["normal"])

                if clear_on > 1:
                    walker.jump_feedback(request["id"], "failed")
                    step(14)
                    self.assertEqual(walker.pilot.attempts, 2)
                    self.assertEqual(keys.return_value.set.call_args.args[0], {"back"})
                    step(distance=-1.4)
                    self.assertEqual(keys.return_value.set.call_args.args[0], {"forward"})
                    step()
                    request = walker.recovery_jump_request
                    self.assertTrue(request["recovery"])
                    self.assertFalse(request.get("normal"))

                if clear_on <= 2:
                    state.update(in_air=True, standing=False)
                    step(3, distance=.4 if clear_on == 1 else 1.6)
                    state.update(in_air=False, standing=True, heading=math.pi, camera_heading=math.pi)
                    step(18)
                    self.assertEqual(walker.pilot.attempts, 1 if clear_on == 1 else 0)
                    self.assertEqual(keys.return_value.set.call_args.args[0], {"forward"})
                    keys.return_value.turn.assert_not_called()
                else:
                    walker.jump_feedback(request["id"], "failed")
                    step(14)
                    self.assertEqual(walker.pilot.attempts, 3)
                    small_turn = abs(angle_delta(walker.pilot.course, state["camera_heading"]))
                    self.assertTrue(math.radians(20) <= small_turn <= math.radians(40))
                    step(60)
                    self.assertEqual(walker.pilot.attempts, 3)
                    face_course()
                    step()
                    if clear_on == 4:
                        step(12)
                        self.assertEqual(walker.pilot.attempts, 3)
                        keys.return_value.turn.reset_mock()
                        step()
                        self.assertEqual(walker.pilot.attempts, 4)
                        large_turn = abs(angle_delta(walker.pilot.course, state["camera_heading"]))
                        self.assertTrue(math.radians(90) <= large_turn <= math.radians(150))
                        self.assertEqual(keys.return_value.set.call_args.args[0], {"back"})
                        keys.return_value.turn.assert_not_called()
                        step(distance=-2.1)
                        self.assertEqual(keys.return_value.set.call_args.args[0], set())
                        step(5)
                        keys.return_value.turn.assert_called()
                        face_course()
                        step()
                step(16, distance=.25)
                self.assertEqual(walker.pilot.attempts, 0)
                self.assertEqual(walker.pilot.phase, "walking")
                self.assertAlmostEqual(walker.pilot.forward_heading, state["camera_heading"])
                step(12)
                self.assertEqual(walker.pilot.attempts, 1)
                self.assertEqual(keys.return_value.set.call_args.args[0], {"forward"})
                self.assertTrue(walker.recovery_jump_request["normal"])
