"""Publish a Twitch clip to Bluesky and Threads, manually or on the daily schedule."""

import argparse
import json
import logging
import time
import traceback
import uuid
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlsplit

import requests

from grand_theft_walk.chat.bot import info_text, location_text, read_schedule
from grand_theft_walk.core.config import BroadcastSchedule, load_parameters, twitch_settings
from grand_theft_walk.core.files import StateStore
from grand_theft_walk.core.runtime import WalkerControl, chat_ready
from grand_theft_walk.games import ACTIVE_GAMES, ROOT
from grand_theft_walk.streaming import threads

logger = logging.getLogger(__name__)
MAX_VIDEO_BYTES = 50 * 1024 * 1024
CLIP_SECONDS = 30
BLUESKY = "https://bsky.social/xrpc/"
TWITCH_LINK = "twitch.tv/grandtheftwalk"
TWITCH_URL = f"https://{TWITCH_LINK}"
LIVE_PREFIX = "\n🔴 "
BLUESKY_DEFAULT_TAGS = ["GTA", "Twitch"]
BLUESKY_GAME_TAGS = {
    "san_andreas": "GTASanAndreas",
    "vice_city": "GTAViceCity",
    "gta_iii": "GTAIII",
    "gta_iv": "GTAIV",
    "gta_v": "GTAV",
}
DAILY_POST_KEY = "social:daily-clip"
DAILY_PROGRESS_KEY = "social:daily-progress"
ANNOUNCEMENT_PREFIX = "social:announcement:"
RETRY_SECONDS = 60


def bluesky_configured(settings):
    return bool(settings.get("bluesky_handle") and settings.get("bluesky_app_password"))


def twitch_scopes(params):
    settings = params.get("SOCIAL", {})
    if settings.get("enabled") or bluesky_configured(settings):
        return {"clips:edit", "channel:manage:clips"}
    return set()


def twitch_clip(metadata):
    users = metadata.request("GET", "users", params={"login": metadata.params["TWITCH_CHANNEL"]}).json()["data"]
    broadcaster = users[0]["id"]
    response = metadata.request(
        "POST", "clips", allow_status=(202,), params={"broadcaster_id": broadcaster},
    )
    clip_id = response.json()["data"][0]["id"]
    for _ in range(10):
        clips = metadata.request("GET", "clips", params={"id": clip_id}).json()["data"]
        if clips:
            break
        time.sleep(3)
    else:
        raise RuntimeError("Twitch clip did not become available")

    # Twitch's live clip endpoint publishes up to 30 seconds and has no duration parameter.
    if not CLIP_SECONDS - 0.5 <= clips[0]["duration"] < CLIP_SECONDS + 0.5:
        raise RuntimeError(f"Twitch returned a {clips[0]['duration']:g}-second clip. A 30-second clip is required.")

    downloads = metadata.request("GET", "clips/downloads", params={
        "broadcaster_id": broadcaster, "editor_id": broadcaster, "clip_id": clip_id,
    }).json()["data"]
    url = downloads[0]["landscape_download_url"]
    if urlsplit(url).scheme != "https":
        raise RuntimeError("Twitch did not provide a secure clip download")
    with requests.get(url, stream=True, timeout=30) as response:
        response.raise_for_status()
        video = bytearray()
        for chunk in response.iter_content(chunk_size=64 * 1024):
            if len(video) + len(chunk) > MAX_VIDEO_BYTES:
                raise RuntimeError("Twitch clip exceeds the Bluesky upload size limit")
            video.extend(chunk)
    return bytes(video)


