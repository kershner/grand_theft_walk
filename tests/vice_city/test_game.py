"""Reversible map opening, native movement, and allocation reuse guards."""

import hashlib
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from grand_theft_walk.games.vice_city import game as vc
from grand_theft_walk.games.vice_city.launch import CAMERA_CONFIG_SHA256, Startup
from grand_theft_walk.games.vice_city.game import ACTIVE, CAPABILITIES, CONTROL_ACTIONS, COUNTS, FirstPersonCamera, Game, JUMP_SPEED, OBJECT_POOL, OBJECT_SIZE, PATHS, PED_POOL, PED_ZOOM_INDICATOR, PLAYER_INFO, RuntimeChanges, apply_protection, bind_walk_key
from tests.fixtures import MemoryFixture


class JumpTests(unittest.TestCase):
    def setUp(self):
        self.mem = MemoryFixture()
        self.mem.foreground = lambda: True
        self.game = Game(self.mem, zones=[])
        self.ped, self.pool, self.bitmap = 0x200000, 0x100000, 0x300000
        self.mem.write(PLAYER_INFO, struct.pack("<I", self.ped))
        self.mem.write(PED_POOL, struct.pack("<I", self.pool))
        self.mem.write(self.pool, struct.pack("<3I", self.ped, self.bitmap, 1))
        self.mem.write(self.bitmap, b"\x01")
        self.mem.write(self.ped + 0x14C, b"\x00\x08")
        self.mem.write(self.ped + 0x70, struct.pack("<3f", 0.1, 0.2, 0.12))
        self.state = {
            "ready": True, "ped": self.ped, "identity": self.game.identity(self.ped),
            "in_air": True, "standing": False, "vertical_speed": 0.12,
            "foreground": True, "paused": False, "controls_disabled": False,
            "in_vehicle": False, "health": 100, "player_state": 0,
        }

    def test_boost_only_changes_vertical_velocity(self):
        before = dict(self.mem.data)
        self.assertTrue(self.game.boost_jump(self.state))
        self.assertAlmostEqual(self.mem.unpack(self.ped + 0x78, "f")[0], JUMP_SPEED)
        self.assertEqual(self.mem.data.keys(), before.keys())
        for address, value in before.items():
            if not self.ped + 0x78 <= address < self.ped + 0x7C:
                self.assertEqual(self.mem.data[address], value)


    def test_stale_snapshot_and_reused_player_slot_are_rejected(self):
        for update in ({"ready": False}, {"standing": True}, {"in_air": False}, {"identity": "old"}):
            self.assertFalse(self.game.boost_jump(dict(self.state, **update)))
        self.mem.write(self.bitmap, b"\x02")
        before = dict(self.mem.data)
        self.assertFalse(self.game.boost_jump(self.state))
        self.assertEqual(self.mem.data, before)
        self.mem.write(self.bitmap, b"\x01")
        self.mem.write(PLAYER_INFO, struct.pack("<I", self.ped + 4))
        self.assertFalse(self.game.boost_jump(self.state))


