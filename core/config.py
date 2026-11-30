"""Configuration and the persistent whole-broadcast schedule."""

import json
import math
import time
import uuid
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from core.files import StateStore, write_state, read_state
from games import ACTIVE_GAMES, ROOT


def load_parameters(path=ROOT / "parameters.json", reimport=False):
    path = Path(path).resolve()
    config_key = 'configuration:' + str(path).casefold()
    try:
        params = StateStore().read(config_key) if not reimport else None
    except FileNotFoundError:
        params = None
    if params is None:
        try:
            params = json.loads(path.read_text(encoding="utf-8-sig"))
        except FileNotFoundError as error:
            raise ValueError('Create a local parameters.json first; {"MODE": "dev"} is enough for development.') from error
    if not isinstance(params, dict):
        raise ValueError("parameters.json must contain an object.")
    for section in ("ROTATION", "DEV_SERVER", "OBS", 'SCHEDULE'):
        if not isinstance(params.get(section, {}), dict):
            raise ValueError(f"{section} must contain an object.")
    obs = params.get("OBS", {})
    for key, default, minimum, maximum in (("connect_timeout", 60, 1, 600), ("settle_seconds", 10, 0, 120)):
        value = obs.get(key, default)
        if type(value) not in (int, float) or not math.isfinite(value) or not minimum <= value <= maximum:
            raise ValueError(f"OBS.{key} must be between {minimum} and {maximum} seconds.")
    for section, default in (("OBS", 4455), ("DEV_SERVER", 5050)):
        value = params.get(section, {}).get("port", default)
        if type(value) is not int or not 1 <= value <= 65535:
            raise ValueError(f"{section}.port must be between 1 and 65535.")
    if not isinstance(obs.get("scenes", {}), dict):
        raise ValueError("OBS.scenes must map game IDs to scene names.")
    select_game(params)
    if not isinstance(params.get('SCHEDULE', {}).get('twitch_calendar', False), bool):
        raise ValueError('SCHEDULE.twitch_calendar must be true or false.')
    BroadcastSchedule.poster_duration(params)
    BroadcastSchedule.daily_times(params)
    StateStore().write(config_key, params)
    return params


def select_game(params):
    rotation = params.get("ROTATION", {})
    games = rotation.get("games", list(ACTIVE_GAMES))
    if not isinstance(games, list) or not games or any(not isinstance(g, str) or g not in ACTIVE_GAMES for g in games):
        raise ValueError(f"ROTATION.games must list available games: {', '.join(ACTIVE_GAMES)}.")
    if len(set(games)) != len(games):
        raise ValueError("ROTATION.games must not contain duplicates.")
    return games[0]


def twitch_settings(params):
    for key in ("CLIENT_ID", "CLIENT_SECRET", "TWITCH_CHANNEL", "TWITCH_BOT_LOGIN"):
        if not isinstance(params.get(key), str) or not params[key].strip():
            raise ValueError(f"parameters.json must include {key}.")
    for key in ("TWITCH_CHANNEL", "TWITCH_BOT_LOGIN"):
        value = params[key]
        if not value.isascii() or not value.replace("_", "").isalnum():
            raise ValueError(f"{key} must be a Twitch login without # or spaces.")
    if params["TWITCH_CHANNEL"].lower() != params["TWITCH_BOT_LOGIN"].lower():
        raise ValueError("TWITCH_BOT_LOGIN must match TWITCH_CHANNEL to manage stream metadata. Authorize as the broadcaster.")
    return params


