"""Detect collision sliding independently of speed and preserve normal movement."""

import math
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.fixtures import StateTestCase
from grand_theft_walk.core.controller import Walking
from grand_theft_walk.core.navigation import RecoveryEpisode, WalkingSpeed, angle_delta
from grand_theft_walk.core.terrain import TerrainNavigator, WalkingPilot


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

    def test_blocked_movement_triggers_after_two_seconds(self):
        for forward_only in (False, True):
            with self.subTest(forward_only=forward_only):
                monitor = WalkingSpeed(forward_only=forward_only)
                point = (0., 0., 0.)
                for step in range(8):
                    self.assertIsNone(monitor.motion(point, step / 4, 0., commanded=True))
                self.assertEqual(monitor.motion(point, 2., 0., commanded=True), 'blocked')
                # Progress starts a fresh timer before another recovery attempt.
                point = (0., 1., 0.)
                for step in range(9, 17):
                    self.assertIsNone(monitor.motion(point, step / 4, 0., commanded=True))
                self.assertEqual(monitor.motion(point, 4.25, 0., commanded=True), 'blocked')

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

    def test_local_loop_requires_repeated_matching_returns_and_one_minute(self):
        pilot = WalkingPilot(self.terrain)
        for when in range(0, 60, 2):
            pilot.confirm_loop('water', (0., 0., 0.), (when // 2 % 10) * math.pi / 5, when)
            self.assertFalse(pilot.loop_respawn)
        pilot.confirm_loop('water', (0., 0., 0.), 0., 60)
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
        for when in range(0, 60, 2):
            pilot.replan_if_looping((0., 0., 0.), 0., when)
            pilot.confirm_loop('water', (0., 0., 0.), 0., when)
        pilot.replan_if_looping((61., 0., 0.), 0., 59)
        pilot.confirm_loop('water', (0., 0., 0.), 0., 60)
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
                self.assertGreaterEqual(frame / 10, 60)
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
            if when < 60:
                self.assertFalse(pilot.loop_respawn)
        self.assertTrue(pilot.loop_respawn)

    def test_airborne_recovery_keeps_evidence_but_a_real_pause_discards_it(self):
        pilot = WalkingPilot(self.terrain)
        pilot.confirm_loop('water', (0., 0., 0.), 0., 0.)
        pilot.tick(dict(self.state, standing=False, in_air=True), 1.)
        self.assertEqual(len(pilot.loop_failures), 1)
        with patch('grand_theft_walk.core.controller.Keys'):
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
        for when in (0, 30):
            pilot.confirm_loop('route', (0., 0., 0.), 0., when)
            self.assertFalse(pilot.loop_respawn)
        pilot.confirm_loop('route', (20., 0., 0.), 0., 45)
        pilot.confirm_loop('route', (0., 0., 0.), 0., 60)
        self.assertTrue(pilot.loop_respawn)
        for kind in ('position', 'height', 'heading'):
            pilot.reset_loop_confirmation()
            for when in (0, 30, 60):
                position = (when if kind == 'position' else 0., 0., when if kind == 'height' else 0.)
                pilot.confirm_loop('route', position, when / 30 if kind == 'heading' else 0., when)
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
                with patch('grand_theft_walk.core.controller.Keys'):
                    movement = Walking()
                movement.pilot = pilot
                self.assertTrue(movement.steer('left', self.state))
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
        pilot.last_route_change_time = pilot.last_route_change_distance = float('-inf')
        self.assertTrue(pilot.replan_if_looping((0., 0., 0.), 0., 61))
        self.assertTrue(20 <= abs(math.degrees(pilot.course)) <= 40)

    @patch('grand_theft_walk.core.terrain.random.uniform', return_value=math.radians(39))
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
        with (patch('grand_theft_walk.core.terrain.random.choice', return_value=-1) as choose,
              patch('grand_theft_walk.core.terrain.random.uniform', side_effect=map(math.radians, (21, 38))) as draw):
            for now, expected in enumerate((0, 0, -21, -21, -21, 38)):
                pilot.journey_time = now
                pilot.recover((0., 0., 0.), 0., now, 'blocked', can_jump=True)
                self.assertAlmostEqual(math.degrees(pilot.course), expected)
            choose.assert_called_once_with((-1, 1))
            self.assertEqual(draw.call_count, 2)

    def test_measured_wall_slide_overrides_random_recovery_side(self):
        for side in (-1, 1):
            pilot = WalkingPilot(self.terrain)
            pilot.course = pilot.forward_heading = 0.
            with (patch('grand_theft_walk.core.terrain.random.choice', return_value=-side) as choose,
                  patch('grand_theft_walk.core.terrain.random.uniform', return_value=math.radians(25)) as draw):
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
        with patch('grand_theft_walk.core.terrain.random.uniform', return_value=math.radians(35)):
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

    def test_manual_movement_works_while_stopped(self):
        for direction in ('left', 'right', 'forward', 'back'):
            with patch('grand_theft_walk.core.controller.Keys'):
                movement = Walking()
            movement.terrain = self.terrain
            with patch('grand_theft_walk.core.controller.time.monotonic', return_value=0):
                self.assertTrue(movement.steer(direction, self.state, 10))
            for frame in range(1, 61):
                with patch('grand_theft_walk.core.controller.time.monotonic', return_value=frame / 60):
                    movement.tick(self.state, False)
            if direction in ('left', 'right'):
                movement.keys.turn.assert_called()
                self.assertFalse(movement.keys.set.called)
            else:
                movement.keys.set.assert_called_with(movement.walk_modifier | {direction})

    def test_deviation_and_death_discard_old_courses(self):
        with patch('grand_theft_walk.core.controller.Keys'):
            movement = Walking()
        movement.terrain = self.terrain
        movement.tick(self.state, True)
        movement.manual_origin = dict(self.state['position'])
        self.state['camera_heading'] = self.state['heading'] = 1.
        movement.tick(self.state, False)
        self.assertEqual(movement.pilot.course, 1.)
        self.state['health'] = 0
        movement.tick(self.state, True)
        self.assertIsNone(movement.pilot.course)
        self.state.update(health=100, heading=2., camera_heading=2.)
        movement.tick(self.state, True)
        self.assertEqual(movement.pilot.course, 2.)
