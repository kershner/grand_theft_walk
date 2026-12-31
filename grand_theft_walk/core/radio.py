"""On-foot native radio selection and a leased game-thread audio mailbox."""

import logging
import math
import random
import sqlite3
import struct
import time

from grand_theft_walk.core.controls import can_control
from grand_theft_walk.core.files import read_state
from grand_theft_walk.core.radio_cues import STATION_FILES, load_cues, song_at
from grand_theft_walk.core.runtime import request_expired
from grand_theft_walk.core.san_andreas_radio_tracks import SONGS as SAN_ANDREAS_SONGS
from grand_theft_walk.core.winmemory import k32, module_export


logger = logging.getLogger(__name__)
RANDOM_INTERVAL_SECONDS = 5 * 60  # Change this to set the random station interval.
TRACK_RECORD = struct.Struct('<3I256s')
POSITION_RECORD = struct.Struct('<4I')
TRACK_PROBE = struct.Struct('<4I64s256s')
# Built-in broadcast stations only: exclude emergency, user tracks, and silence.
STATIONS = {
    'gta_iii': ('Head Radio', 'Double Clef FM', 'Jah Radio', 'Rise FM', 'Lips 106',
                'Game Radio FM', 'MSX FM', 'Flashback FM', 'Chatterbox FM'),
    'vice_city': ('Wildstyle', 'Flash FM', 'K-Chat', 'Fever 105', 'V-Rock',
                  'VCPR', 'Radio Espantoso', 'Emotion 98.3', 'Wave 103'),
    'san_andreas': ('Playback FM', 'K-Rose', 'K-DST', 'Bounce FM', 'SF-UR',
                    'Radio Los Santos', 'Radio X', 'CSR 103.9', 'K-Jah West',
                    'Master Sounds 98.3', 'WCTR'),
    'gta_v': ('Los Santos Rock Radio', 'Non Stop Pop FM', 'Radio Los Santos', 'Channel X',
              'West Coast Talk Radio', 'Rebel Radio', 'Soulwax FM', 'East Los FM',
              'West Coast Classics', 'Blaine County Radio', 'Blue Ark', 'WorldWide FM',
              'FlyLo FM', 'The Lowdown 91.1', 'Radio Mirror Park', 'Space 103.2',
              'Vinewood Boulevard Radio', 'The Lab'),
    'gta_iv': ('The Beat 102.7', 'Vladivostok FM', 'WKTT', 'Fusion FM', 'K109 The Studio',
               'Tuff Gong Radio', 'The Classics 104.1', 'The Vibe 98.8', 'Public Liberty Radio',
               'Electro-Choc', 'IF99', 'Jazz Nation Radio 108.5', 'Liberty City Hardcore',
               'Liberty Rock Radio 97.8', 'Massive B Soundsystem 96.9', 'Radio Broker',
               'The Journey', 'San Juan Sounds', 'Integrity 2.0'),
}
BRIDGES = {
    'san_andreas': ('GTW.BackgroundInput.asi', 1),
    'vice_city': ('GTW.BackgroundInput.asi', 2),
    'gta_iii': ('GTW.BackgroundInput.asi', 3),
    'gta_v': ('GTW.GTAV.asi', 4),
    'gta_iv': ('GTW.GTAIV.asi', 5),
}


