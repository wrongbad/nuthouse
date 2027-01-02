# nuthouse

Runs an agent image on a project folder, in a container that can reach models but
not the internet. Your other files, logins and projects stay out of its reach.
Needs Python 3.11+ and the `docker` command, with Colima, Docker Desktop or
Docker Engine behind it.

This is a first version. The launcher that gave each project its own VM is still
here as `nuthouse-vm`, described [below](#the-vm-launcher).

## First run on a Mac

    uv tool install --force -e .

Any Docker works, and nuthouse uses the one that your `docker` command points at. If you have
none, Colima is a free one without an app:

    brew install colima docker
    colima start --mount ~/code:w --cpu 4 --memory 8

If a build fails with `"docker-credential-desktop": executable file not found`, Docker's settings
still name a login helper from Docker Desktop. Remove the `"credsStore": "desktop"` entry from
`~/.docker/config.json`. Logins that Docker Desktop saved then need a new `docker login`, but
public images need none.

Build akern and the model proxy from an akern-python checkout.

    docker build -t akern:dev path/to/akern-python
    docker build -t akern-proxy:dev --target proxy path/to/akern-python

Then, in any project:

    cd project
    nuthouse akern:dev              # the image's own command, akern-tui
    nuthouse akern:dev bash         # or any other

The first run asks for a provider, signs you in with a link for your browser, and lists
its models. The login stays with the proxy, so other projects can use it too. Providers with
an API key need `nuthouse proxy login NAME` on your Mac, as does switching accounts.
After changing akern, build both images again. The next run uses them, and replaces a running
proxy that is older than its image. It asks first if that could interrupt another project.

`nuthouse IMAGE` is short for `nuthouse run IMAGE`, and options go before the image.

## Using Colima

Skip this if you use another Docker. Only `--vm` needs Colima.

Colima runs Docker in a Linux VM, which sees only the folders you share with it. nuthouse
starts Colima if it is stopped, and shares a project the first time you run there.
Sharing a new folder restarts the VM, so nuthouse asks first if that would stop other
containers.

With more than one Docker, nuthouse uses Colima only if `docker` points at it, or if the one it
points at isn't running. nuthouse tells you when it does that. It never replaces an address in
`DOCKER_HOST` or `DOCKER_CONTEXT`. Each Docker has its own images.

**Recommended: share the folder that holds your projects, once.** Then there are no restarts.
In this example that is `~/code`.

    colima stop
    colima start --mount ~/code:w

This keeps images and logins, but replaces the list of shared folders. It decides what the
VM can see. Each container still gets only the project you ran nuthouse in.

Don't start Colima without `--mount`. It then shares your whole home folder, writable.

## A VM for one project

    nuthouse --vm akern:dev

This gives the project its own Colima VM, for code that you distrust. An agent that broke out
of its container would reach only this project, not the others or the logins. Model requests
still go through the shared proxy, which runs in the main VM.

* The first run is slow. It creates the VM and copies the image in. Later runs start the VM,
  and copy the image again only when it has changed.
* It takes up to 4 CPUs and 4 GB of memory while it runs, besides the main VM. It stops when
  the last run ends.
* It needs its own disk space for Linux and the image. Agent settings are also separate from
  runs without `--vm`.

`colima list` shows these VMs as `nut-...`. To remove one, with its image and agent settings but
not your project, run `colima delete --profile NAME --data`.

## Your files

The agent works on the project folder itself, at `/workspace`, as your user. You see
each change as it happens, and **it can change or delete anything in that folder**,
including uncommitted work. Ignored files are shared both ways too, so you can open a demo
video it makes, and it can read your `.env`.

Git works, and commits carry your name. `.git/hooks` and `.git/config` are read-only,
because they can run commands on your Mac. So commands that save settings fail, such as
`git remote add` or `git push -u`. This guards against accidents, not a determined attack:
an agent can still edit scripts that you run later. Review its changes first.

Programs installed in the folder are for Linux. If you share a `node_modules` or `.venv`
with your Mac, one side will not work.

## Internet

Off by default.

    nuthouse net on                 # saved for this project, from the next run
    nuthouse --net akern:dev        # this run only
    nuthouse --no-net akern:dev

With internet on, an agent can send anything it can read to anyone, and may reach
devices on your local network. It never sees the proxy's logins either way.

## Opening a server in your browser

    nuthouse -p 6767 IMAGE          # then open http://127.0.0.1:6767
    nuthouse -p 8000:6767 IMAGE     # the same server, at http://127.0.0.1:8000

`-p` opens a port of the container on your Mac, with internet on or off and with `--vm`. Repeat it
for more ports. Only your Mac can connect, not your network, and the container gets no access
to anything else. The server can listen on the container's `127.0.0.1`, as most do by default.

The page comes from the container, so trust it as much as the agent. Browsers share cookies
between ports of one address, so it also gets those of other servers you use at `127.0.0.1`.

## Project dependencies

Put a Dockerfile in `.nuthouse/Dockerfile`. It is built with the project folder as
its context, and needs to know nothing about the agent.

    FROM node:22
    RUN apt-get update && apt-get install -y postgresql-client

nuthouse shows a new or changed Dockerfile and asks before building it, because an agent
can edit it and builds have internet access. Files that it copies in aren't shown.

Without one, the project gets a small Debian image with git, curl and ripgrep.

## Agent images

An agent image keeps everything it needs in `/opt/agent`, with its commands in
`/opt/agent/bin`. nuthouse copies that folder onto the project image, and keeps the
agent image's environment and default command. Either image can change alone.

Any other image runs as it is, without `.nuthouse/Dockerfile`. To combine the two,
name that image in the Dockerfile's `FROM`.

The model API is at `http://127.0.0.1:8377/v1` in every container. It speaks OpenAI's
Responses API, so Claude Code can't use it, and nor can Codex with Claude models.

## What is kept

| | |
| --- | --- |
| The project folder | Your own files, changed in place |
| `$HOME` | Kept per project: agent settings |
| Everything else | Gone when the run ends. Put packages in `.nuthouse/Dockerfile`, or use `nuthouse --root --net IMAGE` to install some for one run |
| Logins | Kept in the `nuthouse-logins` volume, which only the proxy can see |

`docker volume prune -a` and `colima delete` delete agent settings and logins.

The first Docker version worked on a private copy in a volume. nuthouse names that volume
if a project still has one. To copy it out:

    docker run --rm -v VOLUME:/old:ro akern:dev tar -C /old -cf - . > old-workspace.tar

## Limits

* Containers share one kernel, so a kernel exploit could reach other projects and
  the logins. For code you distrust, use `--vm`.
* Any process in a project can use your subscription while it runs.
* The proxy has normal internet access. `nuthouse-vm` limits it to five hosts.

# The VM launcher

`nuthouse-vm` gives each project its own VM. In this section, read `nuthouse` as
`nuthouse-vm`. Its projects and logins are separate from the ones above.

Experimental Linux project VM launcher for macOS (vfkit) and Linux
(QEMU/KVM). Python 3.11+, no runtime Python dependencies. One shared proxy VM
serves multiple project VMs. Use disposable projects until export is available.

## First run

On a Mac with Homebrew, run these commands from the launcher checkout.

    brew install vfkit
    uv tool install -e .
    nuthouse proxy login chatgpt    # or: nuthouse proxy login claude
    nuthouse akern main

On Linux, install the matching QEMU system package with access to /dev/kvm and /dev/vhost-vsock
instead of vfkit. Run `nuthouse --doctor` for platform-specific checks and
`nuthouse --plan` to inspect the launch. Neither downloads anything or boots a VM.
Add `--json` to doctor for scripts.

The first launch downloads a pinned ~284 MiB Debian 13 minbase image for your CPU from
this repository's GitHub releases. No existing guest, SSH setup or Docker
installation is needed. To download separately use `nuthouse --install-base`.
This also works outside a Git checkout. The host needs internet for this step.
The guest has no NIC.

## Upgrading from akbox

This project was previously named akern-sandbox, with an akbox command. Nothing
is migrated automatically. Without these steps, nuthouse starts with empty
project disks and no proxy login. Exit open projects and stop the proxy with the
old command before updating the checkout.

    akbox proxy stop
    uv tool uninstall akern-sandbox

Update, then move the old data and settings before the first nuthouse launch.
The second move only applies if you created personal settings.

    uv tool install -e .
    mv ~/.local/share/akbox ~/.local/share/nuthouse
    mv ~/.config/akbox ~/.config/nuthouse

If you set AKBOX_HOME, set NUTHOUSE_HOME to the same path instead of moving the
data. Existing guests reinstall the runtime under ~/.nuthouse on next launch.
Their old ~/.akbox can then be deleted.

## Shared proxy

Plain `nuthouse` opens a project shell with akern on PATH. The first project
launch or login starts the shared proxy. Exiting the project leaves the proxy
running until explicit stop or host shutdown. There is no idle timer.
Use these host commands even outside a checkout.

    nuthouse proxy start
    nuthouse proxy login chatgpt
    nuthouse proxy login claude
    nuthouse proxy status
    nuthouse proxy restart
    nuthouse proxy stop

Follow the sign-in in your own browser and keep the codes private. ChatGPT
shows a code to enter on its page. Claude's page shows a code to paste back into
the terminal. Status checks stored credentials, not live subscription validity.
ChatGPT and Claude accounts are supported here, not API keys.

Claude needs a claude/ model, such as `model = "claude/opus"` in your settings.
The default is a ChatGPT model. Requests run in Anthropic's own Claude CLI, pinned
to version 2.1.352. The first `nuthouse proxy login claude` downloads it, about
160 MB, from the npm registry and installs it in the proxy VM only. ChatGPT users
never download it. Run `nuthouse proxy restart` after
switching Claude accounts, or after signing in if a claude/ request failed first.

After updating nuthouse, restart a running proxy with `nuthouse proxy restart`.
A dead VM is recreated on the next project launch. After restart, relaunch
already open projects to reconnect. Stopping interrupts active requests.
If startup fails check ~/.local/share/nuthouse/proxy/daemon.log and, on macOS,
proxy/console.log. For a plain guest without a proxy run `nuthouse --offline bash -i`.

The runtime is a separate checksummed release with Python 3.14 and
wrongbad/akern-python at f399142a8dd5a27ec84559e827f8d29d91289521. It is
installed under the guest user's ~/.nuthouse on first use, including in existing
project VMs. The normal project environment points AKERN_BASE_URL at guest
loopback port 8377. Any process in the project can use your subscription
and send data to the model. Use offline mode for untrusted projects.

The provider starts with an empty workspace. Its 2 GiB VM and private
8 GiB sparse disk are separate from project disks. OAuth credentials persist
in plaintext inside that disk. Protect NUTHOUSE_HOME and backups accordingly.
Neither VM has a network card. The provider uses a host HTTPS CONNECT relay
limited to auth.openai.com, chatgpt.com, api.anthropic.com, claude.ai and
platform.claude.com on port 443. This does not inspect
encrypted payloads. On macOS vfkit maps selected virtio-vsock ports to private
Unix sockets. On Linux native vsock may also expose other host vsock services.
Review those services before using this on a shared Linux host.

## Image storage and trust

The launcher checks the compressed file against the SHA-256 in nuthouse.py
before unpacking three regular files into a staging directory. It installs
them together under ~/.local/share/nuthouse/base. Existing bases are reused
without checking for upgrades. A partial install requires manual inspection.
Use NUTHOUSE_HOME to select a different private data directory outside your repo.

The base disk has a 4 GiB logical size. Zero-filled chunks are stored as
holes. Keep base and project disks on the same APFS volume on macOS.
Linux uses GNU cp with reflink when supported and sparse copy otherwise.
Clones grow on first boot. Each project's disk contains both OS and workspace.

For maintainers, .github/workflows/base.yml builds native images with
guest/build.sh on disposable GitHub runners. A new build is opt-in until
a maintainer reviews its hashes and changes BASE_REV and BASE_DIGEST.
Run `python3 -m unittest -v` for host tests. The boot workflow uses QEMU
software emulation to check both guest architectures and persistence.

## First session

From a trusted Git checkout with at least one commit, try

    nuthouse --plan --memory-mib 1024 bash -i
    nuthouse --memory-mib 1024 bash -i

Check id, pwd, ls /sys/class/net and df -h /. Create a scratch file,
exit and run again to check persistence. Only loopback should exist. The
guest requests poweroff on command exit. The launcher reports hypervisor
status, which does not confirm guest command success.

## Personal workspace settings

From anywhere in a checkout, create and edit your personal settings.

    nano "$(nuthouse --init-config)"

For defaults across all projects use `nano "$(nuthouse --global --init-config)"`.
Both commands preserve existing files. Use `--config-path` instead of
`--init-config` to locate a file without creating it.

Example TOML (put command above the VM section)

    command = ["akern", "main"]
    model = "chatgpt/gpt-5.5"

    [vm]
    memory_mib = 1024

Run `nuthouse --plan` to check the effective command and resources without booting.
Then `nuthouse` starts your command. Use `nuthouse bash -i` for a one-off shell.
The command is an argument list executed as dev in the guest workspace.
For multi-step startup use a guest script. Tools and their integration must
already exist in the guest. Omnigent must be installed separately.
Do not put secrets in command arguments, which appear in plan output.

User defaults live in ~/.config/nuthouse/config.toml, and each checkout gets
~/.config/nuthouse/projects/<id>.toml using the same resolved path ID as its disk.
XDG_CONFIG_HOME overrides ~/.config. CLI options take priority over checkout
settings, then user defaults, then built-ins. VM fields merge individually.
A command replaces the entire default argument list.

Previous versions read .akbox.toml in the checkout. That file is now ignored.
Manually copy any wanted [vm] values into your personal file, especially
disk_gib for existing disks. Nothing is automatically migrated.

CLI flags override the file. For a larger VM try --cpus 8 --memory-mib 20480
--disk-gib 128 before the guest command. Review resource requests before boot.
Disk capacity is fixed on first launch. CPU and memory can change on restart.

## Data boundaries

* One persistent raw disk per resolved project path under NUTHOUSE_HOME/projects.
  A lock excludes concurrent launches. Reusing the path reuses the disk.
* Initial import uses git archive HEAD, including any committed secrets.
  No .git history, local edits, untracked files or submodule contents. The
  project root becomes /home/dev/workspace regardless of starting directory.
* No host mount, agent forwarding or NIC is configured. The terminal is still
  connected directly to guest output. Only use trusted host Git metadata,
  trusted executables and a terminal appropriate for untrusted output.
* Guest edits stay on the disk. No export, eviction or synchronization yet.
  Keep backups. Never delete a disk containing work you need. If first boot
  failed before import, stop the VM and remove only the initialized marker
  next to disk.raw to resend a snapshot. Existing workspaces skip import.

## Next milestones

1. Verify real boots on both backends and add a guest readiness/exit handshake.
2. Add reviewed source export and independent session preservation before GC.
3. Ship verified base artifacts and offline akern installation.
4. Connect disposable per-provider VMs through an inference-only channel
   with external egress enforcement and explicit version upgrades.

All GitHub Actions workflows are manual. Use the Actions tab to run a build or boot test when needed. Ordinary pushes do not trigger jobs.
