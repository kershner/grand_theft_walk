"""Keyboard/native input, view and jump commands, and native respawn recovery."""

import configparser
import ctypes as c
import io
import logging
import random
import struct
import time
from ctypes import wintypes as w
from pathlib import Path

import keyboard

from core.files import read_json, sha256
from core.navigation import SmoothTurn
from core.runtime import MAX_INPUT_AMOUNT, request_expired
from core.winmemory import k32, module_export


logger = logging.getLogger(__name__)
MOUSE_UNITS_PER_STEP = 10
WALK_CENTER_INTERVAL = 30
JUMP_SPEED = 2.0  # Default takeoff speed; San Andreas calibrates for its own physics.


def can_control(state):
    return (
        state.get("ready")
        and (state["foreground"] or state.get("background_control", False))
        and not state["paused"]
        and not state["controls_disabled"]
        and not state["in_vehicle"]
        and not state.get("cutscene", False)
        and not state.get("drowning", False)
        and state["health"] > 0
        and state["player_state"] == 0
    )


def bind_action_key(memory, changes, address, count, action, key):
    """Own a native keyboard binding and clear conflicts in both keyboard columns."""
    data = memory.read(address, count * 32)
    if struct.unpack_from("<I", data, action * 32)[0] > 1056:
        raise RuntimeError("Invalid control binding")
    for other in range(count):
        if other == action:
            continue
        for column in (0, 1):
            offset = other * 32 + column * 8
            if struct.unpack_from("<I", data, offset)[0] == key:
                changes.patch(address + offset, struct.pack("<I", 1056))
    changes.patch(address + action * 32, struct.pack("<I", key))
    if not struct.unpack_from("<I", data, action * 32 + 4)[0]:
        changes.patch(address + action * 32 + 4, struct.pack("<I", 1))


class MouseInput(c.Structure):
    _fields_ = [
        ("dx", w.LONG),
        ("dy", w.LONG),
        ("mouseData", w.DWORD),
        ("dwFlags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", c.c_size_t),
    ]


class InputData(c.Union):
    _fields_ = [("mouse", MouseInput)]


class Input(c.Structure):
    _fields_ = [("type", w.DWORD), ("data", InputData)]


_user32 = c.WinDLL("user32", use_last_error=True)
_user32.SendInput.argtypes = [w.UINT, c.POINTER(Input), c.c_int]
_user32.SendInput.restype = w.UINT


def key_down(key):
    return keyboard.is_pressed(key)


class Hotkeys:
    def __init__(self, names):
        self.names = tuple(names)
        self.down = set()

    def pressed(self):
        down = {key for key in self.names if key_down(key)}
        pressed = down - self.down
        self.down = down
        return [key for key in self.names if key in pressed]


class Keys:
    def __init__(self, bindings=None, focused=None):
        self.bindings = bindings or {}
        self.focused = focused if focused is not None else lambda: True
        self.held = set()

    def set(self, desired):
        desired = set(desired)
        if not desired <= self.bindings.keys():
            raise ValueError("Unknown input action")
        if not self.focused():
            self.release()
            return
        self.release(self.held - desired)
        for action in sorted(desired - self.held, key=lambda name: name != "walk"):
            if not self.focused():
                self.release()
                return
            keyboard.press(self.bindings[action])
            self.held.add(action)

    def tap(self, key, duration=0.08):
        if not self.focused():
            return False
        keyboard.press(key)
        try:
            time.sleep(duration)
        finally:
            keyboard.release(key)
        return True

    def turn(self, amount):
        self.move_mouse(amount, 0)

    def look(self, amount):
        self.move_mouse(0, amount)

    def move_mouse(self, horizontal, vertical):
        if not (horizontal or vertical) or not self.focused():
            return
        event = Input(
            type=0,
            data=InputData(
                mouse=MouseInput(int(horizontal), int(vertical), 0, 1, 0, 0)
            ),
        )
        if _user32.SendInput(1, c.byref(event), c.sizeof(Input)) != 1:
            raise RuntimeError("Windows rejected mouse input")

    def release(self, actions=None):
        failure = None
        selected = self.held if actions is None else self.held & set(actions)
        for action in sorted(selected):
            try:
                keyboard.release(self.bindings[action])
                self.held.remove(action)
            except Exception as error:  # noqa: BLE001 - Release every key before reraising the first failure.
                failure = failure or error
        if failure is not None:
            raise failure


