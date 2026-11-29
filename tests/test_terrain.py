"""Native terrain bridge protocol, batching, and ownership."""

import struct
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.terrain import HEADER, MAX_RAYS, RAY, NativeTerrain, TerrainNavigator, TerrainProbe, WalkingPilot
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
        with patch('core.terrain.read_json', return_value={'terrain_rva': 64, 'sha256': 'pinned'}), \
                patch('core.terrain.sha256', return_value='rebuilt'):
            sensor = NativeTerrain(mem)
        self.assertTrue(sensor.enabled)
        self.assertEqual(sensor.address, 0x1000)

    def sensor(self):
        mem = Memory()
        with patch('core.terrain.read_json', return_value={'terrain_rva': 64, 'sha256': 'pinned'}), \
                patch('core.terrain.sha256', return_value='pinned'):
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
            with patch('core.terrain.read_json', return_value={'terrain_rva': 64, 'sha256': 'pinned'}), \
                    patch('core.terrain.sha256', return_value='pinned'):
                self.assertFalse(NativeTerrain(mem).enabled)


if __name__ == '__main__':
    unittest.main()


class ProbeTests(unittest.TestCase):
    def shoreline_pilot(self, ray):
        terrain = TerrainNavigator(SimpleNamespace(enabled=True, ray=ray),
            water=SimpleNamespace(level=lambda x, y: 0.), cautious_water=True)
        return WalkingPilot(terrain)

    def test_downhill_water_is_detected_eight_metres_away(self):
        ray = Mock(side_effect=lambda start, end, flags, now:
            ((start[0], start[1], 3. - start[1] * .4), (0., 0., 1.), False))
        pilot = self.shoreline_pilot(ray)
        self.assertTrue(pilot.water_ahead((0., 0., 4.), 0., 0.))
        self.assertEqual([call.args[0][1] for call in ray.call_args_list], [2, 4, 6, 8])

    def test_near_water_ground_triggers_before_it_is_submerged(self):
        pilot = self.shoreline_pilot(Mock(return_value=((0., 0., .5), (0., 0., 1.), False)))
        self.assertTrue(pilot.water_ahead((0., 0., 2.), 0., 0.))

    def test_intermediate_water_is_not_hidden_by_dry_far_bank_or_pending_ray(self):
        dry = ((0., 0., 2.), (0., 0., 1.), False)
        pilot = self.shoreline_pilot(Mock(side_effect=[None, False, dry, dry]))
        self.assertTrue(pilot.water_ahead((0., 0., 3.), 0., 0.))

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
        from core.navigation import angle_delta

        pilot = WalkingPilot(SimpleNamespace())
        facing = 0.
        bearings = []
        for index in range(12):
            bearings.append(facing)
            pilot.avoid_water((0., 0., 1.), facing, index * 3.)
            facing = pilot.course
        # After the first retreat, every failed probe advances another 30
        # degrees, rather than reversing back into previously failed arcs.
        for before, after in zip(bearings[3:], bearings[4:]):
            self.assertAlmostEqual(angle_delta(after, before), -math.pi / 6)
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
