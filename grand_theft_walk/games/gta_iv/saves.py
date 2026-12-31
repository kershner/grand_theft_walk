"""Ask GTA IV to create its first all-island save once free roam is safe."""

import argparse
import ctypes as c
import re
import struct
import time
from pathlib import Path

from grand_theft_walk.core.files import atomic_bytes, sha256
from grand_theft_walk.core.winmemory import k32, module_export, process_mutex
from grand_theft_walk.games import get_game
from grand_theft_walk.games.gta_iv.game import BRIDGE, Game, Memory


BASELINE_NAME = "SGTA412"
BASELINE_HASH = "0c6d3f32f43754bf5aa13221b18708e42c5a0ebc14de4548673e4e2453d600c3"


def baseline_path():
    return get_game("gta_iv").state_dir / BASELINE_NAME


def prepare_profile():
    baseline = baseline_path()
    if not baseline.is_file() or sha256(baseline) != BASELINE_HASH:
        raise RuntimeError(f"The verified GTA IV baseline is missing or changed: {baseline}")
    documents = c.create_unicode_buffer(32768)
    if c.windll.shell32.SHGetFolderPathW(None, 5, None, 0, documents) != 0:
        raise RuntimeError("Could not locate Windows Documents for GTA IV saves.")
    profiles = Path(documents.value) / "Rockstar Games" / "GTA IV" / "Profiles"
    choices = [path for path in profiles.iterdir() if path.is_dir()] if profiles.is_dir() else []
    if len(choices) != 1:
        raise RuntimeError("GTA IV needs exactly one initialized Rockstar save profile.")
    directory = choices[0]
    if not slots(directory):
        atomic_bytes(directory / BASELINE_NAME, baseline.read_bytes())


def slots(directory):
    return [path for path in directory.iterdir()
            if path.is_file() and re.fullmatch(r"SGTA4\d{2}", path.name, re.IGNORECASE)]


def safe_free_roam(state, *, allow_safehouse=False):
    return (state.get("bridge_ready") and state.get("autosave_enabled") and state["standing"]
            and state["health"] > 0 and not (state["paused"] or state["controls_disabled"]
                                            or state["on_mission"] or state["saving"])
            and (not state["interior"] or allow_safehouse))


def bootstrap_opening(memory, directory, timeout=450):
    """Advance only Roman's opening drive in a profile that has no saves."""
    game = Game(memory)
    with process_mutex(f"Local\\GrandTheftWalkGTAIVSave-{memory.pid}", "A GTA IV save is already pending."):
        if slots(directory):
            raise RuntimeError("The GTA IV profile already has a save slot.")
        module = memory.module(BRIDGE)
        if not module:
            raise RuntimeError("The GTA IV development bridge is not loaded.")
        address = module_export(memory, module, "GTWIVBootstrap", 16)
        existing = memory.u32(address)
        request = ((existing + 1) & 0xffffffff) or 1
        memory.write(address, struct.pack("<2I", request, 0))
        deadline = time.monotonic() + timeout
        previous = None
        try:
            while memory.alive() and time.monotonic() < deadline:
                state = game.snapshot()
                completed, accepted = memory.unpack(address + 8, "2I")
                if completed == request and accepted and safe_free_roam(state, allow_safehouse=True):
                    found = slots(directory)
                    if len(found) > 1:
                        raise RuntimeError("Multiple save slots appeared during the opening mission.")
                    if not found and not state["interior"]:
                        break
                    if not found:
                        time.sleep(.25)
                        continue
                    candidate = found[0]
                    stat = candidate.stat()
                    current = (candidate, stat.st_size, stat.st_mtime_ns)
                    if (current == previous and stat.st_size and
                            (state.get("city_access_tier") or 0) >= 3):
                        return candidate
                    previous = current
                elif completed != request:
                    memory.write(address + 4, struct.pack("<I", k32.GetTickCount() & 0xffffffff))
                time.sleep(.25)
            else:
                raise RuntimeError("The opening drive did not reach safe free roam.")
        finally:
            if memory.alive():
                memory.write(address + 4, b"\0" * 4)
    return create_baseline(memory, directory)


def create_baseline(memory, directory, timeout=30):
    game = Game(memory)
    with process_mutex(f"Local\\GrandTheftWalkGTAIVSave-{memory.pid}", "A GTA IV save is already pending."):
        if slots(directory):
            raise RuntimeError("The GTA IV profile already has a save slot.")
        state = game.snapshot()
        if not safe_free_roam(state):
            raise RuntimeError("Wait for outdoor base-game free roam with autosave enabled.")
        if state.get("city_access_tier") is None:
            raise RuntimeError("Update the GTA IV bridge before generating an all-island save.")
        address = module_export(memory, memory.module(BRIDGE), "GTWIVSave", 16)
        request, _, completed, _ = memory.unpack(address, "4I")
        if request != completed:
            raise RuntimeError("The GTA IV bridge already has an outstanding save request.")
        request = ((request + 1) & 0xffffffff) or 1
        memory.write(address + 4, struct.pack("<I", k32.GetTickCount() & 0xffffffff))
        memory.write(address, struct.pack("<I", request))
        deadline = time.monotonic() + timeout
        previous = None
        while memory.alive() and time.monotonic() < deadline:
            completed, accepted = memory.unpack(address + 8, "2I")
            if completed == request:
                if not accepted:
                    raise RuntimeError("GTA IV became unsafe for saving before the request was processed.")
                found = slots(directory)
                if len(found) == 1:
                    candidate = found[0]
                    stat = candidate.stat()
                    current = (candidate, stat.st_size, stat.st_mtime_ns)
                    status = game.bridge_state()
                    if (current == previous and stat.st_size and status and not status["saving"]
                            and (status.get("city_access_tier") or 0) >= 3):
                        return candidate
                    previous = current
            time.sleep(.5)
    raise RuntimeError("The GTA IV bridge did not produce a stable save file.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile_directory", type=Path, help="The selected GTA IV profile's save folder")
    parser.add_argument("--bootstrap", action="store_true", help="Automate the opening mission in a fresh profile")
    args = parser.parse_args()
    memory = Memory(writable=True)
    try:
        create = bootstrap_opening if args.bootstrap else create_baseline
        print(create(memory, args.profile_directory))
    finally:
        memory.close()


if __name__ == "__main__":
    main()
