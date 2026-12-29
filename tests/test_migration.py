import gzip
import runpy
import sys
from pathlib import Path

import pytest

from clangy.config import TasksConfig
from clangy.store import Store
from clangy.tracker import Tracker, TrackerError, header_html, parse_header
from tests.fakes import FakeVikunja

SCRIPT = Path(__file__).parent.parent / "scripts" / "migrate-tickets-to-vikunja.py"


def test_migration_copies_tickets_notes_reports_and_work_logs(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    store = Store(workspace, tmp_path / "records")
    log = tmp_path / "1015-info.log"
    log.write_text("2026-10-17 INFO all good\n" * 20000)
    meta = {"thread": "https://discord.com/channels/1/1015", "game": "se1"}
    store.create("ticket", "Crash", "## Summary\n\nIt crashes. See N-0002.", meta, [(log, "Pulsar log")])
    store.add_report("DIS-0001", "Same here", meta)
    store.log_work("DIS-0001", "2026-10-15: Fixed in Bugfixes 1.7.0", "Close", {})
    (workspace / "tickets" / "DIS-0001.md").rename(workspace / "tickets" / "completed" / "DIS-0001.md")
    store.create("ticket", "Dropped", "Body", {})
    (workspace / "tickets" / "DIS-0002.md").rename(workspace / "tickets" / "canceled" / "DIS-0002.md")
    store.create("note", "Finding", "Duplicates DIS-0002.", {"game": "se2"})
    config = tmp_path / "clangy.toml"
    vikunja = FakeVikunja()
    try:
        config.write_text(
            f'data_dir = "{tmp_path}"\nworkspace_dir = "{workspace}"\nbackends = []\n'
            f'[tasks]\nurl = "{vikunja.url}"\nproject = 8\napi_key = "key"\n'
        )
        monkeypatch.setattr("clangy.store.utc_now", lambda: "2026-12-29T01:00:00Z")
        for _ in range(2):  # The second run skips what is there
            monkeypatch.setattr(sys, "argv", ["migrate", "--config", str(config)])
            runpy.run_path(str(SCRIPT), run_name="__main__")
        titles = [t["title"] for t in vikunja.tasks.values()]
        assert titles == ["Crash", "Dropped", "Finding"]
        first, second, note = vikunja.tasks[1], vikunja.tasks[2], vikunja.tasks[3]
        assert first["done"] and second["done"] and [l["title"] for l in second["labels"]] == ["cancelled"]
        assert "<li>notes: N-0001</li>" in first["description"] and "<h2>Summary</h2>" in first["description"]
        assert "tickets/completed/DIS-0001.md) on 2026-12-29" in first["description"]
        assert "on 2026-12-29" in note["description"]
        [(task_id, name, content)] = vikunja.uploads
        assert (task_id, name) == (1, "1015-info.log.gz") and gzip.decompress(content) == log.read_bytes()
        files, report, work_log = [c["comment"] for c in vikunja.comments[1]]
        assert files.startswith("<p><strong>Note N-0001: Files of DIS-0001</strong></p>")
        assert report.startswith("<p><strong>Report</strong></p>") and "Same here" in report
        assert "Fixed in Bugfixes 1.7.0" in work_log
        assert not note["done"] and [l["title"] for l in note["labels"]] == ["se2", "note"]
        assert [x["id"] for x in note["related_tasks"]["related"]] == [1, 2]
        assert vikunja.bucket_of == {3: 36}
        tracker = Tracker(TasksConfig(url=vikunja.url, project=8, api_key="key"), tmp_path / "tickets", tmp_path / "n")
        assert tracker.ticket_threads() == {"DIS-0001": "https://discord.com/channels/1/1015"}
        assert (tmp_path / "tickets" / "canceled" / "DIS-0002.md").exists()
        assert (tmp_path / "notes" / "DIS-0003.md").exists()
    finally:
        vikunja.close()


def test_raw_attachments_are_swapped_for_gzipped_copies(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    store = Store(workspace, tmp_path / "records")
    log = tmp_path / "1015-info.log"
    log.write_text("2026-10-17 INFO all good\n" * 20000)
    store.create("ticket", "Crash", "Body", {}, [(log, "Pulsar log")])
    config = tmp_path / "clangy.toml"
    vikunja = FakeVikunja()
    try:
        config.write_text(
            f'data_dir = "{tmp_path}"\nworkspace_dir = "{workspace}"\nbackends = []\n'
            f'[tasks]\nurl = "{vikunja.url}"\nproject = 8\napi_key = "key"\n'
        )
        vikunja.add("DIS-0001: Crash")
        vikunja.handle("PUT", "/api/v1/tasks/1/attachments", _multipart("1015-info.log", log.read_bytes()), {})
        monkeypatch.setattr(sys, "argv", ["migrate", "--config", str(config)])
        runpy.run_path(str(SCRIPT), run_name="__main__")
        assert [a["file"]["name"] for a in vikunja.tasks[1]["attachments"]] == ["1015-info.log.gz"]
        assert gzip.decompress(vikunja.uploads[-1][2]) == log.read_bytes()
    finally:
        vikunja.close()


def _multipart(name: str, content: bytes) -> bytes:
    return (
        f'--b\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\n\r\n'.encode()
        + content
        + b"\r\n--b--\r\n"
    )


def test_project_migration_is_resumable_and_reversible(tmp_path, monkeypatch):
    migrate = runpy.run_path(str(SCRIPT.with_name("migrate-project-ids.py")))["migrate"]
    fake = FakeVikunja()
    try:
        tracker = Tracker(
            TasksConfig(url=fake.url, project=8, api_key="test"), tmp_path / "tickets", tmp_path / "notes"
        )
        header = header_html({"created": "2026-10-17", "thread": "https://discord.com/channels/1/1"})
        fake.add("N-0025: Diagnosis", header + "<p>notes/N-0025.md and DIS-0001</p>", labels=("note",))
        fake.add(
            "DIS-0001: Crash",
            header + "<p>See N-0025 and DIS-0002, vikunja:DIS-0001, legacy:DIS-0002</p>",
            labels=("se1",),
        )
        fake.add("DIS-0002: Hang", header + "<p>DIS-0001</p>", done=True)
        fake.add("Unrelated")
        tracker.comment(2, "<p>Original DIS-0001</p>")
        tracker.relate(2, {1})
        original = tracker.tasks()
        backup = tmp_path / "old.json"
        migrate(tracker, None)
        assert tracker.tasks() == original
        api = tracker.api

        def fail(method, path, *args, **kwargs):
            if path == "/tasks/2" and method == "POST":
                raise TrackerError("offline")
            return api(method, path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(tracker, "api", fail)
            with pytest.raises(TrackerError, match="offline"):
                migrate(tracker, backup)
        assert backup.stat().st_mode & 0o777 == 0o600
        assert fake.tasks[3]["title"] == "Hang"
        migrate(tracker, backup)
        migrate(tracker, backup)
        assert [t["title"] for t in tracker.tasks()] == ["Diagnosis", "Crash", "Hang", "Unrelated"]
        assert parse_header(fake.tasks[2]["description"])["renamed_from"] == "DIS-0001"
        assert fake.tasks[2]["description"].endswith(
            "<p>See DIS-0001 and DIS-0003, vikunja:DIS-0001, legacy:DIS-0002</p>"
        )
        assert fake.tasks[1]["description"].endswith("<p>notes/N-0025.md and DIS-0002</p>")
        assert tracker.refresh() == 3
        assert "related: DIS-0001" in (tracker.tickets_mirror / "DIS-0002.md").read_text()
        assert (tracker.notes_mirror / "DIS-0001.md").exists()
        assert fake.comments[2][0]["comment"] == "<p>Original DIS-0001</p>"
        links = fake.tasks[2].pop("related_tasks")
        with pytest.raises(TrackerError, match="related_tasks"):
            migrate(tracker, backup)
        fake.tasks[2]["related_tasks"] = links
        fake.tasks[1]["title"] = "Manual edit"
        with pytest.raises(TrackerError, match="changed since backup"):
            migrate(tracker, backup, restore=True)
        fake.tasks[1]["title"] = "Diagnosis"
        migrate(tracker, backup, restore=True)
        assert tracker.tasks() == original
    finally:
        fake.close()


def test_archive_import_links_by_original_number_even_when_a_note_has_that_index(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    store = Store(workspace, tmp_path / "records")
    store.create("ticket", "Crash", "Body", {})
    store.create("note", "Diagnosis", "Explains DIS-0001.", {})
    fake = FakeVikunja()
    try:
        fake.add("N-0025: Earlier note", labels=("note",))
        config = tmp_path / "config.toml"
        config.write_text(
            f'data_dir = "{tmp_path}"\nworkspace_dir = "{workspace}"\nbackends = []\n'
            f'[tasks]\nurl = "{fake.url}"\nproject = 8\napi_key = "key"\n'
        )
        monkeypatch.setattr(sys, "argv", ["migrate", "--config", str(config)])
        for _ in range(2):
            runpy.run_path(str(SCRIPT), run_name="__main__")
        assert [t["title"] for t in fake.tasks.values()] == ["N-0025: Earlier note", "Crash", "Diagnosis"]
        assert [t["id"] for t in fake.tasks[3]["related_tasks"]["related"]] == [2]
        assert "renamed_from: DIS-0001" in (tmp_path / "tickets" / "DIS-0002.md").read_text()
        store.create("ticket", "Second crash", "Body", {})
        runpy.run_path(str(SCRIPT), run_name="__main__")
        assert fake.tasks[4]["title"] == "Second crash"
    finally:
        fake.close()
