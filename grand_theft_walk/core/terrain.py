"""Asynchronous terrain sensing and shared walking/recovery decisions.

Only the native game thread executes engine functions. Unknown terrain remains
unknown; walking feedback handles obstacles while probes identify hazards.
"""

import logging
import math
import random
import sqlite3
import struct
import time
from collections import OrderedDict, defaultdict, deque
from pathlib import Path
from dataclasses import dataclass, field

from grand_theft_walk.core.files import read_json, sha256
from grand_theft_walk.core.navigation import RecoveryEpisode, WalkingSpeed, angle_delta, heading_to
from grand_theft_walk.core.winmemory import k32, module_export


logger = logging.getLogger(__name__)
HEADER = struct.Struct('<7I')
RAY = struct.Struct('<6fII6fI')
MAX_RAYS = 64
MAX_RAY_SPAN = 16.0  # Each native query rejects larger coordinate spans.
RECOVERY_FORWARD_DISTANCE = 3.
RECOVERY_STEPS = 3
MIN_RECOVERY_TURN = math.radians(20)
MAX_RECOVERY_TURN = math.radians(40)


def short_recovery_angle():
    return random.uniform(MIN_RECOVERY_TURN, MAX_RECOVERY_TURN)


class NativeTerrain:
    """Single-writer mailbox, short-lived dynamic rays, bounded static cache."""

    def __init__(self, memory, *, module_name='GTW.BackgroundInput.asi', game_id=None, protocol=1):
        self.mem = memory
        self.protocol = protocol
        self.address = None
        self.reason = 'terrain bridge unavailable; using movement feedback'
        self.pending = OrderedDict()
        self.cache = OrderedDict()
        self.flight = []
        self.sequence = 0
        self.sent_at = 0.0
        self.pumped_at = None
        self.checked = 0
        try:
            module = memory.module(module_name) if hasattr(memory, 'module') else None
            if not module:
                return
            manifest = read_json(Path(__file__).parent / 'native/background.json') if game_id is None else None
            length = HEADER.size + MAX_RAYS * RAY.size
            if manifest is not None and sha256(module['path']) == manifest['sha256']:
                rva = manifest.get('terrain_rva')
                if rva is None:
                    return
                if not 0 <= rva <= module['size'] - length:
                    raise ValueError('Invalid terrain mailbox bounds')
                address = module['base'] + rva
            else:
                address = module_export(memory, module, 'GTWTerrain', length)
            version, game, ready, request, complete, _, _ = memory.unpack(address, '7I')
            expected = game_id if game_id is not None else {'san_andreas': 1, 'vice_city': 2, 'gta_iii': 3}[memory.profile.id]
            if (version, game, ready) != (protocol, expected, 1):
                raise ValueError('Terrain hook did not match this game')
            # Never adopt a still-running request from an earlier controller.
            if request != complete:
                self.reason = 'terrain mailbox busy; using movement feedback'
                return
            self.sequence = request
            self.address = address
            self.reason = 'collision sensing ready'
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
            self.reason = f'terrain sensing unavailable: {error}'
            logger.warning(self.reason)

    @property
    def enabled(self):
        return self.address is not None

    def ray(self, start, end, flags, now):
        # A long ground probe is a sequence of native-sized queries, stopping
        # at the first surface. Never turn an oversized/rejected ray into a
        # claim that an open street has no ground, or see through a bridge.
        segments = max(1, math.ceil(max(abs(b - a) for a, b in zip(start, end)) / MAX_RAY_SPAN))
        a = start
        for index in range(1, segments + 1):
            b = tuple(x + (y - x) * index / segments for x, y in zip(start, end))
            key = (*tuple(round(v, 2) for v in a), *tuple(round(v, 2) for v in b), flags)
            entry = self.cache.get(key)
            if entry is not None and entry[0] > now:
                self.cache.move_to_end(key)
                if entry[1] is not False:
                    return entry[1]
            else:
                if len(self.pending) < MAX_RAYS:
                    self.pending[key] = (a, b, flags)
                return None
            a = b
        return False

    def pump(self, now):
        if not self.enabled:
            return
        if self.flight and self.pumped_at is not None and now - self.pumped_at > 1:
            # A menu, stopped walker, or suspended controller is not a stalled
            # engine query. Give the game thread a fresh response window.
            self.sent_at = now
        self.pumped_at = now
        try:
            if self.flight:
                self.mem.write(self.address + 24, struct.pack('<I', k32.GetTickCount() & 0xFFFFFFFF))
                complete = self.mem.u32(self.address + 16)
                if complete != self.sequence:
                    if now - self.sent_at > 2:
                        # Do not overwrite an in-flight native batch or trust stale output.
                        self.address = None
                        self.reason = 'terrain bridge timed out; using movement feedback'
                    return
                data = self.mem.read(self.address + HEADER.size, len(self.flight) * RAY.size)
                if self.mem.u32(self.address + 16) != self.sequence:
                    raise ValueError('Terrain completion changed while reading')
                for key, values in zip(self.flight, RAY.iter_unpack(data)):
                    hit, point, normal, wet = values[7], values[8:11], values[11:14], values[14]
                    valid_hits = (0, 1, 2) if self.protocol >= 2 else (0, 1)
                    if hit not in valid_hits or wet not in (0, 1) or not all(
                            math.isfinite(v) for v in (*point, *normal)):
                        raise ValueError('Invalid native collision result')
                    if hit == 2:
                        result, lifetime = None, .2  # Invalid native handle. Retry shortly.
                    else:
                        result = (point, normal, bool(wet)) if hit else False
                        lifetime = (1.5 if hit else .75) if key[-1] & 1 else (30 if hit else 3)
                    self.cache[key] = (now + lifetime, result)
                    self.pending.pop(key, None)
                    self.checked += 1
                self.flight = []
                while len(self.cache) > 8192:
                    self.cache.popitem(last=False)
            if self.pending:
                self.flight = list(self.pending)[:MAX_RAYS]
                data = b''.join(RAY.pack(*self.pending[key][0], *self.pending[key][1],
                                        self.pending[key][2], 0, *([0.] * 6), 0)
                                for key in self.flight)
                self.mem.write(self.address + HEADER.size, data)
                self.mem.write(self.address + 20, struct.pack('<2I', len(self.flight),
                               k32.GetTickCount() & 0xFFFFFFFF))
                self.sequence = (self.sequence + 1) & 0x7FFFFFFF or 1
                self.mem.write(self.address + 12, struct.pack('<I', self.sequence))
                self.sent_at = now
        except (OSError, ValueError) as error:
            self.address = None
            self.reason = f'terrain sensing failed: {error}; using movement feedback'
            logger.warning(self.reason)


