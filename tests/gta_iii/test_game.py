import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from grand_theft_walk.core import session
from grand_theft_walk.core.classic import main_pedestrian_network
from grand_theft_walk.core.files import sha256
from grand_theft_walk.core.saves import seed_checkpoint
from grand_theft_walk.games.gta_iii import game as iii
from grand_theft_walk.games.gta_iii import launch
from tests.fixtures import MemoryFixture, classic_checkpoint as checkpoint


class PlayerTests(unittest.TestCase):
    def setUp(self):
        self.mem = MemoryFixture()
        self.mem.pid, self.mem.foreground = 123, lambda: True
        self.game = iii.Game(self.mem, zones=[])
        self.ped, self.pool, self.bitmap = 0x200000, 0x100000, 0x300000
        self.mem.write(iii.PLAYER_INFO, struct.pack("<I", self.ped))
        self.mem.write(iii.PED_POOL, struct.pack("<I", self.pool))
        self.mem.write(self.pool, struct.pack("<3I", self.ped, self.bitmap, 1))
        self.mem.write(self.bitmap, b"\x01")
        self.mem.write(self.ped + 0x2C0, struct.pack("<f", 80))
        self.mem.write(self.ped + 0x154, b"\x01")

    def test_snapshot_uses_iii_layout_and_rejects_recycled_player(self):
        self.mem.write(self.ped + 0x34, struct.pack("<3f", 10, 20, 30))
        state = self.game.snapshot()
        self.assertTrue(state["ready"])
        self.assertEqual(state["position"], {"x": 10, "y": 20, "z": 30})
        self.assertEqual(state["health"], 80)
        self.mem.write(self.bitmap, b"\x02")
        before = dict(self.mem.data)
        self.assertFalse(self.game.kill_player(state))
        self.assertEqual(before, self.mem.data)


    def test_protection_restores_owned_bits_but_not_old_health_or_wanted(self):
        state = self.game.snapshot()
        changes = iii.RuntimeChanges(self.mem)
        iii.apply_protection(self.game, changes, state)
        self.assertEqual(self.mem.unpack(self.ped + 0x2C0, "f")[0], 100)
        self.assertEqual(self.mem.byte(self.ped + 0x53) & 0x1F, 0x1F)
        self.assertEqual(changes.restore(), [])
        self.assertEqual(self.mem.byte(self.ped + 0x53) & 0x1F, 0)
        self.assertEqual(self.mem.unpack(self.ped + 0x2C0, "f")[0], 100)

    def test_guard_does_not_restore_into_reused_pool_slot(self):
        changes = iii.RuntimeChanges(self.mem)
        state = self.game.snapshot()
        iii.apply_protection(self.game, changes, state)
        self.mem.write(self.bitmap, b"\x02")
        self.mem.write(self.ped + 0x53, b"\xff")
        changes.restore()
        self.assertEqual(self.mem.byte(self.ped + 0x53), 255)


    def test_autosave_rejects_water_missions_and_loading(self):
        save = iii.Autosave(self.mem, Path("unused"), bridge=Mock())
        state = self.game.snapshot()
        self.assertTrue(save.safe(state))
        for change in ({"in_water": True}, {"standing": False}, {"in_vehicle": True}, {"cutscene": True}):
            self.assertFalse(save.safe(state | change))
        self.mem.write(iii.MISSION_FLAG, struct.pack("<I", 8))
        self.mem.write(iii.SCRIPT_SPACE + 8, struct.pack("<I", 1))
        self.assertFalse(save.safe(state))


class PathTests(unittest.TestCase):
    def graph_data(self):
        data = bytearray(iii.COUNTS + 12)
        struct.pack_into("<3I", data, iii.COUNTS, 3, 1, 2)
        for i, target in ((1, 2), (2, 1)):
            struct.pack_into("<3f", data, i * 32, i * 5, 10, 2)
            struct.pack_into("<HBB", data, i * 32 + 24, i, 1, 0)
            struct.pack_into("<H", data, iii.CONNECTIONS + i * 2, target)
        data[0x3E39A + 1] = 1
        return data

    def test_float_nodes_direct_links_and_crossings(self):
        graph = iii.read_graph(self.graph_data())
        self.assertEqual(graph.nodes[(0, 1)].position, (5, 10, 2))
        self.assertEqual(graph.nodes[(0, 1)].links, (((0, 2), True),))
        self.assertEqual(main_pedestrian_network(graph), {(0, 1), (0, 2)})


class StartupTests(unittest.TestCase):
    def test_managed_startup_loads_from_an_unfocused_main_menu(self):
        memory = Mock()
        memory.foreground.return_value = False
        first = {"game_time_ms": 1000}
        loaded = {"game_time_ms": 1600}
        now = 0

        def sleep(_):
            nonlocal now
            now += 1

        with (
            patch.object(session.time, 'monotonic', side_effect=lambda: now),
            patch.object(session.time, 'sleep', side_effect=sleep),
            patch.object(session, 'key_down') as key_down,
            patch.object(launch, 'Game'),
        ):
            startup = launch.Startup(memory, 10)
            startup.managed = True
            startup.menu = Mock(return_value=launch.MAIN_MENU)
            startup.free_roam = Mock(side_effect=[False, first, loaded])
            startup.keys = Mock()
            startup.wait_for_title(launch.MAIN_MENU, allow_background=startup.managed)
            self.assertIs(startup.load_save(1), loaded)
        self.assertEqual(memory.write.call_args_list, [
            call(iii.MENU + 0x55C, struct.pack('<I', 1)),
            call(iii.MENU + 0x548, struct.pack('<I', launch.LOAD)),
        ])
        startup.keys.tap.assert_not_called()
        key_down.assert_not_called()


