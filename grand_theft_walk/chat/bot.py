"""Chat command parsing, voting and walker status replies."""

import logging
import math
import threading
import time
from datetime import datetime
from pathlib import Path

from grand_theft_walk.core.config import BroadcastSchedule
from grand_theft_walk.core.files import read_state, write_state
from grand_theft_walk.core.formatting import duration_text
from grand_theft_walk.core.missions import CommandVoting
from grand_theft_walk.core.radio import RANDOM_INTERVAL_SECONDS
from grand_theft_walk.core.runtime import (
    DIRECTIONS,
    MAX_INPUT_AMOUNT,
    MOVEMENT_COMMANDS,
    UnsupportedCommandError,
    WalkerControl,
    chat_ready,
    cheat_options,
    command_supported,
    mission_distance,
    require_command,
)
from grand_theft_walk.games import get_game


HELP = {
    "walk": "!walk (!w) • Start walking.",
    "stop": "!stop (!s) • Stop walking.",
    "left": f"!left [1-{MAX_INPUT_AMOUNT}] (!l) • Turn left. Default: 1.",
    "right": f"!right [1-{MAX_INPUT_AMOUNT}] (!r) • Turn right. Default: 1.",
    "up": f"!up [1-{MAX_INPUT_AMOUNT}] (!u) • Look up. Default: 1.",
    "down": f"!down [1-{MAX_INPUT_AMOUNT}] (!d) • Look down. Default: 1.",
    "center": "!center • Level the view.",
    "forward": f"!forward [1-{MAX_INPUT_AMOUNT}] (!f) • Walk forward for N seconds. Default: 1.",
    "back": f"!back [1-{MAX_INPUT_AMOUNT}] (!b) • Walk backward for N seconds. Default: 1.",
    "drop": "!drop • Release a ledge (San Andreas).",
    "jump": "!jump (!j) • High jump. Must be on foot and grounded.",
    "respawn": "!respawn • 60-second respawn vote. !yes / !no; ties fail.",
    "radio": f"!radio [on|off|next|prev|random] • Random toggles {RANDOM_INTERVAL_SECONDS / 60:g}-min station changes. Next/prev keep the timer; on/off disable random.",
    "cheats": "!cheats • List environmental cheats. Use !cheats help <category> for options.",
    "explode": "!explode • Blow up as many as 5 cars within 100 meters while on foot.",
    "yes": "!yes • Vote yes.",
    "no": "!no • Vote no.",
    "mission": "!mission • Show the mission and distance.",
    "camera": "!camera [first|third] • Toggle or choose the view.",
    "help": "!help [command] • List commands or show usage.",
    "more": "!more • Alias for !help.",
    "info": "!info • Location, time, weather, mission, stream status and the current song when known.",
    "song": "!song • Show the current song or radio station.",
    "vote": "!vote [1|2|3] • Choose the next mission. Latest vote counts.",
}
ALIASES = {
    "w": "walk",
    "s": "stop",
    "l": "left",
    "r": "right",
    "u": "up",
    "d": "down",
    "f": "forward",
    "b": "back",
    "j": "jump",
}
logger = logging.getLogger(__name__)
ANNOUNCEMENT_INTERVAL = 20 * 60
STREAM_WARNING_SECONDS = 10 * 60
WATER_IDLE_VOTE_SECONDS = 120


def location_text(state):
    location = state.get("location") or {}
    parts = []
    if location.get("places"):
        parts.append(", ".join(location["places"]))
    clock = " ".join(filter(None, (location.get("date"), location.get("time"))))
    if clock:
        parts.append(clock)
    if location.get("weather"):
        parts.append(location["weather"])
    if location.get("heading"):
        parts.append(f"heading {location['heading']}")
    return " • ".join(parts)


def read_schedule(path):
    if path is None:
        return {}
    try:
        schedule = read_state(path)
    except (OSError, ValueError):
        return {}
    return schedule if isinstance(schedule, dict) and schedule.get('phase') else {}


