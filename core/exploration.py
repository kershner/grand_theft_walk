"""Mission graph routing and persistent coverage recording."""

import logging
import math
import sqlite3
from collections import Counter, deque
from pathlib import Path

from core.files import ExplorationStore
from core.navigation import PedestrianGraph, PedestrianNavigator, RECENT_TRAIL_POINTS, RecentTrail, distance

logger = logging.getLogger(__name__)
# Retain existing counters on disk across upgrades; only visits and coverage steer/report now.
MEMORY_COUNTERS = ('coverage', 'failures', 'ground_visits', 'visits', 'edge_visits', 'edge_failures')


class ExploreNavigator(PedestrianNavigator):
    """Supply mission waypoints and record ground coverage; never steer exploration."""

    def __init__(self, graph=None, memory_path=None, rng=None):
        super().__init__(graph if graph is not None else PedestrianGraph([]), rng)
        self.memory_path = Path(memory_path) if memory_path is not None else None
        self.store = ExplorationStore(self.memory_path, RECENT_TRAIL_POINTS) if self.memory_path else None
        for name in MEMORY_COUNTERS:
            setattr(self, name, MemoryCounter())
        self.recent_edges = deque(maxlen=64)
        self.recent_ground = RecentTrail()
        self.breadcrumbs = deque(maxlen=100)
        self.last_position = self.last_cell = None
        self.saved_at = float('-inf')
        self.dirty = False
        self.load_memory()

    @staticmethod
    def coverage_cell(position):
        return (math.floor(position[0] / 12), math.floor(position[1] / 12), math.floor(position[2] / 6))

    def break_connection(self):
        """Keep old coverage without joining a pause, jump or teleport to it."""
        self.last_position = self.last_cell = None
        self.breadcrumbs.clear()
        self.recent_ground.break_connection()

    def observe(self, position, now):
        if self.last_position is not None and (distance(position, self.last_position) > 20
                or abs(position[2] - self.last_position[2]) > 8):
            self.break_connection()
        cell = self.coverage_cell(position)
        if cell != self.last_cell:
            if self.last_cell is not None:
                self.ground_visits[self.last_cell + cell] += 1
                self.ground_visits[cell + self.last_cell] += 1
            self.coverage[cell] += 1
            self.last_cell = cell
            self.dirty = True
        if not self.breadcrumbs or distance(position, self.breadcrumbs[-1]) >= 3:
            self.breadcrumbs.append(position)
        if not self.recent_ground or distance(position, self.recent_ground[-1]) >= 3:
            self.recent_ground.append(position)
        self.last_position = position
        self.save_memory(now)

    def report(self):
        result = super().report()
        result['exploration'] = dict(goal=None, goal_position=None, waypoint=None,
            visited_cells=len(self.coverage), visited_nodes=sum(bool(n) for n in self.visits.values()),
            total_nodes=len(self.graph.nodes), blocked_connections=len(self.blocked),
            off_path=self.target is None, returning=False, recent_route=list(self.breadcrumbs)[-30:],
            covered_cells=list(reversed(self.coverage))[:300], failed_steps=[], failed_edges=[])
        return result

    def load_memory(self):
        if self.memory_path is None:
            return
        try:
            data = self.store.load()
            for name in MEMORY_COUNTERS:
                counter = MemoryCounter()
                for *coordinates, count in data.get(name, []):
                    key = tuple(coordinates)
                    if name.startswith('edge_'):
                        key = (key[:2], key[2:])
                        if any(node not in self.graph.nodes for node in key):
                            continue
                    elif name == 'visits' and key not in self.graph.nodes:
                        continue
                    counter[key] = count
                counter.pending.clear()
                setattr(self, name, counter)
            recent = data['recent_edges']
            self.recent_edges = deque(
                ((tuple(edge[:2]), tuple(edge[2:])) for edge in recent
                 if tuple(edge[:2]) in self.graph.nodes and tuple(edge[2:]) in self.graph.nodes),
                maxlen=64)
            self.recent_ground = RecentTrail(data['recent_ground'], connections=data['trail_connections'])
        except (OSError, ValueError, TypeError, sqlite3.Error) as error:
            logger.warning('Exploration memory unavailable: %s', error)

    def save_memory(self, now, force=False):
        counters = {name: getattr(self, name) for name in MEMORY_COUNTERS}
        changed = (self.dirty or self.recent_ground.pending or self.recent_ground.cleared
                   or any(counter.pending for counter in counters.values()))
        if self.store is None or not changed or (not force and now - self.saved_at < 30):
            return
        self.saved_at = now
        try:
            self.store.save(counters, self.recent_edges, self.recent_ground)
            self.dirty = False
        except (OSError, sqlite3.Error) as error:
            logger.warning('Could not save exploration memory: %s', error)



class MemoryCounter(Counter):
    """Track modified keys so a checkpoint does not rewrite the entire map."""

    def __init__(self, values=None):
        self.pending = set()
        super().__init__()
        self.update(values or {})
        self.pending.clear()

    def __setitem__(self, key, value):
        value = max(0, min(int(value), 1000000000))
        if value != self.get(key, 0):
            self.pending.add(key)
        super().__setitem__(key, value)

    def __delitem__(self, key):
        if key in self:
            self.pending.add(key)
        super().__delitem__(key)

    def update(self, values=None, **kwargs):
        if values is not None:
            values = values if hasattr(values, 'items') else Counter(values)
            for key, count in values.items():
                self[key] += count
        if kwargs:
            self.update(kwargs)

    def clear(self):
        self.pending.update(self)
        super().clear()
