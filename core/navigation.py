"""Pedestrian path loading, movement tracking, and steering."""

import logging
import math
import struct
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path


logger = logging.getLogger(__name__)
RECENT_TRAIL_POINTS = 100000


def angle_delta(target, current):
    return (target - current + math.pi) % (2 * math.pi) - math.pi


def heading_to(origin, target):
    return math.atan2(-(target[0] - origin[0]), target[1] - origin[1])


def distance(a, b):
    return math.hypot(a[0] - b[0], a[1] - b[1])


def forward_displacement(start, end, heading):
    dx, dy = end[0] - start[0], end[1] - start[1]
    return -dx * math.sin(heading) + dy * math.cos(heading)


def closest_point_on_segment(position, start, end):
    """Project onto the horizontal segment and interpolate its height."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    length_squared = dx * dx + dy * dy
    if length_squared == 0:
        return end
    progress = (
        (position[0] - start[0]) * dx + (position[1] - start[1]) * dy
    ) / length_squared
    progress = max(0.0, min(1.0, progress))
    return tuple(a + progress * (b - a) for a, b in zip(start, end))


class RecentTrail(deque):
    """Bounded long-term trail with nearby-segment lookups and pending SQL rows."""

    def __init__(self, points=(), *, limit=RECENT_TRAIL_POINTS, connections=None):
        super().__init__(maxlen=limit)
        self.cells = defaultdict(dict)
        self.serial = 0
        self.pending = deque(maxlen=limit)
        self.pending_connections = deque(maxlen=limit)
        self.cleared = False
        self.boundary = True
        if connections is None:
            self.extend(points)
        else:
            for point, connected in zip(points, connections):
                if not connected:
                    self.break_connection()
                self.append(point)
        self.pending.clear()
        self.pending_connections.clear()

    @staticmethod
    def cell(point):
        return math.floor(point[0] / 50), math.floor(point[1] / 50), math.floor(point[2] / 6)

    def append(self, point):
        point = tuple(point)
        previous = self[-1] if self and not self.boundary else point
        self.boundary = False
        if len(self) == self.maxlen:
            key = self.cell(self[0])
            self.cells[key].pop(self.serial - len(self))
            if not self.cells[key]:
                del self.cells[key]
            if len(self) > 1:
                first = self[1]
                self.cells[self.cell(first)][self.serial - len(self) + 1] = (first, first)
            else:
                previous = point
        # A loading/teleport gap is not evidence of a walked connection.
        if distance(previous, point) > 20 or abs(previous[2] - point[2]) > 15:
            previous = point
        super().append(point)
        self.cells[self.cell(point)][self.serial] = (previous, point)
        self.serial += 1
        self.pending.append(point)
        self.pending_connections.append(previous != point)

    def break_connection(self):
        self.boundary = True

    def extend(self, points):
        for point in points:
            self.append(point)

    def clear(self):
        super().clear()
        self.cells.clear()
        self.pending.clear()
        self.pending_connections.clear()
        self.serial = 0
        self.boundary = True
        self.cleared = True

    def near(self, target):
        """Only inspect buckets within one maximum observed step of the target."""
        x, y, z = self.cell(target)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for dz in range(-3, 4):
                    for start, end in self.cells.get((x + dx, y + dy, z + dz), {}).values():
                        point = closest_point_on_segment(target, start, end)
                        if distance(target, point) < 6 and abs(target[2] - point[2]) <= 3:
                            return True
        return False


class SmoothTurn:
    """Acceleration-limited mouse velocity, with fractional movement retained."""

    def __init__(self, speed=160.0, acceleration=320.0):
        self.limit, self.acceleration = speed, acceleration
        self.reset()

    def reset(self):
        self.velocity = self.fraction = 0.0
        self.last_at = None

    def nudge(self, remaining, now):
        """Return a smoothed mouse delta and the unconsumed requested amount."""
        amount = self.step(remaining * 2.0, now)
        if amount * remaining > 0:
            amount = int(math.copysign(min(abs(amount), abs(remaining)), amount))
            remaining -= amount
        elif not remaining:
            amount = 0
            self.reset()
        return amount, remaining

    def step(self, desired, now):
        dt = (
            1 / 120
            if self.last_at is None
            else max(0.0, min(1 / 30, now - self.last_at))
        )
        self.last_at = now
        desired = max(-self.limit, min(self.limit, desired))
        change = max(
            -self.acceleration * dt,
            min(self.acceleration * dt, desired - self.velocity),
        )
        old = self.velocity
        self.velocity += change
        self.fraction += (old + self.velocity) * 0.5 * dt
        amount = math.trunc(self.fraction + math.copysign(1e-9, self.fraction))
        self.fraction -= amount
        if abs(self.fraction) < 1e-8:
            self.fraction = 0.0
        return amount


@dataclass(frozen=True)
class Node:
    key: tuple
    position: tuple
    links: tuple  # ((area, node), road_crossing)


class WalkingSpeed:
    """Measure sustained ground speed without counting pauses or large jumps."""

    MIN_NORMAL_SPEED = .65
    STALL_SECONDS = 1.05
    # Preserve the minimum progress rate when the stall window changes.
    STALL_PROGRESS = .26 * STALL_SECONDS

    def __init__(self, *, forward_only=False, detect_sliding=False):
        self.forward_only = forward_only
        self.detect_sliding = detect_sliding
        self.forward_origin = None
        self.forward_progress = 0.
        self.samples = deque()
        self.normal = deque(maxlen=20)
        self.speed = None
        self.expected = 1.0
        self.last_correction = float('-inf')
        self.heading = self.travel_heading = None
        self.sliding = False
        self.origin = None
        self.stalled_for = 0.
        self.motion_at = None

    @property
    def threshold(self):
        return self.expected * .55

    def pause(self):
        self.origin = self.forward_origin = None
        self.forward_progress = 0.
        self.stalled_for = 0.
        self.motion_at = None
        self.samples.clear()
        self.speed = None
        self.heading = self.travel_heading = None
        self.sliding = False

    def observe(self, position, now, heading=None, *, wall_following=False):
        if self.heading is not None and heading is not None and abs(angle_delta(heading, self.heading)) > .25:
            self.pause()
        if self.samples:
            elapsed = now - self.samples[-1][0]
            step = math.dist(position, self.samples[-1][1])
            if elapsed < 0 or elapsed > 1 or step > max(2, elapsed * 4):
                self.pause()
            elif elapsed < .1:
                return False
        if not self.samples:
            self.heading = heading
        self.samples.append((now, position))
        while len(self.samples) > 2 and now - self.samples[1][0] >= 3:
            self.samples.popleft()
        duration = now - self.samples[0][0]
        if duration < 3:
            return False
        samples = list(self.samples)
        traveled = sum(math.dist(a[1], b[1]) for a, b in zip(samples, samples[1:]))
        self.speed = traveled / duration
        recent = [sample for sample in samples if now - sample[0] <= 1]
        recent_duration = now - recent[0][0]
        recent_speed = (sum(math.dist(a[1], b[1]) for a, b in zip(recent, recent[1:]))
                        / recent_duration if recent_duration > 0 else 0.)
        self.sliding = False
        if heading is not None:
            start, end = samples[0][1], samples[-1][1]
            sliding_threshold = .06 if wall_following else math.pi / 12
            self.travel_heading = heading_to(start, end)
            # Collision sliding can retain normal speed. Require sustained
            # disagreement between intended heading and horizontal travel in
            # both the full window and the most recent second.
            self.sliding = (distance(start, end) / duration >= .2
                and recent_duration > 0
                and distance(recent[0][1], end) / recent_duration >= .2
                and abs(angle_delta(self.travel_heading, heading)) >= sliding_threshold
                and abs(angle_delta(heading_to(recent[0][1], end), heading)) >= sliding_threshold)
            if self.sliding:
                # The full window can mix the approach with wall contact.
                # The recent direction estimates the actual wall tangent.
                self.travel_heading = heading_to(recent[0][1], end)
        # Learn a slower gait when both windows show steady forward progress.
        # Turning on every such window prevents the old baseline from adapting.
        normal_sample = not self.sliding and self.MIN_NORMAL_SPEED <= self.speed <= 3
        steady_pace = (normal_sample and not wall_following
                       and recent_speed >= max(self.MIN_NORMAL_SPEED, self.speed * .75))
        if normal_sample and (steady_pace or self.speed >= self.expected * .75):
            self.normal.append(self.speed)
            self.expected = sorted(self.normal)[len(self.normal) // 2]
        # A complete stall retains jump/turn recovery. Sliding aligns the pilot
        # with measured travel, with a full window before another correction.
        if ((self.sliding or (not self.forward_only and not steady_pace and .2 <= self.speed < self.threshold
                             and .2 <= recent_speed < self.threshold))
                and now - self.last_correction >= 4):
            self.last_correction = now
            self.samples.clear()
            return True
        return False

    def motion(self, position, now, heading, *, commanded, wall_following=False):
        """Classify only time spent walking in the commanded direction."""
        if not commanded:
            self.pause()
            return None
        dt = 0. if self.motion_at is None else now - self.motion_at
        heading_changed = (self.forward_only and self.heading is not None
                           and abs(angle_delta(heading, self.heading)) > .25)
        if dt < 0 or dt > 1 or heading_changed:
            self.pause()
            dt = 0.
        self.motion_at = now
        if self.forward_only:
            if self.forward_origin is None:
                self.forward_origin, self.heading = position, heading
            progress = forward_displacement(self.origin, position, self.heading) if self.origin is not None else 0.
            self.forward_progress = forward_displacement(self.forward_origin, position, self.heading)
        else:
            progress = distance(position, self.origin) if self.origin is not None else 0.
        if self.origin is None or progress >= self.STALL_PROGRESS:
            self.origin, self.stalled_for = position, 0.
        else:
            self.stalled_for += dt
        if ((not self.forward_only or self.detect_sliding)
                and self.observe(position, now, heading, wall_following=wall_following)):
            return 'sliding' if self.sliding else 'slow'
        if self.stalled_for >= self.STALL_SECONDS:
            self.origin, self.stalled_for = position, 0.
            return 'blocked'
        return None


@dataclass
class RecoveryEpisode:
    """One obstacle attempt, kept across detours, jumps and pauses."""
    origin: tuple
    heading: float
    started: float
    attempts: int = 0
    side: int = None
    healthy_since: float = None

    def succeeded(self, position, active_time, healthy):
        useful = forward_displacement(self.origin, position, self.heading) >= 3
        if not healthy or not useful or distance(position, self.origin) < 8:
            self.healthy_since = None
        elif self.healthy_since is None:
            self.healthy_since = active_time
        return self.healthy_since is not None and active_time - self.healthy_since >= 3


def read_area(data, area):
    if len(data) < 20:
        raise ValueError(f"Truncated path header in area {area}")
    count, vehicles, pedestrians, car_links, addresses = struct.unpack_from("<5I", data)
    if (
        count != vehicles + pedestrians
        or count > 10000
        or addresses > 100000
        or car_links > 100000
    ):
        raise ValueError(f"Invalid path counts in area {area}")
    links_at = 20 + count * 28 + car_links * 14
    allocated = addresses + 192 if addresses else 0
    crossings_at = links_at + allocated * 4 + addresses * 2 + allocated
    if len(data) < crossings_at + allocated:
        raise ValueError(f"Truncated path tables in area {area}")
    nodes = []
    for i in range(vehicles, count):
        at = 20 + i * 28
        x, y, z = struct.unpack_from("<3h", data, at + 8)
        base, node_area, node_id = struct.unpack_from("<3H", data, at + 16)
        flags = data[at + 24]
        number = flags & 15
        if node_area != area or node_id != i or base + number > addresses:
            raise ValueError(f"Invalid pedestrian node in area {area}")
        if flags & 0xA0:  # Switched off or water, never vehicle nodes.
            continue
        links = tuple(
            (
                struct.unpack_from("<HH", data, links_at + j * 4),
                bool(data[crossings_at + j] & 1),
            )
            for j in range(base, base + number)
        )
        nodes.append(Node((area, i), (x / 8, y / 8, z / 8), links))
    return nodes


class PedestrianGraph:
    def __init__(self, nodes, *, max_link_distance=75, max_link_height=8):
        if any(not math.isfinite(v) or v <= 0 for v in (max_link_distance, max_link_height)):
            raise ValueError("Path link limits must be positive finite numbers")
        original = {node.key: node for node in nodes}
        self.nodes = {}
        self.cells = defaultdict(list)
        for key, node in original.items():
            links = tuple(
                (target, crossing)
                for target, crossing in node.links
                if target in original
                and target != key
                and distance(node.position, original[target].position) <= max_link_distance
                and abs(node.position[2] - original[target].position[2]) <= max_link_height
            )
            if links:
                self.nodes[key] = Node(key, node.position, links)
        for node in self.nodes.values():
            self.cells[self.cell(node.position)].append(node.key)

    @staticmethod
    def cell(position):
        return math.floor(position[0] / 50), math.floor(position[1] / 50)

    @classmethod
    def load(cls, game_directory):
        folder = Path(game_directory) / "data" / "paths"
        nodes = []
        for area in range(64):
            nodes.extend(read_area((folder / f"NODES{area}.DAT").read_bytes(), area))
        graph = cls(nodes)
        if not graph.nodes:
            raise ValueError("No connected pedestrian paths found")
        return graph

    def nearest(self, position, excluded=(), radius=25):
        cx, cy = self.cell(position)
        candidates = (
            self.nodes[key]
            for x in range(cx - 1, cx + 2)
            for y in range(cy - 1, cy + 2)
            for key in self.cells.get((x, y), ())
            if key not in excluded
        )
        return min(
            (
                node
                for node in candidates
                if abs(node.position[2] - position[2]) <= 3
                and distance(node.position, position) <= radius
            ),
            key=lambda node: distance(node.position, position),
            default=None,
        )

class WaterMap:
    """Water surface levels from compiled cells or source boundaries."""

    GRID_SIZE = 128
    GRID_OFFSET = 4 + 48 * (4 + 16) + 64**2  # Count, heights, rectangles, coarse grid.
    DRY_CELL = 0x80

    def __init__(self, sensor):
        self.sensor = sensor
        self.areas = []
        self.grid = self.grid_levels = None
        game = sensor.mem.profile.id
        # Vice City's engine shifts the water grid 400m west of III's grid.
        self.grid_x_offset = 2448 if game == 'vice_city' else 2048
        try:
            data_dir = Path(sensor.mem.exe).parent / 'data'
            if game in ('gta_iii', 'vice_city'):
                self._load_grid(data_dir / 'waterpro.dat')
            for line in (data_dir / 'water.dat').read_text(encoding='ascii').splitlines():
                fields = line.split(';')[0].strip().replace(',', ' ').split()
                if not fields or fields[0] in ('*', 'processed'):
                    continue
                values = tuple(map(float, fields))
                if len(values) == 5:  # III/VC: level, rectangle bounds.
                    z, x1, y1, x2, y2 = values
                    points = ((x1, y1), (x2, y1), (x2, y2), (x1, y2))
                elif len(values) in (22, 29):  # SA: three/four seven-value vertices.
                    vertices = [values[i:i + 3] for i in range(0, len(values) - 1, 7)]
                    z = max(p[2] for p in vertices)
                    cx = sum(p[0] for p in vertices) / len(vertices)
                    cy = sum(p[1] for p in vertices) / len(vertices)
                    points = tuple((p[0], p[1]) for p in sorted(vertices,
                        key=lambda p: math.atan2(p[1] - cy, p[0] - cx)))
                else:
                    continue
                if not all(math.isfinite(v) for p in points for v in p) or not math.isfinite(z):
                    raise ValueError('Invalid water boundary')
                self.areas.append((z, points))
        except (OSError, ValueError, TypeError) as error:
            self.areas = []
            logger.warning('Water boundaries unavailable: %s', error)

    def _load_grid(self, path):
        try:
            data = path.read_bytes()
            if len(data) != self.GRID_OFFSET + self.GRID_SIZE**2:
                raise ValueError('Invalid water grid size')
            count, = struct.unpack_from('<I', data)
            if not 0 < count <= 48:
                raise ValueError('Invalid water grid level count')
            levels = struct.unpack_from(f'<{count}f', data, 4)
            grid = data[self.GRID_OFFSET:]
            if not all(map(math.isfinite, levels)) or any(index >= count and index != self.DRY_CELL for index in grid):
                raise ValueError('Invalid water grid levels')
            self.grid, self.grid_levels = grid, levels
        except (OSError, ValueError) as error:
            logger.warning('Compiled water grid unavailable, using water boundaries: %s', error)

    def level(self, x, y):
        if self.grid is not None:
            # The compiled grid excludes inland cells, including dry tunnels
            # inside the broader rectangles in water.dat.
            cell_x = math.floor((x + self.grid_x_offset) / 32)
            cell_y = math.floor((y + 2048) / 32)
            if 0 <= cell_x < self.GRID_SIZE and 0 <= cell_y < self.GRID_SIZE:
                index = self.grid[cell_x * self.GRID_SIZE + cell_y]
                return None if index == self.DRY_CELL else self.grid_levels[index]
        levels = []
        for z, polygon in self.areas:
            inside = False
            for a, b in zip(polygon, polygon[1:] + polygon[:1]):
                if (a[1] > y) != (b[1] > y) and x < (
                        (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1]) + a[0]):
                    inside = not inside
            if inside:
                levels.append(z)
        return max(levels) if levels else None
