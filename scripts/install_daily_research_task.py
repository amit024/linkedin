#!/usr/bin/env python3
"""Register a Windows Task Scheduler job for one daily Publora feed-post draft.

Usage:
    python scripts/install_daily_research_task.py --time 10:00 --schedule-at 11:00
    python scripts/install_daily_research_task.py --time 10:00 --schedule-at 11:00 --days 7

The task schedules a LinkedIn feed post via Publora. It does not publish
immediately; the scheduled post can be reviewed or cancelled in Publora.
"""
from __future__ import annotations

import argparse
from datetime import datetime
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "research_to_article.py"
TASK_NAME = "LinkedInSkillsDailyPubloraDraft"


def validate_time(value: str) -> str:
    try:
        return datetime.strptime(value, "%H:%M").strftime("%H:%M")
    except ValueError as exc:
        raise ValueError("time must use 24-hour HH:MM format") from exc


def build_task_action(
    python_executable: str,
    *,
    script: Path = SCRIPT,
    days: int = 7,
    schedule_at: str = "11:00",
) -> str:
    return subprocess.list2cmdline([
        python_executable,
        str(script),
        "--draft",
        "--publora-draft",
        "--image-if-useful",
        "--schedule-at",
        validate_time(schedule_at),
        "--days",
        str(days),
    ])


def install_daily_task(
    *,
    run_time: str,
    schedule_at: str = "11:00",
    days: int = 7,
    task_name: str = TASK_NAME,
) -> subprocess.CompletedProcess[str]:
    if os.name != "nt":
        raise OSError("Windows Task Scheduler is only available on Windows")
    run_time = validate_time(run_time)
    schedule_at = validate_time(schedule_at)
    if run_time >= schedule_at:
        raise ValueError("the task run time must be earlier than the post schedule time")
    if days < 1 or days > 3650:
        raise ValueError("days must be between 1 and 3650")
    action = build_task_action(sys.executable, days=days, schedule_at=schedule_at)
    return subprocess.run(
        [
            "schtasks.exe",
            "/Create",
            "/F",
            "/SC",
            "DAILY",
            "/TN",
            task_name,
            "/ST",
            run_time,
            "/TR",
            action,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--time", default="10:00", help="daily task start time in local 24-hour HH:MM format (default: 10:00)")
    parser.add_argument("--schedule-at", default="11:00", help="daily local feed-post time in 24-hour HH:MM format (default: 11:00)")
    parser.add_argument("--days", type=int, default=7, help="lookback window for eligible research (default: 7)")
    args = parser.parse_args(argv)
    try:
        result = install_daily_task(
            run_time=args.time,
            schedule_at=args.schedule_at,
            days=args.days,
        )
    except (OSError, ValueError) as exc:
        print(f"Could not install daily task: {exc}", file=sys.stderr)
        return 1
    if result.returncode:
        message = result.stderr.strip() or result.stdout.strip() or "schtasks.exe returned a non-zero exit code"
        print(f"Could not install daily task: {message}", file=sys.stderr)
        return result.returncode
    print(result.stdout.strip() or f"Installed {TASK_NAME} for {args.time} daily.")
    print(f"Task action: {build_task_action(sys.executable, days=args.days, schedule_at=args.schedule_at)}")
    print(
        f"Each run creates a post scheduled for {args.schedule_at} local time. "
        "The post is not published immediately. An image is generated only when "
        "the model recommends one; Pixfaro usage may incur charges."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