class ProtectionTests(unittest.TestCase):
    def setUp(self):
        self.mem = MemoryFixture()
        self.game = Game(self.mem, zones=[])
        self.ped, self.pool, self.bitmap, self.wanted = 0x200000, 0x100000, 0x300000, 0x400000
        self.mem.write(PLAYER_INFO, struct.pack("<I", self.ped))
        self.mem.write(PED_POOL, struct.pack("<I", self.pool))
        self.mem.write(self.pool, struct.pack("<3I", self.ped, self.bitmap, 1))
        self.mem.write(self.bitmap, b"\x01")
        self.mem.write(self.ped + 0x52, b"\x81\xc1")
        self.mem.write(self.ped + 0x154, b"\x80")
        self.mem.write(self.ped + 0x156, b"\xfe")  # Drowns normally; not currently drowning.
        self.mem.write(self.ped + 0x354, struct.pack("<2f", 25, 50))
        self.mem.write(PLAYER_INFO + 0x143, b"\x96")
        self.mem.write(self.ped + 0x5F4, struct.pack("<I", self.wanted))
        self.mem.write(self.wanted + 0x14, struct.pack("<f", 1))
        for offset in (0, 4, 0x20, 0x24, 0x28, 0x28 + 15 * 0x1C):
            self.mem.write(self.wanted + offset, struct.pack("<I", 5))
        self.state = {"ready": True, "ped": self.ped, "identity": self.game.identity(self.ped)}
        self.changes = RuntimeChanges(self.mem)

    def test_protection_preserves_other_flags_heals_and_clears_wanted(self):
        self.assertTrue(CAPABILITIES.protection)
        self.assertFalse(CAPABILITIES.peaceful)
        apply_protection(self.game, self.changes, self.state)
        self.assertEqual(self.mem.read(self.ped + 0x52, 2), b"\x83\xff")
        self.assertEqual(self.mem.byte(self.ped + 0x154), 0x82)
        self.assertEqual(self.mem.byte(self.ped + 0x156), 0xFE)
        self.assertEqual(self.mem.unpack(self.ped + 0x354, "2f"), (150, 50))
        self.assertEqual(self.mem.byte(PLAYER_INFO + 0x140), 1)
        self.assertEqual(self.mem.byte(PLAYER_INFO + 0x142), 1)
        for offset in (0, 4, 0x14, 0x20, 0x24, 0x28, 0x28 + 15 * 0x1C):
            self.assertEqual(self.mem.u32(self.wanted + offset), 0)


    def test_water_entry_restores_proofs_and_allows_health_to_fall(self):
        apply_protection(self.game, self.changes, self.state)
        self.mem.write(self.ped + 0x54, b"\x04")
        self.mem.write(self.ped + 0x156, b"\xff")  # Native drowning begins.
        self.mem.write(self.ped + 0x354, struct.pack("<f", 12))
        apply_protection(self.game, self.changes, self.state)
        self.assertEqual(self.mem.read(self.ped + 0x52, 2), b"\x81\xc1")
        self.assertEqual(self.mem.byte(self.ped + 0x156), 0xFF)
        self.assertEqual(self.mem.unpack(self.ped + 0x354, "f")[0], 12)
        self.assertFalse(self.changes.entries)
        self.mem.write(self.ped + 0x54, b"\0")
        self.mem.write(self.ped + 0x156, b"\xfe")
        apply_protection(self.game, self.changes, self.state)
        self.assertEqual(self.mem.unpack(self.ped + 0x354, "f")[0], 150)


    def test_restore_skips_reused_ped_and_wanted_allocations(self):
        apply_protection(self.game, self.changes, self.state)
        self.mem.write(self.bitmap, b"\x02")
        self.mem.write(self.ped + 0x52, b"\x04")
        self.mem.write(self.wanted + 0x14, struct.pack("<f", 2))
        self.changes.restore()
        self.assertEqual(self.mem.byte(self.ped + 0x52), 4)
        self.assertEqual(self.mem.unpack(self.wanted + 0x14, "f")[0], 2)
        self.assertEqual(self.mem.byte(PLAYER_INFO + 0x140), 0)


class WorldTests(unittest.TestCase):
    def setUp(self):
        self.mem = MemoryFixture()
        self.game = Game(self.mem, zones=[])
        self.changes = RuntimeChanges(self.mem)
        self.pool, self.objects, self.bitmap = 0x100000, 0x200000, 0x300000
        self.mem.write(OBJECT_POOL, struct.pack("<I", self.pool))
        self.mem.write(self.pool, struct.pack("<3I", self.objects, self.bitmap, 2))
        self.mem.write(self.bitmap, b"\x01\x02")
        for slot, model in enumerate((3518, 999)):
            self.mem.write(self.objects + slot * OBJECT_SIZE + 0x5A, struct.pack("<HH", 7, model))
            self.mem.write(self.objects + slot * OBJECT_SIZE + 0x51, b"\xff\xff")
        self.mem.write(PATHS + COUNTS, struct.pack("<3I", 2, 0, 2))
        self.mem.write(PATHS + 16, b"\x41")
        self.mem.write(PATHS + 20 + 16, b"\x21")


    def test_movement_bindings_preserve_contextual_vehicle_bindings(self):
        self.mem.write(CONTROL_ACTIONS + 16 * 32, struct.pack("<II", ord("W"), 1))
        bind_walk_key(self.game, self.changes)
        self.assertEqual(self.mem.unpack(CONTROL_ACTIONS + 3 * 32, "2I"), (ord("W"), 1))
        self.assertEqual(self.mem.unpack(CONTROL_ACTIONS + 4 * 32, "2I"), (ord("S"), 1))
        self.assertEqual(self.mem.unpack(CONTROL_ACTIONS + 16 * 32, "2I"), (ord("W"), 1))


