"""lyrebird — supervisor and macOS integration for the Lyrebird mock proxy.

    lyrebird init [PATH]                  create a profile from the bundled examples
    lyrebird up [--use <scenario>] [--no-relaunch] [--simulator <udid-or-name>]
                                          start proxy, trust CA, install PAC, select, relaunch
    lyrebird down                         stop proxy and restore the previous proxy settings
    lyrebird use <scenario>               switch active scenario
    lyrebird apply <file-or-dash>         apply an ephemeral scenario to one simulator without touching the profile
    lyrebird recent [--json]              what came through, and which overrides answered
    lyrebird validate [scenario]          check saved scenario files offline; non-zero if any is
                                          not loadable whole
    lyrebird explain-match <method> <path>  which rule would be selected, and why the rest were not
                                          (--scenario NAME reads a file instead of the proxy)
    lyrebird assert-answered <id> [--run R]  exit non-zero unless that rule answered in that run
    lyrebird prove <id>... -- <action>...  reset those rules, run the action, assert each answered in its run
    lyrebird scenario reload [--use N]    re-read the scenario files after writing or editing them
    lyrebird scenario show                every scenario as the proxy would load it, as JSON, offline
    lyrebird reset [id] [--json]          start a fresh run: rewind sequences, clear answer counts
    lyrebird sequence wait <id> --step N  block until a sequence serves a given step
    lyrebird status [--json]              show intercept state (honest about PAC on/off)
    lyrebird relaunch [BUNDLEID]          relaunch the app on the simulator this run is bound to

Routing uses a *host-scoped PAC* so only the hosts in your profile go through the proxy; everything
else stays DIRECT. Whatever PAC you had before is recorded in this user's one session journal and
put back on `down`. Nothing puts it back automatically: a proxy that dies leaves the Mac pointing
at a dead port until you run `lyrebird down`. There is one such session per user — `lyrebird down`
finds it from any profile, port or directory, and is the only recovery command there is.
"""

from __future__ import annotations

import click

import config
import evidence
import offline
import scenario
import simulator as sim
import supervisor

# MARK: - CLI


@click.group()
@click.option("--profile", type=click.Path(), default=None, help="Profile directory (overrides $LYREBIRD_PROFILE).")
@click.option(
    "--simulator",
    default=None,
    metavar="UDID-OR-NAME",
    help="Target simulator UDID or name (overrides $LYREBIRD_SIMULATOR).",
)
def cli(profile: str | None, simulator: str | None) -> None:
    if profile:
        # Paths only; `_require_profile` reads the contents. Not exported into os.environ: the two
        # child processes get it from `_child_env`, and a process-wide side effect from an
        # argument parser is what made an in-process test leak its profile into the next one.
        config.configure(profile)
    if simulator is not None:
        stripped = simulator.strip()
        if not stripped:
            raise click.UsageError("--simulator needs a device UDID or name.")
        config.SIMULATOR = stripped
        config.SIMULATOR_FROM_FLAG = True
    else:
        config.SIMULATOR_FROM_FLAG = False


# Every command and group lives in the module named for its concern; this is the only place that
# knows the whole set. `cli.py` stays the entry point `bin/lyrebird` runs by path, so what it
# registers is what `lyrebird --help` lists.
cli.add_command(supervisor.init)
cli.add_command(supervisor.up)
cli.add_command(supervisor.down)
cli.add_command(supervisor.status)
cli.add_command(scenario.use)
cli.add_command(scenario.apply)
cli.add_command(scenario.recent)
cli.add_command(scenario.scenario_group)
# Under `scenario` with `reload`, because both are about the files; in `offline` because, unlike
# `reload`, it never touches the proxy.
scenario.scenario_group.add_command(offline.scenario_show)
cli.add_command(evidence.sequence)
cli.add_command(evidence.reset)
cli.add_command(evidence.assert_answered)
cli.add_command(evidence.prove)
cli.add_command(offline.validate)
cli.add_command(offline.explain_match)
cli.add_command(sim.relaunch_cmd)


if __name__ == "__main__":
    cli()
