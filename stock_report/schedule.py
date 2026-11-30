"""Resolve the scheduled time of a GitHub Actions run."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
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


def main() -> None:
    api = os.environ["GITHUB_API_URL"]
    repo = os.environ["GITHUB_REPOSITORY"]
    run_id = os.environ["GITHUB_RUN_ID"]
    request = Request(f"{api}/repos/{repo}/actions/runs/{run_id}", headers={
        "Accept": "application/vnd.github+json",
        "Authorization": "Bearer " + os.environ["GH_TOKEN"],
    })
    with urlopen(request, timeout=20) as response:
        created_at = datetime.fromisoformat(json.load(response)["created_at"])
    cron = os.environ["GITHUB_SCHEDULE"]
    planned = planned_time(cron, created_at)
    shanghai = ZoneInfo("Asia/Shanghai")
    print(f"cron={cron!r} | 计划触发={planned.astimezone(shanghai).isoformat()} | "
          f"GitHub 创建运行={created_at.astimezone(shanghai).isoformat()} | "
          f"执行时间={datetime.now(shanghai).isoformat()}")
    with Path(os.environ["GITHUB_ENV"]).open("a", encoding="utf-8") as output:
        output.write(f"SCHEDULED_FOR={planned.isoformat()}\n")


if __name__ == "__main__":
    main()