class VehicleRenderingTests(unittest.TestCase):
    def setUp(self):
        self.mem = MemoryFixture()
        for address, opcode, old, _ in vc.VEHICLE_RENDER_PATCHES:
            self.mem.write(address, opcode + struct.pack("<I", old))
        self.mem.write(vc.VEHICLE_FADE_IN, b"\x83\xc0\x10")
        self.mem.write(vc.VEHICLE_WHEEL_LOD, vc.VEHICLE_WHEEL_LOD_ORIGINAL + b"\xe8")
        self.mem.write(0x68AC70, struct.pack("<f", 125))
        self.mem.write(0x69A1D8, struct.pack("<f", 70))
        self.mem.write(0x69A1DC, struct.pack("<f", 90))

    def test_native_traffic_patch_is_idempotent(self):
        vc.fix_vehicle_pop_in(self.mem)
        for address, opcode, _, new in vc.VEHICLE_RENDER_PATCHES:
            self.assertEqual(self.mem.read(address, 6), opcode + struct.pack("<I", new))
        self.assertEqual(self.mem.read(vc.VEHICLE_FADE_IN, 3), b"\x83\xc0\x08")
        self.assertEqual(self.mem.read(vc.VEHICLE_WHEEL_LOD, len(vc.VEHICLE_WHEEL_LOD_ORIGINAL) + 1),
                         vc.VEHICLE_WHEEL_LOD_ALIGNED + b"\xe8")
        with patch.object(self.mem, "write_code") as write_code:
            vc.fix_vehicle_pop_in(self.mem)
            write_code.assert_not_called()

    def test_wheel_alignment_can_apply_to_a_previously_patched_process(self):
        for address, opcode, _, new in vc.VEHICLE_RENDER_PATCHES:
            self.mem.write(address, opcode + struct.pack("<I", new))
        self.mem.write(vc.VEHICLE_FADE_IN + 2, b"\x08")
        with patch.object(self.mem, "write_code", wraps=self.mem.write_code) as write_code:
            vc.fix_vehicle_pop_in(self.mem)
            write_code.assert_called_once_with(vc.VEHICLE_WHEEL_LOD, vc.VEHICLE_WHEEL_LOD_ALIGNED)

    def test_unknown_instruction_or_constant_prevents_all_writes(self):
        for address in (vc.VEHICLE_FADE_IN, vc.VEHICLE_WHEEL_LOD, 0x68AC70, 0x69A1D8):
            with self.subTest(address=address):
                old = self.mem.read(address, 1)
                self.mem.write(address, bytes([old[0] ^ 0xFF]))
                before = dict(self.mem.data)
                with self.assertRaisesRegex(RuntimeError, "Unexpected Vice City vehicle"):
                    vc.fix_vehicle_pop_in(self.mem)
                self.assertEqual(self.mem.data, before)
                self.mem.write(address, old)


class CameraConfigTests(unittest.TestCase):
    def test_launch_restores_zeroed_camera_config_and_preserves_custom_config(self):
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            config = directory / "FirstPerson.cfg"
            damaged = bytearray(1320)
            struct.pack_into("<f", damaged, 8, 0.1)
            config.write_bytes(damaged)

            Startup.prepare_install(directory)
            restored = config.read_bytes()
            self.assertEqual(hashlib.sha256(restored).hexdigest(), CAMERA_CONFIG_SHA256)

            customized = bytearray(restored)
            struct.pack_into("<f", customized, 4, 0.08)
            config.write_bytes(customized)
            Startup.prepare_install(directory)
            self.assertEqual(config.read_bytes(), customized)


class CameraTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "FirstPerson.asi"
        path.write_bytes(b"verified camera fixture")
        self.module = {"base": 0x20000000, "size": 0x1DA000, "path": path}
        self.mem = MemoryFixture()
        self.mem.module = Mock(return_value=self.module)
        base = self.module["base"]
        self.clip_load = base + vc.ON_FOOT_NEAR_CLIP_LOAD
        self.clip_constant = base + vc.LEGACY_ON_FOOT_NEAR_CLIP_CONSTANT
        self.clip_opcode = b"\xf3\x0f\x10\x05"
        self.clip_setting_operand = struct.pack("<I", base + vc.ON_FOOT_NEAR_CLIP_SETTING)
        self.clip_legacy_operand = struct.pack("<I", self.clip_constant)
        self.mem.write(self.clip_load, self.clip_opcode + self.clip_setting_operand)
        self.mem.write(self.clip_constant, struct.pack("<f", 0.3))
        self.clip_settings = base + vc.ON_FOOT_NEAR_CLIP_SETTING
        self.mem.write(self.clip_settings, struct.pack("<2f", 0.08, 0.09))
        self.mem.write(PED_ZOOM_INDICATOR, struct.pack("<f", 2))
        self.state = dict(ready=True, foreground=True, paused=False,
                          controls_disabled=False, in_vehicle=False, cutscene=False,
                          health=100, player_state=0)
        for target, kwargs in (
            ("grand_theft_walk.games.vice_city.game.CAMERA_MODULE_SHA256", {"new": hashlib.sha256(path.read_bytes()).hexdigest()}),
            ("grand_theft_walk.games.vice_city.game.Game.snapshot", {"side_effect": lambda: dict(self.state)}),
        ):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.camera = FirstPersonCamera(self.mem)

    def selector(self):
        return self.mem.unpack(PED_ZOOM_INDICATOR, "f")[0]

    def test_first_person_enable_leaves_provider_render_code_intact(self):
        with patch.object(self.mem, "write_code") as write_code:
            self.assertTrue(self.camera.apply(True))
            self.assertEqual(self.selector(), 3)
            write_code.assert_not_called()

    def test_first_person_repairs_near_clip_after_provider_reload(self):
        self.assertTrue(self.camera.apply(True))
        self.mem.write(self.clip_settings, struct.pack("<2f", 0, 0.09))
        self.assertTrue(self.camera.apply(True))
        self.assertEqual(self.mem.read(self.clip_settings, 8), struct.pack("<2f", 0.1, 0.09))

    def test_attach_preserves_the_configured_on_foot_clip(self):
        self.state["ready"] = False
        with patch.object(self.mem, "write") as write, patch.object(self.mem, "write_code") as write_code:
            self.assertFalse(self.camera.apply(True))
            self.assertIsNone(self.camera.error)
            self.assertEqual(self.mem.read(self.clip_load, 8), self.clip_opcode + self.clip_setting_operand)
            write.assert_not_called()
            write_code.assert_not_called()

    def test_attach_repairs_invalid_clip_settings_before_enabling_camera(self):
        self.state["ready"] = False
        for values, expected in (
            ((0, 0), (0.1, 0.1)),
            ((float("nan"), 0.09), (0.1, 0.09)),
            ((0.08, -1), (0.08, 0.1)),
        ):
            with self.subTest(values=values):
                self.mem.write(self.clip_settings, struct.pack("<2f", *values))
                camera = FirstPersonCamera(self.mem)
                self.assertFalse(camera.apply(True))
                self.assertIsNone(camera.error)
                self.assertEqual(self.mem.read(self.clip_settings, 8), struct.pack("<2f", *expected))
                self.assertEqual(self.selector(), 2)

    def test_reattach_restores_the_configured_on_foot_clip_once(self):
        self.state["ready"] = False
        self.mem.write(self.clip_load, self.clip_opcode + self.clip_legacy_operand)
        with patch.object(self.mem, "write_code", wraps=self.mem.write_code) as write_code:
            self.assertFalse(self.camera.apply(True))
            self.assertIsNone(self.camera.error)
            write_code.assert_called_once_with(self.clip_load + 4, self.clip_setting_operand)
            self.assertEqual(self.mem.read(self.clip_load, 8), self.clip_opcode + self.clip_setting_operand)
            self.assertFalse(FirstPersonCamera(self.mem).apply(True))
            write_code.assert_called_once()

    def test_unknown_clip_instruction_or_constant_is_rejected_before_camera_writes(self):
        self.mem.write(self.clip_load, self.clip_opcode + self.clip_legacy_operand)
        for address in (self.clip_load, self.clip_load + 4, self.clip_constant):
            with self.subTest(address=address):
                original = self.mem.read(address, 1)
                self.mem.write(address, bytes([original[0] ^ 0xFF]))
                before = dict(self.mem.data)
                self.assertFalse(self.camera.apply(True))
                self.assertIn("near clip", self.camera.error)
                self.assertEqual(self.mem.data, before)
                self.mem.write(address, original)


    def test_initial_first_person_can_switch_to_third_and_restore(self):
        self.mem.write(PED_ZOOM_INDICATOR, struct.pack("<f", 3))
        self.camera.apply(False)
        self.assertEqual(self.selector(), 2)
        self.camera.close()
        self.assertEqual(self.selector(), 3)


    def test_missing_changed_small_or_invalid_plugin_cannot_write(self):
        for change in ("missing", "hash", "size", "flag"):
            with self.subTest(change=change):
                self.mem.module.return_value = None if change == "missing" else self.module
                self.module["path"].write_bytes(b"wrong" if change == "hash" else b"verified camera fixture")
                self.module["size"] = vc.VEHICLE_NEAR_CLIP_SETTING + 3 if change == "size" else 0x1DA000
                self.mem.write(self.module["base"] + ACTIVE, bytes([2 if change == "flag" else 0]))
                before = dict(self.mem.data)
                self.assertFalse(self.camera.apply(True))
                self.assertEqual(self.mem.data, before)
                self.assertIsNotNone(self.camera.error)
