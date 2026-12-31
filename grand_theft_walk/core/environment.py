"""Weather, clock, and ambient traffic controls for the active game."""

import struct

from grand_theft_walk.core.crowds import MODES
from grand_theft_walk.core.runtime import request_expired
from grand_theft_walk.core.winmemory import RuntimeChanges, k32, module_export


WEATHER = ("clear", "cloudy", "rain", "fog")
HOURS = {"dawn": 6, "noon": 12, "dusk": 18, "midnight": 0}


class Environment:
    def __init__(self, memory, backend, session):
        self.memory = memory
        self.session = session
        config = vars(backend)
        self.classic = config.get("ENVIRONMENT_ADDRESSES")
        self.bridge = None
        self.explode = None
        bridge_name = config.get("BRIDGE") or ("GTW.BackgroundInput.asi" if self.classic else None)
        if bridge_name:
            try:
                module = memory.module(bridge_name)
                if module:
                    self.explode = module_export(memory, module, "GTWExplode", 20)
            except (OSError, RuntimeError, ValueError):
                pass
        if not self.classic and config.get("BRIDGE"):
            try:
                module = memory.module(config["BRIDGE"])
                if module:
                    self.bridge = module_export(memory, module, "GTWEnvironment", 24)
            except (OSError, RuntimeError, ValueError):
                pass  # Older bridges lack these commands.
        self.options = {}
        if self.classic or self.bridge:
            self.options = {"weather": list(WEATHER), "time": list(HOURS), "traffic": list(MODES)}
        self.traffic = "normal"
        self.changes = RuntimeChanges(memory)
        self.last_requests = {}

    def tick(self, settings, playable, position=None):
        if not playable:
            return
        for category, options in self.options.items():
            request = settings.get(category)
            if (not request or request.get("session") != self.session or request_expired(request)
                    or request.get("id") == self.last_requests.get(category)
                    or request.get("mode") not in options):
                continue
            self.apply(category, request["mode"])
            self.last_requests[category] = request["id"]
        if self.bridge and self.traffic != "normal":
            self.send(16, MODES[self.traffic][1])
        request = settings.get("explode")
        if (self.explode and position and request and request.get("session") == self.session
                and request.get("id") != self.last_requests.get("explode") and not request_expired(request)):
            self.memory.write(self.explode + 4, struct.pack("<Ifff", k32.GetTickCount() & 0xffffffff,
                                                           position["x"], position["y"], position["z"]))
            self.memory.write(self.explode, struct.pack("<I", 1))
            self.last_requests["explode"] = request["id"]

    def send(self, offset, value):
        self.memory.write(self.bridge + offset, struct.pack("<II", value, k32.GetTickCount() & 0xffffffff))

    def apply(self, category, mode):
        if category == "traffic":
            if mode == self.traffic:
                return
            if self.classic:
                errors = self.changes.restore()
                if errors:
                    raise OSError(", ".join(errors))
                if mode != "normal":
                    address = self.classic["traffic"]
                    baseline = self.memory.unpack(address, "f")[0]
                    self.changes.patch(address, struct.pack("<f", baseline * MODES[mode][0]))
            elif mode == "normal":
                self.send(16, 0)
            self.traffic = mode
        elif category == "time":
            if self.classic:
                hour, minute = self.classic["time"]
                self.memory.write(minute, b"\0")
                self.memory.write(hour, bytes((HOURS[mode],)))
            else:
                self.send(8, HOURS[mode] + 1)
        elif self.classic:
            old, new, presets = self.classic["weather"]
            weather = struct.pack("<h", presets[WEATHER.index(mode)])
            self.memory.write(old, weather)
            self.memory.write(new, weather)
        else:
            self.send(0, WEATHER.index(mode) + 1)

    def close(self):
        if self.explode:
            self.memory.write(self.explode, bytes(20))
        if self.bridge:
            self.memory.write(self.bridge, bytes(24))
        return self.changes.restore()
