"""Persist renewed Longbridge credentials in repository Actions Secrets."""

import argparse
import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
from time import sleep

from .config import value
from .providers import longbridge

ACCESS_SECRET = "LONGBRIDGE_ACCESS_TOKEN"
OAUTH_SECRET = "LONGBRIDGE_OAUTH_TOKEN_CACHE_B64"
LEGACY_RENEWAL_INTERVAL = timedelta(days=7)


class SecretMaintenanceError(RuntimeError):
    """A diagnostic that is safe to include in the job log."""


def gh(args: list[str], *, token: str, body: str | None = None) -> str:
    env = dict(os.environ, GH_TOKEN=token, GH_DEBUG="", GH_PROMPT_DISABLED="1")
    result = subprocess.run(
        ["gh", *args], input=body, stdin=subprocess.DEVNULL if body is None else None,
        capture_output=True, text=True, encoding="utf-8", timeout=20, env=env,
    )
    if result.returncode:
        # CLI diagnostics may contain credentials. Keep them out of Actions logs.
        operation = "写入仓库 Secret" if body is not None else "读取 GitHub 元数据"
        raise SecretMaintenanceError(f"{operation}失败，请检查 GitHub 凭证、仓库权限和网络")
    return result.stdout


def api(path: str, token: str) -> dict:
    return json.loads(gh(["api", path], token=token))


def updated_at(repo: str, secret: str, token: str) -> datetime:
    return datetime.fromisoformat(api(f"repos/{repo}/actions/secrets/{secret}", token)["updated_at"])


def save_secret(repo: str, secret: str, new_value: str, token: str) -> None:
    if not new_value or "\n" in new_value or "\r" in new_value:
        raise ValueError("Longbridge 返回了无效的凭证")
    print(f"::add-mask::{new_value.replace('%', '%25')}", flush=True)
    # gh obtains the repository public key and encrypts the value from stdin.
    for attempt in range(3):
        try:
            gh(["secret", "set", secret, "--repo", repo], token=token, body=new_value)
            print(f"已更新仓库 Secret {secret}")
            return
        except (SecretMaintenanceError, subprocess.TimeoutExpired):
            if attempt == 2:
                raise
            sleep(2 ** attempt)


def write_runner_value(file: str, name: str, content: str) -> None:
    with Path(os.environ[file]).open("a", encoding="utf-8") as handle:
        handle.write(f"{name}={content}\n")


def prepare(repo: str, token: str) -> None:
    client = longbridge.oauth_client_id()
    if client:
        if not value(OAUTH_SECRET):
            return
        secret = OAUTH_SECRET
    elif all(value(name) for name in ("LONGBRIDGE_APP_KEY", "LONGBRIDGE_APP_SECRET", ACCESS_SECRET)):
        secret = ACCESS_SECRET
    else:
        return

    run_id = os.environ["GITHUB_RUN_ID"]
    created = datetime.fromisoformat(api(f"repos/{repo}/actions/runs/{run_id}", os.environ["LB_ACTIONS_TOKEN"])["created_at"])
    last_update = updated_at(repo, secret, token)
    if last_update >= created:
        # Repository secrets are read when queued. Use the original creation
        # time as a conservative lower bound when a run is retried.
        write_runner_value("GITHUB_ENV", "LONGBRIDGE_SKIP_STALE_CREDENTIALS", "true")
        print("::warning::此运行排队后 Longbridge Secret 已更新，将使用备用行情源")
        return

    if secret == OAUTH_SECRET:
        longbridge.decode_oauth_cache(value(secret))
        write_runner_value("GITHUB_OUTPUT", "oauth_updated_at", last_update.isoformat())
        return

    if datetime.now(timezone.utc) - last_update < LEGACY_RENEWAL_INTERVAL:
        return
    config = longbridge.build_config()
    renewed = config.refresh_access_token()
    if updated_at(repo, secret, token) != last_update:
        raise SecretMaintenanceError("本次续期期间 Access Token Secret 已被其他操作更新，已停止覆盖")
    save_secret(repo, secret, renewed, token)
    write_runner_value("GITHUB_ENV", "LONGBRIDGE_RENEWED_ACCESS_TOKEN", renewed)


def save_oauth(repo: str, token: str) -> None:
    initial = longbridge.decode_oauth_cache(value(OAUTH_SECRET))
    cache = longbridge.oauth_cache_path(longbridge.oauth_client_id())
    if not cache.is_file():
        return
    current = cache.read_bytes()
    if current == initial:
        return
    encoded = base64.b64encode(current).decode("ascii")
    if json.loads(longbridge.decode_oauth_cache(encoded)) == json.loads(initial):
        return
    expected_update = datetime.fromisoformat(os.environ["LB_OAUTH_UPDATED_AT"])
    if updated_at(repo, OAUTH_SECRET, token) != expected_update:
        raise SecretMaintenanceError("本次运行期间 OAuth Secret 已被其他操作更新，已停止覆盖")
    save_secret(repo, OAUTH_SECRET, encoded, token)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "save-oauth"))
    args = parser.parse_args()
    token = value("LONGBRIDGE_SECRET_WRITER_TOKEN")
    if not token:
        return 0
    operation = prepare if args.phase == "prepare" else save_oauth
    try:
        operation(os.environ["GITHUB_REPOSITORY"], token)
    except Exception as exc:
        # SDK errors and subprocess exceptions can contain credential-bearing data.
        detail = str(exc) if isinstance(exc, SecretMaintenanceError) else type(exc).__name__
        print(f"::error::Longbridge 凭证维护失败（{detail}）")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
