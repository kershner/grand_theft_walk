"""Pinned classic Vice City layout and reversible walking/map changes."""

import logging
import math
import struct
from pathlib import Path

from grand_theft_walk.core.classic import (
    load_destinations as classic_destinations,
    load_zones as classic_zones,
    main_pedestrian_network,
    player_identity,
    read_text_table,
    valid_save,
)
from grand_theft_walk.core.controls import JUMP_SPEED, bind_action_key, can_control, random_hospital
from grand_theft_walk.core.files import sha256
from grand_theft_walk.core.navigation import Node, PedestrianGraph
from grand_theft_walk.core.saves import Autosave as SharedAutosave
from grand_theft_walk.core.winmemory import Memory as ProcessMemory, RuntimeChanges as SharedRuntimeChanges
from grand_theft_walk.games import Capabilities


logger = logging.getLogger(__name__)
CAPABILITIES = Capabilities(protection=True, unlock_map=True, walk_binding=True, walking_pace=True, first_person=True, respawn=True, jump=True, autosave=True, view=True, radio=True)
WALK_KEYS = {"forward": "w", "back": "s"}
# Calibrated native input: roughly 0.2 degrees per mouse unit. Keep the
# 80-unit shared turn limit near 32 degrees/second, with matching view nudges.
TURN_MULTIPLIER = 2
LOOK_MULTIPLIER = -2
WALK_SPEED_MULTIPLIER = 1.0
RECOVERY_TUNING = dict(sweep_probe_seconds=.85, sweep_probe_progress=.35)
JUMP_ACTION = 11
JUMP_KEY = 32  # Space; avoid the game's hardcoded replay shortcuts.

PLAYER_INFO = 0x94AD28
PED_POOL = 0x97F2AC
PED_SIZE = 0x6D8
PED_DENSITY = 0x694DC0  # CPopulation::PedDensityMultiplier.

# Vice City 1.0 ped.dat type indices. FIREMAN has no row in the stock file.
PANIC_PED_TYPES = (
    "CIVMALE", "CIVFEMALE", "COP", "GANG1", "GANG2", "GANG3", "GANG4",
    "GANG5", "GANG6", "GANG7", "GANG8", "GANG9", "EMERGENCY", "FIREMAN",
    "CRIMINAL", None, "PROSTITUTE",
)
PANIC_THREAT = 0xFFFFF


def recover_crowd_panic(memory):
    """Restore a riot inherited from before the bridge captured its baseline."""
    addresses = [memory.u32(0xA0DA64 + kind * 4) + 0x18 for kind in range(4, 21)]
    current = [memory.u32(address) for address in addresses]
    # The native cheat overwrites all 17 masks. Game logic can remove the
    # PLAYER1 bit from individual masks while the riot is active.
    if any((mask | 1) != PANIC_THREAT for mask in current):
        return False

    types = ("PLAYER1", "PLAYER2", "PLAYER3", "PLAYER4", *PANIC_PED_TYPES)
    bits = {kind: 1 << index for index, kind in enumerate(types) if kind}
    bits.update(FIREMAN=0x1000000, PROSTITUTE=0x20000, SPECIAL=0x80000,
                GUN=0x100000, COP_CAR=0x200000, FAST_CAR=0x400000,
                EXPLOSION=0x800000, DEADPEDS=0x2000000)
    threats = {}
    kind = None
    try:
        lines = (memory.exe.parent / "data" / "ped.dat").read_text(encoding="latin-1").splitlines()
    except OSError:
        logging.getLogger(__name__).warning("Could not read Vice City pedestrian data", exc_info=True)
        return False
    for line in lines:
        tokens = line.partition("#")[0].replace(",", " ").split()
        if not tokens:
            continue
        name, *args = tokens
        if name in bits and len(args) == 5:
            kind = name
            threats[kind] = 0
        elif name == "Threat" and kind is not None:
            for target in args:
                if target not in bits:
                    return False
                threats[kind] |= bits[target]
    if any(kind not in threats for kind in PANIC_PED_TYPES if kind not in (None, "FIREMAN")):
        return False
    for kind, address in zip(PANIC_PED_TYPES, addresses):
        memory.write(address, struct.pack("<I", threats.get(kind, 0)))
    memory.write(0x9B5F8C, bytes(4))  # Riot spawn bias persisted in Vice City saves.
    memory.write(0xA10B2E, b"\0")
    return True
