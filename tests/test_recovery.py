"""Replay autonomous walking, recovery, and learned terrain hazards."""

import math
from unittest.mock import Mock, patch

from tests.fixtures import StateTestCase
from grand_theft_walk.core.controller import JumpAction, RecoverySweep, Walking
from grand_theft_walk.core.files import NavigationHistory
from grand_theft_walk.core.navigation import Node, PedestrianGraph, RecoveryEpisode, angle_delta
from grand_theft_walk.core.terrain import TerrainProbe, WalkingPilot
from grand_theft_walk.games.gta_iii import game as gta_iii
from grand_theft_walk.games.gta_iv import game as gta_iv
from grand_theft_walk.games.gta_v import game as gta_v
from grand_theft_walk.games.san_andreas import game as san_andreas
from grand_theft_walk.games.vice_city import game as vice_city
from grand_theft_walk.games.gta_iv.game import RECOVERY_TUNING as GTA_IV_RECOVERY_TUNING
from grand_theft_walk.games.gta_v.game import RECOVERY_TUNING as GTA_V_RECOVERY_TUNING
from grand_theft_walk.games.gta_v.game import TURN_ALIGNMENT as GTA_V_TURN_ALIGNMENT
from grand_theft_walk.games.vice_city.game import RECOVERY_TUNING as VICE_CITY_RECOVERY_TUNING


import tests.test_movement as movement_tests


