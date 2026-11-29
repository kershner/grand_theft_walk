"""Pedestrian path loading, waypoint selection, and steering."""

import heapq
import logging
import math
import random
import struct
from collections import Counter, defaultdict, deque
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

    def __init__(self):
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
        self.target = None
        self.best_remaining = math.inf
        self.target_idle = 0.

    @property
    def threshold(self):
        return self.expected * .55

    def pause(self):
        self.origin = None
        self.stalled_for = 0.
        self.motion_at = None
        self.samples.clear()
        self.speed = None
        self.heading = self.travel_heading = None
        self.sliding = False

    def observe(self, position, now, heading=None, *, sliding_threshold=math.pi / 12):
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
        if not self.sliding and max(.65, self.expected * .75) <= self.speed <= 3:
            self.normal.append(self.speed)
            self.expected = sorted(self.normal)[len(self.normal) // 2]
        # A complete stall retains jump/turn recovery. Sliding aligns the pilot
        # with measured travel, with a full window before another correction.
        if ((self.sliding or (.2 <= self.speed < self.threshold and .2 <= recent_speed < self.threshold))
                and now - self.last_correction >= 4):
            self.last_correction = now
            self.samples.clear()
            return True
        return False

    def motion(self, position, now, heading, *, commanded, target=None, wall_following=False):
        """Classify only time spent walking in the commanded direction.

        Target progress survives pauses and recovery actions; physical-stall
        samples do not. A changed waypoint is a new target, not a new episode.
        """
        if not commanded:
            self.pause()
            return None
        dt = 0. if self.motion_at is None else now - self.motion_at
        if dt < 0 or dt > 1:
            self.pause()
            dt = 0.
        self.motion_at = now
        if self.origin is None or distance(position, self.origin) >= .65:
            self.origin, self.stalled_for = position, 0.
        else:
            self.stalled_for += dt
        if target is not None:
            remaining = math.dist(position, target)
            if target != self.target or remaining < self.best_remaining - .5:
                self.target, self.best_remaining, self.target_idle = target, remaining, 0.
            else:
                self.target_idle += dt
        correction = self.observe(position, now, heading,
            sliding_threshold=.06 if wall_following else math.pi / 12)
        if correction:
            return 'sliding' if self.sliding else 'slow'
        if self.stalled_for >= 3 or (target is not None and self.target_idle >= 10):
            self.origin, self.stalled_for, self.target_idle = position, 0., 0.
            return 'blocked'
        return None


@dataclass
class RecoveryEpisode:
    """One obstacle attempt, kept across detours, jumps and pauses."""
    origin: tuple
    heading: float
    started: float
    goal: tuple = None
    attempts: int = 0
    side: int = -1
    healthy_since: float = None

    def succeeded(self, position, active_time, healthy):
        dx, dy = position[0] - self.origin[0], position[1] - self.origin[1]
        useful = (-dx * math.sin(self.heading) + dy * math.cos(self.heading) >= 3
                  if self.goal is None else
                  math.dist(self.origin, self.goal) - math.dist(position, self.goal) >= 3)
        if not healthy or not useful or math.hypot(dx, dy) < 8:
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

    def distances_to(self, destination, blocked=(), avoided=()):
        """Reverse Dijkstra: exact routes on directed pedestrian links."""
        reverse = defaultdict(list)
        for key, node in self.nodes.items():
            for target, _ in node.links:
                if (
                    target in self.nodes
                    and (key, target) not in blocked
                    and target not in avoided
                ):
                    reverse[target].append(
                        (key, distance(node.position, self.nodes[target].position))
                    )
        costs = {destination: 0.0}
        queue = [(0.0, destination)]
        while queue:
            cost, key = heapq.heappop(queue)
            if cost != costs[key]:
                continue
            for previous, length in reverse[key]:
                candidate = cost + length
                if candidate < costs.get(previous, math.inf):
                    costs[previous] = candidate
                    heapq.heappush(queue, (candidate, previous))
        return costs


class PedestrianNavigator:
    def __init__(self, graph, rng=None):
        self.graph = graph
        self.rng = rng if rng is not None else random.Random()
        self.visits = Counter()
        self.edge_visits = Counter()
        self.blocked = {}
        self.avoided = {}
        self.destination = None
        self.destination_costs = {}
        self.route_costs = {}
        self.route_signature = None
        self.reset()

    def set_destination(self, key):
        self.destination = key

    def update_route(self):
        signature = (self.destination, frozenset(self.blocked), frozenset(self.avoided))
        if signature != self.route_signature:
            if self.route_signature is None or self.destination != self.route_signature[0]:
                self.destination_costs = (
                    self.graph.distances_to(self.destination)
                    if self.destination in self.graph.nodes
                    else {}
                )
            self.route_costs = (
                self.graph.distances_to(self.destination, self.blocked, self.avoided)
                if self.destination in self.graph.nodes and (self.blocked or self.avoided)
                else self.destination_costs
            )
            self.route_signature = signature

    def reset(self):
        self.target = self.previous = None
        self.turn = None
        self.crossing = False
        self.message = "joining pedestrian path"

    def avoid_target(self, now):
        if self.target is not None:
            if self.previous is not None:
                self.blocked[(self.previous, self.target)] = now + 30
                self.blocked[(self.target, self.previous)] = now + 30
            self.avoided[self.target] = now + 15
        self.target = self.previous = None

    def link_options(self, node):
        return [
            (self.graph.nodes[key], crossing)
            for key, crossing in node.links
            if key in self.graph.nodes
            and (node.key, key) not in self.blocked
            and key not in self.avoided
        ]

    def waypoint(self, position, heading, interior, now):
        if interior:
            self.reset()
            self.message = "no pedestrian route indoors; switch to free roam"
            return None
        self.avoided = {k: t for k, t in self.avoided.items() if t > now}
        self.blocked = {k: t for k, t in self.blocked.items() if t > now}
        self.update_route()
        if self.target is not None:
            node = self.graph.nodes[self.target]
            reference = node.position
            if self.previous is not None:
                start = self.graph.nodes[self.previous].position
                reference = closest_point_on_segment(position, start, node.position)
            offset = distance(position, reference)
            height_error = abs(position[2] - reference[2])
            if offset > 45 or height_error > 4:
                logger.debug(
                    "Rejoining path: edge %s -> %s, offset %.1f, height error %.1f",
                    self.previous,
                    self.target,
                    offset,
                    height_error,
                )
                self.target = self.previous = None
        if self.target is None:
            node = self.graph.nearest(position, self.avoided)
            if node is None:
                self.message = "no nearby pedestrian path; switch to free roam"
                return None
            self.target = node.key
            self.message = "joining pedestrian path"
        node = self.graph.nodes[self.target]
        # Respawns and free roaming can leave a saved mission on a disconnected
        # sidewalk network. Keep exploring there instead of waiting forever.
        mission_unreachable = self.destination is not None and node.key not in self.destination_costs
        remaining = distance(position, node.position)
        passed = False
        if self.previous is not None:
            start = self.graph.nodes[self.previous].position
            dx, dy = node.position[0] - start[0], node.position[1] - start[1]
            length = math.hypot(dx, dy)
            if length > 0.1:
                beyond = (
                    (position[0] - node.position[0]) * dx
                    + (position[1] - node.position[1]) * dy
                ) >= 0
                lateral = (
                    abs((position[0] - start[0]) * dy - (position[1] - start[1]) * dx)
                    / length
                )
                passed = beyond and lateral <= 3 and remaining <= 6
        if remaining <= 2 or (self.previous is None and remaining <= 4) or passed:
            if node.key == self.destination:
                self.message = "at mission destination"
                return node.position
            options = self.link_options(node)
            forward = [option for option in options if option[0].key != self.previous]
            if forward and (self.destination is None or mission_unreachable or self.turn):
                options = forward
            if not options:
                self.message = "pedestrian path blocked; waiting to retry"
                return None

            def delta(option):
                return angle_delta(
                    heading_to(node.position, option[0].position), heading
                )

            if len(options) > 1 and self.turn:
                if self.turn == "left":
                    chosen = max(options, key=delta)
                elif self.turn == "right":
                    chosen = min(options, key=delta)
                else:
                    chosen = min(options, key=lambda option: abs(delta(option)))
                self.turn = None
            elif self.destination is not None and not mission_unreachable:
                reachable = [
                    option for option in options if option[0].key in self.route_costs
                ]
                if not reachable:
                    self.message = "no pedestrian route to mission; waiting to retry"
                    return None
                chosen = min(
                    reachable,
                    key=lambda option: (
                        distance(node.position, option[0].position)
                        + self.route_costs[option[0].key]
                    ),
                )
            elif self.destination is not None:
                # Preserve mission mode's fallback on disconnected networks.
                chosen = min(
                    options,
                    key=lambda option: (
                        abs(delta(option)) + min(self.visits[option[0].key], 8) * 0.8
                    ),
                )
            else:
                # Always favor less-visited paths, even after hours of walking.
                # Randomize equally explored branches, with a gentle preference
                # for continuing ahead and for links we have used less often.
                fewest_visits = min(self.visits[option[0].key] for option in options)
                fresh = [
                    option for option in options
                    if self.visits[option[0].key] == fewest_visits
                ]
                chosen = self.rng.choices(
                    fresh,
                    weights=[
                        1 / ((1 + abs(delta(option)))
                             * (1 + self.edge_visits[(node.key, option[0].key)]))
                        for option in fresh
                    ],
                    k=1,
                )[0]
            self.visits[node.key] += 1
            self.edge_visits[(node.key, chosen[0].key)] += 1
            self.previous, self.target = node.key, chosen[0].key
            self.crossing = chosen[1]
            node = chosen[0]
            self.message = (
                "following pedestrian crossing"
                if self.crossing
                else "following pedestrian path"
            )
            if mission_unreachable:
                self.message += "; mission unreachable from this path"
        return node.position

    def report(self):
        return {
            "target": self.target,
            "previous": self.previous,
            "crossing": self.crossing,
            "next_turn": self.turn,
            "status": self.message,
            "destination": self.destination,
        }


class WaterMap:
    """Water surface facts, including III's lack of native water-hit flags."""

    def __init__(self, sensor):
        self.sensor = sensor
        self.areas = []
        try:
            path = Path(sensor.mem.exe).parent / 'data/water.dat'
            for line in path.read_text(encoding='ascii').splitlines():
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

    def level(self, x, y):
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