ENVIRONMENT_ADDRESSES = {
    "weather": (0xA10AAA, 0xA10A2E, (0, 1, 2, 3)),
    "time": (0xA10B6B, 0xA10B92),
    "traffic": 0x686FC8,
}
CAMERA = 0x7E4688
MENU = 0x869630
PAD = 0x7DBCB0
SCRIPT_SPACE = 0x821280
PATHS = 0x9B6E5C
OBJECT_POOL = 0x94DBE0
OBJECT_SIZE = 0x1A0
CONTROL_ACTIONS = 0x9B5914
BARRIER_MODELS = {590, 2141, 2446, 2447, 3518}
# Main.scm's island bridge/checkpoint closures, with coordinate order normalized.
ISLAND_PATH_REGIONS = (
    (-787.8, -519.4, 10, -657.5, -475.2, 20),
    (-230, -464.5, 10, 165.85, -459.8, 20),
    (-129, 1041.9, 0, -99.8, 1097.4, 30),
    (-258.7, -948.8, 0, -214.6, -920.6, 30),
    (189.8, 230.3, 0, 248, 258.5, 30),
    (-102.3, 84.3, 0, -38, 95.1, 30),
)
COUNTS = 0x537F0
CONNECTIONS = 0x3A980
MAX_NODES = 9650
MAX_CONNECTIONS = 20400
WEATHER = ("clear skies", "cloudy", "rainy", "foggy", "clear skies", "hurricane", "extra colours")


def read_game_text(path):
    data = Path(path).read_bytes()
    if data[:4] != b"TABL" or len(data) < 8:
        raise ValueError("Unsupported Vice City text table")
    size = struct.unpack_from("<I", data, 4)[0]
    main = None
    for at in range(8, 8 + size, 12):
        if at + 12 > len(data):
            raise ValueError("Truncated Vice City table directory")
        if data[at:at + 8].rstrip(b"\0") == b"MAIN":
            main = struct.unpack_from("<I", data, at + 8)[0]
            break
    if main is None:
        raise ValueError("Vice City MAIN text table is missing")
    return read_text_table(data, main)

def load_zones(game_directory, names):
    return classic_zones(Path(game_directory) / "data/navig.zon", names)


SAVE_PREFIX = 0x97509C


class Autosave(SharedAutosave):
    save_prefix = SAVE_PREFIX
    valid_save = staticmethod(valid_save)

    def menu(self):
        return self.mem.u32(MENU + 0xF8) if self.mem.byte(MENU + 0x38) else None

    def safe(self, state):
        if not state.get("ready"):
            return False
        page = self.menu()
        pause_menu = page == 32 and state.get("paused")
        if not (state["player_state"] == 0 and state["health"] > 0
                and not state.get("in_water", False)
                and not state["in_vehicle"] and state["interior"] == 0
                and state["ped_state"] in (0, 1)
                and state["standing"] and not state["in_air"]
                and (not state["paused"] or pause_menu)
                and (not state["controls_disabled"] or pause_menu)):
            return False
        if ((page is not None and not pause_menu)
                or self.mem.byte(MENU + 0x39) or self.mem.byte(MENU + 0x3C)
                or self.mem.byte(0xA10AB2) or self.mem.byte(0xA10B8D)):
            return False
        mission = self.mem.u32(0x978748)
        return (0 <= mission < 34336 and mission % 4 == 0
                and (not mission or (mission >= 8 and self.mem.u32(SCRIPT_SPACE + mission) != 1)))