class SeedTests(unittest.TestCase):
    def test_seed_reserves_empty_slot_and_never_replaces_personal_saves(self):
        with tempfile.TemporaryDirectory() as folder:
            source, target = Path(folder) / "seed.b", Path(folder) / "GTA3sf1.b"
            source.write_bytes(checkpoint())
            seed_checkpoint(source, target, sha256(source), iii.valid_save)
            self.assertTrue(iii.valid_save(target))
            target.write_bytes(b"personal save")
            with self.assertRaises(FileExistsError):
                seed_checkpoint(source, target, sha256(source), iii.valid_save)
            self.assertEqual(target.read_bytes(), b"personal save")


class CameraBindingTests(unittest.TestCase):

    def camera_memory(self):
        mem = MemoryFixture()
        module = {"base": 0x5000000, "size": 0x356000, "path": Path("FirstPersonIII.asi")}
        mem.module = lambda name: module
        address = module["base"] + iii.CAMERA_NEAR_CLIP_INSTRUCTION
        mem.write(address, iii.CAMERA_NEAR_CLIP_PREFIX + struct.pack("<f", 0.01))
        return mem, module, address

    def test_startup_fixes_per_frame_near_clip_and_can_repeat(self):
        mem, module, address = self.camera_memory()
        with patch.object(iii, "sha256", return_value=iii.CAMERA_MODULE_SHA256):
            iii.initialize_camera_provider(mem)
            self.assertEqual(mem.read(address, 10), iii.CAMERA_NEAR_CLIP_PREFIX + struct.pack("<f", 0.5))
            self.assertEqual(mem.u32(module["base"] + 0x355940), iii.CAMERA)
            writes = dict(mem.data)
            iii.initialize_camera_provider(mem)
            self.assertEqual(mem.data, writes)

    def test_changed_instruction_is_rejected_before_startup_writes(self):
        for offset, value in ((0, b"\x90"), (6, struct.pack("<f", 0.9))):
            with self.subTest(offset=offset):
                mem, module, address = self.camera_memory()
                mem.write(address + offset, value)
                original = dict(mem.data)
                with patch.object(iii, "sha256", return_value=iii.CAMERA_MODULE_SHA256):
                    with self.assertRaisesRegex(RuntimeError, "near clip instruction"):
                        iii.initialize_camera_provider(mem)
                self.assertEqual(mem.data, original)

    def test_attach_upgrades_previous_near_clip_before_camera_can_activate(self):
        mem, module, address = self.camera_memory()
        mem.write(address + 6, struct.pack("<f", 0.3))
        with patch.object(iii, "sha256", return_value=iii.CAMERA_MODULE_SHA256), patch.object(iii.Game, "snapshot", return_value={"ready": False}):
            camera = iii.FirstPersonCamera(mem)
            self.assertFalse(camera.apply(True))
            self.assertIsNone(camera.error)
        self.assertEqual(mem.read(address + 6, 4), struct.pack("<f", 0.5))

    def test_camera_anchor_validates_and_redirects_the_pinned_getter(self):
        mem, module, _ = self.camera_memory()
        anchor = iii.CAMERA_ANCHOR
        base = module["base"]
        call = base + anchor.call
        mem.write(call, bytes.fromhex("e8 83 e8 ff ff"))
        reset = base + anchor.pitch_reset
        mem.write(reset, anchor.reset_instruction(base))
        mem.write(base + anchor.cave, bytes(len(anchor.code(base))))
        anchor.install(mem, module)
        self.assertEqual(mem.read(base + anchor.cave, len(anchor.code(base))), anchor.code(base))
        self.assertEqual(call + 5 + mem.unpack(call + 1, "i")[0], base + anchor.cave)
        self.assertEqual(mem.read(reset, 10), b"\x90" * 10)
        with patch.object(mem, "write_code") as write:
            anchor.install(mem, module)
            write.assert_not_called()
        legacy = b"\xe8" + struct.pack("<i", anchor.legacy_cave - anchor.call - 5)
        mem.write(call, legacy)
        anchor.install(mem, module)
        self.assertEqual(call + 5 + mem.unpack(call + 1, "i")[0], base + anchor.cave)
        mem.write(base + anchor.cave, b"\xcc")
        with self.assertRaisesRegex(RuntimeError, "anchor instruction or padding"):
            anchor.install(mem, module)

    def test_unpinned_module_is_rejected_before_memory_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "unknown.asi"
            path.write_bytes(b"unknown")
            mem = MemoryFixture()
            mem.module = lambda name: {"base": 0x5000000, "size": 0x356000, "path": path}
            with self.assertRaisesRegex(RuntimeError, "missing or changed"):
                iii.initialize_camera_provider(mem)
            self.assertEqual(mem.data, {})
