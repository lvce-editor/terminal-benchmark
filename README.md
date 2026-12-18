# Terminal benchmark

Reproducible measurements of how fast desktop editors' integrated terminals
consume and render large amounts of output, and how much CPU and memory the
editor spends doing it. Standalone terminals are included as a reference floor.

Many editor terminals are built on xterm.js, so similar results are expected
for some of them. The benchmark exists to check that rather than assume it:
the pty host, flow control, renderer and the rest of the editor all differ.

This is an observation tool, not a ranking. Hosted runners are shared machines
without a GPU, so results are only comparable when the runner image, protocol
and capture date are considered together.

The latest complete run is published at
[GitHub Pages](https://lvce-editor.github.io/terminal-benchmark/), with every
trial, its readiness record and downloadable raw JSON for each terminal. An
incomplete or invalid matrix is not published.

## Workloads

Fixtures are generated from a fixed seed, so every terminal prints
byte-identical output. Their SHA-256 is stored with every trial.

| Name | Output | What it stresses |
| --- | --- | --- |
| `plain` | `cat` of 64 MiB plain text: mostly short lines, about 8% empty, about 3% very long (wrapped) lines | raw throughput and wrapping |
| `ansi` | `cat` of 32 MiB log-like text with an SGR color change (16, 256 and truecolor) on nearly every word | escape-sequence parsing and styled rendering |
| `seq` | `seq 1 4000000` (29.5 MiB, 4M very short lines) | scrolling and line handling |

## Measurement protocol

- Linux x86-64, Ubuntu 26.04, Xvfb at 1280×720 with openbox, software
  rendering (llvmpipe). One terminal per GitHub Actions runner.
- Editors are downloaded from `config/editors.lock.json` and verified against
  their SHA-256 before extraction. Entries marked `package` come from the
  runner's Ubuntu archive. Profiles, HOME and XDG directories are temporary.
- **Startup prompts.** Prompts that would cover the terminal are turned off
  in each trial's profile: workspace trust (Theia; Zed's trust prompt is
  accepted with Enter because its setting did not suppress it), the OS keyring prompt
  (`--password-store=basic` for VS Code and Cursor) and IntelliJ's consent and
  trust dialogs.
- **Which shell runs.** Each trial writes a small `bash` shim that is put first
  on `PATH`, set as `$SHELL`, and set as the default terminal profile where an
  editor has such a setting (VS Code, Cursor and RSCode profiles, Zed
  `terminal.shell`, Theia `terminal.integrated.profiles.linux`, Lapce
  `terminal.shell`). LVCE starts `bash -i` from `PATH`.
  The shim only takes over in an interactive terminal (stdin and stdout are
  TTYs and there is no `-c`), and only once per trial. Every other
  invocation, such as an editor resolving its shell environment, is passed to
  the real `/usr/bin/bash`. Every invocation is logged and kept with invalid
  trials.
- **Opening the terminal.** For editors, the harness waits for a visible window
  owned by the editor's process tree, waits for the workbench to settle and
  resizes the window to 1280×720. If the editor already opened a terminal at
  startup (Theia and Lapce do), that terminal is used. Otherwise the harness
  presses the editor's terminal key binding with `xdotool` (``ctrl+` `` for most, `alt+F12` for IntelliJ). It
  retries up to five times. The terminal counts as ready only when the shim
  reports that it was started, together with the terminal's rows and columns.
  Standalone terminals run the shim directly at 160×42 cells. The shim is armed
  just before the key is pressed (or before launch for terminals that start
  with the application), so shells that an editor starts by itself, such as
  Cursor's hidden agent terminals, cannot claim the benchmark.
- **Timing.** The harness tells the shim to start each workload. The shim
  records `$EPOCHREALTIME` before and after the command. Because the command
  writes into the terminal's pty, it can only finish once the terminal has read
  the output, so **shell time** includes the terminal's backpressure. A terminal
  may keep parsing and rendering after the shell is done, so **end-to-end time**
  runs until the editor's process tree is quiet: below 10% of one CPU for one
  second. **Settle** is the difference.
- **CPU and memory.** The editor's process tree is sampled from `/proc` every
  100 ms, excluding the shim and everything it runs (such as `cat`). Processes
  started during a measurement are counted in full. CPU is the tree's
  user+system time over the end-to-end interval; 100% is one logical CPU.
  Proportional set size (PSS) is summed across the tree every 500 ms, and the
  peak during the workload is reported.
- Screenshots of the screen when the terminal is ready, after the workloads,
  and on any error are kept in each artifact.
- A terminal that cannot be opened, a workload that does not finish within
  300 s, or an editor that stays busy for 90 s after a workload marks the trial
  **invalid**. It is never reported as zero or as a fast result.

## Not included

- **Geany (VTE terminal plugin).** The terminal starts with Geany, but its tab
  is hidden in the message window. Showing it with F4 made Geany exit cleanly
  (code 0) in every trial, so it could not be measured honestly.
- **Eclipse IDE.** Its TM Terminal opens through a launcher dialog instead of a
  single key binding.
- **Atom.** It has no built-in terminal.

## Caveats

- No GPU: Zed, Alacritty, kitty and the WebGL renderer in xterm.js-based
  editors run on software OpenGL/WebGL or fall back to a slower renderer.
  Absolute numbers on a real desktop will differ, and so may the order.
- The visible terminal size (rows×columns, shown in the report) differs between
  editors because panel layouts differ. Rendering cost scales with the visible
  area.
- Scrollback settings are left at each terminal's default.
- The quiet threshold is a heuristic. An editor with high idle CPU would
  settle later; the idle CPU benchmark measures that separately.

## Run locally

```sh
sudo apt-get install -y python3 xvfb xauth xdotool openbox imagemagick \
  xterm alacritty kitty fonts-dejavu-core
python3 scripts/install.py --editors lvce
bash scripts/run.sh --editor lvce --repeats 1
python3 -m unittest discover -s tests
```

`--scale 0.25` shrinks every workload for quick checks. See
`python3 scripts/benchmark.py --help` for thresholds and timeouts.

## CI

Pull requests run one trial per terminal. Pushes to `main`, the weekly schedule
and manual runs use three fresh trials (a new editor process and profile each)
and publish the report when every terminal produced valid trials.