class Game:
    def __init__(self, memory, zones=None):
        self.mem = memory
        self.names = read_game_text(memory.exe.parent / "TEXT/american.gxt") if zones is None else {}
        self.zones = load_zones(memory.exe.parent, self.names) if zones is None else zones

    def identity(self, ped):
        return player_identity(self.mem, ped, PED_POOL, PED_SIZE)

    def snapshot(self):
        try:
            return self._snapshot()
        except (OSError, ValueError, struct.error):
            return {"ready": False, "pid": self.mem.pid, "reason": "Waiting for the Vice City world to settle"}

    def _snapshot(self):
        mem = self.mem
        if mem.byte(MENU + 0x39) or mem.byte(MENU + 0x3C):
            return {"ready": False, "pid": mem.pid, "reason": "Vice City is loading"}
        ped = mem.u32(PLAYER_INFO)
        identity = self.identity(ped) if ped else None
        if not identity:
            return {"ready": False, "pid": mem.pid, "reason": "Waiting for the Vice City world"}
        block = mem.read(ped, PED_SIZE)
        position = struct.unpack_from("<3f", block, 0x34)
        health, armor = struct.unpack_from("<2f", block, 0x354)
        if not all(math.isfinite(value) for value in (*position, health, armor)):
            return {"ready": False, "pid": mem.pid, "reason": "Invalid Vice City player state"}
        active = mem.byte(CAMERA + 0x76)
        if active > 2:
            return {"ready": False, "pid": mem.pid, "reason": "Waiting for the Vice City camera"}
        cam = CAMERA + 0x188 + active * 0x1CC
        front = mem.unpack(cam + 0x168, "3f")
        heading_value = struct.unpack_from("<f", block, 0x374)[0]
        vertical_speed = struct.unpack_from("<f", block, 0x78)[0]
        if not all(math.isfinite(value) for value in (*front, heading_value, vertical_speed)):
            return {"ready": False, "pid": mem.pid, "reason": "Invalid Vice City movement state"}
        heading = math.atan2(-front[0], front[1])
        pitch = math.atan2(front[2], math.hypot(front[0], front[1]))
        wanted = struct.unpack_from("<I", block, 0x5F4)[0]
        flags = block[0x14C:0x14E]
        if mem.u32(PLAYER_INFO) != ped or self.identity(ped) != identity:
            return {"ready": False, "pid": mem.pid, "reason": "Vice City player changed"}
        return {
            "ready": True, "pid": mem.pid, "ped": ped, "identity": identity,
            "player_info": PLAYER_INFO,
            "position": dict(zip(("x", "y", "z"), position)),
            "heading": heading_value,
            "camera_heading": heading, "camera_pitch": pitch,
            "standing": bool(flags[0] & 1), "in_air": bool(flags[1] & 8),
            "in_water": bool(block[0x54] & 4 or block[0x156] & 1),
            "drowning": bool(block[0x156] & 1),
            "vertical_speed": vertical_speed,
            "health": health, "armor": armor,
            "max_health": mem.byte(PLAYER_INFO + 0x143),
            "interior": mem.u32(0x978810),
            "in_vehicle": bool(block[0x3AC]),
            "player_state": mem.byte(PLAYER_INFO + 0xCC),
            "ped_state": struct.unpack_from("<I", block, 0x244)[0],
            "move_state": struct.unpack_from("<I", block, 0x24C)[0],
            "wanted_pointer": wanted,
            "wanted_level": mem.u32(wanted + 0x20) if wanted else None,
            "paused": bool(mem.byte(0xA10B36) or mem.byte(0xA10B76)),
            "controls_disabled": bool(mem.unpack(PAD + 0xF0, "H")[0]),
            "foreground": mem.foreground(),
            "background_control": getattr(mem, "background_control", False),
            "game_time_ms": mem.u32(0x974B2C),
            "cutscene": bool(mem.byte(0xA10AB2)),
        }

    def kill_player(self, state):
        """Let the native death/hospital sequence handle the current player."""
        if not state.get("ready"):
            return False
        ped = state["ped"]
        if (self.mem.u32(PLAYER_INFO) != ped
                or self.identity(ped) != state["identity"]
                or self.mem.byte(PLAYER_INFO + 0xCC) != 0):
            return False
        health = self.mem.unpack(ped + 0x354, "f")[0]
        if not math.isfinite(health) or health <= 0:
            return False
        random_hospital(self.mem, "vice_city")
        self.mem.write(ped + 0x354, struct.pack("<f", 0.0))
        return True

    def boost_jump(self, state):
        """Tune native takeoff once, preserving horizontal motion and gravity."""
        if not state.get("ready") or not state.get("in_air") or state.get("standing"):
            return False
        ped = state["ped"]
        if self.mem.u32(PLAYER_INFO) != ped or self.identity(ped) != state["identity"]:
            return False
        if self.mem.byte(ped + 0x14C) & 1 or not self.mem.byte(ped + 0x14D) & 8:
            return False
        speed = self.mem.unpack(ped + 0x78, "f")[0]
        if not math.isfinite(speed) or speed <= 0:
            return False
        self.mem.write(ped + 0x78, struct.pack("<f", JUMP_SPEED))
        return True

    def location(self, state):
        point = tuple(state["position"][axis] for axis in ("x", "y", "z"))
        names = [name for name, b in self.zones if all(b[i] <= point[i] <= b[i + 3] for i in range(3))]
        hour, minute = self.mem.byte(0xA10B6B), self.mem.byte(0xA10B92)
        weather = self.mem.unpack(0xA10A2E, "h")[0]
        compass = ("north", "northwest", "west", "southwest", "south", "southeast", "east", "northeast")
        return {
            "places": (names[:1] + ["Vice City"]) if names else ["Vice City"],
            "time": f"{hour % 12 or 12}:{minute:02} {'AM' if hour < 12 else 'PM'}",
            "period": "night" if hour < 6 or hour >= 20 else "morning" if hour < 12 else "afternoon" if hour < 18 else "evening",
            "weather": WEATHER[weather] if 0 <= weather < len(WEATHER) else "weather unavailable",
            "heading": compass[round(state["heading"] / (math.pi / 4)) % 8],
            "indoors": state["interior"] != 0,
        }


