"""Persistent state, simultaneous writes, and exploration memory recovery."""

from tests.fixtures import StateTestCase
import multiprocessing
import tempfile
import time
from pathlib import Path
from unittest.mock import patch


from grand_theft_walk.core.files import StateStore, write_state, read_state, state_exists, delete_state, state_paths


def publish_controls(database):
    store = StateStore(database)
    for value in range(200):
        store.write('controls', {'value':value})


class RuntimeStateTests(StateTestCase):
    def test_state_ignores_old_files_and_deletes_without_tombstones(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'control'
            path.write_text('{"walking":true}')
            with self.assertRaises(FileNotFoundError):
                read_state(path)
            write_state(path, {'walking':False})
            self.assertEqual(read_state(path), {'walking':False})
            self.assertIn(path, state_paths(path.parent))
            delete_state(path)
            self.assertFalse(state_exists(path))
            self.assertEqual(state_paths(path.parent), [])


    def test_separate_process_publishes_sqlite_while_reading(self):
        with tempfile.TemporaryDirectory() as folder:
            database = Path(folder) / 'state.sqlite3'
            store = StateStore(database)
            store.write('controls', {'value':-1})
            worker = multiprocessing.get_context('spawn').Process(target=publish_controls, args=(database,))
            worker.start()
            try:
                deadline = time.monotonic()+15
                while worker.is_alive() and time.monotonic()<deadline:
                    self.assertIn(store.read('controls')['value'], range(-1,200))
                    time.sleep(.001)
                worker.join(timeout=1)
                self.assertEqual(worker.exitcode,0)
                self.assertEqual(store.read('controls'), {'value':199})
            finally:
                if worker.is_alive():
                    worker.terminate()
                    worker.join(timeout=5)


class ExplorationTrailTests(StateTestCase):
    def test_massive_trail_is_indexed_persistent_and_saved_incrementally(self):
        import sqlite3
        from contextlib import closing
        from grand_theft_walk.core.exploration import ExploreNavigator
        from grand_theft_walk.core.navigation import RECENT_TRAIL_POINTS
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'exploration'
            navigator = ExploreNavigator(memory_path=path)
            for index in range(RECENT_TRAIL_POINTS + 5):
                navigator.recent_ground.append((index * 3, 0, 0))
            navigator.save_memory(0, force=True)
            restored = ExploreNavigator(memory_path=path)
            self.assertEqual(len(restored.recent_ground), RECENT_TRAIL_POINTS)
            self.assertEqual(restored.recent_ground[0], (15, 0, 0))
            self.assertTrue(restored.recent_ground.near((30, 0, 0)))
            self.assertFalse(restored.recent_ground.near((30, 0, 10)))
            statements, connect = [], restored.store.connect
            def traced_connect():
                db = connect()
                db.set_trace_callback(statements.append)
                return db
            restored.recent_ground.append(((RECENT_TRAIL_POINTS + 5) * 3, 0, 0))
            with patch.object(restored.store, 'connect', side_effect=traced_connect):
                restored.save_memory(30, force=True)
            self.assertEqual(sum(sql.startswith('INSERT INTO trail(') for sql in statements), 1)
            with closing(restored.store.connect()) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM trail').fetchone()[0], RECENT_TRAIL_POINTS)
            self.assertFalse(restored.recent_ground.pending)
            # Respawning must retain old places without inventing a walked connection.
            restored.observe((30, 1000, 0), 31)
            restored.observe((30, 2000, 0), 32)
            self.assertTrue(restored.recent_ground.near((30, 0, 0)))
            self.assertFalse(restored.recent_ground.near((30, 1500, 0)))

    def test_failed_sql_keeps_pending_trail_for_retry(self):
        import sqlite3
        from grand_theft_walk.core.exploration import ExploreNavigator
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'exploration'
            navigator = ExploreNavigator(memory_path=path)
            navigator.recent_ground.append((300,0,0))
            with patch.object(navigator.store,'connect',side_effect=sqlite3.OperationalError('locked')):
                with self.assertLogs('grand_theft_walk.core.exploration',level='WARNING'):
                    navigator.save_memory(1,force=True)
            self.assertEqual(list(navigator.recent_ground.pending),[(300,0,0)])
            navigator.save_memory(2,force=True)
            self.assertEqual(len(ExploreNavigator(memory_path=path).recent_ground),1)
            navigator.recent_ground.clear()
            navigator.save_memory(3,force=True)
            self.assertFalse(ExploreNavigator(memory_path=path).recent_ground)


class NavigationBoundaryTests(StateTestCase):
    def test_jump_boundary_survives_coverage_save_and_reload(self):
        from grand_theft_walk.core.exploration import ExploreNavigator
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'exploration'
            navigator = ExploreNavigator(memory_path=path)
            navigator.observe((0., 0., 0.), 0.)
            navigator.break_connection()
            navigator.observe((15., 0., 0.), 1.)
            navigator.save_memory(2., force=True)
            restored = ExploreNavigator(memory_path=path)
            self.assertTrue(restored.recent_ground.near((0., 0., 0.)))
            self.assertFalse(restored.recent_ground.near((7.5, 0., 0.)))
            self.assertTrue(restored.recent_ground.near((15., 0., 0.)))

    def test_handoff_restores_course_only_near_saved_position(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from grand_theft_walk.core.files import NavigationHistory
        from grand_theft_walk.core.terrain import WalkingPilot
        with tempfile.TemporaryDirectory() as folder:
            terrain = SimpleNamespace(enabled=False, sensor=Mock(), water=None)
            path = Path(folder) / 'navigation'
            first = WalkingPilot(terrain, history=NavigationHistory(path))
            state = dict(pid=123, identity='one', position=dict(x=0., y=0., z=0.), heading=1., standing=True)
            first.tick(state, 0.)
            first.save_history(force=True)
            resumed = WalkingPilot(terrain, history=NavigationHistory(path))
            resumed.sync_history(state)
            self.assertEqual(resumed.course, 1.)
            state['position']['x'] = 100.
            displaced = WalkingPilot(terrain, history=NavigationHistory(path))
            displaced.sync_history(state)
            self.assertIsNone(displaced.course)
            self.assertTrue(displaced.route_history)

    def test_handoff_expires_route_samples_with_the_same_distance_independently(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from grand_theft_walk.core.files import NavigationHistory
        from grand_theft_walk.core.terrain import WalkingPilot
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'navigation'
            history = NavigationHistory(path)
            history.start('123')
            first = (1., (1., 0., 0.), 100., (1., 0.))
            second = (2., (4., 0., 0.), 100., (1., 0.))
            history.sample(first)
            history.sample(second)
            history.flush({'journey_time': 2., 'journey_distance': 100.}, force=True)

            terrain = SimpleNamespace(enabled=False, sensor=Mock(), water=None)
            pilot = WalkingPilot(terrain, history=NavigationHistory(path))
            pilot.sync_history(dict(pid=123, identity='one', position=dict(x=4., y=0., z=0.)))
            cell = pilot.route_cell(second[1])
            self.assertEqual(list(pilot.route_history), [first, second])

            pilot.journey_time = 3601.5
            pilot.repeated_route((7., 0., 0.))
            self.assertEqual(pilot.route_history[0], second)
            self.assertEqual(list(pilot.route_cells[cell]), [second])

            pilot.journey_time = 3602.5
            pilot.repeated_route((7., 0., 0.))
            self.assertNotIn(second, pilot.route_history)
            self.assertNotIn(cell, pilot.route_cells)