class TerrainNavigator:
    """Ground and corridor checks shared by hazard avoidance and detour completion."""

    def __init__(self, sensor, *, can_swim=False, water=None, cautious_water=False, detect_sliding=False):
        self.sensor, self.can_swim = sensor, can_swim
        self.water = water
        self.cautious_water = cautious_water
        self.detect_sliding = detect_sliding
        self.reset()

    def reset(self):
        self.dynamic_blocks = {}

    @property
    def progress_only(self):
        return self.sensor is None

    @property
    def enabled(self):
        return self.sensor is not None and self.sensor.enabled

    def sample_ray(self, start, end, flags, now, samples=None):
        if self.sensor is None:
            return None
        key = ('ray', start, end, flags)
        if samples is not None and not flags & 1 and key in samples:
            return samples[key]
        result = self.sensor.ray(start, end, flags, now)
        if samples is not None and not flags & 1 and result is not None:
            samples[key] = result
        return result

    def ground(self, x, y, reference, now, samples=None):
        reference = round(reference * 2) / 2
        level = self.water.level(x, y) if self.water is not None else None
        bottom = (min(reference - 2, level - 1) if level is not None and not self.can_swim
                  else reference - 256.)
        # Falling onto dry ground is allowed, including from rooftops. A
        # shallow probe mistakes the street below a ledge for missing support.
        # Non-swimmers only need to look just below known water: deeper ground
        # cannot make that drop usable, and searching it delays every detour.
        hit = self.sample_ray((x, y, reference + 1.25), (x, y, bottom), 2, now, samples)
        if hit is None or hit is False:
            return hit
        point, normal, wet = hit
        wet = wet or (level is not None and level > point[2] + .15)
        if (wet and not self.can_swim) or (not wet and normal[2] < .82):
            return False
        return point

    def corridor(self, start, end, now, *, dynamic=False, samples=None, radius=.35):
        if len(self.dynamic_blocks) > 512:
            self.dynamic_blocks = {key: expiry for key, expiry in self.dynamic_blocks.items() if expiry > now}
        edge = (tuple(sorted(tuple(round(v, 1) for v in point) for point in (start, end))), radius)
        if self.dynamic_blocks.get(edge, 0) > now:
            return False
        length = math.dist(start[:2], end[:2])
        if length < .01:
            return True
        if end[2] - start[2] > max(.45, length * .65):
            return False
        dropping = end[2] < start[2] - .6
        pending = False
        # Require known dry support. Descending routes may step off an edge;
        # level routes still need continuous support across holes.
        steps = max(2, math.ceil(length))
        for index in range(1, steps):
            middle = tuple(a + (b - a) * index / steps for a, b in zip(start, end))
            if dropping:
                middle = (middle[0], middle[1], start[2])
            support = self.ground(*middle, now, samples=samples)
            if support is None:
                pending = True
            elif support is False or support[2] - middle[2] > .6 or (
                    not dropping and middle[2] - support[2] > .6):
                return False
        dx, dy = (end[0] - start[0]) / length, (end[1] - start[1]) / length
        for side in (-radius, 0, radius):
            for height in (.45, 1.05, 1.75):
                a = (start[0] - dy * side, start[1] + dx * side, start[2] + height)
                # Walk horizontally off the ledge before gravity takes over.
                # A diagonal ray into the building's side would reject a fall.
                b = (end[0] - dy * side, end[1] + dx * side,
                     (start[2] if dropping else end[2]) + height)
                hit = self.sample_ray(a, b, int(dynamic), now, samples)
                if hit is None:
                    pending = True
                elif hit is not False:
                    if dynamic:
                        self.dynamic_blocks[edge] = now + 3
                    return False
        return None if pending else True

    def report(self):
        return {'enabled': self.enabled,
                'status': self.sensor.reason if self.sensor is not None else 'using forward progress',
                'checked_rays': self.sensor.checked if self.sensor is not None else 0, 'route': [],
                'water_checks': self.water is not None}


@dataclass
class TerrainProbe:
    """A short-lived query tied to one position and intended direction."""
    position: tuple
    heading: float
    started: float
    samples: dict = field(default_factory=dict)

    def valid(self, position, heading, now):
        return (0 <= now - self.started <= 2 and math.dist(position, self.position) <= 1
                and abs(angle_delta(heading, self.heading)) <= .2)


