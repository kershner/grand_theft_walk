"""Configure poster backgrounds and looping bumper music in an OBS collection.

Run on the OBS computer: venv/Scripts/python.exe -m streaming.obs [--check]
"""

import argparse
import json
import math
import time
from pathlib import Path

import obsws_python

from core.config import load_parameters
from core.formatting import duration_text
from games import ACTIVE_GAMES, ROOT, get_game


POSTERS = {game: f"{game}_poster_2560x1440.png" for game in ACTIVE_GAMES}
POSTER_MUSIC_FADE_FILTER = 'GTW Countdown Fade'
POSTER_FADE_SECONDS = 3
POSTER_SHADOW_OFFSET = 4
POSTER_SHADOW_FILTER = 'GTW Dark Shadow'
POSTER_SHADOW_SETTINGS = {'brightness': -1.0, 'opacity': 0.75}


def configure_poster_music(client, plan, *, root=ROOT, check=False):
    """Keep themes exclusive to posters; OBS fades their audio with the scene."""
    inputs = {row['inputName']: row for row in client.get_input_list().inputs}
    scenes = client.get_scene_list().scenes
    fades = [row['transitionName'] for row in client.get_scene_transition_list().transitions
             if row['transitionKind'] == 'fade_transition']
    if not fades:
        raise ValueError('OBS needs a Fade scene transition for bumper music.')
    tracks = []
    for row in plan:
        game = row['game']
        name, scene = f'GTW Music - {game}', poster_scene(game)
        path = Path(root).resolve() / 'misc' / 'music' / f'{game}_theme.mp3'
        if not path.is_file():
            raise ValueError(f'Missing bumper music: {path}. Copy misc/music with the application.')
        if name in inputs and inputs[name]['inputKind'] != 'ffmpeg_source':
            raise ValueError(f'OBS source name {name!r} is already used by a non-media input.')
        for other in scenes:
            matches = [item for item in client.get_scene_item_list(other['sceneName']).scene_items
                       if item['sourceName'] == name]
            if matches and (other['sceneName'] != scene or len(matches) > 1):
                raise ValueError(f'{name!r} must appear only once, in {scene!r}.')
        tracks.append((row, name, scene, path))
    if check:
        return
    for row, name, scene, path in tracks:
        settings = {'is_local_file': True, 'local_file': str(path), 'looping': True,
                    'restart_on_activate': True, 'close_when_inactive': True,
                    'clear_on_media_end': True, 'speed_percent': 100}
        if name not in inputs:
            item_id = client.create_input(scene, name, 'ffmpeg_source', settings, False).scene_item_id
            client.set_input_volume(name, vol_db=-6.0)
        else:
            items = client.get_scene_item_list(scene).scene_items
            matches = [item for item in items if item['sourceName'] == name]
            item_id = (matches[0]['sceneItemId'] if matches else
                       client.create_scene_item(scene, name, False).scene_item_id)
            current = client.get_input_settings(name).input_settings
            if any(current.get(key) != value for key, value in settings.items()):
                client.set_input_settings(name, settings, True)
        client.set_input_mute(name, False)
        client.set_input_audio_monitor_type(name, 'OBS_MONITORING_TYPE_NONE')
        filters = client.get_source_filter_list(name).filters
        fade = next((row for row in filters if row['filterName'] == POSTER_MUSIC_FADE_FILTER), None)
        if fade is None:
            client.create_source_filter(name, POSTER_MUSIC_FADE_FILTER, 'gain_filter', {'db': 0.0})
        else:
            if fade['filterKind'] != 'gain_filter':
                raise ValueError(f'{POSTER_MUSIC_FADE_FILTER!r} on {name!r} must be a Gain filter.')
            client.set_source_filter_settings(name, POSTER_MUSIC_FADE_FILTER, {'db': 0.0}, True)
            client.set_source_filter_enabled(name, POSTER_MUSIC_FADE_FILTER, True)
        client.set_scene_item_locked(scene, item_id, True)
        client.set_scene_scene_transition_override(scene, fades[0], 1000)
        client.set_scene_scene_transition_override(row['scene'], fades[0], POSTER_FADE_SECONDS * 1000)
        client.set_scene_item_enabled(scene, item_id, True)
        actual = client.get_input_settings(name).input_settings
        if any(actual.get(key) != value for key, value in settings.items()):
            raise RuntimeError(f'OBS did not confirm bumper music settings for {name!r}.')


def poster_scene(game):
    return f"GTW Poster - {game}"


def break_message(next_game, final_stream=False):
    title = get_game(next_game).title
    return f"Back {'tomorrow' if final_stream else 'in a while'} with {title}!"


