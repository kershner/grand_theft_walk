"""Song credits for time ranges in checksum-matched classic radio streams."""

import json

from grand_theft_walk.core.files import sha256


STATION_FILES = {
    'gta_iii': ('HEAD.wav', 'CLASS.wav', 'KJAH.wav', 'RISE.wav', 'LIPS.wav',
                'GAME.wav', 'MSX.wav', 'FLASH.wav', 'CHAT.wav'),
    'vice_city': ('WILD.adf', 'FLASH.adf', 'KCHAT.adf', 'FEVER.adf', 'VROCK.adf',
                  'VCPR.adf', 'ESPANT.adf', 'EMOTION.adf', 'WAVE.adf'),
}


def load_cues(profile):
    path = profile.state_dir / 'radio-cues.json'
    try:
        entries = json.loads(path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}
    if not isinstance(entries, dict):
        raise ValueError('Radio cues must be keyed by station filename.')

    result = {}
    for station, filename in enumerate(STATION_FILES[profile.id]):
        entry = entries.get(filename)
        if entry is None:
            continue
        cues = entry['songs']
        expected = entry['sha256']
        if not cues or not isinstance(expected, str) or len(expected) != 64:
            continue
        if sha256(profile.install_dir / 'audio' / filename) != expected:
            continue
        previous_end = 0
        for cue in cues:
            start, end = cue['start_ms'], cue['end_ms']
            if type(start) is not int or type(end) is not int or not previous_end <= start < end:
                raise ValueError(f'Invalid or overlapping song times in {filename}.')
            if not all(isinstance(cue[key], str) and cue[key].strip() for key in ('artist', 'title')):
                raise ValueError(f'Missing song credits in {filename}.')
            previous_end = end
        result[station] = cues
    return result


def song_at(cues, station, milliseconds):
    for cue in cues.get(station, ()):
        if cue['start_ms'] <= milliseconds < cue['end_ms']:
            return {'artist': cue['artist'].strip(), 'title': cue['title'].strip()}
    return {}
