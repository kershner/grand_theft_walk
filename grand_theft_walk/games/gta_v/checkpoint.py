"""Restore the walker location through the GTA V bridge."""

import struct

from grand_theft_walk.core.outdoor_checkpoint import AXES, Autosave, read_checkpoint
from grand_theft_walk.core.winmemory import k32, module_export


OUTDOOR_START = (196.0, -933.0, 30.0)


def request_restore(memory, module, model, position, heading):
    address = module_export(memory, module, "GTWCheckpoint", 36)
    request = ((memory.u32(address) + 1) & 0xffffffff) or 1
    heartbeat = k32.GetTickCount() & 0xffffffff
    memory.write(address + 8, struct.pack("<III4f", heartbeat, model, 0, *position, heading))
    memory.write(address, struct.pack("<I", request))
    return address + 4, request
