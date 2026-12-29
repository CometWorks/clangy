"""Preview, apply or undo the move to Vikunja's project indexes. Stop Clangy before applying or restoring."""

import argparse
import json
import os
import re
from collections import Counter
from pathlib import Path

from clangy.config import Config
from clangy.tracker import TITLE_RE, Project, Tracker, TrackerError, document_id, parse_header

# Keep archive paths, URLs, markup and historical ids in the metadata intact.
REFERENCE = re.compile(
    r"https?://[^\s<>]+|<[^>]+>|(?:tickets|notes)/\S+?\.md|\b(?:(?:vikunja|legacy):)?(?:N|DIS)-\d{4}\b"
)


def preserved_fields(task: dict) -> dict:
    fields = {k: task.get(k) for k in ("id", "index", "project_id", "done", "priority", "bucket_id", "due_date")}
    for name in ("labels", "attachments", "assignees"):
        fields[name] = sorted(item["id"] for item in task.get(name) or [])
    fields["related_tasks"] = {
        kind: sorted(item["id"] for item in items) for kind, items in (task.get("related_tasks") or {}).items() if items
    }
    return fields


def preview(tasks: list[dict], note_label: str) -> list[dict]:
    project = Project(tasks, note_label)
    changes = []
    counts = Counter()

    def rewrite(match):
        old = match[0]
        if old in project.aliases:
            counts["note refs" if old.startswith("N-") else "ticket refs"] += 1
            return project.aliases[old]
        return old

    for key, entry in sorted(project.docs.items(), reverse=True):
        task = entry.task
        description = task["description"]
        meta = parse_header(description)
        if meta.get("kind"):
            continue
        match = TITLE_RE.match(task["title"])
        if not match:
            continue
        old = match[1]
        if not meta.get("created") or not meta.get("thread") or not entry.title.strip():
            raise TrackerError(f"{key}: missing Clangy header or title")
        if (match[2] == "N") != (entry.kind == "note"):
            raise TrackerError(f"{key}: inconsistent note label")
        if entry.kind == "note" and not any(l["title"] == note_label for l in task.get("labels") or []):
            raise TrackerError(f"{key}: missing note label")
        head, end, body = description.partition("</ul>")
        extra = f"<li>kind: {entry.kind}</li>"
        if old != key:
            if "renamed_from" in meta:
                raise TrackerError(f"{key}: already has an older id")
            extra += f"<li>renamed_from: {old}</li>"
            counts[f"{entry.kind} aliases"] += 1
        counts[entry.kind] += 1
        after = {"title": entry.title, "description": head + extra + end + REFERENCE.sub(rewrite, body)}
        changes.append(
            {
                "id": task["id"],
                "index": task["index"],
                "before": {k: task[k] for k in after},
                "after": after,
                "preserved": preserved_fields(task),
            }
        )
    print(f"{len(changes)} changes, {dict(counts)}, {len(project.aliases.keys() & project.docs.keys())} ambiguous ids")
    return changes


def verify_preserved(task: dict, change: dict) -> None:
    for field, value in preserved_fields(task).items():
        if value != change["preserved"][field]:
            raise TrackerError(f"{document_id(task)}: {field} changed since backup")


def migrate(tracker: Tracker, backup: Path | None, restore=False):
    project = tracker.config.project
    if backup is None:
        preview(tracker.tasks(), tracker.config.note_label)
        return
    if not restore and not backup.exists():
        changes = preview(tracker.tasks(), tracker.config.note_label)
        if not changes:
            return
        with open(backup, "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as f:
            json.dump({"url": tracker.url, "project": project, "changes": changes}, f)
            f.flush()
            os.fsync(f.fileno())
    snapshot = json.loads(backup.read_text())
    if (snapshot["url"], snapshot["project"]) != (tracker.url, project):
        raise TrackerError("Backup belongs to a different project")
    source, target = ("after", "before") if restore else ("before", "after")
    changes = snapshot["changes"]
    written = 0
    for change in reversed(changes) if restore else changes:
        path = f"/tasks/{change['id']}"
        task = tracker.api("GET", path)
        if (task["project_id"], task["index"]) != (project, change["index"]):
            raise TrackerError(f"{path}: task moved")
        current = {k: task[k] for k in change[source]}
        if current != change[target]:
            if current != change[source]:
                raise TrackerError(f"{path}: title or description changed since backup")
            verify_preserved(task, change)
            tracker.api("POST", path, {**task, **change[target]})
            task = tracker.api("GET", path)
            written += 1
        if any(task[k] != v for k, v in change[target].items()):
            raise TrackerError(f"{path}: read-back failed")
        verify_preserved(task, change)
    print(f"{written} updated, {len(changes)-written} already correct")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", type=Path, metavar="BACKUP")
    mode.add_argument("--restore", type=Path, metavar="BACKUP")
    args = parser.parse_args()
    config = Config.load(args.config)
    if not config.tasks:
        raise SystemExit("Missing [tasks] configuration")
    tracker = Tracker(config.tasks, config.data_dir / "tickets", config.data_dir / "notes")
    migrate(tracker, args.apply or args.restore, bool(args.restore))


if __name__ == "__main__":
    main()