class RecoveryTests(StateTestCase):
    """Deterministic feedback replays for the shared movement policy."""

    setUp = movement_tests.ExplorationTests.setUp

    def movement(self, **recovery_tuning):
        graph = PedestrianGraph([Node((0, 0), (0., 0., 0.), (((0, 1), False),)),
                                 Node((0, 1), (0., 20., 0.), (((0, 0), False),))])
        with patch('grand_theft_walk.core.controller.Keys'):
            movement = Walking(graph, **recovery_tuning)
        movement.keys.held = set()
        movement.keys.set.side_effect = lambda desired: setattr(movement.keys, 'held', set(desired))
        movement.keys.release.side_effect = lambda: movement.keys.held.clear()
        movement.terrain = self.terrain
        movement.pilot = WalkingPilot(self.terrain, sweep_attempt=movement.sweep_attempt)
        movement.pilot.water_ahead = Mock(return_value=False)
        return movement

    def tick(self, movement, now, enabled=True):
        with patch('grand_theft_walk.core.controller.time.monotonic', return_value=now):
            return movement.tick(self.state, enabled)

    def test_camera_steers_clear_walking_but_preserves_hazard_detour(self):
        movement = self.movement()
        pilot = movement.pilot
        pilot.course = pilot.forward_heading = 1.5
        self.state['camera_heading'] = .5
        self.tick(movement, 0.)
        self.assertEqual(pilot.course, .5)
        pilot.hazards.append((0., 5., 0.))
        self.state['camera_heading'] = 0.
        self.tick(movement, .1)
        self.assertEqual(pilot.route_change_reason, 'avoiding known wedged terrain')
        self.assertFalse(pilot.hazard_ahead((0., 0., 0.), pilot.course))
        detour = pilot.course
        self.tick(movement, .2)
        self.assertEqual(pilot.course, detour)

    def test_jump_into_water_ends_and_blocked_swimmer_turns(self):
        self.terrain.can_swim = True
        movement = self.movement()
        movement.jump_supported = True
        movement.jump_action = JumpAction('airborne', 0., (0., 0., 2.))
        self.state.update(standing=False, in_water=True, ped_state=24)
        for frame in range(121):
            self.state['position']['z'] = math.sin(frame / 5) * .4
            self.state['camera_heading'] = movement.pilot.course or 0.
            self.tick(movement, frame / 10)
            self.assertIsNone(movement.jump_action)
            self.assertIsNone(movement.turn_backoff)
        self.assertGreaterEqual(movement.pilot.stalls, 3)
        self.assertEqual(movement.pilot.turns, movement.pilot.stalls)

    def test_swimmer_sliding_along_obstacle_turns_toward_travel(self):
        self.terrain.can_swim = True
        movement = self.movement()
        self.state.update(standing=False, in_water=True, ped_state=24)
        for frame in range(41):
            self.state['position']['x'] = -frame / 10
            self.tick(movement, frame / 10)
            if movement.pilot.sliding_turns:
                break
        self.assertEqual(movement.pilot.sliding_turns, 1)
        self.assertAlmostEqual(movement.pilot.course, math.pi / 2)
        self.assertIn('sliding', movement.pilot.status)
        for offset in range(1, 6):
            self.tick(movement, (frame + offset) / 10)
        self.assertLess(movement.keys.turn.call_args.args[0], 0)

    def test_dry_escape_waits_turns_adopts_course_then_allows_normal_stall_recovery(self):
        movement = self.movement()
        jump_requests = set()
        movement.jump_supported = True
        pilot = movement.pilot
        pilot.course, pilot.forward_heading = math.pi / 2, 0.
        pilot.water_turn, pilot.phase = True, 'avoiding_water'
        pilot.water_escape = [TerrainProbe((0., 0., 0.), math.pi / 2, 0.)]
        pilot.can_resume_forward = Mock(return_value=True)
        self.terrain.ground = Mock(return_value=None)
        self.terrain.corridor = Mock(return_value=True)
        self.tick(movement, .1)
        self.assertNotIn('forward', movement.keys.set.call_args.args[0])
        pilot.water_ahead.assert_not_called()
        self.assertEqual(pilot.phase, 'avoiding_water')
        self.terrain.ground.side_effect = lambda x, y, z, now, **kw: (x, y, 0.)
        self.tick(movement, .2)
        self.assertNotIn('forward', movement.keys.set.call_args.args[0])
        pilot.water_ahead.assert_not_called()
        self.state['heading'] = self.state['camera_heading'] = math.pi / 2
        self.tick(movement, .3)
        self.assertIn('forward', movement.keys.set.call_args.args[0])
        self.assertEqual(pilot.phase, 'walking')
        self.assertEqual(pilot.forward_heading, math.pi / 2)
        self.assertIsNone(pilot.water_escape)
        pilot.can_resume_forward.assert_not_called()
        # A later real obstacle must still enter the ordinary recovery cycle.
        for frame in range(4, 39):
            self.tick(movement, frame / 10)
            if movement.jump_action is not None:
                break
        self.assertEqual(pilot.attempts, 1)
        self.assertEqual(pilot.phase, 'detouring')
        self.assertEqual(movement.jump_action.phase, 'takeoff')
        self.assertTrue(movement.recovery_jump_request['normal'])
        phases = set()
        backed_up = False
        for frame in range(frame + 1, 601):
            self.tick(movement, frame / 10)
            phases.add(movement.jump_action.phase if movement.jump_action else pilot.phase)
            backed_up = backed_up or movement.turn_backoff is not None
            if movement.recovery_jump_request:
                jump_requests.add(movement.recovery_jump_request['id'])
                movement.jump_feedback(movement.recovery_jump_request['id'], 'failed')
            if pilot.route_changes:
                break
        self.assertIn('takeoff', phases)
        self.assertTrue(backed_up)
        self.assertGreaterEqual(len(jump_requests), 2)
        self.assertFalse(pilot.loop_respawn)

    def test_new_water_probes_cannot_leak_across_relocation_or_pause(self):
        for action in ('pause', 'relocate', 'wedge', 'reset'):
            pilot = WalkingPilot(self.terrain)
            pilot.course = pilot.forward_heading = 0.
            pilot.water_escape = [TerrainProbe((0., 0., 0.), 1., 0.)]
            pilot.water_retreats.append(((0., 0., 0.), 1., 0.))
            episode = RecoveryEpisode((0., 0., 0.), 0., 0., attempts=2)
            pilot.episode = episode
            if action == 'pause':
                pilot.pause(.1, reset_loop=False)
                self.assertIs(pilot.episode, episode)
                self.assertEqual(episode.attempts, 2)
            elif action == 'relocate':
                pilot.relocate((100., 0., 0.), 0.)
                self.assertFalse(pilot.water_retreats)
            elif action == 'wedge':
                pilot.remember_wedge((0., 0., 0.), 0., .1)
            else:
                pilot.reset()
                self.assertFalse(pilot.water_retreats)
            self.assertIsNone(pilot.water_escape, action)

    def test_brief_alignment_and_deliberate_stop_do_not_trigger_recovery(self):
        movement = self.movement()
        movement.pilot.phase = 'detouring'
        movement.pilot.course = movement.pilot.forward_heading = 1.5
        movement.pilot.episode = RecoveryEpisode((0., 0., 0.), 1.5, 0.)
        for frame in range(26):
            self.tick(movement, frame / 10)
        self.assertEqual(movement.pilot.stalls, 0)
        self.assertIsNone(movement.jump_action)
        for frame in range(26, 126):
            self.tick(movement, frame / 10, False)
        self.assertEqual(movement.pilot.stalls, 0)
        self.state['heading'] = self.state['camera_heading'] = 0.

    def test_stationary_alignment_repeats_normal_jump_high_jump_and_sweep(self):
        self.assert_stationary_recovery_sequence(self.movement(), sweep_attempt=3)

    def test_gta_iv_stationary_alignment_sweeps_before_high_jump(self):
        self.assert_stationary_recovery_sequence(self.movement(**GTA_IV_RECOVERY_TUNING), sweep_attempt=2)

    def assert_stationary_recovery_sequence(self, movement, sweep_attempt):
        jump_requests = set()
        movement.jump_supported = True
        pilot = movement.pilot
        pilot.course = pilot.forward_heading = 1.5
        pilot.phase = 'detouring'
        phases = set()
        attempts = []
        backed_up = False
        for frame in range(601):
            self.tick(movement, frame / 10)
            phases.add(movement.jump_action.phase if movement.jump_action else pilot.phase)
            if pilot.attempts and (not attempts or attempts[-1] != pilot.attempts):
                attempts.append(pilot.attempts)
                if pilot.attempts == 1:
                    self.assertEqual(movement.jump_action.phase, 'takeoff')
                    self.assertTrue(movement.jump_action.normal_jump)
                elif pilot.attempts != sweep_attempt:
                    self.assertEqual(movement.jump_action.phase, 'back')
                    self.assertFalse(movement.jump_action.normal_jump)
                    self.assertIsNone(movement.turn_backoff)
            if movement.turn_backoff is not None:
                self.assertEqual(pilot.attempts, sweep_attempt)
                self.assertIsNone(movement.jump_action)
                if movement.backing_up(frame / 10):
                    backed_up = True
                    self.assertIn('back', movement.keys.set.call_args.args[0])
            if movement.recovery_jump_request:
                jump_requests.add(movement.recovery_jump_request['id'])
                movement.jump_feedback(movement.recovery_jump_request['id'], 'failed')
            if pilot.route_changes:
                break
        self.assertGreater(pilot.stalls, 0)
        self.assertEqual(attempts[:6], [1, 2, 3, 1, 2, 3])
        self.assertTrue(backed_up)
        self.assertIn('back', phases)
        self.assertGreaterEqual(len(jump_requests), 2)
        self.assertNotEqual(pilot.route_change_reason, 'repeated wall failures')
        self.assertFalse(pilot.loop_respawn)

    def test_sweep_releases_reverse_before_turning_and_cancels_on_pause(self):
        for kind in ('water', 'distance', 'timeout', 'pause', 'manual'):
            movement = self.movement()
            movement.pilot.course = movement.pilot.forward_heading = 1.
            movement.turn_backoff = RecoverySweep(0., (0., 0., 0.), 1)
            movement.back_up_and_turn(self.state, 0.)
            if kind == 'water':
                movement.pilot.water_ahead.return_value = True
            elif kind == 'distance':
                self.state['position']['x'] = 2.
            elif kind == 'pause':
                movement.pause(.1)
            elif kind == 'manual':
                movement.steer('left', self.state)
            if kind not in ('pause', 'manual'):
                movement.back_up_and_turn(self.state, 3. if kind == 'timeout' else .1)
                self.assertEqual(movement.turn_backoff.phase, 'turn', kind)
                movement.keys.turn.assert_not_called()
            else:
                self.assertIsNone(movement.turn_backoff, kind)
            movement.keys.release.assert_called_once()
            self.state['position']['x'] = 0.

    def test_camera_only_sweep_probes_after_overshooting_and_keeps_clear_course(self):
        movement = self.movement()
        movement.pilot.progress_only = True
        movement.pilot.course = .5
        movement.turn_backoff = RecoverySweep(0., (0., 0., 0.), 1, phase='turn', headings=1)
        self.state['camera_heading'] = .8
        movement.back_up_and_turn(self.state, .1)
        self.assertEqual(movement.turn_backoff.phase, 'forward')
        self.assertIn('forward', movement.keys.held)

        self.state['camera_heading'] = 1.1
        self.state['position'].update(x=-math.sin(.8), y=math.cos(.8))
        movement.back_up_and_turn(self.state, .5)
        self.assertEqual(movement.turn_backoff.headings, 1)
        self.assertIn('forward', movement.keys.held)

        self.state['position'].update(x=-3.1 * math.sin(.8), y=3.1 * math.cos(.8))
        movement.back_up_and_turn(self.state, 1.1)
        self.assertIsNone(movement.turn_backoff)
        self.assertEqual(movement.pilot.course, 1.1)
        movement.keys.turn.assert_not_called()

    def test_gta_v_first_person_sweep_keeps_targets_relative_to_original_course(self):
        movement = self.movement(**GTA_V_RECOVERY_TUNING)
        movement.pilot.progress_only = True
        origin = math.radians(170)
        self.state.update(camera_mode=4, camera_heading=origin)
        movement.turn_backoff = RecoverySweep(0., (0., 0., 0.), 1)
        movement.back_up_and_turn(self.state, 3.)

        now = 3.
        for degrees in (45, 90, -45, -90):
            self.assertAlmostEqual(angle_delta(movement.pilot.course, origin), math.radians(degrees))
            action = movement.turn_backoff
            reached = movement.pilot.course + action.turn_side * math.radians(5)
            self.state['camera_heading'] = angle_delta(reached, 0.)
            now += .2
            movement.back_up_and_turn(self.state, now)
            self.assertEqual(action.phase, 'forward')
            now += movement.sweep_probe_seconds + .1
            movement.back_up_and_turn(self.state, now)
        self.assertIsNone(movement.turn_backoff)

    def test_camera_only_sweep_counters_recentering_without_releasing_forward(self):
        for side in (-1, 1):
            with self.subTest(side=side):
                movement = self.movement()
                movement.pilot.progress_only = True
                movement.pilot.course = side * .5
                movement.turn_backoff = RecoverySweep(0., (0., 0., 0.), side, phase='forward', headings=1)
                self.state['camera_heading'] = side * .2
                for step in range(20):
                    movement.back_up_and_turn(self.state, step / 50)
                    self.assertIn('forward', movement.keys.held)
                turns = [call.args[0] for call in movement.keys.turn.call_args_list]
                self.assertTrue(turns)
                self.assertTrue(all(turn * side < 0 for turn in turns))
                self.state['camera_heading'] = side * .65
                movement.back_up_and_turn(self.state, .41)
                self.assertEqual(len(movement.keys.turn.call_args_list), len(turns))

    def test_camera_only_sweep_starts_walking_before_releasing_turn(self):
        movement = self.movement()
        movement.pilot.progress_only = True
        movement.pilot.course = .5
        movement.turn_backoff = RecoverySweep(0., (0., 0., 0.), 1, phase='turn', headings=1)
        self.state['camera_heading'] = .35
        movement.back_up_and_turn(self.state, .1)
        self.assertEqual(movement.turn_backoff.phase, 'turn')
        self.assertIn('forward', movement.keys.held)
        movement.pilot.water_ahead.return_value = True
        movement.back_up_and_turn(self.state, .2)
        self.assertNotIn('forward', movement.keys.held)

    def test_recovery_backup_exits_early_only_when_reverse_is_blocked(self):
        for sweep in (False, True):
            for moving in (False, True):
                with self.subTest(sweep=sweep, moving=moving):
                    movement = self.movement()
                    self.state.update(heading=0., camera_heading=0.)
                    self.state['position'].update(x=0., y=0., z=0.)
                    origin = (0., 0., 0.)
                    if sweep:
                        action = movement.turn_backoff = RecoverySweep(0., origin, 1)
                        tick = movement.back_up_and_turn
                    else:
                        action = movement.jump_action = JumpAction('back', 0., origin, recovery=True)
                        tick = movement.jump_motion
                    tick(self.state, 0.)
                    self.state['position']['y'] = -.2 if moving else 0.
                    tick(self.state, .5)
                    self.assertEqual(action.phase, 'back')
                    tick(self.state, 1.)
                    self.assertEqual(action.phase, 'back' if moving else 'turn' if sweep else 'approach')
                    if moving:
                        self.state['position']['y'] = -2. if sweep else -1.3
                        tick(self.state, 1.25)
                        self.assertEqual(action.phase, 'turn' if sweep else 'approach')

    def test_gta_iv_high_jump_backs_up_past_the_shared_distance(self):
        movement = self.movement(**GTA_IV_RECOVERY_TUNING)
        action = movement.jump_action = JumpAction('back', 0., (0., 0., 0.), recovery=True)
        self.state.update(heading=0., camera_heading=0.)
        movement.jump_motion(self.state, 0.)
        self.state['position']['y'] = -1.5
        movement.jump_motion(self.state, .5)
        self.assertEqual(action.phase, 'back')
        self.state['position']['y'] = -2.5
        movement.jump_motion(self.state, 1.)
        self.assertEqual(action.phase, 'approach')

    def test_sweep_keeps_a_heading_with_slow_forward_progress(self):
        for tuning in ({}, VICE_CITY_RECOVERY_TUNING, GTA_IV_RECOVERY_TUNING, GTA_V_RECOVERY_TUNING):
            with self.subTest(tuning=tuning):
                movement = self.movement(**tuning)
                self.state.update(heading=0., camera_heading=0.)
                movement.pilot.course = 0.
                action = movement.turn_backoff = RecoverySweep(
                    0., (0., 0., 0.), 1, phase='forward', headings=1)
                for frame in range(61):
                    self.state['position']['y'] = frame / 20
                    movement.back_up_and_turn(self.state, frame * .08)
                    if frame < 60:
                        self.assertEqual((action.phase, action.headings), ('forward', 1))
                        self.assertIn('forward', movement.keys.held)
                self.assertIsNone(movement.turn_backoff)
                self.assertEqual(movement.pilot.phase, 'walking')

    def test_gta_iv_sweep_moves_on_sooner_when_forward_progress_stops(self):
        movement = self.movement(**GTA_IV_RECOVERY_TUNING)
        self.state.update(heading=0., camera_heading=0.)
        movement.pilot.course = 0.
        action = movement.turn_backoff = RecoverySweep(0., (0., 0., 0.), 1, phase='forward', headings=1)
        movement.back_up_and_turn(self.state, 0.)
        self.state['position']['y'] = .3
        movement.back_up_and_turn(self.state, .5)
        movement.back_up_and_turn(self.state, .8)
        self.assertEqual(action.phase, 'forward')
        movement.back_up_and_turn(self.state, .98)
        self.assertEqual((action.phase, action.headings), ('turn', 2))
        self.assertAlmostEqual(movement.pilot.course, math.pi / 3)

    def test_each_recovery_action_retries_walking_before_escalating(self):
        pilot = WalkingPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        pilot.phase = 'detouring'
        pilot.episode = RecoveryEpisode((0., 0., 0.), 0., 0., attempts=3)
        pilot.attempts = 3
        pilot.journey_time = 39.
        # Even an old episode gets a fresh walking trial. A timer alone must
        # not force another recovery while ordinary movement is succeeding.
        for frame in range(131):
            self.state['position']['y'] = frame / 10
            pilot.tick(self.state, frame / 10, can_jump=True)
            self.assertEqual(pilot.stalls, 0)
            self.assertFalse(pilot.request_jump)
        self.assertIsNone(pilot.episode)
        self.assertEqual(pilot.attempts, 0)
        # A new obstruction starts again with a jump.
        for frame in range(131, 163):
            pilot.tick(self.state, frame / 10, can_jump=True)
            if pilot.stalls:
                break
        self.assertEqual(pilot.attempts, 1)
        self.assertTrue(pilot.request_jump)

    def test_slow_feedback_cannot_skip_jump_and_retry_keeps_turns_short(self):
        pilot = WalkingPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        jumps = []
        facing = 0.
        for now, event in enumerate(('slow', 'slow', 'blocked', 'blocked', 'blocked', 'blocked', 'blocked')):
            pilot.recover((0., 0., 0.), facing, now, event, can_jump=True)
            if pilot.request_jump:
                jumps.append(now)
            else:
                self.assertTrue(20 <= abs(math.degrees(angle_delta(pilot.course, facing))) <= 40)
            facing = pilot.course
        self.assertEqual(jumps, [2, 3, 5, 6])
        self.assertFalse(pilot.loop_respawn)

    def test_wall_alignment_after_jump_does_not_consume_recovery_step(self):
        pilot = WalkingPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        pilot.recover((0., 0., 0.), 0., 0., 'blocked', can_jump=True)
        self.assertTrue(pilot.request_jump)
        episode = pilot.episode
        pilot.walking_speed.travel_heading = -.8
        pilot.journey_time = 4.
        pilot.recover((0., 1., 0.), -.5, 4., 'sliding', can_jump=True)
        self.assertIs(pilot.episode, episode)
        self.assertEqual(pilot.attempts, 1)
        self.assertEqual(pilot.stalls, 1)
        self.assertAlmostEqual(pilot.course, -.8)
        self.assertTrue(pilot.wall_following)
        self.assertFalse(pilot.request_jump)
        pilot.journey_time = 8.
        pilot.recover((0., 1., 0.), -.8, 8., 'blocked', can_jump=True)
        self.assertEqual(pilot.attempts, 2)
        self.assertTrue(pilot.request_jump)

    def test_old_episode_does_not_turn_wall_alignment_into_a_failed_route(self):
        pilot = WalkingPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        episode = RecoveryEpisode((0., 0., 0.), 0., 0., attempts=1)
        pilot.episode = episode
        pilot.journey_time = 100.
        pilot.walking_speed.travel_heading = -.8
        pilot.recover((0., 1., 0.), -.5, 100., 'sliding', can_jump=True)
        self.assertIs(pilot.episode, episode)
        self.assertEqual(pilot.attempts, 1)
        self.assertEqual(pilot.route_changes, 0)
        self.assertAlmostEqual(pilot.course, -.8)

    def test_elapsed_time_does_not_skip_the_sweep_or_erase_loop_evidence(self):
        pilot = WalkingPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        episode = RecoveryEpisode((0., 0., 0.), 0., 0., attempts=2)
        pilot.episode = episode
        pilot.loop_failures.append((0., (0., 0., 0.), 0.))
        pilot.journey_time = 20.
        pilot.recover((0., 0., 0.), 0., 20., 'blocked', can_jump=True)
        self.assertEqual(pilot.attempts, 3)
        self.assertFalse(pilot.request_jump)
        self.assertIs(pilot.episode, episode)
        self.assertEqual(len(pilot.loop_failures), 1)

    def test_alignment_progress_and_observation_gaps_reset_stationary_timer(self):
        for kind in ('movement', 'pause', 'gap', 'teleport'):
            pilot = WalkingPilot(self.terrain)
            pilot.course = pilot.forward_heading = 1.5
            for frame in range(101):
                now = frame / 10
                if kind == 'movement':
                    self.state['position']['x'] = now
                elif kind == 'pause' and frame % 25 == 0:
                    pilot.pause(now)
                elif kind == 'gap':
                    now += frame // 25 * 2
                elif kind == 'teleport' and frame % 25 == 0:
                    self.state['position']['x'] += 30
                pilot.tick(self.state, now, commanded=False)
            self.assertEqual(pilot.stalls, 0, kind)
            self.state['position'] = dict(x=0., y=0., z=0.)

    def test_exploration_retries_jumps_after_backing_up(self):
        movement = self.movement()
        jump_requests = set()
        movement.jump_supported = True
        phases = set()
        failed_jump = False
        for frame in range(601):
            if movement.pilot.course is not None:
                self.state['heading'] = self.state['camera_heading'] = movement.pilot.course
            self.tick(movement, frame / 10)
            phases.add(movement.jump_action.phase if movement.jump_action else movement.pilot.phase)
            if movement.recovery_jump_request:
                jump_requests.add(movement.recovery_jump_request['id'])
                movement.jump_feedback(movement.recovery_jump_request['id'], 'failed')
                failed_jump = True
            if movement.pilot.route_changes:
                break
        self.assertIn('detouring', phases)
        self.assertIn('back', phases)
        self.assertTrue(failed_jump)
        self.assertEqual(movement.pilot.route_changes, 0)
        self.assertGreaterEqual(len(jump_requests), 2)
        self.state['heading'] = self.state['camera_heading'] = 0.

    def test_episode_survives_pause_and_failed_takeoff(self):
        movement = self.movement()
        episode = RecoveryEpisode((0., 0., 0.), 0., 0., attempts=2)
        movement.pilot.episode = episode
        movement.pilot.course = movement.pilot.forward_heading = 0.
        movement.pilot.phase = 'detouring'
        movement.jump_action = JumpAction('takeoff', 0., (0., 0., 0.))
        self.tick(movement, 0.)
        self.state['paused'] = True
        self.tick(movement, .1)
        self.tick(movement, 100.)
        self.state['paused'] = False
        self.tick(movement, 100.1)
        self.assertIsNotNone(movement.jump_action)
        self.tick(movement, 102.3)
        self.assertIsNone(movement.jump_action)
        self.assertIs(movement.pilot.episode, episode)
        self.assertEqual(episode.attempts, 2)
        self.assertLess(movement.pilot.journey_time, 1.)

    def test_landing_waits_for_stable_ground_without_resetting_episode(self):
        movement = self.movement()
        episode = RecoveryEpisode((0., 0., 0.), 0., 0., attempts=2)
        movement.pilot.episode = episode
        movement.pilot.course = movement.pilot.forward_heading = 0.
        self.state.update(in_air=True, standing=False, vertical_speed=.2)
        self.tick(movement, 0.)
        self.state.update(in_air=False, standing=True, vertical_speed=0.)
        self.tick(movement, 1.)
        self.assertEqual(movement.jump_action.phase, 'settling')
        self.tick(movement, 1.1)
        self.tick(movement, 1.8)
        self.assertEqual(movement.jump_action.phase, 'grace')
        self.tick(movement, 2.9)
        self.assertEqual(movement.jump_action.phase, 'grace')
        self.tick(movement, 4.9)
        self.assertIsNone(movement.jump_action)
        self.assertIs(movement.pilot.episode, episode)
        self.assertEqual(movement.pilot.stalls, 0)
        self.assertEqual(episode.attempts, 0)

    def test_recovery_jump_landing_without_progress_allows_high_jump_on_next_stall(self):
        movement = self.movement()
        movement.jump_supported = True
        pilot = movement.pilot
        pilot.course = pilot.forward_heading = 0.
        pilot.recover((0., 0., 0.), 0., 0., 'blocked', can_jump=True)
        movement.jump_action = JumpAction('grace', 0., (0., 0., 0.), recovery=True)
        self.tick(movement, 0.)
        self.tick(movement, .9)
        self.assertEqual(movement.jump_action.phase, 'grace')
        self.tick(movement, 1.)
        self.assertIsNone(movement.jump_action)
        for frame in range(11, 23):
            self.tick(movement, frame / 10)
            if pilot.stalls == 2:
                break
        self.assertEqual(pilot.attempts, 2)
        self.assertEqual(movement.jump_action.phase, 'back')
        self.assertFalse(movement.jump_action.normal_jump)

    def test_stationary_unsupported_state_becomes_remembered_terrain(self):
        movement = self.movement()
        self.state.update(standing=False, in_air=False, vertical_speed=-.0002)
        movement.jump_action = JumpAction('settling', 0., (0., 0., 0.))
        for frame in range(42):
            self.tick(movement, frame / 10)
        self.assertIsNone(movement.jump_action)
        self.assertEqual(list(movement.pilot.hazards), [(0., 0., 0.)])
        self.assertGreater(abs(angle_delta(movement.pilot.course, 0.)), math.pi / 2)
        self.assertEqual(movement.pilot.stalls, 1)
        self.assertEqual(movement.pilot.route_change_reason, 'stationary unsupported player')

    def test_wedge_detection_excludes_falls_motion_pauses_and_manual_input(self):
        for kind in ('airborne', 'falling', 'moving', 'paused', 'disabled', 'manual', 'water'):
            with self.subTest(kind=kind):
                movement = self.movement()
                self.state.update(standing=False, in_air=kind == 'airborne',
                                  vertical_speed=-.2 if kind == 'falling' else 0.,
                                  paused=kind == 'paused', in_water=kind == 'water')
                for frame in range(81):
                    self.state['position']['x'] = frame / 10 if kind == 'moving' else 0.
                    if kind == 'manual':
                        movement.manual_direction, movement.manual_until = 'forward', 20.
                    self.tick(movement, frame / 10, kind != 'disabled')
                self.assertFalse(movement.pilot.hazards)
        self.state.update(paused=False, in_water=False)

    def test_learned_hazard_survives_restart_and_changes_future_exploration_course(self):
        history = NavigationHistory('test-navigation')
        movement = self.movement()
        movement.pilot.history = history
        self.state.update(pid=123, identity='player')
        movement.pilot.observe_state(self.state)
        movement.pilot.remember_wedge((0., 5., 0.), 0., 0.)
        history.flush({}, force=True)
        # A new pilot and game session must still know about this failed spot.
        pilot = WalkingPilot(self.terrain, history=NavigationHistory('test-navigation'))
        self.state.update(pid=456, standing=True, in_air=False)
        course, _, _ = pilot.tick(self.state, 1.)
        self.assertEqual(list(pilot.hazards), [(0., 5., 0.)])
        self.assertFalse(pilot.hazard_ahead((0., 0., 0.), course))
        self.assertGreater(abs(angle_delta(course, 0.)), .2)
        self.assertEqual(pilot.route_change_reason, 'avoiding known wedged terrain')
        self.assertFalse(pilot.hazard_ahead((0., 0., 5.), 0.))
        pilot.reset()
        self.assertTrue(pilot.hazards)
        pilot.relocate((100., 0., 0.), 0.)
        self.assertTrue(pilot.hazards)
        self.assertFalse(pilot.hazard_ahead((0., 6., 0.), 0.))

    def test_recovery_keeps_cycling_past_five_jumps_at_the_same_spot(self):
        for progress_only in (False, True):
            with self.subTest(progress_only=progress_only):
                self.terrain.progress_only = progress_only
                movement = self.movement()
                movement.jump_supported = True
                jumps, attempts = {}, []
                headings = set()
                for frame in range(3201):
                    pilot = movement.pilot
                    if pilot.course is not None:
                        self.state['heading'] = self.state['camera_heading'] = pilot.course
                    self.tick(movement, frame / 10)
                    if movement.turn_backoff is not None and movement.turn_backoff.phase == 'forward':
                        headings.add(movement.turn_backoff.headings)
                    if pilot.attempts and (not attempts or attempts[-1] != pilot.attempts):
                        attempts.append(pilot.attempts)
                    request = movement.recovery_jump_request
                    if request:
                        jumps[request['id']] = request.get('normal', False)
                        movement.jump_feedback(request['id'], 'failed')
                    if len(jumps) == 6:
                        break
                self.assertEqual(list(jumps.values()), [True, False] * 3)
                self.assertEqual(headings, set(range(1, 9)))
                cycle = [1, 2, 3]
                self.assertEqual(attempts[:len(cycle) * 2], cycle * 2)
                self.assertEqual(self.state['position'], dict(x=0., y=0., z=0.))

    def test_water_aborts_jump_setup_and_stops_forward_input(self):
        for phase in ('back', 'approach', 'grace'):
            movement = self.movement()
            movement.jump_action = JumpAction(phase, 0., (0., 0., 0.))
            movement.pilot.water_ahead.return_value = True
            self.tick(movement, .3)
            self.assertIsNone(movement.jump_action, phase)
            self.assertTrue(movement.pilot.water_turn, phase)
            movement.keys.release.assert_called()
            self.assertFalse(movement.commanded)
            self.assertIsNone(movement.recovery_jump_request, phase)

    def test_teleport_cancels_jump_and_local_recovery_but_keeps_history(self):
        movement = self.movement()
        self.tick(movement, 0.)
        movement.pilot.episode = RecoveryEpisode((0., 0., 0.), 0., 0., attempts=2)
        movement.pilot.route_history.append((0., (0., 0., 0.), 0., None))
        movement.jump_action = JumpAction('back', 0., (0., 0., 0.))
        self.state['position']['x'] = 100.
        self.state['heading'] = self.state['camera_heading'] = 1.5
        self.tick(movement, .1)
        self.assertIsNone(movement.jump_action)
        self.assertIsNone(movement.pilot.episode)
        self.assertAlmostEqual(movement.pilot.course, 1.5)
        self.assertTrue(movement.pilot.route_history)

    def test_loop_escape_leaves_repeated_path_with_small_turn(self):
        pilot = WalkingPilot(self.terrain)
        pilot.course, pilot.forward_heading = 0., math.pi
        pilot.repeated_route = Mock(return_value=True)
        pilot.route_history.extend((i, (0., float(i), 0.), float(i), (0., 1.)) for i in range(1, 25))
        pilot.replan_if_looping((0., 0., 0.), 0., 0.)
        self.assertTrue(20 <= abs(math.degrees(angle_delta(pilot.course, 0.))) <= 40)

    def test_clustered_stalls_across_recovery_jumps_trigger_a_turn(self):
        for backend in (gta_iii, vice_city, san_andreas, gta_iv, gta_v):
            with self.subTest(game=backend.__package__):
                self.check_stall_loop(backend)

    def check_stall_loop(self, backend):
        for advancing in (False, True):
            with self.subTest(advancing=advancing):
                movement = self.movement(**getattr(backend, 'RECOVERY_TUNING', {}))
                movement.turn_alignment = getattr(backend, 'TURN_ALIGNMENT', (.65, 1.))
                if hasattr(backend, 'make_terrain'):
                    movement.terrain = backend.make_terrain(None)
                    movement.pilot = WalkingPilot(movement.terrain, sweep_attempt=movement.sweep_attempt)
                    movement.pilot.water_ahead = Mock(return_value=False)
                pilot = movement.pilot
                pilot.walking_speed.motion = Mock(return_value='blocked')
                origin = self.state['position']['y']
                facing = self.state['heading']
                for attempt in range(12):
                    now = (attempt // 2) * 21. + (attempt % 2) * 3.
                    self.state['position']['y'] = origin + (attempt * 3 if advancing else attempt % 3)
                    if not advancing and attempt == 11:
                        self.tick(movement, now)
                        self.assertEqual(pilot.route_change_reason, 'repeated stalls in the same area')
                        self.assertAlmostEqual(abs(angle_delta(pilot.course, facing)), math.pi / 2)
                        self.assertFalse(pilot.request_jump)
                        self.assertTrue(movement.aligning)
                    else:
                        pilot.tick(self.state, now, can_jump=True)
                        self.assertEqual(pilot.route_changes, 0)
                        movement.jump_action = JumpAction('failed', recovery=True)
                        movement.finish_jump(self.state, now + 1)
                        if not advancing and attempt % 2:
                            # The second jump can briefly break position continuity.
                            self.state['position']['y'] += 25.
                            self.assertTrue(pilot.observe_state(self.state))
                            self.state['position']['y'] -= 25.
                            self.assertTrue(pilot.observe_state(self.state))
                            pilot.walking_speed.motion = Mock(return_value='blocked')
                self.state['position']['y'] = origin

    def test_circling_does_not_complete_an_episode_and_useful_motion_does(self):
        episode = RecoveryEpisode((0., 0., 0.), 0., 0.)
        for frame in range(101):
            point = (math.sin(frame / 10) * 2, math.cos(frame / 10) * 2, 0.)
            self.assertFalse(episode.succeeded(point, frame / 10, True))
        self.assertFalse(episode.succeeded((0., 9., 0.), 11., True))
        self.assertTrue(episode.succeeded((0., 12., 0.), 14., True))

    def test_u_shaped_obstacle_is_escaped_using_movement_feedback(self):
        pilot = WalkingPilot(self.terrain)
        x = y = facing = 0.
        for frame in range(1201):
            state = dict(position=dict(x=x, y=y, z=0.), heading=facing, standing=True, in_air=False)
            course, moving, _ = pilot.tick(state, frame / 10)
            facing += max(-.1, min(.1, angle_delta(course, facing)))
            nx, ny = x - math.sin(facing) * .1, y + math.cos(facing) * .1
            if moving:
                # A three-sided enclosure, open toward negative Y.
                if y >= -3 and ((x <= 3 and nx > 3) or (x >= -3 and nx < -3)):
                    nx = x
                if -3 <= nx <= 3 and y <= 6 and ny > 6:
                    ny = y
                x, y = nx, ny
            if y < -5:
                break
        self.assertLess(y, -5)
        self.assertLess(frame / 10, 60)
        self.assertLessEqual(pilot.route_changes, 2)


    def test_ordered_overlap_detects_repeated_route_but_ignores_crossings_and_other_levels(self):
        for backend in (gta_iii, vice_city, san_andreas, gta_iv, gta_v):
            with self.subTest(game=backend.__package__):
                factory = getattr(backend, 'make_terrain', None)
                self.check_ordered_overlap(factory(None) if factory else self.terrain)

    def check_ordered_overlap(self, terrain):
        for kind in ('repeat', 'crossing', 'opposite', 'bridge'):
            pilot = WalkingPilot(terrain)
            pilot.course = pilot.forward_heading = 0.
            for step in range(51):
                pilot.journey_time = pilot.journey_distance = step * 2.
                pilot.repeated_route((0., step * 2., 0.))
            pilot.route_boundary = True
            matches = []
            for step in range(51):
                pilot.journey_time = pilot.journey_distance = 300 + step * 2.
                point = ((step * 2. - 50, 50., 0.) if kind == 'crossing' else
                         (0., 100. - step * 2., 0.) if kind == 'opposite' else
                         (0., step * 2., 10. if kind == 'bridge' else 0.))
                matches.append(pilot.repeated_route(point))
            self.assertEqual(any(matches), kind == 'repeat', kind)

    def test_pause_does_not_count_uncommanded_displacement_as_walked_distance(self):
        pilot = WalkingPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        pilot.replan_if_looping((0., 0., 0.), 0., 0.)
        pilot.replan_if_looping((0., 1., 0.), 0., 1.)
        before = pilot.journey_distance
        pilot.pause(2.)
        pilot.replan_if_looping((0., 10., 0.), 0., 100.)
        self.assertEqual(pilot.journey_distance, before)

    def test_progress_only_walking_replans_on_repeated_routes_but_not_confinement(self):
        for backend in (gta_iv, gta_v):
            with self.subTest(game=backend.__package__):
                pilot = WalkingPilot(backend.make_terrain(None))
                pilot.course = pilot.forward_heading = 0.
                for now in range(61):
                    self.assertFalse(pilot.replan_if_looping((0., 0., 0.), 0., now))
                for step in range(1, 51):
                    pilot.replan_if_looping((0., step * 2., 0.), 0., 60 + step)
                for lap in range(3):
                    start = 111 + lap * 251
                    pilot.pause(start, reset_loop=False)
                    pilot.clear_route_history(reset_loop=False)
                    pilot.journey_time += 200
                    pilot.journey_distance += 200
                    for step in range(51):
                        changed = pilot.replan_if_looping((0., step * 2., 0.), 0., start + step)
                        if changed:
                            break
                    self.assertEqual(changed, lap == 2)
                self.assertEqual(pilot.route_change_reason, 'repeated route')


    def test_shoreline_corner_retires_wet_heading_and_escapes_on_dry_ground(self):
        pilot = WalkingPilot(self.terrain)
        pilot.water_ahead = lambda p, h, now, **kw: p[0] - math.sin(h) * 4 >= 6 or p[1] + math.cos(h) * 4 >= 6
        x = y = 3.
        facing = 0.
        for frame in range(601):
            state = dict(position=dict(x=x, y=y, z=0.), heading=facing, standing=True, in_air=False)
            course, moving, _ = pilot.tick(state, frame / 10)
            facing += max(-.1, min(.1, angle_delta(course, facing)))
            if moving:
                x -= math.sin(facing) * .1
                y += math.cos(facing) * .1
            self.assertLess(x, 6)
            self.assertLess(y, 6)
            if y < -5:
                break
        self.assertLess(y, -5)
        self.assertLessEqual(pilot.route_changes, 2)


    def test_repeated_stopped_ticks_create_only_one_pause_boundary(self):
        movement = self.movement()
        self.tick(movement, 0.)
        movement.pilot.clear_route_history = Mock()
        for frame in range(1, 51):
            self.tick(movement, frame / 10, False)
        movement.pilot.clear_route_history.assert_called_once_with('walking paused')

    def test_stationary_airborne_recovery_jump_keeps_obstacle_cycle_moving(self):
        self.terrain.progress_only = True
        movement = self.movement()
        movement.turn_alignment = GTA_V_TURN_ALIGNMENT
        movement.jump_supported = True
        pilot = movement.pilot
        pilot.course = pilot.forward_heading = 0.
        pilot.recover((0., 0., 0.), 0., 0., 'blocked', can_jump=True)
        episode = pilot.episode
        movement.jump_action = JumpAction('takeoff', 0., (0., 0., 0.), recovery=True)
        self.state.update(in_air=True, standing=False, vertical_speed=-.2)

        for frame in range(40):
            self.state['position']['z'] = .02 if frame % 2 else 0.
            self.tick(movement, frame / 10)
        self.assertEqual(pilot.stalls, 1)
        movement.keys.release.reset_mock()

        self.tick(movement, 4.)
        movement.keys.release.assert_called_once()
        for frame in range(41, 61):
            self.tick(movement, frame / 10)
        movement.keys.turn.assert_called()
        self.assertEqual(pilot.turns, 1)
        self.assertEqual(pilot.stalls, 2)
        self.assertIs(pilot.episode, episode)
        self.assertIsNone(movement.recovery_jump_request)

        self.state['camera_heading'] = pilot.course
        for frame in range(61, 111):
            self.tick(movement, frame / 10)
        self.assertEqual(pilot.turns, 2)
        self.assertEqual(pilot.stalls, 3)

        self.state.update(in_air=False, standing=True, vertical_speed=0.)
        self.tick(movement, 11.1)
        self.assertIsNone(movement.jump_action)
        self.assertIs(pilot.episode, episode)

    def test_stationary_gta_v_ped_turns_without_requesting_another_jump(self):
        self.terrain.progress_only = True
        for airborne in (False, True):
            with self.subTest(airborne=airborne):
                movement = self.movement()
                movement.turn_alignment = GTA_V_TURN_ALIGNMENT
                movement.jump_supported = True
                self.state.update(in_air=airborne, standing=False, vertical_speed=0.)
                for frame in range(41):
                    self.tick(movement, frame / 10)
                self.assertEqual(movement.pilot.stalls, 1)
                self.assertIsNone(movement.recovery_jump_request)
                self.assertTrue(movement.aligning)
                for frame in range(41, 51):
                    self.tick(movement, frame / 10)
                movement.keys.turn.assert_called()
                self.state.update(in_air=False, standing=True)
                self.state['camera_heading'] = movement.pilot.course
                self.tick(movement, 5.1)
                self.assertIn('forward', movement.keys.held)

    def test_descending_recovery_jump_keeps_waiting_for_landing(self):
        movement = self.movement()
        movement.jump_action = JumpAction('takeoff', 0., (0., 0., 20.), recovery=True)
        self.state.update(in_air=True, standing=False, vertical_speed=-.2)
        for frame in range(101):
            self.state['position']['z'] = 20. - frame / 10
            self.tick(movement, frame / 10)
        self.assertEqual(movement.jump_action.phase, 'airborne')
        self.assertEqual(movement.pilot.stalls, 0)