# Keep native cars visible through the 100–120-unit on-screen spawn band.
# The otherwise unused vehicle fade-distance slot carries the car-only detail
# threshold so the boat and helicopter callbacks can keep their own threshold.
VEHICLE_RENDER_PATCHES = (
    (0x5818B7, b"\xd9\x05", 0x69A1DC, 0x68AC70),  # Visibility: 90 -> 125
    (0x5818CB, b"\xd9\x05", 0x69A1E0, 0x69A1DC),  # Detail slot: 100 -> 90
    (0x582166, b"\xd8\x1d", 0x974B00, 0x97508C),  # High-detail body
    (0x5822B6, b"\xd8\x1d", 0x974B00, 0x97508C),  # High-detail windows
    (0x5824E6, b"\xd8\x1d", 0x974B00, 0x97508C),  # Low-detail body
)
VEHICLE_FADE_IN = 0x5B45AD
VEHICLE_WHEEL_LOD = 0x5826C0
# RenderWheelAtomicCB selects wheel geometry independently of the car body.
# Scale its distance by 70/90 so the stock 70-unit wheel limit follows the
# 90-unit body transition. Preserve both camera distance multipliers and the
# original GetAtomicFromDistance call, including its stack argument.
VEHICLE_WHEEL_LOD_ORIGINAL = bytes.fromhex(
    "d9 ee d9 05 78 f4 77 00 d9 fa 8b 08 d9 1c 24 d9 04 24 dd d1"
    " d8 0d 78 47 7e 00 50 d8 35 7c 47 7e 00 d9 1c 24 dd d8"
)
VEHICLE_WHEEL_LOD_ALIGNED = bytes.fromhex(
    "8b 08 d9 05 78 f4 77 00 d9 fa"  # Load model info and take sqrt of distance squared.
    " d8 0d 78 47 7e 00 d8 35 7c 47 7e 00"  # Apply the original camera multipliers.
    " d8 0d d8 a1 69 00 d8 35 dc a1 69 00"  # Multiply by 70 and divide by 90.
    " 50 d9 1c 24"  # Push the wheel LOD lookup distance.
)