def limit_text(text, limit):
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def bluesky_post(settings, video, text, alt_text, game_id, day=None):
    def post(endpoint, *, attempts=1, **kwargs):
        for attempt in range(attempts):
            response = requests.post(BLUESKY + endpoint, timeout=60, **kwargs)
            if response.status_code not in (502, 503, 504) or attempt + 1 == attempts:
                break
            delay = 2 ** (attempt + 1)
            logger.warning("Bluesky %s returned HTTP %s. Retrying in %ss.", endpoint, response.status_code, delay)
            time.sleep(delay)
        if not response.ok:
            raise RuntimeError(f"Bluesky {endpoint} failed (HTTP {response.status_code})")
        return response.json()

    tags = [*BLUESKY_DEFAULT_TAGS, BLUESKY_GAME_TAGS[game_id]]
    suffix = "\n" + " ".join(f"#{tag}" for tag in tags)
    link_line = LIVE_PREFIX + TWITCH_LINK
    text = limit_text(text, 300 - len(suffix) - len(link_line))
    byte_start = len(text.encode("utf-8")) + 1
    facets = []
    for tag in tags:
        byte_end = byte_start + len(tag) + 1
        facets.append({
            "index": {"byteStart": byte_start, "byteEnd": byte_end},
            "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": tag}],
        })
        byte_start = byte_end + 1
    text += suffix + LIVE_PREFIX
    link_start = len(text.encode("utf-8"))
    facets.append({
        "index": {"byteStart": link_start, "byteEnd": link_start + len(TWITCH_LINK)},
        "features": [{"$type": "app.bsky.richtext.facet#link", "uri": TWITCH_URL}],
    })
    text += TWITCH_LINK

    session = post("com.atproto.server.createSession", json={
        "identifier": settings["bluesky_handle"], "password": settings["bluesky_app_password"],
    })
    auth = {"Authorization": f"Bearer {session['accessJwt']}"}
    blob = post(
        "com.atproto.repo.uploadBlob", attempts=3,
        headers={**auth, "Content-Type": "video/mp4"}, data=video,
    )["blob"]
    record_key = {}
    operation = "createRecord"
    if day is not None:
        # AT Protocol post keys are TIDs. Use one stable TID per broadcast date.
        micros = int(datetime.fromisoformat(day).replace(tzinfo=BroadcastSchedule.ZONE).timestamp()) * 1_000_000
        tid = micros << 10
        alphabet = "234567abcdefghijklmnopqrstuvwxyz"
        record_key = {"rkey": "".join(alphabet[(tid >> shift) & 31] for shift in range(60, -1, -5))}
        operation = "putRecord"
    published = post(f"com.atproto.repo.{operation}", headers=auth, json={
        "repo": session["did"],
        "collection": "app.bsky.feed.post",
        **record_key,
        "record": {
            "$type": "app.bsky.feed.post",
            "text": text,
            "facets": facets,
            "createdAt": datetime.now().astimezone().isoformat(),
            "langs": ["en"],
            "embed": {
                "$type": "app.bsky.embed.video",
                "video": blob,
                "alt": alt_text,
                "aspectRatio": {"width": 16, "height": 9},
            },
        },
    })
    post_key = published["uri"].rsplit("/", 1)[-1]
    post_url = f"https://bsky.app/profile/{session['did']}/post/{post_key}"
    logger.info("Published to Bluesky: %s", post_url)
    media_url = requests.Request("GET", BLUESKY + "com.atproto.sync.getBlob", params={
        "did": session["did"], "cid": blob["ref"]["$link"],
    }).prepare().url
    return post_url, media_url


def publish_clip(metadata, game, schedule, day=None):
    settings = metadata.params.get("SOCIAL", {})
    if not bluesky_configured(settings):
        raise RuntimeError("Set the Bluesky handle and app password in parameters.json.")
    if time.time() - schedule.get("started_at", 0) < CLIP_SECONDS:
        raise RuntimeError("Wait until at least 30 seconds of gameplay have aired.")
    store = StateStore()
    progress = {"day": day}
    if day is not None:
        try:
            if store.read(DAILY_POST_KEY) == day:
                return
        except FileNotFoundError:
            pass
        try:
            saved = store.read(DAILY_PROGRESS_KEY)
            if saved.get("day") == day:
                progress = saved
        except FileNotFoundError:
            pass

    def checkpoint(**fields):
        progress.update(fields)
        if day is not None:
            store.write(DAILY_PROGRESS_KEY, progress)

    if "bluesky_url" not in progress:
        scopes = metadata.tokens.ensure_fresh().get("scopes", [])
        if not twitch_scopes(metadata.params).issubset(scopes):
            raise RuntimeError("Run python -m grand_theft_walk.chat.oauth to grant the Twitch clip permissions.")

        control = WalkerControl(game=game)
        state = control.snapshot()
        if not chat_ready(state):
            raise RuntimeError("Gameplay is still loading. Try again when the walker is ready.")
        caption = info_text(state, control.game, schedule, include_radio_station=True)
        location = location_text(state).replace(" • ", ", ")
        alt_text = f"30-second gameplay clip from {control.game.title}"
        alt_text = f"{alt_text}: {location}." if location else f"{alt_text}."

        bluesky_url, media_url = bluesky_post(settings, twitch_clip(metadata), caption, alt_text, control.game.id, day)
        checkpoint(bluesky_url=bluesky_url, media_url=media_url, caption=caption, alt_text=alt_text)

    announcement = f"New gameplay clip! Bluesky: {progress['bluesky_url']}"
    if threads.is_configured():
        link_line = LIVE_PREFIX + TWITCH_URL
        threads_caption = limit_text(progress["caption"], 500 - len(link_line)) + link_line
        if "threads_id" not in progress:
            post_id = threads.post_video(
                progress["media_url"], threads_caption, progress["alt_text"],
                container_id=progress.get("threads_container"),
                save_container=lambda value: checkpoint(threads_container=value),
            )
            checkpoint(threads_id=post_id)
            logger.info("Published to Threads (post %s).", post_id)
        announcement += f" • Threads: {threads.post_permalink(progress['threads_id'])}"
    else:
        logger.info("Threads authorization is missing. Published to Bluesky only.")
    key = ANNOUNCEMENT_PREFIX + (day or uuid.uuid4().hex)
    if day is None:
        store.write(key, announcement)
    else:
        # Queue the announcement and mark the date complete in one transaction.
        now = time.time()
        with store.connect() as db:
            db.executemany(
                "INSERT INTO records VALUES (?,?,?) ON CONFLICT(key) DO UPDATE "
                "SET value=excluded.value, updated=excluded.updated",
                [(key, json.dumps(announcement), now), (DAILY_POST_KEY, json.dumps(day), now)],
            )


