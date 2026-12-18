"""Measure integrated-terminal output performance for one installed editor."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time

from metrics import TreeSampler, utilization
from workloads import default_workloads

ROOT = Path(__file__).resolve().parent.parent
LOCK = ROOT / "config/editors.lock.json"
REAL_BASH = shutil.which("bash", path="/usr/bin:/bin") or "/usr/bin/bash"
TICKS_PER_SECOND = os.sysconf("SC_CLK_TCK")
CURSOR_WELCOME_VALUES = {
    "cursorai/donotchange/privacyMode": "true",
    "workbench.services.onFirstStartupService.isVeryFirstTime": "false",
    "cursorAuth/stripeMembershipType": "free",
    "src.vs.platform.reactivestorage.browser.reactiveStorageServiceImpl.persistentStorage.applicationUser": json.dumps(
        {"authenticationSettings": {"githubLoggedIn": False}}, separators=(",", ":")
    ),
}
LVCE_IDS = {"lvce", "lvce-memory-optimized"}
VSCODE_PROFILE_IDS = {"vscode", "cursor", "rscode"}
ELECTRON_IDS = {*LVCE_IDS, "vscode", "cursor", "theia"}
WORKSPACE_NAME = "terminal-bench-workspace"

# The benchmark shell. It is installed as `bash` first on PATH and as $SHELL,
# so it is what an editor's integrated terminal starts. It only runs the
# workloads in an interactive terminal (stdin and stdout are TTYs, no -c), after
# the harness armed it, and only once per trial; every other invocation, such
# as an editor resolving its shell environment, is passed to the real bash.
SHIM = r"""#!{real_bash}
DIR={directory}
REAL={real_bash}
tty0=0; tty1=0; armed=0
[[ -t 0 ]] && tty0=1
[[ -t 1 ]] && tty1=1
[[ -e $DIR/armed ]] && armed=1
printf '%s pid=%s ppid=%s tty0=%s tty1=%s armed=%s args=%q\n' "$EPOCHREALTIME" "$$" "$PPID" \
  "$tty0" "$tty1" "$armed" "$*" >> "$DIR/invocations.log"
for arg in "$@"; do
  if [[ $arg == -c ]]; then exec "$REAL" "$@"; fi
done
if [[ ! -t 0 || ! -t 1 || ! -e $DIR/armed ]]; then exec "$REAL" "$@"; fi
if ! mkdir "$DIR/claimed" 2>/dev/null; then exec "$REAL" "$@"; fi
size=$(stty size 2>/dev/null)
printf 'claimed %s %s %s\n' "$$" "$EPOCHREALTIME" "${{size// /x}}" >> "$DIR/events.log"
while IFS=$'\t' read -r -u 3 name command; do
  while [[ ! -e $DIR/go-$name ]]; do sleep 0.05; done
  start=$EPOCHREALTIME
  eval "$command"
  end=$EPOCHREALTIME
  printf 'workload %s %s %s\n' "$name" "$start" "$end" >> "$DIR/events.log"
