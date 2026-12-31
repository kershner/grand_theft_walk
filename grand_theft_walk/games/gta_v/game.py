"""Translate GTA V's Story Mode bridge into the shared walker services."""

import math
import struct

from grand_theft_walk.core.controls import NativeInput as Input
from grand_theft_walk.core.terrain import TerrainNavigator
from grand_theft_walk.core.winmemory import Memory as ProcessMemory, RuntimeChanges, k32, module_export
from grand_theft_walk.games import Capabilities
from grand_theft_walk.games.gta_v.checkpoint import Autosave


BRIDGE = "GTW.GTAV.asi"
GAME_ID = 4
CAPABILITIES = Capabilities(protection=True, peaceful=True, first_person=True, view=True, jump=True,
                            autosave=True, respawn=True, radio=True)
PROTECT_IN_WATER = True
WALK_KEYS = {"forward": "w", "back": "s", "recovery_approach": "recovery_approach"}
TURN_MULTIPLIER = 2.5
TURN_ALIGNMENT = (.14, .23)
RECOVERY_TUNING = {"first_person_sweep_offsets": (math.pi / 4, math.pi / 2, -math.pi / 4, -math.pi / 2)}
SECONDS_PER_STEP = 1.5
LOOK_MULTIPLIER = 3
BRIDGE_PROTOCOL = 6
WORLD = struct.Struct("<11I7f64s3I")
PROTAGONISTS = {0x9B22DBAF: "Franklin", 0x0D7114C9: "Michael", 0x9B810FA2: "Trevor"}
WEEKDAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
WEATHER = {
    0x97AA0A79: "Sunny", 0x36A83D84: "Clear", 0x30FDAF5C: "Cloudy", 0x10DCF4B5: "Smoggy",
    0xAE737644: "Foggy", 0xBB898D2D: "Overcast", 0x54A69840: "Rain", 0xB677829F: "Thunderstorm",
    0x6DB1A50D: "Clearing", 0xA4CA1326: "Neutral", 0xEFB6EFF6: "Snow", 0x27EA2814: "Blizzard",
    0x23FB812B: "Light snow", 0xAAC9C895: "Snow", 0xC91A3202: "Halloween weather",
}
LOADED, PAUSED, BLOCKED, VEHICLE, AIRBORNE, WATER, DEAD, SWITCHING, ONLINE, CLIMBING = (
    1 << index for index in range(10)
)
LANDING = 1 << 10
RESPAWNING = 1 << 11


class Memory(ProcessMemory):
    address_limit = 1 << 47
    background_control = False

    def __init__(self, writable=False, pid=None):
        super().__init__(writable=writable, pid=pid, game="gta_v")


def make_input(memory):
    return Input(memory, module_name=BRIDGE, game_id=GAME_ID, protocol=BRIDGE_PROTOCOL)


def make_terrain(_memory):
    return TerrainNavigator(None, can_swim=True, detect_sliding=True)


def apply_protection(game, changes, _state):
    if game.protection is None:
        game.protection = module_export(game.mem, game.mem.module(BRIDGE), "GTWProtection", 8)
    game.mem.write(game.protection + 4, struct.pack("<I", k32.GetTickCount() & 0xffffffff))
    changes.patch(game.protection, struct.pack("<I", 1))


def apply_peaceful_mode(game, changes):
    if game.peaceful is None:
        game.peaceful = module_export(game.mem, game.mem.module(BRIDGE), "GTWPeaceful", 8)
    game.mem.write(game.peaceful + 4, struct.pack("<I", k32.GetTickCount() & 0xffffffff))
    changes.patch(game.peaceful, struct.pack("<I", 1))
    return 0  # The native setting applies to the player without editing individual NPCs.


def load_graph(memory):
    return None


def prepare_attach(memory, state_dir):
    from grand_theft_walk.games.gta_v.launch import Startup

    Startup(memory, timeout=600).prepare(state_dir, restore_checkpoint_outdoors=False)


class Game:
    RECOVERY_JUMP_KEY = 'recovery_jump'
    NORMAL_JUMP_KEY = 'normal_jump'
    NORMAL_JUMP_PRESS_SECONDS = .32
    RECOVERY_JUMP_PRESS_SECONDS = .32

    def __init__(self, memory):
        self.mem = memory
        self.world = None
        self.protection = None
        self.peaceful = None
        self.respawn = None

    def snapshot(self):
        unavailable = {"ready": False, "pid": self.mem.pid, "foreground": self.mem.foreground()}
        try:
            if self.world is None:
                module = self.mem.module(BRIDGE)
                if module is None:
                    return dict(unavailable, reason="Waiting for the GTA V Story Mode bridge")
                input_address = module_export(self.mem, module, "GTWInput", 40)
                if self.mem.u32(input_address) != BRIDGE_PROTOCOL:
                    raise RuntimeError("Update the installed GTA V Story Mode bridge and restart GTA V.")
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
         x, y, z, heading, camera_heading, pitch, vertical_speed, place, weekday, clock_minutes, weather) = values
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
            standing=not bool(flags & (AIRBORNE | WATER | LANDING)), in_water=bool(flags & WATER),
            landing=bool(flags & LANDING),
            player_state=int(bool(flags & (DEAD | RESPAWNING))), ped_state=0, interior=interior,
            game_time_ms=timer, vertical_speed=vertical_speed, camera_mode=camera_mode,
            heading=math.radians(heading), camera_heading=math.radians(camera_heading),
            camera_pitch=math.radians(pitch), background_control=self.mem.background_control,
            place=place.split(b"\0", 1)[0].decode("utf-8", errors="replace"),
            weekday=weekday, clock_minutes=clock_minutes, weather_hash=weather,
        )

    def kill_player(self, state):
        if state["controls_disabled"]:
            return False
        try:
            if self.respawn is None:
                self.respawn = module_export(self.mem, self.mem.module(BRIDGE), "GTWRespawn", 20)
            request = ((self.mem.u32(self.respawn) + 1) & 0xffffffff) or 1
            heartbeat = k32.GetTickCount() & 0xffffffff
            self.mem.write(self.respawn + 8, struct.pack("<3I", heartbeat, state["ped"], state["model"]))
            self.mem.write(self.respawn, struct.pack("<I", request))
        except OSError:
            return False
        return True

    @staticmethod
    def location(state):
        directions = ("north", "northwest", "west", "southwest",
                      "south", "southeast", "east", "northeast")
        direction = directions[round(state["camera_heading"] / (math.pi / 4)) % len(directions)]
        result = {"places": [name for name in (state["character"], state["place"]) if name],
                  "heading": direction}
        weekday, minutes = state["weekday"], state["clock_minutes"]
        if 0 <= weekday < len(WEEKDAYS):
            result["date"] = WEEKDAYS[weekday]
        if 0 <= minutes < 24 * 60:
            hours, minutes = divmod(minutes, 60)
            result["time"] = f"{hours % 12 or 12}:{minutes:02d} {'AM' if hours < 12 else 'PM'}"
        if state["weather_hash"] in WEATHER:
            result["weather"] = WEATHER[state["weather_hash"]]
        return result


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
