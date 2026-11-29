"""Bounded, asynchronous collision sensing and local walking routes.

Only the native game thread executes engine functions. Python publishes batches
and plans over collision-tested connections; unknown space is never a clear ray.
"""

import heapq
import logging
import math
import sqlite3
import struct
import time
from collections import OrderedDict, defaultdict, deque
from pathlib import Path

from core.files import read_json, sha256
from core.navigation import WaterMap, WalkingSpeed, angle_delta, closest_point_on_segment, heading_to
from core.winmemory import k32, module_export


logger = logging.getLogger(__name__)
HEADER = struct.Struct('<7I')
RAY = struct.Struct('<6fII6fI')
MAX_RAYS = 64
MAX_RAY_SPAN = 16.0  # Each native query rejects larger coordinate spans.
STEP = 2.0
RADIUS = 9  # 36 by 36 metres; both map size and search work are bounded.


class NativeTerrain:
    """Single-writer mailbox, short-lived dynamic rays, bounded static cache."""

    def __init__(self, memory):
        self.mem = memory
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
            manifest = read_json(Path(__file__).parent / 'native/background.json')
            module = memory.module('GTW.BackgroundInput.asi') if hasattr(memory, 'module') else None
            rva = manifest.get('terrain_rva')
            if not module:
                return
            length = HEADER.size + MAX_RAYS * RAY.size
            if sha256(module['path']) == manifest['sha256']:
                if rva is None:
                    return
                if not 0 <= rva <= module['size'] - length:
                    raise ValueError('Invalid terrain mailbox bounds')
                address = module['base'] + rva
            else:
                address = module_export(memory, module, 'GTWTerrain', length)
            protocol, game, ready, request, complete, _, _ = memory.unpack(address, '7I')
            expected = {'san_andreas': 1, 'vice_city': 2, 'gta_iii': 3}[memory.profile.id]
            if (protocol, game, ready) != (1, expected, 1):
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
                    if hit not in (0, 1) or wet not in (0, 1) or not all(
                            math.isfinite(v) for v in (*point, *normal)):
                        raise ValueError('Invalid native collision result')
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
    """Direct surface routes, with bounded A* only when a corridor is blocked."""

    def __init__(self, sensor, *, can_swim=False, water=None):
        self.sensor, self.can_swim = sensor, can_swim
        self.water = water
        self.in_water = False
        self.reset()

    def reset(self):
        self.anchor = None
        self.goal = None
        self.path = []
        self.feet_offset = None
        self.status = 'waiting for terrain samples'
        self.blocked = False
        self.temporary = False
        self.nodes = 0
        self.dynamic_blocks = {}
        self.validated = None
        self.refresh_at = 0.
        self.search_at = 0.
        self.plans = getattr(self, 'plans', 0)
        self.proposal = None
        self.direct = True
        self.refresh_probe = None
        self.last_position = None
        self.search_context = None
        self.search_samples = {}

    @property
    def enabled(self):
        return self.sensor.enabled

    def sample_ray(self, start, end, flags, now, samples=None):
        key = ('ray', start, end, flags)
        if samples is not None and key in samples:
            return samples[key]
        result = self.sensor.ray(start, end, flags, now)
        if samples is not None and result is not None:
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

    def search(self, start, target, now):
        """Unknown edges request samples and defer; never become traversable."""
        if (self.search_context is None or self.search_context[1] != target
                or math.dist(start, self.search_context[0]) > .5):
            self.search_context = (start, target)
            self.search_samples = {}
        # A bounded search spans asynchronous batches. Retain completed static
        # samples for this attempt so early clear rays cannot expire faster
        # than the frontier advances. Actual walking still checks dynamic rays.
        start = self.search_context[0]

        def sample(kind, *points):
            key = (kind, *points)
            if key not in self.search_samples:
                result = (self.ground(*points, now) if kind == 'ground'
                          else self.corridor(*points, now, samples=self.search_samples))
                if result is not None:
                    self.search_samples[key] = result
                return result
            return self.search_samples[key]

        origin = (0, 0, round(start[2], 1))
        positions = {origin: start}
        costs, parents = {origin: 0.}, {}
        queue = [(math.dist(start[:2], target[:2]), 0., origin)]
        waiting = False
        best = origin
        self.nodes = 0
        while queue and self.nodes < 500:
            _, cost, key = heapq.heappop(queue)
            if cost != costs[key]:
                continue
            point = positions[key]
            self.nodes += 1
            if math.dist(point[:2], target[:2]) < 1.5:
                path = [point]
                while key in parents:
                    key = parents[key]
                    path.append(positions[key])
                return list(reversed(path))[1:]
            if math.dist(point[:2], target[:2]) < math.dist(positions[best][:2], target[:2]):
                best = key
            for ox, oy in ((0, 1), (1, 0), (0, -1), (-1, 0),
                           (1, 1), (-1, 1), (1, -1), (-1, -1)):
                gx, gy = key[0] + ox, key[1] + oy
                if abs(gx) > RADIUS or abs(gy) > RADIUS:
                    continue
                ground = sample('ground', start[0] + gx * STEP, start[1] + gy * STEP, point[2])
                if ground is None:
                    waiting = True
                    continue
                if ground is False:
                    continue
                neighbour = (gx, gy, round(ground[2], 1))
                candidate = cost + math.dist(point, ground)
                if candidate >= costs.get(neighbour, math.inf):
                    continue
                clear = sample('corridor', point, ground)
                if clear is None:
                    waiting = True
                    continue
                if not clear:
                    continue
                costs[neighbour], parents[neighbour], positions[neighbour] = candidate, key, ground
                heapq.heappush(queue, (candidate + math.dist(ground[:2], target[:2]), candidate, neighbour))
        if waiting:
            return None
        return []

    def direct_segment(self, feet, target, now):
        """Commit a long clear course; A* is only needed when this is blocked."""
        if self.proposal is None:
            length = math.dist(feet[:2], target[:2])
            scale = min(1., 8 / max(length, .01))
            end = (feet[0] + (target[0] - feet[0]) * scale,
                   feet[1] + (target[1] - feet[1]) * scale, feet[2])
            self.proposal = (feet, end)
        origin, end = self.proposal
        ground = self.ground(*end, now)
        clear = ground if ground is None or ground is False else self.corridor(origin, ground, now, dynamic=True)
        if clear is True:
            self.path = [ground]
            self.validated = (origin, ground, now + 1.5)
            self.refresh_at, self.refresh_probe = now + .6, None
            self.proposal = None
        elif clear is False:
            self.proposal = None
            self.direct = False
        return clear

    def route(self, position, target, now, *, in_water=False):
        if self.in_water != in_water:
            self.reset()
            self.in_water = in_water
        self.sensor.pump(now)
        if not self.enabled:
            return target
        self.blocked = False
        self.temporary = False
        teleported = (self.last_position is not None and
                      (math.dist(position[:2], self.last_position[:2]) > 20
                       or abs(position[2] - self.last_position[2]) > 8))
        self.last_position = position
        # A new action, teleport, surface change, or destination starts a new map.
        if self.anchor is None or teleported:
            self.anchor, self.goal, self.path = position, target, []
            self.feet_offset = None
            self.validated = None
            self.search_at = 0.
            self.proposal, self.refresh_probe, self.direct = None, None, True
        elif self.goal != target:
            # Graph waypoints change routinely. Ground calibration belongs to
            # the current surface, not to each individual pedestrian node.
            forward = (self.path and abs(angle_delta(heading_to(position, target),
                       heading_to(position, self.path[-1]))) < .4)
            self.goal = target
            if not forward:
                self.path, self.validated = [], None
                self.proposal, self.refresh_probe = None, None
            self.direct = True
            self.search_at = 0.
        if self.feet_offset is None:
            ground = self.ground(*position, now)
            if ground is None:
                self.sensor.pump(now)
                self.status = 'sampling ground beneath walker'
                return None
            if ground is False:
                self.blocked = True
                self.status = 'no walkable ground beneath walker'
                return None
            self.feet_offset = position[2] - ground[2]
        feet = (position[0], position[1], position[2] - self.feet_offset)
        while self.path and math.dist(feet[:2], self.path[0][:2]) < .7:
            self.path.pop(0)
        extending = (self.direct and len(self.path) <= 1 and (not self.path or
                     (math.dist(feet[:2], self.path[0][:2]) < 4 and
                      math.dist(feet[:2], target[:2]) > math.dist(feet[:2], self.path[0][:2]) + 2)))
        if self.proposal is not None or extending:
            clear = self.direct_segment(feet, target, now)
            if clear is None and not self.path:
                self.status = 'checking the next continuous walking corridor'
                self.sensor.pump(now)
                return None
        if self.path:
            previous = self.validated
            nearest = (closest_point_on_segment(feet, previous[0], previous[1])
                       if previous else feet)
            lateral = math.dist(feet[:2], nearest[:2])
            covered = (previous and previous[1] == self.path[0] and now < previous[2]
                       # Small steering arcs should not pulse forward off/on
                       # while a fresh corridor query is still in flight.
                       and lateral < .5
                       and abs(feet[2] - nearest[2]) < .6)
            refreshed = not covered or now >= self.refresh_at or lateral >= .25
            if refreshed:
                if self.refresh_probe is None or self.refresh_probe[1] != self.path[0]:
                    self.refresh_probe = (feet, self.path[0])
                clear = self.corridor(*self.refresh_probe, now, dynamic=True)
            else:
                clear = True
            if clear is None and covered:
                # The old corridor is still valid while its replacement is
                # checked. Query latency must not release forward every cycle.
                self.sensor.pump(now)
                point = previous[1]
                self.status = 'following collision-tested terrain route'
                return (point[0], point[1], point[2] + self.feet_offset)
            if clear:
                if refreshed:
                    self.validated = (*self.refresh_probe, now + 1.5)
                    self.refresh_probe = None
                    self.refresh_at = now + .6
                self.sensor.pump(now)
                point = self.path[0]
                self.status = 'following collision-tested terrain route'
                return (point[0], point[1], point[2] + self.feet_offset)
            if clear is False:
                self.path = []
                self.validated = None
                self.refresh_probe = None
                self.direct = False
                self.proposal = None
            elif clear is None:
                self.status = 'refreshing terrain clearance'
        if not self.path:
            if now < self.search_at:
                self.status = 'checking terrain and obstacle clearance'
                return None
            self.search_at = now + .1
            self.plans += 1
            # Keep distant pedestrian destinations in reach of a bounded local map.
            length = math.dist(feet[:2], target[:2])
            scale = min(1., 14 / max(length, .01))
            local = (feet[0] + (target[0] - feet[0]) * scale,
                     feet[1] + (target[1] - feet[1]) * scale, feet[2])
            self.path = self.search(feet, local, now)
            if self.path == []:
                self.blocked = True
                self.temporary = any(expiry > now for expiry in self.dynamic_blocks.values())
                self.status = 'no safe local route; choosing another approach'
            elif self.path:
                # The search caches static geometry for longer. The next actual
                # step must also pass a fresh, short-lived vehicle check.
                self.status = 'checking moving obstacles along terrain route'
            else:
                self.path = []
                self.status = 'checking terrain and obstacle clearance'
        if self.path:
            self.corridor(feet, self.path[0], now, dynamic=True)
        self.sensor.pump(now)
        return None

    def report(self):
        return {'enabled': self.enabled, 'status': self.status if self.enabled else self.sensor.reason,
                'checked_rays': self.sensor.checked, 'search_nodes': self.nodes,
                'route_searches': self.plans,
                'route': self.path, 'water_checks': self.sensor.mem.profile.id != 'gta_iii'}


