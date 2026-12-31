"""Walker telemetry for the pinned GTA IV Complete Edition Steam build."""

import math
import struct

from grand_theft_walk.core.controls import NativeInput
from grand_theft_walk.core.outdoor_checkpoint import Autosave
from grand_theft_walk.core.terrain import TerrainNavigator
from grand_theft_walk.core.winmemory import Memory as ProcessMemory, RuntimeChanges, k32, module_export
from grand_theft_walk.games import Capabilities


# GTAIV.exe 1.2.0.59 / Steam 14009960. Layout reference:
# https://github.com/55openoi/GTAIV-Trainers/blob/HEAD/shared/gta4_12059.h
PLAYER_IN_FOCUS = 0xC36F14
PLAYERS = 0xDA8808
PAUSE_FLAGS = 0xD73590
# GET_CURRENT_EPISODE reads this global in the pinned executable.
CURRENT_EPISODE = 0xDD6FD4
PLAYER_PED = 0x598
PED_MATRIX = 0x20
MATRIX_POSITION = 0x30
PED_HEALTH = 0x1F0
PED_FLAGS = 0x26C
PED_HEADING = 0xAA0
PED_ARMOR = 0xB84
PLAYER_WANTED_LEVEL = 0x3F4
BRIDGE = "GTW.GTAIV.asi"
WORLD = struct.Struct("<8I2f")
LOCATION = struct.Struct("<3i64s64s")
WEEKDAYS = ("Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
WEATHER = ("Clear", "Sunny", "Sunny and windy", "Cloudy", "Rain", "Drizzle", "Fog",
           "Thunderstorms", "Clear", "Sunny and windy")
(WORLD_LOADED, WORLD_BLOCKED, WORLD_VEHICLE, WORLD_AIRBORNE, WORLD_WATER,
 WORLD_MISSION, WORLD_SAVING, WORLD_AUTOSAVE_OFF, WORLD_CAMERA, WORLD_INPUT,
 WORLD_RESPAWNING, WORLD_PROTECTED, WORLD_FRIENDLY) = (1 << bit for bit in range(13))
CAPABILITIES = Capabilities(view=True, first_person=True, jump=True, respawn=True, protection=True, peaceful=True, autosave=True, radio=True)
PROTECT_IN_WATER = True
SWIMMING_IDLE_RESPAWN = True
WALK_KEYS = {"forward": "w", "back": "s", "walk": "left alt"}
TURN_ALIGNMENT = (.14, .23)
MANUAL_TURN_MULTIPLIER = 3
LOOK_STEP_MULTIPLIER = 3
RECOVERY_TUNING = dict(jump_backup_distance=2.5, sweep_probe_seconds=.47,
                       sweep_probe_progress=.20, sweep_acceleration=200,
                       sweep_attempt=2, sweep_headings=6)


def load_graph(_memory):
    return None


def make_input(memory):
    return NativeInput(memory, module_name=BRIDGE, game_id=5)


def make_terrain(_memory):
    return TerrainNavigator(None, can_swim=True, detect_sliding=True)


def refresh_modifier(game, changes, symbol):
    mem = game.mem
    address = game.modifiers.get(symbol)
    if address is None:
        module = mem.module(BRIDGE)
        if not module:
            raise RuntimeError("The GTA IV modifier bridge is missing.")
        address = module_export(mem, module, symbol, 8)
        game.modifiers[symbol] = address
    mem.write(address + 4, struct.pack("<I", k32.GetTickCount() & 0xffffffff))
    changes.patch(address, struct.pack("<I", 1))


def apply_protection(game, changes, _state):
    refresh_modifier(game, changes, "GTWIVProtection")


def apply_peaceful_mode(game, changes):
    refresh_modifier(game, changes, "GTWIVPeaceful")
    return 0


def prepare_attach(memory, _state_dir):
    from grand_theft_walk.games.gta_iv.launch import Startup

    startup = Startup(memory, timeout=100)
    state = startup.wait_for_walk()
    if state["interior"]:
        startup.exit_apartment()
        startup.wait_for_walk(outdoors=True)


class Memory(ProcessMemory):
    def __init__(self, writable=False, pid=None):
        super().__init__(writable=writable, pid=pid, game="gta_iv")


class Game:
    LEDGE_DROP_KEY = "s"
    NORMAL_JUMP_KEY = "normal_jump"
    RECOVERY_JUMP_KEY = "recovery_jump"
    NORMAL_JUMP_PRESS_SECONDS = .3
    RECOVERY_JUMP_PRESS_SECONDS = .3

    def ledge_pull_up_candidate(self, state):
        # The bridge exposes stationary airborne movement, but no climb task ID.
        return state.get('bridge_ready', False)

    def __init__(self, memory):
        self.mem = memory
        self.base = None
        self.world_address = None
        self.respawn_address = None
        self.modifiers = {}

    def bridge_state(self):
        mem = self.mem
        if self.world_address is None:
            module = mem.module(BRIDGE)
            if not module:
                return {}
            self.world_address = module_export(mem, module, "GTWIVWorld", WORLD.size)
        for _ in range(3):
            values = WORLD.unpack(mem.read(self.world_address, WORLD.size))
            sequence, version, heartbeat, flags, episode, timer, ped, interior, yaw, pitch = values
            if sequence & 1 or sequence != mem.u32(self.world_address):
                continue
            if version not in (1, 2, 3, 4) or not heartbeat or (k32.GetTickCount() - heartbeat) & 0xffffffff >= 1000:
                return {}
            tier = mem.unpack(self.world_address + WORLD.size, "i")[0] if version >= 2 else -1
            velocity = mem.unpack(self.world_address + WORLD.size + 4, "f")[0] if version >= 3 else 0
            location = {}
            if version >= 4:
                weekday, minutes, weather, street, zone = LOCATION.unpack(
                    mem.read(self.world_address + WORLD.size + 8, LOCATION.size))
                location = {"weekday": weekday, "clock_minutes": minutes, "weather_id": weather,
                            "street": street.split(b"\0", 1)[0].decode("cp1252", errors="replace").strip(),
                            "zone": zone.split(b"\0", 1)[0].decode("cp1252", errors="replace").strip()}
            if sequence != mem.u32(self.world_address):
                continue
            in_water = bool(flags & WORLD_WATER)
            return {"bridge_ready": bool(flags & WORLD_LOADED), "bridge_episode": episode,
                    "bridge_ped": ped,
                    "input_ready": bool(flags & WORLD_INPUT),
                    "city_access_tier": tier if tier >= 0 else None,
                    "game_time_ms": timer,
                    "controls_disabled": bool(flags & (WORLD_BLOCKED | WORLD_MISSION)) or not flags & WORLD_CAMERA,
                    "in_air": bool(flags & WORLD_AIRBORNE) and not in_water, "in_water": in_water,
                    "vertical_speed": velocity if math.isfinite(velocity) else 0,
                    "standing": not bool(flags & (WORLD_VEHICLE | WORLD_AIRBORNE | WORLD_WATER)),
                    "on_mission": bool(flags & WORLD_MISSION), "saving": bool(flags & WORLD_SAVING),
                    "respawning": bool(flags & WORLD_RESPAWNING),
                    "protected": bool(flags & WORLD_PROTECTED), "friendly": bool(flags & WORLD_FRIENDLY),
                    "autosave_enabled": not bool(flags & WORLD_AUTOSAVE_OFF), "interior": interior,
                    "camera_heading": math.radians(yaw) if flags & WORLD_CAMERA and math.isfinite(yaw) else None,
                    "camera_pitch": math.radians(pitch) if flags & WORLD_CAMERA and math.isfinite(pitch) else None,
                    **location}
        return {}

    def snapshot(self):
        mem = self.mem
        unavailable = {"ready": False, "pid": mem.pid, "foreground": mem.foreground(),
                       "reason": "Waiting for the GTA IV player"}
        try:
            if self.base is None:
                module = mem.module(mem.profile.executable)
                if not module:
                    return unavailable
                self.base = module["base"]
            episode = mem.u32(self.base + CURRENT_EPISODE)
            if episode != 0:
                return dict(unavailable, episode=episode, reason="Waiting for the base GTA IV campaign")
            focus, = mem.unpack(self.base + PLAYER_IN_FOCUS, "i")
            if not 0 <= focus < 32:
                return unavailable
            player = mem.u32(self.base + PLAYERS + focus * 4)
            ped = mem.u32(player + PLAYER_PED) if player else 0
            matrix = mem.u32(ped + PED_MATRIX) if ped else 0
            if not matrix:
                return unavailable
            position = mem.unpack(matrix + MATRIX_POSITION, "3f")
            health, = mem.unpack(ped + PED_HEALTH, "f")
            armor, = mem.unpack(ped + PED_ARMOR, "f")
            heading, = mem.unpack(ped + PED_HEADING, "f")
            paused = any(mem.read(self.base + PAUSE_FLAGS, 2))
            in_vehicle = bool(mem.u32(ped + PED_FLAGS) & 4)
            wanted = mem.u32(player + PLAYER_WANTED_LEVEL)
            if (ped != mem.u32(player + PLAYER_PED) or
                    not all(math.isfinite(v) for v in (*position, health, armor, heading))):
                return unavailable
            bridge = self.bridge_state()
        except (OSError, RuntimeError, ValueError, struct.error):
            return unavailable
        return {"ready": True, "pid": mem.pid, "foreground": unavailable["foreground"],
                "episode": episode,
                "identity": f"{ped:x}", "ped": ped,
                "position": dict(zip(("x", "y", "z"), position)),
                "health": health, "armor": armor, "heading": heading,
                "player_state": int(health <= 0 or bridge.get("respawning", False)), "ped_state": 0,
                "character": "Niko", "controls_disabled": True, "standing": False, "interior": None,
                "background_control": getattr(mem, "background_control", False),
                "wanted_level": wanted, "paused": paused, "in_vehicle": in_vehicle, **bridge}

    def kill_player(self, state):
        if state["controls_disabled"] or state["in_vehicle"] or not state.get("bridge_ped"):
            return False
        mem = self.mem
        try:
            if self.respawn_address is None:
                module = mem.module(BRIDGE)
                if not module:
                    return False
                self.respawn_address = module_export(mem, module, "GTWIVRespawn", 24)
            address = self.respawn_address
            request = (mem.u32(address) + 1) & 0xffffffff or 1
            mem.write(address + 4, struct.pack("<3I", k32.GetTickCount() & 0xffffffff,
                                               state["bridge_ped"], state["ped"]))
            mem.write(address, struct.pack("<I", request))
        except (OSError, RuntimeError, ValueError):
            return False
        return True

    @staticmethod
    def location(state):
        yaw = state.get("camera_heading")
        directions = ("north", "northwest", "west", "southwest", "south", "southeast", "east", "northeast")
        places = list(dict.fromkeys(place for place in (state.get("street"), state.get("zone")) if place))
        result = {"places": places or ["Liberty City"],
                  "heading": directions[round(yaw / (math.pi / 4)) % len(directions)] if yaw is not None else None}
        weekday = state.get("weekday", -1)
        if 0 <= weekday < len(WEEKDAYS):
            result["date"] = WEEKDAYS[weekday]
        minutes = state.get("clock_minutes", -1)
        if 0 <= minutes < 24 * 60:
            hour, minute = divmod(minutes, 60)
            result["time"] = f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"
        weather = state.get("weather_id", -1)
        if 0 <= weather < len(WEATHER):
            result["weather"] = WEATHER[weather]
        return result


class FirstPersonCamera:
    def __init__(self, memory):
        self.mem = memory
        self.error = None
        module = memory.module(BRIDGE)
        try:
            self.address = module_export(memory, module, "GTWIVCamera", 32) if module else None
        except (OSError, RuntimeError):
            self.address = None
        if self.address is None:
            self.error = "The GTA IV first-person bridge is missing."
        elif not self.mem.u32(self.address + 8):
            self.error = "The GTA IV first-person patch did not match this build."

    def apply(self, enabled, rotate_player=True):
        if self.address is not None and not self.error:
            self.mem.write(self.address, struct.pack("<2I", enabled, k32.GetTickCount() & 0xffffffff))

    def close(self):
        if self.address is not None and self.mem.alive():
            self.mem.write(self.address, bytes(8))

    def report(self):
        if self.address is None or self.error:
            return {"supported": False, "active": False}
        active, frames, x, y, z = self.mem.unpack(self.address + 12, "2I3f")
        return {"supported": True, "active": bool(active), "frames": frames,
                "position": {"x": x, "y": y, "z": z} if active else None}
