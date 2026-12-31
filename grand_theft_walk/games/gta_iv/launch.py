"""Start the verified GTA IV session through Steam and attach the walker."""

import ctypes
import logging
import math
import os
import struct
import subprocess
import sys
import time
import winreg
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from grand_theft_walk.core.controls import Keys, can_control
from grand_theft_walk.core.outdoor_checkpoint import AXES, read_checkpoint
from grand_theft_walk.core.session import StartupWait, launch
from grand_theft_walk.core.winmemory import k32, module_export
from grand_theft_walk.games import get_game
from grand_theft_walk.games.gta_iv.game import BRIDGE, Game
from grand_theft_walk.games.gta_iv.menus import advance_startup
from grand_theft_walk.games.gta_iv.saves import prepare_profile


class Startup(StartupWait):
    def __init__(self, memory, timeout):
        self.mem = memory
        self.game = Game(memory)
        self.keys = Keys(focused=memory.foreground)
        self.deadline = time.monotonic() + timeout

    @staticmethod
    def start_process():
        prepare_profile()
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                steam = Path(winreg.QueryValueEx(key, "SteamExe")[0])
        except FileNotFoundError:
            steam = Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Steam/steam.exe"
        subprocess.Popen([str(steam), "-applaunch", str(get_game("gta_iv").steam_app_id),
                          "-windowed", "-noblockonlostfocus"], cwd=steam.parent)

    def wait_for_walk(self, *, outdoors=False):
        def usable():
            state = self.game.snapshot()
            if not (state.get("bridge_ready") and state.get("input_ready") and can_control(state) and state["standing"]):
                return False
            if state.get("city_access_tier") != 3:
                raise RuntimeError("GTA IV loaded a save without full city access.")
            if outdoors and state["interior"]:
                return False
            return state

        return self.wait("Waiting for unlocked GTA IV free roam...", usable)

    def prepare(self, state_dir):
        ctypes.windll.user32.SetProcessDPIAware()
        advance_startup(self.mem, self.game, max(0, self.deadline - time.monotonic()))
        state = self.wait_for_walk()
        if state["interior"]:
            self.exit_apartment()
            state = self.wait_for_walk(outdoors=True)
        checkpoint = read_checkpoint(state_dir, state["character"])
        if checkpoint:
            self.restore_checkpoint(*checkpoint)
        return "Unlocked GTA IV free roam"

    def restore_checkpoint(self, position, heading):
        mem = self.mem
        address = module_export(mem, mem.module(BRIDGE), "GTWIVCheckpoint", 32)
        request = ((mem.u32(address) + 1) & 0xffffffff) or 1
        heartbeat = k32.GetTickCount() & 0xffffffff
        mem.write(address + 16, struct.pack("<4f", *position, heading))
        mem.write(address + 4, struct.pack("<I", heartbeat))
        mem.write(address, struct.pack("<I", request))
        deadline = time.monotonic() + 12

        def finished():
            completed, accepted = mem.unpack(address + 8, "2I")
            if completed == request and accepted:
                state = self.game.snapshot()
                if can_control(state) and state["standing"] and not state["interior"]:
                    current = tuple(state["position"][axis] for axis in AXES)
                    if math.dist(current, position) < 3:
                        return True
            if (completed == request and not accepted) or time.monotonic() >= deadline:
                logging.getLogger(__name__).warning("GTA IV could not verify the saved walker location.")
                return True
            return False

        self.wait("Restoring the saved GTA IV walking location...", finished, allow_background=True)

    def exit_apartment(self):
        mem = self.mem
        address = module_export(mem, mem.module(BRIDGE), "GTWIVSpawn", 16)
        request = ((mem.u32(address) + 1) & 0xffffffff) or 1
        mem.write(address + 4, struct.pack("<I", k32.GetTickCount() & 0xffffffff))
        mem.write(address, struct.pack("<I", request))
        deadline = time.monotonic() + 15

        def arrived():
            completed, accepted = mem.unpack(address + 8, "2I")
            if completed == request:
                if not accepted:
                    raise RuntimeError("GTA IV did not recognize the saved apartment for outdoor startup.")
                return True
            if time.monotonic() >= deadline:
                raise RuntimeError("GTA IV did not start the apartment exit.")
            return False

        self.wait("Leaving the GTA IV safehouse...", arrived, allow_background=True)


if __name__ == "__main__":
    try:
        launch("gta_iv", Startup)
    except (OSError, RuntimeError) as error:
        raise SystemExit(str(error)) from error