def schedule_countdown(schedule, *, now=None):
    if schedule.get('phase'):
        phase = schedule['phase']
        if phase == 'preparing':
            return 'Preparing the broadcast'
        if phase == 'starting' and schedule.get('waiting_for_capture'):
            return f"Loading {get_game(schedule['game']).title}"
        game_handoff = phase == 'live' and not schedule.get('final_stream')
        deadline = schedule.get('deadline') if phase in ('live', 'ending') else schedule.get('next_start_at')
        if game_handoff:
            deadline = schedule.get('next_start_at', deadline)
        if type(deadline) not in (int, float) or not math.isfinite(deadline):
            return ''
        remaining = deadline - (time.time() if now is None else now)
        duration = duration_text(remaining if phase in ('starting', 'ending') else math.ceil(remaining / 60) * 60)
        if game_handoff:
            next_game = schedule.get('next_game')
            if not next_game:
                return ''
            text = f'{get_game(next_game).title} in {duration}'
            if later_game := schedule.get('later_game'):
                text += f' • Later: {get_game(later_game).title}'
            return text
        label = {'live': 'Closing countdown in', 'starting': 'Walking starts in',
                 'ending': 'Stream ends in'}.get(phase, 'Next stream in')
        text = f'{label} {duration}'
        if phase not in ('live', 'ending'):
            text += f" · {get_game(schedule['game']).title}"
        return text
    return ''


def mission_text(state):
    mission = state.get("missions", {}).get("active")
    if not mission:
        return "Mission: None active."
    return f"Mission: Travel to {mission['name']} • {mission_distance(state, mission)}"


def radio_song(radio):
    if radio.get("on") and radio.get("playing"):
        title, artist = radio.get("title"), radio.get("artist")
        if title and artist:
            return f"{artist} — {title}"
    return ""


def song_text(state):
    radio = state.get("radio") or {}
    if not radio.get("supported"):
        return "Radio is unavailable."
    if not radio.get("on"):
        return "The radio is off."
    station = radio.get("station")
    station_text = f"Station: {station}" if station else ""
    return " • ".join(filter(None, (radio_song(radio), station_text)))


def info_text(state, game, schedule, *, include_radio_station=False):
    parts = [f"Game: {game.title}"]
    radio = state.get("radio") or {}
    song = radio_song(radio)
    if song:
        parts.append(f"Now playing: {song}")
    elif include_radio_station and radio.get("on") and radio.get("playing") and radio.get("station"):
        parts.append(f"Radio: {radio['station']}")
    parts.append(location_text(state))
    if state.get("missions", {}).get("active"):
        parts.append(mission_text(state))
    parts.append(schedule_countdown(schedule))
    return " • ".join(filter(None, parts))