class DailySocialPost:
    def __init__(self, metadata, worker):
        self.metadata = metadata
        self.worker = worker
        self.settings = metadata.params.get("SOCIAL", {})
        self.checked_date = None
        self.pending = None
        self.retry_at = 0
        if self.settings.get("enabled") and not any(
            getattr(handler, "baseFilename", None) == str(ROOT / "runtime" / "social.log")
            for handler in logger.handlers
        ):
            path = ROOT / "runtime" / "social.log"
            path.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(path, maxBytes=512_000, backupCount=2, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            logger.addHandler(handler)

    def tick(self, now, schedule):
        if self.pending is not None:
            if not self.pending.done():
                return
            if self.pending.result():
                self.checked_date = self.pending_date
            else:
                self.retry_at = now + RETRY_SECONDS
            self.pending = None
        if now < self.retry_at:
            return
        if not self.settings.get("enabled") or schedule["phase"] != "live" or schedule.get("ending"):
            return
        if now - schedule.get("started_at", 0) < CLIP_SECONDS:
            return
        local = datetime.fromtimestamp(now, BroadcastSchedule.ZONE)
        today = local.date().isoformat()
        if self.checked_date == today or not 15 <= local.hour < 18:
            return
        if not bluesky_configured(self.settings):
            return
        self.pending_date = today
        self.pending = self.worker.submit(self.publish, today, dict(schedule))

    def publish(self, today, schedule):
        try:
            publish_clip(self.metadata, schedule["game"], schedule, day=today)
        except requests.RequestException as error:
            frames = traceback.extract_tb(error.__traceback__)
            operation = next((frame.name for frame in reversed(frames) if frame.filename.endswith("social.py")), "publish")
            request = error.request
            host = urlsplit(request.url).hostname if request is not None and request.url else None
            status = error.response.status_code if error.response is not None else None
            detail = f"{operation}: {type(error).__name__} contacting {host or 'the service'}"
            if status is not None:
                detail += f" (HTTP {status})"
        except Exception as error:
            detail = f"{type(error).__name__}: {error}"
        else:
            return True
        logger.warning("Daily social clip for %s failed: %s. Retry in %s seconds.", today, detail, RETRY_SECONDS)
        return False


def main():
    from grand_theft_walk.chat.oauth import OAuthTokens
    from grand_theft_walk.chat.twitch import StreamMetadata

    parser = argparse.ArgumentParser(description="Post a new clip from the live Twitch stream.")
    parser.add_argument("--parameters", type=Path)
    parser.add_argument("--game", choices=ACTIVE_GAMES, help="Override the game name in the caption")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        params = twitch_settings(load_parameters(args.parameters, reimport=True))
        schedule = read_schedule(ROOT / "runtime" / "schedule-prod")
        if schedule.get("phase") != "live" or schedule.get("deadline", 0) <= time.time():
            schedule = {}
        game = args.game or schedule.get("game")
        if game is None:
            parser.error("Specify --game when there is no active production gameplay session.")
        metadata = StreamMetadata(params, OAuthTokens(params), game)
        publish_clip(metadata, game, schedule)
    except requests.RequestException as error:
        parser.exit(1, f"Clip request failed ({type(error).__name__}).\n")
    except (RuntimeError, OSError, ValueError, KeyError, IndexError) as error:
        parser.exit(1, f"Clip posting failed: {error}\n")


if __name__ == "__main__":
    main()
