"""Detect collision sliding independently of speed and preserve normal movement."""

import math
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.fixtures import StateTestCase
from core.controller import JumpAction, Walking
from core.files import NavigationHistory
from core.navigation import Node, PedestrianGraph, RecoveryEpisode, WalkingSpeed, angle_delta
from core.terrain import TerrainNavigator, TerrainProbe, WalkingPilot
from games.gta_v.game import TURN_ALIGNMENT as GTA_V_TURN_ALIGNMENT


class SlidingTests(unittest.TestCase):
    def monitor(self, bearing, facing, speed=1., duration=3.1):
        monitor = WalkingSpeed()
        corrections = []
        for frame in range(round(duration * 10) + 1):
            now = frame / 10
            point = (-math.sin(bearing) * now * speed, math.cos(bearing) * now * speed, 0.)
            if monitor.observe(point, now, facing):
                corrections.append(now)
        return monitor, corrections

    def test_normal_speed_wall_slide_is_detected_in_either_direction(self):
        # Live GTA III: X decreases along a wall, Y remains constant, camera
        # faces 2.283 radians. Speed stays near 1, above the old threshold.
        for travel, facing in ((math.pi / 2, 2.28313944), (-math.pi / 2, -2.28313944)):
            with self.subTest(travel=travel):
                monitor, corrections = self.monitor(travel, facing)
                self.assertEqual(corrections, [3.])
                self.assertTrue(monitor.sliding)
                self.assertGreater(monitor.speed, monitor.threshold)
                self.assertFalse(monitor.normal)

    def test_straight_walking_and_small_drift_are_not_sliding(self):
        for bearing in (0., .1, -.1):
            monitor, corrections = self.monitor(bearing, 0.)
            self.assertEqual(corrections, [])
            self.assertFalse(monitor.sliding)

    def test_live_shallow_wall_slide_is_detected_at_normal_speed(self):
        # Vice City after the first correction: still 18 degrees into a wall,
        # at 1.05 m/s. Both were below the old angle/speed detection thresholds.
        monitor, corrections = self.monitor(-1.717, -2.033, speed=1.05)
        self.assertEqual(corrections, [3.])
        self.assertTrue(monitor.sliding)
        self.assertAlmostEqual(monitor.travel_heading, -1.717)
        self.assertFalse(monitor.normal)

    def test_wall_contact_uses_recent_tangent_instead_of_mixed_approach(self):
        monitor = WalkingSpeed()
        facing, tangent, x, y = -2.569, -1.717, 0., 0.
        for frame in range(31):
            bearing = facing if frame <= 15 else tangent
            x -= math.sin(bearing) * .1
            y += math.cos(bearing) * .1
            corrected = monitor.observe((x, y, 0.), frame / 10, facing)
        self.assertTrue(corrected)
        self.assertTrue(monitor.sliding)
        self.assertAlmostEqual(monitor.travel_heading, tangent)

    def test_wall_following_refines_residual_angle_below_initial_detection_threshold(self):
        pilot = WalkingPilot(SimpleNamespace(sensor=Mock(), enabled=False, water=None))
        pilot.course = pilot.forward_heading = -1.82
        pilot.wall_following = True
        for frame in range(31):
            point = (-math.sin(-1.717) * frame / 10, math.cos(-1.717) * frame / 10, 0.)
            state = dict(position=dict(zip(('x', 'y', 'z'), point)), heading=-1.82,
                         standing=True, in_air=False)
            course, _, _ = pilot.tick(state, frame / 10)
        self.assertEqual(pilot.sliding_turns, 1)
        self.assertAlmostEqual(course, -1.717)

    def test_slow_forward_motion_still_uses_speed_detection(self):
        monitor, corrections = self.monitor(0., 0., speed=.3)
        self.assertEqual(corrections, [3.])
        self.assertFalse(monitor.sliding)

    def test_steady_slower_pace_replaces_fast_baseline_without_turning(self):
        monitor, corrections = self.monitor(0., 0., speed=2.42, duration=6.)
        self.assertEqual(corrections, [])
        self.assertAlmostEqual(monitor.expected, 2.42)
        monitor.pause()

        for frame in range(601):
            elapsed = frame / 10
            self.assertIsNone(monitor.motion((0., 1.1 * elapsed, 0.), 7 + elapsed, 0., commanded=True))
        self.assertAlmostEqual(monitor.expected, 1.1)

        monitor.pause()
        for frame in range(24):
            elapsed = frame / 8
            self.assertIsNone(monitor.motion((0., .3 * elapsed, 0.), 68 + elapsed, 0., commanded=True))
        self.assertEqual(monitor.motion((0., .9, 0.), 71., 0., commanded=True), 'slow')

    def test_stall_remains_a_stall_and_sliding_has_a_cooldown(self):
        monitor, corrections = self.monitor(math.pi / 2, 0., speed=0.)
        self.assertEqual(corrections, [])
        monitor, corrections = self.monitor(math.pi / 2, 0., duration=12.)
        self.assertEqual(len(corrections), 3)
        self.assertEqual(corrections[0], 3.)
        self.assertTrue(all(4 <= b - a <= 4.2 for a, b in zip(corrections, corrections[1:])))

    def test_pause_turn_teleport_and_short_slide_do_not_trigger(self):
        for kind in ('pause', 'turn', 'teleport', 'brief'):
            monitor = WalkingSpeed()
            corrections = []
            for frame in range(61):
                now = frame / 10
                point = (-now, 0., 0.)
                heading = 0.
                if kind == 'pause' and frame % 20 == 0:
                    monitor.pause()
                elif kind == 'turn':
                    heading = now
                elif kind == 'teleport':
                    point = (-frame * 50, 0., 0.)
                elif kind == 'brief':
                    point = (0., now, 0.) if now < 5.5 else (-(now - 5.5), 5.5, 0.)
                corrections.append(monitor.observe(point, now, heading))
            self.assertFalse(any(corrections), kind)

    def test_pilot_turns_toward_actual_travel_without_requesting_jump(self):
        for facing in (2.28313944, -2.28313944):
            terrain = SimpleNamespace(sensor=Mock(), enabled=False, water=None)
            pilot = WalkingPilot(terrain)
            state = dict(position=dict(x=0., y=0., z=16.1682),
                         heading=facing, camera_heading=facing, standing=True, in_air=False)
            sign = 1 if facing > 0 else -1
            for frame in range(31):
                now = frame / 10
                state['position']['x'] = -sign * now
                course, moving, status = pilot.tick(state, now, can_jump=True)
            self.assertEqual(pilot.sliding_turns, 1)
            self.assertIn('sliding', status)
            self.assertTrue(moving)
            self.assertFalse(pilot.request_jump)
            self.assertAlmostEqual(angle_delta(course, sign * math.pi / 2), 0.)
            self.assertTrue(pilot.wall_following)

    def test_wall_alignment_recovers_speed_and_holds_until_original_corridor_is_clear(self):
        for sign in (-1, 1):
            terrain = SimpleNamespace(sensor=Mock(), enabled=True, water=None,
                ground=lambda x, y, z, now, **kw: (x, y, z),
                corridor=lambda start, end, now, **kw: abs(start[0]) > 10)
            pilot = WalkingPilot(terrain)
            tangent = sign * math.pi / 2
            original = tangent + sign * .4
            facing, x = original, 0.
            speeds, restored = [], False
            for frame in range(151):
                # An angled push loses its component into the wall. Aligning
                # with the wall restores the full 1 m/s walking speed.
                speed = max(0., math.cos(angle_delta(facing, tangent)))
                x -= sign * speed / 10
                state = dict(position=dict(x=x, y=0., z=0.), heading=facing,
                             camera_heading=facing, standing=True, in_air=False)
                course, moving, _ = pilot.tick(state, frame / 10, can_jump=True)
                self.assertTrue(moving)
                self.assertFalse(pilot.request_jump)
                if pilot.wall_following:
                    self.assertAlmostEqual(angle_delta(course, tangent), 0.)
                    if pilot.walking_speed.speed is not None and frame > 70:
                        speeds.append(pilot.walking_speed.speed)
                if pilot.sliding_turns and not pilot.wall_following:
                    self.assertGreater(abs(x), 10)
                    self.assertAlmostEqual(angle_delta(course, original), 0.)
                    restored = True
                    break
                facing = course
            self.assertTrue(speeds)
            self.assertTrue(all(abs(speed - 1.) < .01 for speed in speeds))
            self.assertTrue(restored)
            self.assertEqual(pilot.sliding_turns, 1)

    def test_wall_alignment_waits_for_normal_speed_before_restoring_course(self):
        pilot = WalkingPilot(SimpleNamespace(sensor=Mock(), enabled=False, water=None))
        pilot.course, pilot.forward_heading = math.pi / 2, 2.28313944
        pilot.wall_following = True
        pilot.distance_since_recovery = 10.
        pilot.can_resume_forward = Mock(return_value=True)
        for frame in range(41):
            state = dict(position=dict(x=-frame * .07, y=0., z=0.), heading=math.pi / 2,
                         standing=True, in_air=False)
            course, _, _ = pilot.tick(state, frame / 10)
        self.assertTrue(pilot.wall_following)
        self.assertAlmostEqual(course, math.pi / 2)
        pilot.can_resume_forward.assert_not_called()

    def test_airborne_or_non_swimmer_water_motion_does_not_trigger_sliding(self):
        for flag in ('in_air', 'in_water'):
            pilot = WalkingPilot(SimpleNamespace(sensor=Mock(), enabled=False, water=None))
            state = dict(position=dict(x=0., y=0., z=1.), heading=0.,
                         camera_heading=0., standing=True, in_air=False, in_water=False)
            state[flag] = True
            for frame in range(61):
                state['position']['x'] = frame / 10
                pilot.tick(state, frame / 10)
            self.assertEqual(pilot.sliding_turns, 0)


