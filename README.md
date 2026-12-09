# systemd-service-healer

Restart dead systemd services like an adult.

The two usual options are both bad: restart everything blindly on a timer
(restart storms, services restarted into the dependency outage that killed
them), or find the service dead in the morning. This healer takes the third
option for each service you declare:

1. **Check** — `systemctl is-active`.
2. **Gate** — if it's down, verify its declared dependencies first. A
   service whose database is still down is *not* restarted into the same
   wall; the unmet dependency is named in the output and the log.
3. **Back off** — exponential backoff per service (1 → 2 → 4 → … minutes,
   capped, default cap 30). A crash-looping service is not restarted
   forever. Backoff resets to 1 minute when the service is seen healthy.
4. **Log** — every check, restart, and skip is appended to a JSONL event
   log: timestamp, service, was-active, action, success, detail.

## Usage

```bash
cp services.json.example services.json   # edit: your services + their deps
python3 service-healer.py check          # status only, changes nothing
python3 service-healer.py heal           # restart what's down, if allowed
python3 service-healer.py status         # backoff state per service
python3 test_service_healer.py           # run the tests (no systemd needed)
```

Run `heal` from cron every few minutes, or from a systemd timer. Restarting
services usually needs root — run it as root or give it a sudoers rule for
`systemctl restart` of exactly your services.

## Config

```json
{
  "max_backoff_minutes": 30,
  "services": [
    {"name": "my-api.service",
     "dependencies": [
        {"type": "service", "name": "postgresql.service"},
        {"type": "command", "argv": ["test", "-f", "/run/my-api/config.ready"]},
        {"type": "file",    "path": "/var/lib/my-api/data.db"}
     ]}
  ]
}
```

Dependency types:

| Type | Satisfied when |
|---|---|
| `service` | `systemctl is-active <name>` succeeds |
| `command` | the argv (run **without a shell**) exits 0 |
| `file` | the path exists |

Paths: `--config` / `$SERVICE_HEALER_CONFIG` for the config; state and log
default to the config's directory and can be overridden with `--state` and
`--log`.

## Design notes

- All subprocess calls use argv lists. Nothing is ever run through a
  shell, so a config value can never become shell syntax.
- Backoff state is a local JSON file — deliberately. This is one-box
  service hygiene, not cluster consensus; if you run the healer on two
  boxes against the same service you have two boxes too many.
- `check` mode never restarts anything, so it's safe to wire into
  monitoring.
- The healer merges two smaller tools: a backoff/dependency healer and a
  JSONL-logging process resurrector.

## Limits

- It restarts; it does not diagnose. If a service dies for a real reason,
  the healer buys you uptime and a clean event log, not a fix.
- Dependency checks are presence probes (active / exit 0 / exists), not
  deep health checks — a service can be "active" and still broken.
- No alerting built in. The JSONL log is the interface: point your
  existing alerter at `restart` events with `"success": false`.

## License

MIT
