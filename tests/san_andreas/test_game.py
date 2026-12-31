"""Tests for interior access, faction neutrality, and runtime-state restoration."""

import hashlib
import math
import subprocess
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from grand_theft_walk.games.san_andreas.camera import (
    CAMERA_ANCHOR_CALL, CAMERA_ANCHOR_CODE, CAMERA_ANCHOR_ORIGINAL,
    CAMERA_VERTICAL_LEAD, CAMERA_VERTICAL_LEAD_DISABLED, CAMERA_VERTICAL_LEAD_ORIGINAL,
    FIRST_PERSON, ROTATE_PLAYER, FirstPersonCamera, anchor_code,
)
from grand_theft_walk.games.san_andreas.game import (
    GANG_WARS_ACTIVE, PED_POOL, PED_SIZE, RELATIONSHIP_TABLE,
    Game, RuntimeChanges, WalkingPace, apply_peaceful_mode,
)
from grand_theft_walk.games import get_game
from tests.fixtures import MemoryFixture, bridge_exports


class RespawnTests(unittest.TestCase):
    def setUp(self):
        self.mem = MemoryFixture()
        self.game = Game(self.mem)
        self.ped, self.info = 0x20000, 0x10000
        self.identity = b"\x04\x03\x02\x01"
        self.state = dict(ready=True, ped=self.ped, player_info=self.info,
                          identity=self.identity.hex(), in_water=False)
        self.mem.write(self.info, struct.pack("<I", self.ped))
        self.mem.write(self.ped + 0x20, self.identity)
        self.mem.write(self.ped + 0x540, struct.pack("<f", 100))
        self.module_base = 0x30000
        self.mailbox = self.module_base + 0x700
        self.mem.module = Mock(return_value={"base": self.module_base, "size": 0x1000})

    def test_dry_respawn_retains_the_current_health_write(self):
        with patch("grand_theft_walk.games.san_andreas.game.random_hospital") as hospital:
            self.assertTrue(self.game.kill_player(self.state))
        hospital.assert_called_once_with(self.mem, "san_andreas")
        self.assertEqual(self.mem.unpack(self.ped + 0x540, "f"), (0.0,))
        self.mem.module.assert_not_called()

    def test_live_water_entry_queues_a_native_event_without_clearing_health(self):
        bridge_exports(self.mem, self.module_base, {"GTWSwimRespawn": 0x700})
        self.mem.write(self.mailbox, struct.pack("<I", 1))
        self.mem.write(self.ped + 0x41, b"\x01")
        with patch("grand_theft_walk.games.san_andreas.game.random_hospital") as hospital, \
                patch("grand_theft_walk.games.san_andreas.game.k32.GetTickCount", return_value=-1):
            self.assertTrue(self.game.kill_player(self.state))
        hospital.assert_called_once_with(self.mem, "san_andreas")
        self.assertEqual(self.mem.unpack(self.mailbox, "4I"), (1, self.ped, 0x01020304, 0xFFFFFFFF))
        self.assertEqual(self.mem.unpack(self.ped + 0x540, "f"), (100.0,))

    def test_old_bridge_cannot_clear_health_or_set_a_hospital_in_water(self):
        bridge_exports(self.mem, self.module_base, {"GTWInput": 0x700})
        with patch("grand_theft_walk.games.san_andreas.game.random_hospital") as hospital, self.assertLogs(level="WARNING"):
            self.assertFalse(self.game.kill_player(dict(self.state, in_water=True)))
        hospital.assert_not_called()
        self.assertEqual(self.mem.unpack(self.ped + 0x540, "f"), (100.0,))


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