class ExplorationTests(StateTestCase):
    def setUp(self):
        self.terrain = SimpleNamespace(sensor=Mock(), enabled=False, water=None, reset=Mock())
        self.state = dict(ready=True, foreground=True, paused=False, controls_disabled=False,
                          in_vehicle=False, health=100, player_state=0, ped_state=1,
                          standing=True, in_air=False, interior=0, heading=0., camera_heading=0.,
                          position=dict(x=0., y=0., z=0.))

    def test_local_loop_requires_repeated_matching_returns_and_two_minutes(self):
        pilot = WalkingPilot(self.terrain)
        for when in range(0, 120, 2):
            pilot.confirm_loop('water', (0., 0., 0.), (when // 2 % 12) * math.pi / 6, when)
            self.assertFalse(pilot.loop_respawn)
        pilot.confirm_loop('water', (0., 0., 0.), 0., 120)
        self.assertTrue(pilot.loop_respawn)

    def test_confinement_without_repeated_failures_never_requests_respawn(self):
        pilot = WalkingPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        for frame in range(601):
            pilot.replan_if_looping((0., 0., 0.), 0., frame / 2)
        self.assertFalse(pilot.loop_respawn)

    def test_progress_resets_local_loop_evidence_even_if_he_returns_later(self):
        pilot = WalkingPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        for when in range(0, 120, 2):
            pilot.replan_if_looping((0., 0., 0.), 0., when)
            pilot.confirm_loop('water', (0., 0., 0.), 0., when)
        pilot.replan_if_looping((61., 0., 0.), 0., 119)
        pilot.confirm_loop('water', (0., 0., 0.), 0., 120)
        self.assertFalse(pilot.loop_respawn)
        self.assertEqual(len(pilot.loop_failures), 1)

    def test_full_water_recovery_cycle_eventually_confirms_the_stationary_loop(self):
        pilot = WalkingPilot(self.terrain)
        pilot.water_ahead = Mock(return_value=True)
        facing = 0.
        for frame in range(1801):
            self.state['heading'] = self.state['camera_heading'] = facing
            course, _, _ = pilot.tick(self.state, frame / 10)
            facing += max(-.1, min(.1, angle_delta(course, facing)))
            if pilot.loop_respawn:
                self.assertGreaterEqual(frame / 10, 120)
                break
        self.assertTrue(pilot.loop_respawn)

    def test_similar_failures_without_matching_heading_are_not_a_confirmed_loop(self):
        pilot = WalkingPilot(self.terrain)
        for when in range(0, 121, 10):
            pilot.confirm_loop('recovery', (0., 0., 0.), when / 120 * math.pi, when)
        self.assertFalse(pilot.loop_respawn)

    def test_shoreline_shuttle_survives_brief_automatic_recovery(self):
        pilot = WalkingPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        for frame in range(321):
            when = frame / 2
            phase = when % 80
            x = 0. if phase < 20 else (phase - 20) * 2 if phase < 40 else 40. if phase < 60 else (80 - phase) * 2
            position = (x, 0., 0.)
            if when in (35, 75, 115, 155):
                pilot.pause(when, reset_loop=False)
                pilot.clear_route_history('jump completed', reset_loop=False)
            pilot.replan_if_looping(position, 0., when)
            if when % 2 == 0 and (phase < 20 or 40 <= phase < 60):
                pilot.confirm_loop('water', position, (phase % 40) * math.pi / 8, when)
            if when < 120:
                self.assertFalse(pilot.loop_respawn)
        self.assertTrue(pilot.loop_respawn)

    def test_airborne_recovery_keeps_evidence_but_a_real_pause_discards_it(self):
        pilot = WalkingPilot(self.terrain)
        pilot.confirm_loop('water', (0., 0., 0.), 0., 0.)
        pilot.tick(dict(self.state, standing=False, in_air=True), 1.)
        self.assertEqual(len(pilot.loop_failures), 1)
        with patch('core.controller.Keys'):
            movement = Walking()
        movement.pilot = pilot
        movement.pause(2., reset_loop=False)
        self.assertEqual(len(pilot.loop_failures), 1)
        movement.pause(3.)
        self.assertFalse(pilot.loop_failures)

    def test_recorded_shoreline_loop_allows_small_drift_between_failed_turns(self):
        # Sampled GTA III shoreline trace. These older events stored the target
        # bearing; headings below undo the normal 30-degree avoidance turn.
        trace = [
            (0.0, (-648.4581, -239.8175, 2.8936), -.265311),
            (2.062, (-648.4581, -239.8175, 2.8936), -.647547),
            (4.049, (-648.4581, -239.8175, 2.8936), 3.399881),
            (10.352, (-648.4581, -239.8175, 2.8936), 3.066484),
            (12.452, (-648.4581, -239.8175, 2.8936), 2.659812),
            (14.562, (-648.4581, -239.8175, 2.8936), 2.256631),
            (16.554, (-648.4581, -239.8175, 2.8936), 1.853451),
            (18.716, (-648.4581, -239.8175, 2.8936), 1.431075),
            (20.726, (-648.4581, -239.8175, 2.8936), 1.031390),
            (33.010, (-655.1349, -228.6433, 4.0543), .532221),
            (39.077, (-655.5890, -222.7972, 2.4967), .033055),
            (41.111, (-655.5943, -222.6233, 2.4672), -.364889),
            (43.257, (-655.5943, -222.6233, 2.4672), -.789013),
            (54.747, (-654.9196, -224.8910, 2.1944), -2.907873),
            (86.802, (-654.6313, -224.8340, 1.8694), -2.927175),
            (126.179, (-656.6237, -221.8173, 3.4228), -3.075652),
        ]
        pilot = WalkingPilot(self.terrain)
        for when, position, heading in trace[:-1]:
            pilot.confirm_loop('water', position, heading, when)
            self.assertFalse(pilot.loop_respawn)
        when, position, heading = trace[-1]
        pilot.confirm_loop('water', position, heading, when)
        self.assertTrue(pilot.loop_respawn)

    def test_slow_progress_past_water_does_not_count_as_repeated_returns(self):
        pilot = WalkingPilot(self.terrain)
        for step in range(20):
            pilot.confirm_loop('water', (step * 2.5, 0., 0.), 0., step * 10.)
            self.assertFalse(pilot.loop_respawn)

    def test_route_loop_needs_three_separate_matching_confirmations(self):
        pilot = WalkingPilot(self.terrain)
        for when in (0, 60):
            pilot.confirm_loop('route', (0., 0., 0.), 0., when)
            self.assertFalse(pilot.loop_respawn)
        pilot.confirm_loop('route', (0., 0., 0.), 0., 120)
        self.assertTrue(pilot.loop_respawn)
        for kind in ('position', 'height', 'heading'):
            pilot.reset_loop_confirmation()
            for when in (0, 60, 120):
                position = (when if kind == 'position' else 0., 0., when if kind == 'height' else 0.)
                pilot.confirm_loop('route', position, when / 60 if kind == 'heading' else 0., when)
            self.assertFalse(pilot.loop_respawn, kind)

    def test_pause_manual_steering_and_teleport_discard_loop_confirmation(self):
        for action in ('pause', 'manual', 'teleport'):
            pilot = WalkingPilot(self.terrain)
            for when in range(0, 121, 10):
                pilot.confirm_loop('water', (0., 0., 0.), 0., when)
            self.assertTrue(pilot.loop_respawn)
            if action == 'pause':
                pilot.pause(121)
            elif action == 'teleport':
                pilot.relocate((100., 0., 0.), 0.)
            else:
                with patch('core.controller.Keys'):
                    movement = Walking()
                movement.pilot = pilot
                movement.mode = 'explore'
                self.assertTrue(movement.steer('left', 'explore', self.state))
            self.assertFalse(pilot.loop_respawn, action)
            self.assertFalse(pilot.loop_failures, action)
            self.assertFalse(pilot.loop_routes, action)

    def test_new_course_favors_facing_even_when_the_old_course_points_behind(self):
        for facing in (0., math.pi / 2, math.pi):
            pilot = WalkingPilot(self.terrain)
            pilot.course = pilot.forward_heading = 0.
            pilot.repeated_route = Mock(return_value=True)
            self.assertTrue(pilot.replan_if_looping((0., 0., 0.), facing, 0))
            self.assertLessEqual(abs(angle_delta(pilot.course, facing)), math.pi / 2)

    def test_confinement_keeps_small_turn_when_nearby_headings_are_exhausted(self):
        pilot = WalkingPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        for step in range(121):
            changed = pilot.replan_if_looping((0., 0., 0.), 0., step / 2)
        self.assertTrue(changed)
        self.assertGreater(abs(pilot.course), .1)
        self.assertTrue(20 <= abs(math.degrees(pilot.course)) <= 40)
        pilot.abandoned_courses.extend(((0., 0., 0.), step * math.pi / 6, pilot.journey_time)
                                       for step in range(-3, 4))
        pilot.repeated_route = Mock(return_value=True)
        self.assertTrue(pilot.replan_if_looping((0., 0., 0.), 0., 61))
        self.assertTrue(20 <= abs(math.degrees(pilot.course)) <= 40)

    @patch('core.terrain.random.uniform', return_value=math.radians(39))
    def test_route_novelty_does_not_force_a_large_turn(self, draw):
        pilot = WalkingPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        pilot.repeated_route = Mock(return_value=True)
        # Dense history on the left used to outweigh the much smaller turn.
        pilot.route_history.extend((0., (-4., 2., 0.), 0., None) for _ in range(100))
        self.assertTrue(pilot.replan_if_looping((0., 0., 0.), 0., 0.))
        self.assertAlmostEqual(abs(angle_delta(pilot.course, 0.)), math.radians(39))
        draw.assert_called_once_with(math.radians(20), math.radians(40))

    def test_detour_does_not_restore_old_heading_after_jump(self):
        for facing in (.7402316312, -.7402316312):
            pilot = WalkingPilot(self.terrain)
            pilot.course = facing
            pilot.forward_heading = math.copysign(2.9519926059, facing)
            pilot.phase = 'detouring'
            pilot.episode = RecoveryEpisode((0., 0., 0.), pilot.forward_heading, 0.)
            pilot.can_resume_forward = Mock(return_value=True)
            pilot.water_ahead = Mock(return_value=False)
            # Reproduce landing with enough displacement to resume the old
            # course, before a new ground-speed window has accumulated.
            for frame in range(42):
                distance = 4. + frame / 10
                state = dict(position=dict(x=-math.sin(facing) * distance,
                    y=math.cos(facing) * distance, z=0.), heading=facing,
                    standing=True, in_air=False)
                course, moving, _ = pilot.tick(state, frame / 10)
                self.assertAlmostEqual(course, facing)
                self.assertTrue(moving)
            self.assertAlmostEqual(pilot.forward_heading, facing)
            pilot.can_resume_forward.assert_not_called()

    def test_pending_terrain_keeps_walking_and_confirmed_water_turns_before_moving(self):
        pilot = WalkingPilot(self.terrain)
        pilot.water_ahead = Mock(return_value=None)
        self.assertTrue(pilot.tick(self.state, 0)[1])
        pilot.water_ahead.return_value = True
        course, moving, _ = pilot.tick(self.state, 1)
        self.assertFalse(moving)
        self.state['heading'] = self.state['camera_heading'] = course
        pilot.water_ahead.return_value = False
        self.assertTrue(pilot.tick(self.state, 2)[1])

    def test_water_keeps_gentle_turn_independent_of_random_stall_recovery(self):
        for facing in (0., 1., -2., math.pi):
            pilot = WalkingPilot(self.terrain)
            self.state['heading'] = self.state['camera_heading'] = facing
            pilot.water_ahead = Mock(return_value=False)
            pilot.tick(self.state, 0)
            for frame in range(1, 32):
                stall_course, _, _ = pilot.tick(self.state, frame / 10)
            pilot.reset()
            pilot.water_ahead = Mock(return_value=True)
            water_course, moving, _ = pilot.tick(self.state, 4)
            self.assertTrue(-40 <= math.degrees(angle_delta(water_course, facing)) <= -20)
            self.assertTrue(20 <= abs(math.degrees(angle_delta(stall_course, facing))) <= 40)
            self.assertFalse(moving)
            self.assertFalse(pilot.request_jump)

    def test_recovery_draws_a_new_angle_and_switches_sides_if_still_blocked(self):
        pilot = WalkingPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        with (patch('core.terrain.random.choice', return_value=-1) as choose,
              patch('core.terrain.random.uniform', side_effect=map(math.radians, (21, 38))) as draw):
            for now, expected in ((0., 0), (4., -21), (8., 38)):
                pilot.journey_time = now
                pilot.recover((0., 0., 0.), 0., now, 'blocked', can_jump=True)
                self.assertAlmostEqual(math.degrees(pilot.course), expected)
            choose.assert_called_once_with((-1, 1))
            self.assertEqual(draw.call_count, 2)

    def test_measured_wall_slide_overrides_random_recovery_side(self):
        for side in (-1, 1):
            pilot = WalkingPilot(self.terrain)
            pilot.course = pilot.forward_heading = 0.
            with (patch('core.terrain.random.choice', return_value=-side) as choose,
                  patch('core.terrain.random.uniform', return_value=math.radians(25)) as draw):
                pilot.recover((0., 0., 0.), 0., 0., 'blocked', can_jump=False)
                pilot.walking_speed.travel_heading = side * .4
                pilot.recover((0., 0., 0.), 0., 4., 'sliding', can_jump=False)
                self.assertAlmostEqual(pilot.course, side * .4)
                self.assertEqual(pilot.episode.side, side)
                choose.assert_called_once()
                draw.assert_called_once()
                pilot.recover((0., 0., 0.), 0., 8., 'blocked', can_jump=False)
                self.assertAlmostEqual(pilot.course, side * math.radians(25))

    def test_water_detour_retires_the_original_wet_course(self):
        pilot = WalkingPilot(self.terrain)
        pilot.water_ahead = Mock(return_value=True)
        course, moving, _ = pilot.tick(self.state, 0)
        self.assertFalse(moving)
        self.state['heading'] = self.state['camera_heading'] = course
        pilot.water_ahead.return_value = False
        pilot.tick(self.state, 1)
        self.assertEqual(pilot.forward_heading, course)
        pilot.can_resume_forward = Mock(return_value=True)
        for step in range(2, 10):
            self.state['position']['x'] = -math.sin(course) * step
            self.state['position']['y'] = math.cos(course) * step
            pilot.tick(self.state, step)
        self.assertEqual(pilot.course, course)

    def test_confirmed_water_stops_walking_even_during_turn_cooldown(self):
        pilot = WalkingPilot(self.terrain)
        pilot.water_ahead = Mock(return_value=True)
        course, _, _ = pilot.tick(self.state, 0)
        self.state['heading'] = self.state['camera_heading'] = course
        pilot.water_ahead.return_value = False
        self.assertTrue(pilot.tick(self.state, .5)[1])
        pilot.water_ahead.return_value = True
        self.assertFalse(pilot.tick(self.state, 1)[1])

    def test_repeated_water_encounters_keep_short_turn_until_retreat_is_verified(self):
        pilot = WalkingPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        pilot.journey.extend((t, (0., float(t) - 12, 0.), float(t)) for t in range(13))
        for now, facing in ((12, 0.), (22, math.pi / 2), (32, math.pi)):
            pilot.avoid_water((0., 0., 0.), facing, now)
        self.assertEqual(pilot.route_change_reason, 'repeated water avoidance')
        self.assertTrue(20 <= abs(math.degrees(angle_delta(pilot.course, math.pi))) <= 40)
        self.assertTrue(pilot.water_turn)
        self.assertEqual(pilot.route_changes, 1)

    def test_separated_water_encounters_do_not_count_as_local_loop(self):
        for kind in ('time', 'distance', 'height'):
            pilot = WalkingPilot(self.terrain)
            for step in range(3):
                position = (step * 40. if kind == 'distance' else 0., 0.,
                            step * 5. if kind == 'height' else 0.)
                pilot.avoid_water(position, 0., step * (100 if kind == 'time' else 10))
            self.assertEqual(pilot.route_changes, 0, kind)

    def test_shoreline_escape_prefers_small_dry_turn_over_unvisited_retreat(self):
        pilot = WalkingPilot(self.terrain)
        pilot.terrain.enabled = True
        pilot.course = pilot.forward_heading = 0.
        # The approach lies behind; the nearby dry exit has already been walked.
        pilot.journey.extend((t, (0., float(t) - 12, 0.), float(t)) for t in range(13))
        with patch('core.terrain.random.uniform', return_value=math.radians(35)):
            for now in (0., 10., 20.):
                pilot.avoid_water((0., 0., 0.), 0., now)
        pilot.corridor_clear = lambda probe, now, length: abs(angle_delta(probe.heading, 0.)) >= math.pi / 6 - 1e-6
        pilot.dry_escape((0., 0., 0.), 20.)
        self.assertAlmostEqual(abs(angle_delta(pilot.course, 0.)), math.radians(35))

    def test_waiting_for_water_checks_does_not_freeze_confinement_timer(self):
        pilot = WalkingPilot(self.terrain)
        pilot.water_ahead = Mock(return_value=True)
        pilot.tick(self.state, 0)
        pilot.water_ahead.return_value = None
        for step in range(1, 123):
            self.state['heading'] = self.state['camera_heading'] = pilot.course
            self.assertFalse(pilot.tick(self.state, step / 2)[1])
        self.assertGreaterEqual(pilot.route_changes, 1)
        self.assertEqual(pilot.route_change_reason, 'confined for 60 seconds')

    def test_water_probe_discards_results_for_an_old_heading(self):
        sensor = Mock(enabled=True)
        sensor.ray.return_value = None
        terrain = TerrainNavigator(sensor, water=SimpleNamespace(level=Mock(return_value=0.)))
        pilot = WalkingPilot(terrain)
        pilot.water_ahead((0., 0., 2.), 0., 0.)
        pilot.water_ahead((0., 0., 2.), math.pi / 2, .1)
        origin = sensor.ray.call_args.args[0]
        self.assertAlmostEqual(origin[0], -4.)
        self.assertAlmostEqual(origin[1], 0.)

    def test_explore_manual_commands_match_free_mode_while_stopped(self):
        for direction in ('left', 'right', 'forward', 'back'):
            outputs = []
            for mode in ('free', 'explore'):
                with patch('core.controller.Keys'):
                    movement = Walking()
                movement.terrain = self.terrain
                with patch('core.controller.time.monotonic', return_value=0):
                    self.assertTrue(movement.steer(direction, mode, self.state, 10))
                for step in range(60):
                    with patch('core.controller.time.monotonic', return_value=step / 60):
                        movement.tick(self.state, False, mode)
                outputs.append((movement.keys.turn.call_args_list, movement.keys.set.call_args_list))
            self.assertEqual(outputs[0], outputs[1], direction)

    def test_deviation_and_death_discard_old_courses(self):
        with patch('core.controller.Keys'):
            movement = Walking()
        movement.terrain = self.terrain
        movement.tick(self.state, True, 'explore')
        movement.explore_manual_origin = dict(self.state['position'])
        self.state['camera_heading'] = self.state['heading'] = 1.
        movement.tick(self.state, False, 'explore')
        self.assertEqual(movement.pilot.course, 1.)
        self.state['health'] = 0
        movement.tick(self.state, True, 'explore')
        self.assertIsNone(movement.pilot.course)
        self.state.update(health=100, heading=2., camera_heading=2.)
        movement.tick(self.state, True, 'explore')
        self.assertEqual(movement.pilot.course, 2.)


class RecoveryTests(StateTestCase):
    """Deterministic feedback replays for the shared movement policy."""

    setUp = ExplorationTests.setUp

    def movement(self, mode='explore'):
        graph = PedestrianGraph([Node((0, 0), (0., 0., 0.), (((0, 1), False),)),
                                 Node((0, 1), (0., 20., 0.), (((0, 0), False),))])
        with patch('core.controller.Keys'):
            movement = Walking(graph)
        movement.terrain = self.terrain
        movement.set_mode(mode)
        movement.pilot = WalkingPilot(self.terrain)
        movement.pilot.water_ahead = Mock(return_value=False)
        return movement

    def tick(self, movement, now, enabled=True):
        with patch('core.controller.time.monotonic', return_value=now):
            return movement.tick(self.state, enabled, movement.mode)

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
        self.assertEqual(pilot.attempts, 1)
        self.assertEqual(pilot.phase, 'detouring')
        self.assertEqual(movement.jump_action.phase, 'back')
        phases = set()
        backed_up = False
        for frame in range(39, 601):
            self.tick(movement, frame / 10)
            phases.add(movement.jump_action.phase if movement.jump_action else pilot.phase)
            backed_up = backed_up or movement.turn_backoff is not None
            if movement.recovery_jump_request:
                movement.jump_feedback(movement.recovery_jump_request['id'], 'failed')
            if pilot.route_changes:
                break
        self.assertIn('takeoff', phases)
        self.assertTrue(backed_up)
        self.assertGreaterEqual(len(movement.jump_sites), 2)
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
        mode = 'explore'
        movement = self.movement(mode)
        movement.pilot.course = movement.pilot.forward_heading = 1.5
        for frame in range(51):
            self.tick(movement, frame / 10)
        self.assertEqual(movement.pilot.stalls, 0, mode)
        self.assertIsNone(movement.jump_action)
        for frame in range(51, 151):
            self.tick(movement, frame / 10, False)
        self.assertEqual(movement.pilot.stalls, 0, mode)
        self.state['heading'] = self.state['camera_heading'] = 0.

    def test_stationary_alignment_repeats_jump_short_turn_and_back_up_cycle(self):
        mode = 'explore'
        movement = self.movement(mode)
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
                if pilot.attempts == 1 and len(movement.jump_sites) < 5:
                    self.assertEqual(movement.jump_action.phase, 'back')
                elif pilot.attempts == 2:
                    self.assertIsNone(movement.jump_action)
                    self.assertIsNone(movement.turn_backoff)
            if movement.turn_backoff is not None:
                backed_up = True
                self.assertEqual(pilot.attempts, 3, mode)
                self.assertIsNone(movement.jump_action)
                self.assertIn('back', movement.keys.set.call_args.args[0])
            if movement.recovery_jump_request:
                movement.jump_feedback(movement.recovery_jump_request['id'], 'failed')
            if pilot.route_changes:
                break
        self.assertGreater(pilot.stalls, 0, mode)
        self.assertEqual(attempts[:6], [1, 2, 3, 1, 2, 3], mode)
        self.assertTrue(backed_up, mode)
        self.assertIn('back', phases, mode)
        self.assertGreaterEqual(len(movement.jump_sites), 2, mode)
        self.assertLessEqual(len(movement.jump_sites), 5, mode)
        self.assertNotEqual(pilot.route_change_reason, 'repeated wall failures', mode)
        self.assertFalse(pilot.loop_respawn, mode)

    def test_back_up_turn_stops_at_water_or_displacement_and_cancels_on_pause(self):
        for kind in ('water', 'distance', 'timeout', 'pause', 'manual'):
            movement = self.movement()
            movement.pilot.course = movement.pilot.forward_heading = 1.
            movement.turn_backoff = (0., (0., 0., 0.))
            if kind == 'water':
                movement.pilot.water_ahead.return_value = True
            elif kind == 'distance':
                self.state['position']['x'] = 2.
            elif kind == 'pause':
                movement.pause(.1)
            elif kind == 'manual':
                movement.steer('left', 'explore', self.state)
            if kind not in ('pause', 'manual'):
                self.assertIsNone(movement.back_up_and_turn(self.state, 3. if kind == 'timeout' else .1))
            self.assertIsNone(movement.turn_backoff, kind)
            self.state['position']['x'] = 0.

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
        self.assertEqual(jumps, [2, 5])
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
        self.assertEqual(episode.cycle_at, 0.)
        self.assertAlmostEqual(pilot.course, -.8)
        self.assertTrue(pilot.wall_following)
        self.assertFalse(pilot.request_jump)
        pilot.journey_time = 8.
        pilot.recover((0., 1., 0.), -.8, 8., 'blocked', can_jump=True)
        self.assertEqual(pilot.attempts, 2)
        self.assertFalse(pilot.request_jump)

    def test_old_episode_does_not_turn_wall_alignment_into_a_failed_route(self):
        pilot = WalkingPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        episode = RecoveryEpisode((0., 0., 0.), 0., 0., attempts=1, cycle_at=96.)
        pilot.episode = episode
        pilot.journey_time = 100.
        pilot.walking_speed.travel_heading = -.8
        pilot.recover((0., 1., 0.), -.5, 100., 'sliding', can_jump=True)
        self.assertIs(pilot.episode, episode)
        self.assertEqual(pilot.attempts, 1)
        self.assertEqual(pilot.route_changes, 0)
        self.assertAlmostEqual(pilot.course, -.8)

    def test_recovery_cycle_timeout_keeps_episode_and_loop_evidence(self):
        for elapsed, expected in ((11., 3), (12., 1)):
            pilot = WalkingPilot(self.terrain)
            pilot.course = pilot.forward_heading = 0.
            episode = RecoveryEpisode((0., 0., 0.), 0., 0., attempts=2, cycle_at=0.)
            pilot.episode = episode
            pilot.loop_failures.append((0., (0., 0., 0.), 0.))
            pilot.journey_time = elapsed
            pilot.recover((0., 0., 0.), 0., elapsed, 'blocked', can_jump=True)
            self.assertEqual(pilot.attempts, expected)
            self.assertIs(pilot.episode, episode)
            self.assertEqual(pilot.journey_time, elapsed)
            self.assertEqual(len(pilot.loop_failures), 1)

    def test_alignment_progress_and_observation_gaps_reset_stationary_timer(self):
        for kind in ('movement', 'pause', 'gap', 'teleport'):
            pilot = WalkingPilot(self.terrain)
            pilot.course = pilot.forward_heading = 1.5
            for frame in range(101):
                now = frame / 10
                if kind == 'movement':
                    self.state['position']['x'] = now
                elif kind == 'pause' and frame % 40 == 0:
                    pilot.pause(now)
                elif kind == 'gap':
                    now += frame // 40 * 2
                elif kind == 'teleport' and frame % 40 == 0:
                    self.state['position']['x'] += 30
                pilot.tick(self.state, now, commanded=False)
            self.assertEqual(pilot.stalls, 0, kind)
            self.state['position'] = dict(x=0., y=0., z=0.)

    def test_exploration_retries_jumps_after_backing_up(self):
        mode = 'explore'
        movement = self.movement(mode)
        movement.jump_supported = True
        phases = set()
        failed_jump = False
        for frame in range(401):
            if movement.pilot.course is not None:
                self.state['heading'] = self.state['camera_heading'] = movement.pilot.course
            self.tick(movement, frame / 10)
            phases.add(movement.jump_action.phase if movement.jump_action else movement.pilot.phase)
            if movement.recovery_jump_request:
                movement.jump_feedback(movement.recovery_jump_request['id'], 'failed')
                failed_jump = True
            if movement.pilot.route_changes:
                break
        self.assertIn('detouring', phases, mode)
        self.assertIn('back', phases, mode)
        self.assertTrue(failed_jump, mode)
        self.assertEqual(movement.pilot.route_changes, 0, mode)
        self.assertGreaterEqual(len(movement.jump_sites), 2, mode)
        self.assertLessEqual(len(movement.jump_sites), 5, mode)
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
        self.tick(movement, 4.9)
        self.assertIsNone(movement.jump_action)
        self.assertIs(movement.pilot.episode, episode)
        self.assertEqual(movement.pilot.stalls, 0)
        self.assertEqual(episode.attempts, 0)

    def test_recovery_jump_landing_allows_short_turn_on_next_stall(self):
        movement = self.movement()
        movement.jump_supported = True
        pilot = movement.pilot
        pilot.course = pilot.forward_heading = 0.
        pilot.recover((0., 0., 0.), 0., 0., 'blocked', can_jump=True)
        movement.jump_action = JumpAction('grace', 0., (0., 0., 0.), recovery=True)
        for frame in range(31, 81):
            self.tick(movement, frame / 10)
            if pilot.stalls == 2:
                break
        self.assertEqual(pilot.attempts, 2)
        self.assertIsNone(movement.jump_action)
        self.assertTrue(20 <= abs(math.degrees(pilot.course)) <= 40)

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

    def test_descending_recovery_jump_keeps_waiting_for_landing(self):
        movement = self.movement()
        movement.jump_action = JumpAction('takeoff', 0., (0., 0., 20.), recovery=True)
        self.state.update(in_air=True, standing=False, vertical_speed=-.2)
        for frame in range(101):
            self.state['position']['z'] = 20. - frame / 10
            self.tick(movement, frame / 10)
        self.assertEqual(movement.jump_action.phase, 'airborne')
        self.assertEqual(movement.pilot.stalls, 0)

    def test_stationary_unsupported_state_becomes_remembered_terrain(self):
        mode = 'explore'
        movement = self.movement(mode)
        self.state.update(standing=False, in_air=False, vertical_speed=-.0002)
        movement.jump_action = JumpAction('settling', 0., (0., 0., 0.))
        for frame in range(42):
            self.tick(movement, frame / 10)
        self.assertIsNone(movement.jump_action, mode)
        self.assertEqual(list(movement.pilot.hazards), [(0., 0., 0.)], mode)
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

    def test_jump_budget_is_preserved_across_mode_switches(self):
        movement = self.movement()
        movement.jump_supported = True
        movement.jump_sites.extend(((0., 0., 0.), float(i)) for i in range(5))
        movement.set_mode('free')
        movement.set_mode('explore')
        movement.pilot.water_ahead = Mock(return_value=False)
        for frame in range(301):
            if movement.pilot.course is not None:
                self.state['heading'] = self.state['camera_heading'] = movement.pilot.course
            self.tick(movement, 5 + frame / 10)
        self.assertIsNone(movement.jump_action)
        self.assertEqual(len(movement.jump_sites), 5)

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
            self.assertFalse(movement.jump_sites, phase)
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
        for kind in ('repeat', 'crossing', 'opposite', 'bridge'):
            pilot = WalkingPilot(self.terrain)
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