def poster_message(phase, next_start_at=None, now=None, *, game=None, deadline=None, final_stream=False,
                   next_game=None, multiline=False):
    now = time.time() if now is None else now
    if phase in ('starting', 'waiting'):
        message = f"{get_game(game).title} walkin' soon"
        if phase == 'waiting':
            return f'{message}...'
        if next_start_at is None:
            raise ValueError('The opening countdown requires the scheduled gameplay start time.')
        remaining = math.ceil(next_start_at - now)
        if remaining <= 0:
            return f'{message}...'
        return f'{message}: {duration_text(remaining)}'
    if phase == 'ending':
        message = break_message(next_game, final_stream)
        if deadline is not None:
            separator = '\n' if multiline else ' '
            return f'{message}{separator}Stream ends in {duration_text(deadline - now)}'
        return message
    return ''


def configure_posters(client, plan, *, check=False):
    """Dedicated poster scenes keep gameplay and its audio off the holding screens."""
    scenes = {row['sceneName'] for row in client.get_scene_list().scenes}
    inputs = {row['inputName']: row for row in client.get_input_list().inputs}
    kinds = client.get_input_kind_list(False).input_kinds
    text_kinds = sorted(kind for kind in kinds if kind.startswith('text_gdiplus'))
    if not text_kinds:
        raise ValueError('OBS Text (GDI+) source is required for the poster messages.')
    game_scenes = {row['scene'] for row in plan}
    for row in plan:
        game = row['game']
        for label in ('Status', 'Countdown'):
            name = f'GTW {label} - {game}'
            if name in scenes or (name in inputs and not inputs[name]['inputKind'].startswith('text_gdiplus')):
                raise ValueError(f'OBS source name {name!r} is already in use.')
        if poster_scene(game) in inputs or poster_scene(game) in game_scenes:
            raise ValueError('A managed poster scene name is already in use by a game source.')
        shadow = f'GTW Poster Text Shadow - {game}'
        if shadow in inputs or shadow in game_scenes:
            raise ValueError(f'OBS source name {shadow!r} is already in use by a game source.')
    if check:
        return
    for row in plan:
        scene = poster_scene(row['game'])
        if scene not in scenes:
            client.create_scene(scene)
        items = client.get_scene_item_list(scene).scene_items
        posters = [item for item in items if item['sourceName'] == row['source']]
        item_id = (posters[0]['sceneItemId'] if posters else
                   client.create_scene_item(scene, row['source'], True).scene_item_id)
        client.set_scene_item_index(scene, item_id, 0)
        background = next(item for item in client.get_scene_item_list(row['scene']).scene_items
                          if item['sceneItemId'] == row['item_id'])
        keys = ('positionX', 'positionY', 'rotation', 'alignment', 'boundsAlignment',
                'boundsType', 'boundsWidth', 'boundsHeight', 'cropLeft', 'cropRight',
                'cropTop', 'cropBottom', 'scaleX', 'scaleY')
        client.set_scene_item_transform(scene, item_id,
                                        {key: background['sceneItemTransform'][key] for key in keys})
        client.set_scene_item_locked(scene, item_id, True)
        client.set_scene_item_enabled(scene, item_id, True)
        width, height = row['canvas']
        # Separate sources allow a smaller countdown beneath the centered message.
        text_layers = {}
        for countdown in (False, True):
            name = f"GTW {'Countdown' if countdown else 'Status'} - {row['game']}"
            font_size = round(height / (18 if countdown else 12))
            transform = {
                'positionX': width / 2, 'positionY': height - height / (18 if countdown else 8),
                'alignment': 8, 'rotation': 0.0, 'scaleX': 1.0, 'scaleY': 1.0,
                'boundsType': 'OBS_BOUNDS_NONE',
                'cropLeft': 0, 'cropRight': 0, 'cropTop': 0, 'cropBottom': 0}
            settings = {'text': '', 'read_from_file': False, 'color': 0xFFFFFF, 'opacity': 100,
                        'bk_opacity': 0, 'outline': True, 'outline_color': 0,
                        'outline_size': max(2, round(height / 240)), 'outline_opacity': 100,
                        'font': {'face': 'Arial', 'size': font_size, 'flags': 1},
                        'align': 'center', 'valign': 'bottom', 'vertical': False,
                        # Keep both scene items anchored to the same texture size as digits change.
                        'extents': True, 'extents_wrap': False, 'extents_cx': width, 'extents_cy': 2 * font_size}
            statuses = [item for item in items if item['sourceName'] == name]
            if name not in inputs:
                text_id = client.create_input(scene, name, text_kinds[-1], settings, True).scene_item_id
            else:
                text_id = (statuses[0]['sceneItemId'] if statuses else
                           client.create_scene_item(scene, name, True).scene_item_id)
                client.set_input_settings(name, settings, True)
            client.set_scene_item_transform(scene, text_id, transform)
            client.set_scene_item_locked(scene, text_id, True)
            client.set_scene_item_enabled(scene, text_id, True)
            text_layers[name] = (text_id, transform)
        configure_poster_shadow(client, row['game'], text_layers)


