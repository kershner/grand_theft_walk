"""Launch GTA V through Steam and wait for the configured Story Mode save."""

import logging
import math
import os
import subprocess
import sys
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from grand_theft_walk.core.controls import Keys
from grand_theft_walk.core.session import StartupWait, launch
from grand_theft_walk.games import get_game
from grand_theft_walk.games.gta_v.checkpoint import AXES, OUTDOOR_START, read_checkpoint, request_restore
from grand_theft_walk.games.gta_v.game import BRIDGE, Game


class Startup(StartupWait):
    def __init__(self, memory, timeout):
        self.mem = memory
        self.game = Game(memory)
        self.keys = Keys(focused=memory.foreground)
        self.deadline = time.monotonic() + timeout

    @staticmethod
    def start_process():
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
                steam = Path(winreg.QueryValueEx(key, "SteamExe")[0])
        except FileNotFoundError:
            steam = Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Steam/steam.exe"
        profile = get_game("gta_v")
        subprocess.Popen([str(steam), "-applaunch", str(profile.steam_app_id), "-nobattleye"], cwd=steam.parent)

    def wait_for_story_mode(self, *, allow_indoor=False):
        stable = None

        def free_roam():
            nonlocal stable
            state = self.game.snapshot()
            if not (state.get("ready") and not state["paused"] and not state["controls_disabled"]
                    and not state["in_vehicle"] and (allow_indoor or not state["interior"]) and state["standing"]
                    and state["health"] > 0):
                stable = None
                return False
            if stable is None or stable[0] != state["identity"] or state["game_time_ms"] < stable[1]:
                stable = state["identity"], state["game_time_ms"]
            return state if state["game_time_ms"] - stable[1] >= 500 else False

        return self.wait("Waiting for controllable GTA V Story Mode. Check Landing Page and Startup Flow if needed.",
                         free_roam, allow_background=True)

    def prepare(self, state_dir, *, restore_checkpoint_outdoors=True):
        state = self.wait_for_story_mode(allow_indoor=True)
        if not state["interior"] and not restore_checkpoint_outdoors:
            return "GTA V outdoor Story Mode session"
        saved = read_checkpoint(state_dir, state["character"])
        if not saved and not state["interior"]:
            return "GTA V Story Mode save"
        target, heading = saved or (OUTDOOR_START, 0)
        position = tuple(state["position"][axis] for axis in AXES)
        if not state["interior"] and math.dist(target, position) < 3:
            return "GTA V Story Mode save near the walker checkpoint"
        address, request = request_restore(self.mem, self.mem.module(BRIDGE), state["model"], target, heading)
        restore_by = time.monotonic() + 25
        stable = None

        def arrived():
            nonlocal stable
            if time.monotonic() >= restore_by:
                return "failed"
            complete, _, _, accepted = self.mem.unpack(address, "4I")
            if complete == request and not accepted:
                return "failed"
            state = self.game.snapshot()
            if (complete == request and state.get("ready") and state["standing"]
                    and state["health"] > 0 and not (state["paused"] or state["controls_disabled"]
                                                     or state["in_vehicle"] or state["interior"])):
                point = tuple(state["position"][axis] for axis in AXES)
                if math.dist(point[:2], target[:2]) <= 10 and abs(point[2] - target[2]) <= 10:
                    stable = state["game_time_ms"] if stable is None else stable
                    return "restored" if state["game_time_ms"] - stable >= 500 else False
            stable = None
            return False

        if self.wait("Restoring the GTA V walking location...", arrived, allow_background=True) == "restored":
            return "GTA V outdoor walking location"
        logging.getLogger(__name__).warning("Could not restore the walking location; waiting for outdoor free roam.")
        self.wait_for_story_mode()
        return "GTA V Story Mode save"


if __name__ == "__main__":
    try:
        launch("gta_v", Startup)
    except Exception:
        logging.getLogger(__name__).exception("GTA V walker stopped")
        raise SystemExit(1)
