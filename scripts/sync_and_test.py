#!/usr/bin/env python
"""Run a test file against master and origin in isolated Git worktrees.

The input file is copied into each worktree, and the original checkout, index,
and stash are never modified. Test output is retained in uniquely named logs.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path


def get_git_root():
    return subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], check=True,
        capture_output=True, text=True,
    ).stdout.strip()


def _safe_target(checkout, relative):
    """Reject symlinks in every existing target component in this worktree."""
    root = checkout.resolve(strict=True)
    current = root
    for component in relative.parts:
        if component in ("", ".", ".."):
            raise ValueError("invalid path component in test path")
        current = current / component
        if current.is_symlink():
            raise ValueError(f"refusing symlink in test target: {current}")
    if not current.resolve().is_relative_to(root):
        raise ValueError("test target escapes its isolated worktree")
    return current


def sync_and_test(test_file_path, log_dir="logs"):
    try:
        root = Path(get_git_root()).resolve()
        source = Path(test_file_path)
        source = (source if source.is_absolute() else root / source).resolve()
        relative = source.relative_to(root)
        if not source.is_file():
            print(f"Error: Test file does not exist: {source}", file=sys.stderr)
            return False
        content = source.read_bytes()
        logs = Path(log_dir)
        if not logs.is_absolute():
            logs = root / logs
        logs.mkdir(parents=True, exist_ok=True)
        codes = []
        with tempfile.TemporaryDirectory(prefix="backtrader-branch-tests-") as temporary:
            for branch in ("master", "origin"):
                checkout = Path(temporary) / branch
                added = False
                try:
                    subprocess.run(
                        ["git", "worktree", "add", "--detach", str(checkout), branch],
                        cwd=root, check=True, capture_output=True, text=True,
                    )
                    added = True
                    target = _safe_target(checkout, relative)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    # Recheck immediately before writing after directories exist.
                    target = _safe_target(checkout, relative)
                    target.write_bytes(content)
                    env = os.environ.copy()
                    env["PYTHONPATH"] = str(checkout) + os.pathsep + env.get("PYTHONPATH", "")
                    with tempfile.NamedTemporaryFile(
                        mode="w", encoding="utf-8", dir=logs,
                        prefix=f"{source.stem}_{branch}_", suffix=".log", delete=False,
                    ) as log:
                        sha = subprocess.run(
                            ["git", "rev-parse", "HEAD"], cwd=checkout,
                            check=True, capture_output=True, text=True,
                        ).stdout.strip()
                        command = [sys.executable, "-u", str(target)]
                        log.write(f"Branch: {branch}\nCommit: {sha}\n")
                        log.write(f"Source: {source}\nTarget: {target}\n")
                        log.write(f"Working directory: {checkout}\n")
                        log.write(f"Command (JSON argv): {json.dumps(command)}\n")
                        log.write(f"Started (UTC): {datetime.now(timezone.utc).isoformat()}\n\n")
                        log.flush()
                        result = subprocess.run(
                            command, cwd=checkout,
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", check=False,
                        )
                        log.write(result.stdout)
                        log.write(f"\nExit code: {result.returncode}\n")
                        print(result.stdout, end="")
                        print(f"{branch}: exit {result.returncode}; log: {log.name}")
                        codes.append(result.returncode)
                finally:
                    if added:
                        subprocess.run(
                            ["git", "worktree", "remove", "--force", str(checkout)],
                            cwd=root, check=True, capture_output=True, text=True,
                        )
        return len(codes) == 2 and all(code == 0 for code in codes)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"Branch test failed: {exc}", file=sys.stderr)
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("test_file", help="Repository-relative or absolute test file")
    return 0 if sync_and_test(parser.parse_args().test_file) else 1


if __name__ == "__main__":
    sys.exit(main())
