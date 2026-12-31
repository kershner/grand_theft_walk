"""Authorize Grand Theft Walk and publish publicly hosted media to Threads."""

from getpass import getpass
from hmac import compare_digest
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
import json
import secrets
import subprocess
import sys
import time
import webbrowser

import requests


from grand_theft_walk.paths import local_config_file


CREDENTIALS_FILE = local_config_file("threads_credentials.json")
TOKENS_FILE = local_config_file("threads_tokens.json")
REDIRECT_URI = "https://localhost:8787/threads/callback"
GRAPH_API = "https://graph.threads.com/v1.0"
TOKEN_API = "https://graph.threads.com"
SCOPES = "threads_basic,threads_content_publish"

REFRESH_EARLY_SECONDS = 14 * 24 * 60 * 60


class ThreadsError(RuntimeError):
    pass


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
    temporary.replace(path)


def _request(method: str, url: str, operation: str, **kwargs) -> dict:
    try:
        response = requests.request(method, url, timeout=30, **kwargs)
    except requests.RequestException as error:
        raise ThreadsError(f"{operation} failed ({type(error).__name__})") from None
    if not response.ok:
        failure = f"{operation} failed (HTTP {response.status_code})"
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        if isinstance(payload, dict):
            error = payload.get("error", payload)
            if isinstance(error, dict):
                message = error.get("message") or error.get("error_description")
                if isinstance(message, str):
                    for fields in (kwargs.get("data", {}), kwargs.get("params", {})):
                        for name in ("client_secret", "code", "access_token"):
                            if fields.get(name):
                                message = message.replace(fields[name], "[redacted]")
                    failure += f": {' '.join(message.split())}"
        raise ThreadsError(failure)
    try:
        return response.json()
    except ValueError:
        raise ThreadsError(f"{operation} returned invalid JSON") from None


def _prompt_credentials() -> dict:
    existing = _read_json(CREDENTIALS_FILE)
    existing_id = str(existing.get("app_id") or "").strip()
    prompt = f"Threads App ID [{existing_id}]: " if existing_id else "Threads App ID: "
    app_id = input(prompt).strip() or existing_id
    saved_secret = str(existing.get("app_secret") or "").strip()
    if sys.platform == "win32":
        secret_prompt = "Threads App Secret (Enter to read clipboard"
        if saved_secret:
            secret_prompt += ", :saved to reuse saved secret"
        app_secret = getpass(f"{secret_prompt}): ").strip()
        if app_secret in ("", "\\"):
            app_secret = _read_windows_clipboard().strip()
        elif app_secret == ":saved" and saved_secret:
            app_secret = saved_secret
    else:
        app_secret = getpass("Threads App Secret: ").strip() or saved_secret
    if not app_id or not app_secret:
        raise ThreadsError("Both the Threads App ID and App Secret are required")
    credentials = {"app_id": app_id, "app_secret": app_secret}
    _write_json(CREDENTIALS_FILE, credentials)
    return credentials


def is_configured() -> bool:
    tokens = _read_json(TOKENS_FILE)
    return bool(tokens.get("access_token") and tokens.get("user_id"))


def _save_token(payload: dict, user_id: str | int | None = None) -> dict:
    access_token = str(payload.get("access_token") or "").strip()
    user_id = str(user_id or payload.get("user_id") or "").strip()
    expires_in = int(payload.get("expires_in") or 0)
    if not access_token or not user_id or expires_in <= 0:
        raise ThreadsError("Threads returned an incomplete token response")
    now = int(time.time())
    saved = {
        "access_token": access_token,
        "expires_at": now + expires_in,
        "issued_at": now,
        "user_id": user_id,
    }
    _write_json(TOKENS_FILE, saved)
    return saved