def configure_poster_shadow(client, game, text_layers):
    """Composite both live text sources before applying a single shadow filter."""
    scene = poster_scene(game)
    shadow = f'GTW Poster Text Shadow - {game}'
    scenes = {row['sceneName'] for row in client.get_scene_list().scenes}
    if shadow not in scenes:
        client.create_scene(shadow)

    shadow_text = {}
    for item in client.get_scene_item_list(shadow).scene_items:
        name, item_id = item['sourceName'], item['sceneItemId']
        if name in text_layers and name not in shadow_text:
            shadow_text[name] = item_id
        else:
            client.remove_scene_item(shadow, item_id)
    for name, (_, transform) in text_layers.items():
        item_id = shadow_text.get(name)
        if item_id is None:
            item_id = client.create_scene_item(shadow, name, True).scene_item_id
        client.set_scene_item_transform(shadow, item_id, transform)
        client.set_scene_item_enabled(shadow, item_id, True)
        client.set_scene_item_locked(shadow, item_id, True)

    has_filter = False
    for row in client.get_source_filter_list(shadow).filters:
        if row['filterName'] == POSTER_SHADOW_FILTER and row['filterKind'] == 'color_filter_v2':
            has_filter = True
        else:
            client.remove_source_filter(shadow, row['filterName'])
    if has_filter:
        client.set_source_filter_settings(shadow, POSTER_SHADOW_FILTER, POSTER_SHADOW_SETTINGS, False)
    else:
        client.create_source_filter(shadow, POSTER_SHADOW_FILTER, 'color_filter_v2', POSTER_SHADOW_SETTINGS)
    client.set_source_filter_enabled(shadow, POSTER_SHADOW_FILTER, True)

    legacy = {f'GTW Status Shadow - {game}', f'GTW Countdown Shadow - {game}'}
    shadow_id = None
    for item in client.get_scene_item_list(scene).scene_items:
        name, item_id = item['sourceName'], item['sceneItemId']
        if name == shadow and shadow_id is None:
            shadow_id = item_id
        elif name == shadow or name in legacy:
            client.remove_scene_item(scene, item_id)
    if shadow_id is None:
        shadow_id = client.create_scene_item(scene, shadow, True).scene_item_id
    client.set_scene_item_transform(scene, shadow_id, {
        'positionX': POSTER_SHADOW_OFFSET, 'positionY': POSTER_SHADOW_OFFSET,
        'alignment': 5, 'rotation': 0.0, 'scaleX': 1.0, 'scaleY': 1.0,
        'boundsType': 'OBS_BOUNDS_NONE', 'cropLeft': 0, 'cropRight': 0,
        'cropTop': 0, 'cropBottom': 0})
    top = len(client.get_scene_item_list(scene).scene_items) - 1
    for item_id in (shadow_id, *(text_id for text_id, _ in text_layers.values())):
        client.set_scene_item_index(scene, item_id, top)
    client.set_scene_item_enabled(scene, shadow_id, True)
    client.set_scene_item_locked(scene, shadow_id, True)