def fix_vehicle_pop_in(memory):
    """Apply the traffic rendering changes to Vice City's pinned executable."""
    patches = [
        (address, opcode, struct.pack("<I", old), struct.pack("<I", new))
        for address, opcode, old, new in VEHICLE_RENDER_PATCHES
    ]
    # At the managed 30 FPS cap, 8 alpha units per frame gives roughly a
    # one-second fade-in, matching the existing fade-out speed.
    patches.append((VEHICLE_FADE_IN, b"\x83\xc0", b"\x10", b"\x08"))
    patches.append((VEHICLE_WHEEL_LOD, b"", VEHICLE_WHEEL_LOD_ORIGINAL, VEHICLE_WHEEL_LOD_ALIGNED))
    if (memory.read(0x68AC70, 4) != struct.pack("<f", 125.0)
            or memory.read(0x69A1D8, 4) != struct.pack("<f", 70.0)
            or memory.read(0x69A1DC, 4) != struct.pack("<f", 90.0)):
        raise RuntimeError("Unexpected Vice City vehicle distance constants.")

    pending = []
    for address, opcode, old, new in patches:
        instruction = memory.read(address, len(opcode) + len(old))
        if instruction == opcode + old:
            pending.append((address + len(opcode), new))
        elif instruction != opcode + new:
            raise RuntimeError(f"Unexpected Vice City vehicle instruction at {address:#x}.")

    for address, new in pending:
        memory.write_code(address, new)
    if pending:
        logger.info("Vice City traffic rendering patched: 125 visibility, 90 body and wheel detail cutoff, slower fade-in.")


class Memory(ProcessMemory):
    def __init__(self, writable=False, pid=None):
        super().__init__(writable=writable, pid=pid, game="vice_city")
        try:
            # Plugin-SDK's classic 1.0 discriminator. This permits inspection,
            # plus the pinned executable hash checked by ProcessMemory.
            if self.read(0x667BF0, 4) != bytes.fromhex("5589e553"):
                raise RuntimeError("Vice City's classic 1.0 runtime signature does not match.")
            if writable:
                fix_vehicle_pop_in(self)
        except Exception:
            self.close()
            raise

def read_graph(data):
    if len(data) < COUNTS + 12:
        raise ValueError("Truncated Vice City path graph")
    total, cars, pedestrians = struct.unpack_from("<3I", data, COUNTS)
    if total != cars + pedestrians or not 0 < total <= MAX_NODES:
        raise ValueError("Vice City's pedestrian graph is not initialized")
    nodes = []
    for index in range(cars, total):
        at = index * 20
        x, y, z = struct.unpack_from("<3h", data, at + 4)
        first = struct.unpack_from("<H", data, at + 12)[0]
        flags = data[at + 16]
        count = flags & 15
        if first + count > MAX_CONNECTIONS:
            raise ValueError("Invalid Vice City path connection range")
        if flags & 0x60 or data[at + 17] & 1:
            continue  # Disabled/between-level/water nodes cannot be walked.
        links = []
        for link in range(first, first + count):
            address = struct.unpack_from("<H", data, CONNECTIONS + link * 2)[0]
            target = address & 0x3FFF
            if cars <= target < total:
                links.append(((0, target), bool(address & 0x8000)))
        nodes.append(Node((0, index), (x / 8, y / 8, z / 8), tuple(links)))
    graph = PedestrianGraph(nodes)
    if not graph.nodes:
        raise ValueError("No connected Vice City pedestrian paths found")
    return graph


def load_graph(memory):
    return read_graph(memory.read(PATHS, COUNTS + 12))


def load_destinations(game_directory, graph, read_text):
    return classic_destinations(game_directory, graph, read_text, load_zones, "Vice City")


class RuntimeChanges(SharedRuntimeChanges):
    """Restore owned bits only while their object/path allocation still matches."""

    def valid_guard(self, guard):
        if guard is None:
            return True
        kind, *values = guard
        if kind == "paths":
            return self.mem.unpack(PATHS + COUNTS, "3I") == tuple(values)
        if kind in ("ped", "wanted"):
            ped, identity, *wanted = values
            return (self.mem.u32(PLAYER_INFO) == ped
                    and player_identity(self.mem, ped, PED_POOL, PED_SIZE) == identity
                    and (not wanted or self.mem.u32(ped + 0x5F4) == wanted[0]))
        pool, objects, bitmap, slot, generation, identity = values
        return (self.mem.u32(OBJECT_POOL) == pool
                and self.mem.unpack(pool, "2I") == (objects, bitmap)
                and self.mem.byte(bitmap + slot) == generation
                and self.mem.read(objects + slot * OBJECT_SIZE + 0x5A, 4) == identity)


