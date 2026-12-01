"""Resolve the scheduled time of a GitHub Actions run."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo


def planned_time(cron: str, created_at: datetime) -> datetime:
    """Find the latest matching UTC slot at or before run creation."""
    # The repository uses fixed hours/minutes and a single weekday or range.
    match = re.fullmatch(r"(\d{1,2})\s+(\d{1,2})\s+\*\s+\*\s+([0-6])(?:-([0-6]))?", cron.strip())
    if match is None:
        raise ValueError(f"不支持的定时 cron 表达式：{cron!r}")
    minute, hour, first = (int(value) for value in match.groups()[:3])
    last = int(match[4]) if match[4] else first
    if first > last or created_at.utcoffset() is None:
        raise ValueError("无效的 cron 星期范围或 GitHub 运行创建时间")
    created_at = created_at.astimezone(timezone.utc)
    slot = created_at.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if slot > created_at:
        slot -= timedelta(days=1)
    while not first <= slot.isoweekday() % 7 <= last:
        slot -= timedelta(days=1)
    return slot


def _run_created_at() -> datetime:
    api = os.environ["GITHUB_API_URL"]
    repo = os.environ["GITHUB_REPOSITORY"]
    run_id = os.environ["GITHUB_RUN_ID"]
    request = Request(f"{api}/repos/{repo}/actions/runs/{run_id}", headers={
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer " + os.environ["GH_TOKEN"],
    })
    with urlopen(request, timeout=5) as response:
        created_at = datetime.fromisoformat(json.load(response)["created_at"])
    if created_at.utcoffset() is None:
        raise ValueError("GitHub 运行创建时间缺少时区")
    return created_at


def main() -> None:
    cron = os.environ["GITHUB_SCHEDULE"]
    shanghai = ZoneInfo("Asia/Shanghai")
    started_at = datetime.now(shanghai)
    try:
        reference = _run_created_at()
        source = "GitHub 运行创建时间"
    except (OSError, HTTPException, KeyError, TypeError, ValueError) as exc:
        error = f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__
        print(f"::warning::无法读取 GitHub 运行创建时间（{error}），按步骤启动时间和 cron 推算")
        reference = started_at
        source = "步骤启动时间（估算）"
    planned = planned_time(cron, reference)
    print(f"cron={cron!r} | 计划触发={planned.astimezone(shanghai).isoformat()} | "
          f"推算依据={source} {reference.astimezone(shanghai).isoformat()} | "
          f"执行时间={started_at.isoformat()}")
    with Path(os.environ["GITHUB_ENV"]).open("a", encoding="utf-8") as output:
        output.write(f"SCHEDULED_FOR={planned.isoformat()}\n")


if __name__ == "__main__":
    main()
