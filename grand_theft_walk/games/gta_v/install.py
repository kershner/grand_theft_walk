"""Install the pinned Story Mode loader and locally built dev bridge."""

import argparse
import hashlib
from pathlib import Path
from zipfile import ZipFile

from grand_theft_walk.core.files import sha256
from grand_theft_walk.games import get_game
from grand_theft_walk.games.gta_v.game import BRIDGE


HOOK_FILES = {
    "dinput8.dll": "9fd9e02353b7d39fe07b9667f7ea2697229a7f2d0e7d389eb79eb212b1bb181d",
    "ScriptHookV.dll": "126be57ca9dca00e471f9de611766009c900aad88f89ae6c2926ec62e5aaeb4f",
}


def component_status(directory):
    mismatches = []
    for name, digest in HOOK_FILES.items():
        path = directory / name
        actual = sha256(path) if path.is_file() else None
        if actual != digest:
            mismatches.append({"path": name, "expected": digest, "actual": actual})
    if not (directory / BRIDGE).is_file():
        mismatches.append({"path": BRIDGE, "expected": "built Story Mode bridge", "actual": None})
    return {"setup_matches": not mismatches, "launch_ready": not mismatches,
            "component_count": len(HOOK_FILES) + 1, "mismatches": mismatches,
            "setup_error": "Run games.gta_v.install with the pinned Script Hook V archive and built bridge" if mismatches else None}


def install(archive, bridge, directory):
    from grand_theft_walk.core.winmemory import game_pids, process_mutex

    profile = get_game("gta_v")
    if sha256(directory / profile.executable) != profile.verified_executable:
        raise RuntimeError("GTA V does not match the verified Steam build.")
    if not bridge.is_file():
        raise RuntimeError("Build the GTA V bridge first with tools/native/build-gta-v.ps1.")
    with ZipFile(archive) as source:
        payload = {name: source.read(f"bin/{name}") for name in HOOK_FILES}
    for name, digest in HOOK_FILES.items():
        if hashlib.sha256(payload[name]).hexdigest() != digest:
            raise RuntimeError(f"Unexpected Script Hook V archive payload: {name}")
    payload[BRIDGE] = bridge.read_bytes()
    with process_mutex("Local\\GrandTheftWalkGTAVSetup", "GTA V setup is already running."):
        if list(game_pids("gta_v")):
            raise RuntimeError("Close GTA V before installing the Story Mode bridge.")
        for name, data in payload.items():
            path = directory / name
            if path.exists() and path.read_bytes() != data:
                raise RuntimeError(f"Move the existing {name} aside before installing the suite's copy.")
        for name, data in payload.items():
            path = directory / name
            if not path.exists():
                with path.open("xb") as file:
                    file.write(data)


def main():
    profile = get_game("gta_v")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--bridge", type=Path, default=profile.state_dir / BRIDGE)
    parser.add_argument("--directory", type=Path, default=profile.install_dir)
    args = parser.parse_args()
    install(args.archive, args.bridge, args.directory)
    print(f"GTA V Story Mode bridge ready in {args.directory}")


if __name__ == "__main__":
    main()