def apply_protection(game, changes, state):
    """Protect the current living player without changing NPC behavior."""
    if not state.get("ready"):
        return
    mem, ped = game.mem, state["ped"]
    guard = ("ped", ped, state["identity"])
    if not changes.valid_guard(guard) or mem.byte(PLAYER_INFO + 0xCC) != 0:
        return
    if state.get("in_water") or mem.byte(ped + 0x54) & 4 or mem.byte(ped + 0x156) & 1:
        changes.restore()
        return
    health = mem.unpack(ped + 0x354, "f")[0]
    if not math.isfinite(health) or health <= 0:
        return
    # Explosion, bullet, fire, collision/fall, melee and non-player damage.
    changes.patch(ped + 0x52, b"\x02", b"\x02", guard)
    changes.patch(ped + 0x53, b"\x3e", b"\x3e", guard)
    changes.patch(ped + 0x154, b"\x02", b"\x02", guard)  # No critical hits.
    changes.patch(PLAYER_INFO + 0x140, b"\x01")  # Infinite sprint; fixed player-info storage.
    changes.patch(PLAYER_INFO + 0x142, b"\x01")  # Fireproof.
    maximum = max(100, mem.byte(PLAYER_INFO + 0x143))
    if health < maximum and changes.valid_guard(guard):
        mem.write(ped + 0x354, struct.pack("<f", maximum))
    wanted = mem.u32(ped + 0x5F4)
    if not wanted:
        return
    wanted_guard = ("wanted", ped, state["identity"], wanted)
    # Zero crime multiplier prevents new chaos; clear existing wanted values
    # and queued crimes as gameplay state, without restoring a previous chase.
    changes.patch(wanted + 0x14, struct.pack("<f", 0), guard=wanted_guard)
    for offset in (0, 4, 0x20, 0x24, *(0x28 + index * 0x1C for index in range(16))):
        if not changes.valid_guard(wanted_guard):
            return
        if mem.u32(wanted + offset):
            mem.write(wanted + offset, b"\0" * 4)


def bind_walk_key(game, changes):
    """Bind W/S to their native actions; Vice City has no keyboard walk modifier."""
    data = game.mem.read(CONTROL_ACTIONS, 44 * 32)
    for action, key in ((3, ord("W")), (4, ord("S"))):
        for other in range(3, 7):
            if other == action:
                continue
            for keyboard in (0, 1):
                at = other * 32 + keyboard * 8
                if struct.unpack_from("<I", data, at)[0] == key:
                    changes.patch(CONTROL_ACTIONS + at, struct.pack("<I", 1056))
        changes.patch(CONTROL_ACTIONS + action * 32, struct.pack("<II", key, 1))


def bind_jump_key(game, changes):
    """Temporarily own Space in both keyboard binding columns."""
    bind_action_key(game.mem, changes, CONTROL_ACTIONS, 44, JUMP_ACTION, JUMP_KEY)


class WalkingPace:
    """Cap the native walk/run blend while grounded, without scaling velocity."""

    def __init__(self, memory, multiplier):
        if not math.isfinite(multiplier) or not 0.1 <= multiplier <= 1:
            raise ValueError("Walking speed multiplier must be between 0.1 and 1.0")
        self.mem = memory
        self.limit = multiplier
        self.game = Game(memory)

    def tick(self, state, moving):
        if not moving or not state.get("ready"):
            return
        if (self.mem.u32(PLAYER_INFO) != state["ped"]
                or self.game.identity(state["ped"]) != state["identity"]):
            return
        address = state["ped"] + 0x5FC
        speed = self.mem.unpack(address, "f")[0]
        if self.limit < speed <= 3:
            self.mem.write(address, struct.pack("<f", self.limit))