class ViewControl:
    def __init__(self, focused=None, look_multiplier=1, look_step_multiplier=1):
        self.keys = Keys(focused=focused)
        self.look_multiplier = look_multiplier
        self.look_step_multiplier = look_step_multiplier
        self.turn = SmoothTurn()
        self.last_request = None
        self.next_center_at = None
        self.cancel()

    def cancel(self):
        self.pending = 0
        self.centering = False
        self.automatic_centering = False
        self.center_deadline = 0.0
        self.turn.reset()

    def center(self, now, *, automatic=False):
        self.cancel()
        self.centering = True
        self.automatic_centering = automatic
        self.center_deadline = now + 8

    def accept_request(self, request, now):
        if not isinstance(request, dict) or request.get("id") == self.last_request:
            return
        self.last_request = request.get("id")
        if request_expired(request):
            return
        direction = request.get("direction")
        amount = request.get("amount", 1)
        if direction == "center":
            self.center(now)
        elif direction in ("up", "down") and type(amount) is int and 1 <= amount <= MAX_INPUT_AMOUNT:
            self.centering = False
            self.automatic_centering = False
            self.pending += (
                (-1 if direction == "up" else 1) * amount * MOUSE_UNITS_PER_STEP * self.look_step_multiplier
            )
        else:
            return False
        return True

    def tick(self, request, state, now, saving=False, *, walking=False):
        if not walking:
            self.next_center_at = None
            if self.automatic_centering:
                self.cancel()
        if not can_control(state) or saving:
            self.cancel()
            return
        manual = self.accept_request(request, now)
        if walking:
            if manual:
                self.next_center_at = now + WALK_CENTER_INTERVAL
            elif (self.next_center_at is None or now >= self.next_center_at) and not (self.pending or self.centering):
                self.center(now, automatic=True)
                self.next_center_at = now + WALK_CENTER_INTERVAL
        if self.centering:
            pitch = state.get("camera_pitch")
            if pitch is None or abs(pitch) <= 0.02 or now >= self.center_deadline:
                self.cancel()
                return
            pixels = self.turn.step(pitch * 140, now)
        else:
            pixels, self.pending = self.turn.nudge(self.pending, now)
        if pixels:
            self.keys.look(pixels * self.look_multiplier)


