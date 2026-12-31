"""Native terrain bridge protocol, batching, and ownership."""

import struct
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from grand_theft_walk.core.terrain import HEADER, MAX_RAYS, RAY, NativeTerrain, TerrainNavigator, TerrainProbe, WalkingPilot
from tests.fixtures import bridge_exports


class Memory:
    profile = SimpleNamespace(id='san_andreas')

    def __init__(self):
        self.data = bytearray(8192)
        self.write(64, HEADER.pack(1, 1, 1, 0, 0, 0, 0))

    def read(self, address, size):
        return bytes(self.data[address:address + size])

    def write(self, address, data):
        self.data[address:address + len(data)] = data

    def unpack(self, address, fmt):
        return struct.unpack('<' + fmt, self.read(address, struct.calcsize('<' + fmt)))

    def u32(self, address):
        return self.unpack(address, 'I')[0]

    def module(self, name):
        return {'base': 0, 'size': len(self.data), 'path': 'pinned.asi'}


class MailboxTests(unittest.TestCase):
    def test_rebuilt_bridge_uses_relocated_terrain_export(self):
        mem = Memory()
        bridge_exports(mem, 0, {"GTWTerrain": 0x1000})
        mem.write(0x1000, HEADER.pack(1, 1, 1, 0, 0, 0, 0))
        with patch('grand_theft_walk.core.terrain.read_json', return_value={'terrain_rva': 64, 'sha256': 'pinned'}), \
                patch('grand_theft_walk.core.terrain.sha256', return_value='rebuilt'):
            sensor = NativeTerrain(mem)
        self.assertTrue(sensor.enabled)
        self.assertEqual(sensor.address, 0x1000)

    def sensor(self):
        mem = Memory()
        with patch('grand_theft_walk.core.terrain.read_json', return_value={'terrain_rva': 64, 'sha256': 'pinned'}), \
                patch('grand_theft_walk.core.terrain.sha256', return_value='pinned'):
            return NativeTerrain(mem), mem

    def test_bounded_batch_is_not_consumed_until_matching_completion(self):
        sensor, mem = self.sensor()
        for i in range(100):
            self.assertIsNone(sensor.ray((i, 0, 1), (i, 0, -1), 2, 0))
        self.assertEqual(len(sensor.pending), MAX_RAYS)
        sensor.pump(0)
        sequence = sensor.sequence
        self.assertEqual(mem.u32(64 + 20), MAX_RAYS)
        sensor.pump(.1)
        self.assertFalse(sensor.cache)
        self.assertEqual(sensor.sequence, sequence)
        mem.write(64 + HEADER.size, RAY.pack(0, 0, 1, 0, 0, -1, 2, 1,
                                            0, 0, 0, 0, 0, 1, 0))
        mem.write(64 + 16, struct.pack('<I', sequence))
        sensor.pump(.2)
        self.assertEqual(sensor.ray((0, 0, 1), (0, 0, -1), 2, .3),
                         ((0., 0., 0.), (0., 0., 1.), False))


    def test_wrong_protocol_or_busy_mailbox_is_not_adopted(self):
        sensor, mem = self.sensor()
        for header in ((2, 1, 1, 0, 0, 0, 0), (1, 1, 1, 2, 1, 0, 0)):
            mem.write(64, HEADER.pack(*header))
            with patch('grand_theft_walk.core.terrain.read_json', return_value={'terrain_rva': 64, 'sha256': 'pinned'}), \
                    patch('grand_theft_walk.core.terrain.sha256', return_value='pinned'):
                self.assertFalse(NativeTerrain(mem).enabled)


if __name__ == '__main__':
    unittest.main()


