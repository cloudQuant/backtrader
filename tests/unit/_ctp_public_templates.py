"""Read committed CTP example templates without opening local account configs.

Tests exercise the candidate commit's publicly tracked blobs. Local files named
config.yaml may contain private settings and must never be used as fixtures.
"""
from functools import lru_cache
from pathlib import Path
import os
import re
import subprocess

_REPO = Path(__file__).resolve().parents[2]


@lru_cache(maxsize=1)
def _revision():
    requested = os.environ.get("BT_TEST_PUBLIC_TEMPLATE_REV")
    if requested is not None:
        if re.fullmatch(r"[0-9a-f]{40}", requested) is None:
            raise ValueError("BT_TEST_PUBLIC_TEMPLATE_REV must be a full Git commit hash")
        return requested
    return subprocess.check_output(
        ["git", "--no-pager", "rev-parse", "--verify", "HEAD"], cwd=_REPO
    ).decode("ascii").strip()


@lru_cache(maxsize=None)
def committed_template(path):
    relative = Path(path)
    if relative.is_absolute():
        relative = relative.relative_to(_REPO)
    if ".." in relative.parts or relative.name != "config.yaml" or relative.parts[:2] != ("examples", "live"):
        raise ValueError("Only committed public live templates may be loaded")
    content = subprocess.check_output(
        ["git", "--no-pager", "show", f"{_revision()}:{relative.as_posix()}"], cwd=_REPO
    )
    return content.decode("utf-8-sig", errors="strict")


def committed_ctp_config_paths(folder):
    if folder not in ("007_ctp_direct", "007_ctp_gateway"):
        raise ValueError("Unexpected template directory")
    prefix = f"examples/live/{folder}/"
    raw = subprocess.check_output(
        ["git", "--no-pager", "ls-tree", "-rz", "--name-only", _revision(), "--", prefix],
        cwd=_REPO,
    )
    result = []
    for item in raw.split(b"\0"):
        if not item:
            continue
        relative = Path(item.decode("utf-8", errors="strict"))
        if relative.name == "config.yaml" and len(relative.parts) == 5:
            result.append(_REPO / relative)
    return sorted(result)
