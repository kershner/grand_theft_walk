"""Pedestrian path parsing, smooth turning."""

from tests.fixtures import StateTestCase
import math
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from grand_theft_walk.core.exploration import ExploreNavigator

from grand_theft_walk.core.navigation import (
    Node,
    PedestrianGraph,
    SmoothTurn,
    WaterMap,
    angle_delta,
    heading_to,
    read_area,
)


def graph_fixture():
    positions = [(0, 0, 0), (0, -6, 0), (-6, 0, 0), (6, 0, 0), (0, 6, 0)]
    return PedestrianGraph(
        [
            Node(
                (0, i),
                position,
                tuple(((0, j), j == 3) for j in (range(1, 5) if i == 0 else [0])),
            )
            for i, position in enumerate(positions)
        ]
    )


class WaterMapTests(unittest.TestCase):
    def test_gta_iii_compiled_grid_distinguishes_tunnel_from_shoreline(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder) / 'data'
            data.mkdir()
            (data / 'water.dat').write_text('0,-689,-989,-481,-66\n', encoding='ascii')
            blob = bytearray(21444)
            struct.pack_into('<If', blob, 0, 1, 0.)
            blob[5060:] = b'\x80' * (128 * 128)
            blob[5060 + 48 * 128 + 45] = 0  # Shoreline at (-508, -578).
            path = data / 'waterpro.dat'
            path.write_bytes(blob)
            profile = SimpleNamespace(id='gta_iii')
            sensor = SimpleNamespace(mem=SimpleNamespace(exe=data.parent / 'gta3.exe', profile=profile))

            water = WaterMap(sensor)
            self.assertIsNone(water.level(-675., -633.))
            self.assertEqual(water.level(-508., -578.), 0.)

            path.write_bytes(b'\x00')
            with self.assertLogs('grand_theft_walk.core.navigation', level='WARNING'):
                fallback = WaterMap(sensor)
            self.assertEqual(fallback.level(-675., -633.), 0.)

    def test_vice_city_grid_excludes_dry_land_inside_the_water_rectangle(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder) / 'data'
            data.mkdir()
            (data / 'water.dat').write_text('6,-3000,-3000,3000,3000\n', encoding='ascii')
            blob = bytearray(21444)
            struct.pack_into('<If', blob, 0, 1, 6.)
            blob[5060 + 85 * 128 + 41] = 0x80  # Washington Beach at (275, -710).
            (data / 'waterpro.dat').write_bytes(blob)
            sensor = SimpleNamespace(mem=SimpleNamespace(
                exe=data.parent / 'gta-vc.exe', profile=SimpleNamespace(id='vice_city')))

            water = WaterMap(sensor)
            self.assertIsNone(water.level(275., -710.))
            self.assertEqual(water.level(1000., -710.), 6.)


class GraphTests(StateTestCase):
    def test_heading_and_wrap_match_game_convention(self):
        self.assertAlmostEqual(heading_to((0, 0), (1, 0)), -math.pi / 2)
        self.assertAlmostEqual(heading_to((0, 0), (-1, 0)), math.pi / 2)
        self.assertAlmostEqual(angle_delta(-math.pi + 0.1, math.pi - 0.1), 0.2)

    def test_parser_excludes_vehicle_nodes_and_retains_crossing_links(self):
        count, links = 3, 2
        allocated = links + 192
        nodes_at = 20
        links_at = nodes_at + count * 28
        crossing_at = links_at + allocated * 4 + links * 2 + allocated
        data = bytearray(crossing_at + allocated)
        struct.pack_into("<5I", data, 0, count, 1, 2, 0, links)
        for i in range(count):
            at = nodes_at + i * 28
            struct.pack_into("<3h", data, at + 8, i * 16, 0, 0)
            struct.pack_into("<3H", data, at + 16, max(0, i - 1), 4, i)
            data[at + 24] = 1
        struct.pack_into("<4H", data, links_at, 4, 2, 4, 1)
        data[crossing_at] = 1
        nodes = read_area(data, 4)
        self.assertEqual([node.key for node in nodes], [(4, 1), (4, 2)])
        self.assertEqual(nodes[0].position, (2, 0, 0))
        self.assertEqual(nodes[0].links, (((4, 2), True),))
        with self.assertRaisesRegex(ValueError, "Truncated"):
            read_area(data[:-1], 4)
        data[nodes_at + 28 + 24] |= 0x80
        self.assertEqual(len(read_area(data, 4)), 1)


class ExplorationMemoryTests(StateTestCase):
    def test_cleanup_preserves_coverage_and_trail_breaks(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'exploration'
            navigator = ExploreNavigator(graph_fixture(), memory_path=path)
            navigator.observe((0, 0, 0), 0)
            navigator.break_connection()
            navigator.observe((15, 0, 0), 1)
            navigator.save_memory(2, force=True)
            # Old records must neither affect reload nor be deleted from a live DB.
            with navigator.store.connect() as db:
                db.execute('CREATE TABLE exploration (scope TEXT PRIMARY KEY, edges TEXT)')
                db.execute('INSERT INTO exploration VALUES (?,?)', (navigator.store.scope, 'obsolete'))
                db.execute('INSERT INTO counters VALUES (?,?,?,?)',
                           (navigator.store.scope, 'failures', '[0,0,0]', 99))
            restored = ExploreNavigator(graph_fixture(), memory_path=path)
            self.assertEqual(restored.coverage, navigator.coverage)
            self.assertEqual(list(restored.recent_ground), [(0, 0, 0), (15, 0, 0)])
            self.assertEqual(restored.store.load()['trail_connections'], [False, False])
            self.assertNotIn('failures', restored.store.load())
            self.assertNotIn('failed_edges', restored.report()['exploration'])


class SmoothTurnTests(StateTestCase):

    def test_acceleration_and_speed_limit_prevent_large_mouse_bursts(self):
        turn = SmoothTurn()
        amounts = [turn.step(10000, i * 0.05) for i in range(40)]
        self.assertLessEqual(amounts[0], 1)
        self.assertTrue(all(abs(amount) <= 8 for amount in amounts))
        self.assertLessEqual(turn.velocity, 160)

    def test_reversal_brakes_before_turning_other_way(self):
        turn = SmoothTurn()
        for i in range(20):
            turn.step(160, i * 0.05)
        turn.step(-160, 1.0)
        self.assertGreater(turn.velocity, 0)
        for i in range(1, 25):
            turn.step(-160, 1.0 + i * 0.05)
        self.assertLess(turn.velocity, 0)


if __name__ == "__main__":
    unittest.main()