class ProbeTests(unittest.TestCase):
    def shoreline_pilot(self, ray, *, level=0., cautious=True):
        terrain = TerrainNavigator(SimpleNamespace(enabled=True, ray=ray),
            water=SimpleNamespace(level=lambda x, y: level), cautious_water=cautious)
        return WalkingPilot(terrain)

    def test_downhill_water_is_detected_eight_metres_away(self):
        ray = Mock(side_effect=lambda start, end, flags, now:
            ((start[0], start[1], 4. - start[1] * .52), (0., 0., 1.), False))
        pilot = self.shoreline_pilot(ray)
        self.assertTrue(pilot.water_ahead((0., 0., 4.), 0., 0.))
        self.assertEqual([call.args[0][1] for call in ray.call_args_list], [2, 4, 6, 8])

    def test_dry_slope_stays_walkable_close_to_the_waterline(self):
        heights = {2: 2.02, 4: 1.57, 6: 1.10, 8: .52}
        for last_height, hazard in ((.52, False), (.10, True)):
            with self.subTest(last_height=last_height):
                heights[8] = last_height
                ray = Mock(side_effect=lambda start, end, flags, now:
                    ((start[0], start[1], heights[start[1]]), (0., 0., 1.), False))
                pilot = self.shoreline_pilot(ray)
                self.assertIs(pilot.water_ahead((0., 0., 3.43), 0., 0.), hazard)

    def test_water_probe_sees_dry_uphill_bank_above_player_height(self):
        def ray(start, end, flags, now):
            height = 2 + start[1] * .5
            return ((start[0], start[1], height), (0., -.447, .894), False) if start[2] >= height else False
        pilot = self.shoreline_pilot(Mock(side_effect=ray))
        self.assertFalse(pilot.water_ahead((0., 0., 2.), 0., 0.))

    def test_steep_dry_bank_requires_dry_support_before_the_higher_surface(self):
        heights = {2: 11.049, 4: 11.021, 6: 10.980, 8: 12.557}
        for midpoint, hazard in ((11.611, False), (-.5, True), (None, True)):
            with self.subTest(midpoint=midpoint):
                heights[7] = midpoint

                def ray(start, end, flags, now):
                    height = heights[start[1]]
                    if height is None or not end[2] <= height <= start[2]:
                        return False
                    return ((start[0], start[1], height), (0., 0., 1.), False)

                pilot = self.shoreline_pilot(ray)
                self.assertIs(pilot.water_ahead((0., 0., 12.094), 0., 0.), hazard)

    def test_raised_water_probe_does_not_accept_unreachable_overhead_surface(self):
        def ray(start, end, flags, now):
            deck = 4.
            return ((start[0], start[1], deck), (0., 0., 1.), False) if start[2] >= deck else False
        pilot = self.shoreline_pilot(Mock(side_effect=ray))
        self.assertTrue(pilot.water_ahead((0., 0., 2.), 0., 0.))

    def test_overhead_deck_does_not_hide_reachable_dry_ground(self):
        cases = (
            ('gta_iii', True, 0., 18.89, 8, 17.85, 19.68),
            ('vice_city', False, 6., 12.25, 4, 11.21, 15.71),
        )
        for game, cautious, level, player_z, distance, ground, deck in cases:
            with self.subTest(game=game):
                def ray(start, end, flags, now):
                    height = deck if start[1] == distance and start[2] >= deck else ground
                    return ((start[0], start[1], height), (0., 0., 1.), False)
                pilot = self.shoreline_pilot(ray, level=level, cautious=cautious)
                self.assertFalse(pilot.water_ahead((0., 0., player_z), 0., 0.))

    def test_slope_probes_do_not_see_water_through_an_overhead_deck(self):
        def ray(start, end, flags, now):
            # A low dry approach leads underneath a deck spanning real water.
            ground = 1.5 if start[1] < 4 else -.5
            height = 5. if start[2] >= 5 else ground
            return ((start[0], start[1], height), (0., 0., 1.), False)
        pilot = self.shoreline_pilot(Mock(side_effect=ray))
        self.assertTrue(pilot.water_ahead((0., 0., 2.5), 0., 0.))

    def test_dry_tunnel_below_mapped_water_requires_a_ceiling_along_the_route(self):
        cases = ((True, None, False), (True, 6, True), (False, None, True))
        for dry_footing, opening, hazard in cases:
            with self.subTest(dry_footing=dry_footing, opening=opening):
                def ray(start, end, flags, now):
                    x, distance, top = start
                    floor = -25.23 + distance * .15
                    if not flags & 2 and distance == opening:
                        return False
                    z = floor if flags & 2 else floor + 6.
                    return ((x, distance, z), (0., 0., 1.), False) if end[2] <= z <= top else False

                pilot = self.shoreline_pilot(ray)
                self.assertIs(pilot.water_ahead((0., 0., -24.19), 0., 0., dry_footing=dry_footing), hazard)

    def test_one_pending_escape_direction_does_not_hide_a_verified_exit(self):
        import math

        terrain = SimpleNamespace(
            ground=lambda x, y, z, now, **kw: None if y > 1 else (x, y, 2.),
            corridor=lambda *a, **kw: True)
        pilot = WalkingPilot(terrain)
        pilot.water_escape = [TerrainProbe((0., 0., 2.), h, 0.) for h in (0., math.pi)]
        pilot.dry_escape((0., 0., 2.), .1)
        self.assertEqual(pilot.course, math.pi)
        self.assertIsNone(pilot.water_escape)

    def test_corridor_check_prefers_current_floor_over_overhead_deck(self):
        terrain = SimpleNamespace(
            ground=lambda x, y, z, now, **kw: (x, y, 5. if z >= 4 else 1.),
            corridor=lambda start, end, now, **kw: end[2] == 1.)
        pilot = WalkingPilot(terrain)
        self.assertTrue(pilot.corridor_clear(TerrainProbe((0., 0., 2.), 0., 0.), .1, 8))

    def test_corridor_check_retries_higher_for_a_reachable_slope(self):
        def ground(x, y, reference, now, **kw):
            height = 1. + y * .5
            return (x, y, height) if height <= reference + 1.25 else False
        terrain = SimpleNamespace(ground=ground, corridor=lambda *a, **kw: True)
        pilot = WalkingPilot(terrain)
        self.assertTrue(pilot.corridor_clear(TerrainProbe((0., 0., 2.), 0., 0.), .1, 4))

    def test_unverified_shoreline_fallback_keeps_each_turn_short(self):
        import math
        from grand_theft_walk.core.navigation import angle_delta

        pilot = WalkingPilot(SimpleNamespace(enabled=False))
        facing = 0.
        angles = (20, 40, 23, 38, 22, 36)
        with patch('grand_theft_walk.core.terrain.random.uniform', side_effect=map(math.radians, angles)) as draw:
            for turn, degrees in enumerate(angles):
                pilot.avoid_water((0., 0., 2.), facing, turn * 3.)
                self.assertAlmostEqual(math.degrees(angle_delta(pilot.course, facing)), -degrees)
                facing = pilot.course
        self.assertEqual(draw.call_count, len(angles))
        draw.assert_called_with(math.radians(20), math.radians(40))

    def test_verified_escape_updates_one_retreat_record(self):
        terrain = SimpleNamespace(enabled=True,
            ground=lambda x, y, z, now, **kw: (x, y, 2.),
            corridor=lambda *a, **kw: True)
        pilot = WalkingPilot(terrain)
        for turn in range(3):
            pilot.avoid_water((0., 0., 2.), 0., turn * 2.)
        pilot.dry_escape((0., 0., 2.), 4.1)
        self.assertEqual(len(pilot.water_retreats), 1)
        self.assertEqual(pilot.water_retreats[-1][1], pilot.course)

    def test_short_shoreline_return_avoids_both_failed_retreat_directions(self):
        import math
        from grand_theft_walk.core.navigation import angle_delta

        terrain = SimpleNamespace(enabled=True,
            ground=lambda x, y, z, now, **kw: (x, y, 2.),
            corridor=lambda *a, **kw: True)
        pilot = WalkingPilot(terrain)
        pilot.course = pilot.forward_heading = 0.
        # Two 40m legs: too short for the 80m continuous-overlap detector.
        for point, facing, now in (((0., 0., 2.), 0., 0.),
                                   ((0., -40., 2.), math.pi, 45.),
                                   ((0., 0., 2.), 0., 90.)):
            for turn in range(3):
                pilot.avoid_water(point, facing, now + turn * 2)
        self.assertEqual(pilot.route_change_reason, 'repeated shoreline route')
        pilot.dry_escape(point, 94.1)
        self.assertIsNone(pilot.water_escape)
        for bearing in (0., math.pi):
            self.assertGreaterEqual(abs(angle_delta(pilot.course, bearing)), math.pi / 3)

    def test_water_retreat_memory_expires_and_separates_elevations(self):
        for point, now in (((0., 0., 2.), 400.), ((0., 0., 12.), 90.)):
            pilot = WalkingPilot(SimpleNamespace(enabled=False))
            pilot.water_retreats.extend([((0., 0., 2.), 0., 0.),
                                         ((0., -40., 2.), 3.14, 45.)])
            for turn in range(3):
                pilot.avoid_water(point, 0., now + turn * 2)
            self.assertNotEqual(pilot.route_change_reason, 'repeated shoreline route')

    def test_dry_escape_waits_for_probes_and_rejects_wet_or_blocked_corridors(self):
        import math

        terrain = SimpleNamespace(enabled=True, ground=Mock(return_value=None),
                                  corridor=Mock(return_value=False))
        pilot = WalkingPilot(terrain)
        pilot.course = 1.
        pilot.water_escape = [TerrainProbe((0., 0., 2.), h, 0.)
                              for h in (0., math.pi / 2, math.pi)]
        pilot.dry_escape((0., 0., 2.), .1)
        self.assertEqual(pilot.course, 1.)
        terrain.corridor.assert_not_called()
        # North is blocked; west is water; south is verified dry and open.
        terrain.ground.side_effect = lambda x, y, z, now, **kw: False if x < -1 else (x, y, 2.)
        terrain.corridor.side_effect = lambda start, end, now, **kw: end[1] < -1
        pilot.dry_escape((0., 0., 2.), .2)
        self.assertAlmostEqual(pilot.course, math.pi)
        self.assertIsNone(pilot.water_escape)

    def test_dry_escape_discards_stale_probes_after_motion_or_timeout(self):
        for point, now in (((2., 0., 2.), .1), ((0., 0., 2.), 3.)):
            terrain = SimpleNamespace(ground=Mock())
            pilot = WalkingPilot(terrain)
            pilot.course = 1.
            pilot.water_escape = [TerrainProbe((0., 0., 2.), 0., 0.)]
            pilot.dry_escape(point, now)
            self.assertIsNone(pilot.water_escape)
            self.assertEqual(pilot.course, 1.)
            terrain.ground.assert_not_called()

    def test_dry_escape_respects_previously_learned_wedged_terrain(self):
        import math

        terrain = SimpleNamespace(ground=lambda x, y, z, now, **kw: (x, y, 2.),
                                  corridor=lambda *a, **kw: True)
        pilot = WalkingPilot(terrain)
        pilot.hazards.append((0., 4., 2.))
        pilot.water_escape = [TerrainProbe((0., 0., 2.), h, 0.) for h in (0., math.pi)]
        pilot.dry_escape((0., 0., 2.), .1)
        self.assertEqual(pilot.course, math.pi)

    def test_intermediate_water_is_not_hidden_by_dry_far_bank_or_pending_ray(self):
        dry = ((0., 0., 2.), (0., 0., 1.), False)
        pilot = self.shoreline_pilot(Mock(side_effect=[None, False, dry, dry]))
        self.assertIsNone(pilot.water_ahead((0., 0., 3.), 0., 0.))
        self.assertTrue(pilot.water_ahead((0., 0., 3.), 0., .05))

    def test_dry_pier_above_water_stays_passable_and_checks_more_often(self):
        dry = ((0., 0., 1.5), (0., 0., 1.), False)
        ray = Mock(side_effect=[dry, None, dry, dry, dry])
        pilot = self.shoreline_pilot(ray)
        self.assertIsNone(pilot.water_ahead((0., 0., 2.5), 0., 0.))
        self.assertFalse(pilot.water_ahead((0., 0., 2.5), 0., .05))
        self.assertEqual(ray.call_count, 5)
        self.assertAlmostEqual(pilot.water_check_at, .2)

    def test_failed_shoreline_retreat_continues_sweeping_for_pier_exit(self):
        import math
        from grand_theft_walk.core.navigation import angle_delta

        pilot = WalkingPilot(SimpleNamespace())
        facing = 0.
        bearings = []
        for index in range(12):
            bearings.append(facing)
            pilot.avoid_water((0., 0., 1.), facing, index * 3.)
            facing = pilot.course
        # After the first retreat, successive turns keep sweeping for an exit.
        for before, after in zip(bearings[3:], bearings[4:]):
            self.assertTrue(-40 <= math.degrees(angle_delta(after, before)) <= -20)
        self.assertEqual(pilot.route_changes, 1)

    def test_probe_is_invalid_after_motion_turn_timeout_or_clock_reset(self):
        probe = TerrainProbe((0., 0., 0.), 0., 1.)
        self.assertTrue(probe.valid((.5, 0., 0.), .1, 1.5))
        for point, heading, now in (((2., 0., 0.), 0., 1.5), ((0., 0., 0.), .5, 1.5),
                                    ((0., 0., 0.), 0., 4.), ((0., 0., 0.), 0., 0.)):
            self.assertFalse(probe.valid(point, heading, now))

    def test_static_samples_are_reused_but_dynamic_samples_are_refreshed(self):
        sensor = Mock(enabled=True)
        sensor.ray.side_effect = [False, False, ((1., 0., 0.), (0., 1., 0.), False)]
        terrain = TerrainNavigator(sensor)
        samples = {}
        a, b = (0., 0., 0.), (1., 0., 0.)
        self.assertIs(terrain.sample_ray(a, b, 0, 0., samples), False)
        self.assertIs(terrain.sample_ray(a, b, 0, 1., samples), False)
        self.assertIs(terrain.sample_ray(a, b, 1, 0., samples), False)
        self.assertIsNot(terrain.sample_ray(a, b, 1, 1., samples), False)
        self.assertEqual(sensor.ray.call_count, 3)

    def test_resume_probe_restarts_at_current_position_and_heading(self):
        terrain = SimpleNamespace(enabled=True, sensor=Mock(), water=None, ground=Mock(return_value=None))
        pilot = WalkingPilot(terrain)
        pilot.forward_heading = 0.
        pilot.can_resume_forward((0., 0., 0.), 0.)
        pilot.can_resume_forward((2., 0., 0.), .1)
        self.assertEqual(terrain.ground.call_args.args[:3], (2., 0., 0.))
        previous = pilot.restore_probe
        pilot.forward_heading = 1.
        pilot.can_resume_forward((2., 0., 0.), .2)
        self.assertIsNot(pilot.restore_probe, previous)
        previous = pilot.restore_probe
        pilot.can_resume_forward((2., 0., 0.), 3.)
        self.assertIsNot(pilot.restore_probe, previous)

    def test_sensing_failure_is_reported_as_unknown_without_inventing_a_clearance(self):
        terrain = SimpleNamespace(enabled=False, sensor=Mock(), water=None, can_swim=False)
        pilot = WalkingPilot(terrain)
        self.assertIsNone(pilot.water_ahead((0., 0., 0.), 0., 0.))
        self.assertEqual(pilot.report()['water_sensing'], 'unavailable')
        terrain.can_swim = True
        self.assertIs(pilot.water_ahead((0., 0., 0.), 0., 0.), False)
        terrain.sensor.ray.assert_not_called()
