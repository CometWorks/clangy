# Testing

```bash
uv run pytest
```

The suite runs offline in about a minute and a half. `tests/conftest.py` fails any connection that isn't loopback or a unix socket, puts a fake `uv` first on `PATH` so the sandboxes' Python environment never downloads packages, and CI (`.github/workflows/tests.yml`) runs pytest in a network namespace that has only loopback.

- `tests/fakes.py` has a scripted backend serving both the OpenAI chat completions and the Anthropic Messages API (streaming, reasoning, tool calls, usage, llama.cpp `timings` and slot endpoints, and failures: error statuses with `Retry-After`, stalls before and during the stream, errors inside the stream), a fake Discord `Chat`, and a fake Vikunja (`FakeVikunja`: the task, comment, attachment, label, relation and Kanban bucket endpoints the tracker uses, with the server's 50-item page cap) on a local port. The `backend` and `backend2` fixtures start one each.
- `tests/test_core.py` drives the core through the fake chat with a fake agent that talks to the host socket like the pi extension does: triggers, queueing, splitting, timeouts, backend failures, failover and balancing, game switching within a run, tools, files, cutting copied turns from answers, the secret guard, forum titles and tags, reactions, restarts and lost pi sessions, and the developers' posts and reactions from the outbox.
- `tests/test_missed.py` covers what was posted while Clangy was offline, runs cut short by a restart, empty mentions after a request, and that each way from one backend to another keeps the request and its progress message, with and without a restart.
- `tests/test_files.py` covers the checks and ZIP grouping of files the agent sends.
- `tests/test_proxy.py`: request forwarding, keys, `extra_body` and `headers`, usage and timings, the Anthropic key and version headers, every kind of backend failure, the socket relay to the proxy. `tests/test_backend.py`: the run queue, ETA, cooldowns, health checks, slot pinning.
- `tests/test_tracker.py` covers tickets and notes in Vikunja: numbering past the page cap, reports on open and closed tickets, the Markdown copies, gzipped attachments, refused uploads, escaped HTML, note links and the Notes bucket.
- `tests/test_migration.py` checks archive imports, repeated runs, attachment compression and links when archive numbers overlap with project indexes. It also checks reference rewriting, interrupted updates, conflicting edits, resume and rollback in `scripts/migrate-project-ids.py`.
- The rest cover one module each: the message cache, the store (tickets, notes, plans and records), knowledge sync, the command line built for pi, `clangy check`, the Discord message conversion, the config validation, the Discord texts, the timings summary.
- `tests/test_pi_integration.py` runs the real pi with Clangy's extension against the fake backend. It is skipped where pi isn't installed (CI) and takes about a minute. It also checks that a session moves between backends unchanged, including between Qwen and Claude, and that pi ends its turn when a stream breaks.

## Not covered yet

- firejail itself: the tests check the command line, not a jailed run. `clangy check` on the host runs a probe through the real sandbox (see deployment.md).
- Real models: `scripts/replay.py` replays one made-up thread against a llama.cpp server (`--url`) or the backends of a config file (`--config`, `--backend`, keys from the environment) and prints the timings and token counts. Past support threads aren't replayed.
- Discord itself: tested by hand on the three channels the nas serves.
