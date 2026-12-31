"""GTA IV's adapter requirements for the shared navigation loop."""

import math
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from grand_theft_walk.chat.bot import location_text
from grand_theft_walk.core.controls import HighJump
from grand_theft_walk.core.controller import Controller, NO_PROGRESS_SECONDS
from grand_theft_walk.core.runtime import control_request
from grand_theft_walk.core.terrain import WalkingPilot
from grand_theft_walk.games.gta_iv import game as gta_iv
from grand_theft_walk.games.gta_iv.game import (
    CAPABILITIES, LOCATION, WORLD, WORLD_AIRBORNE, WORLD_CAMERA, WORLD_LOADED, WORLD_WATER,
    Game, make_terrain,
)


class GTAIVInfoTests(unittest.TestCase):
    def test_info_reads_and_formats_location_from_bridge(self):
        header = WORLD.pack(2, 4, 500, WORLD_LOADED | WORLD_CAMERA, 0, 0, 1, 0, 0., 0.)
        memory = SimpleNamespace(
            read=lambda address, size: {
                100: header,
                100 + WORLD.size + 8: LOCATION.pack(1, 18 * 60 + 5, 4, b"Broker Bridge", b"Rotterdam Hill"),
            }[address],
            u32=lambda address: 2,
            unpack=lambda address, fmt: (3,) if fmt == "i" else (0.,),
        )
        game = Game(memory)
        game.world_address = 100
        with patch("grand_theft_walk.games.gta_iv.game.k32.GetTickCount", return_value=501):
            location = game.location(game.bridge_state())
        self.assertEqual(location_text({"location": location}),
                         "Broker Bridge, Rotterdam Hill • Monday 6:05 PM • Rain • heading north")

    def test_info_falls_back_to_city_with_older_bridge(self):
        header = WORLD.pack(2, 3, 500, WORLD_LOADED | WORLD_CAMERA, 0, 0, 1, 0, 0., 0.)
        memory = SimpleNamespace(
            read=lambda address, size: {100: header}[address],
            u32=lambda address: 2,
            unpack=lambda address, fmt: (3,) if fmt == "i" else (0.,),
        )
        game = Game(memory)
        game.world_address = 100
        with patch("grand_theft_walk.games.gta_iv.game.k32.GetTickCount", return_value=501):
            location = game.location(game.bridge_state())
        self.assertEqual(location_text({"location": location}), "Liberty City • heading north")


