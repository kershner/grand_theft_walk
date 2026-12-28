"""Game profiles, backend capabilities, and isolated runtime locations."""

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Capabilities:
    protection: bool = False
    peaceful: bool = False
    unlock_map: bool = False
    walk_binding: bool = False
    walking_pace: bool = False
    first_person: bool = False
    respawn: bool = False
    jump: bool = False
    ledge_drop: bool = False
    autosave: bool = False
    view: bool = False
    hide_hud: bool = False
    radio: bool = False

    def report(self):
        return asdict(self)


@dataclass(frozen=True)
class GameProfile:
    id: str
    title: str
    executable: str
    install_folder: str
    verified_executable: str | None = None
    inspection_executable: str | None = None
    controller_ready: bool = False
    steam_app_id: int | None = None

    @property
    def source_dir(self):
        return ROOT / "games" / self.id

    @property
    def state_dir(self):
        return self.source_dir / "runtime"

    @property
    def install_dir(self):
        from core.files import read_state

        locations = ROOT / "runtime/installations"
        try:
            configured = read_state(locations).get(self.id)
        except FileNotFoundError:
            configured = None
        if configured:
            path = Path(configured)
            if not path.is_absolute():
                raise ValueError(f"Configured game path must be absolute: {self.id}")
            return path
        if self.steam_app_id:
            steam = Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Steam"
            return steam / "steamapps/common" / self.install_folder
        return Path("C:/Program Files/Rockstar Games") / self.install_folder


def load_profile(game, root=ROOT):
    data = json.loads((root / "games" / game / "profile.json").read_text(encoding="utf-8"))
    if data.pop("format", None) != 1 or data.get("id") != game:
        raise ValueError(f"Invalid game profile: {game}")
    return GameProfile(**data)


CLASSIC_GAMES = ("san_andreas", "vice_city", "gta_iii")
ACTIVE_GAMES = (*CLASSIC_GAMES, "gta_v", "gta_iv")
GAMES = {game: load_profile(game) for game in ACTIVE_GAMES}


def get_game(game="san_andreas"):
    try:
        return GAMES[game]
    except KeyError as error:
        raise ValueError(f"Unknown game: {game}. Choose {', '.join(GAMES)}.") from error
