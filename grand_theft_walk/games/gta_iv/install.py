"""Install the development bridge and pinned x86 loader for Steam GTA IV."""

import argparse
import hashlib
from pathlib import Path
from zipfile import ZipFile

from grand_theft_walk.core.files import atomic_bytes, sha256
from grand_theft_walk.core.winmemory import game_pids, process_mutex
from grand_theft_walk.games import get_game
from grand_theft_walk.games.gta_iv.game import BRIDGE
from grand_theft_walk.games.gta_iv.saves import BASELINE_HASH, baseline_path


LOADER = "dinput8.dll"
ARCHIVE_HASH = "3b4b3a491ae0a55cb9c2a4ad0106dc4126368a7efb2e02d39d4f7119fd129a0a"
LOADER_HASH = "6598cf099c473621789a2553fe3dbcd892981755144ede5a1bbeb8678ac2e844"


def component_status(directory):
    profile = get_game("gta_iv")
    bridge = profile.state_dir / BRIDGE
    baseline = baseline_path()
    requirements = ((directory / LOADER, LOADER_HASH),
                    (directory / BRIDGE, sha256(bridge) if bridge.is_file() else None),
                    (baseline, BASELINE_HASH))
    mismatches = []
    for path, expected in requirements:
        actual = sha256(path) if path.is_file() else None
        if expected is None or actual != expected:
            mismatches.append({"path": str(path), "expected": expected, "actual": actual})
    return {"setup_matches": not mismatches, "launch_ready": not mismatches,
            "component_count": len(requirements), "mismatches": mismatches,
            "setup_error": "The GTA IV loader, built bridge, and verified baseline are required." if mismatches else None}


def install(archive, bridge, directory):
    profile = get_game("gta_iv")
    if sha256(directory / profile.executable) != profile.verified_executable:
        raise RuntimeError("GTA IV does not match the pinned Steam build.")
    if sha256(archive) != ARCHIVE_HASH:
        raise RuntimeError("The ASI Loader archive does not match x86 release v10.1.4.")
    with ZipFile(archive) as source:
        loader = source.read(LOADER)
    payloads = {BRIDGE: bridge.read_bytes(), LOADER: loader}
    with process_mutex("Local\\GrandTheftWalkGTAIVSetup", "GTA IV bridge setup is already running."):
        if any(game_pids(profile.id)):
            raise RuntimeError("Close GTA IV before installing the bridge.")
        for name, data in payloads.items():
            target = directory / name
            if target.exists() and sha256(target) != hashlib.sha256(data).hexdigest():
                raise RuntimeError(f"Existing {name} differs from the development build.")
        for name, data in payloads.items():
            target = directory / name
            if not target.exists():
                atomic_bytes(target, data)


def main():
    profile = get_game("gta_iv")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--bridge", type=Path, default=profile.state_dir / BRIDGE)
    args = parser.parse_args()
    try:
        install(args.archive, args.bridge, profile.install_dir)
    except (OSError, RuntimeError) as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