class GTAIVNavigationTests(unittest.TestCase):
    def test_recovery_uses_distinct_jump_commands(self):
        self.assertTrue(CAPABILITIES.jump)
        self.assertEqual(Game.NORMAL_JUMP_KEY, "normal_jump")
        self.assertEqual(Game.RECOVERY_JUMP_KEY, "recovery_jump")

    def test_progress_only_walker_still_detects_a_wall_slide(self):
        pilot = WalkingPilot(make_terrain(None))
        monitor = pilot.walking_speed
        drift = math.pi / 5
        for tick in range(41):
            now = tick / 10
            position = (now * math.sin(drift), now * math.cos(drift), 0.)
            event = monitor.motion(position, now, 0., commanded=True)
            if event:
                break
        self.assertEqual(event, "sliding")
        pilot.course = pilot.forward_heading = 0.
        pilot.recover(position, 0., now, event, can_jump=True)
        self.assertFalse(pilot.request_jump)
        self.assertAlmostEqual(pilot.course, -drift)

    def test_shared_stuck_and_loop_proposals_work_in_background(self):
        self.assertTrue(CAPABILITIES.respawn)
        controller = Controller.__new__(Controller)
        controller.backend = gta_iv
        controller.respawn = object()
        controller.respawn_vote = None
        controller.last_loop_respawn = float("-inf")
        controller.settings = {"walking": True}
        controller.movement = SimpleNamespace(pilot=SimpleNamespace(loop_respawn=False),
                                              jump_action=None, manual_turn=0, manual_direction=None)
        state = dict(ready=True, foreground=False, background_control=True, health=200, player_state=0,
                     paused=False, controls_disabled=False, in_vehicle=False, standing=True, in_air=False,
                     interior=0, ped_state=0, identity="Niko", position=dict(x=0., y=0., z=0.))
        for now in range(NO_PROGRESS_SECONDS):
            self.assertIsNone(controller.automatic_respawn(state, now))
        self.assertEqual(controller.automatic_respawn(state, NO_PROGRESS_SECONDS)["reason"], "Stuck!")
        moving = dict(state, position=dict(x=20., y=0., z=0.))
        self.assertIsNone(controller.automatic_respawn(moving, NO_PROGRESS_SECONDS + 1))
        controller.movement.pilot.loop_respawn = True
        self.assertEqual(controller.automatic_respawn(moving, NO_PROGRESS_SECONDS + 2)["reason"], "Going in circles!")

        flags = WORLD_LOADED | WORLD_CAMERA | WORLD_AIRBORNE | WORLD_WATER
        header = WORLD.pack(2, 3, 500, flags, 0, 0, 1, 0, 0., 0.)
        game = Game(SimpleNamespace(read=lambda *_: header, u32=lambda _: 2,
                                    unpack=lambda *_: (0.,)))
        game.world_address = 100
        with patch("grand_theft_walk.games.gta_iv.game.k32.GetTickCount", return_value=501):
            swimming = dict(state, **game.bridge_state())
        controller.movement.terrain = make_terrain(None)
        controller.no_progress = controller.respawn_vote = None
        for now in range(NO_PROGRESS_SECONDS):
            swimming["position"] = dict(x=0., y=0., z=4. * (now % 2))
            self.assertIsNone(controller.automatic_respawn(swimming, now))
        self.assertIsNone(controller.automatic_respawn(swimming, NO_PROGRESS_SECONDS))
        self.assertIsNone(controller.respawn_vote)
        swimming["position"] = dict(x=20., y=0., z=0.)
        self.assertIsNone(controller.automatic_respawn(swimming, NO_PROGRESS_SECONDS + 1))

        hanging = dict(state, standing=False, in_air=True, vertical_speed=0.)
        for now in range(NO_PROGRESS_SECONDS + 1):
            self.assertIsNone(controller.automatic_respawn(hanging, now))

    def test_manual_and_recovery_high_jumps_use_the_same_input(self):
        state = dict(ready=True, foreground=True, paused=False, controls_disabled=False,
                     in_vehicle=False, health=200, player_state=0, ped=1, identity="Niko",
                     standing=True, in_air=False)
        for recovery in (False, True):
            with self.subTest(recovery=recovery):
                jump = HighJump(Game(SimpleNamespace(foreground=lambda: True)), {}, binder=None)
                jump.keys = Mock()
                jump.tick(dict(control_request(), recovery=recovery), state, 0.)
                jump.keys.set.assert_called_once_with({'recovery_jump'})
                self.assertEqual(jump.release_at, .3)

    def test_stationary_airborne_player_gets_normal_pull_up_input(self):
        jump = HighJump(Game(SimpleNamespace(foreground=lambda: True)), {}, binder=None)
        jump.keys = Mock()
        state = dict(ready=True, bridge_ready=True, foreground=True, paused=False, controls_disabled=False,
                     in_vehicle=False, health=200, player_state=0, ped=1, identity="Niko",
                     standing=False, in_air=True, vertical_speed=0., position=dict(x=0., y=0., z=10.))
        jump.tick(None, state, 0., auto_climb=True)
        jump.keys.set.assert_not_called()
        jump.tick(None, state, .7, auto_climb=True)
        jump.keys.set.assert_called_once_with({'jump'})
        self.assertEqual(jump.result, 'climbing')
        jump.tick(None, dict(state, vertical_speed=-1.), 2.3, auto_climb=True)
        jump.keys.set.assert_called_once()
        for now in (3., 3.5, 4.2):
            jump.tick(None, state, now, auto_climb=True)
        jump.keys.set.assert_called_with({'drop'})
        self.assertEqual(jump.keys.set.call_count, 3)
        jump.tick(None, state, 5., auto_climb=True)
        self.assertEqual(jump.keys.set.call_count, 3)  # A late tick releases before retrying.
        jump.tick(None, state, 5.3, auto_climb=True)
        jump.keys.set.assert_called_with({'jump'})
        self.assertEqual(jump.keys.set.call_count, 4)
        jump.tick(None, dict(state, standing=True, in_air=False,
                             position=dict(x=0., y=0., z=8.)), 8., auto_climb=True)
        self.assertFalse(jump.ledge_landed)
        self.assertEqual(jump.keys.set.call_count, 4)
        for now in (9., 9.5, 10.2):
            jump.tick(None, state, now, auto_climb=True)
        jump.keys.set.assert_called_with({'drop'})
        jump.tick(None, dict(state, vertical_speed=-1.), 10.5, auto_climb=True)
        jump.tick(None, dict(state, standing=True, in_air=False,
                             position=dict(x=0., y=0., z=8.)), 11., auto_climb=True)
        self.assertTrue(jump.ledge_landed)
        jump.tick(None, dict(state, standing=True, in_air=False), 11.1, auto_climb=True)
        self.assertFalse(jump.ledge_landed)
