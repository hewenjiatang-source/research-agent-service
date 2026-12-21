#!/usr/bin/env python3
"""Create the log-based metrics, email channel, alert policies and dashboard in monitoring/.

    python scripts/setup_monitoring.py --project PROJECT_ID --email you@example.com [--dry-run] [--replace]

Safe to run again: metrics are updated in place; a policy or dashboard that already exists
(same display name) is kept, or recreated with --replace. Uses your gcloud login.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "monitoring"
GCLOUD = shutil.which("gcloud") or str(Path.home() / "google-cloud-sdk/bin/gcloud")


def gcloud(*args, check=True) -> subprocess.CompletedProcess:
    return subprocess.run([GCLOUD, *args], capture_output=True, text=True, check=check)


def api(method: str, url: str, body: dict | None = None) -> dict:
    token = gcloud("auth", "print-access-token").stdout.strip()
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def say(dry: bool, msg: str) -> None:
    print(("[dry-run] " if dry else "") + msg)


def setup_metrics(project: str, dry: bool) -> None:
    for f in sorted((ROOT / "metrics").glob("*.yaml")):
        name = f.stem
        exists = gcloud("logging", "metrics", "describe", name, "--project", project, check=False).returncode == 0
        verb = "update" if exists else "create"
        say(dry, f"metric {name}: {verb}")
        if not dry:
            gcloud("logging", "metrics", verb, name, "--project", project, "--config-from-file", str(f))


def setup_channel(project: str, email: str, dry: bool) -> str:
    base = f"https://monitoring.googleapis.com/v3/projects/{project}/notificationChannels"
    for ch in api("GET", base).get("notificationChannels", []):
        if ch.get("type") == "email" and ch.get("labels", {}).get("email_address") == email:
            say(dry, f"email channel for {email}: exists")
            return ch["name"]
    say(dry, f"email channel for {email}: create")
    if dry:
        return f"projects/{project}/notificationChannels/DRY_RUN"
    ch = api("POST", base, {"type": "email", "displayName": "research-agent alerts",
                            "labels": {"email_address": email}})
    return ch["name"]


def _existing(kind: str, project: str) -> dict[str, str]:
    out = gcloud("monitoring", kind, "list", "--project", project, "--format=json").stdout
    return {item["displayName"]: item["name"] for item in json.loads(out or "[]")}


def setup_policies(project: str, channel: str, dry: bool, replace: bool) -> None:
    existing = _existing("policies", project)
    for f in sorted((ROOT / "alerts").glob("*.json")):
        policy = json.loads(f.read_text().replace("${CHANNEL}", channel))
        name = policy["displayName"]
        if name in existing and not replace:
            say(dry, f"alert '{name}': exists, kept (use --replace to recreate)")
            continue
        say(dry, f"alert '{name}': {'recreate' if name in existing else 'create'}")
        if dry:
            continue
        if name in existing:
            gcloud("monitoring", "policies", "delete", existing[name], "--project", project, "--quiet")
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tmp:
            json.dump(policy, tmp)
        # A new log-based metric can take a minute before alerts accept it.
        for attempt in range(6):
            r = gcloud("monitoring", "policies", "create", "--project", project,
                       "--policy-from-file", tmp.name, check=False)
            if r.returncode == 0:
                break
            if attempt == 5:
                sys.exit(f"could not create '{name}':\n{r.stderr}")
            print("  metric not ready yet, retrying in 20 s")
            time.sleep(20)


def setup_dashboard(project: str, dry: bool, replace: bool) -> None:
    f = ROOT / "dashboard.json"
    name = json.loads(f.read_text())["displayName"]
    existing = _existing("dashboards", project)
    if name in existing and not replace:
        say(dry, f"dashboard '{name}': exists, kept (use --replace to recreate)")
        return
    say(dry, f"dashboard '{name}': {'recreate' if name in existing else 'create'}")
    if dry:
        return
    if name in existing:
        gcloud("monitoring", "dashboards", "delete", existing[name], "--project", project, "--quiet")
    gcloud("monitoring", "dashboards", "create", "--project", project, "--config-from-file", str(f))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--project", required=True)
    ap.add_argument("--email", required=True, help="where alert emails go")
    ap.add_argument("--dry-run", action="store_true", help="print what would change, change nothing")
    ap.add_argument("--replace", action="store_true", help="recreate existing alert policies and dashboard")
    a = ap.parse_args()
    try:
        setup_metrics(a.project, a.dry_run)
        channel = setup_channel(a.project, a.email, a.dry_run)
        setup_policies(a.project, channel, a.dry_run, a.replace)
        setup_dashboard(a.project, a.dry_run, a.replace)
    except subprocess.CalledProcessError as e:
        sys.exit(f"gcloud failed: {' '.join(e.cmd[1:4])}\n{e.stderr}")
    print("done" if not a.dry_run else "dry run: nothing changed")


if __name__ == "__main__":
    main()