class ChatBot:
    def __init__(self, control=None, schedule_record=None):
        self.schedule_record = Path(schedule_record) if schedule_record is not None else None
        self.control = control if control is not None else WalkerControl()
        self.command_voting = CommandVoting(self._execute)
        self.session = None
        self.announced_session = None
        self.next_announcement_at = None
        self.announcement_index = 0
        self.warned_slot = None
        self.announced_midpoint = None
        self.announced_ending = None
        self.runtime_lock = threading.Lock()
        self.runtime_stop = threading.Event()
        self.runtime_thread = None
        self.event_lock = threading.Lock()
        self.seen_events = set()
        self.seen_respawn_proposal = None
        self.last_game_command = None
        self.water_session = None
        self.water_started = self.water_observed = self.water_dry_since = None
        self.water_seconds = 0.
        self.water_vote_sent = False
        state_dir = getattr(self.control, "state_dir", None)
        if isinstance(state_dir, (str, Path)):
            try:
                previous = read_state(Path(state_dir) / "state")
            except (OSError, ValueError):
                previous = {}
            missions = previous.get("missions", {})
            pending = (missions.get("active") or {}).get("arrival_event_id")
            self.seen_events = {event["id"] for event in missions.get("events", []) if event["id"] != pending}

    def ready_state(self):
        schedule = self._schedule()
        if schedule.get('phase') and schedule['phase'] != 'live':
            return None
        try:
            state = self.control.snapshot()
        except RuntimeError:
            return None
        return state if chat_ready(state) else None

    def poll_announcements(self, now=None):
        now = time.monotonic() if now is None else now
        with self.runtime_lock:
            warnings = self._schedule_warning()
            state = self.ready_state()
            if state is None:
                return warnings
            session = state.get("session", state.get("pid", "controller"))
            if self.session != session:
                self.session = session
                self.announcement_index = 0
                self.next_announcement_at = now + ANNOUNCEMENT_INTERVAL
                return [
                    "Grand Theft Walk is online!",
                    self._reply("help", []),
                    self._info_reply(state),
                    *warnings,
                ]
            if now < self.next_announcement_at:
                return warnings
            reply = (
                self._reply("help", [])
                if self.announcement_index == 0
                else self._info_reply(state)
            )
            self.announcement_index = (self.announcement_index + 1) % 2
            missed = int((now - self.next_announcement_at) // ANNOUNCEMENT_INTERVAL) + 1
            self.next_announcement_at += missed * ANNOUNCEMENT_INTERVAL
            return [*warnings, reply]

    def poll_events(self, *, include_announcements=True, wait_for_announcement=False, now=None):
        """Collect announcements, vote results, and new mission events for either transport."""
        with self.event_lock:
            messages = self.poll_announcements(now) if include_announcements else []
            messages.extend(self.command_voting.drain_events())
            state = self.ready_state()
            if state is None:
                self.water_observed = None
                return messages
            session = state.get("session", state.get("pid", "controller"))
            if wait_for_announcement and self.announced_session != session:
                return messages
            messages.extend(self._automatic_respawn_vote(state))
            messages.extend(self._water_vote(state, time.monotonic() if now is None else now))
            events = state.get("missions", {}).get("events", [])
            for event in events:
                if event["id"] not in self.seen_events:
                    messages.append(event["text"])
                    self.seen_events.add(event["id"])
            self.seen_events.intersection_update(event["id"] for event in events)
            return messages

    def start_runtime(self, send):
        if self.runtime_thread is not None:
            return

        def run():
            while not self.runtime_stop.is_set():
                try:
                    for message in self.poll_events():
                        send(message)
                    self.announced_session = self.session
                except (OSError, ValueError, RuntimeError):
                    logger.exception("Scheduled chat announcement failed")
                self.runtime_stop.wait(0.5)

        self.runtime_thread = threading.Thread(
            target=run, name="chat-announcements", daemon=True
        )
        self.runtime_thread.start()

    def close(self):
        self.runtime_stop.set()
        if self.runtime_thread is not None:
            self.runtime_thread.join(timeout=2)
        self.command_voting.close()

    async def process_chat_message(self, ctx, content):
        content = (content or "").strip()
        if not content.startswith("!"):
            return
        parts = content[1:].split()
        if not parts:
            return
        name = parts[0].lower()
        name = ALIASES.get(name, name)
        args = [arg.lower() for arg in parts[1:]]
        logger.debug("Chat command: !%s %s", name[:100], " ".join(args)[:200])
        if self.ready_state() is None:
            schedule = self._schedule()
            if schedule.get('phase') and schedule['phase'] != 'live':
                await ctx.send(schedule_countdown(schedule))
                return
            await ctx.send("Game loading; please wait.")
            return
        try:
            author = getattr(ctx, "author", None)
            viewer = getattr(author, "name", None) or getattr(author, "id", None)
            viewer = str(viewer) if viewer else ""
            reply = self._reply(name, args, viewer, activity=True)
        except UnsupportedCommandError as error:
            reply = str(error)
        except (OSError, ValueError, RuntimeError) as error:
            reply = str(error)
            logger.warning("!%s: %s", name[:100], reply)
            if name in MOVEMENT_COMMANDS:
                return
        if reply:
            await ctx.send(reply)

    def _note_command(self):
        with self.event_lock:
            self.last_game_command = time.monotonic()

    def _automatic_respawn_vote(self, state):
        proposal = state.get('respawn_vote')
        if not proposal or proposal['id'] == self.seen_respawn_proposal:
            return []
        reply = self._respawn_vote(None, state, proposal=proposal['id'])
        if reply is None:
            return []
        self.seen_respawn_proposal = proposal['id']
        return [f"{proposal['reason']} {reply}"]

    def _water_vote(self, state, now):
        session = state.get('session', state.get('pid', 'controller'))
        if session != self.water_session:
            self.water_session = session
            self.water_started = self.water_observed = self.water_dry_since = None
            self.water_seconds, self.water_vote_sent = 0., False
        game = state.get('game', getattr(getattr(self.control, 'game', None), 'id', None))
        if game not in ('san_andreas', 'gta_iv', 'gta_v') or not command_supported(state, 'respawn'):
            self.water_observed = None
            return []
        if not state.get('in_water'):
            if state.get('standing') and not state.get('in_air'):
                if self.water_dry_since is None:
                    self.water_dry_since = now
                elif now - self.water_dry_since >= 1:
                    self.water_started = None
                    self.water_seconds, self.water_vote_sent = 0., False
            self.water_observed = None
            return []
        self.water_dry_since = None
        previous, self.water_observed = self.water_observed, now
        if state.get('paused') or state.get('health', 100) <= 0 or state.get('in_vehicle'):
            return []
        if self.water_started is None:
            self.water_started = now
        if previous is not None and 0 <= now - previous <= 5:
            self.water_seconds += now - previous
        last_interaction = max(self.water_started, self.last_game_command or self.water_started)
        if (self.water_vote_sent or self.water_seconds < WATER_IDLE_VOTE_SECONDS
                or now - last_interaction < WATER_IDLE_VOTE_SECONDS):
            return []
        if self.command_voting.vote.active:
            if self.command_voting.vote.command == 'respawn':
                self.water_vote_sent = True
            return []
        reply = self._respawn_vote(None, state, water=True)
        if reply is None:
            return []
        self.water_vote_sent = True
        return ['Two minutes swimming without a game command. ' + reply]

    def _respawn_vote(self, viewer, state, *, water=False, proposal=None):
        session = state.get('session', state.get('pid', 'controller'))

        def apply_respawn(command, arguments):
            if water:
                current = self.control.snapshot()
                if not current.get('in_water'):
                    return 'Automatic respawn cancelled: player is back on land.'
            if proposal is not None:
                if self.control.request(command, arguments, expected_session=session,
                                        respawn_proposal=proposal) is None:
                    return 'Automatic respawn cancelled: the navigation problem cleared.'
            else:
                self.control.request(command, arguments, expected_session=session)
            return 'Respawn requested.'

        return self.command_voting.start('respawn', [], viewer, 'Respawn the player',
                                         execute=apply_respawn, duration=60,
                                         initial_yes=water or proposal is not None)

    def _reply(self, name, args, viewer="", *, activity=False):
        if name not in HELP:
            return
        state = self.control.snapshot()
        if name in {"help", "more"}:
            if args:
                target = args[0].lstrip("!")
                target = ALIASES.get(target, target)
                require_command(state, target)
                if activity and target in HELP:
                    self._note_command()
                return HELP.get(
                    target, f"Unknown command: !{target}. Type !help for commands."
                )
            if activity:
                self._note_command()
            available = " • ".join(
                f"!{command}" for command in HELP
                if command not in {"more", "vote", "yes", "no", "drop"}
                and command_supported(state, command)
            )
            return f"Commands: {available} • Type !help <cmd> for details."
        require_command(state, name)
        if name == "cheats":
            available = cheat_options(state)
            category = args[-1] if len(args) == 2 and args[0] == "help" else next(iter(args), "")
            options = available.get(category)
            if not options:
                return f"Cheats: {', '.join(available)} • Type !cheats help <category> for options."
            if len(args) != 2 or args[0] != category or args[1] not in options:
                description = {
                    "crowds": "Change pedestrian density. Normal restores the usual density.",
                    "weather": "Set the current weather.",
                    "time": "Set the clock once. Dawn is 06:00, noon 12:00, dusk 18:00, midnight 00:00.",
                    "traffic": "Change ambient vehicle spawning. Normal restores the usual density.",
                }[category]
                help_text = f"!cheats {category} <{'|'.join(options)}> • {description}"
                if "beach" in options:
                    help_text += " Elvis and beach toggle native themes. Beach also changes clothes, weather, and traffic."
                if "panic-off" in options:
                    help_text += " Panic starts pedestrian fights. Panic-off restores crowd behavior. Fights already underway may take time to end."
                elif "panic" in options:
                    help_text += " Panic starts pedestrian fights. Reload for a clean reset."
                return help_text
            self.control.request(name, args, expected_session=state.get("session"))
            if activity:
                self._note_command()
            return f"{category.capitalize()} change requested: {args[1]}."
        if name == "vote":
            if len(args) == 1 and args[0] in ("1", "2", "3"):
                if activity:
                    self._note_command()
                return self.control.vote(viewer, int(args[0]))
            return HELP[name]
        if name in DIRECTIONS:
            valid = not args or (
                len(args) == 1
                and args[0].isascii()
                and args[0].isdigit()
                and 1 <= int(args[0]) <= MAX_INPUT_AMOUNT
            )
        elif name == "camera":
            valid = args in ([], ["first"], ["third"])
        elif name == "radio":
            valid = len(args) == 1 and args[0] in ("on", "off", "next", "prev", "random")
        else:
            valid = not args
        if not valid:
            if name in MOVEMENT_COMMANDS:
                raise ValueError(HELP[name])
            return HELP[name]

        if activity:
            self._note_command()

        if name == "info":
            return self._info_reply(state)
        if name == "song":
            return song_text(state) if chat_ready(state) else "Game loading; please wait."
        if name == "mission":
            return mission_text(state)

        if name in {"yes", "no"}:
            return self.command_voting.cast(viewer, name)
        if name == "respawn":
            return self._respawn_vote(viewer, state)
        return self._execute(name, args)

    def _execute(self, name, args):
        settings = self.control.request(name, args)
        if name == "explode":
            return "Car explosion requested."
        if name in {"walk", "stop"}:
            return "Autowalk toggled"
        if name == "camera":
            perspective = "first" if settings["first_person"] else "third"
            return f"Camera: {perspective} person."
        if name == "radio":
            return "Radio change requested."

    def _schedule(self):
        return read_schedule(self.schedule_record)

    def _midpoint_announcement(self, schedule, now):
        slot = schedule.get('slot_id')
        if not slot or slot == self.announced_midpoint:
            return []
        midpoint = schedule.get('midpoint_remaining')
        if midpoint is None and 'session_seconds' in schedule:
            midpoint = schedule['session_seconds'] / 2
        starts_at = schedule.get('next_start_at')
        if midpoint is None or starts_at is None or not 0 < schedule['deadline'] - now <= midpoint:
            return []
        if starts_at <= now or not schedule.get('next_game'):
            return []

        if schedule.get('final_stream'):
            title = get_game(schedule['next_game']).title
            countdown_at = schedule.get('stream_end_at', schedule['deadline'])
            countdown = duration_text(math.ceil((countdown_at - now) / 60) * 60)
            zone = BroadcastSchedule.ZONE
            same_day = datetime.fromtimestamp(starts_at, zone).date() == datetime.fromtimestamp(now, zone).date()
            day = 'later today' if same_day else 'tomorrow'
            message = f'Stream ending in {countdown}.  Back {day} with {title}'
        else:
            message = schedule_countdown(schedule, now=now)
            if not message:
                return []
        if self.schedule_record is not None:
            record = self.schedule_record.with_name(self.schedule_record.name + '-chat-midpoint')
            try:
                previous = read_state(record)
            except FileNotFoundError:
                previous = {}
            if previous.get('slot_id') == slot:
                self.announced_midpoint = slot
                return []
            write_state(record, {'slot_id': slot})
        self.announced_midpoint = slot
        return [message]

    def _schedule_warning(self):
        schedule = self._schedule()
        if schedule.get('phase'):
            if schedule['phase'] == 'ending' and self.announced_ending != schedule.get('slot_id'):
                self.announced_ending = schedule.get('slot_id')
                from grand_theft_walk.streaming.obs import poster_message
                return [poster_message('ending', deadline=schedule['deadline'], next_game=schedule['next_game'],
                                       final_stream=schedule.get('final_stream', False))]
            if schedule['phase'] != 'live':
                return []
            now = time.time()
            remaining = schedule['deadline'] - now
            identity = schedule.get('slot_id')
            if schedule.get('ending') and self.announced_ending != identity:
                self.announced_ending = identity
                from grand_theft_walk.chat.twitch import offline_title
                return [offline_title(schedule.get('transition', schedule))]
            messages = self._midpoint_announcement(schedule, now)
            if (self.warned_slot != identity
                    and STREAM_WARNING_SECONDS - 60 < remaining <= STREAM_WARNING_SECONDS):
                self.warned_slot = identity
                if not schedule.get('final_stream'):
                    title = get_game(schedule['next_game']).title
                    return [*messages, f'Switching to {title} in 10 minutes!']
                from grand_theft_walk.streaming.obs import break_message
                return [*messages, 'The closing countdown starts in 10 minutes!  ' + break_message(
                    schedule['next_game'], schedule.get('final_stream', False))]
            return messages
        return []

    def _info_reply(self, state=None):
        state = self.control.snapshot() if state is None else state
        if not chat_ready(state):
            return "Game loading; please wait."
        game = getattr(self.control, "game", get_game())
        return f"{info_text(state, game, self._schedule())} • Type !help for commands"