class HighJump:
    def __init__(self, game, bindings, binder):
        self.game = game
        self.bindings = bindings
        self.binder = binder
        self.recovery_key = getattr(type(game), 'RECOVERY_JUMP_KEY', 'jump')
        self.normal_key = getattr(type(game), 'NORMAL_JUMP_KEY', 'jump')
        bindings_by_action = {"jump": "space", "drop": "f", self.recovery_key: "space", self.normal_key: "space"}
        bindings_by_action['drop'] = getattr(type(game), 'LEDGE_DROP_KEY', bindings_by_action['drop'])
        self.keys = Keys(bindings_by_action, focused=game.mem.foreground)
        self.last_request = None
        self.player = None
        self.action = "jump"
        self.release_at = 0.0
        self.deadline = 0.0
        self.result = None
        self.climb_anchor = None
        self.climb_since = self.climb_retry_at = 0.0
        self.climb_attempts = 0
        self.ledge_drop_player = None
        self.ledge_drop_deadline = 0.
        self.ledge_drop_height = None
        self.ledge_drop_descending = False
        self.ledge_landed = False

    def cancel(self):
        self.keys.release()
        self.player = None

    def auto_pull_up(self, state, now, enabled):
        self.ledge_landed = False
        pull_up_candidate = getattr(self.game, 'ledge_pull_up_candidate', None)
        retry_input = pull_up_candidate is not None and pull_up_candidate(state) is True
        if self.ledge_drop_player is not None:
            if (not enabled or now >= self.ledge_drop_deadline or state.get('in_water')
                    or not can_control(state)
                    or self.ledge_drop_player != (state.get('ped'), state.get('identity'))):
                self.ledge_drop_player = None
            elif state.get('standing') and not state.get('in_air'):
                height = state.get('position', {}).get('z')
                self.ledge_landed = (self.ledge_drop_descending and height is not None
                                     and self.ledge_drop_height is not None
                                     and height < self.ledge_drop_height - .2)
                self.ledge_drop_player = None
            elif state.get('in_air') and state.get('vertical_speed', 0) < -.03:
                self.ledge_drop_descending = True
        candidate = (enabled and can_control(state) and not state.get('in_water')
                     and state.get('in_air') and not state.get('standing')
                     and abs(state.get('vertical_speed', 0)) < .03)
        anchor = (state.get('ped'), state.get('identity'),
                  tuple(state.get('position', {}).get(axis, 0) for axis in ('x', 'y', 'z')))
        if (not candidate or self.climb_anchor is None or anchor[:2] != self.climb_anchor[:2]
                or sum((a - b) ** 2 for a, b in zip(anchor[2], self.climb_anchor[2])) > (.16 if retry_input else .04)):
            self.climb_anchor = anchor if candidate else None
            self.climb_since, self.climb_attempts = now, 0
            self.climb_retry_at = now
            return
        if (now - self.climb_since < (.4 if retry_input else .6) or now < self.climb_retry_at
                or (not retry_input and self.climb_attempts >= 3)):
            return
        can_drop = getattr(self.game, 'can_drop', None)
        if not retry_input and (can_drop is None or can_drop(state) is not True):
            return
        self.cancel()
        # Retry both inputs while the player stays on the same ledge.
        if retry_input and self.climb_attempts % 2:
            self.keys.set({'drop'})
            self.action = 'drop'
            self.player = self.ledge_drop_player = (state['ped'], state['identity'])
            self.ledge_drop_deadline = now + 12.
            self.ledge_drop_height = state.get('position', {}).get('z')
            self.ledge_drop_descending = False
            self.release_at = now + .35
            self.result = 'dropping'
            logger.info('Ledge recovery: requesting drop')
        elif not self.climb_attempts or retry_input:
            self.ledge_drop_player = None
            if self.binder is not None:
                self.binder(self.game, self.bindings)
            self.keys.set({'jump'})
            self.action = 'climb'
            self.player = (state['ped'], state['identity'])
            self.release_at = now + .35
            self.result = 'climbing'
            logger.info('Ledge recovery: requesting pull-up')
        else:
            pull_up = getattr(self.game, 'pull_up', None)
            if pull_up is not None and pull_up(state) is True:
                self.result = 'climbing'
                logger.info('Ledge recovery: native pull-up requested')
        self.climb_attempts += 1
        self.climb_retry_at = now + (.65 if retry_input else 1.5)

    def tick(self, request, state, now, saving=False, auto_climb=False):
        usable = can_control(state) and not saving
        if self.player is not None:
            if not usable or self.player != (state["ped"], state["identity"]):
                self.result = "cancelled"
                self.cancel()
            else:
                if now >= self.release_at:
                    self.keys.release()
                if self.action in ("drop", "climb"):
                    if now >= self.release_at:
                        self.cancel()
                        if self.action == "drop" and self.climb_attempts:
                            # Publish a released button even if the controller tick ran late.
                            self.climb_retry_at = max(self.climb_retry_at, now + .2)
                elif (
                    state.get('climbing') or (state["in_air"]
                    and not state["standing"]
                    and state["vertical_speed"] > 0)
                ):
                    boost = getattr(self.game, "boost_jump", None)
                    if self.action != 'normal_jump' and boost is not None and boost(state):
                        logger.info("Jump takeoff adjusted")
                    self.result = "airborne"
                    self.cancel()
                elif now >= self.deadline:
                    logger.warning("Jump did not take off; boost cancelled")
                    self.result = "failed"
                    self.cancel()

        manual_drop = (isinstance(request, dict) and request.get('direction') == 'drop'
                       and request.get('id') != self.last_request and not request_expired(request))
        self.auto_pull_up(state, now, auto_climb and usable and not manual_drop)
        if not isinstance(request, dict) or request.get("id") == self.last_request:
            return
        if request_expired(request):
            self.last_request = request.get("id")
            self.result = "rejected"
            return
        if not usable:
            return  # Allow time to return focus to the game.
        self.last_request = request.get("id")
        self.result = "rejected"
        action = "drop" if request.get("direction") == "drop" else "jump"
        if action == "drop":
            self.cancel()
            can_drop = getattr(self.game, "can_drop", None)
            if can_drop is None or not can_drop(state):
                logger.debug("Drop ignored: no active ledge climb")
                return
        elif self.player is not None or not state["standing"] or state["in_air"]:
            logger.debug("Jump ignored: already jumping or airborne")
            return
        if self.binder is not None:
            self.binder(self.game, self.bindings)
        key, press_seconds = action, .12
        if action == 'jump' and request.get('recovery'):
            if request.get('normal'):
                action = 'normal_jump'
                key = self.normal_key
                press_seconds = getattr(type(self.game), 'NORMAL_JUMP_PRESS_SECONDS', .12)
            else:
                key = self.recovery_key
                press_seconds = getattr(type(self.game), 'RECOVERY_JUMP_PRESS_SECONDS', .12)
        self.action = action
        self.keys.set({key})
        self.player = (state["ped"], state["identity"])
        self.release_at = now + press_seconds
        self.deadline = now + 2.0
        self.result = "accepted"
        logger.debug("%s requested", action.capitalize())


