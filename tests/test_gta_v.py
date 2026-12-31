import math
import struct
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from grand_theft_walk.core.controls import HighJump, Respawn, can_control
from grand_theft_walk.core.controller import JumpAction, Walking
from grand_theft_walk.core.navigation import angle_delta
from grand_theft_walk.core.runtime import control_request
from grand_theft_walk.core.winmemory import module_export
from grand_theft_walk.games import ACTIVE_GAMES, CLASSIC_GAMES, GAMES
from grand_theft_walk.games.gta_v import game
from grand_theft_walk.games.gta_v.checkpoint import Autosave, read_checkpoint
from grand_theft_walk.games.gta_v.launch import Startup
from grand_theft_walk.streaming.launch import poll_live_game
from tests.fixtures import MemoryFixture, StateTestCase, bridge_exports


class GTAVTests(StateTestCase):
    def test_attaching_to_running_story_mode_restores_only_if_indoors(self):
        memory = Mock()
        state_dir = Path("custom-state")
        saved = ((100, 200, 30), 1.5)
        for interior in (0, 4866):
            state = dict(interior=interior, character="Franklin", model=0x9B22DBAF,
                         position=dict(x=7, y=536, z=175))
            with (
                self.subTest(interior=interior),
                patch.object(Startup, "wait_for_story_mode", return_value=state) as wait_for_story_mode,
                patch.object(Startup, "wait", return_value="restored"),
                patch("grand_theft_walk.games.gta_v.launch.read_checkpoint", return_value=saved) as checkpoint,
                patch("grand_theft_walk.games.gta_v.launch.request_restore", return_value=(0x10000, 1)) as restore,
            ):
                game.prepare_attach(memory, state_dir)
                wait_for_story_mode.assert_called_once_with(allow_indoor=True)
                if interior:
                    checkpoint.assert_called_once_with(state_dir, "Franklin")
                    restore.assert_called_once_with(memory, memory.module.return_value, state["model"], *saved)
                else:
                    checkpoint.assert_not_called()
                    restore.assert_not_called()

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
                1.0, 2.0, 3.0, 45.0, 90.0, 0.0, 0.0, b"Mount Chiliad", 2, 15 * 60 + 7, 0x54A69840,
            )
            return adapter.snapshot()

        with patch.object(game.k32, "GetTickCount", return_value=1000):
            franklin = publish(game.LOADED)
            self.assertTrue(can_control(franklin))
            self.assertEqual(franklin["character"], "Franklin")
            self.assertAlmostEqual(franklin["camera_heading"], math.pi / 2)
            self.assertEqual(adapter.location(franklin), {
                "places": ["Franklin", "Mount Chiliad"], "heading": "west",
                "date": "Tuesday", "time": "3:07 PM", "weather": "Rain",
            })
            landing = publish(game.LOADED | game.LANDING)
            self.assertTrue(landing["landing"])
            self.assertFalse(landing["standing"])
            self.assertFalse(landing["in_air"])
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

    def test_location_uses_twelve_hour_time_at_midnight_and_noon(self):
        state = {"camera_heading": 0, "character": "Franklin", "place": "", "weekday": 0, "weather_hash": 0}
        for minutes, expected in ((0, "12:00 AM"), (9 * 60 + 5, "9:05 AM"), (12 * 60, "12:00 PM")):
            with self.subTest(minutes=minutes):
                self.assertEqual(game.Game.location(dict(state, clock_minutes=minutes))["time"], expected)
        self.assertNotIn("time", game.Game.location(dict(state, clock_minutes=24 * 60)))

    def test_peaceful_mode_refreshes_bridge_heartbeat_and_restores_switch(self):
        self.assertTrue(game.CAPABILITIES.peaceful)
        memory = MemoryFixture()
        adapter = game.Game(memory)
        changes = game.RuntimeChanges(memory)
        address = 0x4000
        memory.write(address, bytes(8))
        with patch.object(memory, "module", create=True) as module, \
                patch.object(game, "module_export", return_value=address) as export, \
                patch.object(game.k32, "GetTickCount", side_effect=(1000, 1751)):
            game.apply_peaceful_mode(adapter, changes)
            self.assertEqual(memory.read(address, 8), struct.pack("<II", 1, 1000))
            game.apply_peaceful_mode(adapter, changes)
            self.assertEqual(memory.read(address, 8), struct.pack("<II", 1, 1751))
            export.assert_called_once_with(memory, module.return_value, "GTWPeaceful", 8)
        self.assertEqual(changes.restore(), [])
        self.assertEqual(memory.u32(address), 0)

    def test_approved_respawn_queues_once_for_the_current_story_character(self):
        self.assertTrue(game.CAPABILITIES.respawn)
        memory = MemoryFixture()
        memory.profile = GAMES["gta_v"]
        adapter = game.Game(memory)
        protection = Mock()
        protection.restore.return_value = []
        respawn = Respawn(adapter, protection, "session")
        request = dict(control_request(), session="session")
        ready = {"ready": True, "foreground": True, "health": 200, "player_state": 0,
                 "ped": 34, "model": 0x9B22DBAF, "controls_disabled": False}
        dead = dict(ready, health=0, player_state=1, controls_disabled=True)
        address = 0x4000
        memory.write(address, struct.pack("<5I", 0xffffffff, 0xffffffff, 0, 0, 0))

        with patch.object(memory, "module", create=True), \
                patch.object(game, "module_export", return_value=address) as export, \
                patch.object(game.k32, "GetTickCount", return_value=1000):
            self.assertTrue(respawn.tick(request, ready, 1))
            self.assertTrue(respawn.tick(request, dead, 2))
            self.assertFalse(respawn.tick(request, ready, 3))
            self.assertFalse(respawn.tick(None, dead, 4))
            self.assertEqual(memory.unpack(address, "5I"), (1, 0xffffffff, 1000, ready["ped"], ready["model"]))
            export.assert_called_once_with(memory, memory.module.return_value, "GTWRespawn", 20)
        protection.restore.assert_called_once_with()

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
        with patch("grand_theft_walk.core.controls.Keys") as keys:
            handler = HighJump(game.Game(Mock()), None, binder=None)
        ready = {"ready": True, "foreground": True, "paused": False, "controls_disabled": False,
                 "in_vehicle": False, "health": 200, "player_state": 0, "ped": 2,
                 "identity": "franklin", "standing": True, "in_air": False}
        request = control_request()
        handler.tick(request, ready, 0)
        self.assertEqual(handler.result, "accepted")
        keys.return_value.set.assert_called_once_with({"recovery_jump"})
        self.assertEqual(handler.release_at, .32)
        handler.tick(request, dict(ready, standing=False, in_air=True, vertical_speed=8), .1)
        self.assertEqual(handler.result, "airborne")
        keys.return_value.release.assert_called_once()

    def test_recovery_selects_the_jump_input_and_detects_climb(self):
        ready = {"ready": True, "foreground": True, "paused": False, "controls_disabled": False,
                 "in_vehicle": False, "health": 200, "player_state": 0, "ped": 2,
                 "identity": "franklin", "standing": True, "in_air": False}
        for normal, action in ((True, "normal_jump"), (False, "recovery_jump")):
            with self.subTest(normal=normal), patch("grand_theft_walk.core.controls.Keys") as keys:
                handler = HighJump(game.Game(Mock()), None, binder=None)
                request = dict(control_request(), recovery=True, normal=normal)
                handler.tick(request, ready, 0.)
                keys.return_value.set.assert_called_once_with({action})
                climbing = dict(ready, standing=False, in_air=True, climbing=True, vertical_speed=0.)
                handler.tick(request, climbing, .08)
                self.assertEqual(handler.result, "airborne")

    def test_forward_progress_drives_the_recovery_sequence(self):
        for clear_on in (1, 2, 3):
            with self.subTest(clear_on=clear_on), patch("grand_theft_walk.core.controller.Keys") as keys:
                walker = Walking(bindings=game.WALK_KEYS, turn_multiplier=game.TURN_MULTIPLIER,
                                 turn_alignment=game.TURN_ALIGNMENT)
                walker.terrain = game.make_terrain(None)
                walker.jump_supported = True
                state = {"position": {"x": 0., "y": 0., "z": 0.}, "heading": 0., "camera_heading": 0.,
                         "standing": True, "ped_state": 0, "in_air": False, "ready": True,
                         "foreground": True, "paused": False, "health": 200, "player_state": 0,
                         "controls_disabled": False, "in_vehicle": False}
                now = 0.

                def step(count=1, distance=0.):
                    nonlocal now
                    for _ in range(count):
                        heading = state["camera_heading"]
                        state["position"]["x"] -= math.sin(heading) * distance
                        state["position"]["y"] += math.cos(heading) * distance
                        with patch("grand_theft_walk.core.controller.time.monotonic", return_value=now):
                            walker.tick(state, True)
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
                step(12)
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
                    for _ in range(12):
                        step()
                        if walker.jump_action is None:
                            break
                    self.assertIsNone(walker.jump_action)
                    self.assertEqual(walker.pilot.attempts, 1 if clear_on == 1 else 0)
                    self.assertEqual(keys.return_value.set.call_args.args[0], {"forward"})
                    keys.return_value.turn.assert_not_called()
                else:
                    walker.jump_feedback(request["id"], "failed")
                    step(14)
                    self.assertEqual(walker.pilot.attempts, 3)
                    self.assertEqual(keys.return_value.set.call_args.args[0], {"back"})
                    keys.return_value.turn.assert_not_called()
                    side = walker.turn_backoff.side
                    step(distance=-2.1)
                    keys.return_value.release.assert_called()
                    step(5)
                    keys.return_value.turn.assert_called()
                    self.assertAlmostEqual(angle_delta(walker.pilot.course, state["camera_heading"]),
                                           side * math.pi / 4)
                    face_course()
                    step()
                    self.assertEqual(keys.return_value.set.call_args.args[0], {"forward"})
                    step(3, distance=.25)
                    self.assertEqual(walker.turn_backoff.phase, "forward")
                    self.assertEqual(walker.pilot.attempts, 3)
                    step(10)
                    self.assertEqual(walker.turn_backoff.phase, "turn")
                    self.assertAlmostEqual(angle_delta(walker.pilot.course, state["camera_heading"]),
                                           side * math.pi / 4)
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

    def test_slide_steers_without_spending_a_jump_attempt(self):
        with patch("grand_theft_walk.core.controller.Keys") as keys:
            walker = Walking(bindings=game.WALK_KEYS, turn_multiplier=game.TURN_MULTIPLIER,
                             turn_alignment=game.TURN_ALIGNMENT)
        walker.terrain = game.make_terrain(None)
        walker.jump_supported = True
        state = {"position": {"x": 0., "y": 0., "z": 0.}, "heading": 0., "camera_heading": 0.,
                 "standing": True, "ready": True, "foreground": True, "paused": False,
                 "health": 200, "player_state": 0, "controls_disabled": False, "in_vehicle": False}
        for tick in range(20):
            state["position"].update(x=min(tick, 13) * .19, y=min(tick, 13) * .25)
            with patch("grand_theft_walk.core.controller.time.monotonic", return_value=tick * .25):
                walker.tick(state, True)
        self.assertEqual(walker.pilot.sliding_turns, 1)
        self.assertEqual(walker.pilot.attempts, 0)
        self.assertIsNone(walker.recovery_jump_request)
        self.assertTrue(walker.aligning)
        self.assertAlmostEqual(walker.pilot.course, -math.atan2(.19, .25))
        keys.return_value.turn.assert_called()

    def test_downhill_motion_does_not_extend_a_landing(self):
        with patch("grand_theft_walk.core.controller.Keys"):
            walker = Walking(bindings=game.WALK_KEYS)
        walker.terrain = game.make_terrain(None)
        state = {"position": {"x": 0., "y": 0., "z": 0.}, "heading": 0., "camera_heading": 0.,
                 "standing": True, "ready": True, "foreground": True, "paused": False,
                 "health": 200, "player_state": 0, "ped_state": 0, "controls_disabled": False,
                 "in_vehicle": False, "landing": False, "vertical_speed": -.2}
        with patch("grand_theft_walk.core.controller.time.monotonic", return_value=0.):
            walker.tick(state, True)
        walker.jump_action = JumpAction("airborne", 0., (0., 0., 4.))
        for tick in range(1, 22):
            state["position"].update(y=tick * .2, z=-tick * .05)
            with patch("grand_theft_walk.core.controller.time.monotonic", return_value=tick * .25):
                walker.tick(state, True)
        self.assertIsNone(walker.jump_action)
        self.assertTrue(walker.commanded)
