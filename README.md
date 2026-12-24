<img src="assets/mark.svg" width="54" height="54" alt="">

# Conductor

**Give your next build to a computer that has room for it.**

I had two machines ready for Linux work and a Mac package sitting in the queue. The Mac was 2.8 GiB short of space. One line in the queue explained why all that spare CPU wasn't helping.

[Website](https://conductor.remnantsecurity.com) · [Downloads](https://github.com/itrimble/conductor-fleet/releases) · [MIT license](LICENSE)

![Conductor with a Mac package waiting for disk space and two Linux computers ready for work.](assets/fleet.png)

*My live fleet in presentation mode on December 20, 2026 at 12:02 a.m. Central. The computer names are masked. I took this while Conductor was trying to package itself.*

## What runs where

Conductor is a desktop app, a command-line tool and an editor connection in the same executable. Open it in a project to see the machines, the current queue and anything blocking that project. A moving signal means there's activity. You can turn motion off or use the list.

The scheduler checks tools, memory, storage, current jobs, locks and file conflicts. It ranks eligible machines using their headroom and comparable completed jobs. A busy fleet leaves work queued. A worker that disappears after launch leaves a receipt to reconcile. A second run could overwrite the first one's output.

You can also connect an existing Build Fleet broker. In that mode the broker owns admission, reservations and execution. The map shows the broker's decisions. The standalone queue works without it.

## Try it on one computer

Start with a Git project you trust. The standalone worker copies tracked files, including edits, into an isolated working directory. Use `--include` for a specific additional file. Review inputs before using another computer. A working directory is not a security sandbox. Build scripts run with your user account's privileges.

On macOS drag the app into Applications and open it. The command is inside the bundle at `/Applications/Conductor.app/Contents/MacOS/Conductor`. On Linux make the downloaded file executable and put it on your path as `conductor`. On Windows use `Conductor-windows-x86_64.exe`. Linux and Windows open the local interface in a browser window.

For a source checkout with Python 3.11 or later, run these commands from this repository.

```sh
python3 -m pip install .
conductor self-test
conductor setup --name laptop --root "$HOME/projects" --apply
conductor open --project .
```

Substitute the directory that holds your projects. The app looks one level down, including a folder that is a link to one project, and notices new folders on the next inventory. Matching names across computers are a browsing aid. Each submitted job gets a fresh snapshot.

In another terminal, try these commands in the Conductor checkout.

```sh
conductor plan "Run the tests and build a package"
conductor run --step Tests --memory 1 --disk 1 --requires python3 -- python3 -B -m unittest discover -s tests
conductor run --save-as "Check Conductor" --memory 1 --disk 1 --requires python3 -- python3 -B -m unittest discover -s tests
```

The third command saves the task on this computer. Open **Plan work**, select the project, review the task and queue it. Keep passwords and credentials out of command arguments. Use `--output` for each file you want back, `--after` for a prior task and `--exclusive` to serialize access to a checkout. Memory and disk arguments use GiB.

## Add a worker

Use machines and SSH accounts you trust. Check the SSH alias, the host key and noninteractive sign-in first. Install Conductor on each computer. The worker must find `conductor` on its noninteractive SSH path. Choose one computer to own the queue.

```sh
# On the worker
conductor setup --name builder --accept-jobs --apply

# On the computer where you edit
conductor setup --peer builder --apply
conductor network
conductor status
```

Use the same SSH alias as the worker's name. Conductor uses your SSH configuration, including LAN or Tailscale routes, over standard input and output. The app interface listens only on the local loopback address. A worker needs no new listening port. Leave the desktop open or use `conductor drain` to service a saved queue.

## Connect an editor

In Settings, open **Connect editors**. Choose Codex, Claude Code, Cursor, OpenCode or VS Code and reopen that editor. A configured entry means the settings are saved. The app shows **Connected** when the editor reports an enrolled project. **Observed** means the fleet saw activity without a direct connection.

![The Connect editors dialog showing a live Codex connection and VS Code waiting for a connection.](assets/editors.png)

*Conductor on December 20, 2026 at 2:17 a.m. Central. I connected a temporary Codex profile to the local server and saved a VS Code entry. The two rows show the difference between an active connection and a saved setting.*

You can also list the local settings and preview a change in the terminal.

```sh
conductor editors
conductor connect-editor codex
conductor connect-editor codex --apply
conductor connect-editor codex --remove --apply
```

The installer changes only its own entry in an existing local configuration. It leaves links, duplicate keys, commented JSON, another installation's entry and unsupported layouts alone. It doesn't start or stop editors. Use the packaged app, the Python archive, or an installed virtual environment. Keep the executable in its permanent location so the entry survives upgrades.

For manual setup use a local stdio MCP server with `conductor` as the program. A client that starts servers inside your project can use this entry.

```json
{
  "mcpServers": {
    "conductor": {
      "command": "conductor",
      "args": ["mcp", "--editor", "codex", "--project", "."]
    }
  }
}
```

Change the editor name as needed. Leave out `--project` to use the launch folder and listen for local workspace roots in clients that support them. An explicit path takes precedence. Conductor checks up to 16 roots against the enrolled project directories. A connection expires after 90 seconds without a heartbeat.

Ask the editor to call `fleet_workspace` to see who else has your project open, which work is waiting, any sync issues and the local disk shortfall. The connection shares project names and editor activity with the fleet. It doesn't send prompts, command lines or source files. The other tools read fleet status, list projects, preview placement and explain a receipt. To start a build, run `conductor run` in an editor task or terminal. All MCP tools are read-only.

### When several editors use the same broker

In an existing Build Fleet installation on macOS or Linux, a busy SSH server can reject inventory checks even though a build fits. If the broker already uses a private OpenSSH control directory at `~/.ssh/cond-broker` (mode 0700), `conductor setup --broker-peer builder --apply` lets inventory reuse that connection. Substitute the broker alias from your configured `inventoryPeers`. The app checks the directory owner, disallows links and keeps agent forwarding off. Other workers retain their own connections.

## Keep the laptop usable

- **Working drive.** Use `conductor setup --scratch /path/to/mounted-drive --apply` to give builds their own space. Conductor checks the system drive separately.
- **File server.** Mount your share and use `conductor setup --archive /path/to/mounted-share --apply`. Try `conductor archive path/to/result.zip` and `conductor restore DIGEST path/to/new-file.zip`. The app reads back the stored object before accepting it.
- **Storage care.** Automatic cleanup starts off. See the forecast with `conductor prepare`. Enable individual actions under **Manage storage in the Storage view**. Only eligible completed copies can be retired. Archived outputs have a minimum age of seven days. On macOS, `manage-folder` lets you nominate a specific idle build folder for relocation. Its original path becomes a link and needs the drive attached. Use `conductor moves` and `restore-folder` or `restore-job` for recovery.
- **What a move can recover.** Run `conductor estimate path/to/build` for a read-only estimate. On macOS, Conductor asks the file system how many bytes belong to each file alone. On other file systems the estimate may include shared blocks. Automatic care skips hard links, zero-gain copies and folders of at least 64 MiB that would release less than a tenth of their size. It checks the free space again before removing an archived result. Other writes and snapshots can change the final number.
- **Sync.** The Network view shows Mutagen's status and unresolved conflicts. Preview `conductor sync PROJECT PEER DESTINATION` before using `--apply`. Connect one project at a time. Conductor doesn't choose a winning edit for you.

## Local AI and optional cloud work

The placement model learns from your receipts. It also reads the file names at the top of each project, so an assignment asks for the tools and machine type those names imply. An optional loopback planner can propose the steps and name one machine. It needs compatible health, model inventory and chat endpoints. Hard checks still decide which machines are eligible. The model chooses among those machines, and a failed check stays failed. For each machine, it sees spare memory and disk, processor load, running jobs and past run times. When only one machine is eligible, the model isn't asked. If it cannot answer, the fixed rules choose instead. Name the machine that runs it in `plannerHost`, and any others to try in `plannerStandby`. Choose a machine that keeps the model loaded, so that placing a build never takes memory from one. The planner receives the brief, the project type, and those tools only when advice is on. A plan can never submit an arbitrary command.

With the existing broker, `conductor run` sets the memory request from past runs of the same command: twice the recent peak, and at least 2 GiB. A first run uses `--memory`, or 4 GiB, or 8 GiB for a large compile or a video render. Only a finished run whose compilers were measured can lower a request. `--memory-exact` keeps your number.

`--min-macos 26` fails a Mac build whose outputs need a newer macOS than 26, before you package it. Name the app or a zip of it as an `--output`. Conductor sends that build to a Mac whose macOS is old enough, and waits for one if it is busy. A Mac on a newer macOS is used only if one of the recent jobs shows it made the same app correctly, or if every Mac that is old enough is off, on hold or lacks a needed tool. The finished app is still checked.

If the chosen machine gets busy before a waiting job starts, the job goes to the next suitable machine, in the order the model gave. This needs a broker with `run --in-order`, restarted after its update. With an older one, the job stays with the first choice.

`conductor check 19 --requires python3 -- python3 -B -m unittest discover -s tests` tests pull request 19 on one of your own computers. It downloads the exact commit into a new folder, so edits in your checkout are never tested. Only branches in your own repository are accepted. A fork is refused, because testing it would run someone else's code. Add `--report` to show the result on the pull request as `Mac test (own computer)`. Without it nothing is sent to GitHub. A job that is still going when `--wait` runs out stays pending, so run the check again. This result doesn't replace a check your repository requires.

Without a command, `conductor check 19` says why each GitHub check has its result: passed, failed, skipped, waiting, refused over billing or a spending limit, or never given a computer. A reason it doesn't recognise counts as a failure. `conductor check 19 --blocked` then runs the checks GitHub never ran. It only uses commands you approved under `ownChecks` in Conductor's settings, listed by repository and check name, and never takes one from the pull request:

```json
"ownChecks": {"you/tool": {"Linux tests": {"os": "linux", "memory": 4, "disk": 5, "argv": ["make", "test"]}}}
```

Leave out `host` so the model picks the machine. When a check fails on your computer, the model also reads the end of the log, points to the line that explains it and names the kind of problem. If that is a bad download, Conductor runs the check once more and reports two attempts. The model can't change a result: only a job's own receipt can pass. If the model is busy, you get the result without an explanation.

A check that really failed stays failed, and one without an approved command is listed as still open.

The optional Python `decisions` extra supports a separate CPU experiment with [Vela 3.1 Pico](https://huggingface.co/vllm-sr/vela3.1-pico-150m). Run `conductor install-model` from a source installation with that extra, then use `plan --score`. Weights are downloaded separately and checked against the pinned revision. They aren't distributed in the app.

Coding account discovery and cloud dispatch both start off. Account discovery asks supported installed clients for status, plan and limits. It doesn't grant permission to spend anything. For cloud work you must also approve a provider, a clean public checkout, a commit, a task digest and a daily limit. A matching GitHub Actions workflow or Codex cloud environment can then be considered with `--overflow PROFILE`. Providers may charge you. Start with `--preview`.

## Check, upgrade or roll back

```sh
conductor upgrade
conductor upgrade --apply
conductor upgrade --rollback --apply
```

Packaged releases check a signed manifest and the exact download. Updates wait for an idle native queue, save settings and database backups, and run a self-test. Restart after installation. The standalone Python archive needs the `updates` extra for signature verification. For a source install, update through the same Python environment.

To run the tests and build a package on its target operating system, use `python -m unittest discover -s tests` and `python tools/freeze.py`. The packaging script creates an isolated environment, tests the source and checks the resulting executable.

Please report problems with the version, platform, action and outcome. Scrub local paths, network details, access tokens and project names from logs and screenshots.
