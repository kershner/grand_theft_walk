"""Configuration and the persistent whole-broadcast schedule."""

import json
import math
import random
import time
import uuid
from datetime import date, datetime, time as clock_time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from grand_theft_walk.core.files import StateStore, write_state, read_state
from grand_theft_walk.games import ACTIVE_GAMES, CLASSIC_GAMES, GAMES, ROOT


from grand_theft_walk.paths import local_config_file


def resolve_parameters_path(path=None):
    if path is None:
        return local_config_file("parameters.json")
    path = Path(path).resolve()
    if path == ROOT / "parameters.json" and not path.exists():
        return local_config_file("parameters.json")
    return path


def load_parameters(path=None, reimport=False):
    path = resolve_parameters_path(path)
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


def select_game(params, available=ACTIVE_GAMES):
    rotation = params.get("ROTATION", {})
    games = rotation.get("games", list(CLASSIC_GAMES))
    if not isinstance(games, list) or not games or any(not isinstance(g, str) or g not in available for g in games):
        raise ValueError(f"ROTATION.games must list available games: {', '.join(available)}.")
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
    """Persist the game rotation and progress through a daily broadcast."""

    LIVE_SECONDS = 7200
    BLOCKS_PER_DAY = 7
    DEFAULT_POSTER_MINUTES = 3
    ZONE = ZoneInfo('America/New_York')

    def __init__(self, params, mode='prod', game=None, now=None, path=None, *, resume_live=False):
        self.path = Path(path) if path else ROOT / 'runtime' / f'schedule-{mode}'
        self.games = params.get('ROTATION', {}).get('games', list(CLASSIC_GAMES))
        self.poster_seconds = self.poster_duration(params)
        self.open_time, self.cutoff_time = self.daily_times(params)
        select_game(params, GAMES if mode == 'dev' else ACTIVE_GAMES)
        now = time.time() if now is None else now
        try:
            self.data = read_state(self.path)
            if (self.data.get('game') not in GAMES
                    or self.data.get('phase') not in ('live', 'break', 'overnight', 'preparing', 'starting', 'ending')
                    or type(self.data.get('deadline')) not in (int, float)
                    or not math.isfinite(self.data['deadline'])):
                raise ValueError('Invalid broadcast schedule')
        except FileNotFoundError:
            self.data = {'phase': 'break', 'deadline': now, 'slot_id': uuid.uuid4().hex}
        if 'blocks_completed' not in self.data:
            # Old records scheduled a separate stream for each game.
            self.data['blocks_completed'] = 0
            if self.data['phase'] == 'ending' and self.data.get('final_stream'):
                self.data['blocks_completed'] = self.BLOCKS_PER_DAY - 1
            if self.data['phase'] in ('break', 'overnight'):
                self.data['deadline'] = now
        if ('lineup' not in self.data and 'game' in self.data and
                ('broadcast_started_at' in self.data or self.data['phase'] in ('live', 'preparing', 'starting', 'ending'))):
            # Keep the order for a broadcast already saved by the previous scheduler.
            anchor = self.data.get('broadcast_started_at', self.data.get('started_at', now))
            order = list(self.games)
            current = self.data['game']
            if current not in order:
                order.append(current)
            offset = (order.index(current) - self.data['blocks_completed']) % len(order)
            day = self.window(anchor)[0].date()
            self.data['lineup'] = {'date': day.isoformat(), 'games': order[offset:] + order[:offset], 'priority': []}
        if resume_live and self.data['phase'] in ('live', 'starting', 'ending'):
            self.data.setdefault('broadcast_started_at', self.data.get('started_at', now))
            if self.data['phase'] == 'ending' and not self.is_final_block:
                self.advance(self.data.get('session_ended_at', now))
            elif self.data['phase'] != 'starting':
                end = self.data['deadline'] if self.data['phase'] == 'live' else self.data['deadline'] - self.poster_seconds
                self.set_next_start(end)
            self.save()
        elif self.data['phase'] in ('live', 'preparing', 'starting', 'ending'):
            if self.data['phase'] == 'ending' and self.is_final_block:
                self.finish(now)
            else:
                self.interrupt(now, 'Retrying the interrupted game in full', game)
        else:
            self.refresh(now, game)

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

    def can_start_now(self, now):
        return bool(self.data.get('force_start')) or self.allowed_start(now) == now

    @property
    def is_final_block(self):
        return self.data['blocks_completed'] == self.BLOCKS_PER_DAY - 1

    def daily_lineup(self, day, previous, completed=0):
        day = day.isoformat()
        priority = []
        previous_game = None
        if previous is not None:
            carry = self.cycle_tail(previous, completed)
            priority = [game for game in carry if game in self.games]
            previous_game = (self.lineup_game(previous, completed - 1) if completed
                             else previous.get('previous_game'))
        order = [game for game in self.games if game not in priority]
        # A calendar preview and the eventual saved lineup must agree.
        random.Random(day).shuffle(order)
        if not priority and len(order) > 1 and order[0] == previous_game:
            order[0], order[1] = order[1], order[0]
        return {'date': day, 'games': priority + order, 'priority': priority, 'previous_game': previous_game}

    @staticmethod
    def cycle_tail(lineup, completed):
        # The priority prefix finishes a cycle that began on an earlier day.
        # Full cycles start just after that prefix, even as the order wraps.
        order = lineup['games']
        remaining = (len(lineup['priority']) - completed) % len(order)
        start = completed % len(order)
        return (order + order)[start:start + remaining]

    @staticmethod
    def lineup_game(lineup, block):
        return lineup['games'][block % len(lineup['games'])]

    def upcoming_game(self, block):
        lineup = self.data['lineup']
        if block >= self.BLOCKS_PER_DAY:
            tomorrow = date.fromisoformat(lineup['date']) + timedelta(days=1)
            lineup = self.daily_lineup(tomorrow, lineup, self.BLOCKS_PER_DAY)
            block -= self.BLOCKS_PER_DAY
        return self.lineup_game(lineup, block)

    def next_opening(self):
        tomorrow = date.fromisoformat(self.data['lineup']['date']) + timedelta(days=1)
        return datetime.combine(tomorrow, self.open_time, self.ZONE).timestamp()

    def set_next_start(self, gameplay_end):
        next_poster = gameplay_end
        if self.is_final_block:
            stream_end = gameplay_end + self.poster_seconds
            self.data['stream_end_at'] = stream_end
            next_poster = max(stream_end, self.next_opening())
        else:
            self.data.pop('stream_end_at', None)
        block = self.data['blocks_completed']
        self.data.update(next_start_at=next_poster + self.poster_seconds, next_game=self.upcoming_game(block + 1),
                         later_game=self.upcoming_game(block + 2),
                         final_stream=self.is_final_block)

    def save(self):
        self.data['updated'] = time.time()
        write_state(self.path, self.data)

    @property
    def opening_seconds(self):
        return 0 if self.data.get('skip_countdown') else self.poster_seconds

    def opening_deadline(self, now):
        return max(self.data['next_start_at'], now + self.opening_seconds)

    def refresh(self, now, game=None):
        if self.data['phase'] in ('live', 'starting', 'ending'):
            return
        self.data.pop('ending', None)
        self.data.pop('transition', None)
        opening = self.opening_seconds
        earliest = max(now, self.data['deadline'])
        if not self.data.get('force_start'):
            earliest = self.allowed_start(earliest)
        completed = 0
        if 'broadcast_started_at' in self.data and earliest >= self.next_opening():
            self.data.pop('broadcast_started_at')
            completed = self.data['blocks_completed']
            self.data['blocks_completed'] = 0
        lineup = self.data.get('lineup')
        day = self.window(earliest)[0].date()
        if ('broadcast_started_at' not in self.data and
                (lineup is None or lineup['date'] != day.isoformat() or set(lineup['games']) != set(self.games))):
            lineup = self.data['lineup'] = self.daily_lineup(day, lineup, completed)
        block = self.data['blocks_completed']
        if game in self.games and game not in lineup['games']:
            # An explicit selection can add a newly configured game to today's
            # saved lineup without rebuilding the rest of the rotation.
            order = lineup['games']
            slot = block % (len(order) + 1)
            order.insert(slot, game)
            if slot < len(lineup['priority']):
                lineup['priority'].insert(slot, game)
            self.data['slot_id'] = uuid.uuid4().hex
        if game in lineup['games'] and game != self.lineup_game(lineup, block):
            order = lineup['games']
            slot, requested = block % len(order), order.index(game)
            remaining = len(self.cycle_tail(lineup, block)) or len(order)
            previous_game = self.lineup_game(lineup, block - 1) if block else lineup.get('previous_game')
            if (requested - slot) % len(order) < remaining and game != previous_game:
                order[slot], order[requested] = order[requested], order[slot]
                lineup['priority'] = order[:len(lineup['priority'])]
                self.data['slot_id'] = uuid.uuid4().hex
        game = self.lineup_game(lineup, block)
        self.data.update(phase='overnight' if earliest > now else 'break',
                         game=game, next_start_at=earliest + opening, next_game=game)
        self.save()

    def preparing(self, now):
        self.data.update(phase='preparing', deadline=now)
        self.save()

    def starting(self, now):
        if self.data['phase'] != 'starting' and not self.can_start_now(now):
            self.data.update(phase='break', deadline=now)
            self.refresh(now)
            return False
        start = self.opening_deadline(now)
        self.data.setdefault('broadcast_started_at', now)
        self.data.update(phase='starting', deadline=start, next_start_at=start, final_stream=self.is_final_block)
        self.data.pop('waiting_for_capture', None)
        self.save()
        return True

    def advance(self, now):
        if self.is_final_block:
            self.data.update(phase='ending', deadline=now + self.poster_seconds)
            self.set_next_start(now)
        else:
            start = now + self.poster_seconds
            block = self.data['blocks_completed'] + 1
            self.data.update(phase='starting', game=self.upcoming_game(block),
                             next_game=self.upcoming_game(block + 1), later_game=self.upcoming_game(block + 2),
                             deadline=start, next_start_at=start, slot_id=uuid.uuid4().hex,
                             blocks_completed=block)
            self.data['final_stream'] = self.is_final_block
        self.save()

    def start(self, now):
        if 'broadcast_started_at' not in self.data and not self.can_start_now(now):
            self.refresh(now)
            return False
        self.data.setdefault('broadcast_started_at', now)
        duration = self.data.get('resume_seconds', self.LIVE_SECONDS)
        if 'resume_seconds' not in self.data or 'midpoint_remaining' not in self.data:
            self.data['midpoint_remaining'] = self.LIVE_SECONDS / 2
        self.data.update(phase='live', started_at=now, deadline=now + duration, session_seconds=duration)
        self.set_next_start(now + duration)
        self.data.pop('resume_seconds', None)
        self.data.pop('retry_at', None)
        self.data.pop('reason', None)
        self.data.pop('waiting_for_capture', None)
        self.data.pop('ending', None)
        self.data.pop('transition', None)
        self.data.pop('skip_countdown', None)
        self.data.pop('force_start', None)
        self.save()
        return True

    def retry(self, now, reason):
        """Pause live gameplay or keep the countdown running during a retry."""
        if 'broadcast_started_at' not in self.data and not self.can_start_now(now):
            self.interrupt(now, reason)
            return False
        if self.data['phase'] == 'live':
            self.data['resume_seconds'] = max(0, self.data['deadline'] - now)
        start = max(now, self.data['next_start_at']) if self.data['phase'] == 'starting' else now
        self.data.update(phase='starting', next_start_at=start, deadline=start,
                         retry_at=now + 5, reason=reason, waiting_for_capture=False)
        self.data.pop('transition', None)
        self.data.pop('ending', None)
        self.save()

    def finish(self, now):
        self.data.pop('force_start', None)
        opening = self.next_opening()
        day = self.window(self.allowed_start(max(now, opening)))[0].date()
        lineup = self.daily_lineup(day, self.data['lineup'], self.BLOCKS_PER_DAY)
        self.data.pop('broadcast_started_at', None)
        self.data.update(phase='overnight', blocks_completed=0, deadline=opening, lineup=lineup,
                         slot_id=uuid.uuid4().hex)
        self.refresh(now)

    def interrupt(self, now, reason='Broadcast interrupted; retrying a full game', game=None):
        deadline = (max(now, self.data['deadline'])
                    if self.data['phase'] == 'overnight' and not self.data.get('force_start') else now)
        self.data.update(phase='break', deadline=deadline, reason=reason, slot_id=uuid.uuid4().hex)
        self.refresh(now, game)

    def request_start(self, now, game=None, *, skip_countdown=False, force_start=False):
        skip_countdown = skip_countdown or force_start
        if self.data['phase'] == 'starting':
            if (skip_countdown and game in (None, self.data['game'])
                    and now < self.data['next_start_at']):
                self.data.update(skip_countdown=True, next_start_at=now, deadline=now)
                self.save()
            return
        if self.data['phase'] in ('live', 'ending', 'preparing'):
            return
        for key in ('resume_seconds', 'retry_at', 'waiting_for_capture'):
            self.data.pop(key, None)
        if skip_countdown:
            self.data['skip_countdown'] = True
        if force_start:
            self.data['force_start'] = True
        self.interrupt(now, 'Starting the requested broadcast', game)

    def upcoming(self, now, count=8):
        in_game = self.data['phase'] in ('live', 'ending')
        start = max(now, self.data['next_start_at'])
        block = self.data['blocks_completed'] + int(in_game)
        lineup = self.data['lineup']
        day = date.fromisoformat(lineup['date'])
        result = []
        for _ in range(count):
            if block == self.BLOCKS_PER_DAY:
                day += timedelta(days=1)
                lineup = self.daily_lineup(day, lineup, self.BLOCKS_PER_DAY)
                block = 0
            result.append({'key': f'{day}:{block}', 'game': self.lineup_game(lineup, block), 'start': start})
            block += 1
            start += self.LIVE_SECONDS + self.poster_seconds
            if block == self.BLOCKS_PER_DAY:
                opening = datetime.combine(day + timedelta(days=1), self.open_time, self.ZONE)
                start = max(start + self.poster_seconds, opening.timestamp() + self.poster_seconds)
        return result


if __name__ == '__main__':
    import argparse

    parser = argparse.ArgumentParser(description='Import editable settings into the application SQLite database.')
    parser.add_argument('--import-file', type=Path, required=True)
    arguments = parser.parse_args()
    load_parameters(arguments.import_file, reimport=True)
    print('Settings imported into SQLite.')