def island_path_changes(data):
    total, cars, pedestrians = struct.unpack_from("<3I", data, COUNTS)
    if total != cars + pedestrians or not 0 < total <= MAX_NODES:
        raise ValueError("Vice City's path graph is not initialized")
    pending = []
    reopened = set()
    for index in range(total):
        at = index * 20
        if not data[at + 16] & 0x20 or data[at + 17] & 1:
            continue
        point = tuple(value / 8 for value in struct.unpack_from("<3h", data, at + 4))
        if any(all(bounds[i] <= point[i] <= bounds[i + 3] for i in range(3))
               for bounds in ISLAND_PATH_REGIONS):
            pending.append(index)
            reopened.add(index)
    # Match CPathFind::SwitchOffNodeAndNeighbours: propagate along disabled
    # chains until a junction, without opening unrelated closed building paths.
    while pending:
        index = pending.pop()
        at = index * 20
        count = data[at + 16] & 15
        if count >= 3:
            continue
        first = struct.unpack_from("<H", data, at + 12)[0]
        if first + count > MAX_CONNECTIONS:
            raise ValueError("Invalid Vice City bridge path links")
        for link in range(first, first + count):
            target = struct.unpack_from("<H", data, CONNECTIONS + link * 2)[0] & 0x3FFF
            if not 0 <= target < total:
                raise ValueError("Invalid Vice City bridge path target")
            flags = data[target * 20 + 16]
            if (target not in reopened and flags & 0x20 and flags & 15 < 3
                    and not data[target * 20 + 17] & 1):
                reopened.add(target)
                pending.append(target)
    return {index: (0x60 if index in reopened else 0x40)
            for index in range(total)
            if index in reopened or data[index * 20 + 16] & 0x40}


def unlock_regions(game, changes):
    mem = game.mem
    data = mem.read(PATHS, COUNTS + 12)
    counts = struct.unpack_from("<3I", data, COUNTS)
    for index, mask in island_path_changes(data).items():
        changes.patch(PATHS + index * 20 + 16, b"\0", bytes([mask]), ("paths", *counts))
    pool = mem.u32(OBJECT_POOL)
    if not pool:
        return 0
    objects, bitmap, count = mem.unpack(pool, "3I")
    if not 0 < count <= 10000:
        raise ValueError("Invalid Vice City object pool")
    barriers = 0
    for slot, generation in enumerate(mem.read(bitmap, count)):
        if generation & 0x80:
            continue
        address = objects + slot * OBJECT_SIZE
        identity = mem.read(address + 0x5A, 4)
        model = struct.unpack_from("<H", identity, 2)[0]
        if model not in BARRIER_MODELS:
            continue
        guard = ("object", pool, objects, bitmap, slot, generation, identity)
        # Preserve the objects and script handles, just as in San Andreas.
        changes.patch(address + 0x51, b"\0\0", b"\x01\x04", guard)
        barriers += 1
    return barriers


def unlock_interiors(game, changes):
    # Vice City lacks San Andreas's entry/exit portal pool. Interior support is
    # separate from opening the island roadblocks and is not enabled here.
    return 0


CAMERA_MODULE = "FirstPerson.asi"
CAMERA_MODULE_SHA256 = "b63145e7f5c13e893aa4e38a765d58eba3857831f4fd3a45c6f4ea80601806aa"
ON_FOOT_NEAR_CLIP_LOAD = 0x8B26
ON_FOOT_NEAR_CLIP_SETTING = 0x1D37BC
VEHICLE_NEAR_CLIP_SETTING = 0x1D37C0
DEFAULT_NEAR_CLIP = 0.1  # Managed FirstPerson.cfg value for both camera modes.
LEGACY_ON_FOOT_NEAR_CLIP_CONSTANT = 0x2A320
PED_ZOOM_INDICATOR = 0x7E4688 + 0x164
CONTROL_METHOD = MENU + 0x5B
MOUSE_THIRD_PERSON = 0xA10B4C
ACTIVE = 0x1D2EA6


