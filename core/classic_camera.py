"""Per-frame position anchors for the two pinned classic camera providers."""

import struct
from dataclasses import dataclass


@dataclass(frozen=True)
class CameraAnchor:
    call: int
    getter: int
    cave: int
    player_info: int
    vehicle: int
    standing: int
    ped_state: int
    move_state: int
    vertical_speed: int
    timer: int
    player_index: int = 0

    def code(self, base):
        start = base + self.cave
        # Call the original getter first. III returns its caller-owned matrix,
        # and Vice City returns a temporary matrix used to build the camera.
        code = bytearray(b"\xe8" + struct.pack("<i", self.getter - self.cave - 5))
        code += bytes.fromhex("9c 60")  # Preserve getter results, including EAX.
        if self.player_index:
            code += (b"\x0f\xb6\x0d" + struct.pack("<I", self.player_index)
                     + bytes.fromhex("69 c9 70 01 00 00 8b 89")
                     + struct.pack("<I", self.player_info))
        else:
            code += b"\x8b\x0d" + struct.pack("<I", self.player_info)
        exits = []

        def branch(opcode, targets):
            code.extend((opcode, 0))
            targets.append(len(code) - 1)

        def resolve(targets):
            for offset in targets:
                code[offset] = len(code) - offset - 1

        code += bytes.fromhex("85 c9")
        branch(0x74, exits)
        code += b"\x80\xb9" + struct.pack("<I", self.vehicle) + b"\0"
        branch(0x75, exits)
        code += bytes.fromhex("8b 51 34 89 50 30 8b 51 38 89 50 34 d9 41 3c")
        code += b"\xd8\x05" + bytes(4)  # Root Z + eye height.
        height = len(code) - 4

        # Add a small vertical pulse only while grounded and walking.
        no_bob = []
        code += b"\xf6\x81" + struct.pack("<I", self.standing) + b"\x01"
        branch(0x74, no_bob)
        code += b"\xf6\x81" + struct.pack("<I", self.standing + 1) + b"\x08"
        branch(0x75, no_bob)
        code += b"\x83\xb9" + struct.pack("<I", self.ped_state) + b"\x01"
        branch(0x77, no_bob)
        code += b"\x83\xb9" + struct.pack("<I", self.move_state) + b"\x04"
        branch(0x75, no_bob)
        code += b"\x8b\x91" + struct.pack("<I", self.vertical_speed)
        code += bytes.fromhex("81 e2 ff ff ff 7f 81 fa") + struct.pack("<f", .03)
        branch(0x77, no_bob)
        code += b"\x8b\x15" + struct.pack("<I", self.timer)
        # 512 ms per pulse. Mask the timer before converting to float.
        code += bytes.fromhex("81 e2 ff 01 00 00 52 db 04 24 5a d8 0d") + bytes(4)
        frequency = len(code) - 4
        code += bytes.fromhex("d9 fe d8 0d") + bytes(4)
        amplitude = len(code) - 4
        code += bytes.fromhex("de c1")
        resolve(no_bob)
        code += bytes.fromhex("d9 58 38")  # Write position only.
        resolve(exits)
        code += bytes.fromhex("61 9d c3")
        for offset, value in ((height, .67), (frequency, 6.283185307 / 512), (amplitude, .018)):
            struct.pack_into("<I", code, offset, start + len(code))
            code += struct.pack("<f", value)
        return bytes(code)

    def install(self, memory, module):
        """Install after the caller verifies the provider's file hash."""
        base = module["base"]
        code = self.code(base)
        if self.cave + len(code) > module["size"]:
            raise RuntimeError("First-person camera anchor is outside the provider")
        original = b"\xe8" + struct.pack("<i", self.getter - self.call - 5)
        redirect = b"\xe8" + struct.pack("<i", self.cave - self.call - 5)
        current = memory.read(base + self.call, 5)
        cave = memory.read(base + self.cave, len(code))
        if current == redirect and cave == code:
            return
        if current != original or cave not in (bytes(len(code)), code):
            raise RuntimeError("Unexpected first-person camera anchor instruction or padding")
        if cave != code:
            memory.write_code(base + self.cave, code)
        memory.write_code(base + self.call + 1, redirect[1:])