done 3< "$DIR/workloads.tsv"
printf 'done %s\n' "$EPOCHREALTIME" >> "$DIR/events.log"
exec "$REAL" --norc --noprofile -i
"""


class TrialError(RuntimeError):
    pass


def load_editor(editor_id):
    editors = json.loads(LOCK.read_text())
    try:
        return next(editor for editor in editors if editor["id"] == editor_id)
    except StopIteration as error:
        raise ValueError(f"unknown editor: {editor_id}") from error


def command_for(editor, home, workspace, shim):
    if editor.get("package"):
        binary = editor["binary"]
        if not shutil.which(binary):
            raise FileNotFoundError(f"runner package not installed: {binary}")
    else:
        binary = ROOT / ".tmp/apps" / editor["id"] / editor["binary"]
        if not binary.exists():
            raise FileNotFoundError(f"install first: {binary}")
        binary = str(binary)
    editor_id = editor["id"]
    args = []
    if editor_id in ELECTRON_IDS:
        args += ["--disable-gpu", "--no-sandbox"]
    if editor_id in {*LVCE_IDS, "vscode", "cursor", "zed"}:
        args += ["--user-data-dir", str(home / "profile")]
    if editor_id == "vscode":
        args += ["--disable-extensions", "--skip-welcome", "--skip-release-notes", "--new-window",
                 "--password-store=basic"]
    if editor_id == "cursor":
        args += ["--disable-extensions", "--disable-workspace-trust", "--skip-welcome", "--skip-release-notes", "--new-window",
                 "--password-store=basic"]
    if editor_id == "rscode":
        args += ["--user-data-dir", str(home / "profile"), "--extensions-dir", str(home / "extensions"),
                 "--disable-extensions", "--skip-welcome", "--skip-release-notes", "--new-window"]
    if editor_id == "idea":
        args += ["nosplash", "dontReopenProjects"]
    if editor_id == "lapce":
        # Lapce launches a detached child unless --wait is supplied.
        args += ["--new", "--wait"]
    if editor_id == "xterm":
        return [binary, "-geometry", "160x42", "-fa", "DejaVu Sans Mono", "-fs", "11", "-e", str(shim)]
    if editor_id == "alacritty":
        return [binary, "-o", "window.dimensions.columns=160", "-o", "window.dimensions.lines=42", "-e", str(shim)]
    if editor_id == "kitty":
        return [binary, "-o", "initial_window_width=160c", "-o", "initial_window_height=42c",
                "-o", "remember_window_size=no", str(shim)]
    return [binary, *args, str(workspace)]


def terminate_process_group(process):
    if not process:
        return
    for sig, wait in ((signal.SIGTERM, 10), (signal.SIGKILL, 5)):
        try:
            os.killpg(process.pid, sig)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue
    raise RuntimeError("editor process did not stop")


def write_vscode_settings(home, shim):
    settings = home / "profile/User/settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    values = json.loads(settings.read_text()) if settings.exists() else {}
    values.update({
        "terminal.integrated.profiles.linux": {"bench": {"path": str(shim)}},
        "terminal.integrated.defaultProfile.linux": "bench",
        "workbench.startupEditor": "none",
        "security.workspace.trust.enabled": False,
        "telemetry.telemetryLevel": "off",
    })
    settings.write_text(json.dumps(values, indent=2) + "\n")


def prepare_cursor_profile(editor, home, workspace, shim, environment):
    """Initialize Cursor once, then seed its version-specific welcome state."""
    database = home / "profile/User/globalStorage/state.vscdb"
    process = None
    try:
        with (home / "cursor-bootstrap.log").open("w") as log:
            process = subprocess.Popen(command_for(editor, home, workspace, shim), cwd=home, env=environment,
                                       stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            deadline = time.monotonic() + 30
            while not database.exists() and time.monotonic() < deadline:
                if process.poll() is not None:
                    raise TrialError(f"Cursor exited while creating its profile ({process.returncode})")
                time.sleep(0.25)
            if not database.exists():
                raise TrialError("Cursor did not create its profile database")
    finally:
        terminate_process_group(process)
    with sqlite3.connect(database, timeout=10) as connection:
        connection.executemany("INSERT OR REPLACE INTO ItemTable (key, value) VALUES (?, ?)",
                               CURSOR_WELCOME_VALUES.items())


def prepare_profile(editor, home, workspace, shim, environment):
    editor_id = editor["id"]
    if editor_id == "cursor":
        prepare_cursor_profile(editor, home, workspace, shim, environment)
    if editor_id in VSCODE_PROFILE_IDS:
        write_vscode_settings(home, shim)
    if editor_id == "zed":
        settings = home / "config/zed/settings.json"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(json.dumps({
            "terminal": {"shell": {"program": str(shim)}},
            "telemetry": {"diagnostics": False, "metrics": False},
        }, indent=2) + "\n")
    if editor_id == "theia":
        for name in (".theia-ide", ".theia"):
            settings = home / name / "settings.json"
            settings.parent.mkdir(parents=True, exist_ok=True)
            settings.write_text(json.dumps({
                "security.workspace.trust.enabled": False,
                "terminal.integrated.profiles.linux": {"bench": {"path": str(shim)}},
                "terminal.integrated.defaultProfile.linux": "bench",
            }, indent=2) + "\n")
    if editor_id == "lapce":
        settings = home / "config/lapce-stable/settings.toml"
        settings.parent.mkdir(parents=True, exist_ok=True)
        settings.write_text(f'[terminal]\nshell = "{shim}"\n')
    if editor_id == "idea":
        options = home / "idea.vmoptions"
        options.write_text("\n".join([
            "-Xmx2g",
            "-Djb.consents.confirmation.enabled=false",
            "-Djb.privacy.policy.text=<!--999.999-->",
            "-Didea.trust.all.projects=true",
            "-Didea.initially.ask.config=never",
            "-Dide.show.tips.on.startup.default.value=false",
            f"-Didea.config.path={home / 'idea/config'}",
            f"-Didea.system.path={home / 'idea/system'}",
        ]) + "\n")
        environment["IDEA_VM_OPTIONS"] = str(options)


def visible_windows(pids):
    windows = []
    for pid in pids:
        result = subprocess.run(["xdotool", "search", "--onlyvisible", "--pid", str(pid)],
                                capture_output=True, text=True, check=False)
        windows += [line for line in result.stdout.split() if line]
    return windows


def wait_for_window(sampler, process, timeout):
    """Wait for a visible top-level window owned by the editor process tree."""
    from metrics import descendants, snapshot
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise TrialError(f"editor exited during startup ({process.returncode})")
        windows = visible_windows(descendants(snapshot(), process.pid))
        if windows:
            return windows
        time.sleep(0.5)
    raise TrialError("no visible window appeared for the editor process tree")


def screenshot(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["import", "-window", "root", str(path)], capture_output=True, check=False, timeout=30)


def read_events(directory):
    log = directory / "events.log"
    if not log.exists():
        return []
    return [line.split() for line in log.read_text().splitlines() if line.strip()]


def wait_for_event(directory, predicate, timeout, process, sampler):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for event in read_events(directory):
            if predicate(event):
                return event
        if process.poll() is not None:
            raise TrialError(f"editor exited ({process.returncode})")
        if sampler.error:
            raise TrialError(f"sampler failed: {sampler.error}")
        time.sleep(0.05)
    return None


def open_terminal(editor, directory, process, sampler, window_timeout, artifacts, label):
    """Wait for the shim to be claimed by the editor's terminal.

    The shim is armed before launch, so a terminal that an editor opens or
    restores at startup is claimed directly. Otherwise the editor's terminal
    key binding is pressed until the shim reports that it was started.
    """
    config = editor["terminal"]
    claimed = lambda e: e[0] == "claimed"
    readiness = {"method": config["open"]}
    if config["open"] == "launch":
        event = wait_for_event(directory, claimed, window_timeout, process, sampler)
        if not event:
            raise TrialError("the terminal never started the benchmark shell")
        readiness["attempts"] = 0
        if config.get("focusKeys"):
            # The terminal started with the application but is hidden; bring it into view.
            windows = wait_for_window(sampler, process, window_timeout)
            time.sleep(config.get("startupSettleSeconds", 5))
            screenshot(artifacts / f"{label}-window.png")
            activate(windows[-1])
            for key in config["focusKeys"]:
                subprocess.run(["xdotool", "key", "--clearmodifiers", key], capture_output=True, check=False, timeout=10)
        return event, readiness
    windows = wait_for_window(sampler, process, window_timeout)
    time.sleep(config.get("startupSettleSeconds", 12))
    windows = visible_windows(sorted(_tree(process.pid))) or windows
    activate(windows[-1])
    if config.get("armAtLaunch"):
        # This editor opens its terminal at startup; use that terminal.
        event = wait_for_event(directory, claimed, 0.5, process, sampler)
        if event:
            readiness.update({"attempts": 0, "openedAtStartup": True})
            return event, readiness
    screenshot(artifacts / f"{label}-window.png")
    for key in config.get("preKeys", []):
        subprocess.run(["xdotool", "key", "--clearmodifiers", key], capture_output=True, check=False, timeout=10)
        time.sleep(1)
    # Arm only now, so shells that an editor starts on its own at startup
    # (for example hidden agent terminals) cannot claim the benchmark.
    (directory / "armed").touch()
    for attempt in range(1, 6):
        windows = visible_windows(sorted(_tree(process.pid))) or windows
        activate(windows[-1])
        for key in config["keys"]:
            subprocess.run(["xdotool", "key", "--clearmodifiers", key], capture_output=True, check=False, timeout=10)
        event = wait_for_event(directory, claimed, 15, process, sampler)
        if event:
            readiness["attempts"] = attempt
            return event, readiness
    raise TrialError(f"pressing {config['keys']} never started a terminal with the benchmark shell")


def activate(window):
    subprocess.run(["xdotool", "windowactivate", "--sync", window], capture_output=True, check=False, timeout=10)
    subprocess.run(["xdotool", "windowsize", window, "1280", "720"], capture_output=True, check=False, timeout=10)


def _tree(pid):
    from metrics import descendants, snapshot
    return descendants(snapshot(), pid)


def wait_for_quiescence(sampler, since, threshold_percent, window, timeout):
    """Return the first time after `since` at which the editor tree stayed below
    threshold_percent of one CPU for `window` seconds, or None on timeout."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        with sampler.lock:
            samples = [s for s in sampler.cpu if s[0] >= since]
        for index, (start_at, start_ticks) in enumerate(samples):
            for end_at, end_ticks in samples[index + 1:]:
                if end_at - start_at >= window:
                    if utilization(end_ticks - start_ticks, end_at - start_at, TICKS_PER_SECOND) < threshold_percent:
                        return start_at
                    break
        if sampler.error:
            raise TrialError(f"sampler failed: {sampler.error}")
        time.sleep(0.25)
    return None


