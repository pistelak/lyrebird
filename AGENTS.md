# Developing Lyrebird

For changes to this repository, read [CONTRIBUTING.md](CONTRIBUTING.md) first.

- `engine/`: flat Python runtime modules, with tests in `engine/tests/`.
- `menubar/`: lightweight AppKit menu-bar status and demo-switcher app (`project.yml` generates the Xcode project).
- `acceptance/`: synthetic iOS fixture; real interception checks are opt-in.
- `make setup` installs dependencies; `make doctor` checks the toolchain.
- `make format` formats sources; `make check` runs local/CI checks (`make check-engine`, `make check-app`, `make test-engine TEST_ARGS="-k reset"`). Python tests need permission to bind local sockets.
- `make acceptance` changes real simulator/network state; read [CONTRIBUTING.md](CONTRIBUTING.md) and the contract below before running it.

Use generic project names, reserved example domains (`example.com`, `com.example.*`), portable paths, and synthetic payloads in all tracked content. Never copy unrelated project names, internal paths, real profiles, or private publication-check rules into this repository. Keep any local maintainer hooks untouched.

---

# Operating Lyrebird from an agent

Lyrebird's contract for coding agents; assumes a shell and JSON.

## Golden loop

Always pass `--profile` explicitly. When more than one simulator is booted or attached, pass `--simulator <udid>` (or export `LYREBIRD_SIMULATOR=<udid>`).

```bash
# Saved scenario from the profile:
lyrebird --profile PATH validate NAME
lyrebird --profile PATH --simulator UDID up --use NAME
lyrebird --profile PATH --simulator UDID prove ovr_x --timeout 30 -- ACTION…
lyrebird --profile PATH --simulator UDID down

# Or an ad-hoc / temporary mock without touching the shared profile:
lyrebird --profile PATH --simulator UDID up --use-file /tmp/agent-mock.json
lyrebird --profile PATH --simulator UDID apply /tmp/agent-mock.json   # or `apply -` from stdin
```

With one simulator booted and attached, `--simulator UDID` can be omitted.

### Core rules

- **Profile:** Always pass `--profile`. Never commit a profile to a public repo.
- **Dev & simulators only:** Never point Lyrebird at production.
- **Check exit codes:** Exit `0` means the postcondition was met, never merely that the command ran.
- **Relaunch after `up`:** `URLSession` caches proxy settings at launch. Set `simBundleId` in `profile.json` so `up --use NAME` / `up --use-file PATH` selects the scenario *before* relaunching the app. Pass `--no-relaunch` when a test runner owns the launch, and start it only after `up` exits `0`. Mid-run switches (`use`, `apply`) affect subsequent requests and relaunch nothing — run `lyrebird --profile PATH --simulator UDID relaunch` when launch responses were cached.
- **Cleanup is mandatory:** `up` unwinds automatically on failure (a second-simulator attach unwinds only its own simulator; if incomplete cleanup is reported, retry with `lyrebird down --simulator <udid>`). Always run `lyrebird down --simulator <udid>` on every exit path of a simulator you attached (`down --all` only when intentionally stopping the whole session). Never run `down` over another profile's session.

## Parallel agents on one Mac

Several agents sharing the **same profile** can run side by side, each on its own booted simulator:

- **Attach:** First `up --simulator X` starts the proxy and installs the host-scoped PAC. Subsequent `up --simulator Y` calls on the same profile trust the CA in `Y`, attach `Y`, and relaunch only `Y`'s app. Attaching an already-attached simulator is refused.
- **Isolation:** Each simulator gets its own active scenario, sequence cursors, answer counts, `runId`s, and 200-entry `recent` ring buffer. Connections from the Mac (`curl`, browsers) and unattached simulators are blind-tunnelled (HTTPS) or passed through (HTTP) unmodified and logged as `unattributed` in unscoped `recent`.
- **Ad-hoc mocks without disturbing siblings:** Prefer `up --use-file PATH` or `apply PATH` (`apply -` from stdin) over editing shared profile files. Ephemeral scenarios live in memory on that simulator only, validate all-or-nothing, refuse `bodyFile`, and never touch disk or sibling runtimes. Switching back with `use NAME` clears the inline scenario.
- **Shared profile reload:** `lyrebird --profile PATH scenario reload [--use NAME]` refuses whole on any file error and resets run evidence **only** for simulators whose active scenario changed on disk or was switched via `--use` — unchanged and inline siblings keep their run evidence.
- **Detach:** Run `down --simulator <udid>` when done. Detaching `X` leaves `Y` intercepting; detaching the last live simulator stops the proxy and restores the prior PAC settings. Bare `down` refuses while 2+ booted simulators are attached.
- **Different profiles:** One proxy serves one profile. If another profile owns the session, `up` refuses naming its port and profile — poll `LYREBIRD_CONTROL_PORT=<port> lyrebird status --json` until `proxyUp` is `false` before retrying.