class Radio:
    def __init__(self, memory, session):
        self.mem, self.session = memory, session
        self.stations = STATIONS[memory.profile.id]
        self.address = None
        self.track_address = None
        self.track_probe_address = None
        self.last_track_probe = None
        self.stream_address = None
        self.position_address = None
        self.cues = {}
        self.guard_address = None
        self.invalid_streams_skipped = 0
        self.station = 0
        self.on = False
        self.playing = False
        self.last_request = None
        self.random_mode = False
        self.next_random_at = None
        self.reason = 'Radio bridge unavailable; repair and launch the game when convenient.'
        try:
            bridge, expected = BRIDGES[memory.profile.id]
            module = memory.module(bridge)
            if not module:
                return
            address = module_export(memory, module, 'GTWRadio', 32)
            protocol, game, ready = memory.unpack(address, '3I')
            if (protocol, game, ready) != (1, expected, 1):
                raise ValueError('Radio bridge did not match this game')
            self.address = address
            self.reason = ''
            # A newly attached controller starts silent, even if its predecessor
            # left a live lease. Never inherit a previous session's command.
            self.mem.write(address + 12, bytes(4))
            if memory.profile.id in STATION_FILES:
                try:
                    self.position_address = module_export(memory, module, 'GTWRadioPosition', POSITION_RECORD.size)
                    self.cues = load_cues(memory.profile)
                except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error) as error:
                    logger.debug('Radio cue sheets unavailable: %s', error)
            if memory.profile.id in {'gta_iv', 'gta_v'}:
                try:
                    self.track_address = module_export(memory, module, 'GTWRadioTrack', TRACK_RECORD.size)
                except (OSError, RuntimeError, ValueError):
                    pass  # The playback bridge works with or without track metadata.
            if memory.profile.id == 'gta_v':
                try:
                    self.track_probe_address = module_export(
                        memory, module, 'GTWRadioTrackProbe', TRACK_PROBE.size
                    )
                except (OSError, RuntimeError, ValueError):
                    pass
            if memory.profile.id == 'san_andreas':
                try:
                    self.stream_address = module_export(memory, module, 'GTWRadioStream', 4)
                except (OSError, RuntimeError, ValueError):
                    pass
                try:
                    guard = module_export(memory, module, 'GTWAudioGuard', 12)
                    if memory.unpack(guard, '2I') == (1, 1):
                        self.guard_address = guard
                        self.invalid_streams_skipped = memory.u32(guard + 8)
                except (OSError, RuntimeError, ValueError):
                    pass  # Older bridges remain compatible until upgraded.
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as error:
            logger.warning('Radio unavailable: %s', error)

    @property
    def enabled(self):
        return self.address is not None

    def resume(self, state_path):
        """Keep radio preferences across a quick handoff in the same game."""
        if not self.enabled:
            return
        try:
            previous = read_state(state_path)
            if (previous.get('pid') != self.mem.pid or previous.get('game') != self.mem.profile.id
                    or not 0 <= time.time() - previous.get('updated', 0) <= 30):
                return
            radio = previous.get('radio') or {}
            if (radio.get('station') not in self.stations or type(radio.get('on')) is not bool
                    or type(radio.get('random')) is not bool):
                return
            self.station = self.stations.index(radio['station'])
            self.on = radio['on']
            self.random_mode = self.on and radio['random']
            if self.random_mode:
                deadline = radio.get('next_change_at')
                remaining = (max(0., min(RANDOM_INTERVAL_SECONDS, deadline - time.time()))
                             if type(deadline) in (int, float) and math.isfinite(deadline)
                             else RANDOM_INTERVAL_SECONDS)
                self.next_random_at = time.monotonic() + remaining
            logger.info('Radio restored after controller handoff: %s, %s',
                        self.stations[self.station], 'on' if self.on else 'off')
        except (OSError, ValueError, TypeError, sqlite3.Error) as error:
            logger.warning('Radio preferences unavailable: %s', error)

    def tick(self, request, state, *, suspended=False, now=None):
        if not self.enabled:
            return
        if self.guard_address is not None:
            skipped = self.mem.u32(self.guard_address + 8)
            if skipped != self.invalid_streams_skipped:
                logger.warning('Audio guard discarded an invalid-length stream; total skipped: %s', skipped)
                self.invalid_streams_skipped = skipped
        now = time.monotonic() if now is None else now
        if isinstance(request, dict) and request.get('id') != self.last_request:
            self.last_request = request.get('id')
            if request.get('session') == self.session and not request_expired(request):
                action = request.get('action')
                if action == 'random':
                    self.random_mode = not self.random_mode
                    if self.random_mode:
                        self.station = random.randrange(len(self.stations))
                        self.on = True
                    self.next_random_at = now + RANDOM_INTERVAL_SECONDS if self.random_mode else None
                elif action in ('next', 'prev'):
                    self.station = (self.station + (1 if action == 'next' else -1)) % len(self.stations)
                    self.on = True
                elif action in ('on', 'off'):
                    self.on = action == 'on'
                    self.random_mode = False
                    self.next_random_at = None
        active = self.on and can_control(state) and not state.get('in_vehicle') and not suspended
        if active and self.random_mode and now >= self.next_random_at:
            # Draw from all OTHER stations, so every scheduled switch changes it.
            self.station = (self.station + random.randrange(1, len(self.stations))) % len(self.stations)
            self.next_random_at = now + RANDOM_INTERVAL_SECONDS
        # Publish parameters before enabling. The native side checks the lease
        # every frame and stops playback if this controller disappears.
        self.mem.write(self.address + 16, struct.pack('<2I', k32.GetTickCount() & 0xFFFFFFFF, self.station))
        self.mem.write(self.address + 12, struct.pack('<I', int(active)))
        self.playing = active and bool(self.mem.u32(self.address + 24))
        if self.playing and self.track_probe_address is not None:
            self.log_track_probe()
        elif not self.on:
            self.last_track_probe = None

    def log_track_probe(self):
        try:
            sequence, *sample = TRACK_PROBE.unpack(self.mem.read(self.track_probe_address, TRACK_PROBE.size))
            if not sequence or sequence & 1 or sequence != self.mem.u32(self.track_probe_address):
                return
        except (OSError, RuntimeError, ValueError):
            return
        if sample == self.last_track_probe:
            return
        self.last_track_probe = sample
        text_id, sound_hash, retuning, station, label = sample
        logger.info('GTA V radio probe: station=%s native_station=%r retuning=%s track_id=%#010x '
                    'sound_hash=%#010x lookup=%r', self.stations[self.station],
                    station.partition(b'\0')[0].decode(errors='replace'), bool(retuning), text_id,
                    sound_hash, label.partition(b'\0')[0].decode(errors='replace'))

    def track(self):
        if not (self.on and self.playing):
            return {}
        if self.position_address is not None and self.station in self.cues:
            try:
                sequence, station, updated, milliseconds = POSITION_RECORD.unpack(
                    self.mem.read(self.position_address, POSITION_RECORD.size)
                )
                age = (k32.GetTickCount() - updated) & 0xFFFFFFFF
                if (sequence and not sequence & 1 and station == self.station and age < 1500
                        and milliseconds != 0xFFFFFFFF and self.mem.u32(self.position_address) == sequence):
                    return song_at(self.cues, station, milliseconds)
            except (OSError, RuntimeError, ValueError):
                pass
            return {}
        if self.stream_address is not None:
            try:
                song = SAN_ANDREAS_SONGS.get((self.station, self.mem.u32(self.stream_address)))
            except (OSError, RuntimeError, ValueError):
                return {}
            return {'artist': song[0], 'title': song[1]} if song else {}
        if self.track_address is None:
            return {}
        try:
            sequence, station, updated, label = TRACK_RECORD.unpack(
                self.mem.read(self.track_address, TRACK_RECORD.size)
            )
            age = (k32.GetTickCount() - updated) & 0xFFFFFFFF
            if (sequence & 1 or station != self.station or age >= 1500
                    or self.mem.u32(self.track_address) != sequence):
                return {}
            text = label.partition(b'\0')[0].decode('utf-8')
        except (OSError, RuntimeError, ValueError):
            return {}
        if self.mem.profile.id == 'gta_iv':
            prefix = 'ZiT! Spotted '
            if not text.lower().startswith(prefix.lower()):
                return {}
            artist, separator, title = text[len(prefix):].partition(': ')
            fields = [artist, title] if separator else []
        else:
            fields = text.replace('~n~', '\n').replace('~s~', '').splitlines()
        if len(fields) == 2:
            artist, title = (field.strip() for field in fields)
            if artist and title and '~' not in artist + title:
                return {'artist': artist, 'title': title}
        return {}

    def report(self):
        return {'supported': self.enabled, 'on': self.on, 'playing': self.playing, 'random': self.random_mode,
                'station': self.stations[self.station], 'reason': self.reason,
                'next_change_at': (time.time() + max(0., self.next_random_at - time.monotonic())
                                   if self.next_random_at is not None else None),
                'audio_guard': self.guard_address is not None,
                'invalid_streams_skipped': self.invalid_streams_skipped, **self.track()}

    def close(self):
        if self.enabled and self.mem.alive():
            self.mem.write(self.address + 12, bytes(4))
        self.on = self.playing = False