def run_workloads(workloads, directory, process, sampler, args):
    results = []
    for workload in workloads:
        baseline_pss = sampler.last_pss_kib(time.time())
        (directory / f"go-{workload.name}").touch()
        event = wait_for_event(directory, lambda e, n=workload.name: e[:2] == ["workload", n],
                               args.workload_timeout, process, sampler)
        if not event:
            raise TrialError(f"workload {workload.name} did not finish within {args.workload_timeout}s")
        start, end = float(event[2]), float(event[3])
        quiet = wait_for_quiescence(sampler, end, args.quiet_percent, args.quiet_window, args.settle_timeout)
        if quiet is None:
            raise TrialError(f"editor stayed busy for {args.settle_timeout}s after {workload.name} finished")
        settle_end = max(quiet, end)
        cpu_ticks = sampler.ticks_at(settle_end) - sampler.ticks_at(start)
        shell_seconds = end - start
        total_seconds = settle_end - start
        results.append({
            "name": workload.name,
            "description": workload.description,
            "bytes": workload.size_bytes,
            "shellSeconds": shell_seconds,
            "settleSeconds": settle_end - end,
            "endToEndSeconds": total_seconds,
            "throughputMiBps": workload.size_bytes / 1048576 / total_seconds,
            "editorCpuSeconds": cpu_ticks / TICKS_PER_SECOND,
            "editorCpuPercent": utilization(cpu_ticks, total_seconds, TICKS_PER_SECOND),
            "baselinePssBytes": baseline_pss * 1024 if baseline_pss is not None else None,
            "peakPssBytes": (sampler.peak_pss_kib(start, settle_end + 1) or 0) * 1024 or None,
        })
        time.sleep(args.between_seconds)
    return results


