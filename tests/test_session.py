"""Shared session ownership, launch gates, backend capabilities, and cleanup."""

from tests.fixtures import StateTestCase
import contextlib
import struct
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core import session
from core.winmemory import module_export
from games import ACTIVE_GAMES, get_game
from tests.fixtures import MemoryFixture, bridge_exports


class ControllerSessionTests(StateTestCase):
    def test_each_backend_owns_and_closes_its_memory_and_controller(self):
        for game in ACTIVE_GAMES:
            with self.subTest(game=game), contextlib.ExitStack() as stack:
                memory = Mock(pid=123)
                backend = Mock()
                controller = Mock()
                controller.tick.return_value = False
                stack.enter_context(patch.object(session, "backend_for", return_value=backend))
                opened = stack.enter_context(patch.object(session, "open_memory", return_value=memory))
                lock = stack.enter_context(patch.object(session, "process_mutex"))
                factory = stack.enter_context(patch.object(session, "Controller", return_value=controller))
                session.run(SimpleNamespace(seconds=None), game, pid=123)
                opened.assert_called_once_with(game, writable=True, pid=123)
                self.assertIn("Walker-123", lock.call_args.args[0])
                self.assertIs(factory.call_args.kwargs["backend"], backend)
                self.assertIs(factory.call_args.kwargs["autosave_factory"], backend.Autosave)
                controller.tick.assert_called_once()
                controller.close.assert_called_once()
                memory.close.assert_called_once()

    def test_tick_error_still_releases_controller_memory_and_mutex(self):
        memory, controller = Mock(pid=123), Mock()
        controller.tick.side_effect = RuntimeError("tick failed")
        with (
            patch.object(session, "backend_for"),
            patch.object(session, "open_memory", return_value=memory),
            patch.object(session, "process_mutex") as lock,
            patch.object(session, "Controller", return_value=controller),
            self.assertRaisesRegex(RuntimeError, "tick failed"),
        ):
            session.run(SimpleNamespace(seconds=None), "vice_city")
        controller.close.assert_called_once()
        memory.close.assert_called_once()
        lock.return_value.__exit__.assert_called_once()


class LaunchTests(StateTestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        folder = self.stack.enter_context(tempfile.TemporaryDirectory())
        self.args = ["--game", str(Path(folder) / "game.exe"), "--state-dir", folder]
        self.memory = Mock(pid=123)
        self.startup = Mock()
        self.startup_type = Mock(return_value=self.startup)
        self.stack.enter_context(patch.object(session, "configure_logging"))
        self.stack.enter_context(patch.object(session, "configure_window"))
        self.stack.enter_context(patch.object(session, "process_mutex"))
        self.pids = self.stack.enter_context(patch.object(session, "game_pids", side_effect=[[] for _ in ACTIVE_GAMES] + [[123]]))
        self.status = self.stack.enter_context(patch.object(session, "component_status", return_value={"setup_matches": True}))
        self.digest = self.stack.enter_context(patch("core.files.sha256"))
        self.process = Mock(pid=123)
        self.process.poll.return_value = None
        self.spawn = self.stack.enter_context(patch.object(session.subprocess, "Popen", return_value=self.process))
        self.opened = self.stack.enter_context(patch.object(session, "open_memory", return_value=self.memory))
        self.run = self.stack.enter_context(patch.object(session, "run"))

    def launch(self, game="vice_city", extra=()):
        self.digest.return_value = get_game(game).verified_executable
        session.launch(game, self.startup_type, [*self.args, *extra])


    def test_unverified_executable_blocks_process_creation(self):
        self.digest.return_value = "unverified"
        with self.assertRaisesRegex(RuntimeError, "Unsupported"):
            session.launch("vice_city", self.startup_type, self.args)
        self.status.assert_not_called()
        self.spawn.assert_not_called()

    def test_existing_game_blocks_process_creation(self):
        self.pids.side_effect = [[123]]
        with self.assertRaisesRegex(RuntimeError, "Close the existing"):
            self.launch()
        self.spawn.assert_not_called()


class ModuleExportTests(StateTestCase):
    def test_relocated_and_decorated_exports_are_resolved(self):
        mem = MemoryFixture()
        module = {"base": 0x10000000, "size": 0x10000}
        bridge_exports(mem, module["base"], {"_GTWInput": 0x3000, "GTWTerrain": 0x4000})
        self.assertEqual(module_export(mem, module, "GTWInput", 40), module["base"] + 0x3000)
        self.assertEqual(module_export(mem, module, "GTWTerrain", 3868), module["base"] + 0x4000)
        with self.assertRaisesRegex(RuntimeError, "is missing"):
            module_export(mem, module, "Other", 40)

    def test_invalid_and_forwarded_exports_are_rejected(self):
        for target in (0, 0x210, 0xFFF0, 0x20000):
            mem = MemoryFixture()
            module = {"base": 0x10000000, "size": 0x10000}
            bridge_exports(mem, module["base"], {"GTWInput": target})
            with self.subTest(target=target), self.assertRaises(RuntimeError):
                module_export(mem, module, "GTWInput", 40)
        bridge_exports(mem, module["base"], {"GTWInput": 0x3000})
        mem.write(module["base"] + 0x3C, struct.pack("<I", 0xFFFFFFFF))
        with self.assertRaisesRegex(RuntimeError, "bounds"):
            module_export(mem, module, "GTWInput", 40)
