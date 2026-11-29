"""Reversible first-person stabilization for the checksum-pinned ZMenu build.

The camera normally copies an animated head matrix. Getting up and mantling
can move that matrix violently. Anchor its position and offset basis to the
player transform instead, retaining the game's camera aiming and collision.
"""

import hashlib
import math
import struct

CAMERA_MODULE = "ZMenuSA.asi"
CAMERA_MODULE_SHA256 = (
    "b07eb04be443736ea2039ecb6bd4fab64c0eebc2f0e90205f2638d3466595ee1"
)
FIRST_PERSON = 0x582EF2
ROTATE_PLAYER = 0x582F38
# ZMenu adds moveSpeed.z * timestep to the already animated head position.
# On large falls this pushes the eye into the body/ground every frame.
CAMERA_VERTICAL_LEAD = 0x2D1062
CAMERA_VERTICAL_LEAD_ORIGINAL = bytes.fromhex("f3 0f 58 45 80")
CAMERA_VERTICAL_LEAD_DISABLED = b"\x90" * 5
# Unused, zero-filled tail of the verified executable .text page. The thunk
# is installed before redirecting the call and retained inert after unhooking,
# so a game thread already returning from it never executes erased bytes.
CAMERA_ANCHOR_CODE = 0x3B6310
CAMERA_ANCHOR_CALL = 0x2D0D37
CAMERA_ANCHOR_ORIGINAL = bytes.fromhex("e8 d4 e2 d4 ff")
# Offset, original bytes, enabled bytes, unchanged instruction prefix length.
CAMERA_PATCHES = (
    (CAMERA_ANCHOR_CALL, CAMERA_ANCHOR_ORIGINAL,
     b"\xe8" + struct.pack("<i", CAMERA_ANCHOR_CODE - CAMERA_ANCHOR_CALL - 5), 1),
    (CAMERA_VERTICAL_LEAD, CAMERA_VERTICAL_LEAD_ORIGINAL, CAMERA_VERTICAL_LEAD_DISABLED, 0),
)


def anchor_code(base):
    """x86 thiscall Vector-copy replacement at the pinned camera call site.

    ECX = destination; [ESP+4] = animated head position; EBP = camera's
    frame, with its local head matrix at EBP-0x50. Preserve ESI/EDI and ret 4
    exactly like ZMenu's vector constructor. Vehicles retain the original.
    Eye height .8 plus ZMenu's -.128 vertical offset gives .672 above origin.
    """
    start = base + CAMERA_ANCHOR_CODE
    code = bytearray.fromhex("56 57 8b f9 6a ff")  # save ESI/EDI; dest; player -1

    def call(target):
        code.extend(b"\xe8" + struct.pack("<i", target - (start + len(code) + 5)))

    call(base + 0x6B430)  # ZMenu's FindPlayerPed(-1) wrapper
    code.extend(bytes.fromhex("83 c4 04 85 c0 74 00"))
    branches = [len(code) - 1]
    code.extend(bytes.fromhex("f6 80 6d 04 00 00 01 75 00"))  # in vehicle
    branches.append(len(code) - 1)
    code.extend(bytes.fromhex("8b 70 14 85 f6 74 00"))  # player matrix
    branches.append(len(code) - 1)
    code.extend(bytes.fromhex(
        "0f 10 46 10 0f 11 45 b0 "    # forward offset -> root forward
        "0f 10 46 20 0f 11 45 c0 "    # vertical offset -> root up
        "0f 10 06 0f 11 45 d0 "       # horizontal offset -> root right
        "8b 56 30 89 17 "            # destination X
        "8b 56 34 89 57 04 "         # destination Y
        "f3 0f 10 46 38 f3 0f 58 05" # root Z + eye height
    ))
    height_address = len(code)
    code.extend(bytes(4))
    code.extend(bytes.fromhex("f3 0f 11 47 08 8b c7 5f 5e c2 04 00"))
    for branch in branches:
        code[branch] = len(code) - branch - 1
    code.extend(bytes.fromhex("8b cf 8b 44 24 0c 50"))  # fallback: original source
    call(base + 0x1F010)
    code.extend(bytes.fromhex("5f 5e c2 04 00"))
    struct.pack_into("<I", code, height_address, start + len(code))
    code.extend(struct.pack("<f", .8))
    return bytes(code)


