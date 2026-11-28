"""Tests for interior access, faction neutrality, and runtime-state restoration."""

import hashlib
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from games.san_andreas.game import FIRST_PERSON, FirstPersonCamera, GANG_WARS_ACTIVE, Game, PED_POOL, PED_SIZE, RELATIONSHIP_TABLE, ROTATE_PLAYER, RuntimeChanges, WalkingPace, apply_peaceful_mode
from tests.fixtures import MemoryFixture


class WalkingPaceTests(unittest.TestCase):
    def setUp(self):
        self.mem = MemoryFixture()
        self.pace = WalkingPace(self.mem, 0.75)
        self.state = {
            "ready": True, "player_info": 0x10000, "ped": 0x20000,
            "identity": "01020304",
        }
        self.mem.write(0x10000, struct.pack("<I", 0x20000))
        self.mem.write(0x20020, bytes.fromhex(self.state["identity"]))
        self.mem.write(0x20018, struct.pack("<I", 0x30000))
        self.mem.write(0xB5F878, struct.pack("<I", 0x40))
        self.mem.write(0x30040, struct.pack("<I", 0x40000))
        self.mem.write(0x40000, struct.pack("<I", 0x50004))
        self.mem.write(0x5000C, struct.pack("<HHII", 32, 0, 0x60000, 0x70000))
        self.mem.write(0x50024, struct.pack("<f", 1.2))
        self.mem.write(0x5002C, struct.pack("<hH", 0, 0x23))

    def speed(self):
        return self.mem.unpack(0x50024, "f")[0]

    def test_slowdown_does_not_compound_and_stopping_restores_original(self):
        for _ in range(10):
            self.pace.tick(self.state, True)
            self.assertAlmostEqual(self.speed(), 0.9)
        self.pace.tick(self.state, False)
        self.assertAlmostEqual(self.speed(), 1.2)
        self.assertFalse(self.pace.owned)


    def test_deleted_or_recycled_associations_are_not_restored(self):
        for address in (0x40000, 0x50014, 0x20020):
            with self.subTest(address=address):
                self.setUp()
                self.pace.tick(self.state, True)
                self.mem.write(address, b"\0" * 4)
                before = dict(self.mem.data)
                self.pace.tick(self.state, False)
                self.assertEqual(self.mem.data, before)


class PeacefulTests(unittest.TestCase):
    def setUp(self):
        self.mem = MemoryFixture()
        self.table, self.pointer, self.objects, self.bitmap = 0x50000, 0x60000, 0x70000, 0x80000
        self.mem.write(RELATIONSHIP_TABLE, struct.pack("<I", self.table))
        self.mem.write(PED_POOL, struct.pack("<I", self.pointer))
        self.mem.write(self.pointer, struct.pack("<IIi", self.objects, self.bitmap, 3))
        self.mem.write(self.bitmap, bytes((1, 1, 0x80)))
        for kind in range(32):
            self.mem.write(
                self.table + kind * 20, struct.pack("<5I", 1, 2, 4, 0x123FFFFF, 0x432FFFFF)
            )
        self.mem.write(GANG_WARS_ACTIVE, b"\x01")
        for i, kind in enumerate((7, 0, 8)):
            self.mem.write(self.objects + i * PED_SIZE + 0x598, struct.pack("<I", kind))
            self.mem.write(
                self.objects + i * PED_SIZE + 0x4E0,
                struct.pack("<5I", 1, 2, 4, 0x123FFFFF, 0x432FFFFF),
            )
        self.game, self.changes = Game(self.mem), RuntimeChanges(self.mem)

    def test_removes_only_player_hostility_from_templates_and_live_npcs(self):
        player_before = self.mem.read(self.objects + PED_SIZE, PED_SIZE)
        free_before = self.mem.read(self.objects + PED_SIZE * 2, PED_SIZE)
        self.assertEqual(apply_peaceful_mode(self.game, self.changes), 1)
        expected = (1, 2, 4, 0x123FFFF0, 0x432FFFF0)
        for kind in range(32):
            self.assertEqual(self.mem.unpack(self.table + kind * 20, "5I"), expected)
        self.assertEqual(self.mem.unpack(self.objects + 0x4E0, "5I"), expected)
        self.assertEqual(self.mem.read(self.objects + PED_SIZE, PED_SIZE), player_before)
        self.assertEqual(self.mem.read(self.objects + PED_SIZE * 2, PED_SIZE), free_before)
        self.assertEqual(self.mem.byte(GANG_WARS_ACTIVE), 0)


    def test_recycled_npc_is_not_restored(self):
        apply_peaceful_mode(self.game, self.changes)
        self.mem.write(self.bitmap, b"\x02")
        self.changes.restore()
        self.assertEqual(self.mem.u32(self.objects + 0x4F0), 0x432FFFF0)


if __name__ == "__main__":
    unittest.main()


class CameraTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name) / "ZMenuSA.asi"
        data = b"verified camera fixture"
        path.write_bytes(data)
        self.hash_patch = patch("games.san_andreas.game.CAMERA_MODULE_SHA256", hashlib.sha256(data).hexdigest())
        self.hash_patch.start()
        self.addCleanup(self.hash_patch.stop)
        self.module = {"base": 0x10000000, "size": 0x600000, "path": path}
        self.mem = MemoryFixture()
        self.mem.module = Mock(return_value=self.module)
        self.camera = FirstPersonCamera(self.mem)

    def flag(self, offset):
        return self.mem.byte(self.module["base"] + offset)

    def test_toggle_and_shutdown_restore_original_camera_flags(self):
        self.assertTrue(self.camera.apply(True))
        self.assertEqual((self.flag(FIRST_PERSON), self.flag(ROTATE_PLAYER)), (1, 1))
        self.assertTrue(self.camera.apply(False))
        self.assertEqual((self.flag(FIRST_PERSON), self.flag(ROTATE_PLAYER)), (0, 0))
        self.camera.apply(True)
        self.camera.close()
        self.assertEqual((self.flag(FIRST_PERSON), self.flag(ROTATE_PLAYER)), (0, 0))

    def test_unknown_version_cannot_write_camera_memory(self):
        self.module["path"].write_bytes(b"unsupported version")
        self.assertFalse(self.camera.apply(True))
        self.assertIn("Unsupported", self.camera.error)
        self.assertFalse(self.mem.data)