class BroadcastSchedule:
    """A continuous queue of whole broadcasts; downtime shifts the cycle."""

    LIVE_SECONDS = BREAK_SECONDS = 7200
    DEFAULT_POSTER_MINUTES = 5
    ZONE = ZoneInfo('America/New_York')

    def __init__(self, params, mode='prod', game=None, now=None, path=None, *, resume_live=False):
        self.path = Path(path) if path else ROOT / 'runtime' / f'schedule-{mode}'
        self.games = params.get('ROTATION', {}).get('games', list(ACTIVE_GAMES))
        self.poster_seconds = self.poster_duration(params)
        self.open_time, self.cutoff_time = self.daily_times(params)
        select_game(params)
        now = time.time() if now is None else now
        try:
            self.data = read_state(self.path)
            if (self.data.get('game') not in self.games
                    or self.data.get('phase') not in ('live', 'break', 'overnight', 'preparing', 'starting', 'ending')
                    or type(self.data.get('deadline')) not in (int, float)
                    or not math.isfinite(self.data['deadline'])):
                raise ValueError('Invalid broadcast schedule')
        except FileNotFoundError:
            self.data = {'game': game or self.games[0], 'phase': 'break',
                         'deadline': now, 'slot_id': uuid.uuid4().hex}
        if game is not None and game != self.data['game']:
            self.data.update(game=game, slot_id=uuid.uuid4().hex)
        if self.data['phase'] == 'live':
            self.data['next_start_at'] = self.data['deadline'] + self.BREAK_SECONDS
        elif self.data['phase'] == 'ending':
            self.data['next_start_at'] = self.data.get(
                'session_ended_at', self.data['deadline'] - self.poster_seconds) + self.BREAK_SECONDS
        # No partially completed broadcasts survive an app restart.
        if resume_live and self.data['phase'] in ('live', 'starting', 'ending'):
            self.data.setdefault('broadcast_started_at', self.data.get('started_at', now))
            if self.data['phase'] != 'starting':
                self.set_next_start(self.data['next_start_at'])
            self.save()
        elif self.data['phase'] in ('live', 'preparing', 'starting', 'ending'):
            self.interrupt(now, 'Retrying the interrupted broadcast in full', wait=False)
        else:
            if self.data.get('reason'):
                self.data['deadline'] = now
            self.refresh(now)

    @classmethod
    def poster_duration(cls, params):
        minutes = params.get('SCHEDULE', {}).get('poster_minutes', cls.DEFAULT_POSTER_MINUTES)
        if type(minutes) not in (int, float) or not math.isfinite(minutes) or not 0 < minutes <= 60:
            raise ValueError('SCHEDULE.poster_minutes must be greater than 0 and at most 60.')
        return minutes * 60

    @staticmethod
    def daily_times(params):
        try:
            settings = params.get('SCHEDULE', {})
            opening, cutoff = (clock_time.fromisoformat(settings.get(key, default))
                               for key, default in (('start_time', '09:00'), ('cutoff_time', '00:00')))
            if opening == cutoff or opening.tzinfo or cutoff.tzinfo:
                raise ValueError
            return opening, cutoff
        except (ValueError, TypeError):
            raise ValueError('SCHEDULE.start_time and cutoff_time must be different local times (HH:MM).') from None

    def window(self, now):
        local = datetime.fromtimestamp(now, self.ZONE)
        day = local.date() - timedelta(days=local.time() < self.open_time)
        opening = datetime.combine(day, self.open_time, self.ZONE)
        cutoff = datetime.combine(day + timedelta(days=self.cutoff_time <= self.open_time),
                                  self.cutoff_time, self.ZONE)
        return opening, cutoff

    def allowed_start(self, now):
        opening, cutoff = self.window(now)
        return now if now < cutoff.timestamp() else (opening + timedelta(days=1)).timestamp()

    def set_next_start(self, earliest):
        # next_start_at is gameplay time; the broadcast begins one poster earlier.
        broadcast = earliest - self.poster_seconds
        allowed = self.allowed_start(broadcast)
        self.data['next_start_at'] = allowed + self.poster_seconds
        _, cutoff = self.window(self.data.get('broadcast_started_at', broadcast))
        self.data['final_stream'] = broadcast >= cutoff.timestamp()

    def save(self):
        self.data['updated'] = time.time()
        write_state(self.path, self.data)

    def refresh(self, now):
        if self.data['phase'] in ('live', 'starting', 'ending'):
            return
        self.data.pop('ending', None)
        self.data.pop('transition', None)
        earliest = self.allowed_start(max(now, self.data['deadline'] - self.poster_seconds)) + self.poster_seconds
        self.data.update(phase='overnight' if self.allowed_start(now) > now else 'break',
                         next_start_at=earliest, next_game=self.data['game'])
        self.save()

    def preparing(self, now):
        self.data.update(phase='preparing', deadline=now)
        self.save()

    def starting(self, now):
        if self.allowed_start(now) != now:
            self.data.update(phase='break', deadline=now)
            self.refresh(now)
            return False
        start = max(self.data['next_start_at'], now + self.poster_seconds)
        self.data.update(phase='starting', deadline=start, next_start_at=start, broadcast_started_at=now,
                         final_stream=False)
        self.data.pop('waiting_for_capture', None)
        self.save()
        return True

    def ending(self, now):
        self.data.update(phase='ending', deadline=now + self.poster_seconds,
                         session_ended_at=now, next_start_at=now + self.BREAK_SECONDS)
        self.set_next_start(now + self.BREAK_SECONDS)
        self.save()

    def start(self, now):
        if 'broadcast_started_at' not in self.data and self.allowed_start(now) != now:
            self.refresh(now)
            return False
        self.data.setdefault('broadcast_started_at', now)
        duration = self.data.get('resume_seconds', self.LIVE_SECONDS)
        self.data.update(phase='live', started_at=now, deadline=now + duration, session_seconds=duration,
                         next_game=self.games[(self.games.index(self.data['game']) + 1) % len(self.games)],
                         next_start_at=now + duration + self.BREAK_SECONDS)
        self.set_next_start(now + duration + self.BREAK_SECONDS)
        self.data.pop('resume_seconds', None)
        self.data.pop('retry_at', None)
        self.data.pop('reason', None)
        self.data.pop('waiting_for_capture', None)
        self.data.pop('ending', None)
        self.data.pop('transition', None)
        self.save()
        return True

    def retry(self, now, reason):
        """Pause the game clock and retry after a beat without repeating the countdown."""
        if 'broadcast_started_at' not in self.data and self.allowed_start(now) != now:
            self.interrupt(now, reason, wait=False)
            return False
        if self.data['phase'] == 'live':
            self.data['resume_seconds'] = max(0, self.data['deadline'] - now)
        self.data.update(phase='starting', next_start_at=now, deadline=now,
                         retry_at=now + 5, reason=reason, waiting_for_capture=False)
        self.data.pop('transition', None)
        self.data.pop('ending', None)
        self.save()

    def finish(self, now):
        end = self.data.pop('session_ended_at', now)
        self.data.pop('broadcast_started_at', None)
        self.data.update(game=self.data['next_game'], phase='break',
                         deadline=end + self.BREAK_SECONDS, slot_id=uuid.uuid4().hex)
        self.refresh(now)

    def interrupt(self, now, reason='Broadcast interrupted; retrying a full session', *, wait=True):
        self.data.pop('broadcast_started_at', None)
        self.data.update(phase='break', deadline=now + (self.BREAK_SECONDS if wait else 0),
                         reason=reason, slot_id=uuid.uuid4().hex)
        self.refresh(now)

    def request_start(self, now, game=None):
        if self.data['phase'] in ('live', 'starting', 'ending', 'preparing'):
            return
        if game is not None and game in self.games:
            self.data['game'] = game
        for key in ('resume_seconds', 'retry_at', 'waiting_for_capture'):
            self.data.pop(key, None)
        self.interrupt(now, 'Starting the requested broadcast', wait=False)

    def upcoming(self, now, count=8):
        game = self.data['next_game'] if self.data['phase'] in ('live', 'ending') else self.data['game']
        start = max(now, self.data['next_start_at'])
        result = []
        for offset in range(count):
            start = self.allowed_start(start - self.poster_seconds) + self.poster_seconds
            result.append({'key': f"{self.data['slot_id']}:{offset}", 'game': game, 'start': start})
            game = self.games[(self.games.index(game) + 1) % len(self.games)]
            start += self.LIVE_SECONDS + self.BREAK_SECONDS
        return result


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description='Import editable settings into the application SQLite database.')
    parser.add_argument('--import-file', type=Path, required=True)
    arguments = parser.parse_args()
    load_parameters(arguments.import_file, reimport=True)
    print('Settings imported into SQLite.')
