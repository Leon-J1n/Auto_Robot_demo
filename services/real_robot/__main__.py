"""Replay a local sample or listen for platform and brain messages."""
import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import threading
from uuid import uuid4
from zipfile import ZipFile

from .planner import preview
from .receiver import Sessions, create_server, encode


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def sample_event(source, task_key):
    if source.is_file() and source.suffix.lower() == ".json":
        return read(source)
    names = ("device_config", "observation")
    if source.is_dir():
        data = {name: read(source / (name + ".json")) for name in names}
    else:
        with ZipFile(source) as archive:
            prefix = "json/" if "json/device_config.json" in archive.namelist() else "RobotAgent_Server/json/"
            data = {}
            for name in names:
                item = archive.getinfo(prefix + name + ".json")
                if item.file_size > 32 * 1024 * 1024:
                    raise ValueError("sample exceeds 32 MiB")
                data[name] = json.loads(archive.read(item))
    if data["observation"]["revision"] != 1:
        raise ValueError("use a developer_event JSON for subsequent observations")
    # An archive's plan/result are examples and never execution history.
    return dict(message_type="developer_event", recipient="atomic_action", event_type="task_started",
                event_id=uuid4().hex, task_key=task_key, observation_revision=1, result_revision=0,
                can_publish_plan=True, next_plan_revision=1, data=dict(data, result=None))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    offline = modes.add_parser("preview")
    offline.add_argument("--input", type=Path, required=True)
    offline.add_argument("--brain", type=Path, required=True)
    offline.add_argument("--output", type=Path, default=Path(".cache/real_robot/previews"))
    online = modes.add_parser("serve")
    online.add_argument("--host", default="127.0.0.1")
    online.add_argument("--port", type=int, default=8095)
    online.add_argument("--db", type=Path, default=Path(".cache/real_robot/sessions.sqlite3"))
    for mode in (offline, online):
        mode.add_argument("--profile", type=Path)
    args = parser.parse_args()
    profile = read(args.profile) if args.profile else None
    if args.mode == "preview":
        brain = read(args.brain)
        event = sample_event(args.input, brain["task_key"])
        report = preview(event, brain, profile)
        folder = args.output / uuid4().hex
        folder.mkdir(parents=True)
        for name, obj in (("summary", report), ("output", report.get("output")),
                          ("plan", report.get("output", {}).get("plan"))):
            if obj:
                (folder / (name + ".json")).write_text(
                    json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf8")
        print(encode({"status": report["status"], "folder": str(folder.resolve()),
                      "error": report.get("output", {}).get("error")}))
        return 0 if report["status"] == "preview_ready" else 1

    args.db.parent.mkdir(parents=True, exist_ok=True)
    sessions = Sessions(args.db, profile)
    with closing(sessions.db), create_server(
            (args.host, args.port), sessions, os.getenv("ROBOTS_DEVELOPER_KEY"),
            os.getenv("ROBOTS_BRAIN_KEY")) as server:
        stop = threading.Event()
        worker = threading.Thread(target=sessions.run, args=(stop,))
        worker.start()
        print(f"Preview only, listening at {server.server_address}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            sessions.wake.set()
            worker.join()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
