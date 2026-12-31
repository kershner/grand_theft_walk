"""Session-local overrides for ambient pedestrian density."""

import struct

from grand_theft_walk.core.runtime import request_expired
from grand_theft_walk.core.winmemory import RuntimeChanges, k32, module_export


MODES = {"sparse": (.35, 1), "normal": (1.0, 0), "busy": (1.5, 2)}
ACTIONS = {"elvis": 1, "beach": 2, "panic": 3, "panic-off": 4}


class Crowds:
    def __init__(self, memory, backend, session):
        self.memory = memory
        self.session = session
        config = vars(backend)
        self.address = config.get("PED_DENSITY")
        self.bridge = self.find_export(config.get("BRIDGE"), "GTWCrowds")
        self.theme = self.find_export("GTW.BackgroundInput.asi", "GTWCrowdAction") if self.address else None
        self.options = list(MODES) if self.address or self.bridge else []
        if self.theme:
            self.options.append("panic")
            if self.find_export("GTW.BackgroundInput.asi", "GTWCrowdPanicOff", 4):
                self.options.append("panic-off")
            if config.get("CROWD_THEME_BRIDGE"):
                self.options.extend(("elvis", "beach"))
        self.changes = RuntimeChanges(memory)
        self.mode = "normal"
        self.last_request = None
        self.recover_panic = config.get("recover_crowd_panic")
        self.panic_off_pending = False

    def find_export(self, bridge, symbol, size=8):
        if bridge:
            try:
                module = self.memory.module(bridge)
                if module is not None:
                    return module_export(self.memory, module, symbol, size)
            except (OSError, ValueError, RuntimeError):
                pass  # Older bridges do not export the optional crowds control.
        return None

    def tick(self, request, playable):
        if not self.options:
            return
        if self.panic_off_pending and playable and not self.memory.u32(self.theme):
            self.recover_panic(self.memory)
            self.panic_off_pending = False
        if (playable and request and request.get("session") == self.session
                and request.get("id") != self.last_request and not request_expired(request)
                and request.get("mode") in self.options):
            mode = request["mode"]
            if mode in ACTIONS:
                self.memory.write(self.theme, struct.pack("<II", ACTIONS[mode], k32.GetTickCount() & 0xffffffff))
                self.panic_off_pending = mode == "panic-off" and self.recover_panic is not None
            elif mode != self.mode:
                if self.address:
                    errors = self.changes.restore()
                    if errors:
                        raise OSError(", ".join(errors))
                    if mode != "normal":
                        baseline = self.memory.unpack(self.address, "f")[0]
                        self.changes.patch(self.address, struct.pack("<f", baseline * MODES[mode][0]))
                elif mode == "normal":
                    self.memory.write(self.bridge, bytes(8))
                self.mode = mode
            self.last_request = request["id"]
        if self.bridge and self.mode != "normal" and playable:
            self.memory.write(self.bridge, struct.pack("<II", MODES[self.mode][1], k32.GetTickCount() & 0xffffffff))

    def close(self):
        if self.bridge:
            self.memory.write(self.bridge, bytes(8))
        if self.theme:
            self.memory.write(self.theme, bytes(8))
        return self.changes.restore()
