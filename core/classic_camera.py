"""Per-frame first-person camera anchors for the pinned classic providers."""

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
    pitch: int
    yaw: int
    player_index: int = 0
    matrix_calls: tuple[int, ...] = ()
    swapped_axes_mode: int = 0
    pitch_reset: int = 0
    legacy_cave: int = 0

    def reset_instruction(self, base):
        return b"\xc7\x05" + struct.pack("<I", base + self.pitch) + bytes(4)

    def code(self, base):
        start = base + self.cave
        if self.matrix_calls:
            # Vice City passes the final camera matrix in ECX. Work on a
            # stack copy so the provider's animation matrix stays intact.
            code = bytearray.fromhex("83 ec 50 9c 60 8d 44 24 24 0f 11 40 40")
            for offset in range(0, 64, 16):
                code += bytes((0x0f, 0x10, 0x41, offset, 0x0f, 0x11, 0x40, offset))
        else:
            # III's getter fills the caller-owned matrix and returns it in EAX.
            code = bytearray(b"\xe8" + struct.pack("<i", self.getter - self.cave - 5))
            code += bytes.fromhex("9c 60")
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
                struct.pack_into("<i", code, offset, len(code) - offset - 4)

        code += bytes.fromhex("85 c9")
        code += bytes.fromhex("0f 84") + bytes(4)
        exits.append(len(code) - 4)
        code += b"\x80\xb9" + struct.pack("<I", self.vehicle) + b"\0"
        code += bytes.fromhex("0f 85") + bytes(4)
        exits.append(len(code) - 4)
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
        for offset in no_bob:
            code[offset] = len(code) - offset - 1
        code += bytes.fromhex("d9 58 38")
        angle_scale = self.aim_basis(code, base)
        resolve(exits)
        if self.matrix_calls:
            code += bytes.fromhex("0f 10 44 24 64")
        code += bytes.fromhex("61 9d")
        if self.matrix_calls:
            code += bytes.fromhex("8b cc e8")  # ECX = stack matrix
            code += struct.pack("<i", self.getter - self.cave - len(code) - 4)
            code += bytes.fromhex("8d 64 24 50")
        code += b"\xc3"
        for offsets, value in (
            ((height,), .672),
            ((frequency,), 6.283185307 / 512),
            ((amplitude,), .025),
            (angle_scale, 0.017453292519943295),
        ):
            for offset in offsets:
                struct.pack_into("<I", code, offset, start + len(code))
            code += struct.pack("<f", value)
        return bytes(code)

    def aim_basis(self, code, base):
        """Write a level-roll basis from the provider's pitch and yaw in degrees."""
        code += bytes.fromhex("83 ec 10")
        # FSINCOS leaves cosine on top. Keep cos/sin(yaw), cos/sin(pitch)
        # on the stack, leaving the game's x87 stack balanced.
        scale = []
        for offset, angle in ((0, self.yaw), (8, self.pitch)):
            code += b"\xd9\x05" + struct.pack("<I", base + angle) + b"\xd8\x0d" + bytes(4)
            scale.append(len(code) - 4)
            code += bytes((0xd9, 0xfb, 0xd9, 0x5c, 0x24, offset, 0xd9, 0x5c, 0x24, offset + 4))

        # Use ECX for the forward offset and EDX for the up offset. Vice
        # City's animation mode reads those two vectors in reverse order.
        code += bytes.fromhex("b9 10 00 00 00 ba 20 00 00 00")
        if self.swapped_axes_mode:
            code += b"\x80\x3d" + struct.pack("<I", base + self.swapped_axes_mode) + b"\x04"
            code += bytes.fromhex("75 02 87 ca")

        # Right = (cy, sy, 0), forward = (-sy*cp, cy*cp, sp),
        # up = (sy*sp, -cy*sp, cp).
        code += bytes.fromhex("8b 34 24 89 30 8b 74 24 04 89 70 04 c7 40 08 00 00 00 00")
        for index, output, source, multiplier, negate in (
            (0x08, 0, 4, 8, True),
            (0x08, 4, 0, 8, False),
            (0x08, 8, 12, None, False),
            (0x10, 0, 4, 12, False),
            (0x10, 4, 0, 12, True),
            (0x10, 8, 8, None, False),
        ):
            code += bytes((0xd9, 0x44, 0x24, source))
            if multiplier is not None:
                code += bytes((0xd8, 0x4c, 0x24, multiplier))
            if negate:
                code += bytes.fromhex("d9 e0")
            code += bytes((0xd9, 0x5c, index, output))
        code += bytes.fromhex("83 c4 10")
        return scale

    def install(self, memory, module):
        """Install after the caller verifies the provider's file hash."""
        base = module["base"]
        code = self.code(base)
        if self.cave + len(code) > module["size"]:
            raise RuntimeError("First-person camera anchor is outside the provider")
        cave = memory.read(base + self.cave, len(code))
        if cave not in (bytes(len(code)), code):
            raise RuntimeError("Unexpected first-person camera anchor instruction or padding")

        writes = []
        for call in self.matrix_calls or (self.call,):
            original = b"\xe8" + struct.pack("<i", self.getter - call - 5)
            redirect = b"\xe8" + struct.pack("<i", self.cave - call - 5)
            current = memory.read(base + call, 5)
            # Accept the original III position hook during a controller upgrade.
            legacy = b"\xe8" + struct.pack("<i", self.legacy_cave - call - 5)
            if current == redirect:
                if cave != code:
                    raise RuntimeError("Unexpected first-person camera anchor instruction or padding")
                continue
            if current != original and (not self.legacy_cave or current != legacy):
                raise RuntimeError("Unexpected first-person camera anchor instruction or padding")
            writes.append((base + call + 1, redirect[1:]))
        if self.pitch_reset:
            original = self.reset_instruction(base)
            disabled = b"\x90" * len(original)
            current = memory.read(base + self.pitch_reset, len(original))
            if current == original:
                writes.append((base + self.pitch_reset, disabled))
            elif current != disabled:
                raise RuntimeError("Unexpected first-person camera pitch reset instruction")
        if cave != code:
            memory.write_code(base + self.cave, code)
        for address, value in writes:
            memory.write_code(address, value)
