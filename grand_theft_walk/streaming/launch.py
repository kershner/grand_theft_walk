"""Start OBS, rotating games, and Twitch chat (or the local dev chat server)."""

import argparse
import ctypes
from ctypes import wintypes
import json
import logging
import math
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import obsws_python
import psutil

from grand_theft_walk.core.config import BroadcastSchedule, load_parameters, resolve_parameters_path, select_game, twitch_settings
from grand_theft_walk.core.files import StateStore, write_state, read_state, state_exists, delete_state
from grand_theft_walk.core.runtime import WalkerControl, chat_ready, configure_logging, disable_console_quick_edit
from grand_theft_walk.games import ACTIVE_GAMES, CLASSIC_GAMES, GAMES, ROOT, get_game
from grand_theft_walk.streaming.obs import POSTER_FADE_SECONDS, POSTER_MUSIC_FADE_FILTER, configure_backgrounds, poster_scene, poster_message


logger = logging.getLogger(__name__)


def show_console():
    kernel = ctypes.windll.kernel32
    kernel.GetConsoleWindow.restype = ctypes.c_void_p
    window = kernel.GetConsoleWindow()
    if not window and kernel.AllocConsole():
        sys.stdin = open('CONIN$', 'r', encoding='utf-8')
        sys.stdout = sys.stderr = open('CONOUT$', 'w', encoding='utf-8', buffering=1)
        for handler in logging.getLogger().handlers:
            if type(handler) is logging.StreamHandler:
                handler.setStream(sys.stderr)
        window = kernel.GetConsoleWindow()
    if window:
        disable_console_quick_edit()
        kernel.SetConsoleTitleW('Grand Theft Walk')
        ctypes.windll.user32.ShowWindow(ctypes.c_void_p(window), 9)
        ctypes.windll.user32.SetForegroundWindow(ctypes.c_void_p(window))