class FirstPersonCamera:
    def __init__(self, memory):
        self.mem = memory
        self.bound = None
        self.original = None
        self.enabled = None
        self.error = None
        self.grounded_since = None
        self.player = None
        self.anchor = None

    def rotation_allowed(self, state, now):
        player = (state.get("ped"), state.get("identity"))
        if player != self.player:
            self.player, self.grounded_since = player, None
        if (not state.get("ready") or state.get("in_air")
                or not state.get("standing") or state.get("in_water")
                or state.get("in_vehicle") or state.get("paused")
                or not math.isfinite(state.get("vertical_speed", math.nan))
                or abs(state["vertical_speed"]) > .03):
            self.grounded_since = None
            return False
        if self.grounded_since is None:
            self.grounded_since = now
        # Contact can flicker during a hard landing; wait before owning heading.
        return now - self.grounded_since >= .6

    def apply(self, enabled, rotate_player=True):
        try:
            module = self.mem.module(CAMERA_MODULE)
            if module is None:
                raise RuntimeError("First-person mod is not installed or loaded")
            if self.bound != module:
                if (
                    module["size"] <= ROTATE_PLAYER
                    or hashlib.sha256(module["path"].read_bytes()).hexdigest()
                    != CAMERA_MODULE_SHA256
                ):
                    raise RuntimeError("Unsupported first-person mod version")
                current = tuple(
                    self.mem.byte(module["base"] + offset)
                    for offset in (FIRST_PERSON, ROTATE_PLAYER)
                )
                if any(value not in (0, 1) for value in current):
                    raise RuntimeError("Invalid first-person camera flags")
                for offset, before, _, _ in CAMERA_PATCHES:
                    if self.mem.read(module["base"] + offset, len(before)) != before:
                        raise RuntimeError("Unexpected first-person camera instruction")
                anchor = anchor_code(module["base"])
                cave = self.mem.read(module["base"] + CAMERA_ANCHOR_CODE, len(anchor))
                if cave not in (bytes(len(anchor)), anchor):
                    raise RuntimeError("First-person camera code space is occupied")
                self.anchor = anchor
                self.bound, self.original = module, current
            base = module["base"]
            target = base + CAMERA_ANCHOR_CODE
            writes = []
            for offset, before, after, prefix in CAMERA_PATCHES:
                current = self.mem.read(base + offset, len(before))
                if current not in (before, after):
                    raise RuntimeError("First-person camera instruction changed externally")
                desired = after if enabled else before
                if current != desired:
                    writes.append((base + offset + prefix, desired[prefix:]))
            cave = self.mem.read(target, len(self.anchor))
            if cave not in (bytes(len(self.anchor)), self.anchor):
                raise RuntimeError("First-person camera code space changed externally")
            if enabled and cave != self.anchor:
                self.mem.write_code(target, self.anchor)
            # Install the destination first; redirect only the call's aligned
            # DWORD displacement, keeping its E8 opcode in place.
            for address, data in writes:
                self.mem.write_code(address, data)
            # Forcing the ped to face the camera fights the game's backward input.
            values = (
                ((ROTATE_PLAYER, int(rotate_player)), (FIRST_PERSON, 1))
                if enabled
                else ((FIRST_PERSON, 0), (ROTATE_PLAYER, self.original[1]))
            )
            for offset, value in values:
                if self.mem.byte(base + offset) != value:
                    self.mem.write(base + offset, bytes((value,)))
            self.enabled, self.error = enabled, None
            return True
        except (OSError, RuntimeError, ValueError) as error:
            self.error = str(error)
            return False

    def close(self):
        if self.bound is not None and self.mem.module(CAMERA_MODULE) == self.bound:
            for offset, before, after, prefix in CAMERA_PATCHES:
                address = self.bound["base"] + offset
                if self.mem.read(address, len(after)) == after:
                    self.mem.write_code(address + prefix, before[prefix:])
            for offset, value in zip((FIRST_PERSON, ROTATE_PLAYER), self.original):
                self.mem.write(self.bound["base"] + offset, bytes((value,)))

    def report(self):
        return {
            "available": self.bound is not None,
            "first_person": self.enabled,
            "error": self.error,
        }
