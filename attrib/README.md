# helm-attrib — HELM call-attribution observer

**Ticket: HELM-74** (this build) | consumed by **HELM-73** (admission-control design)

## Purpose

Nobody could tell which process/agent re-warms or loads the 35B model — the
An agent heartbeat (and anything else) can hit Ollama on `:11434` directly,
bypassing `helm-proxy` on `:18790`. That's a visibility gap: HELM's routing
policy only sees traffic that goes *through* helm-proxy.

`helm_attrib.py` is a **log-only observer**. It never blocks, throttles, or
modifies a request. It watches:

1. Every TCP connection that dials out to Ollama's `:11434`, and attributes
   it to a PID, process name, full cmdline, and unix user.
2. Model residency (`/api/ps`) — what's loaded, how much VRAM, when it
   expires — polled every tick, diffed against the previous tick.
3. GPU utilization, sampled once a minute into a heartbeat event.

When a model load is detected, the observer attaches every connection that
opened within a ±10s window as "suspects" — in practice this is almost
always exactly one process, which is the direct answer to "what re-warmed
the 35B."

This data feeds HELM-73 (admission control): you can't design a gate without
knowing who's walking through the door unannounced.

## Design notes

- Python 3 stdlib only. No new dependencies.
- Poll loop, 5s interval (`POLL_INTERVAL_SEC` in the script).
- Connections: `ss -tnpH state established '( dport = :11434 or sport = :11434 )'`,
  run as root (via the systemd unit) so `ss -p` can resolve PIDs owned by
  other users (<service-user>, etc). The observer keeps only the *client* side of
  each socket pair — i.e. entries where the peer port is `:11434` and the
  local port is not. The server-side view (comm == `ollama`) is dropped;
  it never tells you who called.
- Per-connection attribution reads `/proc/<pid>/cmdline` and
  `/proc/<pid>/status` (Uid) directly — both are best-effort and tolerate
  the process having already exited between the `ss` snapshot and the read.
- Storage follows the house rule that watcher state never shares storage
  with the thing being watched: SQLite at `attrib.db` (own file, own
  directory, WAL mode so `--report` can read live while the daemon writes),
  plus a parallel JSONL log at `logs/attrib.jsonl` for grep/tail-friendly
  access. JSONL auto-rotates on startup if it exceeds 100MB (renamed with a
  date suffix, never deleted).
- Files are created world-readable (dirs `755`, files `644`) so `--report`
  works for `<operator>` without `sudo`, even though the daemon itself runs as
  root.

## Event schema (`events` table / JSONL records)

| field | meaning |
|---|---|
| `ts` | UTC ISO-8601 timestamp |
| `kind` | `conn_open` \| `conn_close` \| `model_load` \| `model_unload` \| `heartbeat` \| `daemon_start` |
| `model` | model name (load/unload events only) |
| `pid` | attributed PID (connection events only) |
| `comm` | process comm/name from `ss` |
| `cmdline` | full `/proc/<pid>/cmdline`, space-joined |
| `uid` / `user` | numeric uid + resolved username |
| `laddr` / `raddr` | local/remote `ip:port` |
| `extra_json` | kind-specific payload, see below |

`extra_json` contents by kind:
- `conn_close`: `{"duration_sec": <float>}`
- `model_load`: `{"size_vram", "expires_at", "context_length", "parameter_size", "quantization_level", "suspects": [<conn_open event dicts within +/-10s>]}`
- `model_unload`: last known residency info for that model
- `heartbeat`: `{"gpu_util_pct", "resident_models": [...], "open_conn_count"}`
- `daemon_start`: `{"seeded_models": [...]}` — whatever was already resident when the observer started (not treated as a fresh load)

## Usage

Daemon runs under systemd (see below). To query attribution manually:

```bash
python3 <ops-tree>/helm-attrib/helm_attrib.py --report        # last 1h (default)
python3 <ops-tree>/helm-attrib/helm_attrib.py --report 6      # last 6h
```

Report output: model load/unload events with their suspect processes, a
top-talkers table (comm → conn_open count), current live residency
(`/api/ps`), and the most recent heartbeat. Safe to run while the daemon is
active — SQLite WAL mode allows concurrent reads.

## Systemd

Unit: `/etc/systemd/system/helm-attrib.service`. Runs as `root` (required
for `ss -p` to resolve PIDs owned by other users — <service-user>, etc). `Restart=always`,
`MemoryMax=256M`. Pure observer — never stop/restart other services to
manage this one.

```bash
sudo systemctl status helm-attrib.service
sudo systemctl restart helm-attrib.service
journalctl -u helm-attrib.service -f
```

## Explicitly out of scope for v1

- No intervention, no throttling, no blocking — pure observation.
- Does not touch helm-proxy, Ollama config, or any admission logic.
- Does not write to Postgres/`example_crm` — watcher state stays local
  (house rule: watcher storage never shares storage with the watched
  system).

## Related

- Ticket **HELM-74** — this build (call-attribution log)
- Ticket **HELM-73** — admission-control design that consumes this data
- Backpressure spec: `<ops-tree>/docs/specs/2026-06-21_helm-example-crawler-legacy-backpressure-spec-v0.1.md`
-