logger = logging.getLogger(__name__)


# CRestart globals from plugin-sdk (III 1.1, VC 1.0, SA 1.0).
# Override position, heading, and flag.
RESTART_OVERRIDES = {
    "gta_iii": (0x8E2CB4, 0x8F2ACC, 0x95CF15),
    "vice_city": (0x975344, 0x978E54, 0xA10AF8),
    "san_andreas": (0xA43408, 0xA43260, 0xA43264),
}

# Hospital restart positions and headings from the stock main.scm scripts.
# III and VC register some hospitals only when their islands open.
HOSPITAL_RESTARTS = {
    "gta_iii": (
        (1144.25, -596.875, 13.875, 90.0),
        (183.5, -17.75, 16.1875, 180.0),
        (-1253.0, -138.1875, 57.75, 90.0),
    ),
    "vice_city": (
        (493.5, 703.1, 11.1, 90.0),
        (-108.3, -974.4, 9.4, 283.9),
        (-822.7, 1157.9, 10.1, 4.0),
        (-885.2, -470.4, 12.1, 276.0),
    ),
    "san_andreas": (
        (2027.77, -1420.52, 15.99, 137.0),
        (1180.85, -1325.57, 12.58, 271.4),
        (1244.437, 331.2261, 18.5547, 7.5465),
        (-2199.7195, -2308.075, 29.6181, 322.8928),
        (-2670.2854, 616.4364, 13.4531, 183.1042),
        (-316.3832, 1056.045, 18.7344, 1.6017),
        (-1514.823, 2527.119, 54.7443, 2.3546),
        (1578.446, 1770.6816, 9.8358, 99.7567),
    ),
}


def random_hospital(memory, game):
    """Choose from every hospital on the map using the native restart override."""
    position_at, heading_at, flag_at = RESTART_OVERRIDES[game]
    if memory.byte(flag_at):
        return  # Preserve an existing scripted restart.
    x, y, z, heading = random.choice(HOSPITAL_RESTARTS[game])
    memory.write(position_at, struct.pack("<3f", x, y, z))
    memory.write(heading_at, struct.pack("<f", heading))
    memory.write(flag_at, b"\x01")
    logger.debug("Selected %s hospital at (%.1f, %.1f, %.1f)", game, x, y, z)


class Respawn:
    def __init__(self, game, protection, session):
        self.game = game
        self.protection = protection
        self.session = session
        self.last_request = None
        self.active = False
        self.seen_dead = False
        self.was_dead = False
        self.started_at = 0.0

    def requested(self, request):
        return bool(
            isinstance(request, dict) and request.get("id")
            and request["id"] != self.last_request
            and request.get("session") == self.session
            and not request_expired(request)
        )

    def tick(self, request, state, now, saving=False):
        if state.get("ready"):
            dead = state.get("health", 1) <= 0
            if dead and not self.was_dead and not self.active:
                game = self.game.mem.profile.id
                if game in RESTART_OVERRIDES:
                    random_hospital(self.game.mem, game)
            self.was_dead = dead
        if self.active:
            living = bool(state.get("ready") and state.get("health", 0) > 0
                          and state.get("player_state") == 0)
            self.seen_dead = self.seen_dead or not living
            if self.seen_dead and living:
                self.active = False
                logger.info("Player respawned; normal controls resumed")
            elif now - self.started_at >= 30:
                self.active = False
                logger.warning("Native respawn is taking longer than expected; controls resumed")
            return self.active
        if not self.requested(request):
            return False
        if not state.get("ready"):
            return False
        if state.get("health", 0) <= 0 or state.get("player_state") != 0:
            self.last_request = request["id"]
            return False  # An existing native death already satisfies this request.
        if saving or not (state.get("foreground") or state.get("background_control")) or state.get("paused") or state.get("cutscene"):
            return False
        self.last_request = request["id"]
        if self.protection:
            failures = self.protection.restore()
            if failures:
                logger.error("Respawn cancelled: could not suspend protection: %s", failures)
                return False
        if not self.game.kill_player(state):
            logger.warning("Respawn cancelled: the game could not start it")
            return False
        self.active, self.seen_dead, self.started_at = True, False, now
        logger.info("Respawn requested; waiting for the game to respawn the player")
        return True


