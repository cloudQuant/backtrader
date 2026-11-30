#!/usr/bin/env python
"""Run a Python test script with a retained log; --both uses isolated worktrees."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path


def run_with_logging(script_path, log_dir="logs", branch_name=None):
    """Execute using the current interpreter and write a unique, non-destructive log."""
    script = Path(script_path).resolve()
    if not script.is_file():
        print(f"Test file does not exist: {script}", file=sys.stderr)
        return 1, None
    directory = Path(log_dir)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=directory,
        prefix=f"{script.stem}_", suffix=".log", delete=False,
    ) as log:
        try:
            if branch_name is None:
                try:
                    branch = subprocess.run(
                        ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                        capture_output=True, text=True, check=False,
                    )
                    branch_name = branch.stdout.strip() if branch.returncode == 0 else "unknown"
                except OSError:
                    branch_name = "unknown"
            command = [sys.executable, "-u", str(script)]
            log.write(f"Branch: {branch_name}\nSource: {script}\n")
            log.write(f"Working directory: {Path.cwd()}\n")
            log.write(f"Command (JSON argv): {json.dumps(command)}\n")
            log.write(f"Started (UTC): {datetime.now(timezone.utc).isoformat()}\n\n")
            log.flush()
            result = subprocess.run(
                command,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                encoding="utf-8", errors="replace", check=False,
                env={**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"},
            )
            print(result.stdout, end="")
            log.write(result.stdout)
            log.write(f"\nExit code: {result.returncode}\n")
            return result.returncode, log.name
        except OSError as exc:
            log.write(f"Execution error: {exc}\n")
            return 1, log.name


def run_on_both_branches(script_path, log_dir="logs"):
    if __package__:
        from .sync_and_test import sync_and_test
    else:
        from sync_and_test import sync_and_test

    return sync_and_test(script_path, log_dir)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("test_script")
    parser.add_argument("--both", action="store_true")
    args = parser.parse_args()
    if args.both:
        return 0 if run_on_both_branches(args.test_script) else 1
    code, log = run_with_logging(args.test_script)
    if log:
        print(f"Log: {log}")
    return code


if __name__ == "__main__":
    sys.exit(main())
