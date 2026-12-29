"""Tickets and notes in a Vikunja project, and their read-only Markdown copies for the sandbox.

Adapted from the Ticket Manager's `vklib.py`. Calls block, so the host runs them in a thread.
"""

import gzip
import html
import http.client
import json
import logging
import os
import re
import subprocess
import threading
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path

import markdown

from clangy.config import TasksConfig
from clangy.store import (
    CLOSED,
    KeptFile,
    StoreError,
    _check_text,
    _one_line,
    _targets,
    document,
    frontmatter,
    utc_now,
    write_file,
)

log = logging.getLogger(__name__)

TITLE_RE = re.compile(r"^((DIS|N)-\d{4}): (.*)$", re.S)
"""A prefix from before tickets and notes shared a project index."""
TICKET_REF_RE = re.compile(r"\b(?:(?:vikunja|legacy):)?DIS-\d{4}\b")
HEADER_RE = re.compile(r"<li>(\w+): (.*?)</li>")
LINK_RE = re.compile(r'<a href="([^"]*)"[^>]*>.*?</a>', re.S)
HEADER_KEYS = ("kind", "source_id", "created", "thread", "game", "notes", "ticket", "renamed_from", "severity")
"""Frontmatter fields kept in the list at the top of a task's description."""
PRIORITIES = {"low": 1, "medium": 2, "high": 3}


class TrackerError(StoreError):
    pass


def to_html(text: str) -> str:
    """Markdown as HTML. HTML in the text is escaped: it comes from Discord users through the model."""
    md = markdown.Markdown(extensions=["tables", "fenced_code", "sane_lists"])
    md.preprocessors.deregister("html_block")
    md.inlinePatterns.deregister("html")
    return md.convert(text)


