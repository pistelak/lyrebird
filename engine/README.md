# Lyrebird — engine

Transparent MITM mock proxy for iOS-simulator development. **No app rebuild** — routes the
simulator's traffic through a local [mitmproxy](https://mitmproxy.org) via a host-scoped PAC and a
CA trusted in the simulator, then applies per-endpoint overrides from a saved **scenario**.

One `mitmdump` process with an embedded control server does the work. Rules live in memory, so a
change made through the API takes effect instantly. Only the hosts listed in your profile are routed through the proxy — all
other Mac traffic stays DIRECT.

## Install (once)

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r requirements.txt  # locked runtime dependencies
```

For development, run `make setup` and `make check` from the repository root; see
[CONTRIBUTING.md](../CONTRIBUTING.md) for formatting, tests and dependency updates.

## Profiles

A **profile** is a directory holding everything specific to your API:

```
my-app/
├── profile.json     # { "schemaVersion": 1, "hosts": [...], "simBundleId": "com.example.Store" }
└── scenarios/
    ├── default.json          # -> the scenario `default`
    ├── orders-outage.json    # -> `orders-outage`
    └── checkout/
        └── cart-empty.json   # -> `checkout/cart-empty`
```

**A scenario is named by its path.** Files may sit in `scenarios/` or in one folder below it, and
the folder is part of the name every command takes: `lyrebird use checkout/cart-empty`,
`up --use checkout/cart-empty`, `validate checkout/cart-empty`. The name in the JSON is derived
from the path and ignored, so moving a file in Finder renames the scenario with nothing left to
contradict it. Two folders may each hold a `retry.json`; they are two scenarios.

Grouping stops at one level. A file deeper than that and a folder that cannot be listed are both
**reported** rather than skipped quietly — they appear in `loadProblems`, in `validate`, and against the scenario they belong to in
`scenariosNotWhole`, which is what `up --use NAME` reads before it launches anything.

Select one with `--profile PATH` (wins) or `LYREBIRD_PROFILE`; the default is
`~/.config/lyrebird`. `lyrebird init PATH` creates one from
`examples/`.

`hosts` are **exact hostnames** — `api.example.com` does not imply `sub.api.example.com`. An empty
list means *intercept nothing*: the engine honours it, and `up` refuses to start on it, because
there would be nothing for `up` to achieve. A malformed profile aborts rather than falling back to
a default — when `up` or the proxy reads it. `down` and `status` never parse the profile,
so a broken one cannot stop you restoring the network.

The profile directory may itself be a symlink, or live in a repository you point `--profile` at:
the path is resolved once at startup, and reaching the same directory through a link or by its real
name is the same profile. Inside it, what counts is where a path *resolves*, not whether it is a
link: a scenario file must resolve under the resolved `scenarios/` directory *and* under the
resolved profile. A `scenarios/` linked out of the profile therefore loads nothing; a single file
linked out, or into a sibling directory inside the profile, is skipped on its own. A grouped file
is held to exactly the same rule.

Such a file is not loaded at all: startup skips it with `path escapes …` in its load problems, and
`lyrebird validate` names it. That is the point — a scenario served from outside the profile is one
you cannot tell apart from a scenario that is in it. Move the whole profile, not the scenarios.

Scenarios you save go into the profile — that is what it is for. Everything the tool
writes for its own purposes stays out, in the macOS directory that matches how long the file
deserves to live:

| | |
|---|---|
| `~/Library/Application Support/Lyrebird/` | must survive: the CA |
| `~/Library/Application Support/Lyrebird/session/` | who holds the PAC: the session journal and its lock |
| `~/Library/Logs/Lyrebird/` | for a person to read: the proxy log — this is where the Console app looks |

There is **one PAC-owning session per user**, and `session/` is where it is written down:
`session.json` names the owner, the network service it took, the proxy settings that were there
before, and the proxy it started; `session.lock` is held for the whole of `up` and `down`, so two
runs cannot both snapshot the PAC and both install. Because the journal — not a control port — is
the authority, `lyrebird down` finds the running session from any profile, any port and any
directory.

`LYREBIRD_STATE_DIR` collapses the state and log directories underneath one directory, which is how
the tests keep their writes in a temp tree and how you get a single thing to delete. It does **not**
move `session/`: a PAC belongs to the Mac's network service, so who holds it is a fact about the
user and not about a state directory, and two state directories that each recorded an owner of
their own is exactly how a Mac ended up routed at a dead port.

The log file is keyed by the **profile fingerprint** instead — the first 12 hex characters of a
sha256 of the resolved profile path — so relocating a profile selects a different log. Nothing in
the profile itself changes. The proxy starts on `default`; `up --use NAME` names the scenario each
time. Each `up` that starts the proxy replaces the log at the selected path.

The split is not cosmetic. `tmutil isexcluded` reports Logs as excluded from Time Machine and
Application Support as included, so a log left in the wrong directory gets backed up forever to no
purpose. A profile, by contrast, *is* configuration — hand-edited and worth keeping in git — which
is why it lives in `~/.config` and neither of the above does.

## Use

```bash
../bin/lyrebird init ~/lyrebird-profiles/my-app
../bin/lyrebird --profile ~/lyrebird-profiles/my-app up --use orders-outage   # start, CA, PAC, scenario, app
../bin/lyrebird --profile ~/lyrebird-profiles/my-app status --json  # intercepting? which scenario? PAC state?
../bin/lyrebird --profile ~/lyrebird-profiles/my-app use another-scenario   # switch, from here on
../bin/lyrebird --profile ~/lyrebird-profiles/my-app down    # stop and restore previous settings
```

`up` prints a **🔴 INTERCEPT ACTIVE** banner only when one final observation says so: this proxy
answering on the port, this PAC routing to it, on the service the default route still carries.
Anything less unwinds — the settings go back, the journal goes away, the child is stopped — and it
exits 1. Nothing restores the settings afterwards: a proxy that dies leaves the Mac pointing at a
dead port until `lyrebird down` runs. `down` restores only what it can still prove is this
session's: a PAC somebody else has since set is never overwritten — it prints the recorded settings,
keeps the journal and exits 1. There is no idle self-shutdown.

There is one PAC-owning session per user, shared across simulators on the **same profile**. The
first `up` starts the proxy and installs the PAC; a later `up --simulator Y` on the same profile
attaches `Y` to the running proxy; `down --simulator X` detaches `X` and the last detach (or
`down --all`) stops the proxy and restores the previous settings. A second `up` for a *different*
profile, or for a simulator that is already attached, is refused. To put a different scenario in
front of an already-attached simulator: `lyrebird use NAME && lyrebird relaunch` (passing
`--simulator X` when more than one is attached). A default route that has moved to another network
service is `lyrebird down --all && lyrebird up`, which restores the old service before anything
takes the new one.

After `up`, **relaunch the simulator app** — URLSession caches the proxy config it saw at launch —
or set `simBundleId` in the profile and Lyrebird relaunches it for you. `up --use NAME` selects the
scenario and rewinds its sequences *before* that relaunch, and launches nothing at all if `NAME`
does not exist, did not load whole, or the running proxy is too old to say which of the two it is:
it says so, unwinds what it set up (for a second-simulator attach, detaching only that simulator
without touching siblings; if cleanup is reported incomplete, retry with
`lyrebird down --simulator <udid>`), and exits 1. `--no-relaunch` hands the
launch to the caller — a UI-test runner that starts the app itself — suppressing both the relaunch
and the reminder to do one by hand; it cannot be combined with `--relaunch BUNDLE`.

[The loop](../AGENTS.md#the-loop) in AGENTS.md has the reasoning: why selecting the scenario and
relaunching the app are one command, and what to do when something else owns the launch.

> **First run:** `up` generates Lyrebird's CA under
> `~/Library/Application Support/Lyrebird/mitmproxy/` and trusts it in the booted simulator.
> Boot the simulator first. Run `up --simulator X` again after erasing one.

### Which simulator

`up` — and every device-scoped command (`use`, `reset`, `prove`, `assert-answered`, `sequence
wait`, `recent`, `relaunch`, `status`, `down`) — takes `--simulator UDID-OR-NAME` (or top-level
`--simulator`, or `LYREBIRD_SIMULATOR`). Without it, a single booted/attached simulator is used;
with several booted and no choice made, `up` **refuses and lists them** rather than pass simctl's
`booted` keyword, which — per `simctl help` — "will choose one of them" without saying which.
`status --json` lists all attached simulators under `devices` (and reports the sole or selected
device under `simulator`), and `lyrebird relaunch [BUNDLEID]` relaunches the app on that device.

Names and UDIDs must match exactly and in full (`iPhone 17 Pro`, not `iPhone 17`). A device that
is absent or shut down is reported as such and the command exits non-zero — nothing falls back to
another device. Name a usable iOS simulator: a device that cannot serve one fails at CA trust or
at the launch, and either unwinds only that device's attach (or the whole `up` if it was the first).

**Per-simulator attribution and passthrough.** The PAC is installed once on the active network
service and scoped by hostname, while the addon attributes each client TCP connection once in
`client_connected` by resolving its socket to a descendant of an attached simulator's `launchd_sim`
process. Each attached simulator keeps its own active scenario, sequence cursors, answer counts and
run ids in the `Store`. Any connection that maps to no attached simulator — the Mac's own tools,
unattached simulators, or a lookup failure — is never answered from another device's scenario:
HTTPS connections are blind-tunnelled (`ignore_connection = True`) so they receive the real
upstream TLS certificate without errors, HTTP connections pass through unmodified, and intercepted
hosts are recorded in `/__mock__/recent` with `unattributed` set so missing answers can be diagnosed.

## Ports

| Port | What | Env override |
|------|------|--------------|
| 8080 | mitmproxy (traffic) — the PAC sends configured hosts here | `LYREBIRD_PROXY_PORT` |
| 8088 | control API + `/proxy.pac` | `LYREBIRD_CONTROL_PORT` |

The control API always binds 127.0.0.1; it is unauthenticated, so that is not configurable. Use
`LYREBIRD_PROXY_LISTEN_HOST` / `LYREBIRD_PROXY_ADVERTISED_HOST` to change where the *proxy* binds
and what the PAC advertises — those are deliberately separate settings.

## Admin API (`/__mock__/*`)

Device-scoped routes accept `X-Lyrebird-Device: <udid>` (mirroring `X-Lyrebird-Profile`). When
omitted, a single attached simulator is resolved automatically; with zero or multiple simulators
attached, unscoped device-specific calls return **409** `device_required` and an unknown UDID
returns **404** `unknown_device`.

- `GET /devices` · `POST /devices` (`{"udid", "name", "scenario"? | "inlineScenario"?}`) · `DELETE /devices/{udid}` —
  list, attach and detach simulators on the running proxy
- `DELETE /recent` clears the traffic history (scoped to `X-Lyrebird-Device` when provided; returns
  **409** `device_required` when omitted with 2+ simulators attached); each attached simulator keeps
  its own bounded ring buffer of 200 entries so parallel simulators cannot evict each other's
  traffic. Rules, sequence cursors, answer counts and run IDs are preserved. New traffic appears
  normally and event IDs are not reused.
- `GET /health` (reports `intercepting` / `proxyUp` / `pacEnabled` / `simBundleId` / `scenarios` /
  `sequences` / `answers` / `loadProblems` / `scenariosNotWhole`, and `pacError` when the PAC could
  not be read — `intercepting` is then unproven, not off — and `journalError` when the session
  journal could not be read) · `GET /recent`
  - Each `/recent` entry carries an engine-assigned `id` (`evt-1`, `evt-2`, …) so a client polling
    the list can keep a selection on the row the user picked, including across repeats of the same
    request. Ids replace any caller-supplied value, stay unique across the list's rollover, and
    restart with the proxy.
  - The PAC is read in a worker thread, one observation at a time, and health answers within a
    second whether or not it has finished, so a hung `networksetup` shows up as a `pacError`
    instead of stalling health and the proxy's traffic together.
  - `loadProblems` is one string **per problem** found while loading the scenario files — a scenario
    with two invalid overrides yields two — as `"<file>.json: …"`, or `"skipped <file>.json: …"`
    when the whole file was rejected. `scenarios` cannot carry any of it: a scenario whose invalid
    overrides were dropped, and a malformed `default.json` replaced by an empty in-memory
    `default`, are both listed there looking exactly like a scenario that loaded.
  - `scenariosNotWhole` is the same problems keyed by the scenario each belongs to
    (`{"orders-outage": ["orders-outage.json: …"]}`), which is what `up --use NAME` asks. The
    strings cannot answer it: a file named `orders-outage.json: backup.json` produces a
    `"skipped …"` line that begins exactly like a problem with `orders-outage`. A file whose
    *name* was rejected appears in `loadProblems` only — it could never have become a scenario.
  - `staleScenarioFiles` lists scenario files whose size or modification time changed, or that
    appeared or vanished, since the proxy read them (`["orders-outage.json", "checkout/added.json"]`);
    `lyrebird status` prints them as a warning. Metadata only: an edit that keeps both size and
    timestamp is not seen, a `touch` is, and a directory that cannot be listed discovers nothing, so
    every file read from it is reported. An empty list does not certify that what is served matches
    the disk. A successful `scenario reload` publishes fresh stamps with the fresh rules; a refused
    one keeps the old stamps beside the old rules, so the list stands.
- `GET /rules` — the active scenario's rules, each carrying `rewrite`, `answer` (its row from
  `answers`) and `sequenceState` (its row from `sequences`, or `null`). `?scenario=NAME` browses a
  loaded scenario instead: the same rules and the same `rewrite`, with `answer` and `sequenceState`
  `null` on every row, because cursors and counts belong to the scenario the proxy is actually
  serving. `active` says which of the two you are reading, and browsing never switches the proxy —
  that is `PUT /scenarios/active`. Naming the active scenario returns exactly the parameterless
  snapshot; an unknown name is **404** `unknown_scenario` and an empty one **400** `name_required`.
  A rejected `default.json` is the exception: `default` always exists in memory, so browsing it
  returns **200** with empty `rules` and the file's problems in `notWhole`.
  It exists so a client can show what a scenario rewrites without reimplementing rule semantics:
  `rewrite` is the *engine's* description of what that rule answers with — `active` (true unless
  the stored value is literal `false`), `mode`, the `status` that will actually be sent (200
  for a `replace` naming none; `null` for a patch forcing none, which keeps the real response's),
  `bodyKind`/`bodyBytes` sized as the payload is encoded (utf-8 or JSON, before any `Content-Encoding` the rule's headers ask for) and reported as none for a bodyless 204/304,
  `patchKeys`/`patchStrategy`, `delayMs` as it will actually be applied (with `delayCapped: true`
  when the rule asked for longer than the 60 s ceiling), and for a sequenced rule the `advanceOn`
  matcher as
  stored (`null` when it advances on its own answer), `advanceOnRule` — the id of the rule in the
  same scenario whose `match` describes exactly those requests, or `null` when no rule does — the
  `onExhausted` that will actually apply,
  and each step as the wire would answer it — `status`, `headers`, `body`, `bodyKind`/`bodyBytes`,
  and `inherited`, the fields it took from the parent rather than writing itself. A step body over
  256 KiB is sent as `null` with `bodyOmitted: true` (its size is still reported): every step is
  described after inheritance, so one large body on a parent would otherwise be repeated once per
  step. A sequenced rule leaves the top-level `status` and body fields empty,
  because its answers are its steps, and a patch reports no body of its own, because it answers with
  the upstream's. `notWhole` is this scenario's entries from `scenariosNotWhole`,
  so a window can say a rule was dropped instead of quietly showing a shorter list.
- `POST /reset` — start a fresh run in the active scenario: rewind sequence cursors and clear answer
  counts, for every rule or one named with `{"id": ...}`. Returns `{"scenario": …, "reset": {id:
  runId}}` — the run id per rule is what binds a later assertion to this boundary
- `GET /overrides` — the rules of the **active scenario**
- `GET /scenarios` · `PUT /scenarios/active` · `PUT /scenarios/inline`
  - Each listed scenario carries `group` — its folder, or `""` at the root of `scenarios/`. It is
    derived from the name, never stored: the folder a file sits in *is* the group.
  - `PUT /scenarios/inline` mounts an ephemeral scenario JSON object strictly on the targeted
    simulator (`X-Lyrebird-Device`) without writing to disk or disturbing sibling simulators;
    validation is all-or-nothing and `bodyFile` is refused.
- To add, change, move or remove a saved scenario, write, edit, move or delete its file and then
  `POST /scenarios/reload` `{"use": …}`. Nothing in the engine writes into a profile.
- `POST /scenarios/reload` `{"use": …}` (optional) — re-read every scenario file, for a profile
  edited outside the engine. All or nothing: any problem is **409**
  `{"error": "reload_refused", "problems": [...]}` and the proxy goes on serving what it already
  had. Stricter than startup, which is lenient because it has no earlier state to keep. **Run
  evidence is reset only for simulators whose active scenario changed on disk or was switched via
  `use`** — sibling simulators running unchanged profile scenarios or ephemeral inline scenarios
  keep their answer counts, cursors and run ids. If an active disk scenario is no longer on disk the
  reload refuses rather than falling back to `default`; `use` names its replacement.

A rule that fails validation is reported-and-dropped when its file is read, naming the rule and the
field. That is the only validation boundary there is, which is why a reload refuses whole: a file
somebody has just edited being silently half-loaded is indistinguishable from one that worked.

A scenario file that resolves outside `scenarios/` or outside the profile is not loaded at all, and
is named in the load problems — [Profiles](#profiles) has the layouts that cause it. A name that
could not be a path component is refused with **400** `{"error": "invalid_name", "detail":
"invalid scenario name …"}` when activating or browsing with it — a string that could never be a
scenario is refused rather than reported as one that is merely absent. A name nested more than one
level deep is refused the same way.

A `POST`, `PUT`, `PATCH` or `DELETE` carrying a body must send `Content-Type: application/json`,
and the `Host` header must be a loopback name with the control port. Cross-origin requests are
refused.

The CLI sends `X-Lyrebird-Profile: <fingerprint>` on every call, so a command run with `--profile B`
cannot read or change the profile A that actually holds the port: a mismatch is **409**
`{"error": "profile_mismatch", "running": …, "requested": …}`. Direct callers may omit the header
and are not checked. `GET /health` and `/proxy.pac` answer everyone — health is how a caller finds
out which profile is running (`down` needs that across profiles), and macOS fetches the PAC. Because
that reading is unscoped, a command that *interprets* it compares `profileFingerprint` itself: `up`
refuses, and `status` reports no interception and exits non-zero rather than presenting another
profile's proxy as this one's. The check runs in the proxy, so restart it
(`lyrebird down && lyrebird up`) after upgrading.

### Override shape

```json
{ "match": { "method": "GET", "path": "/api/v1/features" },
  "mode": "patch",
  "patch": { "features": [ { "id": "BETA_EXPORT", "enabled": true } ] },
  "patchStrategy": "appendToArray" }
```

- `replace` — return a canned `{status, headers, body}`. Short-circuits before the upstream, so it
  works even when the real API is unreachable and needs no auth.
- `patch` — proxy upstream, then JSON deep-merge into the **real** response. Needs a buffered
  upstream response whose content-type says JSON and whose body parses as JSON; streamed, oversized
  and non-JSON responses are passed through untouched and reported as `patchSkipped`.

Only `mode` is required. `id` is generated when omitted and `active` defaults to true, so a
hand-written scenario stays short — but an override with no `match` matches *every* request, so give
it at least a path.

An override supports these fields and no others — an unknown one is rejected rather than kept,
because a field the engine ignores is a rule that answers with a default instead of what its author
wrote — a rule carrying `statsu: 503` would otherwise load cleanly and reply 200:

| field | |
|---|---|
| `id` | Stable name for the rule. Generated when omitted; derived from the rule's content for scenario files. |
| `active` | `false` switches the rule off without deleting it. Default true. |
| `match` | Which requests this rule answers (see the matcher fields). |
| `mode` | `replace` answers locally; `patch` merges into the real response. |
| `delayMs` | Delay the matched response by this many milliseconds. |
| `status` | HTTP status of the answer (replace) or forced onto the real response (patch). |
| `headers` | Response headers (replace). |
| `body` | Response body, JSON or string (replace). |
| `bodyFile` | A file beside the scenario, served as its bytes; needs a `Content-Type` header (replace). |
| `patch` | JSON deep-merged into the real response (patch). |
| `patchStrategy` | `appendToArray` appends to arrays instead of replacing them (patch). |
| `sequence` | Answer differently as a scenario progresses (replace only). |
| `notes` | Free text for the author. Ignored by the engine. |

`bodyFile` answers with a file instead of a `body`: one file name, in the same directory as the
scenario file (`scenarios/banner.png` beside `scenarios/banner.json`, or inside the group's folder for
a grouped scenario), sent byte for byte under the `Content-Type` header the rule must carry — a
`Content-Encoding` header describes the file as it is, the proxy does not encode it again. It is
read when the scenario loads, so a missing, unreadable or escaping file drops the rule and marks the
scenario not whole, exactly like a malformed rule; replace the file, then `scenario reload`. A
bodyless status (204, 304) sends no body, file or not. `/rules` describes such a rule as
`bodyKind: "file"` with no size.

`notes` is the only free-text field — JSON has no comments, and a rule usually needs a sentence
saying why it exists. When a file is read, an override that carries an unknown field is reported and
skipped, naming the field; the rest of its scenario still loads at startup, and a reload refuses
whole.

Every number in a rule, wherever it sits — a body, a patch, a query — is a finite double or a signed
64-bit integer, and a rule carrying anything else is refused naming the field. The menu-bar app
decodes into those types; an identifier above 2^63−1 would be shown, and copied, rounded, so write it
as a string.

`match` supports these fields and no others — an unknown one is rejected rather than ignored,
because a typo'd field is not a stricter matcher but a missing constraint:

| field | |
|---|---|
| `method` | HTTP method, compared case-insensitively. Omit to match any method. |
| `path` | Path without the query string. `*` is the only wildcard; everything else is literal. |
| `query` | Query parameters that must all be present with these exact values. Others are ignored. |
| `bodyContains` | A substring that must appear in the request body. |

The vocabulary lives once, in `OVERRIDE_FIELDS` and `MATCHER_FIELDS` in `rules.py`, and the
validation that accepts or rejects a rule is generated from it. The two tables above are its
documentation, maintained by hand, so keep them in step with it.

`delayMs` delays a matched response (that flow only), up to a ceiling of 60 s — a typo must not be
able to wedge a flow indefinitely. The delay is applied before the mode is looked at, so it holds a
`replace`, a `patch` and a sequenced rule alike, and `GET /rules` reports the capped value. Most-specific wins: fewer wildcards first,
then a longer path, then more constraints — so a rule that also pins a query parameter beats a
generic rule on the same path. `lyrebird explain-match METHOD PATH` shows which rule a given request
would select and why each of the others would not, including the ones that matched and lost — which
is how you find out a rule is answering for sibling screens before it does it silently.

**`patchStrategy: "appendToArray"`** changes array handling for the *whole* recursive patch:
wherever the upstream value and the patch value at the same JSON path are both arrays, Lyrebird
returns the upstream items followed by the patch items. It is not scoped to one named array, and it
does not deduplicate. Without it, a patch array *replaces* the upstream array.

`patch` also works with no arrays at all:

```json
{ "match": { "method": "GET", "path": "/api/v1/users/me" },
  "mode": "patch",
  "patch": { "preferences": { "theme": "dark" } } }
```

Server-sent-event streams always pass through un-buffered, and bodies larger than 512 KB stream
rather than buffer. When a patch cannot be applied, the reason appears as `patchSkipped` in
`/recent` instead of the request silently looking unmatched.

## Sequences

A `replace` rule may answer differently as a scenario progresses. It holds a list of **steps** and a
cursor; `advanceOn` decides what moves the cursor.

```json
{ "match": { "method": "GET", "path": "/api/v1/items" },
  "mode": "replace",
  "sequence": {
    "advanceOn": { "method": "DELETE", "path": "/api/v1/items/*" },
    "steps": [ { "body": { "items": ["a", "b", "c"] } },
               { "body": { "items": ["a", "c"] } } ] } }
```

Omit `advanceOn` and it defaults to **`self`** — the cursor moves each time this rule answers, which
is what you want for "the first attempt fails, the second succeeds". Give it a matcher and the rule
becomes **idempotent**: repeated calls all return the current step, and only a request matching that
matcher moves it on. That is what makes delete-then-refresh reliable: a screen that fetches
its list twice on appear does not desynchronise the scenario.

`self` is not the same as a matcher copied from `match`. Matching order picks the *most specific*
rule, so a rule whose matcher fits a request may not be the rule that answered it — advancing on a
match it lost would spend a step it never served, and every later request would be off by one.

`advanceOn` takes the same vocabulary as `match` and is validated by the same code, but it must
constrain at least a `method` or a `path`: a matcher with neither matches everything, so every
request would advance the sequence.

**A step is the response half of an override** — `status`, `headers`, `body`, and nothing else.
Fields not set on a step are inherited from the rule, as a shallow overlay: a step's `headers`
*replaces* the rule's rather than merging, `{}` clears them, and an explicit `null` clears any
inherited field. `delayMs` belongs on the rule, not the step, so one delay applies to every step.

| `onExhausted` | after the last step |
|---|---|
| `error` *(default)* | Lyrebird answers `500` naming the rule and the counts |
| `repeatLast` | the last step answers again |

The default is `error` on purpose: repeating the last step would let a request the scenario never
planned for pass for a successful one.

Cursors live in memory, never in the profile, and reset when the scenario restarts — switching
scenario, editing the rule, or `lyrebird reset`. `GET /__mock__/health` reports
`sequences[]` with `nextStep`, `stepCount`, `exhausted`, `hasOverrun`, `serves` (how many times
each step has been served this run, keyed by step number) and an opaque `runId` that changes on
every reset. `/recent` records `sequenceId`, `selectedStep` and `advanced` per request —
separately from `matched`, so a request that only advanced a cursor is still visible.

## Proving a rule was in play

`GET /__mock__/health` also reports `answers[]`: one `{id, active, count, runId}` per rule in the
active scenario, counting the requests it has answered since the last `POST /reset` and naming the
run they were counted in. The `runId` is the token `POST /reset` returned for that rule — the same
one `sequences[]` reports — not a second identity: one boundary, read by both views.

The three states a caller has to keep apart: no `runId` key means this engine cannot say which run
its counts belong to; `"runId": null` means the rule has no run state at all — never reset, never
near a request, or dropped by a scenario switch or a replacement under the same id; and a `runId`
matching the one you hold, with `count: 0`, means your run happened and nothing answered in it.
Only the last is evidence about the boundary you drew.

The count is taken where the answer is produced — when a `replace` writes its response, and when a
`patch` has actually merged into a JSON upstream — not when the request is recorded. That is what
makes it trustworthy as a test assertion: a rule that matched but lost to a more specific one is
never credited, a patch dropped for a non-JSON upstream is never credited, and a `replace` whose
flow dies on the way back to the client still is, because it did answer. The evidence also outlives the request's entry in the bounded `/recent`
buffer.

`lyrebird assert-answered ID` reads `answers[]` and exits non-zero unless the rule has answered
since the reset; `--run RUNID`, the token `lyrebird reset ID --json` hands back, additionally
requires the count to belong to that run, so a boundary that moved under the test fails rather than
passing on someone else's count.
[Five things worth knowing before you start](../AGENTS.md#five-things-worth-knowing-before-you-start),
item 2, has the exit-code table — 1 for an assertion made and failed, 3 for one that could not be
made — and how a harness should act on each.

Sequences are `replace`-only. A `patch` needs the upstream response, so it could not answer locally
when exhausted, and a patch skipped by a streamed or non-JSON upstream would spend a step the app
never saw.

## Scenarios

Named, saveable scenarios under `<profile>/scenarios/`. One active scenario drives the proxy. The
bundled examples are `enable-beta-export`, `orders-outage`, `slow-profile`, `checkout-edge-cases`,
`remove-item-then-refresh` and `retry-then-succeed` — the last two demonstrate the two sequence
triggers.

A scenario file carries `schemaVersion: 1`. It may be omitted, but any other value is refused whole:
a file written for a format this engine does not read would otherwise load with the wrong rules,
silently and only in the ways the format changed. Its optional `notes` must be a string and
`verified` true or false; the menu-bar app requires those types and refuses the whole scenario list
over one wrong field, so the engine refuses the file first and names it.

## Checking a scenario file without starting anything

Startup keeps the rules it can read and reports the rest, so a scenario can be live and quietly
missing the rule a test depends on. Two commands answer that from the file alone — no proxy, no
network change, nothing written to the profile:

```bash
lyrebird validate orders-outage                                           # does it load whole?
lyrebird explain-match --scenario orders-outage GET '/api/v1/orders/42'   # which rule would win?
```

`validate` exits 0 only when every scenario named loads whole, and `explain-match --scenario` exits
non-zero when the file did not load whole even if it selected a rule. Under `--json` the first
gives `{"ok", "problems", "scenarios": [{"name", "file", "loaded", "ok", "overrideCount",
"problems"}]}` and the second gives the live command's shape plus a `problems` list, so neither
has to be parsed as prose.

Both read scenario files through `store.load_scenario_file`, the function `Store._load` loops over
at startup, and rank with `rules.find_override` — so the verdict is the engine's, not a second
opinion about it.

[Making a scenario](../AGENTS.md#making-a-scenario) has the transcripts and how to read them.

## Files

`../bin/lyrebird` (launcher) → `cli.py`, which holds the `lyrebird` group and registers the
commands its siblings define: `supervisor.py` (start, stop, PAC, status) · `simulator.py` (which
device, CA trust, relaunch) · `scenario.py` (scenarios and rules on the running proxy) ·
`evidence.py` (runs, sequences, answer counts) · `offline.py` (`validate`, `explain-match` — reads
files; the live `explain-match` only reads the proxy) · `api.py` (control-API calls and their profile scoping) · `ui.py`
(colours, banner, log tail). Behind them: `addon.py` (mitmproxy addon) · `rules.py`
(match/patch/validate, unit-tested) · `ownership.py` (the record types, the journal's codec and the
classifier `up` and `down` act on) · `session.py` (the journal: root, lock, read, write) ·
`procs.py` (the psutil adapter — is the process this journal names still that process?) ·
`control.py` (aiohttp API) · `store.py` · `netproxy.py` · `config.py` (paths, ports, host scoping) ·
`examples/`.

## Tests

```bash
.venv/bin/python -m pytest tests/ -q
```

`test_rules.py` covers matching order, patch merging, sequences and override validation;
`test_store.py` and `test_control.py` cover scenario loading, path containment and the control
API's Host/Origin/Content-Type guard; `test_config.py` pins the host-scoping agreement between the
addon, mitmproxy's `allow_hosts` and the generated PAC, with `test_addon.py`, `test_netproxy.py`
and `test_launcher.py` covering the mitmproxy options, the `networksetup` parsers and how
`bin/lyrebird` finds its engine.

`test_ownership.py` pins the classifier every PAC decision goes through — the overlaps between
"ours", "the baseline" and "already restored" — and the strictness of the journal's decoder.
`test_session.py` covers the journal itself: what reads as unreadable rather than absent, and that a
real process holding the lock makes the next command refuse rather than proceed. `test_procs.py`
covers the psutil adapter at the process seam, with real children for the reuse and escalation
paths.

The largest of them is the CLI suite, split by concern the way the commands are: `test_cli_up.py` ·
`test_cli_down.py` · `test_cli_status.py` (one file per command) ·
`test_cli_evidence.py` (`sequence`, `reset`, `assert-answered`) · `test_cli_offline.py`
(`explain-match` and `validate`) · `test_cli_profile.py` (which profile a control call means) ·
`test_cli_launch.py` (selecting the scenario before the app is launched) · `test_cli_simulator.py`
(which device the CA and the relaunch land on), over the doubles they share in `cli_doubles.py`. It
is almost entirely failure paths — an unreadable journal, a foreign PAC, nothing to stop, a proxy
running someone else's profile, a proxy that is alive but silent.

All of it is hermetic — the simulator, the network and the proxy are replaced with doubles — so it
checks the orchestration but cannot prove that CA trust, relaunch, PAC routing or teardown work
against a real simulator and a real network service; [CONTRIBUTING.md](../CONTRIBUTING.md) has the
acceptance checks that do, and when to run them.
