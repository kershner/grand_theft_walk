import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from core.classic import main_pedestrian_network
from core.files import sha256
from core.saves import seed_checkpoint
from games.gta_iii import game as iii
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

    def test_unpinned_module_is_rejected_before_memory_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "unknown.asi"
            path.write_bytes(b"unknown")
            mem = MemoryFixture()
            mem.module = lambda name: {"base": 0x5000000, "size": 0x356000, "path": path}
            with self.assertRaisesRegex(RuntimeError, "missing or changed"):
                iii.initialize_camera_provider(mem)
            self.assertEqual(mem.data, {})
