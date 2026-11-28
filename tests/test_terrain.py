"""Native terrain bridge protocol, batching, and ownership."""

import struct
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.terrain import HEADER, MAX_RAYS, RAY, NativeTerrain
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
