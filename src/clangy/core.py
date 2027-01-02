"""Discord independent core: conversations, triggers, runs, progress and retries."""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal, Protocol

import aiohttp
from pydantic import BaseModel, Field

from clangy import text
from clangy.backend import Backend
from clangy.cache import MessageCache
from clangy.config import ChannelConfig, Config, Game, SandboxConfig
from clangy.files import FileError, Outbox, safe_filename
from clangy.hubs import KIND_NAMES, SEVERITIES, HubSupport
from clangy.messages import Attachment, IncomingMessage
from clangy.proxy import HostServer, ProxyRun, RunStats, TcpRelay, ToolError
from clangy.runner import PACKAGE_DIR, RunPaths, RunResult, RunSpec, free_port, replace_answer, run_pi, write_pi_config
from clangy.tracker import Tracker
from clangy.store import KeptFile, Store, StoreError, document, frontmatter, utc_now, write_file

log = logging.getLogger(__name__)

SYSTEM_PROMPT = PACKAGE_DIR / "prompts" / "system.md"
GUIDE_DIR = PACKAGE_DIR / "guide"
WORKSPACE_DIR = PACKAGE_DIR / "workspace"
"""pyproject.toml and uv.lock of the sandboxes' shared Python environment."""
ANSWER_TOKENS = 500
FIRST_RUN_TOKENS = 3000
"""System prompt and tool definitions, processed only on the first run of a conversation."""
CACHE_AGE = timedelta(days=2)
OUTBOX_INTERVAL = 10.0
"""Seconds between looks into the outbox."""
DONE_EMOJI = "✅"
DONE_TAGS = ("Completed", "Complete", "Done")
"""Forum tags that mark a post resolved. The ✅ reaction from the outbox adds the first one the forum defines."""
EMOJI_NAMES = {":white_check_mark:": DONE_EMOJI}


class HistoryUnavailable(RuntimeError):
    """The chat before a mention can't be read, so there's no context to answer from."""


class PostRefused(ValueError):
    """A message in the outbox that Clangy won't post."""


class Chat(Protocol):
    bot_name: str

    async def send(
        self, channel_id: int, content: str, files: list[Path] | None = None, ping: int | None = None
    ) -> int:
        """Posts a message. It may mention only the user `ping`, if set."""
        ...

    async def edit(self, channel_id: int, message_id: int, content: str, files: list[Path] | None = None) -> None: ...

    async def create_thread(self, channel_id: int, message_id: int, name: str) -> int:
        """Starts a thread from a message, or returns the one it already has."""
        ...

    async def active_threads(self, channel_id: int, since: datetime) -> list[int]:
        """The channel's threads with a message since then."""
        ...

    async def history(
        self, channel_id: int, before_id: int | None, limit: int | None, after: datetime | None
    ) -> list[IncomingMessage]:
        """The newest `limit` (None: all) channel messages after a time (None: from the start) and before a message
        (None: now), oldest first. Raises HistoryUnavailable."""
        ...

    async def download(self, attachment: Attachment, path: Path) -> None: ...

    async def thread_parent(self, thread_id: int) -> int | None:
        """The channel a thread is in, None if the id isn't a thread."""
        ...

    async def react_to_start(self, thread_id: int, emoji: str) -> int:
        """Adds a reaction to the message a thread starts from, which has the thread's id. Returns the channel that
        message is in: the thread itself for a forum post, the parent channel for a thread started from a message."""
        ...

    async def add_tag(self, thread_id: int, names: tuple[str, ...]) -> str | None:
        """Applies the first of these tags that the forum of a post defines, ignoring case. Returns the tag's name,
        None if the forum defines none of them or the thread isn't a forum post."""
        ...


class PendingMessage(BaseModel):
    id: int
    author: str
    text: str
    created: datetime
    attachments: list[str] = Field(default_factory=list)
    reference: bool = False
    """Earlier chat that came along with a mention as context, not something to answer."""
    reply_to_author: str = ""
    """Author of the message this one replies to."""
    own: bool = False
    """Clangy's earlier answer, read back from the thread."""
    reactions: dict[str, int] = Field(default_factory=dict)


class KnownMessage(BaseModel):
    """A message of the conversation, kept until the conversation expires: to notice edits and deletions, and to
    tell the model the conversation again if its pi session is lost."""

    author: str
    text: str
    created: datetime
    own: bool = False
    """A part of Clangy's answer, without the footer."""
    reference: bool = False
    """Came along as context of another message, so it isn't answered by being here."""
    reactions: dict[str, int] = Field(default_factory=dict)


Status = Literal["idle", "queued", "running", "backend_error", "failed"]


class AuthorPing(BaseModel):
    repo: str
    discord_id: int
    reason: str


class Conversation(BaseModel):
    thread_id: int
    channel_id: int
    guild_id: int
    backend: str = ""
    """The backend of the last run, its cache holds the conversation. Empty until the first run."""
    context_tokens: int = 0
    """Size of the conversation after its last answer, what another backend would have to read."""
    game: Game | None = None
    status: Status = "idle"
    pending: list[PendingMessage] = Field(default_factory=list)
    progress_message_id: int | None = None
    retries: int = 0
    """Runs after waiting for a backend, since the last mention or answer."""
    failovers: int = 0
    """Runs moved to another backend right after a failure, since the last retry, mention or answer."""
    runs: int = 0
    takeover: str = ""
    """The backend the next run goes to because the model of this one refused it or was cut off."""
    host_notes: list[str] = Field(default_factory=list)
    known: dict[int, KnownMessage] = Field(default_factory=dict)
    sent_files: list[str] = Field(default_factory=list)
    """Work folder paths of the files already sent, each file goes out at most once."""
    title: str = ""
    """The forum post's title as last told to the model."""
    tags: list[str] = Field(default_factory=list)
    """The forum post's tags as last told to the model."""
    author_pings: list[AuthorPing] = Field(default_factory=list)
    """Plugin authors the running answer asked for, posted after it. A run that fails drops them."""
    pinged_repos: list[str] = Field(default_factory=list)
    """Lowercase repositories whose author was already pinged in this thread, each at most once."""
    pinged_at: dict[int, datetime] = Field(default_factory=dict)
    """When each plugin author was last pinged from this thread, by Discord user ID."""

    @property
    def key(self) -> str:
        return str(self.thread_id)

    @property
    def url(self) -> str:
        return f"https://discord.com/channels/{self.guild_id}/{self.thread_id}"


RunAgent = Callable[[RunSpec, int, float, Callable[[], None]], Awaitable[RunResult]]


@dataclass
class Progress:
    eta: float = 0.0
    deadline: float | None = None
    ahead: int = 0
    """Runs before this one in the backend's queue."""
    retry: int = 0
    steps: int = 0
    """Model turns so far."""
    started: float = field(default_factory=lambda: time.time())

    def render(self, max_retries: int) -> str:
        message = text.progress(self.eta, self.deadline, self.ahead, time.time())
        return f"{message} (retry {self.retry}/{max_retries})" if self.retry else message


KNOWLEDGE_NOTE = "[host] This conversation is about "


def knowledge_note_start(game: Game) -> str:
    return f"{KNOWLEDGE_NOTE}{game.upper()}."


def skill_frontmatter(path: Path) -> tuple[str, str]:
    """name and description from a SKILL.md's frontmatter. A block scalar (| or >) is joined into one line."""
    lines = path.read_text(errors="replace").splitlines()
    if not lines or lines[0].strip() != "---":
        return "", ""
    fields: dict[str, str] = {}
    key = ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        if line[:1].isspace():
            if key in fields:
                fields[key] = f"{fields[key]} {line.strip()}".strip()
            continue
        key, _, value = line.partition(":")
        if key in ("name", "description"):
            value = value.strip()
            fields[key] = "" if value[:1] in ("|", ">") else value.strip("\"'")
    return fields.get("name", ""), fields.get("description", "")


def link_all(work: Path, links: dict[str, Path | None]) -> None:
    """Points the work folder's links at their targets; a link without a target is removed."""
    for name, target in links.items():
        link = work / name
        if link.is_symlink():
            link.unlink()
        if target is not None:
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(target, target_is_directory=True)


def proxy_relay(sandbox: SandboxConfig, paths: RunPaths) -> TcpRelay | contextlib.nullcontext:
    """Relays the run's proxy socket to the configured proxy, if any."""
    return TcpRelay(paths.proxy_socket, sandbox.proxy) if sandbox.proxy else contextlib.nullcontext()


def said_something(msg: IncomingMessage) -> bool:
    """False for the empty message a thread started from a channel message opens with."""
    return bool(msg.text or msg.attachments)


def human_size(size: int) -> str:
    return f"{size / 1024**2:.1f} MB" if size >= 1024**2 else f"{max(1, size // 1024)} KB"


