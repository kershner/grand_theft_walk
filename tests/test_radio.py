"""Radio selection, timed random changes, and native bridge lease contracts."""

import struct
import time
from types import SimpleNamespace
from unittest.mock import patch

from core.radio import Radio, STATIONS
from core.runtime import control_request
from tests.fixtures import MemoryFixture, StateTestCase, bridge_exports


class RadioTests(StateTestCase):
    def radio(self, game):
        memory = MemoryFixture()
        memory.profile = SimpleNamespace(id=game)
        memory.module = lambda _: {'base': 0x100000, 'size': 0x4000}
        memory.alive = lambda: True
        bridge_exports(memory, 0x100000, {'GTWRadio': 0x1000})
        memory.write(0x101000, struct.pack('<3I', 1,
                     {'san_andreas': 1, 'vice_city': 2, 'gta_iii': 3}[game], 1))
        return Radio(memory, 'session')

    @staticmethod
    def state(**changes):
        return dict(dict(ready=True, foreground=True, paused=False, controls_disabled=False,
                         in_vehicle=False, health=100, player_state=0), **changes)

    @staticmethod
    def request(action, **changes):
        return dict(dict(control_request(), action=action, session='session'), **changes)

    def test_manual_selection_wraps_both_directions_and_only_off_silences(self):
        for game in STATIONS:
            with self.subTest(game=game):
                radio = self.radio(game)
                radio.tick(self.request('prev'), self.state())
                self.assertEqual(radio.station, len(STATIONS[game])-1)
                self.assertTrue(radio.on)
                radio.tick(self.request('next'), self.state())
                self.assertEqual(radio.station, 0)
                radio.tick(self.request('off'), self.state())
                self.assertFalse(radio.on)
                radio.tick(self.request('next'), self.state())
                self.assertTrue(radio.on)
                self.assertEqual(radio.station, 1)
                radio.tick(self.request('on'), self.state())
                self.assertEqual(radio.station, 1)

    def test_random_starts_immediately_then_switches_to_a_different_station_at_interval(self):
        for game in STATIONS:
            radio = self.radio(game)
            request = self.request('random')
            with patch('core.radio.RANDOM_INTERVAL_SECONDS', 10), patch('core.radio.random.randrange', return_value=2):
                radio.tick(request, self.state(), now=100)
                self.assertTrue(radio.on and radio.random_mode)
                self.assertEqual(radio.station, 2)
                radio.tick(request, self.state(), now=109.99)
                self.assertEqual(radio.station, 2)
                radio.tick(request, self.state(), now=110)
                self.assertEqual(radio.station, 4)
                radio.tick(request, self.state(), now=120)
                self.assertEqual(radio.station, 6)
                self.assertEqual(radio.next_random_at, 130)
                radio.tick(self.request('off'), self.state(), now=121)
                radio.tick(None, self.state(), now=200)
                self.assertFalse(radio.on or radio.random_mode)
                self.assertEqual(radio.station, 6)

    def test_manual_commands_leave_random_mode(self):
        for action in ('on', 'off', 'next', 'prev'):
            radio = self.radio('san_andreas')
            radio.tick(self.request('random'), self.state(), now=1)
            radio.tick(self.request(action), self.state(), now=2)
            self.assertFalse(radio.random_mode)
            self.assertIsNone(radio.next_random_at)

    def test_paused_vehicle_dead_and_saving_suspend_native_lease_without_losing_selection(self):
        radio = self.radio('san_andreas')
        radio.tick(self.request('on'), self.state())
        self.assertEqual(radio.mem.u32(radio.address + 12), 1)
        for state in (self.state(paused=True), self.state(in_vehicle=True), self.state(health=0),
                      self.state(foreground=False), self.state(cutscene=True)):
            radio.tick(None, state)
            self.assertEqual(radio.mem.u32(radio.address + 12), 0)
            self.assertTrue(radio.on)
        radio.tick(None, self.state(), saving=True)
        self.assertEqual(radio.mem.u32(radio.address + 12), 0)
        radio.tick(None, self.state())
        self.assertEqual(radio.mem.u32(radio.address + 12), 1)
        radio.close()
        self.assertEqual(radio.mem.u32(radio.address + 12), 0)

    def test_expired_and_other_session_requests_do_not_change_radio(self):
        radio = self.radio('vice_city')
        for request in (self.request('on', session='old'), self.request('random', issued=time.time()-11)):
            radio.tick(request, self.state())
            self.assertFalse(radio.on or radio.random_mode)

    def test_older_bridge_is_unavailable_without_touching_game_memory(self):
        memory = MemoryFixture()
        memory.profile = SimpleNamespace(id='gta_iii')
        memory.module = lambda _: None
        radio = Radio(memory, 'session')
        radio.tick(self.request('on'), self.state())
        self.assertFalse(radio.enabled)
        self.assertEqual(memory.data, {})