class WalkingPilot:
    """Steering and recovery for free walking and exploration.

    Unknown terrain does not gate ordinary walking. Confirmed water stops it.
    With no sensor, forward progress alone guides obstacle recovery.
    """

    def __init__(self, terrain, *, history=None, sweep_attempt=RECOVERY_STEPS):
        self.terrain = terrain
        self.sweep_attempt = sweep_attempt
        self.progress_only = getattr(terrain, 'progress_only', False) is True
        self.history = history
        self.history_session = None
        self.history_retry_at = 0.
        self.hazards = deque(maxlen=512)
        self.hazards_loaded = False
        self.reset()

    def reset(self):
        attached = bool(self.history and self.history_session)
        if attached:
            try:
                self.save_history(force=True)
                self.history.new_segment('navigation mode reset')
            except (OSError, ValueError, sqlite3.Error) as error:
                logger.warning('Could not save navigation boundary: %s', error)
        self.course = self.forward_heading = None
        self.distance_since_recovery = 0.
        self.attempts = self.turns = self.stalls = 0
        self.request_jump = False
        self.loop_routes = deque(maxlen=3)
        self.loop_failures = deque(maxlen=192)
        self.stall_loop_failures = deque(maxlen=192)
        self.last_stall_loop_escape = float('-inf')
        self.loop_respawn = False
        self.blocked_forward_position = None
        self.restore_probe = self.water_probe = None
        self.episode = None
        self.phase = 'walking'
        self.last_position = self.last_identity = None
        self.water_status = 'unknown'
        self.water_check_at = 0.
        self.last_water_turn = float('-inf')
        self.water_turn = self.wall_following = False
        self.water_encounters = deque(maxlen=12)
        self.water_retreats = deque(maxlen=8)
        self.water_escape = None
        self.walking_speed = WalkingSpeed(forward_only=self.progress_only,
                                          detect_sliding=getattr(self.terrain, 'detect_sliding', False) is True)
        self.alignment_stall = None
        self.slow_turns = 0
        self.sliding_turns = 0
        self.journey = deque(maxlen=721)
        if not hasattr(self, 'route_history'):
            self.abandoned_courses = deque(maxlen=24)
            self.journey_time = self.journey_distance = 0.
            self.route_history = deque()
            self.route_cells = defaultdict(deque)
            self.last_route_change_time = self.last_route_change_distance = float('-inf')
            self.route_changes = 0
        self.journey_observed_at = None
        self.journey_boundary = True
        self.route_boundary = True
        self.repeat_match = None
        self.repeat_started_distance = self.repeated_distance = 0.
        self.route_change_reason = None
        self.status = 'walking: holding clear course'
        if attached:
            try:
                self.save_history(force=True)
            except (OSError, ValueError, sqlite3.Error) as error:
                logger.warning('Could not save navigation reset: %s', error)

    def pause(self, now, *, water=False, reset_loop=True, preserve_motion=False):
        self.alignment_stall = None
        if not water:
            self.water_escape = None
            if reset_loop:
                self.reset_loop_confirmation()
            self.journey_observed_at = None
            self.journey_boundary = True
        if self.episode:
            self.episode.healthy_since = None
        if not preserve_motion:
            self.walking_speed.pause()

    def clear_route_history(self, reason='discontinuous movement', *, reset_loop=True,
                            preserve_stalls=False):
        # Break the walking connection, retaining earlier lives for comparison.
        self.route_boundary = True
        self.repeat_match = None
        self.repeated_distance = 0.
        if reset_loop:
            self.reset_loop_confirmation(preserve_stalls=preserve_stalls)
        if self.history and self.history_session:
            self.history.new_segment(reason)

    def sync_history(self, state):
        """Retain routes across player respawns within the same running game."""
        if not self.history or not state.get('pid') or not state.get('identity'):
            return
        if time.monotonic() < self.history_retry_at:
            return
        session = str(state['pid'])
        try:
            if not self.hazards_loaded:
                self.hazards.extend(reversed(self.history.hazards()))
                self.hazards_loaded = True
            if session != self.history_session:
                if self.history_session:
                    self.save_history(force=True)
                    self.clear_route_history('player identity changed')
                    self.route_history.clear()
                    self.route_cells.clear()
                    self.journey.clear()
                    self.journey_observed_at = None
                    self.journey_time = self.journey_distance = 0.
                    self.course = self.forward_heading = None
                metadata, rows = self.history.start(session)
                self.history_session = session
                current = tuple(state['position'][axis] for axis in ('x', 'y', 'z'))
                displaced = not rows or math.dist(current[:2], rows[-1][1][:2]) > 8 or abs(current[2] - rows[-1][1][2]) > 3
                if displaced:
                    self.history.new_segment('position changed during controller handoff')
                for key in ('journey_time', 'journey_distance', 'route_changes',
                            'last_route_change_time', 'last_route_change_distance', 'route_change_reason'):
                    if key in metadata:
                        setattr(self, key, metadata[key])
                self.abandoned_courses = deque(metadata.get('abandoned_courses', ()), maxlen=24)
                for row in rows:
                    self.route_history.append(row)
                    self.route_cells[self.route_cell(row[1])].append(row)
                if not displaced and not self.progress_only:
                    self.course = self.forward_heading = metadata.get('course', metadata.get('forward_heading'))
                self.history.event('controller_attached', {'resumed_points': len(rows),
                    'algorithm': 'route_overlap_v2', 'history_seconds': 3600,
                    'overlap_distance': 80, 'minimum_separation': 120,
                    'minimum_age': 90, 'position_tolerance': 4, 'height_tolerance': 2.5})
            self.save_history()
        except (OSError, ValueError, sqlite3.Error) as error:
            self.history_retry_at = time.monotonic() + 5
            logger.warning('Navigation history unavailable: %s', error)

    def save_history(self, *, force=False):
        if not self.history or not self.history_session:
            return
        metadata = {key: getattr(self, key) for key in (
            'journey_time', 'journey_distance', 'forward_heading', 'course', 'route_changes',
            'blocked_forward_position', 'route_change_reason', 'water_turn')}
        for key in ('last_route_change_time', 'last_route_change_distance'):
            if math.isfinite(getattr(self, key)):
                metadata[key] = getattr(self, key)
        metadata['abandoned_courses'] = list(self.abandoned_courses)
        self.history.flush(metadata, force=force)

    @staticmethod
    def route_cell(position):
        return (math.floor(position[0] / 6), math.floor(position[1] / 6),
                math.floor(position[2] / 3))

    def repeated_route(self, position):
        """Require 80m of ordered, same-direction overlap with an older route.

        Keep up to an hour/12,000 distance-spaced samples. A crossing, opposing
        lane, different elevation or a single return cannot confirm a loop.
        """
        history = self.route_history
        while history and (self.journey_time - history[0][0] > 3600 or len(history) >= 12000):
            row = history.popleft()
            cell = self.route_cell(row[1])
            bucket = self.route_cells[cell]
            # Each cell stores samples in the same order as the full history.
            bucket.popleft()
            if not bucket:
                del self.route_cells[cell]
        if not history or self.route_boundary:
            self.route_boundary = False
            row = (self.journey_time, position, self.journey_distance, None)
            history.append(row)
            self.route_cells[self.route_cell(position)].append(row)
            if self.history and self.history_session:
                self.record_sample(row)
            return False
        previous = history[-1]
        step = math.dist(position[:2], previous[1][:2])
        if step < 2:
            return False
        direction = ((position[0] - previous[1][0]) / step,
                     (position[1] - previous[1][1]) / step)
        row = (self.journey_time, position, self.journey_distance, direction)
        history.append(row)
        self.route_cells[self.route_cell(position)].append(row)
        if self.history and self.history_session:
            self.record_sample(row)
        cx, cy, cz = self.route_cell(position)
        matches = []
        for x in range(cx - 1, cx + 2):
            for y in range(cy - 1, cy + 2):
                for z in range(cz - 1, cz + 2):
                    for row in self.route_cells.get((x, y, z), ()):
                        when, point, walked, bearing = row
                        if (self.journey_time - when < 90 or self.journey_distance - walked < 120
                                or bearing is None or abs(position[2] - point[2]) > 2.5
                                or math.dist(position[:2], point[:2]) > 4
                                or sum(a * b for a, b in zip(direction, bearing)) < .8):
                            continue
                        if self.repeat_match is not None:
                            old, current = self.repeat_match
                            advance = walked - old
                            if advance < 0 or abs(advance - (self.journey_distance - current)) > 8:
                                continue
                        matches.append(row)
        if matches:
            match = min(matches, key=lambda row: math.dist(position[:2], row[1][:2]))
            if self.repeat_match is None:
                self.repeat_started_distance = self.journey_distance
                self.repeated_distance = 0.
            else:
                old, current = self.repeat_match
                self.repeated_distance += min(match[2] - old, self.journey_distance - current)
            self.repeat_match = (match[2], self.journey_distance)
        elif self.repeat_match and self.journey_distance - self.repeat_match[1] > 12:
            self.repeat_match = None
            self.repeated_distance = 0.
        span = self.journey_distance - self.repeat_started_distance
        return self.repeated_distance >= 80 and self.repeated_distance >= span * .8

    def record_sample(self, row):
        self.history.sample(row, heading=getattr(self, 'observed_facing', None), course=self.course,
                            forward_heading=self.forward_heading, flags=getattr(self, 'motion_flags', 0))

    def reset_loop_confirmation(self, *, preserve_stalls=False):
        self.loop_routes.clear()
        self.loop_failures.clear()
        if not preserve_stalls:
            self.stall_loop_failures.clear()
            self.last_stall_loop_escape = float('-inf')
        self.loop_respawn = False

    def confirm_loop(self, kind, position, facing, now):
        """Require repeated returns after recovery, never confinement alone."""
        events = self.loop_routes if kind == 'route' else self.loop_failures
        lifetime = 600 if kind == 'route' else 300
        while events and not 0 <= now - events[0][0] <= lifetime:
            events.popleft()
        if events:
            _, origin, heading = events[0]
            separation = math.dist(position[:2], origin[:2])
            changed_level = abs(position[2] - origin[2]) > 2.5
            if kind == 'route':
                if separation > 3 or changed_level or abs(angle_delta(heading, facing)) > .25:
                    return  # Wait for another pass through the same part of the route.
            elif separation > 60 or changed_level:
                events.clear()
        if events and now - events[-1][0] < (30 if kind == 'route' else 2):
            return
        events.append((now, position, facing))
        if len(events) < (3 if kind == 'route' else 12) or now - events[0][0] < 60:
            return
        returns = []
        for when, point, heading in events:
            if (math.dist(point[:2], position[:2]) <= (3 if kind == 'route' else 4)
                    and abs(angle_delta(heading, facing)) <= .25
                    and (not returns or when - returns[-1] >= (30 if kind == 'route' else 20))):
                returns.append(when)
        if len(returns) >= 3 and not self.loop_respawn:
            self.loop_respawn = True
            logger.warning('Strongly confirmed %s loop after %.0fs and %d recovery events',
                           kind, now - events[0][0], len(events))
            if self.history and self.history_session:
                self.history.event('loop_confirmed', dict(kind=kind, position=position,
                    seconds=now - events[0][0], events=len(events), returns=len(returns)))
        return len(returns) >= 3

    def replan_if_looping(self, position, facing, now):
        """Detect revisited ground and confinement using active walking time."""
        elapsed = 0 if self.journey_observed_at is None else now - self.journey_observed_at
        self.journey_observed_at = now
        previous = self.journey[-1] if self.journey and not self.journey_boundary else None
        self.journey_boundary = False
        step = math.dist(position, previous[1]) if previous else 0.
        if elapsed < 0 or elapsed > 2 or step > 20:
            self.journey.clear()  # Pauses/teleports are not walked connections.
            self.clear_route_history(reset_loop=elapsed < 0 or step > 20,
                                     preserve_stalls=elapsed >= 0)
            previous = None
        else:
            self.journey_time += elapsed
        if self.loop_failures:
            _, origin, _ = self.loop_failures[0]
            if math.dist(position[:2], origin[:2]) > 60:
                self.loop_failures.clear()
                self.loop_respawn = False
        if previous and self.journey_time - previous[0] < .5:
            return False
        self.journey_distance += step if previous else 0.
        self.journey.append((self.journey_time, position, self.journey_distance))
        while self.journey and self.journey_time - self.journey[0][0] > 180:
            self.journey.popleft()
        loop = self.repeated_route(position)
        if loop:
            confirmed = self.confirm_loop('route', position, facing, now)
            loop = ((not self.progress_only or confirmed)
                    and self.journey_time - self.last_route_change_time >= 60
                    and self.journey_distance - self.last_route_change_distance >= 120)
        confined = False
        if not self.progress_only:
            recent = [row for row in self.journey if self.journey_time - row[0] <= 60]
            confined = (self.journey_time - recent[0][0] >= 60
                        and all(math.dist(position[:2], point[:2]) < 12
                                for _, point, _ in recent))
        if not loop and not confined:
            return False
        reason = 'repeated route' if loop else 'confined for 60 seconds'
        return self.abandon_course(position, facing, now, reason, short_recovery_angle())

    def escape_stall_loop(self, position, facing, now):
        """Look for sustained recovery attempts clustered on the same ground."""
        failures = self.stall_loop_failures
        while failures and not 0 <= now - failures[0][0] <= 180:
            failures.popleft()
        if not failures or math.dist(position, failures[0][1]) > 12:
            failures.clear()
        if failures and now - failures[-1][0] < 2:
            return False
        failures.append((now, position))
        if (len(failures) < 12 or now - failures[0][0] < 60
                or now - self.last_stall_loop_escape < 60):
            return False
        self.last_stall_loop_escape = now
        if self.history and self.history_session:
            self.history.event('loop_confirmed', dict(kind='stall', position=position,
                seconds=now - failures[0][0], events=len(failures)))
        # Small turns have already failed here. Try a course across the old trail.
        return self.abandon_course(position, facing, now, 'repeated stalls in the same area', math.pi / 2)

    def abandon_course(self, position, facing, now, reason, turn):
        self.abandoned_courses.append((position, self.forward_heading, self.journey_time))
        self.abandoned_courses = deque(
            (item for item in self.abandoned_courses if self.journey_time - item[2] < 1800),
            maxlen=24)

        def score(bearing):
            # Prefer a gentle change that leads away from the trail and from
            # headings already abandoned nearby. No pending ray gates walking.
            points = [(position[0] - math.sin(bearing) * length,
                       position[1] + math.cos(bearing) * length) for length in (4, 8, 16)]
            retracing = sum(max(0., 6 - math.dist(probe, point[:2]))
                            for probe in points for _, point, _, _ in self.route_history
                            if abs(position[2] - point[2]) <= 2.5)
            failed = sum(100 * max(0., 1 - abs(angle_delta(bearing, heading)) / (math.pi / 6))
                         for origin, heading, _ in self.abandoned_courses
                         if math.dist(origin[:2], position[:2]) < 30 and abs(origin[2] - position[2]) <= 3)
            wet = any(0 <= now - when < 90 and math.dist(origin[:2], position[:2]) < 12
                      and abs(origin[2] - position[2]) <= 3 and abs(angle_delta(bearing, heading)) < math.pi / 6
                      for origin, heading, when in self.water_encounters)
            return (wet, failed >= 50, round(retracing + failed, 3))

        candidates = [facing + side * turn for side in (-1, 1)]
        ranked = [(score(bearing), bearing) for bearing in candidates]
        self.course = self.forward_heading = min(ranked)[1]
        self.route_changes += 1
        self.turns += 1
        self.route_change_reason = reason
        if self.history and self.history_session:
            self.history.event('route_abandoned', {
                'reason': self.route_change_reason, 'position': position,
                'old_heading': self.abandoned_courses[-1][1], 'new_heading': self.forward_heading,
                'facing': facing, 'candidates': ranked, 'matched_route': self.repeat_match,
                'repeated_distance': self.repeated_distance,
                'match_span': (self.journey_distance - self.repeat_started_distance
                               if reason == 'repeated route' else 0),
                'history_points': len(self.route_history), 'active_time': self.journey_time,
                'walked': self.journey_distance})
        self.wall_following = False
        self.last_route_change_time = self.journey_time
        self.last_route_change_distance = self.journey_distance
        self.repeat_match = None
        self.repeated_distance = 0.
        self.journey.clear()
        self.journey.append((self.journey_time, position, self.journey_distance))
        self.blocked_forward_position = self.restore_probe = self.water_probe = None
        self.episode = RecoveryEpisode(position, self.course, self.journey_time)
        self.phase = 'detouring'
        self.attempts = 0
        self.request_jump = False
        self.distance_since_recovery = 0.
        return True

    def departure_course(self, position, facing):
        """Use earlier lives to avoid taking the same hospital exit again."""
        nearby = [point for _, point, _, bearing in self.route_history
                  if bearing is not None and abs(position[2] - point[2]) <= 2.5
                  and math.dist(position[:2], point[:2]) <= 30]
        if not nearby and not self.abandoned_courses:
            return facing

        def score(bearing):
            probes = [(position[0] - math.sin(bearing) * length,
                       position[1] + math.cos(bearing) * length) for length in (4, 8, 16, 24)]
            reuse = sum(max(0., 6 - math.dist(probe, point[:2]))
                        for probe in probes for point in nearby)
            failed = any(math.dist(p[:2], position[:2]) < 30 and abs(p[2] - position[2]) <= 3
                         and abs(angle_delta(bearing, h)) < math.pi / 3
                         for p, h, _ in self.abandoned_courses)
            return (failed, round(reuse, 3), abs(angle_delta(bearing, facing)))

        return min((facing + step * math.pi / 6 for step in range(-5, 7)), key=score)

    def water_at_ground(self, hit, level, probe, now, check_ceiling):
        if hit is None:
            return None
        if hit is False or hit[2]:
            return True
        x, y, floor_z = hit[0]
        if level is None or floor_z > level + .15:
            return False
        if not check_ceiling or probe.position[2] > level - 2:
            return True
        # A dry walker can pass below a wet grid cell if the floor ahead is
        # covered by a ceiling entirely below the water plane.
        ceiling_top = min(floor_z + 9, level - .15)
        if ceiling_top <= floor_z + 2:
            return True
        ceiling = self.terrain.sample_ray((x, y, ceiling_top), (x, y, floor_z + 2),
                                          0, now, probe.samples)
        return None if ceiling is None else ceiling is False or abs(ceiling[1][2]) < .65

    def water_ahead(self, position, facing, now, *, dry_footing=False):
        if getattr(self.terrain, 'can_swim', False):
            self.water_status = 'not required'
            return False
        water = self.terrain.water
        if water is None or not self.terrain.enabled:
            self.water_status = 'unavailable'
            return None
        if self.water_probe is not None and not self.water_probe.valid(position, facing, now):
            self.water_probe = None
            self.water_check_at = now
        if self.water_probe is None:
            if now < self.water_check_at:
                return None
            self.water_probe = TerrainProbe(position, facing, now)
        probe = self.water_probe
        origin, bearing = probe.position, probe.heading
        dx, dy = -math.sin(bearing), math.cos(bearing)
        cautious = getattr(self.terrain, 'cautious_water', False)
        check_ceiling = cautious and dry_footing
        distances = (2, 4, 6, 8) if cautious else (4,)
        hazard = False
        reference, previous_length = origin[2], 0
        # Check intermediate support too: a dry bank beyond a narrow channel
        # must not hide the water between it and the player. Vertical probes
        # follow descending ground instead of assuming the current elevation.
        for length in distances:
            x, y = origin[0] + dx * length, origin[1] + dy * length
            level = water.level(x, y)
            if level is None:
                continue
            rise = (length - previous_length) * .65
            top = reference + rise
            bottom = (x, y, min(reference - 2, level - 1))
            # Keep the first ray below overhead surfaces. If it starts under
            # a steep bank, look for a dry connection to the last ground hit.
            hit = self.terrain.sample_ray((x, y, top), bottom, 2, now, probe.samples)
            if hit is False and previous_length:
                half_step = (length - previous_length) / 2
                middle = previous_length + half_step
                mid_x, mid_y = origin[0] + dx * middle, origin[1] + dy * middle
                mid_level = water.level(mid_x, mid_y)
                mid_bottom = reference - 2 if mid_level is None else min(reference - 2, mid_level - 1)
                support = self.terrain.sample_ray((mid_x, mid_y, reference + half_step),
                    (mid_x, mid_y, mid_bottom), 2, now, probe.samples)
                mid_water = self.water_at_ground(support, mid_level, probe, now, check_ceiling)
                if mid_water is None:
                    hit = None
                elif not mid_water and support[0][2] + half_step > top:
                    hit = self.terrain.sample_ray((x, y, support[0][2] + half_step),
                        (x, y, top), 2, now, probe.samples)
            wet = self.water_at_ground(hit, level, probe, now, check_ceiling)
            if wet is None:
                self.water_status = 'pending'
                return None
            if wet:
                hazard = True
                break
            reference, previous_length = hit[0][2], length
        self.water_probe = None
        self.water_check_at = now + (.15 if cautious else .35)
        self.water_status = 'hazard' if hazard else 'clear'
        return hazard

    def corridor_clear(self, probe, now, length):
        """Tri-state dry support and collision check for one fixed probe."""
        start = self.terrain.ground(*probe.position, now, samples=probe.samples)
        if start is None or start is False:
            return start
        x, y = start[0] - math.sin(probe.heading) * length, start[1] + math.cos(probe.heading) * length
        end = self.terrain.ground(x, y, start[2], now, samples=probe.samples)
        if end is False:
            end = self.terrain.ground(x, y, start[2] + length * .65, now, samples=probe.samples)
        if end is None or end is False:
            return end
        return self.terrain.corridor(start, end, now, dynamic=True, samples=probe.samples)

    def dry_escape(self, position, now):
        """Try a bounded set of dry corridors; pending probes keep feet still."""
        pending = []
        for probe in self.water_escape or ():
            if not probe.valid(position, probe.heading, now):
                continue
            if self.hazard_ahead(position, probe.heading):
                continue
            clear = self.corridor_clear(probe, now, 4)
            if clear is None:
                pending.append(probe)
            if clear is True:
                self.course = probe.heading
                if self.water_retreats and math.dist(position, self.water_retreats[-1][0]) < 1:
                    self.water_retreats.pop()
                self.water_retreats.append((position, self.course, now))
                self.water_escape = None
                self.water_probe = None
                if self.history and self.history_session:
                    self.history.event('dry_water_escape', dict(position=position, course=self.course))
                return
        self.water_escape = pending or None

    def avoid_water(self, position, facing, now):
        """Escape repeated shoreline turns instead of restoring the wet course."""
        self.confirm_loop('water', position, facing, now)
        self.water_encounters = deque(
            ((p, h, t) for p, h, t in self.water_encounters if 0 <= now - t < 90
             and math.dist(p[:2], position[:2]) < 25 and abs(p[2] - position[2]) < 3), maxlen=12)
        self.water_encounters.append((position, facing, now))
        self.wall_following = False
        turn = short_recovery_angle()
        side = self.episode.side if self.episode and self.episode.side is not None else -1
        self.course = facing + side * turn
        if len(self.water_encounters) == 3:
            # Prefer the approach we actually walked, before the first hazard.
            first = self.water_encounters[0][0]
            approach = next((p for _, p, _ in reversed(self.journey)
                             if 6 <= math.dist(p[:2], position[:2]) <= 20
                             and math.dist(p[:2], first[:2]) >= 6
                             and abs(p[2] - position[2]) <= 2.5), None)
            retreat = (heading_to(position, approach) if approach else
                       self.water_encounters[0][1] + math.pi)
            self.water_retreats = deque(
                ((p, h, t) for p, h, t in self.water_retreats if 0 <= now - t < 300
                 and math.dist(p[:2], position[:2]) < 60), maxlen=8)
            # A -> B -> A is a failed retreat even when each leg is too short
            # for the long-route detector. Keep both failed directions.
            returning = (bool(self.water_retreats)
                and math.dist(self.water_retreats[-1][0][:2], position[:2]) > 12
                and any(math.dist(p[:2], position[:2]) < 6 and abs(p[2] - position[2]) < 3
                        for p, _, _ in self.water_retreats))
            shuttle = heading_to(position, self.water_retreats[-1][0]) if returning else None
            if returning:
                self.abandoned_courses.extend((position, h, self.journey_time)
                                              for h in (shuttle, shuttle + math.pi))
            if getattr(self.terrain, 'enabled', False):
                def score(bearing):
                    failed = ((shuttle is not None and abs(math.cos(bearing - shuttle)) > .5)
                              or any(abs(angle_delta(bearing, h)) < math.pi / 3
                                     and abs(p[2] - position[2]) <= 3
                                     for p, h, _ in self.water_retreats))
                    end = (position[0] - math.sin(bearing) * 4,
                           position[1] + math.cos(bearing) * 4)
                    reuse = sum(max(0., 4 - math.dist(end, p[:2]))
                                for _, p, _ in self.journey if abs(p[2] - position[2]) <= 2.5)
                    return (failed, round(abs(angle_delta(bearing, facing)), 6),
                            reuse, abs(angle_delta(bearing, retreat)))
                bearings = [facing + i * math.pi / 6 for i in range(-5, 7) if abs(i) != 1]
                bearings.extend((facing - turn, facing + turn))
                bearings.sort(key=score)
                self.water_escape = [TerrainProbe(position, h, now) for h in bearings]
            self.water_retreats.append((position, self.course, now))
            self.route_changes += 1
            self.route_change_reason = ('repeated shoreline route' if returning
                                        else 'repeated water avoidance')
            if self.history and self.history_session:
                self.history.event('water_loop_escape', {'position': position,
                    'course': self.course, 'encounters': len(self.water_encounters), 'approach': approach})
            # Until a corridor is verified, keep the ordinary short turn.
            # A blind reversal can repeat the same two arcs on a narrow pier.
        self.blocked_forward_position = position
        self.restore_probe = None
        self.water_turn = True
        self.phase = 'avoiding_water'
        self.water_probe = None
        self.water_check_at = now
        self.turns += 1
        self.last_water_turn = now
        if self.history and self.history_session:
            self.history.event('water_avoidance', dict(position=position, facing=facing, course=self.course))
        self.pause(now, water=True)

    def can_resume_forward(self, position, now):
        if self.hazard_ahead(position, self.forward_heading):
            return False
        if self.blocked_forward_position is not None:
            dx = self.blocked_forward_position[0] - position[0]
            dy = self.blocked_forward_position[1] - position[1]
            ahead = -dx * math.sin(self.forward_heading) + dy * math.cos(self.forward_heading)
            beside = abs(dx * math.cos(self.forward_heading) + dy * math.sin(self.forward_heading))
            if ahead >= 0 and beside < 8:
                return False
        if not self.terrain.enabled:
            return False
        if self.restore_probe is None or not self.restore_probe.valid(position, self.forward_heading, now):
            self.restore_probe = TerrainProbe(position, self.forward_heading, now)
        clear = self.corridor_clear(self.restore_probe, now, 8)
        if clear is not None:
            self.restore_probe = None
        return clear is True

    def remember_wedge(self, position, facing, now):
        """A stationary unsupported ped is failed terrain, not a continuing fall."""
        if not any(math.dist(position, point) < 2 for point in self.hazards):
            self.hazards.append(position)
            if self.history:
                try:
                    self.history.remember_hazard(position)
                except (OSError, ValueError, sqlite3.Error) as error:
                    logger.warning('Could not save wedged terrain: %s', error)
        self.course = self.forward_heading = facing + math.pi
        self.episode = RecoveryEpisode(position, self.course, self.journey_time)
        self.phase = 'detouring'
        self.route_changes += 1
        self.stalls += 1
        self.route_change_reason = 'stationary unsupported player'
        self.request_jump = False
        self.restore_probe = self.water_probe = None
        self.water_escape = None
        self.walking_speed.pause()
        if self.history and self.history_session:
            self.history.event('wedged_terrain', dict(position=position, course=self.course))

    def hazard_ahead(self, position, bearing):
        """Avoid approaching a failed spot, while allowing movement out of it."""
        dx, dy = -math.sin(bearing), math.cos(bearing)
        for point in self.hazards:
            if abs(point[2] - position[2]) > 2.5:
                continue
            x, y = point[0] - position[0], point[1] - position[1]
            along, across = x * dx + y * dy, abs(x * dy - y * dx)
            if along > .25 and along <= 7 and across < 3:
                return True
        return False

    def avoid_hazards(self, position, facing):
        if self.course is None or not self.hazard_ahead(position, self.course):
            return False
        candidates = [facing + step * math.pi / 6 for step in range(-5, 7)]
        self.course = min(candidates, key=lambda bearing: (
            self.hazard_ahead(position, bearing), abs(angle_delta(bearing, self.course))))
        self.forward_heading = self.course
        self.phase = 'detouring'
        self.episode = RecoveryEpisode(position, self.course, self.journey_time)
        self.route_changes += 1
        self.route_change_reason = 'avoiding known wedged terrain'
        self.request_jump = False
        return True

    def relocate(self, position, facing, reason='discontinuous movement', *, preserve_stalls=False):
        """Invalidate local intent and queries while retaining visited routes."""
        self.clear_route_history(reason, preserve_stalls=preserve_stalls)
        self.journey.clear()
        self.journey_observed_at = None
        self.course = self.forward_heading = facing
        self.episode = None
        self.attempts = 0
        self.phase = 'walking'
        self.wall_following = self.water_turn = False
        self.water_encounters.clear()
        self.water_retreats.clear()
        self.water_escape = None
        self.blocked_forward_position = self.restore_probe = self.water_probe = None
        self.water_check_at = 0.
        self.distance_since_recovery = 0.
        self.walking_speed = WalkingSpeed(forward_only=self.progress_only,
                                          detect_sliding=getattr(self.terrain, 'detect_sliding', False) is True)
        self.alignment_stall = None
        self.last_position = position
        self.terrain.reset()

    def reset_recovery_cycle(self):
        """Reset local actions without erasing progress or loop evidence."""
        self.attempts = 0
        if self.episode:
            self.episode.attempts = 0

    def complete_recovery(self, position):
        episode = self.episode
        if self.history and self.history_session:
            self.history.event('recovery_completed', dict(position=position, origin=episode.origin,
                attempts=self.attempts, active_seconds=self.journey_time - episode.started))
        self.episode = None
        self.attempts = 0

    def recover(self, position, facing, now, event, can_jump):
        """Advance one step in the obstacle recovery sequence after a stall."""
        self.request_jump = False
        if self.episode is None:
            self.episode = RecoveryEpisode(position, self.forward_heading, self.journey_time)
        episode = self.episode
        sliding = event == 'sliding'
        if event == 'blocked':
            episode.attempts = episode.attempts % RECOVERY_STEPS + 1
        self.attempts = episode.attempts
        self.stalls += int(event == 'blocked')
        self.slow_turns += int(event in ('slow', 'sliding'))
        self.sliding_turns += int(sliding)
        self.distance_since_recovery = 0.
        self.restore_probe = None
        self.wall_following = sliding
        self.phase = 'detouring'
        if sliding or abs(angle_delta(self.course, self.forward_heading)) < .35:
            self.blocked_forward_position = position
        self.request_jump = event == 'blocked' and can_jump and episode.attempts != self.sweep_attempt
        if not self.request_jump:
            travel_heading = self.walking_speed.travel_heading if sliding else None
            if travel_heading is not None:
                episode.side = 1 if angle_delta(travel_heading, facing) > 0 else -1
                self.course = travel_heading
            else:
                if episode.side is None:
                    episode.side = random.choice((-1, 1))
                elif event == 'blocked' and episode.attempts == self.sweep_attempt:
                    # Fall back to turning in place when the controller cannot sweep on foot.
                    episode.side = -episode.side
                self.course = facing + episode.side * short_recovery_angle()
        if self.history and self.history_session:
            self.history.event('stall_recovery' if event == 'blocked' else 'wall_sliding' if sliding else 'slow_movement',
                dict(position=position, action='jump' if self.request_jump else 'turn',
                     attempt=self.attempts, side=episode.side, course=self.course, forward_heading=self.forward_heading,
                     travel_heading=self.walking_speed.travel_heading, speed=self.walking_speed.speed))
        self.walking_speed.pause()
        self.turns += int(not self.request_jump)
        return ('wall recovery: trying a jump' if self.request_jump else
                'wall recovery: sliding; aligning with wall' if sliding else 'wall recovery: adjusting course')

    def observe_state(self, state):
        """Apply the same discontinuity rules before sensing, actions or steering."""
        self.sync_history(state)
        position = tuple(state['position'][axis] for axis in ('x', 'y', 'z'))
        facing = state.get('camera_heading')
        facing = state['heading'] if facing is None else facing
        identity = (state.get('pid'), state.get('identity'))
        identity_changed = self.last_identity is not None and identity != self.last_identity
        changed = ((self.last_position is not None and (math.dist(position[:2], self.last_position[:2]) > 20
                   or abs(position[2] - self.last_position[2]) > 8))
                   or identity_changed)
        if changed:
            # A recovery excursion can break the trail and still return to the same stall.
            self.relocate(position, facing, preserve_stalls=not identity_changed)
        self.last_position, self.last_identity = position, identity
        return changed

    def tick(self, state, now, *, can_jump=False, commanded=True):
        self.observe_state(state)
        position = self.last_position
        facing = state.get('camera_heading')
        facing = state['heading'] if facing is None else facing
        self.observed_facing = facing
        in_water = bool(state.get('in_water'))
        can_swim = getattr(self.terrain, 'can_swim', False)
        swimming = in_water and can_swim
        if can_swim and in_water != bool(getattr(self, 'motion_flags', 0) & 1):
            self.walking_speed.pause()
            self.alignment_stall = None
        self.motion_flags = (int(in_water) | int(bool(state.get('standing', True))) << 1
                             | int(bool(state.get('in_air'))) << 2)
        if self.course is None:
            self.course = facing if self.progress_only else self.departure_course(position, facing)
            if self.forward_heading is None:
                self.forward_heading = self.course
        avoided_hazard = not self.progress_only and self.avoid_hazards(position, facing)
        self.request_jump = False
        if self.terrain.sensor is not None:
            self.terrain.sensor.pump(now)
        if state.get('in_air') or (not swimming and not state.get('standing', True)):
            self.pause(now, reset_loop=False)
            self.status = ('terrain recovery: escaping unsupported ground'
                           if not state.get('in_air') and self.route_change_reason == 'stationary unsupported player'
                           else 'continuing through jump or fall')
            return self.course, True, self.status
        replanned = self.replan_if_looping(position, facing, now)
        aligned = abs(angle_delta(self.course, facing)) <= .25
        monitoring = not self.water_turn and (swimming or not in_water)
        measuring = commanded and aligned and monitoring and not replanned
        # Depth and surface bobbing do not describe progress along the swim heading.
        motion_position = (position[0], position[1], 0.) if swimming else position
        progress_heading = self.course if self.progress_only else facing
        event = self.walking_speed.motion(motion_position, now, progress_heading, commanded=measuring,
            wall_following=self.wall_following)
        # Alignment releases forward input, so the commanded-motion detector
        # cannot see a player wedged against garage geometry. Give ordinary
        # turns 2.6 seconds, then use the same recovery cycle as a
        # walking stall. Heading changes alone are not physical progress.
        if not self.progress_only and not aligned and monitoring:
            previous = self.alignment_stall
            if (previous is None or not 0 <= now - previous[1] <= 1
                    or math.dist(motion_position, previous[2]) >= .65):
                previous = (now, now, motion_position)
            self.alignment_stall = (previous[0], now, previous[2])
            if now - previous[0] >= 2.6:
                event = 'blocked'
                self.alignment_stall = None
        else:
            self.alignment_stall = None
        normal_speed = (self.walking_speed.speed is not None and not self.walking_speed.sliding
                        and self.walking_speed.speed >= self.walking_speed.expected * .85)
        # Straight displacement from the recovery point cannot be inflated by circling.
        if self.episode:
            self.distance_since_recovery = math.dist(position[:2], self.episode.origin[:2])
            healthy = measuring and event is None
            if self.progress_only:
                recovered = healthy and self.walking_speed.forward_progress >= RECOVERY_FORWARD_DISTANCE
            else:
                recovered = self.episode.succeeded(position, self.journey_time, healthy and normal_speed)
            if recovered:
                self.complete_recovery(position)
        status = None
        if event == 'blocked' and not in_water and self.escape_stall_loop(position, facing, now):
            self.stalls += 1
            self.walking_speed.pause()
            replanned = True
        elif event:
            status = self.recover(position, facing, now, event, can_jump and not in_water)
        if self.water_escape:
            self.dry_escape(position, now)
        water_aligned = abs(angle_delta(self.course, facing)) <= .2
        water = (self.water_ahead(position, facing, now, dry_footing=not state.get('in_water'))
                 if not self.water_escape and (not self.water_turn or water_aligned) else None)
        if water:
            self.water_turn = True
            self.phase = 'avoiding_water'
            self.request_jump = False
            if now - self.last_water_turn >= 2:
                self.avoid_water(position, facing, now)
        if self.water_turn and water_aligned and water is False:
            self.water_turn = False
            self.forward_heading = self.course
            self.episode = None
            self.phase = 'walking'
        detouring = abs(angle_delta(self.course, self.forward_heading)) > .05
        large_return = abs(angle_delta(self.forward_heading, self.course)) > MAX_RECOVERY_TURN + 1e-6
        if (not self.water_turn and detouring and large_return
                and self.distance_since_recovery >= 3 and normal_speed):
            # A working detour becomes the new course. Returning to stale
            # intent after a wall or jump can otherwise demand a half-turn.
            if self.history and self.history_session:
                self.history.event('detour_adopted', dict(position=position, course=self.course,
                    old_heading=self.forward_heading, facing=facing))
            self.forward_heading = self.course
            self.phase = 'walking'
            self.wall_following = False
            detouring = False
        if (not self.progress_only and not self.water_turn and detouring and (not self.wall_following or normal_speed)
                and not large_return and self.distance_since_recovery >= 3 and self.can_resume_forward(position, now)):
            self.wall_following = False
            self.course = self.forward_heading
            self.phase = 'walking'
            self.turns += 1
        # A completed episode may adopt the successful detour as its new exploration course.
        if self.phase == 'detouring' and self.episode is None and (aligned or not self.progress_only):
            self.phase = 'walking'
            self.wall_following = False
            self.forward_heading = self.course
        moving = not self.water_turn
        if not moving:
            self.pause(now, water=True)
        self.status = ('turning away from water' if not moving else
                       status or ('avoiding known wedged terrain' if avoided_hazard else
                                  'exploring: abandoned looping heading; following a new course' if replanned
                                  else 'walking: holding clear course'))
        if self.terrain.sensor is not None:
            self.terrain.sensor.pump(now)
        return self.course, moving, self.status

    def report(self):
        return {'policy': 'movement_first', 'phase': self.phase, 'status': self.status, 'course': self.course,
                'known_terrain_hazards': len(self.hazards),
                'water_sensing': self.water_status, 'recovery_attempts': self.attempts,
                'forward_heading': self.forward_heading,
                'blocked_forward_position': self.blocked_forward_position,
                'detouring': self.course is not None and self.forward_heading is not None
                              and abs(angle_delta(self.course, self.forward_heading)) > .05,
                'turns': self.turns, 'physical_stalls': self.stalls,
                'route_changes': self.route_changes, 'route_change_reason': self.route_change_reason,
                'repeated_route_distance': self.repeated_distance,
                'route_history_points': len(self.route_history),
                'water_turn': self.water_turn,
                'loop_respawn': self.loop_respawn,
                'loop_failure_events': len(self.loop_failures),
                'loop_evidence_seconds': (self.loop_failures[-1][0] - self.loop_failures[0][0]
                                          if self.loop_failures else 0.),
                'loop_route_confirmations': len(self.loop_routes),
                'stall_loop_events': len(self.stall_loop_failures),
                'walking_speed': self.walking_speed.speed, 'normal_speed': self.walking_speed.expected,
                'slow_turns': self.slow_turns,
                'sliding_turns': self.sliding_turns,
                'jump_recovery': self.request_jump, 'corridor': [], 'checking_direction': None}