def initialize_camera_near_clip(memory, module):
    """Repair invalid clip settings and migrate the old on-foot override."""
    base = module["base"]
    address = base + ON_FOOT_NEAR_CLIP_LOAD
    opcode = b"\xf3\x0f\x10\x05"  # movss xmm0, dword ptr [absolute address]
    setting = struct.pack("<I", base + ON_FOOT_NEAR_CLIP_SETTING)
    legacy = struct.pack("<I", base + LEGACY_ON_FOOT_NEAR_CLIP_CONSTANT)
    instruction = memory.read(address, 8)
    if instruction != opcode + setting:
        if (instruction != opcode + legacy
                or memory.read(base + LEGACY_ON_FOOT_NEAR_CLIP_CONSTANT, 4) != struct.pack("<f", 0.3)):
            raise RuntimeError("Unexpected Vice City first-person near clip instruction or constant")

    repair_camera_near_clip_settings(memory, base)
    if instruction == opcode + legacy:
        memory.write_code(address + len(opcode), setting)
        logger.info("Vice City on-foot first-person near clip restored to the mod setting.")


def repair_camera_near_clip_settings(memory, base):
    # A config reload can replace the near planes after the initial attach.
    clips = memory.unpack(base + ON_FOOT_NEAR_CLIP_SETTING, "2f")
    for offset, clip in zip((ON_FOOT_NEAR_CLIP_SETTING, VEHICLE_NEAR_CLIP_SETTING), clips):
        if not math.isfinite(clip) or clip <= 0:
            memory.write(base + offset, struct.pack("<f", DEFAULT_NEAR_CLIP))
            logger.info("Vice City first-person near clip repaired at mod offset %#x.", offset)


class FirstPersonCamera:
    def __init__(self, memory):
        self.mem = memory
        self.bound = self.original = self.last_written = None
        self.error = None
        self.input_changes = RuntimeChanges(memory)

    def apply(self, enabled, rotate_player=True):
        # This plugin handles character rotation internally.
        try:
            module = self.mem.module(CAMERA_MODULE)
            if module is None:
                raise RuntimeError("First-person mod is not installed or loaded")
            if module != self.bound:
                if (module["size"] < VEHICLE_NEAR_CLIP_SETTING + 4
                        or sha256(module["path"])
                        != CAMERA_MODULE_SHA256):
                    raise RuntimeError("Unsupported first-person mod version")
                self.bound = self.original = self.last_written = None
                if self.mem.byte(module["base"] + ACTIVE) not in (0, 1):
                    raise RuntimeError("Invalid first-person camera flag")
                initialize_camera_near_clip(self.mem, module)
                self.bound = module
            if enabled:
                repair_camera_near_clip_settings(self.mem, module["base"])
            if not can_control(Game(self.mem, zones=[]).snapshot()):
                return False
            # Keep the provider's head-relative position and render matrix.
            current = self.mem.unpack(PED_ZOOM_INDICATOR, "f")[0]
            if not math.isfinite(current) or current not in (0, 1, 2, 3, 4):
                raise RuntimeError("Invalid native camera selector")
            # The provider disables itself in Classic controls, and the native
            # third-person camera ignores our mouse deltas when mouse mode is off.
            # Own both settings temporarily so every camera perspective works.
            if (self.mem.byte(CONTROL_METHOD) not in (0, 1)
                    or self.mem.byte(MOUSE_THIRD_PERSON) not in (0, 1)):
                raise RuntimeError("Invalid native camera input mode")
            self.input_changes.patch(CONTROL_METHOD, b"\0")
            self.input_changes.patch(MOUSE_THIRD_PERSON, b"\x01")
            if self.original is None:
                self.original = current
            third = self.original if self.original in (1, 2) else 2.0
            target = 3.0 if enabled else third
            if current != target:
                self.mem.write(PED_ZOOM_INDICATOR, struct.pack("<f", target))
                self.last_written = target
            self.error = None
            return True
        except (OSError, RuntimeError, ValueError) as error:
            self.error = str(error)
            return False

    def close(self):
        if (self.original is not None and self.last_written is not None
                and self.mem.module(CAMERA_MODULE) == self.bound
                and self.mem.unpack(PED_ZOOM_INDICATOR, "f")[0] == self.last_written):
            self.mem.write(PED_ZOOM_INDICATOR, struct.pack("<f", self.original))
        self.input_changes.restore()

    def report(self):
        available = self.bound is not None and self.mem.module(CAMERA_MODULE) == self.bound
        return {"available": available,
                "first_person": bool(self.mem.byte(self.bound["base"] + ACTIVE)) if available else None,
                "error": self.error}