def _callback_code(redirected_url: str, state: str) -> str:
    redirected_url = redirected_url.strip().strip('"\'').strip()
    if not redirected_url or redirected_url == "\\":
        raise ThreadsError("No callback URL was pasted. Copy the browser address with Ctrl+L, then Ctrl+C.")
    try:
        callback = urlparse(redirected_url)
    except ValueError:
        raise ThreadsError("The pasted callback URL is malformed. Copy the complete browser address.") from None
    expected = urlparse(REDIRECT_URI)
    if (callback.scheme, callback.netloc, callback.path) != (expected.scheme, expected.netloc, expected.path):
        raise ThreadsError(f"The callback URL must start with {REDIRECT_URI}? Follow the browser redirect after approval.")
    params = parse_qs(callback.query)
    codes = params.get("code", [])
    if not codes:
        if params.get("error") or params.get("error_description"):
            detail = params.get("error_description") or params["error"]
            raise ThreadsError(f"Threads declined authorization: {detail[0]}")
        raise ThreadsError("The callback URL has no authorization code. Copy the full address, including the query string.")
    states = params.get("state", [])
    if not states:
        raise ThreadsError("The callback URL has no OAuth state. Copy the whole address, including the state parameter.")
    if len(codes) != 1 or len(states) != 1 or not compare_digest(states[0].encode(), state.encode()):
        raise ThreadsError("The callback is from a different authorization attempt. Use the tab opened by the current command.")
    return codes[0]


def _prompt_callback() -> str:
    if sys.platform != "win32":
        return getpass("\nRedirected URL: ")

    print("On Windows, you can press Enter with a blank prompt to read the copied URL.")
    redirected_url = getpass("\nRedirected URL (Enter to read clipboard): ")
    if redirected_url.strip() not in ("", "\\"):
        return redirected_url
    return _read_windows_clipboard()


def _read_windows_clipboard() -> str:
    try:
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "Get-Clipboard -Raw"],
            capture_output=True,
            text=True,
            errors="replace",
            check=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        raise ThreadsError("Could not read the Windows clipboard. Try pasting with right-click at the prompt.") from None
    return result.stdout


def authorize(use_saved_credentials: bool = False) -> None:
    if use_saved_credentials:
        try:
            saved = _read_json(CREDENTIALS_FILE)
        except (OSError, ValueError):
            raise ThreadsError(f"Could not read valid JSON from {CREDENTIALS_FILE.name}.") from None
        if not isinstance(saved, dict) or not all(
            isinstance(saved.get(key), str) and saved[key].strip()
            for key in ("app_id", "app_secret")
        ):
            raise ThreadsError(f"Set app_id and app_secret to non-empty strings in {CREDENTIALS_FILE.name}.")
        credentials = {key: saved[key].strip() for key in ("app_id", "app_secret")}
    else:
        credentials = _prompt_credentials()
    state = secrets.token_urlsafe(24)
    query = urlencode({
        "client_id": credentials["app_id"],
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "response_type": "code",
        "state": state,
    })
    authorization_url = f"https://threads.com/oauth/authorize?{query}"

    print("\nOpening Threads authorization in your browser.")
    print(f"The redirect URI registered in Meta must be {REDIRECT_URI}")
    print("After approval, localhost may show a connection or certificate error.")
    print("Copy the full address after approval, including ?code=… and &state=….")
    print("Paste it at the hidden prompt and press Enter. The pasted text won't appear.\n")
    webbrowser.open(authorization_url)
    code = _callback_code(_prompt_callback(), state)

    short_lived = _request(
        "POST",
        f"{TOKEN_API}/oauth/access_token",
        "Threads authorization-code exchange",
        data={
            "client_id": credentials["app_id"],
            "client_secret": credentials["app_secret"],
            "grant_type": "authorization_code",
            "redirect_uri": REDIRECT_URI,
            "code": code,
        },
    )

    long_lived = _request(
        "GET",
        f"{TOKEN_API}/access_token",
        "Threads long-lived token exchange",
        params={
            "grant_type": "th_exchange_token",
            "client_secret": credentials["app_secret"],
            "access_token": short_lived["access_token"],
        },
    )
    saved = _save_token(long_lived, short_lived.get("user_id"))
    print(f"\nThreads authorization saved for user {saved['user_id']}.")


