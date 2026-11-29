"""Detect collision sliding independently of speed and preserve normal movement."""

import math
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from tests.fixtures import StateTestCase
from core.controller import Walking
from core.navigation import WalkingSpeed, angle_delta
from core.terrain import ExplorationPilot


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

    def test_slow_forward_motion_still_uses_speed_detection(self):
        monitor, corrections = self.monitor(0., 0., speed=.3)
        self.assertEqual(corrections, [3.])
        self.assertFalse(monitor.sliding)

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
            pilot = ExplorationPilot(terrain)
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
            self.assertLess(abs(angle_delta(course, sign * math.pi / 2)),
                            abs(angle_delta(facing, sign * math.pi / 2)))

    def test_airborne_or_water_motion_does_not_trigger_sliding(self):
        for flag in ('in_air', 'in_water'):
            pilot = ExplorationPilot(SimpleNamespace(sensor=Mock(), enabled=False, water=None))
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

    def test_new_course_favors_facing_even_when_the_old_course_points_behind(self):
        for facing in (0., math.pi / 2, math.pi):
            pilot = ExplorationPilot(self.terrain)
            pilot.course = pilot.forward_heading = 0.
            pilot.repeated_route = Mock(return_value=True)
            self.assertTrue(pilot.replan_if_looping((0., 0., 0.), facing, 0))
            self.assertLessEqual(abs(angle_delta(pilot.course, facing)), math.pi / 2)

    def test_confinement_changes_course_and_allows_reverse_when_forward_is_exhausted(self):
        pilot = ExplorationPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        for step in range(121):
            changed = pilot.replan_if_looping((0., 0., 0.), 0., step / 2)
        self.assertTrue(changed)
        self.assertGreater(abs(pilot.course), .1)
        self.assertLessEqual(abs(pilot.course), math.pi / 2)
        pilot.abandoned_courses.extend(((0., 0., 0.), step * math.pi / 6, pilot.journey_time)
                                       for step in range(-3, 4))
        pilot.repeated_route = Mock(return_value=True)
        self.assertTrue(pilot.replan_if_looping((0., 0., 0.), 0., 61))
        self.assertGreater(abs(angle_delta(pilot.course, 0.)), math.pi / 2)

    def test_pending_terrain_keeps_walking_and_confirmed_water_turns_before_moving(self):
        pilot = ExplorationPilot(self.terrain)
        pilot.water_ahead = Mock(return_value=None)
        self.assertTrue(pilot.tick(self.state, 0)[1])
        pilot.water_ahead.return_value = True
        course, moving, _ = pilot.tick(self.state, 1)
        self.assertFalse(moving)
        self.state['heading'] = self.state['camera_heading'] = course
        pilot.water_ahead.return_value = False
        self.assertTrue(pilot.tick(self.state, 2)[1])

    def test_water_uses_the_same_gentle_right_turn_as_stall_recovery(self):
        for facing in (0., 1., -2., math.pi):
            pilot = ExplorationPilot(self.terrain)
            self.state['heading'] = self.state['camera_heading'] = facing
            pilot.water_ahead = Mock(return_value=False)
            pilot.tick(self.state, 0)
            stall_course, _, _ = pilot.tick(self.state, 3)
            pilot.reset()
            pilot.water_ahead = Mock(return_value=True)
            water_course, moving, _ = pilot.tick(self.state, 4)
            self.assertAlmostEqual(angle_delta(water_course, facing), -math.pi / 6)
            self.assertAlmostEqual(angle_delta(water_course, stall_course), 0.)
            self.assertFalse(moving)
            self.assertFalse(pilot.request_jump)

    def test_water_detour_retires_the_original_wet_course(self):
        pilot = ExplorationPilot(self.terrain)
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
        pilot = ExplorationPilot(self.terrain)
        pilot.water_ahead = Mock(return_value=True)
        course, _, _ = pilot.tick(self.state, 0)
        self.state['heading'] = self.state['camera_heading'] = course
        pilot.water_ahead.return_value = False
        self.assertTrue(pilot.tick(self.state, .5)[1])
        pilot.water_ahead.return_value = True
        self.assertFalse(pilot.tick(self.state, 1)[1])

    def test_repeated_water_encounters_retreat_toward_walked_approach(self):
        pilot = ExplorationPilot(self.terrain)
        pilot.course = pilot.forward_heading = 0.
        pilot.journey.extend((t, (0., float(t) - 12, 0.), float(t)) for t in range(13))
        for now, facing in ((12, 0.), (22, math.pi / 2), (32, math.pi)):
            pilot.avoid_water((0., 0., 0.), facing, now)
        self.assertEqual(pilot.route_change_reason, 'repeated water avoidance')
        self.assertAlmostEqual(abs(angle_delta(pilot.course, math.pi)), 0.)
        self.assertTrue(pilot.water_turn)
        self.assertEqual(pilot.route_changes, 1)

    def test_separated_water_encounters_do_not_count_as_local_loop(self):
        for kind in ('time', 'distance', 'height'):
            pilot = ExplorationPilot(self.terrain)
            for step in range(3):
                position = (step * 40. if kind == 'distance' else 0., 0.,
                            step * 5. if kind == 'height' else 0.)
                pilot.avoid_water(position, 0., step * (100 if kind == 'time' else 10))
            self.assertEqual(pilot.route_changes, 0, kind)

    def test_waiting_for_water_checks_does_not_freeze_confinement_timer(self):
        pilot = ExplorationPilot(self.terrain)
        pilot.water_ahead = Mock(return_value=True)
        pilot.tick(self.state, 0)
        pilot.water_ahead.return_value = None
        for step in range(1, 123):
            self.state['heading'] = self.state['camera_heading'] = pilot.course
            self.assertFalse(pilot.tick(self.state, step / 2)[1])
        self.assertGreaterEqual(pilot.route_changes, 1)
        self.assertEqual(pilot.route_change_reason, 'confined for 60 seconds')

    def test_water_probe_discards_results_for_an_old_heading(self):
        self.terrain.enabled = True
        self.terrain.can_swim = False
        self.terrain.water = SimpleNamespace(level=Mock(return_value=0.))
        self.terrain.sensor.ray.return_value = None
        pilot = ExplorationPilot(self.terrain)
        pilot.water_ahead((0., 0., 2.), 0., 0.)
        pilot.water_ahead((0., 0., 2.), math.pi / 2, .1)
        origin = self.terrain.sensor.ray.call_args.args[0]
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
        movement.tick_exploration(self.state, False, 1)
        self.assertEqual(movement.pilot.course, 1.)
        self.state['health'] = 0
        movement.tick(self.state, True, 'explore')
        self.assertIsNone(movement.pilot.course)
        self.state.update(health=100, heading=2., camera_heading=2.)
        movement.tick(self.state, True, 'explore')
        self.assertEqual(movement.pilot.course, 2.)