class ExplorationPilot:
    """Walk, recover from stalls, and abandon circling or confined journeys.

    Terrain replies never gate ordinary walking. They only identify water and
    help restore the original heading after a successful obstacle detour.
    """

    def __init__(self, terrain, *, history=None):
        self.terrain = terrain
        self.history = history
        self.history_session = None
        self.history_retry_at = 0.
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
        self.progress_origin = None
        self.progress_at = 0.
        self.distance_since_recovery = 0.
        self.attempts = self.turns = self.stalls = 0
        self.request_jump = False
        self.blocked_forward_position = None
        self.restore_probe = self.water_probe = None
        self.restore_samples = {}
        self.water_check_at = 0.
        self.last_water_turn = float('-inf')
        self.water_turn = False
        self.water_encounters = deque(maxlen=12)
        self.walking_speed = WalkingSpeed()
        self.slow_turns = 0
        self.sliding_turns = 0
        self.journey = deque(maxlen=721)
        if not hasattr(self, 'route_history'):
            self.wall_failures = []
            self.abandoned_courses = deque(maxlen=24)
            self.journey_time = self.journey_distance = 0.
            self.route_history = deque()
            self.route_cells = defaultdict(dict)
            self.last_route_change_time = self.last_route_change_distance = float('-inf')
            self.route_changes = 0
        self.journey_observed_at = None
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

    def pause(self, now, *, water=False):
        self.progress_origin = None
        self.progress_at = now
        if not water:
            self.journey_observed_at = None
        self.walking_speed.pause()

    def clear_route_history(self, reason='discontinuous movement'):
        # Break the walking connection, retaining earlier lives for comparison.
        self.route_boundary = True
        self.repeat_match = None
        self.repeated_distance = 0.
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
                    self.wall_failures = []
                metadata, rows = self.history.start(session)
                self.history_session = session
                current = tuple(state['position'][axis] for axis in ('x', 'y', 'z'))
                displaced = rows and math.dist(current, rows[-1][1]) > 20
                if displaced:
                    self.history.new_segment('position changed during controller handoff')
                for key in ('journey_time', 'journey_distance', 'forward_heading', 'course',
                            'route_changes', 'last_route_change_time', 'last_route_change_distance',
                            'blocked_forward_position', 'route_change_reason', 'water_turn'):
                    if key in metadata:
                        setattr(self, key, metadata[key])
                self.abandoned_courses = deque(metadata.get('abandoned_courses', ()), maxlen=24)
                self.wall_failures = metadata.get('wall_failures', [])
                for row in rows:
                    self.route_history.append(row)
                    self.route_cells[self.route_cell(row[1])][row[2]] = row
                if displaced:
                    self.course = self.forward_heading = None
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
        metadata['wall_failures'] = self.wall_failures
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
            bucket = self.route_cells[self.route_cell(row[1])]
            del bucket[row[2]]
            if not bucket:
                del self.route_cells[self.route_cell(row[1])]
        if not history or self.route_boundary:
            self.route_boundary = False
            if history:
                self.journey_distance += .001  # Unique index across non-walked boundaries.
            history.append((self.journey_time, position, self.journey_distance, None))
            self.route_cells[self.route_cell(position)][self.journey_distance] = history[-1]
            if self.history and self.history_session:
                self.record_sample(history[-1])
            return False
        previous = history[-1]
        step = math.dist(position[:2], previous[1][:2])
        if step < 2:
            return False
        direction = ((position[0] - previous[1][0]) / step,
                     (position[1] - previous[1][1]) / step)
        cx, cy, cz = self.route_cell(position)
        matches = []
        for x in range(cx - 1, cx + 2):
            for y in range(cy - 1, cy + 2):
                for z in range(cz - 1, cz + 2):
                    for row in self.route_cells.get((x, y, z), {}).values():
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
        row = (self.journey_time, position, self.journey_distance, direction)
        history.append(row)
        self.route_cells[self.route_cell(position)][self.journey_distance] = row
        if self.history and self.history_session:
            self.record_sample(row)
        span = self.journey_distance - self.repeat_started_distance
        return (self.repeated_distance >= 80 and self.repeated_distance >= span * .8
                and self.journey_time - self.last_route_change_time >= 60
                and self.journey_distance - self.last_route_change_distance >= 120)

    def record_sample(self, row):
        self.history.sample(row, heading=getattr(self, 'observed_facing', None), course=self.course,
                            forward_heading=self.forward_heading, flags=getattr(self, 'motion_flags', 0))

    def replan_if_looping(self, position, facing, now, *, blocked=False):
        """Detect revisited ground and confinement using active walking time."""
        elapsed = 0 if self.journey_observed_at is None else now - self.journey_observed_at
        self.journey_observed_at = now
        previous = self.journey[-1] if self.journey else None
        step = math.dist(position, previous[1]) if previous else 0.
        if elapsed < 0 or elapsed > 2 or step > 20:
            self.journey.clear()  # Pauses/teleports are not walked connections.
            self.clear_route_history()
            previous = None
        else:
            self.journey_time += elapsed
        if not blocked and previous and self.journey_time - previous[0] < .5:
            return False
        self.journey_distance += step if previous else 0.
        self.journey.append((self.journey_time, position, self.journey_distance))
        while self.journey and self.journey_time - self.journey[0][0] > 180:
            self.journey.popleft()
        loop = self.repeated_route(position)
        recent = [row for row in self.journey if self.journey_time - row[0] <= 60]
        confined = (self.journey_time - recent[0][0] >= 60
                    and all(math.dist(position[:2], point[:2]) < 12
                            for _, point, _ in recent))
        if not blocked and not loop and not confined:
            return False
        self.abandoned_courses.append((position, self.forward_heading, self.journey_time))
        if blocked:
            self.abandoned_courses.append((position, facing, self.journey_time))
            self.wall_failures = []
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
            failed = sum(100 * max(0., 1 - abs(angle_delta(bearing, heading)) / (math.pi / 3))
                         for origin, heading, _ in self.abandoned_courses
                         if math.dist(origin[:2], position[:2]) < 30 and abs(origin[2] - position[2]) <= 3)
            turn = abs(angle_delta(bearing, facing))
            return (failed >= 50, turn > math.pi / 2 + .01, turn, retracing + failed)

        candidates = [facing + step * math.pi / 6 for step in range(-5, 7)]
        ranked = [(score(bearing), bearing) for bearing in candidates]
        self.course = self.forward_heading = min(ranked)[1]
        self.route_changes += 1
        self.turns += 1
        self.route_change_reason = ('repeated wall failures' if blocked else
                                    'repeated route' if loop else 'confined for 60 seconds')
        if self.history and self.history_session:
            self.history.event('route_abandoned', {
                'reason': self.route_change_reason, 'position': position,
                'old_heading': self.abandoned_courses[-1][1], 'new_heading': self.forward_heading,
                'facing': facing, 'candidates': ranked, 'matched_route': self.repeat_match,
                'repeated_distance': self.repeated_distance,
                'match_span': self.journey_distance - self.repeat_started_distance if loop else 0,
                'history_points': len(self.route_history), 'active_time': self.journey_time,
                'walked': self.journey_distance})
        self.last_route_change_time = self.journey_time
        self.last_route_change_distance = self.journey_distance
        self.repeat_match = None
        self.repeated_distance = 0.
        self.journey.clear()
        self.journey.append((self.journey_time, position, self.journey_distance))
        self.blocked_forward_position = self.restore_probe = self.water_probe = None
        self.restore_samples = {}
        self.attempts = 0
        self.distance_since_recovery = 0.
        self.progress_origin, self.progress_at = position, now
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

    def water_ahead(self, position, facing, now):
        water = self.terrain.water
        if water is None or self.terrain.can_swim or not self.terrain.enabled:
            return False
        if self.water_probe is not None and (math.dist(position, self.water_probe[0]) > 1
                or abs(angle_delta(facing, self.water_probe[1])) > .2):
            self.water_probe = None
            self.water_check_at = now
        if self.water_probe is None:
            if now < self.water_check_at:
                return None
            self.water_probe = (position, facing)
        origin, bearing = self.water_probe
        x, y = origin[0] - math.sin(bearing) * 4, origin[1] + math.cos(bearing) * 4
        level = water.level(x, y)
        hit = (self.terrain.sensor.ray((x, y, origin[2] + 1),
               (x, y, min(origin[2] - 2, level - 1)), 2, now) if level is not None else True)
        if hit is None:
            return None  # Unknown samples only hold walking after a confirmed hazard.
        self.water_probe = None
        self.water_check_at = now + .35
        return level is not None and (hit is False or hit[2] or hit[0][2] <= level + .15)

    def recovery_course(self, facing, travel_heading=None):
        direction = (-1 if travel_heading is None else
                     math.copysign(1, angle_delta(travel_heading, facing)))
        return facing + direction * math.pi / 6

    def avoid_water(self, position, facing, now):
        """Escape repeated shoreline turns instead of restoring the wet course."""
        self.water_encounters = deque(
            ((p, h, t) for p, h, t in self.water_encounters if 0 <= now - t < 90
             and math.dist(p[:2], position[:2]) < 25 and abs(p[2] - position[2]) < 3), maxlen=12)
        self.water_encounters.append((position, facing, now))
        self.course = self.recovery_course(facing)
        if len(self.water_encounters) >= 3:
            # Prefer the approach we actually walked, before the first hazard.
            first = self.water_encounters[0][0]
            approach = next((p for _, p, _ in reversed(self.journey)
                             if 6 <= math.dist(p[:2], position[:2]) <= 20
                             and math.dist(p[:2], first[:2]) >= 6
                             and abs(p[2] - position[2]) <= 2.5), None)
            self.course = (heading_to(position, approach) if approach else
                           self.water_encounters[0][1] + math.pi)
            self.route_changes += 1
            self.route_change_reason = 'repeated water avoidance'
            if self.history and self.history_session:
                self.history.event('water_loop_escape', {'position': position,
                    'course': self.course, 'encounters': len(self.water_encounters), 'approach': approach})
            self.water_encounters.clear()
        self.blocked_forward_position = position
        self.restore_probe, self.restore_samples = None, {}
        self.water_turn = True
        self.water_probe = None
        self.water_check_at = now
        self.turns += 1
        self.last_water_turn = now
        self.pause(now, water=True)

    def can_resume_forward(self, position, now):
        if self.blocked_forward_position is not None:
            dx = self.blocked_forward_position[0] - position[0]
            dy = self.blocked_forward_position[1] - position[1]
            ahead = -dx * math.sin(self.forward_heading) + dy * math.cos(self.forward_heading)
            beside = abs(dx * math.cos(self.forward_heading) + dy * math.sin(self.forward_heading))
            if ahead >= 0 and beside < 8:
                return False  # Do not undo a detour by walking back into the wall just hit.
        if not self.terrain.enabled:
            return False
        if self.restore_probe is None:
            self.restore_probe = position
            self.restore_samples = {}
        origin = self.restore_probe
        ground = self.terrain.ground(origin[0], origin[1], origin[2], now, samples=self.restore_samples)
        clear = ground
        if ground is not None and ground is not False:
            end = self.terrain.ground(origin[0] - math.sin(self.forward_heading) * 8,
                origin[1] + math.cos(self.forward_heading) * 8, ground[2], now,
                samples=self.restore_samples)
            clear = end if end is None or end is False else self.terrain.corridor(
                ground, end, now, dynamic=True, samples=self.restore_samples)
        if clear is not None:
            self.restore_probe = None
            self.restore_samples = {}
        return clear is True

    def tick(self, state, now, turn=None, *, can_jump=False):
        self.sync_history(state)
        position = tuple(state['position'][axis] for axis in ('x', 'y', 'z'))
        facing = state.get('camera_heading')
        facing = state['heading'] if facing is None else facing
        self.observed_facing = facing
        self.motion_flags = (int(bool(state.get('in_water'))) | int(bool(state.get('standing', True))) << 1
                             | int(bool(state.get('in_air'))) << 2)
        if self.course is None:
            self.course = self.departure_course(position, facing)
            if self.forward_heading is None:
                self.forward_heading = self.course
        if turn is not None:
            self.course = facing + {'left': math.pi / 2, 'right': -math.pi / 2, 'forward': 0}[turn]
            self.forward_heading = self.course
            self.attempts = 0
            self.restore_probe = None
            self.journey.clear()
            self.clear_route_history('manual direction request')
            self.journey_observed_at = None
        self.request_jump = False
        self.terrain.sensor.pump(now)
        airborne = state.get('in_air') or not state.get('standing', True)
        if airborne:
            self.pause(now)
            return self.course, True, 'continuing through jump or fall'
        replanned = self.replan_if_looping(position, facing, now)
        measuring = (not self.water_turn and not state.get('in_water') and turn is None
                     and not replanned and abs(angle_delta(self.course, facing)) <= .25)
        if not measuring:
            self.walking_speed.pause()
        slow = self.walking_speed.observe(position, now, facing) if measuring else False
        sliding = slow and self.walking_speed.sliding
        moved = 0 if self.progress_origin is None else math.dist(position[:2], self.progress_origin[:2])
        if self.progress_origin is None or moved >= .65:
            self.distance_since_recovery += moved
            self.progress_origin, self.progress_at = position, now
            if self.distance_since_recovery >= 8:
                self.attempts = 0
        if slow or (moved < .65 and now - self.progress_at >= 3):
            self.wall_failures = [(p, h, t) for p, h, t in self.wall_failures
                                  if self.journey_time - t < 120][-31:]
            self.wall_failures.append((position, self.forward_heading, self.journey_time))
            failures = sum(math.dist(p[:2], position[:2]) < 30 and abs(p[2] - position[2]) <= 3
                           and abs(angle_delta(h, self.forward_heading)) < .35 for p, h, _ in self.wall_failures)
            if failures >= 3:
                self.replan_if_looping(position, facing, now, blocked=True)
                self.walking_speed.pause()
                self.status = 'exploring: abandoned route after repeated wall failures'
                return self.course, True, self.status
            self.stalls += int(not slow)
            self.slow_turns += int(slow)
            self.sliding_turns += int(sliding)
            self.attempts += int(not slow)
            self.progress_origin, self.progress_at = position, now
            self.distance_since_recovery = 0.
            self.restore_probe = None
            if abs(angle_delta(self.course, self.forward_heading)) < .35:
                self.blocked_forward_position = position
            if not slow and can_jump and self.attempts % 2:
                if self.history and self.history_session:
                    self.history.event('stall_recovery', {'position': position, 'action': 'jump',
                        'attempt': self.attempts, 'course': self.course, 'forward_heading': self.forward_heading})
                self.request_jump = True
                self.walking_speed.pause()
                self.status = 'wall recovery: trying a jump'
                return self.course, True, self.status
            self.course = self.recovery_course(facing,
                self.walking_speed.travel_heading if sliding else None)
            if self.history and self.history_session:
                self.history.event('wall_sliding' if sliding else 'slow_movement' if slow else 'stall_recovery', {
                    'position': position, 'action': 'turn', 'attempt': self.attempts,
                    'course': self.course, 'forward_heading': self.forward_heading,
                    'travel_heading': self.walking_speed.travel_heading,
                    'speed': self.walking_speed.speed, 'normal_speed': self.walking_speed.expected,
                    'threshold': self.walking_speed.threshold})
            self.walking_speed.pause()
            self.turns += 1
        deviation = angle_delta(self.course, self.forward_heading)
        if abs(deviation) > math.pi / 2 + .05 and self.distance_since_recovery >= 6:
            self.course = self.forward_heading + math.copysign(math.pi / 2, deviation)
            self.distance_since_recovery = 0.
            self.turns += 1
        water_aligned = abs(angle_delta(self.course, facing)) <= .2
        water = (self.water_ahead(position, facing, now)
                 if not self.water_turn or water_aligned else None)
        if water:
            self.water_turn = True  # A cooldown must never permit walking into known water.
        if water and now - self.last_water_turn >= 2:
            self.avoid_water(position, facing, now)
            if self.history and self.history_session:
                self.history.event('water_avoidance', {'position': position, 'course': self.course})
        detouring = abs(angle_delta(self.course, self.forward_heading)) > .05
        if (not self.water_turn and detouring and abs(angle_delta(self.course, self.forward_heading)) <= math.pi / 2 + .05
                and self.distance_since_recovery >= 3 and self.can_resume_forward(position, now)):
            self.course = self.forward_heading
            self.turns += 1
        if self.water_turn and water_aligned and water is False:
            self.water_turn = False
            self.forward_heading = self.course  # Retire the course that led into water.
        moving = not self.water_turn
        if not moving:
            self.pause(now, water=True)
        self.status = 'turning away from water' if not moving else 'walking: holding clear course'
        if replanned:
            self.status = 'exploring: abandoned looping heading; following a new course'
        elif slow and moving:
            self.status = 'wall recovery: sliding; adjusting course' if sliding else 'wall recovery: slow movement; adjusting course'
        self.terrain.sensor.pump(now)
        return self.course, moving, self.status

    def report(self):
        return {'policy': 'movement_first', 'status': self.status, 'course': self.course,
                'forward_heading': self.forward_heading,
                'blocked_forward_position': self.blocked_forward_position,
                'detouring': self.course is not None and self.forward_heading is not None
                              and abs(angle_delta(self.course, self.forward_heading)) > .05,
                'turns': self.turns, 'physical_stalls': self.stalls,
                'route_changes': self.route_changes, 'route_change_reason': self.route_change_reason,
                'repeated_route_distance': self.repeated_distance,
                'route_history_points': len(self.route_history),
                'water_turn': self.water_turn,
                'walking_speed': self.walking_speed.speed, 'normal_speed': self.walking_speed.expected,
                'slow_turns': self.slow_turns,
                'sliding_turns': self.sliding_turns,
                'jump_recovery': self.request_jump, 'corridor': [], 'checking_direction': None}

