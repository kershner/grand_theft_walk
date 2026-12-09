"""Remember a safe outdoor location without writing Rockstar saves."""

import math
import sqlite3
import struct

from core.controls import can_control
from core.files import read_state, write_state
from core.winmemory import k32, module_export


AXES = ("x", "y", "z")
OUTDOOR_START = (196.0, -933.0, 30.0)
SAVE_INTERVAL = 15


def read_checkpoint(state_dir, character):
    try:
        record = read_state(state_dir / f"checkpoint-{character.lower()}")
        position = tuple(record["position"])
        heading = record["heading"]
        if (len(position) == 3 and all(-20000 < value < 20000 for value in position)
                and 0 <= heading < 360):
            return position, heading
    except (FileNotFoundError, KeyError, TypeError, ValueError, sqlite3.Error):
        pass
    return None


class Autosave:
    def __init__(self, memory, state_dir):
        self.state_dir = state_dir
        self.last = None
        self.saved_at = float("-inf")
        self.status = "Waiting for a safe outdoor position"

    def tick(self, state, now, enabled):
        if (not enabled or not can_control(state) or not state["standing"]
                or state["interior"] or state["wanted_level"] or abs(state["vertical_speed"]) > 1):
            return False
        character = state["character"]
        position = tuple(state["position"][axis] for axis in AXES)
        if now - self.saved_at < SAVE_INTERVAL and (not self.last or self.last[0] == character):
            return False
        if self.last and character == self.last[0]:
            if math.dist(position, self.last[1]) < 5:
                return False
        path = self.state_dir / f"checkpoint-{character.lower()}"
        try:
            write_state(path, {"position": position, "heading": math.degrees(state["heading"]) % 360})
        except (OSError, sqlite3.Error):
            self.status = "Could not store the walker location"
        else:
            self.last = character, position
            self.status = f"Saved {character}'s walker location"
        self.saved_at = now
        return False

    def report(self):
        return {"supported": True, "status": self.status}

    def close(self):
        pass


def request_restore(memory, module, model, position, heading):
    address = module_export(memory, module, "GTWCheckpoint", 36)
    request = ((memory.u32(address) + 1) & 0xffffffff) or 1
    heartbeat = k32.GetTickCount() & 0xffffffff
    memory.write(address + 8, struct.pack("<III4f", heartbeat, model, 0, *position, heading))
    memory.write(address, struct.pack("<I", request))
    return address + 4, request