MODULE = "GTW.BackgroundInput.asi"


WINDOW_CONFIG = "scripts/III.VC.SA.WindowedMode.cfg"


BUTTONS = {"forward": 1, "back": 2, "jump": 4, "drop": 8, "walk": 16,
           "recovery_jump": 32, "normal_jump": 64, "recovery_approach": 128}


def configure_window(directory):
    """Keep window geometry local; set streaming requirements before launch."""
    path = Path(directory) / WINDOW_CONFIG
    config = configparser.ConfigParser(interpolation=None, inline_comment_prefixes=(";", "#"))
    config.optionxform = str
    if path.exists():
        config.read(path, encoding="utf-8-sig")
    if not config.has_section("MAIN"):
        config.add_section("MAIN")
    required = {"WindowMode": "2", "PauseOnFocusLoss": "0", "ResumeOnFocus": "0", "ConfineCursor": "1"}
    if all(config.get("MAIN", key, fallback=None) == value for key, value in required.items()):
        return
    for key, value in required.items():
        config.set("MAIN", key, value)
    output = io.StringIO()
    config.write(output)
    path.write_text(output.getvalue(), encoding="utf-8")


class NativeInput:
    def __init__(self, memory, *, module_name=MODULE, game_id=None, protocol=1):
        self.mem = memory
        module = memory.module(module_name)
        if not module:
            raise RuntimeError("The background input bridge is missing; run suite repair.")
        manifest = read_json(Path(__file__).parent / "native/background.json") if game_id is None else None
        if manifest is not None and sha256(module["path"]) == manifest["sha256"]:
            if not 0 <= manifest["state_rva"] <= module["size"] - 40:
                raise RuntimeError("Invalid background input bridge layout")
            self.address = module["base"] + manifest["state_rva"]
        else:
            if manifest is not None:
                logger.warning("Background input bridge differs from the bundled build; checking its exported protocol.")
            self.address = module_export(memory, module, "GTWInput", 40)
        version, status, game = memory.unpack(self.address, "3I")
        expected = game_id if game_id is not None else {"san_andreas": 1, "vice_city": 2, "gta_iii": 3}[memory.profile.id]
        if (version, status, game) != (protocol, 1, expected):
            raise RuntimeError("The background input hook did not match this game; refusing desktop input fallback.")
        self.channels = []
        self.x = self.y = 0
        memory.background_control = True

    def keys(self, actions=()):
        channel = NativeKeys(self, actions)
        self.channels.append(channel)
        return channel

    def publish(self):
        bits = 0
        for channel in self.channels:
            for action in channel.held:
                bits |= BUTTONS[action]
        self.mem.write(self.address + 20, struct.pack("<3I", bits, self.x, self.y))
        self.mem.write(self.address + 16, struct.pack("<I", k32.GetTickCount() & 0xFFFFFFFF))
        self.mem.write(self.address + 12, struct.pack("<I", 1))

    def report(self):
        frames, applied = self.mem.unpack(self.address + 32, "2I")
        return {"enabled": True, "input": "native", "frames": frames, "applied_frames": applied}

    def close(self):
        self.mem.background_control = False
        if self.mem.alive():
            self.mem.write(self.address + 12, bytes(20))


class NativeKeys:
    def __init__(self, bridge, actions):
        self.bridge = bridge
        self.bindings = dict(actions) if isinstance(actions, dict) else {name: name for name in actions}
        self.held = set()

    def set(self, desired):
        desired = set(desired)
        if not desired <= self.bindings.keys() or not desired <= BUTTONS.keys():
            raise ValueError("Unknown native input action")
        self.held = desired

    def release(self, actions=None):
        self.held.difference_update(self.held.copy() if actions is None else actions)

    def move_mouse(self, horizontal, vertical):
        self.bridge.x = (self.bridge.x + int(horizontal)) & 0xFFFFFFFF
        self.bridge.y = (self.bridge.y + int(vertical)) & 0xFFFFFFFF

    def turn(self, amount):
        self.move_mouse(amount, 0)

    def look(self, amount):
        self.move_mouse(0, amount)
