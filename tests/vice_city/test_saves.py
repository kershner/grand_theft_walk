"""Vice City startup, checkpoint selection, autosaves, and recovery."""

from grand_theft_walk.core.files import read_state, write_state
from tests.fixtures import StateTestCase
import hashlib
import struct
import tempfile
from pathlib import Path

from grand_theft_walk.games.vice_city.game import Autosave, SAVE_PREFIX, valid_save
from tests.fixtures import FakeBridge, MemoryFixture, classic_checkpoint as checkpoint


class AutosaveTests(StateTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.state_dir = root / "runtime"
        self.state_dir.mkdir()
        self.path = root / "GTAVCsf1.b"
        self.original = checkpoint()
        self.path.write_bytes(self.original)
        self.record = self.state_dir / "launch"
        write_state(self.record, {"slot": 0, "path": str(self.path)})
        self.mem = MemoryFixture()
        self.mem.write(SAVE_PREFIX, str(root / "GTAVCsf").encode("mbcs") + b"\0")
        self.bridge = FakeBridge()
        self.saver = Autosave(self.mem, self.state_dir, bridge=self.bridge)
        self.saver.next_at = 60
        self.state = dict(ready=True, foreground=True, paused=False, controls_disabled=False,
                          player_state=0, health=100, in_vehicle=False, interior=0,
                          ped_state=1, standing=True, in_air=False)

    def test_periodic_save_validates_new_checkpoint_and_retains_previous_backup(self):
        self.assertFalse(self.saver.tick(self.state, 59.9))
        self.assertTrue(self.saver.tick(self.state, 60))
        self.assertEqual(self.bridge.calls, [0])
        new = bytearray(self.original)
        new[100] = 12
        struct.pack_into("<I", new, len(new) - 4, sum(new[:-4]) & 0xFFFFFFFF)
        self.path.write_bytes(new)
        self.bridge.result = {"status": "saved", "duration_ms": 9}
        self.assertFalse(self.saver.tick(self.state, 60.2))
        self.assertTrue(valid_save(self.path))
        self.assertEqual(self.saver.backup.read_bytes(), self.original)
        self.assertEqual(self.saver.count, 1)
        self.assertEqual(self.saver.duration_ms, 9)
        self.assertAlmostEqual(self.saver.next_at, 120.2)
        self.assertEqual(read_state(self.record)["sha256"], hashlib.sha256(new).hexdigest())

    def test_unsafe_gameplay_never_starts_a_save(self):
        for key, value in (("ready", False), ("health", 0), ("in_vehicle", True),
                           ("interior", 1), ("paused", True), ("controls_disabled", True),
                           ("player_state", 1), ("ped_state", 24), ("standing", False), ("in_air", True),
                           ("in_water", True)):
            with self.subTest(key=key):
                self.assertFalse(self.saver.tick(dict(self.state, **{key: value}), 60))
        self.assertEqual(self.bridge.calls, [])
        self.assertFalse(self.saver.backup.exists())


    def test_invalid_native_result_restores_previous_checkpoint(self):
        self.assertTrue(self.saver.tick(self.state, 60))
        self.path.write_bytes(b"partial")
        self.bridge.result = {"status": "saved"}
        with self.assertLogs("grand_theft_walk.core.saves", level="WARNING"):
            self.saver.tick(self.state, 60.1)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertTrue(valid_save(self.saver.backup))
        self.assertEqual(self.saver.count, 0)
        self.assertIsNotNone(self.saver.error)

    def test_partial_save_is_not_restored_while_native_callback_is_still_running(self):
        self.saver.tick(self.state, 60)
        self.path.write_bytes(b"in progress")
        self.assertTrue(self.saver.tick(self.state, 61))
        self.assertEqual(self.path.read_bytes(), b"in progress")
        self.assertEqual(self.saver.backup.read_bytes(), self.original)