## Proving a mock was in play

A negative UI assertion ("section hidden") passes whether your mock matched or never fired. Prove the rule actually answered inside your run boundary:

```bash
lyrebird --profile PATH --simulator UDID prove ovr_x ovr_y --timeout 30 -- ACTION…
```

`prove` resets each named rule, runs `ACTION` (an argv after `--`, never a shell string; use `-- zsh -c '…'` for pipelines), and asserts each rule answered under its own `runId`. Use `--timeout N` whenever `ACTION` returns before the app finishes fetching.

Manual equivalent (for interactive UI driving between reset and assert):

```bash
RUN=$(lyrebird --profile PATH --simulator UDID reset ovr_x --json | jq -r .reset.ovr_x)
# trigger UI action
lyrebird --profile PATH --simulator UDID assert-answered ovr_x --run "$RUN" --timeout 30
```

| Exit (`prove` / `assert-answered --run`) | Meaning |
|---|---|
| `0` | Every named rule answered in the run its reset started |
| `1` | A rule is in that run and answered nothing (including inactive rules) |
| `2` | CLI usage error |
| `3` | Assertion could not be made: reset refused, action failed to start or exited non-zero, `runId` changed or is `null` (scenario switch/reload/replacement), unknown rule, unreachable/foreign/ambiguous proxy or simulator — resolve and re-run |

Without `--run`, `assert-answered` checks whichever run is current and every failure exits `1`.

## Sequences (state transitions)

For multi-step flows (delete-then-refresh, retry-then-succeed), a `replace` rule can carry `sequence`:

```json
{
  "id": "ovr_items",
  "match": { "method": "GET", "path": "/api/v1/items" },
  "mode": "replace",
  "sequence": {
    "advanceOn": { "method": "DELETE", "path": "/api/v1/items/*" },
    "steps": [
      { "body": { "items": ["a", "b", "c"] } },
      { "body": { "items": ["a", "c"] } }
    ]
  }
}
```

- Omit `advanceOn` to advance on the rule's own answers (retry logic). Provide a matcher so repeated reads stay idempotent until the mutating request arrives.
- Default `onExhausted` is `"error"` (returns `500`); set `"repeatLast"` if extra calls are expected.
- Reset immediately before triggering the action, then wait for a step:
  ```bash
  lyrebird --profile PATH --simulator UDID reset ovr_items
  # trigger action
  lyrebird --profile PATH --simulator UDID sequence wait ovr_items --step 2 --timeout 30
  ```

## Scenarios & validation

Saved scenarios are JSON files in `<profile>/scenarios/` (or one folder deep: `scenarios/checkout/cart-empty.json` → `checkout/cart-empty`; the path is the name). Lyrebird never writes into a profile.

- `mode`: `"replace"` (local response: `status`, `headers`, `body`, or `bodyFile` beside the scenario with `Content-Type`) or `"patch"` (deep-merge `patch` into JSON upstream; optional `patchStrategy: "appendToArray"`, optional `status`).
- `match`: `method`, `path` (`*` wildcard), `query`, `bodyContains`. Unknown fields on `match` or override are rejected. Most-specific match wins.
- Optional fields: `id` (derived if omitted), `active` (default `true`), `delayMs` (capped at 60 s), `notes`.

Check files offline before starting anything:

```bash
lyrebird --profile PATH validate [NAME] [--json]
lyrebird --profile PATH explain-match [--scenario NAME] GET '/api/v1/orders/42' [--json]
```

Inspect live state and traffic:

```bash
lyrebird --profile PATH [--simulator UDID] status --json   # exits 0 only when up & intercepting for this profile
lyrebird --profile PATH [--simulator UDID] recent [--json]
```

## Reference

- Full rule schema, matching precedence, control API (`/__mock__/*`, `X-Lyrebird-Profile`, `X-Lyrebird-Device`), and ports: [engine/README.md](engine/README.md)
- Failure symptoms, PAC recovery, and proxy log locations: [TROUBLESHOOTING.md](TROUBLESHOOTING.md)
- Security model and CA removal: [SECURITY.md](SECURITY.md)
