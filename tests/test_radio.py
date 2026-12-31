"""Radio selection, timed random changes, and native bridge lease contracts."""

import struct
import json
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from grand_theft_walk.chat.bot import info_text, song_text
from grand_theft_walk.core.files import sha256
from grand_theft_walk.core.radio import POSITION_RECORD, Radio, STATIONS, TRACK_RECORD
from grand_theft_walk.core.radio_cues import load_cues
from grand_theft_walk.core.runtime import control_request
from grand_theft_walk.games import get_game
from tests.fixtures import MemoryFixture, StateTestCase, bridge_exports


class RadioTests(StateTestCase):
    def test_native_decoder_guard_preserves_valid_streams_and_rejects_invalid_lengths(self):
        root = Path(__file__).resolve().parents[1]
        compiler = get_game("san_andreas").state_dir / "build/tcc/tcc.exe"
        if not compiler.exists():
            self.skipTest('Native audio test requires the local TinyCC compiler')
        with tempfile.TemporaryDirectory() as folder:
            program = Path(folder) / 'native-audio-tests.exe'
            subprocess.run([str(compiler), '-o', str(program),
                            str(root / 'tests/native_terrain.c'), '-luser32'],
                           check=True, capture_output=True, text=True)
            subprocess.run([str(program)], check=True, capture_output=True, text=True, timeout=10)

    def radio(self, game):
        memory = MemoryFixture()
        memory.profile = SimpleNamespace(id=game)
        module = {'gta_iv': 'GTW.GTAIV.asi', 'gta_v': 'GTW.GTAV.asi'}.get(game, 'GTW.BackgroundInput.asi')
        memory.module = lambda name: {'base': 0x100000, 'size': 0x4000} if name == module else None
        memory.alive = lambda: True
        bridge_exports(memory, 0x100000, {'GTWRadio': 0x1000})
        memory.write(0x101000, struct.pack('<3I', 1,
                     {'san_andreas': 1, 'vice_city': 2, 'gta_iii': 3, 'gta_v': 4, 'gta_iv': 5}[game], 1))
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
            with patch('grand_theft_walk.core.radio.RANDOM_INTERVAL_SECONDS', 10), patch('grand_theft_walk.core.radio.random.randrange', return_value=2):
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

    def test_song_falls_back_to_each_games_station(self):
        for game, stations in STATIONS.items():
            with self.subTest(game=game):
                state = {'radio': dict(supported=True, on=True, playing=True, station=stations[0])}
                self.assertEqual(song_text(state), f'Station: {stations[0]}')
                state['radio'].update(title='Example Song')
                self.assertEqual(song_text(state), f'Station: {stations[0]}')
                state['radio']['playing'] = False
                self.assertEqual(song_text(state), f'Station: {stations[0]}')
                state['radio']['playing'] = True
                profile = SimpleNamespace(title=game)
                self.assertNotIn('Radio:', info_text(state, profile, {}))
                self.assertIn(f'Radio: {stations[0]}', info_text(state, profile, {}, include_radio_station=True))
                state['radio']['on'] = False
                self.assertEqual(song_text(state), 'The radio is off.')
                self.assertNotIn('Radio:', info_text(state, profile, {}, include_radio_station=True))

    def test_track_metadata_requires_current_playback_and_station(self):
        radio = self.radio('gta_v')
        radio.track_address = 0x101100
        radio.on = radio.playing = True
        profile = SimpleNamespace(title='GTA V')
        label = b'Example Artist~n~Example Song'
        with patch('grand_theft_walk.core.radio.k32.GetTickCount', return_value=1000):
            radio.mem.write(radio.track_address, TRACK_RECORD.pack(2, 0, 900, label))
            state = {'radio': radio.report()}
            self.assertEqual(song_text(state), 'Example Artist — Example Song • Station: Los Santos Rock Radio')
            self.assertIn('Now playing: Example Artist — Example Song', info_text(state, profile, {}))
            radio.station = 1
            self.assertNotIn('title', radio.report())
            radio.station = 0
            radio.playing = False
            self.assertNotIn('title', radio.report())

    def test_san_andreas_resolves_music_streams_on_the_selected_station(self):
        radio = self.radio('san_andreas')
        radio.stream_address = 0x101100
        radio.on = radio.playing = True
        radio.mem.write(radio.stream_address, struct.pack('<I', 231))
        self.assertEqual(song_text({'radio': radio.report()}), 'Masta Ace — Me & The Biz • Station: Playback FM')

        radio.station = 1
        self.assertEqual(song_text({'radio': radio.report()}), 'Station: K-Rose')
        radio.station = 0
        radio.mem.write(radio.stream_address, struct.pack('<I', 0xFFFFFFFF))
        self.assertNotIn('title', radio.report())

    def test_gta_iv_parses_zit_song_labels(self):
        radio = self.radio('gta_iv')
        radio.track_address = 0x101100
        radio.on = radio.playing = True
        with patch('grand_theft_walk.core.radio.k32.GetTickCount', return_value=1000):
            radio.mem.write(radio.track_address, TRACK_RECORD.pack(2, 0, 900, b'Zit! Spotted EXAMPLE: Song: Remix'))
            self.assertEqual(radio.track(), {'artist': 'EXAMPLE', 'title': 'Song: Remix'})
            radio.mem.write(radio.track_address, TRACK_RECORD.pack(4, 0, 950, b'ZiT! Has not spotted your track.'))
            self.assertEqual(radio.track(), {})

    def test_classic_station_cues_only_match_the_verified_playback_range(self):
        for game, filename in (('gta_iii', 'HEAD.wav'), ('vice_city', 'WILD.adf')):
            with self.subTest(game=game), tempfile.TemporaryDirectory() as directory:
                radio = self.radio(game)
                profile = radio.mem.profile
                profile.install_dir = profile.state_dir = Path(directory)
                audio = profile.install_dir / 'audio' / filename
                audio.parent.mkdir()
                audio.write_bytes(b'test station audio')
                cue_sheet = profile.state_dir / 'radio-cues.json'
                cue_sheet.write_text(json.dumps({filename: {
                    'sha256': sha256(audio),
                    'songs': [{'start_ms': 100, 'end_ms': 200, 'artist': 'Artist', 'title': 'Song'}],
                }}), encoding='utf-8')
                radio.cues = load_cues(profile)
                radio.position_address = 0x101100
                radio.on = radio.playing = True
                with patch('grand_theft_walk.core.radio.k32.GetTickCount', return_value=1000):
                    radio.mem.write(radio.position_address, POSITION_RECORD.pack(2, 0, 900, 100))
                    self.assertEqual(radio.track(), {'artist': 'Artist', 'title': 'Song'})
                    radio.mem.write(radio.position_address, POSITION_RECORD.pack(4, 0, 900, 200))
                    self.assertEqual(radio.track(), {})
                    radio.mem.write(radio.position_address, POSITION_RECORD.pack(6, 1, 900, 150))
                    self.assertEqual(radio.track(), {})
                audio.write_bytes(b'a different station edit')
                self.assertEqual(load_cues(profile), {})

    def test_next_and_prev_preserve_random_deadline_and_timed_changes(self):
        for game in STATIONS:
            for action, step in (('next', 1), ('prev', -1)):
                with self.subTest(game=game, action=action):
                    radio = self.radio(game)
                    with patch('grand_theft_walk.core.radio.RANDOM_INTERVAL_SECONDS', 10), patch('grand_theft_walk.core.radio.random.randrange', return_value=2):
                        radio.tick(self.request('random'), self.state(), now=100)
                        radio.tick(self.request(action), self.state(), now=105)
                        selected = (2 + step) % len(STATIONS[game])
                        self.assertEqual(radio.station, selected)
                        self.assertTrue(radio.on and radio.random_mode)
                        self.assertEqual(radio.next_random_at, 110)
                        radio.tick(None, self.state(), now=109.99)
                        self.assertEqual(radio.station, selected)
                        radio.tick(None, self.state(), now=110)
                        self.assertEqual(radio.station, (selected + 2) % len(STATIONS[game]))
                        self.assertEqual(radio.next_random_at, 120)

    def test_random_toggle_stops_timer_without_changing_or_muting_station(self):
        for game in STATIONS:
            with self.subTest(game=game):
                radio = self.radio(game)
                with patch('grand_theft_walk.core.radio.random.randrange', return_value=2):
                    request = self.request('random')
                    radio.tick(request, self.state(), now=1)
                    radio.tick(request, self.state(), now=2)
                    self.assertTrue(radio.random_mode)  # Re-reading a request is not a toggle.
                    radio.tick(self.request('random'), self.state(), now=3)
                    self.assertFalse(radio.random_mode)
                    self.assertIsNone(radio.next_random_at)
                    self.assertTrue(radio.on)
                    self.assertEqual(radio.station, 2)
                    radio.tick(None, self.state(), now=1000)
                    self.assertEqual(radio.station, 2)
                    radio.tick(self.request('random'), self.state(), now=1001)
                    self.assertTrue(radio.on and radio.random_mode)
                    self.assertEqual(radio.next_random_at, 1301)

    def test_on_and_off_leave_random_mode(self):
        for action in ('on', 'off'):
            radio = self.radio('san_andreas')
            radio.tick(self.request('random'), self.state(), now=1)
            radio.tick(self.request(action), self.state(), now=2)
            self.assertFalse(radio.random_mode)
            self.assertIsNone(radio.next_random_at)

    def test_paused_vehicle_dead_and_respawn_suspend_native_lease_without_losing_selection(self):
        radio = self.radio('san_andreas')
        radio.tick(self.request('on'), self.state())
        self.assertEqual(radio.mem.u32(radio.address + 12), 1)
        for state in (self.state(paused=True), self.state(in_vehicle=True), self.state(health=0),
                      self.state(foreground=False), self.state(cutscene=True)):
            radio.tick(None, state)
            self.assertEqual(radio.mem.u32(radio.address + 12), 0)
            self.assertTrue(radio.on)
        radio.tick(None, self.state(), suspended=True)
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

    def test_handoff_restores_station_random_timer_and_native_lease(self):
        for game in STATIONS:
            radio = self.radio(game)
            radio.mem.pid = 42
            previous = dict(pid=42, game=game, updated=995., radio=dict(
                on=True, random=True, station=STATIONS[game][3], next_change_at=1100.))
            with patch('grand_theft_walk.core.radio.read_state', return_value=previous), \
                    patch('grand_theft_walk.core.radio.time.time', return_value=1000.), \
                    patch('grand_theft_walk.core.radio.time.monotonic', return_value=50.):
                radio.resume('state')
                self.assertEqual(radio.report()['next_change_at'], 1100.)
            self.assertTrue(radio.on and radio.random_mode)
            self.assertEqual(radio.station, 3)
            self.assertEqual(radio.next_random_at, 150.)
            # Old commands remain invalid; preferences come from the report.
            radio.tick(self.request('off', session='old'), self.state(), now=51.)
            self.assertTrue(radio.on)
            self.assertEqual(radio.mem.u32(radio.address + 12), 1)

    def test_handoff_preserves_explicit_off_and_manual_station(self):
        for on in (False, True):
            radio = self.radio('vice_city')
            radio.mem.pid = 42
            previous = dict(pid=42, game='vice_city', updated=time.time(), radio=dict(
                on=on, random=False, station='V-Rock'))
            with patch('grand_theft_walk.core.radio.read_state', return_value=previous):
                radio.resume('state')
            self.assertEqual(radio.on, on)
            self.assertEqual(radio.station, 4)
            self.assertFalse(radio.random_mode)
            self.assertIsNone(radio.next_random_at)

    def test_handoff_rejects_stale_other_game_or_process_and_invalid_preferences(self):
        previous = dict(pid=42, game='vice_city', updated=time.time(), radio=dict(
            on=True, random=True, station='V-Rock'))
        for changes in (dict(pid=43), dict(game='gta_iii'), dict(updated=time.time()-60),
                        dict(updated=time.time()+60), dict(radio={}),
                        dict(radio=dict(on=True, random=True, station='unknown'))):
            radio = self.radio('vice_city')
            radio.mem.pid = 42
            with patch('grand_theft_walk.core.radio.read_state', return_value=dict(previous, **changes)):
                radio.resume('state')
            self.assertFalse(radio.on or radio.random_mode)
            self.assertEqual(radio.mem.u32(radio.address + 12), 0)

    def test_older_bridge_is_unavailable_without_touching_game_memory(self):
        memory = MemoryFixture()
        memory.profile = SimpleNamespace(id='gta_iii')
        memory.module = lambda _: None
        radio = Radio(memory, 'session')
        radio.tick(self.request('on'), self.state())
        self.assertFalse(radio.enabled)
        self.assertEqual(memory.data, {})

    def test_sa_guard_reports_and_logs_discarded_streams(self):
        radio = self.radio('san_andreas')
        mem = radio.mem
        bridge_exports(mem, 0x100000, {'GTWRadio': 0x1000, 'GTWAudioGuard': 0x1100})
        mem.write(0x101100, struct.pack('<3I', 1, 1, 2))
        radio = Radio(mem, 'session')
        self.assertTrue(radio.report()['audio_guard'])
        self.assertEqual(radio.report()['invalid_streams_skipped'], 2)
        mem.write(0x101108, struct.pack('<I', 3))
        with self.assertLogs('grand_theft_walk.core.radio', level='WARNING') as log:
            radio.tick(None, self.state())
        self.assertIn('invalid-length stream', log.output[0])
        self.assertEqual(radio.report()['invalid_streams_skipped'], 3)
        with patch('grand_theft_walk.core.radio.logger.warning') as warning:
            radio.tick(None, self.state())
            warning.assert_not_called()

    def test_old_sa_bridge_remains_compatible_without_guard(self):
        radio = self.radio('san_andreas')
        self.assertTrue(radio.enabled)
        self.assertFalse(radio.report()['audio_guard'])
