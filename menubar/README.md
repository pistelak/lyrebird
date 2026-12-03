# Lyrebird — menu-bar app

Lightweight native AppKit menu-bar client (`LSUIElement`) for the Lyrebird engine — a thin status
indicator, kill switch, and demo scenario switcher over the control API on `:8088` and the
`lyrebird` CLI. No proxy logic lives in Swift; the engine stays the single source of truth.

## Build

Requires **macOS 26 or newer** and **Xcode 26 or newer** (macOS 26 SDK). The Xcode project is
generated from `project.yml` via [XcodeGen](https://github.com/yonaskolb/XcodeGen) and is not
committed:

```bash
# From the repository root:
make setup-app
make check-app              # swift-format lint, build, unit tests, fixture build
make install-app            # Release build into /Applications and launch
```

Or open the generated `menubar/Lyrebird.xcodeproj` in Xcode. See [CONTRIBUTING.md](../CONTRIBUTING.md)
for pinned tools and formatter setup.

### Release versioning

`project.yml` sets `MARKETING_VERSION: "0.0.0"` and `CURRENT_PROJECT_VERSION: "0"` as development
placeholders. Stamp releases on the `xcodebuild` command line and verify the built bundle:

```bash
MARKETING=1.2.3 BUILD=42 && \
xcodebuild -project Lyrebird.xcodeproj -scheme Lyrebird \
  -configuration Release -derivedDataPath .build -destination 'platform=macOS' \
  MARKETING_VERSION="$MARKETING" CURRENT_PROJECT_VERSION="$BUILD" build && \
scripts/verify-version.sh .build/Build/Products/Release/Lyrebird.app "$MARKETING" "$BUILD"
```

Builds are **ad-hoc signed** (`CODE_SIGN_IDENTITY: "-"`, hardened runtime off) for local use. To
distribute, configure `DEVELOPMENT_TEAM`, Developer ID signing, `ENABLE_HARDENED_RUNTIME`, and
notarization.

## Menu-bar controls

- **Status icon:** filled bird with a **green dot** while intercepting, **orange dot** when a proxy
  is up but not intercepting, unreadable, or running another profile, and an **outlined bird** with
  no dot when stopped. Local Debug builds add a circle around the bird.
- **Start / Stop:** starts interception (`lyrebird up`) or stops it (`lyrebird down` / `down --all`
  when multiple simulators are attached). When multiple simulators are booted, **Start on** lists
  each booted simulator; while intercepting, **Attach Simulator** offers any remaining booted
  simulators.
- **Multi-simulator controls:** when 2+ simulators are attached, a **Simulators** section lists
  each device and its active scenario, scopes scenario activation / relaunch / recent traffic to
  the selected device, and offers **Detach \<simulator\>**.
- **Scenarios:** **Open Scenarios Folder…** opens your profile's `scenarios/` directory in Finder;
  **Reload Scenarios from Disk** re-reads edited files; root scenarios appear directly and scenario
  folders appear as submenus. Active inline scenarios are shown beside the profile list.
- **Recent traffic:** shows the latest 8 requests (with an optional **Include unattributed traffic**
  toggle and **Clear recent traffic**). Bodies are never recorded.
- **Quit Lyrebird (`⌘Q`):** quits the menu-bar app without stopping a running proxy; use **Stop**
  or `lyrebird down` to restore network settings.

## Configuration

Open **Settings…** from the menu bar to set:

- **Control URL:** must be HTTP on `127.0.0.1` or `localhost` with an explicit port (default
  `http://127.0.0.1:8088`). Changing the URL stops the existing session on the old port first.
- **`lyrebird` launcher path:** leave blank to search `PATH`, `/usr/local/bin`, `/opt/homebrew/bin`,
  `~/.local/bin`, and `~/bin`.
- **Profile directory:** passed as `--profile` on every CLI call because Finder-launched apps
  inherit no shell environment. Leave blank to use the engine's default (`~/.config/lyrebird`).

The app learns the profile fingerprint and resolved profile directory from `lyrebird status --json`
and sends `X-Lyrebird-Profile` (plus `X-Lyrebird-Device` when scoped) on every API call so another
profile's proxy is clearly flagged rather than silently controlled.