class Clangy:
    def __init__(self, config: Config, chat: Chat, run_agent: RunAgent = run_pi):
        self.config = config
        self.hub_support = HubSupport(config.hubs)
        self.chat = chat
        self.run_agent = run_agent
        tracker = (
            Tracker(config.tasks, config.data_dir / "tickets", config.data_dir / "notes") if config.tasks else None
        )
        self.store = Store(config.workspace_dir or config.data_dir / "workspace", config.data_dir / "records", tracker)
        self.backends = {b.name: Backend(b) for b in config.backends}
        self.conversations: dict[int, Conversation] = {}
        self._workers: dict[int, asyncio.Task] = {}
        self._outboxes: dict[int, Outbox] = {}
        self._run_knowledge: dict[int, dict[Game | None, dict[str, Path | None]]] = {}
        """Each running conversation's knowledge links per game, resolved at the start, for set_game to link."""
        self.cache = MessageCache(config.data_dir / "messages.sqlite")
        self._live_since = datetime.now(timezone.utc)
        """Since when the cache has every message of Clangy's channels and their threads."""
        self._covered_since: dict[int, datetime] = {}
        """Channels whose cache reaches further back, from catching up or fetching."""
        self._caught_up: set[int] = set()
        """Conversations that have every message since the last (re)connect."""
        self._accepting = asyncio.Event()
        """Cleared from a new Discord session until it has caught up; new messages wait for it."""
        self._accepting.set()
        self._handling: set[int] = set()
        """Messages being handled right now, not yet in a conversation."""
        self._cut_short: set[int] = set()
        """Conversations whose run a restart cut short, to run again after catching up."""
        self._message_threads: dict[int, int] = {}
        """Message id to conversation, for edits and deletions."""
        self._in_run: dict[int, set[int]] = {}
        """Messages the running answer of each conversation works from."""
        self._first_answer: dict[int, asyncio.Task] = {}
        """Delayed first answers to new forum threads."""
        self._wake: dict[int, bool] = {}
        self._python_lock = asyncio.Lock()
        self._http: aiohttp.ClientSession | None = None

    @property
    def http(self) -> aiohttp.ClientSession:
        if self._http is None:
            # No connection reuse: llama.cpp drops idle keep-alive connections after 5 s, and a request racing
            # that close would look like a lost backend. A connect per request is nothing next to inference.
            self._http = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(force_close=True),
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=10),
            )
        return self._http

    async def close(self) -> None:
        for task in [*self._workers.values(), *self._first_answer.values()]:
            task.cancel()
        if self._http is not None:
            await self._http.close()
        self.cache.close()

    # Persistence

    def conversation_dir(self, thread_id: int) -> Path:
        return self.config.data_dir / "conversations" / str(thread_id)

    def files_dir(self, thread_id: int) -> Path:
        """Every file received from and sent to the conversation, kept out of the sandbox's reach."""
        return self.conversation_dir(thread_id) / "files"

    def save(self, conv: Conversation) -> None:
        path = self.conversation_dir(conv.thread_id) / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(conv.model_dump_json(indent=2))
        tmp.replace(path)

    def expire(self) -> None:
        """Deletes the messages and conversations not touched for retention_days, except their metrics.jsonl."""
        now = datetime.now(timezone.utc)
        self._prune_cache(now)
        cutoff = (now - timedelta(days=self.config.retention_days)).timestamp()
        expired = []
        for folder in sorted((self.config.data_dir / "conversations").glob("*/")):
            state = folder / "state.json"
            contents = [path for path in folder.iterdir() if path.name != "metrics.jsonl"]
            if not contents or (state if state.exists() else folder).stat().st_mtime >= cutoff:
                continue
            # state.json goes last, so an interrupted cleanup is picked up again on the next start
            for path in sorted(contents, key=lambda path: path == state):
                if path.is_dir() and not path.is_symlink():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            with contextlib.suppress(OSError):
                folder.rmdir()  # Only if no metrics.jsonl kept it
            expired.append(folder.name)
        for record in self.store.records.glob("*.md"):
            if record.stat().st_mtime < cutoff:
                record.unlink()
                expired.append(f"record {record.stem}")
        if expired:
            log.info("Deleted after %s days: %s", self.config.retention_days, ", ".join(expired))

    def _prune_cache(self, now: datetime) -> None:
        self.cache.prune(now - min(CACHE_AGE, timedelta(days=self.config.retention_days)))

    async def load(self) -> None:
        """Expires old data, then loads persisted conversations. Runs cut short by a restart run again after catching
        up; those of older messages are reported as failed."""
        self.expire()
        since = self._missed_since(datetime.now(timezone.utc))
        for path in sorted((self.config.data_dir / "conversations").glob("*/state.json")):
            conv = Conversation.model_validate_json(path.read_text())
            self.conversations[conv.thread_id] = conv
            self._message_threads.update(dict.fromkeys(conv.known, conv.thread_id))
            if self._session_lost(conv):
                self._requeue_known(conv)
                self.save(conv)
            if conv.status not in ("queued", "running"):
                continue
            if conv.status == "running":  # A queued run hasn't touched the session, nor taken its snapshot yet
                self._restore_session(conv)
                # Counted as a retry, so a run that takes Clangy down with it isn't repeated forever
                conv.retries += 1
            asked = max((m.created for m in conv.pending if not m.reference), default=None)
            if since and asked and asked >= since and conv.retries <= self.config.max_retries:
                self._cut_short.add(conv.thread_id)
                continue
            conv.status = "idle"
            self.save(conv)
            if conv.progress_message_id:
                await self.chat.edit(conv.thread_id, conv.progress_message_id, text.failed(self.chat.bot_name))
                conv.progress_message_id = None
                self.save(conv)

    def _session_lost(self, conv: Conversation) -> bool:
        """Whether the model has answered in this conversation but its pi session is gone, e.g. deleted by hand."""
        return conv.runs > 0 and not RunPaths(self._work_dir(conv)).session.exists()

    def _requeue_known(self, conv: Conversation) -> None:
        """Queues the whole known conversation as earlier messages for the fresh session, with the notes it had."""
        log.warning(
            "Pi session of conversation %s is lost, queueing its %d known messages", conv.thread_id, len(conv.known)
        )
        queued = {m.id for m in conv.pending}
        received = self.files_dir(conv.thread_id) / "received"
        for message_id, known in conv.known.items():
            if message_id in queued:
                continue
            files = sorted(received.glob(f"{message_id}-*"))
            conv.pending.append(
                PendingMessage(
                    id=message_id,
                    author=known.author,
                    text=known.text,
                    created=known.created,
                    attachments=[f"attachments/{f.name} ({human_size(f.stat().st_size)})" for f in files],
                    reference=True,
                    own=known.own,
                    reactions=known.reactions,
                )
            )
        if conv.game and not any(n.startswith(knowledge_note_start(conv.game)) for n in conv.host_notes):
            conv.host_notes.append(self._knowledge_note(conv.game))
        # The next message in a forum tells the title and tags again
        conv.title = ""
        conv.tags = []

    # Incoming messages

    async def on_message(self, msg: IncomingMessage) -> None:
        """Handles a message as it arrives, or after catching up if that is still going on."""
        await self._accepting.wait()
        await self._handle(msg)

    def _received(self, msg: IncomingMessage) -> bool:
        """Whether the message is handled already, by its event or by catching up. A channel message that is only the
        context of another one isn't."""
        if msg.id in self._handling:
            return True
        if msg.parent_id is not None:
            conv = self.conversations.get(msg.channel_id)
            return conv is not None and msg.id in conv.known
        return any((known := c.known.get(msg.id)) and not known.reference for c in self.conversations.values())

    async def _handle(self, msg: IncomingMessage) -> None:
        if msg.from_self or self._received(msg):
            return
        self._handling.add(msg.id)
        try:
            await self._take_message(msg)
        finally:
            self._handling.discard(msg.id)

    async def _take_message(self, msg: IncomingMessage) -> None:
        if self._watched(msg):
            self.cache.add(msg)
        if waiting := self._waiting_request(msg):
            await self._add_to_request(waiting, msg)
            return
        conv = self.conversations.get(msg.channel_id)
        new = conv is None
        if conv is None:
            try:
                conv = await self._start_conversation(msg)
            except HistoryUnavailable as e:
                log.error("Not answering message %s without its context: %s", msg.id, e)
                return
        channel = self.config.channel(conv.channel_id) if conv else None
        if conv is None or channel is None:
            return
        if not new:
            await self._read_missed(conv, channel, msg)
        if channel.mode != "mention":
            self._note_post_changes(conv, msg)
        await self._add_message(conv, channel, msg)
        if msg.mentions_bot:
            self._cancel_first_answer(conv)
            conv.retries = conv.failovers = 0
            self.trigger(conv)
        elif new and channel.initial_response or conv.thread_id in self._first_answer:
            self._schedule_first_answer(conv, channel.initial_delay)
        self.save(conv)

    def _waiting_request(self, msg: IncomingMessage) -> Conversation | None:
        """The conversation that a mention without any text asks about: its author's own request in the same channel,
        if that still waits for its answer, e.g. "Clangy?" after a slow one. The answer belongs to the request."""
        said = msg.text.replace(f"@{self.chat.bot_name}", "")
        if msg.parent_id is not None or not msg.mentions_bot or msg.attachments or msg.replied_to:
            return None
        if re.search(r"\w", said):
            return None
        for conv in reversed(self.conversations.values()):
            # A thread started from a channel message has that message's id. An answered request isn't pending, even
            # if someone else's question in the thread is.
            request = next((m for m in conv.pending if m.id == conv.thread_id), None)
            waits = conv.status in ("queued", "running", "backend_error")
            if waits and conv.channel_id == msg.channel_id and request and request.author == msg.author:
                return conv
        return None

    async def _add_to_request(self, conv: Conversation, msg: IncomingMessage) -> None:
        """Takes a mention without any text into the conversation of its author's waiting request. What the author
        wrote in the channel between the two, e.g. a log file, is part of the request and gets a run."""
        conv.known[msg.id] = KnownMessage(author=msg.author, text=msg.text, created=msg.created)
        self._message_threads[msg.id] = conv.thread_id
        channel = self.config.channel(conv.channel_id)
        since = next(m.created for m in conv.pending if m.id == conv.thread_id)
        between = [
            m
            for m in self.cache.before(msg.channel_id, msg.id, since, None)
            if m.author == msg.author and m.id > conv.thread_id and said_something(m) and not self._received(m)
        ]
        if channel is not None and between:
            for message in between:
                await self._add_message(conv, channel, message)
            conv.retries = conv.failovers = 0
            self.trigger(conv)
        self.save(conv)

    @staticmethod
    def _note_post_changes(conv: Conversation, msg: IncomingMessage) -> None:
        """Tells the model a forum post's title and tags, and again when they change."""
        if msg.thread_name and msg.thread_name != conv.title:
            # A forum post's title is often the question itself
            renamed = " is now" if conv.title else ""
            conv.host_notes.append(f"[host] The title of the forum post{renamed}: {msg.thread_name}")
            conv.title = msg.thread_name
        if msg.thread_tags != conv.tags:
            # The tags often name the product, e.g. Magnetar for a dedicated server
            changed = " are now" if conv.tags else ""
            tags = ", ".join(msg.thread_tags)
            conv.host_notes.append(
                f"[host] The tags of the forum post{changed}: {tags}"
                if tags
                else "[host] The forum post has no tags now."
            )
            conv.tags = msg.thread_tags

    async def _start_conversation(self, msg: IncomingMessage) -> Conversation | None:
        """Starts a conversation for new forum posts and for mentions in mention-mode channels."""
        if msg.parent_id is not None:
            channel = self.config.channel(msg.parent_id)
            if channel is None:
                return None
            if msg.starts_thread and channel.mode != "mention":
                return self._new_conversation(msg.channel_id, channel, msg.guild_id)
            if not msg.mentions_bot:
                return None
            # A mention in a thread Clangy doesn't know yet, e.g. one started before it ran
            earlier = await self._history(channel, msg)
            conv = self._new_conversation(msg.channel_id, channel, msg.guild_id)
        else:
            channel = self.config.channel(msg.channel_id)
            if channel is None or channel.mode != "mention" or not msg.mentions_bot:
                return None
            earlier = await self._history(channel, msg)
            name = " ".join(msg.text.split())[:90] or f"Question from {msg.author}"
            thread_id = await self.chat.create_thread(msg.channel_id, msg.id, name)
            conv = self._new_conversation(thread_id, channel, msg.guild_id)
        for message in earlier:
            await self._add_message(conv, channel, message, reference=True)
        return conv

    async def _read_missed(self, conv: Conversation, channel: ChannelConfig, msg: IncomingMessage) -> None:
        """Reads all of a known thread before the message that just came in, and queues what the conversation doesn't
        have: what was posted while Clangy was offline, and as earlier messages, what it never read, e.g. a thread
        older than a version that reads whole threads. Clangy's own answers come along only if the session is lost."""
        if conv.thread_id in self._caught_up:
            return
        # Before the await, so messages arriving meanwhile don't read the same again
        self._caught_up.add(conv.thread_id)
        newest = max((m.created for m in conv.known.values()), default=None)
        try:
            thread = self._own_answers_only(await self.chat.history(conv.thread_id, msg.id, None, None))
        except HistoryUnavailable as e:
            log.warning("Couldn't read the messages missed in thread %s: %s", conv.thread_id, e)
            return
        lost = self._session_lost(conv)
        for message in thread:
            if message.id in conv.known or not said_something(message) or message.from_self and not lost:
                continue
            older = newest is not None and message.created < newest
            await self._add_message(conv, channel, message, reference=message.from_self or older)

    def _watched(self, msg: IncomingMessage) -> bool:
        """Whether the message is in one of Clangy's channels or their threads."""
        return any(c is not None and self.config.channel(c) for c in (msg.channel_id, msg.parent_id))

    @staticmethod
    def context_start(channel: ChannelConfig, now: datetime) -> datetime:
        """A mention's context reaches back to midnight UTC, but at least history_hours."""
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        return min(midnight, now - timedelta(hours=channel.history_hours))

    async def _history(self, channel: ChannelConfig, msg: IncomingMessage) -> list[IncomingMessage]:
        """The chat before a mention, plus the older messages it replies to. A thread is one conversation, so that's
        all of it, read from Discord. A channel's comes from the cache, and Discord fills in what isn't cached yet."""
        if msg.parent_id is not None:
            earlier = self._own_answers_only(await self.chat.history(msg.channel_id, msg.id, None, None))
        else:
            start = self.context_start(channel, msg.created)
            if start < self._covered_since.get(msg.channel_id, self._live_since):
                await self._fetch_history(msg.channel_id, msg.id, channel.history_messages, start)
            earlier = self.cache.before(msg.channel_id, msg.id, start, channel.history_messages)
        ids = {m.id for m in earlier} | {msg.id}
        replied = {r.id: r for m in [*earlier, msg] if (r := m.replied_to) and r.id not in ids and not r.from_self}
        return [m for m in sorted([*replied.values(), *earlier], key=lambda m: m.created) if said_something(m)]

    def _own_answers_only(self, messages: list[IncomingMessage]) -> list[IncomingMessage]:
        """Drops Clangy's own messages except its answers, without their footer. An answer's last part ends with the
        footer, its other parts come right before it. v1 answers have no footer, so they are dropped too."""
        footer = text.footer(self.chat.bot_name)
        kept = []
        in_answer = False
        for m in reversed(messages):
            if not m.from_self:
                kept.append(m)
                in_answer = False
            elif m.text.startswith(text.STATUS_MARKS):
                in_answer = False
            elif in_answer or m.text.endswith(footer):
                kept.append(replace(m, text=m.text.removesuffix(footer).rstrip()))
                in_answer = True
        return kept[::-1]

    async def _fetch_history(
        self, channel_id: int, before_id: int | None, limit: int, start: datetime
    ) -> list[IncomingMessage]:
        messages = await self.chat.history(channel_id, before_id, limit, start)
        for message in messages:
            if not message.from_self:
                self.cache.add(message)
        self._covered_since[channel_id] = start
        return messages

    def hold_messages(self) -> None:
        """New messages wait until catch_up is done, so they can't overtake the missed ones."""
        self._accepting.clear()

    async def catch_up(self) -> None:
        """After a (re)connect, when Discord may have dropped events: fills the mention channels' context windows,
        repeats the runs a restart cut short and answers what was missed."""
        now = datetime.now(timezone.utc)
        since = self._missed_since(now)
        try:
            recent = await self._catch_up_channels(now)
            self._resume_cut_short()
            if since:
                await self._answer_missed([m for m in recent if m.created >= since], since)
        finally:
            self._accepting.set()

    def _missed_since(self, now: datetime) -> datetime | None:
        """Since when missed messages are answered, None if they aren't."""
        minutes = self.config.answer_missed_minutes
        return now - timedelta(minutes=minutes) if minutes else None

    def _resume_cut_short(self) -> None:
        for thread_id in self._cut_short:
            conv = self.conversations[thread_id]
            conv.status = "queued"
            log.info("Conversation %s runs again, a restart cut it short", thread_id)
            self.trigger(conv)
            self.save(conv)
        self._cut_short.clear()

    async def _answer_missed(self, messages: list[IncomingMessage], since: datetime) -> None:
        """Handles the messages posted since then that never arrived as if they came in now, oldest first. `messages`
        are the mention channels' own ones, those in threads are read here."""
        missed = [m for m in messages if m.mentions_bot]
        seen = list(messages)
        answered = set()
        for channel in self.config.channels:
            try:
                threads = await self.chat.active_threads(channel.id, since)
            except Exception as e:  # One unreadable channel must not cost the others their answers
                log.warning("Couldn't look for missed messages in channel %s: %r", channel.id, e)
                continue
            for thread_id in threads:
                try:
                    thread = await self.chat.history(thread_id, None, None, since)
                except Exception as e:
                    log.warning("Couldn't look for missed messages in thread %s: %r", thread_id, e)
                    continue
                seen += thread
                own = max((m.id for m in thread if m.from_self), default=0)
                if own and thread_id not in self.conversations:
                    # Clangy was here, but its conversation is gone, e.g. deleted by hand
                    answered.add(thread_id)
                    thread = [m for m in thread if m.id > own]
                missed += thread
        missed = sorted((m for m in missed if not (m.from_self or self._received(m))), key=lambda m: m.id)
        missed = [m for m in missed if m.id not in answered]
        answered = self._answered_by_others(seen)
        wanted = [
            m.id for m in missed if self._wants_answer(m) and m.id not in answered and not self.cache.passed_over(m.id)
        ]
        chosen = set(wanted[max(0, len(wanted) - self.config.answer_missed_max) :])
        if wanted:
            log.info("Missed %d messages to answer, answering %d: %s", len(wanted), len(chosen), sorted(chosen))
        for message in missed:
            if message.id not in chosen:
                if self._wants_answer(message):
                    self.cache.pass_over(message)
                if message.starts_thread and self._wants_answer(replace(message, from_bot=False)):
                    continue  # Starting its conversation would answer it
                message = replace(message, mentions_bot=False)
            try:
                await self._handle(message)
            except Exception:
                log.exception("Failed to handle missed message %s", message.id)

    @staticmethod
    def _answered_by_others(messages: list[IncomingMessage]) -> set[int]:
        """The messages that someone other than their author has replied to, or written in the thread of. A message
        that mentions Clangy asks it too, so it's no answer."""
        authors = {m.id: m.author for m in messages}
        answered = set()
        for m in messages:
            if m.from_self or m.from_bot or m.mentions_bot or not said_something(m):
                continue
            if m.replied_to and m.replied_to.author != m.author:
                answered.add(m.replied_to.id)
            if m.parent_id is not None and authors.get(m.channel_id, m.author) != m.author:
                answered.add(m.channel_id)
        return answered

    def _wants_answer(self, msg: IncomingMessage) -> bool:
        """Whether a missed message gets an answer: a mention, or a new forum post where those get one."""
        if msg.from_bot:
            return False
        channel = self.config.channel(msg.parent_id or msg.channel_id)
        new_post = msg.starts_thread and channel is not None and channel.mode != "mention" and channel.initial_response
        return msg.mentions_bot or new_post

    async def _catch_up_channels(self, now: datetime) -> list[IncomingMessage]:
        """Fills the mention channels' context windows and returns what was read."""
        recent = []
        self._live_since = now
        self._covered_since.clear()
        self._caught_up.clear()
        self._prune_cache(now)
        for channel in self.config.channels:
            if channel.mode != "mention":
                continue
            try:
                start = self.context_start(channel, now)
                recent += await self._fetch_history(channel.id, None, channel.history_messages, start)
            except Exception as e:  # The other channels and the runs cut short still get their answers
                log.warning("Couldn't catch up on channel %s: %r", channel.id, e)
        return recent

    async def _add_message(
        self, conv: Conversation, channel: ChannelConfig, msg: IncomingMessage, reference: bool = False
    ) -> None:
        """Queues a message for the next run and remembers it for edits and deletions."""
        if channel.mode == "record" and not reference:
            files = "".join(f"\n- attachment: {a.filename}" for a in msg.attachments)
            self._record(conv, msg.author, msg.created, msg.text + files, msg.thread_name)
        conv.known[msg.id] = KnownMessage(
            author=msg.author,
            text=msg.text,
            created=msg.created,
            own=msg.from_self,
            reference=reference,
            reactions=msg.reactions,
        )
        self._message_threads[msg.id] = conv.thread_id
        pending = await self._pending(conv, msg)
        pending.reference = reference
        conv.pending.append(pending)

    def _schedule_first_answer(self, conv: Conversation, delay: float) -> None:
        """(Re)starts the wait before the first answer to a new forum thread; any activity restarts it."""
        self._cancel_first_answer(conv)
        if delay <= 0:
            self.trigger(conv)
            return
        self._first_answer[conv.thread_id] = asyncio.create_task(self._first_answer_after(conv, delay))

    def _cancel_first_answer(self, conv: Conversation) -> None:
        if task := self._first_answer.pop(conv.thread_id, None):
            task.cancel()

    async def _first_answer_after(self, conv: Conversation, delay: float) -> None:
        await asyncio.sleep(delay)
        del self._first_answer[conv.thread_id]
        if conv.pending:
            self.trigger(conv)
            self.save(conv)

    def _queued(self, conv: Conversation, message_id: int) -> PendingMessage | None:
        """The message if it waits for the next run; None once a run took it or the model saw it."""
        if message_id in self._in_run.get(conv.thread_id, set()):
            return None
        return next((m for m in conv.pending if m.id == message_id), None)

    def knows(self, message_id: int) -> bool:
        """Whether the message is cached or belongs to one of Clangy's conversations."""
        return message_id in self._message_threads or self.cache.has(message_id)

    def on_edit(self, msg: IncomingMessage) -> None:
        """Applies an edit to the next run; a running answer keeps working from the old text."""
        if not msg.from_self:
            self.cache.edit(msg.id, msg.text)
        conv = self.conversations.get(self._message_threads.get(msg.id, 0))
        known = conv.known.get(msg.id) if conv else None
        if conv is None or known is None or msg.from_self or known.text == msg.text:
            return
        known.text = msg.text
        if queued := self._queued(conv, msg.id):
            queued.text = msg.text
        else:
            conv.host_notes.append(
                f"[host] {known.author} edited their message from {known.created:%Y-%m-%d %H:%M} UTC, "
                f"it now reads: {msg.text}"
            )
        self._after_change(conv, known, f"edited a message, it now reads: {msg.text}")

    def on_delete(self, message_id: int) -> None:
        """Applies a deletion to the next run; a running answer keeps working from the old text."""
        self.cache.delete(message_id)
        conv = self.conversations.get(self._message_threads.pop(message_id, 0))
        known = conv.known.pop(message_id, None) if conv else None
        if conv is None or known is None:
            return
        if known.own:
            self.save(conv)
            return
        if queued := self._queued(conv, message_id):
            conv.pending.remove(queued)
        else:
            excerpt = " ".join(known.text.split())[:200]
            conv.host_notes.append(
                f"[host] {known.author} deleted their message from {known.created:%Y-%m-%d %H:%M} UTC "
                f'("{excerpt}"). Disregard only that message, the rest of the conversation still stands.'
            )
        self._after_change(conv, known, f"deleted their message from {known.created:%Y-%m-%d %H:%M} UTC")

    def on_reaction(self, message_id: int, emoji: str, change: int, user: str) -> None:
        """Counts a reaction added (+1) or removed (-1). A new reaction to a message the model has already seen becomes
        a note; a queued message shows its reactions."""
        conv = self.conversations.get(self._message_threads.get(message_id, 0))
        known = conv.known.get(message_id) if conv else None
        if conv is None or known is None:
            return
        count = known.reactions.get(emoji, 0) + change
        if count > 0:
            known.reactions[emoji] = count
        else:
            known.reactions.pop(emoji, None)
        if queued := self._queued(conv, message_id):
            queued.reactions = known.reactions.copy()
        elif change > 0:
            whose = "your" if known.own else f"{known.author}'s"
            conv.host_notes.append(
                f"[host] {user} reacted with {emoji} to {whose} message from {known.created:%Y-%m-%d %H:%M} UTC."
            )
        self.save(conv)

    def _after_change(self, conv: Conversation, known: KnownMessage, record: str) -> None:
        channel = self.config.channel(conv.channel_id)
        if channel is not None and channel.mode == "record":
            self._record(conv, known.author, datetime.now(timezone.utc), record)
        if channel is not None and conv.thread_id in self._first_answer:
            self._schedule_first_answer(conv, channel.initial_delay)
        self.save(conv)

    def _new_conversation(self, thread_id: int, channel: ChannelConfig, guild_id: int) -> Conversation:
        conv = Conversation(thread_id=thread_id, channel_id=channel.id, guild_id=guild_id, game=channel.game)
        self._caught_up.add(thread_id)
        if channel.game:
            conv.host_notes.append(self._knowledge_note(channel.game))
        self.conversations[thread_id] = conv
        return conv

    async def _pending(self, conv: Conversation, msg: IncomingMessage) -> PendingMessage:
        notes = []
        folder = self.files_dir(conv.thread_id) / "received"
        for attachment in msg.attachments:
            name = f"{msg.id}-{safe_filename(attachment.filename)}"
            if attachment.size > self.config.attachment_max_bytes:
                limit = human_size(self.config.attachment_max_bytes)
                notes.append(f"{attachment.filename} ({human_size(attachment.size)}) not saved, over the {limit} limit")
                continue
            folder.mkdir(parents=True, exist_ok=True)
            try:
                await self.chat.download(attachment, folder / name)
            except (aiohttp.ClientError, OSError, ValueError) as e:
                # Discord's attachment links expire, an older message from the cache may have a dead one
                log.warning("Download of %s failed: %r", attachment.filename, e)
                notes.append(f"{attachment.filename} could not be downloaded")
                continue
            notes.append(f"attachments/{name} ({human_size(attachment.size)})")
        replied = msg.replied_to.author if msg.replied_to else ""
        return PendingMessage(
            id=msg.id,
            author=msg.author,
            text=msg.text,
            created=msg.created,
            attachments=notes,
            reply_to_author=replied,
            own=msg.from_self,
            reactions=msg.reactions,
        )

    def _record(self, conv: Conversation, author: str, when: datetime, text: str, title: str = "") -> None:
        entry = f"**{author}** ({when:%Y-%m-%d %H:%M} UTC): {text}"
        self.store.append_record(conv.thread_id, title or str(conv.thread_id), conv.url, entry)

    # Runs

    def trigger(self, conv: Conversation) -> None:
        """Requests a run; one run per conversation at a time, a trigger during a run queues another one."""
        self._wake[conv.thread_id] = True
        if conv.status in ("idle", "failed"):
            conv.status = "queued"  # Saved by the caller, so a restart before the run starts doesn't lose it
        worker = self._workers.get(conv.thread_id)
        if worker is None or worker.done():
            self._workers[conv.thread_id] = asyncio.create_task(self._work(conv))

    async def _work(self, conv: Conversation) -> None:
        while self._wake.pop(conv.thread_id, False):
            try:
                await self._run(conv)
            except Exception:
                # Keeps the bot alive; the conversation is left in a retryable state
                log.exception("Run failed for conversation %s", conv.thread_id)
                conv.status = "idle"
                if conv.progress_message_id is not None:
                    await self.chat.edit(conv.thread_id, conv.progress_message_id, text.failed(self.chat.bot_name))
                    conv.progress_message_id = None
                self.save(conv)

    async def wait_idle(self) -> None:
        """Waits until no runs are in progress (for tests)."""
        while running := [t for t in [*self._workers.values(), *self._first_answer.values()] if not t.done()]:
            await asyncio.gather(*running)

    async def _run(self, conv: Conversation) -> None:
        progress = Progress(retry=conv.retries if conv.status == "backend_error" else 0)
        prompt = self._prompt(conv)
        first_run = not RunPaths(self._work_dir(conv)).session.exists()
        prompt_tokens = len(prompt) // 4 + (FIRST_RUN_TOKENS if first_run else 0)
        backend, reason = await self._choose_backend(conv, prompt_tokens)
        if backend is None:
            await self._wait_for_backend(conv)
            return
        timing: dict = {}
        if reason:
            log.info(
                "Conversation %s moves from %s to %s: %s", conv.thread_id, conv.backend or "-", backend.name, reason
            )
            timing["backend_switch"] = {"from": conv.backend or None, "reason": reason}
            prompt_tokens += conv.context_tokens
            conv.backend = backend.name
        conv.status = "queued"
        progress.eta = time.time() + backend.estimate(conv.key, prompt_tokens, ANSWER_TOKENS)
        progress.ahead = backend.ahead_of(conv.key)
        timing |= {"predicted_seconds": round(progress.eta - progress.started, 1), "prompt_estimate": prompt_tokens}
        shown = progress.render(self.config.max_retries)
        await self._show(conv, shown)
        updater = asyncio.create_task(self._update_progress(conv, backend, progress, shown))
        consumed = {m.id for m in conv.pending}
        self._in_run[conv.thread_id] = consumed
        delivered = list(conv.host_notes)
        self._snapshot_session(conv)
        conv.author_pings.clear()
        files = self.files_dir(conv.thread_id)
        outbox = Outbox(
            work=self._work_dir(conv),
            staging=files / "outbox",
            sent=set(conv.sent_files),
            total_bytes=self.config.answer_max_bytes,
            markers=self.config.secret_markers,
        )
        self._outboxes[conv.thread_id] = outbox
        try:
            await backend.acquire(conv.key)
            started = time.monotonic()
            timing["queue_seconds"] = round(time.time() - progress.started, 1)
            try:
                conv.status = "running"
                self.save(conv)
                progress.eta = time.time() + backend.estimate(conv.key, prompt_tokens, ANSWER_TOKENS)
                progress.deadline = time.time() + self.config.run_deadline
                result, stats = await self._execute(conv, backend, prompt, progress, delivered)
            finally:
                timing["run_seconds"] = round(time.monotonic() - started, 1)
                await backend.release(conv.key)
        finally:
            updater.cancel()
        if result.answer is not None:
            backend.record_run(timing["run_seconds"])
        timing["total_seconds"] = round(time.time() - progress.started, 1)
        timing["steps"] = progress.steps
        self._log_metrics(conv, result, stats, timing)
        del self._outboxes[conv.thread_id]
        del self._run_knowledge[conv.thread_id]
        try:
            await self._finish(conv, backend, result, stats, consumed, delivered, outbox)
        finally:
            self._in_run.pop(conv.thread_id, None)

    async def _choose_backend(self, conv: Conversation, new_tokens: int) -> tuple[Backend | None, str | None]:
        """The backend for the next run, and why it isn't the conversation's current one.

        Runs go to the most preferred backend (lowest priority) that works and has a free slot. A conversation stays
        on its backend, whose cache holds it, unless a more preferred one is free, its backend failed, or another
        backend is faster by switch_margin even after reading the whole conversation. Less preferred backends count
        for that only while the conversation's backend is fully busy. Ties go to the backend listed first.
        """
        now = time.monotonic()
        available = [b for b in self.backends.values() if b.available(now)]
        if not available:
            # A llama.cpp server may be back already, e.g. when a mention comes before the next health check
            for backend in self.backends.values():
                if backend.config.kind == "llamacpp" and await backend.check_health(self.http):
                    available.append(backend)
        if not available:
            return None, None
        current = self.backends.get(conv.backend)
        takeover, conv.takeover = self.backends.get(conv.takeover), ""
        if takeover in available:
            return takeover, "takeover"

        def eta(backend: Backend) -> float:
            tokens = new_tokens if backend is current else conv.context_tokens + new_tokens
            return backend.estimate(conv.key, tokens, ANSWER_TOKENS)

        def free(backend: Backend) -> bool:
            return backend.ahead_of(conv.key) == 0

        if current in available:
            preferred = [b for b in available if b.config.priority < current.config.priority and free(b)]
            if preferred:
                return min(preferred, key=lambda b: (b.config.priority, eta(b))), "priority"
            busy = not free(current)
            others = [
                b for b in available if b is not current and (b.config.priority == current.config.priority or busy)
            ]
            faster = [b for b in others if eta(b) + self.config.switch_margin < eta(current)]
            if faster:
                return min(faster, key=lambda b: (eta(b), b.config.priority)), "balance"
            return current, None
        free_ones = [b for b in available if free(b)]
        if free_ones:
            best = min(free_ones, key=lambda b: (b.config.priority, eta(b)))
        else:
            best = min(available, key=lambda b: (eta(b), b.config.priority))
        return best, "new" if current is None else "failure"

    async def _finish(
        self,
        conv: Conversation,
        backend: Backend,
        result: RunResult,
        stats: RunStats,
        consumed: set[int],
        delivered: list[str],
        outbox: Outbox,
    ) -> None:
        bot = self.chat.bot_name
        if result.answer is not None and not stats.backend_failed:
            backend.mark_ok()
            attachments = outbox.commit(self.files_dir(conv.thread_id) / "sent" / f"{conv.runs + 1:04d}")
            answer = self._guard(self._drop_echo(conv, result.answer))
            if answer == text.refused():
                conv.author_pings.clear()  # Nobody is asked to look at a withheld answer

            def posted() -> None:
                # Only now: a restart before this repeats the run, and its answer goes into the same message
                conv.pending = [m for m in conv.pending if m.id not in consumed]
                conv.host_notes = [n for n in conv.host_notes if n not in delivered]
                conv.status = "queued" if self._wake.get(conv.thread_id) else "idle"
                conv.retries = conv.failovers = 0
                conv.runs += 1
                if last := next((r for r in reversed(stats.per_request) if r.get("prompt_tokens")), None):
                    conv.context_tokens = last["prompt_tokens"] + last.get("completion_tokens", 0)
                conv.sent_files = sorted(outbox.sent)
                self._in_run.pop(conv.thread_id, None)

            await self._post_answer(conv, answer, attachments, posted)
            return
        self._in_run.pop(conv.thread_id, None)
        shutil.rmtree(outbox.staging, ignore_errors=True)
        self._restore_session(conv)
        conv.author_pings.clear()
        now = time.monotonic()
        takers = [b for b in self.backends.values() if b is not backend and b.available(now)]
        if stats.refusal:
            takers = [b for b in takers if b.config.refusal_fallback]
        if (stats.refusal or result.cut_off) and takers and conv.failovers < len(self.backends) - 1:
            # The model refused, or used up max_tokens before answering (Qwen can think that long). Another model
            # gets the same turn right away, the failed run isn't posted.
            conv.takeover = min(takers, key=lambda b: b.config.priority).name
            why = f"refused ({stats.refusal})" if stats.refusal else "reached max_tokens before an answer"
            log.info("Backend %s %s, %s takes over", backend.name, why, conv.takeover)
            conv.failovers += 1
            self.save(conv)
            self.trigger(conv)
            return
        if stats.backend_failed:
            backend.mark_failed(now, stats.retry_after)
            if conv.failovers < len(self.backends) - 1 and any(b.available(now) for b in self.backends.values()):
                # Another backend takes over right away, even though it has to read the whole conversation. Users
                # see no warning, the next run updates the progress message.
                conv.failovers += 1
                self.save(conv)
                self.trigger(conv)
            else:
                await self._wait_for_backend(conv)
            return
        log.warning("Run failed for conversation %s: %s", conv.thread_id, result.error or "timeout")
        conv.status = "idle"
        await self._show(conv, text.timed_out(bot) if result.timed_out else text.failed(bot))
        conv.progress_message_id = None
        self.save(conv)

    async def _wait_for_backend(self, conv: Conversation) -> None:
        """Leaves the conversation to retry_failed, or gives up after max_retries."""
        if conv.retries >= self.config.max_retries:
            conv.status = "failed"
            await self._show(conv, text.backend_gave_up(self.chat.bot_name))
            conv.progress_message_id = None
        else:
            conv.status = "backend_error"
            await self._show(conv, text.backend_lost(conv.retries + 1, self.config.max_retries))
        self.save(conv)

    async def _execute(
        self, conv: Conversation, backend: Backend, prompt: str, progress: Progress, delivered: list[str]
    ) -> tuple[RunResult, RunStats]:
        """Runs the agent once; set_game links the game's knowledge during the run."""
        stats = RunStats()
        venv = await self.python_env()
        paths, read_only = self._prepare_work_dir(conv)
        port = free_port()
        write_pi_config(paths, backend.config, port, self.config.context_limit())
        slot = await backend.take_slot(self.http, conv.key, time.monotonic())
        run = ProxyRun(backend=backend, session=self.http, tools=self._tool_handler(conv), slot=slot)
        run.stats = stats
        spec = RunSpec(
            paths=paths,
            backend=backend.config,
            sandbox=self.config.sandbox,
            prompt=prompt,
            read_only=read_only,
            proxy_port=free_port() if self.config.sandbox.proxy else None,
            venv=venv,
        )
        remaining = max(1.0, (progress.deadline or 0) - time.time())

        def on_turn() -> None:
            progress.steps += 1

        async with HostServer(run, paths.socket):
            async with proxy_relay(self.config.sandbox, paths):
                result = await self.run_agent(spec, port, remaining, on_turn)
        # set_game's reply told the model the game, so the note is delivered unless the run fails
        delivered += [n for n in conv.host_notes if n.startswith(KNOWLEDGE_NOTE) and n not in delivered]
        return result, stats

    def _prompt(self, conv: Conversation) -> str:
        now = datetime.now(timezone.utc)
        lines = [f"[host] {now:%Y-%m-%d %H:%M} UTC"]
        lines += conv.host_notes
        reference = sorted((m for m in conv.pending if m.reference), key=lambda m: m.created)
        if reference:
            lines.append(
                "[host] Earlier messages, for reference only. Don't answer them; "
                "use them only where the messages after them refer to them:"
            )
            lines += self._message_lines(reference)
            lines.append("[host] End of the earlier messages.")
        lines += self._message_lines([m for m in conv.pending if not m.reference])
        return "\n".join(lines)

    @staticmethod
    def _message_lines(messages: list[PendingMessage]) -> list[str]:
        lines = []
        for m in messages:
            note = " (you)" if m.own else f" (reply to {m.reply_to_author})" if m.reply_to_author else ""
            reactions = ", ".join(f"{emoji} {count}" for emoji, count in m.reactions.items())
            lines.append(f"{m.author}{note}: {m.text}" + (f" [reactions: {reactions}]" if reactions else ""))
            lines += [f"[host] Attachment from {m.author}: {a}" for a in m.attachments]
        return lines

    def _knowledge_note(self, game: Game) -> str:
        """Tells the model the game and its skills, like pi's own skill list, without touching the system prompt."""
        lines = [f"{knowledge_note_start(game)} Its knowledge is under knowledge/. Don't mention this note."]
        skills = self.skills(game)
        if skills:
            lines.append(
                "Skills: read the matching SKILL.md before answering and follow it; "
                "run its commands from the skill's folder."
            )
            # Skills link each other as ../<name>/SKILL.md, which misses the ones in other folders
            folders = [str(Path(path).parent.parent) for _, _, path in skills]
            main = max(set(folders), key=folders.count)
            elsewhere = [name for (name, _, _), folder in zip(skills, folders) if folder != main]
            if elsewhere:
                lines.append(
                    f"These skills are not in {main}, so a link like ../<name>/SKILL.md from another skill "
                    f"misses them: {', '.join(elsewhere)}. Open them at the path listed here. "
                    "If a skill's file isn't found, open it at its path from this list."
                )
            lines += [f"- {name}: {description} ({path})" for name, description, path in skills]
        return "\n".join(lines)

    def skills(self, game: Game) -> list[tuple[str, str, str]]:
        """Name, description and work folder path of every SKILL.md under knowledge/: the game's and the mounts'."""
        found = []
        for link, target in self.knowledge_links(game).items():
            if target is None or not link.startswith("knowledge/"):
                continue
            for depth in ("", "*/", "*/*/"):
                for skill_file in sorted(target.glob(f"{depth}SKILL.md")):
                    name, description = skill_frontmatter(skill_file)
                    name = name or skill_file.parent.name
                    if name in self.config.hidden_skills:
                        continue
                    path = f"{link}/{skill_file.relative_to(target).as_posix()}"
                    found.append((name, description, path))
        return found

    # Work folder and sandbox

    def _work_dir(self, conv: Conversation) -> Path:
        return self.conversation_dir(conv.thread_id) / "work"

    def knowledge_links(self, game: Game | None) -> dict[str, Path | None]:
        """Work folder links of the mounts and the game's knowledge; the other game's links map to None."""
        links: dict[str, Path | None] = {s.link: None for sources in self.config.knowledge.values() for s in sources}
        sources = [("common", s) for s in self.config.mounts]
        sources += [(game, s) for s in self.config.knowledge.get(game, [])] if game else []
        for folder, source in sources:
            target = source.path or self.config.data_dir / "knowledge" / "current" / folder / source.link
            # Resolved per run, so a run keeps one snapshot even if the daily sync swaps the tree
            links[source.link] = target.resolve() if target.exists() else None
        return links

    def _prepare_work_dir(self, conv: Conversation) -> tuple[RunPaths, list[Path]]:
        """Refreshes the work folder's links and system prompt; returns the paths the sandbox may read."""
        paths = RunPaths(self._work_dir(conv))
        paths.pi_dir.mkdir(parents=True, exist_ok=True)
        received = self.files_dir(conv.thread_id) / "received"
        received.mkdir(parents=True, exist_ok=True)
        store = paths.work / "store"
        if store.is_symlink():  # Linked to the whole store before the workspace held tickets, notes and plans
            store.unlink()
        links = {
            "attachments": received.resolve(),
            "store/tickets": self.store.tickets_dir.resolve(),
            "store/notes": self.store.notes_dir.resolve(),
            "store/plans": (self.store.root / "plans").resolve(),
            "store/records": self.store.records.resolve(),
            "guide": GUIDE_DIR,
        }
        # Every game's knowledge is readable, so set_game only has to swap the links while pi runs
        knowledge = {game: self.knowledge_links(game) for game in (None, *self.config.knowledge)}
        self._run_knowledge[conv.thread_id] = knowledge
        link_all(paths.work, links | knowledge.get(conv.game, knowledge[None]))
        channel = self.config.channel(conv.channel_id)
        system = SYSTEM_PROMPT.read_text()
        if channel is not None and channel.prompt:
            system += f"\n# Channel\n{channel.prompt.strip()}\n"
        paths.system_prompt.write_text(system)
        targets = [*links.values(), *(t for game_links in knowledge.values() for t in game_links.values())]
        return paths, list(dict.fromkeys(t for t in targets if t is not None))

    async def python_env(self) -> Path | None:
        """The sandboxes' shared Python environment, mounted read-only and first on their PATH. Built on first use.

        It lives in a folder named after the lock and the interpreter, since a venv holds absolute paths and can't be
        moved: a changed lock or a new Python gets a new folder while runs on the old one go on. uv may hardlink
        from its cache, the sandboxes can't write to it. Bytecode is compiled up front, a read-only venv can't
        cache it.
        """
        interpreter = shutil.which(self.config.sandbox.python)
        if interpreter is None:
            log.warning("No Python environment: %s not found", self.config.sandbox.python)
            return None
        interpreter = os.path.realpath(interpreter)
        lock = (WORKSPACE_DIR / "uv.lock").read_bytes()
        folder = self.config.data_dir / "python" / hashlib.sha256(lock + interpreter.encode()).hexdigest()[:16]
        async with self._python_lock:
            if (folder / ".complete").exists():
                return folder / ".venv"
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True)
            for name in ("pyproject.toml", "uv.lock"):
                shutil.copyfile(WORKSPACE_DIR / name, folder / name)
            command = [
                self.config.sandbox.uv,
                "sync",
                "--frozen",
                "--compile-bytecode",
                "--quiet",
                "--python",
                interpreter,
            ]
            env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
            try:
                process = await asyncio.create_subprocess_exec(
                    *command, cwd=folder, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
                )
                output, _ = await process.communicate()
            except OSError as e:
                log.warning("No Python environment: %r", e)
                return None
            if process.returncode != 0:
                log.warning("No Python environment: %s", output.decode(errors="replace")[-1000:])
                return None
            (folder / ".complete").touch()
            log.info("Built the Python environment %s", folder)
        return folder / ".venv"

    def _snapshot_session(self, conv: Conversation) -> None:
        session = RunPaths(self._work_dir(conv)).session
        backup = session.with_suffix(".bak")
        if session.exists():
            shutil.copy2(session, backup)
        else:
            backup.unlink(missing_ok=True)

    def _restore_session(self, conv: Conversation) -> None:
        """Drops whatever a failed run added to the pi session."""
        session = RunPaths(self._work_dir(conv)).session
        backup = session.with_suffix(".bak")
        if backup.exists():
            shutil.copy2(backup, session)
        else:
            session.unlink(missing_ok=True)

    # Host tools

    def _tool_handler(self, conv: Conversation) -> Callable[[str, dict], Awaitable[str]]:
        async def handle(name: str, params: dict) -> str:
            try:
                if name.startswith("ticket_") or name == "note_create":  # The tracker blocks on HTTP
                    return await asyncio.to_thread(self._tool, conv, name, params)
                return self._tool(conv, name, params)
            except (StoreError, FileError, KeyError, TypeError) as e:
                raise ToolError(str(e)) from e

        return handle

    def _tool(self, conv: Conversation, name: str, params: dict) -> str:
        meta = {"thread": conv.url}
        if conv.game:
            meta["game"] = conv.game
        by = next((m.author for m in reversed(conv.known.values()) if not m.own), "")
        match name:
            case "set_game":
                return self._set_game(conv, params["game"])
            case "attach_files":
                return self._outboxes[conv.thread_id].add(params["paths"], params.get("archive"))
            case "contact_author":
                return self._contact_author(conv, params["repo"], params["severity"], params["reason"])
            case "ticket_create" | "note_create" | "plan_create":
                files = self._kept_files(conv, params.get("files") or [])
                doc_id = self.store.create(
                    name.removesuffix("_create"), params["title"], params["body"], meta, files, by
                )
                return f"Created {doc_id}."
            case "ticket_add_report":
                files = self._kept_files(conv, params.get("files") or [])
                resolved = self.store.add_report(params["id"], params["body"], meta, files, by)
                return f"Added the report to {resolved or params['id']}."
        raise ToolError(f"unknown tool: {name}")

    def _contact_author(self, conv: Conversation, repo: str, severity: str, reason: str) -> str:
        if severity not in SEVERITIES:
            raise ToolError(f"severity must be one of {', '.join(SEVERITIES)}")
        entry = self.hub_support.lookup(repo)
        contact = entry.contact(severity) if entry else None
        if entry is None or contact is None:
            raise ToolError(f"{repo} lists no {severity} contact; point the player to the plugin's GitHub issues page")
        note = f" The author's note in the plugin's hub entry: {entry.note}" if entry.note else ""
        if not (contact.user_id and contact.ping):
            return (
                f"Nobody is pinged; the author's contact for a {severity} is the {KIND_NAMES[contact.kind]} "
                f"{contact.url}: give the player that link.{note}"
            )
        key = repo.strip().lower()
        if key in conv.pinged_repos or any(p.repo == key for p in conv.author_pings):
            return f"The author was already asked in this thread.{note}"
        if self._pinged_recently(contact.user_id):
            return (
                "Nobody is pinged; the author was asked about another thread a short while ago. Point the player to "
                f"the plugin's GitHub issues page.{note}"
            )
        conv.author_pings.append(AuthorPing(repo=key, discord_id=contact.user_id, reason=reason))
        self.save(conv)
        return f"The author will be pinged after your answer.{note}"

    def _kept_files(self, conv: Conversation, files: list[dict]) -> list[KeptFile]:
        """Attachments and files the agent wrote, to keep in the store with where they came from."""
        work = self._work_dir(conv).resolve()
        received = (self.files_dir(conv.thread_id) / "received").resolve()
        kept = []
        for item in files:
            path, about = str(item["path"]), " ".join(str(item["about"]).split())
            source = (work / path).resolve()
            if source.is_relative_to(received):
                msg_id = source.name.split("-", 1)[0]
                known = conv.known.get(int(msg_id)) if msg_id.isdigit() else None
                origin = f"posted by {known.author}, {known.created:%Y-%m-%d %H:%M} UTC" if known else "posted"
            elif source.is_relative_to(work) and not any(p.startswith(".") for p in source.relative_to(work).parts):
                origin = "written by Clangy"
            else:
                raise FileError(f"{path} is neither an attachment nor in your work folder")
            if not source.is_file():
                raise FileError(f"{path} is not a file")
            limit = self.config.attachment_max_bytes  # The tracker checks its own limit after gzipping
            if source.stat().st_size > limit:
                raise FileError(f"{path} is larger than {human_size(limit)}")
            kept.append((source, f"{about} ({origin})" if about else origin.capitalize()))
        return kept

    def _set_game(self, conv: Conversation, game: str) -> str:
        if game not in ("se1", "se2"):
            raise ToolError("game must be se1 or se2")
        if conv.game == game:
            return "Already recorded, the knowledge is under knowledge/."
        conv.game = game
        note = self._knowledge_note(game)
        # Kept for the next run in case this one fails and its session is restored
        conv.host_notes = [n for n in conv.host_notes if not n.startswith(KNOWLEDGE_NOTE)] + [note]
        self.save(conv)
        knowledge = self._run_knowledge[conv.thread_id]
        link_all(self._work_dir(conv), knowledge.get(game, knowledge[None]))
        return f"Recorded. {note.removeprefix('[host] ')}"

    # Output

    def _drop_echo(self, conv: Conversation, answer: str) -> str:
        """The answer without a copy of the conversation at its start, which the pi session then holds instead."""
        known = conv.known.values()
        answers = [m.text for m in known if m.own]
        lines = [f"{m.author}: {m.text}" for m in known if not m.own]
        kept = text.drop_echo(answer, answers, lines)
        if kept != answer:
            log.warning(
                "Conversation %s: cut %d characters copied from earlier messages",
                conv.thread_id,
                len(answer) - len(kept),
            )
            replace_answer(RunPaths(self._work_dir(conv)).session, kept)
        return kept

    def _leaks(self, content: str) -> bool:
        lowered = content.lower()
        return any(marker.lower() in lowered for marker in self.config.secret_markers)

    def _guard(self, answer: str) -> str:
        if self._leaks(answer):
            log.warning("Answer withheld, it mentioned a secret marker")
            return text.refused()
        return answer

    def _pinged_recently(self, discord_id: int) -> bool:
        """Whether any thread pinged this author within author_ping_hours."""
        since = datetime.now(timezone.utc) - timedelta(hours=self.config.author_ping_hours)
        return any(c.pinged_at.get(discord_id, since) > since for c in self.conversations.values())

    async def _show(self, conv: Conversation, content: str, files: list[Path] | None = None) -> None:
        if conv.progress_message_id is None:
            conv.progress_message_id = await self.chat.send(conv.thread_id, content, files)
            self.save(conv)
        else:
            await self.chat.edit(conv.thread_id, conv.progress_message_id, content, files)

    async def _post_answer(
        self, conv: Conversation, answer: str, files: list[Path], posted: Callable[[], None]
    ) -> None:
        """Posts the answer, replacing the progress message; the files go with the last part. Calls `posted` once the
        first part is out."""
        footer = text.footer(self.chat.bot_name)
        parts = text.answer_parts(answer, footer)
        try:
            await self._show(conv, parts[0], files if len(parts) == 1 else None)
        except Exception:
            self._restore_session(conv)  # Nobody saw this answer, the messages stay queued
            raise
        ids = [conv.progress_message_id]
        conv.progress_message_id = None
        posted()
        self.save(conv)
        for i, part in enumerate(parts[1:], start=2):
            ids.append(await self.chat.send(conv.thread_id, part, files if i == len(parts) else None))
        now = datetime.now(timezone.utc)
        for message_id, part in zip(ids, parts):
            own = KnownMessage(
                author=self.chat.bot_name, text=part.removesuffix(footer).rstrip(), created=now, own=True
            )
            conv.known[message_id] = own
            self._message_threads[message_id] = conv.thread_id
        self.save(conv)
        await self._send_author_pings(conv)

    async def _send_author_pings(self, conv: Conversation) -> None:
        """Mentions in an edit don't notify, so each ping is a new message after the answer."""
        for ping in list(conv.author_pings):
            conv.author_pings.remove(ping)
            content = text.author_ping(ping.discord_id, ping.reason)
            if self._leaks(content):
                log.warning("Ping of %s's author withheld, it mentioned a secret marker", ping.repo)
            elif self._pinged_recently(ping.discord_id):
                log.info("Ping of %s's author skipped, another thread pinged them recently", ping.repo)
            else:
                conv.pinged_repos.append(ping.repo)
                conv.pinged_at[ping.discord_id] = datetime.now(timezone.utc)
                self.save(conv)
                try:
                    await self.chat.send(conv.thread_id, content, ping=ping.discord_id)
                except Exception:
                    log.exception("Couldn't ping %s's author in %s", ping.repo, conv.thread_id)
                continue
            self.save(conv)

    async def _update_progress(self, conv: Conversation, backend: Backend, progress: Progress, shown: str) -> None:
        while True:
            await asyncio.sleep(self.config.progress_interval)
            progress.ahead = backend.ahead_of(conv.key)
            current = progress.render(self.config.max_retries)
            if current != shown:
                await self.chat.edit(conv.thread_id, conv.progress_message_id, current)
                shown = current

    def _log_metrics(self, conv: Conversation, result: RunResult, stats: RunStats, timing: dict) -> None:
        """Appends the run's timing and token counts to the conversation's metrics.jsonl."""
        record = {
            "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "thread_id": conv.thread_id,
            "channel_id": conv.channel_id,
            "game": conv.game,
            "backend": conv.backend,
            "model": self.backends[conv.backend].config.model,
            "answered_by": sorted({r["model"] for r in stats.per_request if r.get("model")}),
            "run": conv.runs + 1,
            "ok": result.answer is not None,
            "timed_out": result.timed_out,
            "backend_failed": stats.backend_failed,
            "refusal": stats.refusal,
            "error": result.error,
            "answer_chars": len(result.answer or ""),
            "tools": result.tools,
            **timing,
            "prompt_tokens": stats.prompt_tokens,
            "cached_tokens": stats.cached_tokens,
            "completion_tokens": stats.completion_tokens,
            "requests": stats.per_request,
        }
        with open(self.conversation_dir(conv.thread_id) / "metrics.jsonl", "a") as f:
            f.write(json.dumps(record) + "\n")

    # Backend recovery

    async def monitor_backends(self) -> None:
        """Checks failed backends and retries the conversations waiting for one."""
        while True:
            await asyncio.sleep(self.config.health_interval)
            await self.retry_failed()

    async def retry_failed(self) -> None:
        for backend in self.backends.values():
            if not backend.healthy and backend.config.kind == "llamacpp":
                await backend.check_health(self.http)
        now = time.monotonic()
        if not any(b.available(now) for b in self.backends.values()):
            return
        for conv in self.conversations.values():
            if conv.status != "backend_error":
                continue
            if conv.thread_id in self._workers and not self._workers[conv.thread_id].done():
                continue
            conv.retries += 1
            conv.failovers = 0
            self.save(conv)
            self.trigger(conv)

    async def watch_tracker(self) -> None:
        """Keeps the sandbox's copy of the tracker's tickets current, so the agent finds duplicates."""
        if self.store.tracker is None:
            return
        while True:
            try:
                await asyncio.to_thread(self.store.tracker.refresh)
            except StoreError as e:
                log.warning("Tickets not refreshed: %s", e)
            await asyncio.sleep(self.config.tasks.refresh_interval)

    # Messages from the developers

    @property
    def outbox(self) -> Path:
        return self.config.data_dir / "outbox"

    async def watch_outbox(self) -> None:
        while True:
            try:
                await self.send_posts()
            except Exception:
                log.exception("Failed to read the outbox")
            await asyncio.sleep(OUTBOX_INTERVAL)

    async def send_posts(self) -> None:
        """Posts the messages and reactions queued in the outbox, each at most once. A done one goes to sent/, with
        the message links; one refused or failed goes to failed/, with the error."""
        for folder in ("sent", "failed"):
            (self.outbox / folder).mkdir(parents=True, exist_ok=True)
        for path in sorted(self.outbox.glob("*.md")):
            meta, body = frontmatter(path.read_text())
            try:
                await self._send_post(path.stem, meta, body)
            except Exception as e:  # Whatever went wrong, a person decides about it
                log.warning("Not posted: %s: %s", path.name, e)
                write_file(self.outbox / "failed" / path.name, document({**meta, "error": str(e)}, body))
            path.unlink()

    async def _send_post(self, name: str, meta: dict[str, str], body: str) -> None:
        ticket_ids, url = await asyncio.to_thread(self._post_thread, meta.get("to", "").strip())
        thread_id = int(url.rsplit("/", 1)[-1])
        parent = await self.chat.thread_parent(thread_id)
        if parent is None or self.config.channel(parent) is None:
            raise PostRefused(f"thread {thread_id} is not in a channel Clangy monitors")
        emoji = meta.get("react", "").strip()
        emoji = EMOJI_NAMES.get(emoji, emoji)
        footer = text.footer(self.chat.bot_name)
        if not body and not emoji:
            raise PostRefused("the message is empty")
        if len(body) + 2 + len(footer) > text.LIMIT:
            raise PostRefused(f"the message is over {text.LIMIT - 2 - len(footer)} characters")
        # The claim in sent/ comes first: a post cut short by a restart is never posted again
        sent = self.outbox / "sent" / f"{name}.md"
        meta = {**meta, "thread": url, "sending": utc_now()}
        try:
            with open(sent, "x") as f:
                f.write(document(meta, body))
        except FileExistsError:
            raise PostRefused(f"sent/{name}.md exists, it was posted before") from None
        done = []
        if body:
            try:
                message_id = await self.chat.send(thread_id, f"{body}\n\n{footer}")
            except Exception:
                sent.unlink()
                raise
            link = f"{url}/{message_id}"
            meta |= {"posted": utc_now(), "message": link}
            write_file(sent, document(meta, body))
            log.info("Posted %s in thread %s", name, thread_id)
            done.append(f"posted {name} from the outbox in the thread: {link}")
            if conv := self.conversations.get(thread_id):
                # Like an answer, so edits are noticed and a lost session gets it back; the note tells the model
                conv.known[message_id] = KnownMessage(
                    author=self.chat.bot_name, text=body, created=datetime.now(timezone.utc), own=True
                )
                self._message_threads[message_id] = thread_id
                about = f" about {', '.join(ticket_ids)}" if ticket_ids else ""
                conv.host_notes.append(f"[host] A developer had you post this in the thread{about}: {body}")
                self.save(conv)
        error = None
        if emoji:
            try:
                meta |= await self._react(thread_id, url, emoji)
            except Exception as e:
                if not body:
                    sent.unlink()
                    raise
                error = e  # The post went out, so its work log line still has to
            else:
                write_file(sent, document(meta, body))
                log.info("Reacted with %s to the start of thread %s for %s", emoji, thread_id, name)
                source = "" if body else f" for {name} from the outbox"
                tagged = f" and tagged the post {meta['tagged']}" if "tagged" in meta else ""
                done.append(f"reacted with {emoji} to the thread's first message{source}{tagged}: {meta['reaction']}")
        for ticket_id in ticket_ids:
            line = f"{utc_now()}: Clangy {', and '.join(done)}"
            subject = f"Post {name} in the thread of {ticket_id}" if body else f"React to the thread of {ticket_id}"
            target = f"vikunja:{ticket_id}" if self.store.tracker else ticket_id
            await asyncio.to_thread(self.store.log_work, target, line, subject, {"thread": url})
        if error is not None:
            raise RuntimeError(f"posted {meta['message']}, but the reaction failed: {error}")

    async def _react(self, thread_id: int, url: str, emoji: str) -> dict[str, str]:
        """Reacts to the message the thread starts from, and with ✅ tags a forum post as done. The keys for sent/."""
        channel_id = await self.chat.react_to_start(thread_id, emoji)
        done = {"reacted": utc_now(), "reaction": f"{url.rsplit('/', 1)[0]}/{channel_id}/{thread_id}"}
        if emoji == DONE_EMOJI:
            try:
                if tag := await self.chat.add_tag(thread_id, DONE_TAGS):
                    done["tagged"] = tag
            except Exception as e:  # The reaction is what counts, the tag only helps
                log.warning("Not tagged: thread %s: %s", thread_id, e)
                done["tag_error"] = str(e)
        return done

    def _post_thread(self, to: str) -> tuple[list[str], str]:
        """The tickets and the link of the thread a post goes to: a ticket's, or one Clangy has a conversation,
        record or ticket of."""
        if self.store.tracker:
            project = self.store.tracker.project()
            if not to.isdigit():
                to, _ = project.ticket(to)
            threads = {
                key: entry.meta["thread"]
                for key, entry in project.docs.items()
                if entry.kind == "ticket" and entry.meta.get("thread")
            }
        else:
            threads = self.store.ticket_threads()
        if to.startswith("DIS-"):
            if to not in threads:
                raise PostRefused(f"no ticket {to} with a thread")
            return [to], threads[to]
        if not to.isdigit():
            raise PostRefused("`to:` is neither a DIS ticket nor a thread id")
        tickets = sorted(t for t, link in threads.items() if link.rsplit("/", 1)[-1] == to)
        record = self.store.records / f"{to}.md"
        if conv := self.conversations.get(int(to)):
            return tickets, conv.url
        if tickets:
            return tickets, threads[tickets[0]]
        if record.exists() and "thread" in (meta := frontmatter(record.read_text())[0]):
            return [], meta["thread"]
        raise PostRefused(f"Clangy has no conversation, record or ticket of thread {to}")