def _fresh_tokens() -> dict:
    tokens = _read_json(TOKENS_FILE)
    access_token = str(tokens.get("access_token") or "").strip()
    user_id = str(tokens.get("user_id") or "").strip()
    if not access_token or not user_id:
        raise ThreadsError("Threads is not authorized; run `python -m streaming.threads authorize`")

    expires_at = int(tokens.get("expires_at") or 0)
    issued_at = int(tokens.get("issued_at") or 0)
    now = int(time.time())
    if not expires_at or expires_at <= now:
        raise ThreadsError("Threads token expired; run `python -m streaming.threads authorize` again")
    if expires_at - now > REFRESH_EARLY_SECONDS or now - issued_at < 24 * 60 * 60:
        return tokens

    refreshed = _request(
        "GET",
        f"{TOKEN_API}/refresh_access_token",
        "Threads token refresh",
        params={"grant_type": "th_refresh_token", "access_token": access_token},
    )
    return _save_token(refreshed, user_id)


def post_video(video_url: str, text: str, alt_text: str, *, container_id=None, save_container=None) -> str:
    """Publish a hosted clip and return its Threads post ID."""
    tokens = _fresh_tokens()
    auth = {"access_token": tokens["access_token"]}
    user_url = f"{GRAPH_API}/{tokens['user_id']}"
    if not container_id:
        container = _request(
            "POST", f"{user_url}/threads", "Threads video upload",
            data={**auth, "media_type": "VIDEO", "video_url": video_url,
                  "text": text, "alt_text": alt_text, "topic_tag": "Grand Theft Auto"},
        )
        container_id = container.get("id")
        if not container_id:
            raise ThreadsError("Threads did not return a video container ID")
        if save_container is not None:
            save_container(container_id)

    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        status = _request(
            "GET", f"{GRAPH_API}/{container_id}", "Threads video status",
            params={**auth, "fields": "status"},
        )["status"]
        if status in {"FINISHED", "PUBLISHED"}:
            break
        if status in {"ERROR", "EXPIRED"}:
            if save_container is not None:
                save_container(None)
            raise ThreadsError(f"Threads video processing failed ({status})")
        time.sleep(3)
    else:
        raise ThreadsError("Threads video processing timed out")

    published = _request(
        "POST", f"{user_url}/threads_publish", "Threads publishing",
        data={**auth, "creation_id": container_id},
    )
    if not published.get("id"):
        raise ThreadsError("Threads did not return a published post ID")
    return published["id"]


def post_permalink(post_id: str) -> str:
    tokens = _fresh_tokens()
    post = _request(
        "GET", f"{GRAPH_API}/{post_id}", "Threads post permalink",
        params={"access_token": tokens["access_token"], "fields": "permalink"},
    )
    if not post.get("permalink"):
        raise ThreadsError("Threads did not return a post permalink")
    return post["permalink"]


def status() -> None:
    tokens = _read_json(TOKENS_FILE)
    if not tokens.get("access_token") or not tokens.get("user_id"):
        print("Threads is not authorized.")
        return
    expires_at = int(tokens.get("expires_at") or 0)
    expiry = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(expires_at)) if expires_at else "unknown"
    print(f"Threads user: {tokens.get('user_id')}")
    print(f"Token expires: {expiry}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Grand Theft Walk Threads integration")
    parser.add_argument("command", choices=("authorize", "status", "verify"))
    parser.add_argument("--use-saved-credentials", action="store_true", help="Read Threads credentials from threads_credentials.json when authorizing")
    args = parser.parse_args()
    if args.use_saved_credentials and args.command != "authorize":
        parser.error("--use-saved-credentials requires authorize")
    try:
        if args.command == "authorize":
            authorize(use_saved_credentials=args.use_saved_credentials)
        elif args.command == "verify":
            tokens = _fresh_tokens()
            profile = _request(
                "GET", f"{GRAPH_API}/me", "Threads profile verification",
                params={"fields": "id,username", "access_token": tokens["access_token"]},
            )
            if str(profile.get("id")) != tokens["user_id"] or not profile.get("username"):
                raise ThreadsError("Threads returned an unexpected profile")
            print(f"Verified Threads profile @{profile['username']}")
        else:
            status()
    except ThreadsError as error:
        raise SystemExit(str(error)) from error