def configure_backgrounds(client, settings, *, root=ROOT, check=False):
    """Preflight every target before making changes; only manage named posters."""
    if settings.get("backgrounds", True) is False:
        return []
    host = settings.get("host", "127.0.0.1")
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("Run background setup on the OBS computer with OBS.host set to localhost; image paths are local to OBS.")
    scenes = settings.get("scenes", {})
    if not scenes:
        return []
    collection = client.get_scene_collection_list().current_scene_collection_name
    expected = settings.get("scene_collection")
    if expected and collection != expected:
        raise ValueError(f"Select the OBS scene collection {expected!r} before setting up backgrounds (current: {collection!r}).")
    available = {row["sceneName"] for row in client.get_scene_list().scenes}
    inputs = {row["inputName"]: row for row in client.get_input_list().inputs}
    video = client.get_video_settings()
    transform = {"positionX": 0.0, "positionY": 0.0, "rotation": 0.0,
                 "alignment": 5, "boundsAlignment": 0,
                 "boundsType": "OBS_BOUNDS_SCALE_OUTER",
                 "boundsWidth": video.base_width, "boundsHeight": video.base_height,
                 "cropLeft": 0, "cropRight": 0, "cropTop": 0, "cropBottom": 0,
                 "scaleX": 1.0, "scaleY": 1.0}
    plan = []
    for game, scene in scenes.items():
        if game not in POSTERS:
            raise ValueError(f"Unknown background game: {game}")
        if scene not in available:
            raise ValueError(f"OBS scene {scene!r} is missing; create the game scenes first.")
        path = Path(root).resolve() / "misc" / POSTERS[game]
        if not path.is_file():
            raise ValueError(f"Missing background: {path}. Copy the misc folder with the application.")
        # Reject incomplete/wrong-size files without requiring an imaging library.
        header = path.read_bytes()[:24]
        if (header[:8] != b"\x89PNG\r\n\x1a\n" or len(header) != 24
                or (int.from_bytes(header[16:20], "big"), int.from_bytes(header[20:24], "big")) != (2560, 1440)):
            raise ValueError(f"Background must be a 2560 x 1440 PNG: {path}")
        name = f"GTW Background - {game}"
        if name in inputs and inputs[name]["inputKind"] != "image_source":
            raise ValueError(f"OBS source name {name!r} is already used by a non-image input.")
        items = client.get_scene_item_list(scene).scene_items
        matches = [row for row in items if row["sourceName"] == name]
        if len(matches) > 1:
            raise ValueError(f"Multiple copies of {name!r} exist in {scene!r}; remove the extra copies first.")
        plan.append({"game": game, "scene": scene, "source": name, "file": str(path),
                     "item_id": matches[0]["sceneItemId"] if matches else None,
                     "existing_input": name in inputs,
                     "canvas": [video.base_width, video.base_height]})
    if len({row["scene"] for row in plan}) != len(plan):
        raise ValueError("Each game's background needs its own OBS scene.")
    configure_posters(client, plan, check=True)
    configure_poster_music(client, plan, root=root, check=True)
    if check:
        return plan
    for row in plan:
        scene, name, item_id = row["scene"], row["source"], row["item_id"]
        image_settings = {"file": row["file"], "unload": False}
        if not row["existing_input"]:
            item_id = client.create_input(scene, name, "image_source", image_settings, False).scene_item_id
        else:
            if item_id is None:
                item_id = client.create_scene_item(scene, name, False).scene_item_id
            # Move behind footage before changing an existing visible source.
            client.set_scene_item_index(scene, item_id, 0)
            client.set_input_settings(name, image_settings, True)
        client.set_scene_item_index(scene, item_id, 0)
        client.set_scene_item_transform(scene, item_id, transform)
        client.set_scene_item_locked(scene, item_id, True)
        client.set_scene_item_enabled(scene, item_id, True)
        row["item_id"] = item_id
        actual = next(item for item in client.get_scene_item_list(scene).scene_items
                      if item["sceneItemId"] == item_id)
        if (actual["sceneItemIndex"] != 0 or not actual["sceneItemEnabled"]
                or not actual["sceneItemLocked"]):
            raise RuntimeError(f"OBS did not confirm background placement in {scene!r}.")
        if client.get_input_settings(name).input_settings.get("file") != row["file"]:
            raise RuntimeError(f"OBS did not confirm the background file in {scene!r}.")
        actual_transform = actual["sceneItemTransform"]
        if any(actual_transform.get(key) != value for key, value in transform.items()):
            raise RuntimeError(f"OBS did not confirm background scaling in {scene!r}.")
    configure_posters(client, plan)
    configure_poster_music(client, plan, root=root)
    return plan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--parameters", type=Path, default=ROOT / "parameters.json")
    parser.add_argument("--check", action="store_true", help="Show the planned setup without changing OBS")
    parser.add_argument("--music-only", action="store_true", help="Update existing bumper music without resetting poster text")
    args = parser.parse_args()
    settings = load_parameters(args.parameters, reimport=True).get("OBS", {})
    client = obsws_python.ReqClient(host=settings.get("host", "127.0.0.1"),
                                   port=settings.get("port", 4455),
                                   password=settings.get("password", ""), timeout=10)
    try:
        if args.music_only:
            plan = configure_backgrounds(client, settings, check=True)
            if not plan:
                raise ValueError('Configure OBS.scenes and enable OBS.backgrounds first.')
            available = {row['sceneName'] for row in client.get_scene_list().scenes}
            if any(poster_scene(row['game']) not in available for row in plan):
                raise ValueError('Create the bumper scenes first: run without --music-only.')
            configure_poster_music(client, plan, check=args.check)
        else:
            plan = configure_backgrounds(client, settings, check=args.check)
        print(json.dumps(plan, indent=2))
    finally:
        client.disconnect()


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError) as error:
        raise SystemExit(str(error)) from None
