"""Translate GTA V's Story Mode bridge into the shared walker services."""

import math
import struct

from core.controls import NativeInput as Input
from core.terrain import TerrainNavigator
from core.winmemory import Memory as ProcessMemory, k32, module_export
from games import Capabilities
from games.gta_v.checkpoint import Autosave


BRIDGE = "GTW.GTAV.asi"
GAME_ID = 4
CAPABILITIES = Capabilities(first_person=True, view=True, jump=True, autosave=True)
WALK_KEYS = {"forward": "w", "back": "s"}
TURN_MULTIPLIER = 2.5
TURN_ALIGNMENT = (.14, .23)
SECONDS_PER_STEP = 1.5
LOOK_MULTIPLIER = 3
RECOVERY_JUMP_SETUP = (1.3, 4., .25)
BRIDGE_PROTOCOL = 3
WORLD = struct.Struct("<11I7f64s")
PROTAGONISTS = {0x9B22DBAF: "Franklin", 0x0D7114C9: "Michael", 0x9B810FA2: "Trevor"}
LOADED, PAUSED, BLOCKED, VEHICLE, AIRBORNE, WATER, DEAD, SWITCHING, ONLINE, CLIMBING = (
    1 << index for index in range(10)
)


class Memory(ProcessMemory):
    address_limit = 1 << 47
    background_control = False

    def __init__(self, writable=False, pid=None):
        super().__init__(writable=writable, pid=pid, game="gta_v")


def make_input(memory):
    return Input(memory, module_name=BRIDGE, game_id=GAME_ID, protocol=BRIDGE_PROTOCOL)


def make_terrain(_memory):
    return TerrainNavigator(None, can_swim=True)


def load_graph(memory):
    return None


def prepare_attach(memory):
    from games.gta_v.launch import Startup

    Startup(memory, timeout=600).wait_for_story_mode()


class Game:
    RECOVERY_JUMP_KEY = 'recovery_jump'
    NORMAL_JUMP_KEY = 'normal_jump'
    RECOVERY_JUMP_PRESS_SECONDS = .32

    def __init__(self, memory):
        self.mem = memory
        self.world = None

    def snapshot(self):
        unavailable = {"ready": False, "pid": self.mem.pid, "foreground": self.mem.foreground()}
        try:
            if self.world is None:
                module = self.mem.module(BRIDGE)
                if module is None:
                    return dict(unavailable, reason="Waiting for the GTA V Story Mode bridge")
                self.world = module_export(self.mem, module, "GTWWorld", WORLD.size)
            for _ in range(3):
                values = WORLD.unpack(self.mem.read(self.world, WORLD.size))
                if not values[0] & 1 and values[0] == self.mem.u32(self.world):
                    break
            else:
                return dict(unavailable, reason="Waiting for a stable GTA V player snapshot")
        except (OSError, ValueError, struct.error):
            return dict(unavailable, reason="Waiting for the GTA V game process")

        (_, heartbeat, flags, ped, model, interior, health, armor, wanted, timer, camera_mode,
         x, y, z, heading, camera_heading, pitch, vertical_speed, place) = values
        age = (k32.GetTickCount() - heartbeat) & 0xffffffff
        if flags & ONLINE:
            return dict(unavailable, reason="The GTA V walker requires Story Mode")
        if not heartbeat or age >= 1000:
            return dict(unavailable, reason="Waiting for GTA V frames", gameplay_suspended=bool(heartbeat))
        if flags & SWITCHING:
            return dict(unavailable, reason="GTA V is switching characters", gameplay_suspended=True)
        if not flags & LOADED or model not in PROTAGONISTS:
            return dict(unavailable, reason="Waiting for the GTA V Story Mode save")
        if not all(math.isfinite(value) for value in (x, y, z, heading, camera_heading, pitch, vertical_speed)):
            return dict(unavailable, reason="Waiting for valid GTA V movement state")
        return dict(
            unavailable, ready=True, position={"x": x, "y": y, "z": z},
            health=0 if flags & DEAD else health, armor=armor, wanted_level=wanted,
            character=PROTAGONISTS[model], model=model, ped=ped, identity=f"{model:x}:{ped:x}",
            paused=bool(flags & PAUSED), controls_disabled=bool(flags & BLOCKED),
            in_vehicle=bool(flags & VEHICLE), in_air=bool(flags & AIRBORNE), climbing=bool(flags & CLIMBING),
            standing=not bool(flags & (AIRBORNE | WATER)), in_water=bool(flags & WATER),
            player_state=int(bool(flags & DEAD)), ped_state=0, interior=interior,
            game_time_ms=timer, vertical_speed=vertical_speed, camera_mode=camera_mode,
            heading=math.radians(heading), camera_heading=math.radians(camera_heading),
            camera_pitch=math.radians(pitch), background_control=self.mem.background_control,
            place=place.split(b"\0", 1)[0].decode("utf-8", errors="replace"),
        )

    @staticmethod
    def location(state):
        directions = ("north", "northwest", "west", "southwest",
                      "south", "southeast", "east", "northeast")
        direction = directions[round(state["camera_heading"] / (math.pi / 4)) % len(directions)]
        return {"places": [name for name in (state["character"], state["place"]) if name],
                "heading": direction}


class FirstPersonCamera:
    def __init__(self, memory):
        self.mem = memory
        self.game = Game(memory)
        self.address = module_export(memory, memory.module(BRIDGE), "GTWCamera", 12)
        self.previous = None
        self.requested = False
        self.changed = False
        self.error = None

    def set_mode(self, mode):
        request = (self.mem.u32(self.address) + 1) & 0xffffffff
        self.mem.write(self.address + 8, struct.pack("<I", mode))
        self.mem.write(self.address, struct.pack("<I", request))

    def apply(self, enabled, rotate_player=True):
        state = self.game.snapshot()
        if not state.get("ready") or state["controls_disabled"] or state["in_vehicle"]:
            return
        current = state["camera_mode"]
        if self.previous is None:
            self.previous = current
            self.requested = current == 4
        if self.requested != enabled:
            self.set_mode(4 if enabled else self.previous if self.previous in (0, 1, 2) else 1)
            self.requested = enabled
            self.changed = True

    def close(self):
        if self.changed:
            self.set_mode(self.previous)

    def report(self):
        return {"supported": True, "active": self.game.snapshot().get("camera_mode") == 4}
