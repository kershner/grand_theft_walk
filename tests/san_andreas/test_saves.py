"""San Andreas startup, checkpoint selection, autosaves, and recovery."""

from grand_theft_walk.core.files import read_state, write_state
from tests.fixtures import StateTestCase
import hashlib
import json
import tempfile
from pathlib import Path
from unittest.mock import Mock, patch

from grand_theft_walk.core.saves import NativeSaveRequest
from grand_theft_walk.games.san_andreas.game import Autosave, MENU, SAVE_PREFIX
from grand_theft_walk.games.san_andreas.launch import choose_save
from tests.fixtures import FakeBridge, MemoryFixture, checkpoint


class NativeSaveTests(StateTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.client = NativeSaveRequest(Mock(pid=1234))
        self.client.folder = Path(self.temp.name)
        hashes = {}
        for name in ("save_request.exe", "save_bridge.dll"):
            data = name.encode()
            (self.client.folder / name).write_bytes(data)
            hashes[name] = hashlib.sha256(data).hexdigest()
        (self.client.folder / "manifest.json").write_text(
            json.dumps({"format": 1, "files": hashes})
        )


    def test_modified_bridge_is_rejected_before_starting_process(self):
        (self.client.folder / "save_bridge.dll").write_bytes(b"modified")
        with patch("grand_theft_walk.core.saves.subprocess.Popen") as popen:
            with self.assertRaisesRegex(ValueError, "validation"):
                self.client.start(0)
        popen.assert_not_called()

    def test_pending_request_never_blocks_or_is_terminated_on_close(self):
        process = Mock()
        process.poll.return_value = None
        self.client.process = process
        self.assertIsNone(self.client.poll())
        self.client.close()
        process.communicate.assert_not_called()
        process.terminate.assert_not_called()


class AutosaveTests(StateTestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        root = Path(self.folder.name)
        self.state_dir = root / "runtime"
        self.state_dir.mkdir()
        self.path = root / "GTASAsf1.b"
        self.original = checkpoint()
        self.path.write_bytes(self.original)
        self.record = self.state_dir / "launch"
        write_state(self.record, {"slot": 0, "path": str(self.path)})
        self.mem = MemoryFixture()
        self.mem.foreground = Mock(return_value=True)
        self.mem.write(SAVE_PREFIX, str(root / "GTASAsf").encode("mbcs") + b"\0")
        self.bridge = FakeBridge()
        self.saver = Autosave(self.mem, self.state_dir, bridge=self.bridge)
        self.saver.next_at = 60.0
        self.state = dict(
            ready=True,
            foreground=True,
            paused=False,
            controls_disabled=False,
            player_state=0,
            health=100,
            in_vehicle=False,
            interior=0,
            ped_state=1,
        )

    def page(self, page):
        self.mem.write(MENU + 0x5C, bytes((page is not None,)))
        if page is not None:
            self.mem.write(MENU + 0x15D, bytes((page,)))

    def start_save(self):
        self.assertTrue(self.saver.tick(self.state, 60))
        self.assertEqual(self.saver.phase, "saving")
        self.assertEqual(self.bridge.calls, [0])

    def test_save_runs_after_one_minute_and_keeps_previous_checkpoint(self):
        self.assertFalse(self.saver.tick(self.state, 59.9))
        self.start_save()
        new = checkpoint(12)
        self.path.write_bytes(new)
        self.bridge.result = {"status": "saved", "duration_ms": 8}
        self.saver.tick(self.state, 60.8)
        self.assertEqual(self.saver.count, 1)
        self.assertEqual(self.saver.backup.read_bytes(), self.original)
        self.assertEqual(self.mem.byte(MENU + 0x32), 0)
        record = read_state(self.record)
        self.assertEqual(record["sha256"], hashlib.sha256(new).hexdigest())
        self.assertEqual(self.saver.phase, "idle")
        self.assertAlmostEqual(self.saver.next_at, 120.8)
        self.assertFalse(self.saver.tick(self.state, 120.7))
        self.assertEqual(self.saver.duration_ms, 8)


    def test_occupied_save_slot_mismatch_is_never_overwritten(self):
        write_state(self.record, {"slot": 1, "path": str(self.path)})
        with self.assertLogs("grand_theft_walk.core.saves", level="WARNING"):
            self.assertFalse(self.saver.tick(self.state, 60))
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(self.mem.byte(MENU + 0x5F), 0)
        self.assertIsNotNone(self.saver.error)

    def test_invalid_native_save_restores_backup_and_reports_error(self):
        self.start_save()
        self.path.write_bytes(b"incomplete save")
        self.bridge.result = {"status": "saved"}
        with self.assertLogs("grand_theft_walk.core.saves", level="WARNING"):
            self.saver.tick(self.state, 60.8)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertEqual(self.saver.count, 0)
        self.assertIsNotNone(self.saver.error)


class SaveSelectionTests(StateTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.prefix = str(Path(self.temp.name) / "GTASAsf")

    def path(self, slot):
        return Path(f"{self.prefix}{slot + 1}.b")

    def save(self, slot):
        self.path(slot).write_bytes(checkpoint())


    def test_corrupt_occupied_slot_is_preserved(self):
        self.path(0).write_bytes(b"personal data")
        self.assertEqual(choose_save(self.prefix), (1, self.path(1), True))
        self.assertEqual(self.path(0).read_bytes(), b"personal data")


    def test_full_folder_is_not_overwritten(self):
        for slot in range(8):
            self.path(slot).write_bytes(b"occupied")
        with self.assertRaisesRegex(RuntimeError, "occupied"):
            choose_save(self.prefix)