def wait_for_chat(processes, ready_record, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if any(child.poll() is not None for child in processes):
            raise RuntimeError("Game or chat exited during startup; check its log.")
        if state_exists(ready_record):
            return
        time.sleep(0.5)
    raise RuntimeError("Chat did not connect within 60 seconds; check configuration and network access.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parameters", type=Path)
    parser.add_argument("--mode", choices=("dev", "prod", "twitch"))
    parser.add_argument("--game", choices=GAMES, help="Choose the first game in the rotation")
    parser.add_argument("--start-now", action="store_true", help="Request the opening countdown as soon as the schedule allows")
    parser.add_argument("--skip-countdown", action="store_true", help="Request a launch without the opening countdown")
    parser.add_argument("--force-start", action="store_true", help="Start outside the schedule window and skip the opening countdown")
    parser.add_argument("--dry-run", action="store_true", help="Show selection without starting apps or accessing Twitch")
    parser.add_argument("--elevated", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    args.parameters = resolve_parameters_path(args.parameters)
    params = load_parameters(args.parameters, reimport=True)
    mode = args.mode or params.get("MODE", "dev")
    mode = "prod" if mode == "twitch" else mode
    if mode not in ("dev", "prod"):
        raise ValueError("MODE must be dev or prod.")
    if mode == "prod" and args.game is not None and args.game not in ACTIVE_GAMES:
        parser.error(f"{args.game} is currently available in dev mode.")
    timeout = params.get("STARTUP_TIMEOUT", 600)
    if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or not 10 <= timeout <= 600:
        raise ValueError("STARTUP_TIMEOUT must be between 10 and 600 seconds.")
    game = args.game or select_game(params)
    if args.game is None:
        try:
            game = read_state(ROOT / 'runtime' / f'schedule-{mode}')['game']
        except FileNotFoundError:
            pass
    if args.dry_run:
        print(json.dumps({"mode": mode, "game": game, "title": get_game(game).title,
                          "parameters": str(args.parameters)}, indent=2))
        return
    from grand_theft_walk.core.winmemory import process_mutex
    with process_mutex('Local\\GrandTheftWalkManager', '', existing_ok=True) as available:
        if not available:
            write_state(ROOT / 'runtime/launch-request',
                        {'mode': mode, 'game': args.game, 'skip_countdown': args.skip_countdown,
                         'force_start': args.force_start})
            print('Grand Theft Walk is already running; showing its console and requesting startup.')
            return
    if mode == 'prod':
        from grand_theft_walk.chat.oauth import OAuthTokens, authorize

        twitch_settings(params)
        try:
            StateStore().read(OAuthTokens(params).key)
        except FileNotFoundError:
            print('Sign in to Twitch once to finish setting up the fresh database.')
            authorize(params)
    # Elevate once to control games; their processes survive supervisor shutdown.
    if not ctypes.windll.shell32.IsUserAnAdmin():
        if args.elevated:
            raise RuntimeError("Administrator access was not granted.")
        from grand_theft_walk.core.winmemory import elevate

        command = ["-B", "-m", "grand_theft_walk.streaming.launch", "--parameters", str(args.parameters),
                   "--mode", mode, "--elevated"]
        if args.game is not None:
            command += ['--game', game]
        if args.start_now:
            command.append('--start-now')
        if args.skip_countdown:
            command.append('--skip-countdown')
        if args.force_start:
            command.append('--force-start')
        elevate(command, ROOT)
        return
    show_console()
    configure_logging(ROOT / "runtime", log_name="stream")
    run_session(params, args.parameters, args.game, mode, start_now=args.start_now,
                skip_countdown=args.skip_countdown, force_start=args.force_start)


class ManagedGames:
    """Reuse running games and controllers; never put a game in a kill-on-close job."""

    def __init__(self, params):
        self.params = params
        self.active = None
        self.loading = None

    def prepare(self, game):
        """Start or poll the game while the poster countdown stays on air."""
        from grand_theft_walk.core.manager import session_command
        from grand_theft_walk.core.winmemory import game_pids

        if self.active is not None and self.active.game.id != game:
            self.close()
        loading = self.loading
        control = loading[0] if loading else WalkerControl(game=game)
        try:
            state = control.snapshot()
        except RuntimeError:
            state = {}
        if chat_ready(state):
            self.loading = None
            self.active = control
            self.walking(False)
            try:
                self.focus(state.get('pid'))
            except RuntimeError:
                if game not in ('gta_iii', 'gta_v', 'gta_iv') or not state.get('pid') or not state.get('background_control'):
                    raise
                logger.info('%s is ready with background input.', get_game(game).title)
            return True
        if state.get('controller') == 'running':
            return False
        if loading is None:
            timeout = self.params.get('STARTUP_TIMEOUT', 600)
            if list(game_pids(game)):
                command = [sys.executable, '-B', '-m', 'grand_theft_walk.core.session', '--game', game, 'run']
                directory = ROOT
            else:
                command, directory = session_command(game)
                command = [*command, '--allow-other-games', '--wait-to-walk', '--timeout', str(timeout)]
            # These processes intentionally survive supervisor shutdown.
            child = subprocess.Popen(command, cwd=directory)
            # Classic launchers have up to 30 seconds to find their process
            # and up to 10 to close it after a failed startup.
            self.loading = control, child, time.monotonic() + timeout + 45
        else:
            _, child, deadline = loading
            if child.poll() is not None:
                self.loading = None
                raise RuntimeError(f'Game launcher exited during startup (code {child.returncode}).')
            if time.monotonic() >= deadline:
                self.loading = None
                raise RuntimeError('Game did not become ready before STARTUP_TIMEOUT.')
        return False

    @staticmethod
    def focus(pid):
        if not pid:
            raise RuntimeError('The controller did not report a game process.')
        user32 = ctypes.windll.user32
        user32.GetForegroundWindow.restype = ctypes.c_void_p
        owner = ctypes.c_ulong()
        foreground = user32.GetForegroundWindow()
        if foreground:
            user32.GetWindowThreadProcessId(ctypes.c_void_p(foreground), ctypes.byref(owner))
        if owner.value == pid:
            return
        windows = []
        callback_type = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)

        @callback_type
        def visit(window, _):
            owner = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(ctypes.c_void_p(window), ctypes.byref(owner))
            if owner.value == pid and user32.IsWindowVisible(ctypes.c_void_p(window)):
                windows.append(window)
            return True

        user32.EnumWindows(visit, 0)
        if not windows:
            raise RuntimeError('No visible game window was found.')
        user32.ShowWindow(ctypes.c_void_p(windows[0]), 9)
        if not user32.SetForegroundWindow(ctypes.c_void_p(windows[0])):
            raise RuntimeError('Windows could not activate the scheduled game window.')

    def walking(self, enabled):
        if self.active is not None:
            path = self.active.state_dir / 'control'
            settings = read_state(path)
            write_state(path, dict(settings, walking=enabled))

    def close(self):
        """Close this game at its scheduled session end, as requested by the user."""
        if self.active is None:
            return
        control = self.active
        pid = control.snapshot()['pid']
        process = psutil.Process(pid)
        if Path(process.exe()) != control.game.install_dir / control.game.executable:
            raise RuntimeError('The scheduled game process has changed; refusing to close it.')
        path = control.state_dir / 'control'
        write_state(path, dict(read_state(path), walking=False, quit=True))
        # Let the controller release inputs and save before closing this game.
        time.sleep(1)
        try:
            process.terminate()
            process.wait(timeout=10)
        except psutil.NoSuchProcess:
            pass
        self.active = None


def poll_live_game(control, now, unavailable_since=None):
    """Keep the session during a brief in-game suspension."""
    try:
        state = control.snapshot()
        if chat_ready(state):
            if unavailable_since is not None:
                logger.info('Controller reconnected; keeping the original stream deadline.')
            return state, None
        if state.get('startup_ready') and state.get('gameplay_suspended'):
            if unavailable_since is None:
                unavailable_since = now
            if now - unavailable_since < 60:
                return state, unavailable_since
    except RuntimeError:
        state = {}
    raise RuntimeError('The game controller is unavailable; retrying after a beat')


def recover_session(schedule, games, obs, reason, now):
    try:
        games.walking(False)
    except (RuntimeError, FileNotFoundError):
        pass
    if schedule.retry(now, reason) is False:
        return
    if obs is not None:
        try:
            if obs.client is None:
                obs.connect()
            obs.show_poster(schedule.data['game'], 'starting', schedule.data['next_start_at'])
            obs.start_stream()
        except Exception:
            # A timed-out request can leave an unread reply on this socket.
            obs.disconnect()
            logger.error('Waiting for OBS to reconnect; session time is preserved.')


def run_session(params, parameters_path, game, mode='prod', *, start_now=False, skip_countdown=False,
                force_start=False):
    """Keep OBS and chat running across the day's game changes."""
    from grand_theft_walk.chat.oauth import OAuthTokens
    from grand_theft_walk.chat.twitch import StreamMetadata, TwitchSchedule, offline_title
    from grand_theft_walk.core.winmemory import process_mutex
    from grand_theft_walk.streaming.social import DailySocialPost

    with process_mutex('Local\\GrandTheftWalkManager', 'A managed session is already running.'):
        dev_game = game if mode == 'dev' and game is not None and game not in CLASSIC_GAMES else None
        schedule_name = f'{mode}-{dev_game}' if dev_game else mode
        schedule_path = ROOT / 'runtime' / f'schedule-{schedule_name}'
        if dev_game:
            params = dict(params, ROTATION={'games': [dev_game]})
        try:
            previous = read_state(schedule_path)
            resume_live = (mode == 'prod' and previous['phase'] in ('live', 'starting', 'ending')
                           and previous.get('obs_managed')
                           and (previous['phase'] != 'live' or previous['deadline'] > time.time())
                           and game in (None, previous['game']))
        except (OSError, ValueError, KeyError, RuntimeError):
            resume_live = False
        schedule = BroadcastSchedule(params, mode, game, path=schedule_path, resume_live=resume_live)
        if start_now or skip_countdown or force_start:
            schedule.request_start(time.time(), game, skip_countdown=skip_countdown, force_start=force_start)
            if game is not None and schedule.data['game'] != game:
                raise RuntimeError(f"The saved rotation cannot start with {get_game(game).title} in the current slot.")
        games = ManagedGames(params)
        obs, sync, metadata = None, None, None
        social = None
        services = []
        worker = ThreadPoolExecutor(max_workers=2, thread_name_prefix='twitch-sync')
        future, published, retry_at = None, None, 0
        live_started = None
        controller_unavailable_since = None
        service_retry_at = {}
        poweroff = False
        game_prepared = game_visible = False
        closing_visible = False
        fade_end = None

        def publish_offline(game, earliest, *, ending=False):
            start = earliest
            target = dict(schedule.data, game=game, next_start_at=start, ending=ending,
                          phase='break')
            target.pop('transition', None)
            schedule.data['transition'] = target
            schedule.save()
            return worker.submit(metadata.update, {}, schedule=target) if metadata is not None else None

        try:
            if mode == 'prod':
                twitch_settings(params)
                tokens = OAuthTokens(params)
                tokens.ensure_fresh()
                sync = TwitchSchedule(params, tokens) if params.get('SCHEDULE', {}).get('twitch_calendar', False) else None
                obs = OBS(dict(params.get('OBS', {}), scheduled=True,
                               recover_owned=schedule.data.get('obs_managed', False)),
                          audio_mute_record=ROOT / 'runtime' / f'obs-game-audio-{mode}')
                obs.prepare(schedule.data['game'])
                if resume_live and obs.started_stream:
                    if schedule.data['phase'] == 'live':
                        games.active = WalkerControl(game=schedule.data['game'])
                        live_started = time.monotonic() - max(0, time.time() - schedule.data['started_at'])
                    elif schedule.data['phase'] == 'starting':
                        obs.show_poster(schedule.data['game'], 'starting', schedule.data['next_start_at'])
                elif obs.started_stream:
                    obs.stop_stream()
                    schedule.data['obs_managed'] = False
                    schedule.interrupt(time.time(), 'Retrying the interrupted game in full')
                elif resume_live:
                    if schedule.data['phase'] == 'ending':
                        schedule.finish(time.time())
                    else:
                        schedule.interrupt(time.time(), 'Retrying the interrupted game in full')
                    if force_start:
                        schedule.request_start(time.time(), game, force_start=True)
                metadata = StreamMetadata(params, tokens, schedule.data['game'], schedule.path)
                social = DailySocialPost(metadata, worker)
                schedule.data['twitch_sync_key'] = sync.key if sync else None
                schedule.save()
            dev = params.get('DEV_SERVER', {})
            ui_ready = ROOT / 'runtime' / f'schedule-ui-ready-{schedule_name}'
            delete_state(ui_ready)
            services.append(subprocess.Popen([sys.executable, '-B', '-m', 'grand_theft_walk.chat.dev', '--managed',
                '--game', schedule.data['game'], '--schedule-record', str(schedule.path),
                '--host', dev.get('host', '127.0.0.1'), '--port', str(dev.get('port', 5050)),
                '--ready-record', str(ui_ready)], cwd=ROOT))
            wait_for_chat(services, ui_ready)
            if mode == 'prod':
                chat_ready_record = ROOT / 'runtime' / 'schedule-chat-ready'
                delete_state(chat_ready_record)
                services.append(subprocess.Popen([sys.executable, '-B', '-m', 'grand_theft_walk.chat.twitch',
                    '--parameters', str(parameters_path), '--game', schedule.data['game'],
                    '--schedule-record', str(schedule.path), '--ready-record', str(chat_ready_record)], cwd=ROOT))
                wait_for_chat(services, chat_ready_record)
            logger.info('%s', get_game(schedule.data['game']).title if schedule.data['phase'] == 'live' else offline_title(schedule.data))
            last_poll = time.monotonic()
            while True:
                now, monotonic = time.time(), time.monotonic()
                if social is not None:
                    social.tick(now, schedule.data)
                poll_interval = .5
                try:
                    request = read_state(ROOT / 'runtime/launch-request')
                except FileNotFoundError:
                    request = None
                if request is not None:
                    delete_state(ROOT / 'runtime/launch-request')
                    show_console()
                    if request.get('mode') != mode:
                        logger.warning('This session is running in %s mode; stop it before changing modes.', mode)
                    elif request.get('game') is not None and request['game'] not in schedule.games:
                        logger.warning('Restart the dev session to select %s.', get_game(request['game']).title)
                    else:
                        schedule.request_start(now, request.get('game'),
                                               skip_countdown=request.get('skip_countdown', False),
                                               force_start=request.get('force_start', False))
                        if request.get('game') not in (None, schedule.data['game']):
                            logger.warning('The current slot remains %s. The request for %s was not applied.',
                                           get_game(schedule.data['game']).title, get_game(request['game']).title)
                        else:
                            logger.info('Launch requested: %s.', schedule.data['phase'])
                if future is not None and future.done():
                    try:
                        published = future.result()
                        retry_at = now + 300
                    except Exception as error:
                        published = None
                        retry_at = now + 60
                        # Store a safe message; HTTP exception text can contain credentials.
                        message = str(error) if isinstance(error, RuntimeError) else type(error).__name__
                        logger.error('Twitch schedule sync failed: %s. Retrying in 60 seconds.', message)
                        key = sync.key
                        try:
                            status = StateStore().read(key)
                        except FileNotFoundError:
                            status = {'segments': {}}
                        StateStore().write(key, dict(status, error=message))
                    future = None
                for index, service in enumerate(services):
                    if service.poll() is not None and now >= service_retry_at.get(index, 0):
                        if schedule.data['phase'] in ('live', 'starting', 'ending'):
                            if schedule.data['phase'] != 'ending':
                                recover_session(schedule, games, obs, 'Reconnecting chat/status service', now)
                                game_prepared = game_visible = False
                                fade_end = None
                        logger.error('Restarting a disconnected chat/status service.')
                        # Service readiness is checked again before the next broadcast.
                        ready_index = service.args.index('--ready-record') + 1
                        delete_state(Path(service.args[ready_index]))
                        services[index] = subprocess.Popen(service.args, cwd=ROOT)
                        service_retry_at[index] = now + 30
                if sync is not None and future is None:
                    plan = schedule.upcoming(now)
                    signature = (schedule.data['phase'], schedule.data['slot_id'], schedule.data['deadline'])
                    if now >= retry_at or (published is not None and signature != published):
                        def publish(plan=plan, signature=signature):
                            sync.sync(plan)
                            return signature
                        future = worker.submit(publish)
                try:
                    if schedule.data['phase'] == 'live':
                        if monotonic - last_poll > 5:
                            raise RuntimeError('PC sleep or a long interruption was detected')
                        state, controller_unavailable_since = poll_live_game(
                            games.active, monotonic, controller_unavailable_since)
                        if obs is not None:
                            obs.finish_game_transition()
                            status = obs.client.get_stream_status()
                            if not status.output_active or getattr(status, 'output_reconnecting', False):
                                raise RuntimeError('Broadcast connection was interrupted')
                            if not obs.capture_ready(schedule.data['game']):
                                raise RuntimeError('Game capture is unavailable')
                        duration = schedule.data.get('session_seconds', schedule.LIVE_SECONDS)
                        if monotonic - live_started >= duration:
                            games.walking(False)
                            schedule.advance(time.time())
                            game_prepared = game_visible = False
                            fade_end = None
                            if obs is not None:
                                if schedule.data['phase'] == 'ending':
                                    obs.show_poster(schedule.data['game'], 'ending', deadline=schedule.data['deadline'],
                                                    final_stream=True, next_game=schedule.data['next_game'])
                                    closing_visible = True
                                else:
                                    obs.show_poster(schedule.data['game'], 'starting', schedule.data['next_start_at'])
                            games.close()
                    elif schedule.data['phase'] == 'ending':
                        if now >= schedule.data['deadline']:
                            if mode == 'prod':
                                # Arm Windows first so cleanup errors cannot prevent poweroff.
                                subprocess.run(['shutdown.exe', '/s', '/f', '/t', '90'], check=True)
                                poweroff = True
                                break
                            games.close()
                            schedule.finish(now)
                        elif obs is not None:
                            update = obs.update_poster_text if closing_visible else obs.show_poster
                            update(schedule.data['game'], 'ending', deadline=schedule.data['deadline'],
                                   final_stream=True, next_game=schedule.data['next_game'])
                            closing_visible = True
                    elif schedule.data['phase'] == 'starting':
                        game = schedule.data['game']
                        if obs is not None and not obs.client.get_stream_status().output_active:
                            raise RuntimeError('Broadcast connection was interrupted during the countdown')
                        if now >= schedule.data.get('retry_at', 0):
                            if not game_prepared:
                                game_prepared = games.prepare(game)
                                if game_prepared and obs is not None:
                                    obs.stage_game(game)
                            elif now >= schedule.data['next_start_at'] - POSTER_FADE_SECONDS:
                                if not chat_ready(games.active.snapshot()):
                                    raise RuntimeError('Game became unavailable during the countdown')
                            start_at = schedule.data['next_start_at']
                            if obs is not None and game_prepared:
                                skip = schedule.data.get('skip_countdown')
                                if not game_visible and obs.capture_ready(game):
                                    if not skip and fade_end is None:
                                        fade_end = max(start_at, now + POSTER_FADE_SECONDS)
                                    transition_at = fade_end - POSTER_FADE_SECONDS if not skip else start_at
                                    if now >= transition_at:
                                        obs.show_game(game)
                                        game_visible = True
                                elif not game_visible:
                                    fade_end = None
                                if game_visible and fade_end is not None and not skip:
                                    obs.fade_poster_music(game, fade_end - now)
                                    poll_interval = .1
                                    start_at = fade_end
                            if now >= schedule.data['next_start_at']:
                                if not schedule.data.get('waiting_for_capture'):
                                    schedule.data['waiting_for_capture'] = True
                                    schedule.save()
                                if now >= start_at and game_prepared and (obs is None or game_visible):
                                    if obs is not None and not obs.capture_ready(game):
                                        raise RuntimeError('Game capture became unavailable during the crossfade')
                                    games.walking(True)
                                    live_started = time.monotonic()
                                    schedule.start(time.time())
                                    controller_unavailable_since = None
                                elif obs is not None and not game_visible:
                                    obs.update_poster_text(game, 'waiting')
                            elif obs is not None:
                                obs.update_poster_text(game, 'starting', schedule.data['next_start_at'])
                    else:
                        schedule.refresh(now)
                        services_ready = all(state_exists(Path(service.args[service.args.index('--ready-record') + 1]))
                                             for service in services)
                        if (now >= schedule.data['next_start_at'] - schedule.opening_seconds and services_ready
                                and schedule.can_start_now(now)):
                            schedule.preparing(now)
                            if not schedule.starting(time.time()):
                                continue
                            game_prepared = game_visible = False
                            closing_visible = False
                            fade_end = None
                            if obs is not None:
                                obs.show_poster(schedule.data['game'], 'starting', schedule.data['next_start_at'])
                                schedule.data['obs_managed'] = True
                                schedule.save()
                                obs.start_stream()
                                schedule.starting(time.time())
                                obs.update_poster_text(schedule.data['game'], 'starting', schedule.data['next_start_at'])
                except Exception as error:
                    reason = str(error) if isinstance(error, (RuntimeError, ValueError)) else type(error).__name__
                    logger.error('Session interrupted: %s. Retrying in five seconds with time preserved.', reason)
                    if schedule.data['phase'] != 'ending':
                        recover_session(schedule, games, obs, reason, time.time())
                        game_prepared = game_visible = False
                        fade_end = None
                if time.time() - schedule.data.get('updated', 0) >= 10:
                    schedule.save()
                last_poll = time.monotonic()
                time.sleep(poll_interval)
        finally:
            try:
                if poweroff:
                    schedule.finish(time.time())
                    worker.submit(metadata.update, {}, schedule=dict(schedule.data))
                if schedule.data['phase'] in ('live', 'preparing', 'starting', 'ending'):
                    publish_offline(schedule.data['game'], time.time() + schedule.poster_seconds)
                if obs is not None:
                    obs.close(exit_app=poweroff)
                    schedule.data['obs_managed'] = obs.started_stream
                    schedule.save()
            finally:
                try:
                    games.walking(False)
                    if poweroff:
                        games.close()
                    if schedule.data['phase'] == 'ending':
                        schedule.finish(time.time())
                    elif schedule.data['phase'] in ('live', 'preparing', 'starting'):
                        schedule.interrupt(time.time())
                finally:
                    # Only our chat/status Python processes are stopped. Games stay alive.
                    for service in services:
                        if service.poll() is None:
                            service.terminate()
                            service.wait(timeout=10)
                    worker.shutdown(wait=False, cancel_futures=not poweroff)


logger = logging.getLogger(__name__)


class OBS:
    def __init__(self, settings, *, audio_mute_record=None):
        self.settings = settings
        self.client = None
        self.started_stream = False
        self.poster_text = {}
        self.poster_music_gain = {}
        self.poster_layout_pending = False
        self.enabled_studio_mode = False
        self.audio_mute_record = audio_mute_record
        self.muted_game_inputs = []
        if audio_mute_record is not None:
            try:
                self.muted_game_inputs = read_state(audio_mute_record)['inputs']
            except FileNotFoundError:
                pass

    def connect(self):
        settings = self.settings
        self.client = obsws_python.ReqClient(
            host=settings.get("host", "127.0.0.1"), port=settings.get("port", 4455),
            password=settings.get("password", ""), timeout=5)
        self.client.get_version()

    def prepare(self, game):
        settings = self.settings
        executable = Path(settings.get("executable", "C:/Program Files/obs-studio/bin/64bit/obs64.exe"))
        local = settings.get("host", "127.0.0.1") in ("localhost", "127.0.0.1", "::1")
        deadline = time.monotonic() + float(settings.get("connect_timeout", 60))
        launched = False
        while True:
            if local and not launched:
                running = any((p.info["name"] or "").lower() == executable.name.lower()
                              for p in psutil.process_iter(["name"]))
                if not running:
                    if not executable.is_file():
                        raise RuntimeError(
                            "OBS executable was not found. Set OBS.executable in parameters.json "
                            "to the full path of obs64.exe."
                        )
                    command = [str(executable), "--minimize-to-tray", "--disable-missing-files-check",
                               "--disable-updater"]
                    for key, flag in (("profile", "--profile"), ("scene_collection", "--collection")):
                        if settings.get(key):
                            command.extend([flag, settings[key]])
                    subprocess.Popen(command, cwd=executable.parent)
                    launched = True
            try:
                self.connect()
                break
            except Exception:
                self.disconnect()
                if time.monotonic() >= deadline:
                    raise RuntimeError("OBS WebSocket unavailable; check OBS Tools > WebSocket Server Settings.") from None
                time.sleep(2)
        if self.client.get_stream_status().output_active:
            if settings.get('scheduled'):
                if not settings.get('recover_owned'):
                    raise RuntimeError('OBS is already broadcasting. Start scheduling after the existing broadcast ends.')
                self.started_stream = True
                self.poster_layout_pending = True
                # An owned live broadcast already has the right scene and text.
                # Refreshing its sources here would clear an on-air countdown.
                return
            logger.info("Reusing the live OBS stream; keeping its profile and scene collection.")
        else:
            if settings.get("profile"):
                self.client.set_current_profile(settings["profile"])
            if settings.get("scene_collection"):
                self.client.set_current_scene_collection(settings["scene_collection"])
        configure_backgrounds(self.client, settings)
        self.select_game(game)

    def select_game(self, game):
        scene = self.settings.get("scenes", {}).get(game)
        if scene:
            self.client.set_current_program_scene(scene)
        # Attach capture before the next game creates its DirectX context.
        time.sleep(float(self.settings.get("settle_seconds", 10)))

    def show_poster(self, game, phase, next_start_at=None, **message_options):
        if self.settings.get('backgrounds', True) is False:
            raise RuntimeError('Scheduled opening and closing screens require OBS.backgrounds.')
        self.update_poster_text(game, phase, next_start_at, **message_options)
        self.set_poster_music_gain(game, 0.0)
        self.mute_game_audio()
        self.restore_studio_mode()
        self.client.set_current_program_scene(poster_scene(game))

    def update_poster_text(self, game, phase, next_start_at=None, **message_options):
        if self.poster_layout_pending:
            configure_backgrounds(self.client, self.settings)
            self.poster_layout_pending = False
        text = poster_message(phase, next_start_at, time.time(), game=game, multiline=True, **message_options)
        if self.poster_text.get(game) != text:
            message, _, countdown = text.partition('\n')
            self.client.set_input_settings(f'GTW Status - {game}', {'text': message}, True)
            self.client.set_input_settings(f'GTW Countdown - {game}', {'text': countdown}, True)
            self.poster_text[game] = text

    def stage_game(self, game):
        scene = self.settings['scenes'][game]
        if not self.client.get_studio_mode_enabled().studio_mode_enabled:
            self.client.set_studio_mode_enabled(True)
            self.enabled_studio_mode = True
        self.client.set_current_preview_scene(scene)

    def show_game(self, game):
        scene = self.settings['scenes'][game]
        if self.client.get_current_preview_scene().current_preview_scene_name != scene:
            raise RuntimeError('OBS Preview changed before the gameplay crossfade')
        self.client.trigger_studio_mode_transition()

    def finish_game_transition(self):
        if ((self.enabled_studio_mode or self.muted_game_inputs)
                and self.client.get_current_scene_transition_cursor().transition_cursor >= 1):
            self.restore_game_audio()
            self.restore_studio_mode()

    def mute_game_audio(self):
        desktop = self.client.get_special_inputs()
        for name in dict.fromkeys((desktop.desktop1, desktop.desktop2)):
            if not name or name in self.muted_game_inputs or self.client.get_input_mute(name).input_muted:
                continue
            inputs = [*self.muted_game_inputs, name]
            if self.audio_mute_record is not None:
                write_state(self.audio_mute_record, {'inputs': inputs})
            self.muted_game_inputs = inputs
        for name in self.muted_game_inputs:
            self.client.set_input_mute(name, True)

    def restore_game_audio(self):
        if not self.muted_game_inputs:
            return
        for name in self.muted_game_inputs:
            self.client.set_input_mute(name, False)
        if self.audio_mute_record is not None:
            delete_state(self.audio_mute_record)
        self.muted_game_inputs = []

    def restore_studio_mode(self):
        if self.enabled_studio_mode:
            self.client.set_studio_mode_enabled(False)
            self.enabled_studio_mode = False

    def fade_poster_music(self, game, seconds_left):
        ratio = min(1.0, max(0.0, seconds_left / POSTER_FADE_SECONDS))
        volume = ratio * ratio * (3 - 2 * ratio)
        self.set_poster_music_gain(game, round(20 * math.log10(max(volume, .001)), 1))

    def set_poster_music_gain(self, game, gain):
        if self.poster_music_gain.get(game, 0.0) != gain:
            self.client.set_source_filter_settings(f'GTW Music - {game}', POSTER_MUSIC_FADE_FILTER,
                                                   {'db': gain}, True)
            self.poster_music_gain[game] = gain

    def capture_ready(self, game):
        scene = self.settings.get('scenes', {}).get(game)
        if not scene:
            return False
        for item in self.client.get_scene_item_list(scene).scene_items:
            if item.get('sceneItemEnabled') and 'capture' in (item.get('inputKind') or ''):
                transform = item.get('sceneItemTransform', {})
                if transform.get('sourceWidth', 0) > 0 and transform.get('sourceHeight', 0) > 0:
                    return True
        return False

    def start_stream(self):
        # OBS may already be live, including a stream started during game startup.
        if self.client.get_stream_status().output_active:
            logger.info("OBS stream already live; continuing without restarting it.")
            return
        # Set ownership first: a timed-out request may still have started the stream.
        self.started_stream = True
        self.client.start_stream()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.client.get_stream_status().output_active:
                logger.info("OBS stream live.")
                return
            time.sleep(1)
        raise RuntimeError("OBS did not report a live stream within 30 seconds.")

    def disconnect(self):
        if self.client is not None:
            try:
                self.client.disconnect()
            except Exception:
                pass
            self.client = None

    def stop_stream(self):
        if not self.started_stream:
            return
        self.client.stop_stream()
        deadline = time.monotonic() + 30
        while self.client.get_stream_status().output_active:
            if time.monotonic() >= deadline:
                raise RuntimeError('OBS did not confirm that broadcasting stopped.')
            time.sleep(.5)
        self.started_stream = False

    def exit_app(self):
        """Ask local OBS to exit normally before Windows' forced poweroff fallback."""
        if self.settings.get('host', '127.0.0.1') not in ('localhost', '127.0.0.1', '::1'):
            return
        executable = Path(self.settings.get('executable', 'C:/Program Files/obs-studio/bin/64bit/obs64.exe'))
        processes = []
        for process in psutil.process_iter(['name', 'exe']):
            if ((process.info['name'] or '').lower() == executable.name.lower()
                    and process.info['exe']
                    and Path(process.info['exe']).resolve() == executable.resolve()):
                processes.append(process)
        pids = {process.pid for process in processes}
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.PostMessageW.restype = wintypes.BOOL

        @callback_type
        def close_window(window, _):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
            if pid.value in pids:
                title = ctypes.create_unicode_buffer(512)
                user32.GetWindowTextW(window, title, len(title))
                if title.value.startswith('OBS '):
                    user32.PostMessageW(window, 0x0010, 0, 0)  # WM_CLOSE, including tray windows.
            return True

        user32.EnumWindows(close_window, 0)
        _, alive = psutil.wait_procs(processes, timeout=30)
        if alive:
            logger.warning('OBS did not exit within 30 seconds; Windows shutdown remains scheduled.')

    def close(self, *, exit_app=False):
        try:
            if self.started_stream and self.client is not None:
                self.stop_stream()
        except Exception:
            logger.error("Could not stop the managed OBS stream; check OBS.")
        finally:
            try:
                self.restore_studio_mode()
            except Exception:
                logger.warning('Could not restore the previous OBS Studio Mode setting.')
            try:
                self.restore_game_audio()
            except Exception:
                logger.warning('Could not restore OBS game audio.')
            self.disconnect()
            if exit_app:
                try:
                    self.exit_app()
                except Exception:
                    logger.exception('Could not close OBS cleanly before Windows shutdown.')


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("Session stopped.")
    except Exception as error:
        show_console()
        if isinstance(error, (ValueError, RuntimeError)):
            logger.error('%s', error)
        else:
            # HTTP exceptions can contain credentials in request URLs.
            logger.error('Startup failed (%s). Check the stream log.', type(error).__name__)
        if sys.stdin is not None and sys.stdin.isatty():
            input('Press Enter to close this window...')
        raise SystemExit(1)