def trial(editor, args, repeat, artifacts):
    with tempfile.TemporaryDirectory(prefix=f"terminal-{editor['id']}-") as temporary:
        base = Path(temporary)
        home, directory, workspace = base / "home", base / "bench", base / WORKSPACE_NAME
        for name in ("config", "data", "cache", "state"):
            (home / name).mkdir(parents=True)
        (directory / "bin").mkdir(parents=True)
        workspace.mkdir()
        (workspace / "README.md").write_text("Terminal benchmark workspace.\n")
        workloads, checksums = default_workloads(directory / "fixtures", args.scale)
        (directory / "workloads.tsv").write_text(
            "".join(f"{w.name}\t{w.command}\n" for w in workloads))
        shim = directory / "bin/bash"
        shim.write_text(SHIM.format(real_bash=REAL_BASH, directory=directory))
        shim.chmod(0o755)
        environment = {
            **os.environ,
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / "config"),
            "XDG_DATA_HOME": str(home / "data"),
            "XDG_CACHE_HOME": str(home / "cache"),
            "XDG_STATE_HOME": str(home / "state"),
            "PATH": f"{directory / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "SHELL": str(shim),
            "ELECTRON_NO_ATTACH_CONSOLE": "1",
            "LIBGL_ALWAYS_SOFTWARE": "1",
            "GALLIUM_DRIVER": "llvmpipe",
            "ZED_ALLOW_EMULATED_GPU": "1",
            "ELECTRON_OZONE_PLATFORM_HINT": "x11",
        }
        log_path = home / "editor.log"
        process = sampler = None
        result = {"repeat": repeat, "fixtures": checksums}
        try:
            prepare_profile(editor, home, workspace, shim, environment)
            command = command_for(editor, home, workspace, shim)
            result["command"] = [str(part) for part in command]
            if editor["terminal"]["open"] == "launch" or editor["terminal"].get("armAtLaunch"):
                (directory / "armed").touch()
            with log_path.open("w") as log:
                process = subprocess.Popen(command, cwd=workspace, env=environment, stdout=log,
                                           stderr=subprocess.STDOUT, start_new_session=True)
            sampler = TreeSampler(process.pid)
            sampler.start()
            claimed, readiness = open_terminal(editor, directory, process, sampler, args.startup_timeout,
                                               artifacts, f"{editor['id']}-{repeat}")
            sampler.shell_pid = int(claimed[1])
            readiness["terminalSize"] = claimed[3] if len(claimed) > 3 else None
            time.sleep(args.terminal_settle_seconds)
            screenshot(artifacts / f"{editor['id']}-{repeat}-ready.png")
            result["readiness"] = readiness
            result["workloads"] = run_workloads(workloads, directory, process, sampler, args)
            screenshot(artifacts / f"{editor['id']}-{repeat}-done.png")
            result["valid"] = True
        except (FileNotFoundError, OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            screenshot(artifacts / f"{editor['id']}-{repeat}-error.png")
            result.update({"valid": False, "error": str(error),
                           "events": read_events(directory),
                           "shellInvocations": (directory / "invocations.log").read_text(errors="replace")[-4000:]
                           if (directory / "invocations.log").exists() else "",
                           "log": log_path.read_text(errors="replace")[-6000:] if log_path.exists() else ""})
        finally:
            if sampler:
                sampler.stop()
            terminate_process_group(process)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--editor", required=True)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--scale", type=float, default=1.0, help="multiply workload sizes")
    parser.add_argument("--startup-timeout", type=float, default=120)
    parser.add_argument("--terminal-settle-seconds", type=float, default=5)
    parser.add_argument("--workload-timeout", type=float, default=300)
    parser.add_argument("--settle-timeout", type=float, default=90)
    parser.add_argument("--quiet-percent", type=float, default=10,
                        help="editor CPU below this percent of one CPU counts as quiet")
    parser.add_argument("--quiet-window", type=float, default=1.0)
    parser.add_argument("--between-seconds", type=float, default=2)
    parser.add_argument("--output", type=Path, default=ROOT / "results/results.json")
    args = parser.parse_args()
    if args.repeats < 1 or args.scale <= 0:
        parser.error("repeats and scale must be positive")
    editor = load_editor(args.editor)
    artifacts = args.output.parent / "screenshots"
    trials = []
    for repeat in range(1, args.repeats + 1):
        print(f"Trial {repeat}/{args.repeats}: {args.editor}", flush=True)
        result = trial(editor, args, repeat, artifacts)
        print(json.dumps({k: v for k, v in result.items() if k not in {"log", "events"}}, indent=1)[:4000], flush=True)
        if not result["valid"]:
            print(result.get("log", "")[-3000:], flush=True)
        trials.append(result)
    payload = {
        "editor": editor,
        "protocol": {
            "scale": args.scale,
            "quietPercent": args.quiet_percent,
            "quietWindowSeconds": args.quiet_window,
            "settleTimeoutSeconds": args.settle_timeout,
            "workloadTimeoutSeconds": args.workload_timeout,
            "cpuDefinition": "100% is one fully busy logical CPU; editor process tree, benchmark shell subtree excluded",
        },
        "host": {"platform": platform.platform(), "machine": platform.machine(),
                 "python": platform.python_version(), "cpuCount": os.cpu_count()},
        "trials": trials,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = args.output.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, indent=2) + "\n")
    temporary.replace(args.output)
    if not all(trial["valid"] for trial in trials):
        raise SystemExit("one or more trials were invalid")


if __name__ == "__main__":
    main()
