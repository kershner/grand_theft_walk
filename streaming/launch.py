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

from core.config import BroadcastSchedule, load_parameters, select_game, twitch_settings
from core.files import StateStore, write_state, read_state, state_exists, delete_state
from core.runtime import WalkerControl, chat_ready, configure_logging
from games import ACTIVE_GAMES, ROOT, get_game
from streaming.obs import configure_backgrounds, poster_scene, poster_message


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
        kernel.SetConsoleTitleW('Grand Theft Walk')
        ctypes.windll.user32.ShowWindow(ctypes.c_void_p(window), 9)
        ctypes.windll.user32.SetForegroundWindow(ctypes.c_void_p(window))


def wait_for_game(process, control, previous_session, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"Game launcher exited during startup (code {process.returncode}).")
        try:
            state = control.snapshot()
            if chat_ready(state) and state.get("session") != previous_session:
                return state
        except RuntimeError:
            pass
        time.sleep(0.5)
    raise RuntimeError("Game did not become ready before STARTUP_TIMEOUT.")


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
    parser.add_argument("--parameters", type=Path, default=ROOT / "parameters.json")
    parser.add_argument("--mode", choices=("dev", "prod", "twitch"))
    parser.add_argument("--game", choices=ACTIVE_GAMES, help="Choose the first game in the rotation")
    parser.add_argument("--start-now", action="store_true", help="Skip the current break and begin the opening countdown now")
    parser.add_argument("--dry-run", action="store_true", help="Show selection without starting apps or accessing Twitch")
    parser.add_argument("--elevated", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    args.parameters = args.parameters.resolve()
    params = load_parameters(args.parameters, reimport=True)
    mode = args.mode or params.get("MODE", "dev")
    mode = "prod" if mode == "twitch" else mode
    if mode not in ("dev", "prod"):
        raise ValueError("MODE must be dev or prod.")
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
    from core.winmemory import process_mutex
    with process_mutex('Local\\GrandTheftWalkManager', '', existing_ok=True) as available:
        if not available:
            write_state(ROOT / 'runtime/launch-request', {'mode': mode, 'game': args.game})
            print('Grand Theft Walk is already running; showing its console and requesting startup.')
            return
    if mode == 'prod':
        from chat.oauth import OAuthTokens, authorize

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
        from core.winmemory import elevate

        command = ["-B", "-m", "streaming.launch", "--parameters", str(args.parameters),
                   "--mode", mode, "--elevated"]
        if args.game is not None:
            command += ['--game', game]
        if args.start_now:
            command.append('--start-now')
        elevate(command, ROOT)
        return
    show_console()
    configure_logging(ROOT / "runtime", log_name="stream")
    run_session(params, args.parameters, args.game, mode, start_now=args.start_now)


class ManagedGames:
    """Reuse running games and controllers; never put a game in a kill-on-close job."""

    def __init__(self, params):
        self.params = params
        self.active = None

    def prepare(self, game):
        from core.manager import session_command
        from core.winmemory import game_pids

        control = WalkerControl(game=game)
        try:
            state = control.snapshot()
            if not chat_ready(state):
                raise RuntimeError('Controller is loading')
        except RuntimeError:
            if list(game_pids(game)):
                command = [sys.executable, '-B', '-m', 'core.session', '--game', game, 'run', '--walk']
                directory = ROOT
            else:
                command, directory = session_command(game)
                command = [*command, '--allow-other-games', '--timeout', str(self.params.get('STARTUP_TIMEOUT', 600))]
            # These processes intentionally survive supervisor shutdown.
            child = subprocess.Popen(command, cwd=directory)
            state = wait_for_game(child, control, None, self.params.get('STARTUP_TIMEOUT', 600) + 30)
        self.active = control
        self.walking(False)
        self.focus(state.get('pid'))
        return state

    @staticmethod
    def focus(pid):
        if not pid:
            raise RuntimeError('The controller did not report a game process.')
        user32 = ctypes.windll.user32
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
    """An unavailable controller pauses the session immediately for recovery."""
    try:
        state = control.snapshot()
        if chat_ready(state):
            if unavailable_since is not None:
                logger.info('Controller reconnected; keeping the original stream deadline.')
            return state, None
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
            obs.show_poster(schedule.data['game'], 'starting', schedule.data['next_start_at'])
            obs.start_stream()
        except Exception:
            logger.error('Waiting for OBS to reconnect; session time is preserved.')


def run_session(params, parameters_path, game, mode='prod', *, start_now=False):
    """Keep status/chat alive through breaks and sync Twitch away from the timing loop."""
    from chat.oauth import OAuthTokens
    from chat.twitch import CATEGORIES, StreamMetadata, TwitchSchedule, offline_title
    from core.winmemory import process_mutex

    with process_mutex('Local\\GrandTheftWalkManager', 'A managed session is already running.'):
        try:
            previous = read_state(ROOT / 'runtime' / f'schedule-{mode}')
            resume_live = (mode == 'prod' and previous['phase'] in ('live', 'starting', 'ending')
                           and previous.get('obs_managed')
                           and (previous['phase'] != 'live' or previous['deadline'] > time.time())
                           and game in (None, previous['game']))
        except (OSError, ValueError, KeyError, RuntimeError):
            resume_live = False
        schedule = BroadcastSchedule(params, mode, game, resume_live=resume_live)
        if start_now:
            schedule.request_start(time.time(), game)
        games = ManagedGames(params)
        obs, sync, metadata = None, None, None
        services = []
        worker = ThreadPoolExecutor(max_workers=2, thread_name_prefix='twitch-sync')
        future, published, retry_at = None, None, 0
        live_started = None
        controller_unavailable_since = None
        service_retry_at = {}
        poweroff = False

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
                               recover_owned=schedule.data.get('obs_managed', False)))
                obs.prepare(schedule.data['game'])
                if resume_live and obs.started_stream:
                    if schedule.data['phase'] == 'live' or schedule.data.get('waiting_for_capture'):
                        games.active = WalkerControl(game=schedule.data['game'])
                    if schedule.data['phase'] == 'live':
                        live_started = time.monotonic() - max(0, time.time() - schedule.data['started_at'])
                elif obs.started_stream:
                    obs.stop_stream()
                    schedule.data['obs_managed'] = False
                    schedule.interrupt(time.time(), 'Retrying the interrupted broadcast in full', wait=False)
                elif resume_live:
                    schedule.interrupt(time.time(), 'Retrying the interrupted broadcast in full', wait=False)
                metadata = StreamMetadata(params, tokens, schedule.data['game'], schedule.path)
                schedule.data['twitch_sync_key'] = sync.key if sync else None
                schedule.save()
            dev = params.get('DEV_SERVER', {})
            ui_ready = ROOT / 'runtime' / f'schedule-ui-ready-{mode}'
            delete_state(ui_ready)
            services.append(subprocess.Popen([sys.executable, '-B', '-m', 'chat.dev', '--managed',
                '--game', schedule.data['game'], '--schedule-record', str(schedule.path),
                '--host', dev.get('host', '127.0.0.1'), '--port', str(dev.get('port', 5050)),
                '--ready-record', str(ui_ready)], cwd=ROOT))
            wait_for_chat(services, ui_ready)
            if mode == 'prod':
                chat_ready_record = ROOT / 'runtime' / 'schedule-chat-ready'
                delete_state(chat_ready_record)
                services.append(subprocess.Popen([sys.executable, '-B', '-m', 'chat.twitch',
                    '--parameters', str(parameters_path), '--game', schedule.data['game'],
                    '--schedule-record', str(schedule.path), '--ready-record', str(chat_ready_record)], cwd=ROOT))
                wait_for_chat(services, chat_ready_record)
            logger.info('%s', get_game(schedule.data['game']).title if schedule.data['phase'] == 'live' else offline_title(schedule.data))
            last_poll = time.monotonic()
            while True:
                now, monotonic = time.time(), time.monotonic()
                try:
                    request = read_state(ROOT / 'runtime/launch-request')
                except FileNotFoundError:
                    request = None
                if request is not None:
                    delete_state(ROOT / 'runtime/launch-request')
                    show_console()
                    if request.get('mode') == mode:
                        schedule.request_start(now, request.get('game'))
                        logger.info('Launch requested: %s.', schedule.data['phase'])
                    else:
                        logger.warning('This session is running in %s mode; stop it before changing modes.', mode)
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
                            status = obs.client.get_stream_status()
                            if not status.output_active or getattr(status, 'output_reconnecting', False):
                                raise RuntimeError('Broadcast connection was interrupted')
                            if not obs.capture_ready(schedule.data['game']):
                                raise RuntimeError('Game capture is unavailable')
                        duration = schedule.data.get('session_seconds', schedule.LIVE_SECONDS)
                        if monotonic - live_started >= duration:
                            games.walking(False)
                            schedule.ending(time.time())
                            if obs is not None:
                                obs.show_poster(schedule.data['game'], 'ending', deadline=schedule.data['deadline'],
                                                final_stream=schedule.data['final_stream'], next_game=schedule.data['next_game'])
                                worker.submit(metadata.update, {}, schedule=dict(schedule.data))
                            games.close()
                            # Both the break and closing duration start when GTA has closed.
                            schedule.ending(time.time())
                    elif schedule.data['phase'] == 'ending':
                        if now >= schedule.data['deadline'] and mode == 'prod' and schedule.data['final_stream']:
                            # Arm Windows first so cleanup errors cannot prevent poweroff.
                            subprocess.run(['shutdown.exe', '/s', '/f', '/t', '90'], check=True)
                            poweroff = True
                            break
                        if obs is not None:
                            obs.update_poster_text(schedule.data['game'], 'ending', deadline=schedule.data['deadline'],
                                                   final_stream=schedule.data['final_stream'], next_game=schedule.data['next_game'])
                        if now >= schedule.data['deadline']:
                            games.close()
                            if obs is not None:
                                obs.stop_stream()
                                worker.submit(metadata.update, {}, schedule=dict(schedule.data, phase='break',
                                              game=schedule.data['next_game']))
                            schedule.data['obs_managed'] = False
                            schedule.finish(now)
                    elif schedule.data['phase'] == 'starting':
                        if obs is not None and not obs.client.get_stream_status().output_active:
                            raise RuntimeError('Broadcast connection was interrupted during the opening poster')
                        if now >= max(schedule.data['next_start_at'], schedule.data.get('retry_at', 0)):
                            if not schedule.data.get('waiting_for_capture'):
                                schedule.data['waiting_for_capture'] = True
                                schedule.save()
                                if obs is not None:
                                    obs.show_game(schedule.data['game'])
                                games.prepare(schedule.data['game'])
                            try:
                                ready = chat_ready(games.active.snapshot())
                            except RuntimeError:
                                ready = False
                            if obs is not None:
                                ready = ready and obs.capture_ready(schedule.data['game'])
                            if not ready:
                                if obs is not None:
                                    obs.update_poster_text(schedule.data['game'], 'waiting')
                                if time.time() - schedule.data.get('updated', 0) >= 10:
                                    schedule.save()
                                last_poll = time.monotonic()
                                time.sleep(.5)
                                continue
                            if schedule.start(time.time()):
                                if obs is not None:
                                    obs.show_game(schedule.data['game'])
                                live_started = time.monotonic()
                                controller_unavailable_since = None
                                games.walking(True)
                            else:
                                if obs is not None:
                                    obs.stop_stream()
                                schedule.data['obs_managed'] = False
                        elif obs is not None:
                            obs.update_poster_text(schedule.data['game'], 'starting', schedule.data['next_start_at'])
                    else:
                        schedule.refresh(now)
                        services_ready = all(state_exists(Path(service.args[service.args.index('--ready-record') + 1]))
                                             for service in services)
                        if (now >= schedule.data['next_start_at'] - schedule.poster_seconds and services_ready
                                and schedule.allowed_start(now) == now):
                            schedule.preparing(now)
                            if obs is not None:
                                metadata.game = schedule.data['game']
                                metadata.category = CATEGORIES[metadata.game]
                                metadata.game_id = metadata.last_title = None
                                opening_rotation = dict(schedule.data, phase='starting',
                                    next_start_at=max(schedule.data['next_start_at'], time.time() + schedule.poster_seconds))
                                opening_rotation.pop('transition', None)
                                metadata.update({}, schedule=opening_rotation)
                            if obs is not None:
                                obs.show_poster(schedule.data['game'], 'starting',
                                    max(schedule.data['next_start_at'], time.time() + schedule.poster_seconds))
                            # Use the same deadline for the opening duration and its countdown.
                            if not schedule.starting(time.time()):
                                continue
                            if obs is not None:
                                schedule.data['obs_managed'] = True
                                schedule.save()
                                obs.start_stream()
                            logger.info("Opening poster live for %s minutes; GTA launches when the countdown reaches zero.",
                                        schedule.poster_seconds / 60)
                            if obs is not None:
                                obs.update_poster_text(schedule.data['game'], 'starting', schedule.data['next_start_at'])
                except Exception as error:
                    reason = str(error) if isinstance(error, (RuntimeError, ValueError)) else type(error).__name__
                    logger.error('Session interrupted: %s. Retrying in five seconds with time preserved.', reason)
                    if schedule.data['phase'] != 'ending':
                        recover_session(schedule, games, obs, reason, time.time())
                if time.time() - schedule.data.get('updated', 0) >= 10:
                    schedule.save()
                last_poll = time.monotonic()
                time.sleep(.5)
        finally:
            try:
                if poweroff:
                    schedule.finish(time.time())
                    worker.submit(metadata.update, {}, schedule=dict(schedule.data))
                if schedule.data['phase'] in ('live', 'preparing', 'starting', 'ending'):
                    publish_offline(schedule.data['game'], time.time() + schedule.BREAK_SECONDS)
                if obs is not None:
                    obs.close(exit_app=poweroff)
                    schedule.data['obs_managed'] = obs.started_stream
                    schedule.save()
            finally:
                try:
                    games.walking(False)
                    if poweroff:
                        games.close()
                    if schedule.data['phase'] in ('live', 'preparing', 'starting', 'ending'):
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
    def __init__(self, settings):
        self.settings = settings
        self.client = None
        self.started_stream = False
        self.poster_text = {}
        self.poster_layout_pending = False

    def prepare(self, game):
        settings = self.settings
        executable = Path(settings.get("executable", "C:/Program Files/obs-studio/bin/64bit/obs64.exe"))
        running = any((p.info["name"] or "").lower() == executable.name.lower()
                      for p in psutil.process_iter(["name"]))
        local = settings.get("host", "127.0.0.1") in ("localhost", "127.0.0.1", "::1")
        if not running and local:
            if not executable.is_file():
                raise RuntimeError(
                    "OBS executable was not found. Set OBS.executable in parameters.json "
                    "to the full path of obs64.exe."
                )
            command = [str(executable), "--minimize-to-tray", "--disable-missing-files-check", "--disable-updater"]
            for key, flag in (("profile", "--profile"), ("scene_collection", "--collection")):
                if settings.get(key):
                    command.extend([flag, settings[key]])
            subprocess.Popen(command, cwd=executable.parent)
        deadline = time.monotonic() + float(settings.get("connect_timeout", 60))
        while True:
            try:
                self.client = obsws_python.ReqClient(
                    host=settings.get("host", "127.0.0.1"), port=settings.get("port", 4455),
                    password=settings.get("password", ""), timeout=5)
                self.client.get_version()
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

    def show_game(self, game):
        scene = self.settings.get('scenes', {}).get(game)
        if scene:
            self.client.set_current_program_scene(scene)
        self.client.set_input_settings(f'GTW Status - {game}', {'text': ''}, True)
        if not self.poster_layout_pending:
            self.client.set_input_settings(f'GTW Countdown - {game}', {'text': ''}, True)
        self.poster_text.pop(game, None)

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