def to_text(markup: str | None) -> str:
    """Vikunja's HTML as plain Markdown-ish text, for grep."""
    if not markup:
        return ""
    s = LINK_RE.sub(r"\1", markup)
    s = re.sub(r"(?i)<h([1-6])[^>]*>", lambda m: "#" * int(m[1]) + " ", s)
    s = re.sub(r"(?i)<br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</(li|tr)>\s*", "\n", s)
    s = re.sub(r"(?i)</(p|div|h[1-6]|pre|blockquote|ul|ol|table)>\s*", "\n\n", s)
    s = re.sub(r"(?i)<li[^>]*>", "- ", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


def header_html(meta: dict[str, str]) -> str:
    """The frontmatter fields as the list a task's description starts with; links stay clickable."""
    items = []
    for key in HEADER_KEYS:
        if value := _one_line(meta.get(key, "")):
            value = html.escape(value)
            if value.startswith("https://"):
                value = f'<a href="{value}">{value}</a>'
            items.append(f"<li>{key}: {value}</li>")
    return f"<ul>{''.join(items)}</ul>"


def parse_header(description: str) -> dict[str, str]:
    head = description.split("</ul>", 1)[0] if description.startswith("<ul>") else ""
    return {k: html.unescape(LINK_RE.sub(r"\1", v)) for k, v in HEADER_RE.findall(head)}


Upload = tuple[str, str, bytes]
"""A file as attached: its name, its line in the list of files, and its content."""


def files_html(uploads: list[Upload]) -> str:
    rows = "".join(f"<li><code>{html.escape(name)}</code>: {html.escape(line)}</li>" for name, line, _ in uploads)
    return f"<p>Attached files:</p><ul>{rows}</ul>"


def bash_variable(name: str) -> str:
    """A variable only an interactive bash has: the nas' ~/.bashrc exports the key there."""
    r = subprocess.run(
        ["bash", "-ic", f'printf "\\n%s" "${name}"'], capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    return r.stdout.rsplit("\n", 1)[-1].strip()


def document_id(task: dict) -> str:
    index = task.get("index")
    if type(index) is not int or not 1 <= index <= 9999:
        raise TrackerError(f"Task {task['id']} has invalid project index {index!r}")
    return f"DIS-{index:04d}"


@dataclass
class Entry:
    task: dict
    title: str
    kind: str
    meta: dict[str, str]


class Project:
    """One project snapshot. A historical number can also be another task's current number."""

    def __init__(self, tasks: list[dict], note_label: str):
        self.docs: dict[str, Entry] = {}
        self.aliases: dict[str, str] = {}
        self.by_task: dict[int, str] = {}
        for task in tasks:
            title = task["title"]
            meta = parse_header(task.get("description") or "")
            kind = meta.get("kind")
            old = TITLE_RE.match(title) if not kind else None
            if old:
                title = old[3]
                kind = "note" if old[2] == "N" else "ticket"
            if any(label["title"] == note_label for label in task.get("labels") or []):
                kind = "note"
            if kind not in ("ticket", "note"):
                continue
            key = document_id(task)
            if key in self.docs:
                raise TrackerError(f"Duplicate project index {key}")
            source = old[1] if old else meta.get("source_id")
            if source and source != key:
                meta.setdefault("renamed_from", source)
            alias = source or meta.get("renamed_from", "")
            if re.fullmatch(r"(?:DIS|N)-\d{4}", alias) and alias != key:
                if alias in self.aliases:
                    raise TrackerError(f"Duplicate historical id {alias}")
                self.aliases[alias] = key
            self.docs[key] = Entry(task, title, kind, meta)
            self.by_task[task["id"]] = key

    def resolve(self, reference: str, thread: str = "") -> str | None:
        mode, _, number = reference.rpartition(":")
        if not TICKET_REF_RE.fullmatch(reference):
            raise StoreError(f"not a ticket id: {reference}")
        current = number if number in self.docs and mode != "legacy" else None
        old = self.aliases.get(number) if mode != "vikunja" else None
        if current and old:

            def option(key: str) -> str:
                entry = self.docs[key]
                here = " (this thread)" if thread and entry.meta.get("thread") == thread else ""
                return f"vikunja:{key} ({entry.kind}, {entry.title}){here}"

            raise StoreError(f"Ambiguous {number}. Choose {option(current)} or {option(old)}.")
        return current or old

    def ticket(self, reference: str, thread: str = "") -> tuple[str, dict]:
        key = self.resolve(reference, thread)
        if not key or self.docs[key].kind != "ticket":
            raise StoreError(f"no such ticket: {reference}")
        return key, self.docs[key].task

    def mentions(self, text: str) -> set[int]:
        return {self.docs[key].task["id"] for ref in TICKET_REF_RE.findall(text) if (key := self.resolve(ref))}


class Tracker:
    """Tickets and notes share Vikunja's project index."""

    def __init__(self, config: TasksConfig, tickets_mirror: Path, notes_mirror: Path):
        self.config = config
        self.url = config.url.rstrip("/")
        self.tickets_mirror = tickets_mirror
        self.notes_mirror = notes_mirror
        self._key: str | None = config.api_key
        self._lock = threading.RLock()
        self._labels: dict[str, int] | None = None

    # HTTP

    def _token(self) -> str:
        if not self._key:
            self._key = os.environ.get(self.config.api_key_env, "").strip() or bash_variable(self.config.api_key_env)
        if not self._key:
            raise TrackerError(f"no Vikunja API key: set tasks.api_key or {self.config.api_key_env}")
        return self._key

    def api(self, method: str, path: str, body=None, *, data: bytes | None = None, content_type: str = ""):
        if body is not None:
            data, content_type = json.dumps(body).encode(), "application/json"
        request = urllib.request.Request(f"{self.url}/api/v1{path}", data=data, method=method)
        request.add_header("Authorization", "Bearer " + self._token())
        if content_type:
            request.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(request, timeout=self.config.timeout) as r:
                raw = r.read()
            return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")[:300]
            raise TrackerError(f"Vikunja {method} {path}: HTTP {e.code} {text}") from None
        except (OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeDecodeError) as e:
            raise TrackerError(f"Vikunja {method} {path}: {e}") from None

    def packed(self, data: bytes, name: str) -> tuple[bytes, str]:
        """The file as it is attached: gzipped if it's large text that compresses well, like a log."""
        if len(data) >= self.config.gzip_min_bytes and b"\0" not in data[:8192]:  # Images keep their preview
            packed = gzip.compress(data, 9, mtime=0)
            if len(packed) <= len(data) * 0.7:
                data, name = packed, name + ".gz"
        if len(data) > self.config.max_file_bytes:
            raise StoreError(f"{name} is larger than the {self.config.max_file_bytes // 1000**2} MB the tracker takes")
        return data, name

    def uploads(self, files: list[KeptFile]) -> list[Upload]:
        """The files packed for attaching, before anything is written, so a file too large stops the write."""
        out = []
        for (source, _), (target, line) in zip(files, _targets(files)):
            data, name = self.packed(source.read_bytes(), target)
            out.append((name, line, data))
        return out

    def upload(self, task_id: int, name: str, content: bytes) -> None:
        boundary = uuid.uuid4().hex
        head = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="files"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        )
        data = head.encode() + content + f"\r\n--{boundary}--\r\n".encode()
        result = self.api(
            "PUT", f"/tasks/{task_id}/attachments", data=data, content_type=f"multipart/form-data; boundary={boundary}"
        )
        # A failed upload can still answer HTTP 200
        if errors := (result or {}).get("errors"):
            raise TrackerError(f"Vikunja didn't take {name}: {errors}")

    # Vikunja objects

    def paged(self, path: str) -> list[dict]:
        """Every item of a list endpoint. The server caps per_page (50 on tasks.cometworks.se), so this reads pages
        until one is empty, or repeats what came already, as an endpoint without pages does."""
        out, seen, page = [], set(), 1
        while True:
            batch = self.api("GET", f"{path}?per_page=250&page={page}") or []
            new = [item for item in batch if item["id"] not in seen]
            if not new:
                return out
            out.extend(new)
            seen.update(item["id"] for item in new)
            page += 1

    def tasks(self) -> list[dict]:
        """Every task of the project, open and done."""
        return [t for t in self.paged("/tasks") if t["project_id"] == self.config.project]

    def comments(self, task_id: int) -> list[dict]:
        return self.paged(f"/tasks/{task_id}/comments")

    def comment(self, task_id: int, markup: str) -> None:
        self.api("PUT", f"/tasks/{task_id}/comments", {"comment": markup})

    def label(self, task_id: int, title: str) -> None:
        if self._labels is None:
            self._labels = {l["title"]: l["id"] for l in self.paged("/labels")}
        if title in self._labels:
            try:
                self.api("PUT", f"/tasks/{task_id}/labels", {"label_id": self._labels[title]})
            except TrackerError as e:
                if "HTTP 409" not in str(e):  # Already has it
                    raise
        else:
            log.warning("Vikunja has no label %r", title)

    def update(self, task_id: int, **fields) -> dict:
        # An update replaces the whole task, so it goes on top of the current one
        task = self.api("GET", f"/tasks/{task_id}")
        task.update(fields)
        return self.api("POST", f"/tasks/{task_id}", task)

    def attach(self, task_id: int, uploads: list[Upload]) -> None:
        for name, _, content in uploads:
            self.upload(task_id, name, content)

    # Tickets

    def project(self) -> Project:
        return Project(self.tasks(), self.config.note_label)

    def create(self, kind: str, title: str, body: str, meta: dict[str, str], files: list[KeptFile] = ()) -> str:
        if prefix := TITLE_RE.match(_one_line(title)):
            title = prefix[3]
        title, body = _check_text(title, body)
        uploads = self.uploads(files)
        with self._lock:
            project = self.project()
            for key, entry in project.docs.items():
                if (
                    entry.kind == kind
                    and entry.title == title
                    and not entry.task["done"]
                    and entry.meta.get("thread") == meta.get("thread")
                ):
                    raise TrackerError(f"{key} is already open for this title and thread.")
            links = project.mentions(body) if kind == "note" else set()
            description = header_html({"kind": kind, "created": utc_now(), **meta}) + to_html(body)
            if uploads:
                description += files_html(uploads)
            task = self.api(
                "PUT", f"/projects/{self.config.project}/tasks", {"title": title, "description": description}
            )
            try:
                doc_id = document_id(task)
                if kind == "ticket" and task["index"] < self.config.first_number:
                    raise TrackerError(f"{doc_id} is below first_number {self.config.first_number}")
                if doc_id in project.docs or doc_id in project.aliases:
                    raise TrackerError(f"{doc_id} already in use")
            except TrackerError as e:
                log.error("Created %s/tasks/%s: %s", self.url, task["id"], e)
                raise
            try:
                if kind == "note":
                    self.label(task["id"], self.config.note_label)
                if game := meta.get("game"):
                    self.label(task["id"], game)
                self.attach(task["id"], uploads)
                if kind == "note":
                    self.move_to_bucket(task["id"], self.config.notes_bucket)
                    self.relate(task["id"], links)
            except TrackerError as e:
                log.error("%s is created without its labels, files or links: %s", doc_id, e)
            self._refresh_after_write()
        return doc_id

    def move_to_bucket(self, task_id: int, title: str) -> None:
        """Moves the task into the bucket of that title on the project's Kanban board."""
        key = re.sub(r"[^a-z]", "", title.lower())  # "To-Do" is "todo"
        for view in self.api("GET", f"/projects/{self.config.project}/views") or []:
            if view["view_kind"] != "kanban":
                continue
            path = f"/projects/{self.config.project}/views/{view['id']}"
            for bucket in self.api("GET", f"{path}/tasks?per_page=1") or []:
                if re.sub(r"[^a-z]", "", bucket["title"].lower()) == key:
                    self.api("POST", f"{path}/buckets/{bucket['id']}/tasks", {"task_id": task_id})
                    return
        log.warning("The Kanban board has no bucket %r", title)

    def relate(self, task_id: int, others: set[int]) -> None:
        for other in sorted(others - {task_id}):
            try:
                self.api("PUT", f"/tasks/{task_id}/relations", {"other_task_id": other, "relation_kind": "related"})
            except TrackerError as e:
                if "HTTP 409" not in str(e):
                    raise

    def add_report(self, ticket_id: str, body: str, meta: dict[str, str], files: list[KeptFile] = ()) -> str:
        """Adds a repeated report of the same problem to an open ticket, as a comment."""
        _, body = _check_text("report", body)
        uploads = self.uploads(files)
        with self._lock:
            ticket_id, task = self.project().ticket(ticket_id, meta.get("thread", ""))
            if task["done"]:
                state = "canceled" if self._canceled(task) else "completed"
                raise StoreError(
                    f"{ticket_id} is {state}. If the problem came back, create a new ticket and name {ticket_id} in it."
                )
            markup = "<p><strong>Report</strong></p>" + header_html({"created": utc_now(), **meta}) + to_html(body)
            if uploads:
                markup += files_html(uploads)
            self.attach(task["id"], uploads)
            self.comment(task["id"], markup)
            self._refresh_after_write()

        return ticket_id

    def log_work(self, ticket_id: str, line: str) -> None:
        with self._lock:
            _, task = self.project().ticket(ticket_id)
            self.comment(task["id"], f"<p><strong>Work log</strong></p><p>{html.escape(line)}</p>")
            self._refresh_after_write()

    def ticket_threads(self) -> dict[str, str]:
        """The thread link of every ticket in the mirror, open or closed."""
        return {p.stem: meta["thread"] for p in self._mirrored() if "thread" in (meta := frontmatter(p.read_text())[0])}

    def _canceled(self, task: dict) -> bool:
        return any(l["title"] == self.config.canceled_label for l in task.get("labels") or [])

    # The mirror

    def refresh(self) -> int:
        """Rewrites the mirrors from Vikunja and returns the number of tickets and notes. Keeps the old one if Vikunja can't be
        read."""
        with self._lock:
            return self._refresh()

    def _refresh_after_write(self) -> None:
        try:
            self._refresh()
        except TrackerError as e:
            log.warning("Tickets not refreshed: %s", e)

    def _refresh(self) -> int:
        project = self.project()
        for folder in (self.tickets_mirror, *(self.tickets_mirror / c for c in CLOSED), self.notes_mirror):
            folder.mkdir(parents=True, exist_ok=True)
        written = set()
        for doc_id, entry in project.docs.items():
            task = entry.task
            if entry.kind == "note":
                path, status = self.notes_mirror / f"{doc_id}.md", None
            else:
                status = "open" if not task["done"] else "canceled" if self._canceled(task) else "completed"
                path = self.tickets_mirror / ("" if status == "open" else status) / f"{doc_id}.md"
            write_file(path, self._document(doc_id, entry, status, project.by_task))
            written.add(path)
        for path in [
            *self._mirrored(),
            *self.notes_mirror.glob("N-[0-9][0-9][0-9][0-9].md"),
            *self.notes_mirror.glob("DIS-[0-9][0-9][0-9][0-9].md"),
        ]:
            if path not in written:
                path.unlink()
        return len(written)

    def _document(self, doc_id: str, entry: Entry, status: str | None, by_task: dict[int, str]) -> str:
        task = entry.task
        description = task.get("description") or ""
        meta = {
            **entry.meta,
            "id": doc_id,
            "kind": entry.kind,
            "title": entry.title,
            **({"status": status} if status else {}),
        }
        meta["url"] = f"{self.url}/tasks/{task.get('identifier') or task['id']}"
        related = sorted(
            by_task[x["id"]] for x in (task.get("related_tasks") or {}).get("related") or [] if x["id"] in by_task
        )
        if related:
            meta["related"] = ", ".join(related)
        body = to_text(description.split("</ul>", 1)[1] if description.startswith("<ul>") else description)
        if task.get("attachments"):
            body += "\n\n# Attachments\n\n" + "".join(f"- `{a['file']['name']}`\n" for a in task["attachments"])
        comments = [
            f"## {c['author']['username']} at {c['created']}\n\n{to_text(c['comment'])}"
            for c in self.comments(task["id"])
        ]
        return document(meta, f"# Description\n\n{body.strip()}\n\n# Comments\n\n" + "\n\n".join(comments))

    def _mirrored(self) -> list[Path]:
        return [
            p
            for d in (self.tickets_mirror, *(self.tickets_mirror / c for c in CLOSED))
            for p in d.glob("DIS-[0-9][0-9][0-9][0-9].md")
        ]