class CameraTests(unittest.TestCase):

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        path = Path(self.temp.name) / "ZMenuSA.asi"
        data = b"verified camera fixture"
        path.write_bytes(data)
        self.hash_patch = patch("grand_theft_walk.games.san_andreas.camera.CAMERA_MODULE_SHA256", hashlib.sha256(data).hexdigest())
        self.hash_patch.start()
        self.addCleanup(self.hash_patch.stop)
        self.module = {"base": 0x10000000, "size": 0x600000, "path": path}
        self.mem = MemoryFixture()
        self.mem.module = Mock(return_value=self.module)
        self.camera = FirstPersonCamera(self.mem)
        self.mem.write(self.module["base"] + CAMERA_VERTICAL_LEAD, CAMERA_VERTICAL_LEAD_ORIGINAL)
        self.mem.write(self.module["base"] + CAMERA_ANCHOR_CALL, CAMERA_ANCHOR_ORIGINAL)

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
        before = dict(self.mem.data)
        self.assertFalse(self.camera.apply(True))
        self.assertIn("Unsupported", self.camera.error)
        self.assertEqual(self.mem.data, before)

    def test_vertical_lead_is_disabled_only_in_first_person_and_restored(self):
        address = self.module["base"] + CAMERA_VERTICAL_LEAD
        self.assertTrue(self.camera.apply(True))
        self.assertEqual(self.mem.read(address, 5), CAMERA_VERTICAL_LEAD_DISABLED)
        self.assertTrue(self.camera.apply(False))
        self.assertEqual(self.mem.read(address, 5), CAMERA_VERTICAL_LEAD_ORIGINAL)
        self.camera.apply(True)
        self.camera.close()
        self.assertEqual(self.mem.read(address, 5), CAMERA_VERTICAL_LEAD_ORIGINAL)

    def test_head_anchor_is_installed_and_unhooked_with_first_person(self):
        base = self.module["base"]
        call = base + CAMERA_ANCHOR_CALL
        self.assertTrue(self.camera.apply(True))
        target = call + 5 + struct.unpack("<i", self.mem.read(call + 1, 4))[0]
        self.assertEqual(target, base + CAMERA_ANCHOR_CODE)
        thunk = anchor_code(base)
        self.assertLessEqual(CAMERA_ANCHOR_CODE + len(thunk), 0x3B7000)
        self.assertEqual(self.mem.read(target, len(thunk)), thunk)
        self.assertTrue(self.camera.apply(False))
        self.assertEqual(self.mem.read(call, 5), CAMERA_ANCHOR_ORIGINAL)
        self.camera.apply(True)
        self.camera.close()
        self.assertEqual(self.mem.read(call, 5), CAMERA_ANCHOR_ORIGINAL)

    def test_unexpected_camera_code_prevents_all_writes(self):
        for offset in (CAMERA_ANCHOR_CALL, CAMERA_ANCHOR_CODE, CAMERA_VERTICAL_LEAD):
            with self.subTest(offset=offset):
                address = self.module["base"] + offset
                original = self.mem.read(address, 5)
                self.mem.write(address, b"other")
                before = dict(self.mem.data)
                self.assertFalse(self.camera.apply(True))
                self.assertEqual(self.mem.data, before)
                self.mem.write(address, original)

    def test_fall_and_unsettled_landing_release_player_rotation(self):
        state = dict(ready=True, ped=123, identity="a", standing=True,
                     in_air=False, vertical_speed=0)
        self.assertFalse(self.camera.rotation_allowed(state, 1))
        self.assertTrue(self.camera.rotation_allowed(state, 1.61))
        self.assertFalse(self.camera.rotation_allowed(dict(state, in_air=True), 2))
        self.assertFalse(self.camera.rotation_allowed(state, 3))
        self.assertFalse(self.camera.rotation_allowed(dict(state, standing=False), 3.4))
        self.assertFalse(self.camera.rotation_allowed(state, 3.5))
        self.assertFalse(self.camera.rotation_allowed(state, 4))
        self.assertTrue(self.camera.rotation_allowed(state, 4.11))
        self.assertFalse(self.camera.rotation_allowed(dict(state, identity="b"), 5))

    def test_descent_and_invalid_velocity_do_not_allow_rotation(self):
        state = dict(ready=True, ped=123, identity="a", standing=True, in_air=False)
        for speed in (-.9, .4, math.nan, math.inf):
            self.assertFalse(self.camera.rotation_allowed(dict(state, vertical_speed=speed), 10))

    def test_anchor_executes_with_native_x86_calling_convention(self):
        root = Path(__file__).resolve().parents[2]
        compiler = get_game("san_andreas").state_dir / "build/tcc/tcc.exe"
        if not compiler.exists():
            self.skipTest("Native x86 test requires the local TinyCC compiler")
        binary = Path(self.temp.name) / "camera.bin"
        binary.write_bytes(anchor_code(0x10000000))
        program = Path(self.temp.name) / "camera-test.exe"
        subprocess.run([str(compiler), "-o", str(program), str(root / "tests/native_sa_camera.c")],
                       check=True, capture_output=True, text=True)
        result = subprocess.run([str(program), str(binary)], check=True,
                                capture_output=True, text=True, timeout=10)
        self.assertIn("checks passed", result.stdout)


if __name__ == "__main__":
    unittest.main()
