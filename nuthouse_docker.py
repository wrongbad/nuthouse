"""Run an agent image on a project, in a container that reaches models but not the internet."""
import argparse
import contextlib
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

from nuthouse import project

HERE = Path(__file__).resolve().parent
PORT = "127.0.0.1:8377"            # where an agent finds the model API, and where the proxy serves it
SOCKET = "/run/nuthouse/model.sock"  # the same API, on a volume that containers share
SOCKETS = "nuthouse-sockets"
LOGINS = "nuthouse-logins"
PROXY = "nuthouse-proxy"
NETWORK = "nuthouse-internet"
HOME = "/home/nuthouse"

# The agent brings all it needs in /opt/agent, so the project image needs to know nothing of it.
JOIN = """\
ARG BRIDGE
ARG AGENT
ARG BASE
FROM ${BRIDGE} AS bridge
FROM ${AGENT} AS agent
FROM ${BASE}
COPY --from=bridge /bridge /opt/nuthouse/bridge
"""
JOIN_AGENT = """\
COPY --from=agent /opt/agent /opt/agent
ENV PATH=/opt/agent/bin:$PATH
"""


class Problem(Exception):
    """Something the user can act on."""


def advice(error):
    """Name the fix for a failure whose message does not."""
    # Docker Desktop names its own login helper in docker's settings, and that stays there when
    # the app is removed. Every download then fails, of public images too.
    helper = re.search(r'docker-credential-([\w.-]+)"?: executable file not found', error)
    if not helper:
        return ""
    config = Path(os.getenv("DOCKER_CONFIG") or Path.home() / ".docker") / "config.json"
    return (f"\n\nDocker's settings name a login helper that isn't installed. In {config},\n"
            f"remove the \"credsStore\" or \"credHelpers\" entry for \"{helper[1]}\", then try again. "
            "Public images need no login")


def docker(*args, text=True, **options):
    """Run docker and return its output. Its own error message is the reason for a failure."""
    done = subprocess.run(["docker", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=text, **options)
    if done.returncode:
        error = done.stderr if text else done.stderr.decode(errors="replace")
        raise Problem(error.strip() or f"docker {args[0]} failed")
    return done.stdout.strip()


def inspect(kind, name):
    """Describe a docker object, or return None if there is no such object."""
    done = subprocess.run(["docker", kind, "inspect", name], capture_output=True, text=True)
    if done.returncode == 0:
        return json.loads(done.stdout)[0]
    if "no such" in done.stderr.lower() or "not found" in done.stderr.lower():
        return None
    raise Problem(done.stderr.strip())


def reachable():
    """Return None if Docker answers, or the reason why it does not."""
    try:
        docker("version", "--format", "{{.Server.Version}}")
    except FileNotFoundError:
        raise Problem("the docker command is missing. Install any Docker, such as Docker Desktop, "
                      "Docker Engine or Colima") from None
    except Problem as error:
        return str(error)


def docker_address():
    return os.getenv("DOCKER_HOST") or docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")


def confirm(question, default=False):
    """Ask on the terminal. Without one, the answer is no."""
    if not sys.stdin.isatty():
        return False
    print(f"{question} [{'Y/n' if default else 'y/N'}] ", end="", file=sys.stderr, flush=True)
    answer = sys.stdin.readline()
    return default if answer == "\n" else answer.strip().lower() in ("y", "yes")


def build(tag, *args, **options):
    """Build an image quietly, and show the whole log if that fails."""
    # Attestations would give an unchanged image a new ID each time.
    env = {**os.environ, "BUILDX_NO_DEFAULT_ATTESTATIONS": "1"}
    done = subprocess.run(["docker", "build", "-t", tag, *args], stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, env=env, **options)
    if done.returncode:
        raise Problem(f"{done.stdout.strip()}\ncould not build {tag}")
    return tag


def image(name):
    """Describe an image, and pull it first if it is not here."""
    found = inspect("image", name)
    if not found:
        say(f"Pulling {name}...")
        try:
            docker("pull", "-q", name)
        except Problem as error:
            raise Problem(f"{error}\ncould not get the image {name}. If it is your own, build or tag it "
                          "first, or check the name") from None
        found = inspect("image", name)
    return found


def say(text):
    print(text, file=sys.stderr, flush=True)


def bridge_image():
    source = HERE / "bridge"
    digest = hashlib.sha256(b"".join(f.read_bytes() for f in sorted(source.iterdir()))).hexdigest()
    tag = f"nuthouse-bridge:{digest[:12]}"
    if not inspect("image", tag):
        say("Building nuthouse's socket helper (first use)...")
        build(tag, str(source))
    return tag


def standalone(name):
    """Whether an image keeps its agent in /opt/agent, for use with any project image."""
    container = docker("create", name, "true")
    try:
        done = subprocess.run(["docker", "cp", f"{container}:/opt/agent/bin", "-"],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return done.returncode == 0
    finally:
        docker("rm", container)


def join(tag, base, agent=None):
    """Add the bridge, and an agent if there is one, to a base image. Docker caches the result."""
    return build(tag, "--build-arg", f"BRIDGE={bridge_image()}", "--build-arg", f"BASE={base}",
                 "--build-arg", f"AGENT={agent or 'scratch'}", "-",
                 input=JOIN + (JOIN_AGENT if agent else ""))


# Any Docker will do. This section is for Colima only: a Linux VM that runs Docker on a Mac, and
# sees only the folders that are shared with it. A Docker that answers is used as it is, and an
# address in DOCKER_HOST or DOCKER_CONTEXT is never replaced.

def above_home(path):
    """Whether a folder is the home folder or contains it, and so is too much to share."""
    return path in (Path.home().resolve(), *Path.home().resolve().parents)


class Colima:
    def __init__(self, folder, profile):
        self.folder, self.profile = folder, profile
        self.address = f"unix://{folder / profile / 'docker.sock'}"
        name = "colima" if profile == "default" else f"colima-{profile}"
        self.ssh = ["ssh", "-F", str(folder / "_lima" / name / "ssh.config"), f"lima-{name}"]
        env = {"LIMA_HOME": str(folder / "_lima"), **os.environ}
        # Colima's own commands don't list the shared folders, but Lima's do.
        found = subprocess.run(["limactl", "list", "--json", name], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True, env=env)
        self.exists = found.returncode == 0 and bool(found.stdout.strip())
        vm = json.loads(found.stdout.splitlines()[0]) if self.exists else {}
        self.running = vm.get("status") == "Running"
        self.shared = vm.get("config", {}).get("mounts") or []

    @classmethod
    def find(cls, running):
        """Return the Colima that docker talks to, or would if it were started."""
        if not (folder := cls.home()):
            return None
        address = docker_address()
        socket = Path(address.removeprefix("unix://"))
        if socket.parent.parent.resolve() == folder.resolve():
            return cls(folder, socket.parent.name)
        # Docker may still point at an app that isn't running, such as Docker Desktop. A stopped
        # Colima also leaves it pointing elsewhere. Only an address set for this shell is final.
        chosen = os.getenv("DOCKER_HOST") or os.getenv("DOCKER_CONTEXT")
        if not running and not chosen and address.startswith("unix://"):
            return cls(folder, "default")
        return None

    @staticmethod
    def home():
        """Return the folder where Colima keeps its VMs, or None without Colima."""
        if not shutil.which("colima") or not shutil.which("limactl"):
            return None
        explicit = Path(os.getenv("COLIMA_HOME") or "/nonexistent")
        folder = explicit if explicit.exists() else Path.home() / ".colima"
        if not folder.exists() and (xdg := os.getenv("XDG_CONFIG_HOME")):
            folder = Path(xdg) / "colima"
        return folder

    def sees(self, root):
        return any(m.get("writable") and root.is_relative_to(Path(m["location"]).resolve())
                   for m in self.shared)

    def start(self, add=None, *extra):
        """Start the VM, with its folders and perhaps one more. Anything else it has is kept."""
        folders = list(self.shared)
        if add:
            folders = [m for m in folders if not Path(m["location"]).resolve().is_relative_to(add)]
            for m in folders:
                if add.is_relative_to(Path(m["location"]).resolve()):
                    raise Problem(f"Colima shares {m['location']} read-only, and {add} is in it. "
                                  "Change that with: colima start --edit")
            folders.append(dict(location=str(add), writable=True))
        options = []
        for m in folders:
            place = m["location"]
            if m.get("mountPoint") not in (None, place):
                place += ":" + m["mountPoint"]
            options += ["--mount", csv_line(place + (":w" if m.get("writable") else ""))]
        # With no folders named, Colima would share the whole home folder.
        options = options or ["--mount", "none"]
        if not self.exists:
            options += ["--cpu", str(min(4, os.cpu_count() or 2)), "--memory", "4"]
        say("Starting Colima...")
        self.command("start", *options, *extra)

    def command(self, verb, *options):
        if subprocess.call(["colima", verb, "--profile", self.profile, *options], stdout=sys.stderr):
            raise Problem(f"colima {verb} failed")


def prepare_docker(root=None):
    """Make sure that Docker answers, and that it can see a project folder."""
    problem = reachable()
    colima = Colima.find(running=not problem)
    if not colima:
        if problem:
            raise Problem(f"{problem}\nIs Docker running?")
        return
    if problem and docker_address() != colima.address:
        say("Docker isn't running, so nuthouse is using Colima instead.\n"
            "Images built with another Docker have to be built again there")
    os.environ["DOCKER_HOST"] = colima.address
    if problem and colima.running:
        problem = reachable()
    share = None if not root or colima.sees(root) else root
    if not problem:
        if not share:
            return
        say(f"Colima has to restart to share {root}. To avoid this, share the folder that holds your\n"
            "projects once. The README shows how")
        running = docker("ps", "--format", "{{.Names}}\t{{.Image}}").splitlines()
        others = [line.replace("\t", "  ") for line in running if line.split("\t")[0] != PROXY]
        if others:
            say("That stops these containers:\n  " + "\n  ".join(others))
            if not confirm("Restart Colima now?"):
                raise Problem("not restarted. Finish those first, or run nuthouse in a terminal and say yes")
        colima.command("stop")
    colima.start(share)
    if problem := reachable():
        raise Problem(f"Colima started, but Docker does not answer: {problem}")


class ProjectVM:
    """A Colima VM for one project, which shares no kernel or Docker with anything else."""

    def __init__(self, here):
        if not (folder := Colima.home()):
            raise Problem("--vm needs Colima. On a Mac: brew install colima")
        self.here, self.colima = here, Colima(folder, f"nut-{here.key[:8]}")

    @contextlib.contextmanager
    def use(self, joined):
        """Send docker commands to this VM, with the image loaded and a way to the model proxy."""
        main = dict(os.environ)
        colima = self.colima
        if not colima.running or not colima.sees(self.here.root):
            colima.start(None if colima.sees(self.here.root) else self.here.root, "--activate=false")
        digest = inspect("image", joined)["Id"].split(":")[-1][:12]
        os.environ["DOCKER_HOST"] = colima.address
        try:
            self.load(joined, f"{joined}:{digest}", main)
            with tempfile.TemporaryDirectory(prefix="nut-", dir="/tmp") as folder:
                server = socket.socket(socket.AF_UNIX)
                server.bind(f"{folder}/model.sock")
                relay(server, PROXY, PORT, main)
                inside = f"/tmp/{Path(folder).name}.sock"
                tunnel = subprocess.Popen(
                    [*colima.ssh[:-1], "-N", "-o", "ControlMaster=no", "-o", "ControlPath=none",
                     "-o", "ExitOnForwardFailure=yes", "-R", f"{inside}:{folder}/model.sock",
                     colima.ssh[-1]], stdin=subprocess.DEVNULL, start_new_session=True)
                try:
                    self.wait(tunnel, inside)
                    yield ["--mount", csv_line("type=bind", f"source={inside}", f"target={SOCKET}")]
                finally:
                    tunnel.terminate()
                    tunnel.wait()
                    subprocess.run([*colima.ssh, "rm", "-f", inside], stdin=subprocess.DEVNULL)
        finally:
            idle = not docker("ps", "-q")
            os.environ.clear()
            os.environ.update(main)
            if idle:
                say("Stopping this project's VM...")
                colima.command("stop")

    def wait(self, tunnel, path):
        deadline = time.monotonic() + 20
        while tunnel.poll() is None and time.monotonic() < deadline:
            if subprocess.run([*self.colima.ssh, "test", "-S", path],
                              stdin=subprocess.DEVNULL).returncode == 0:
                return
            time.sleep(0.2)
        raise Problem("could not connect this project's VM to the model proxy")

    def load(self, joined, tag, main):
        """Copy the image in, unless it is there, and drop the one it replaces."""
        if inspect("image", tag):
            return
        say("Copying the image into this project's VM...")
        old = docker("image", "ls", joined, "--format", "{{.Repository}}:{{.Tag}}").split()
        save = subprocess.Popen(["docker", "save", joined], stdout=subprocess.PIPE, env=main)
        docker("load", stdin=save.stdout)
        save.stdout.close()
        if save.wait():
            raise Problem(f"could not save {joined}")
        docker("tag", joined, tag)
        for name in old:
            if name not in (tag, f"{joined}:latest"):
                docker("image", "rm", name)


def relay(server, container, address, env):
    """Connect a socket here to an address in a container, by running a pipe into it for each call."""
    server.listen(32)

    def serve():
        while True:
            client, _ = server.accept()
            with client:
                subprocess.Popen(["docker", "exec", "-i", container, "/opt/nuthouse/bridge", "-", address],
                                 stdin=client, stdout=client, stderr=subprocess.DEVNULL, env=env,
                                 start_new_session=True)

    threading.Thread(target=serve, daemon=True).start()


def ports(text):
    """Read [HOST:]PORT, as two numbers."""
    here, _, inside = text.rpartition(":")
    pair = int(here or inside), int(inside)
    if not all(0 < port < 65536 for port in pair):
        raise ValueError
    return pair


def listen(port):
    """Take a port on this computer, out of reach of the network."""
    try:
        return socket.create_server(("127.0.0.1", port))
    except OSError as error:
        raise Problem(f"can't use port {port} here: {os.strerror(error.errno)}. "
                      "To use another: -p OTHER:PORT") from None


# The proxy: the one container with the logins. It serves its API as a socket on a volume.

def proxy_state(name):
    """Return "current", "outdated" or None if it isn't running. Rebuilding its image outdates it."""
    found = inspect("container", PROXY)
    if not found or not found["State"]["Running"]:
        return None
    labels = found["Config"].get("Labels") or {}
    built = inspect("image", name)
    # Without the image there is nothing newer to replace it with.
    same = not built or labels.get("nuthouse.image") == built["Id"]
    return "current" if same and labels.get("nuthouse.bridge") == bridge_image() else "outdated"


def ensure_proxy(name):
    """Start the proxy, or replace an outdated one. Returns whether it was already there."""
    state = proxy_state(name)
    if state == "outdated":
        others = docker("ps", "--filter", "label=nuthouse.project", "--format",
                        '{{.Label "nuthouse.project"}}').splitlines()
        if (inspect("container", PROXY) or {}).get("ExecIDs"):
            others.append("a project with its own VM, or a sign-in")
        say("The running model proxy is older than its image")
        if others:
            say("Replacing it interrupts model requests in progress from:\n  " + "\n  ".join(others))
            if not confirm("Replace it now?", default=True):
                say("Keeping the older one. To replace it later: nuthouse proxy restart")
                return True
    if state != "current":
        start_proxy(name)
    return state == "current"


def start_proxy(name):
    if not inspect("image", name):
        raise Problem(f"there is no proxy image {name}. Build it from an akern-python checkout:\n"
                      f"  docker build -t {name} --target proxy path/to/akern-python")
    say("Starting the model proxy...")
    joined = join("nuthouse-run-proxy", name)
    built = inspect("image", name)
    config = built["Config"]
    user = config.get("User") or "root"
    # A new volume belongs to root. The proxy's user has to create a socket there.
    docker("run", "--rm", "--network", "none", "--user", "0", "--entrypoint", "chown",
           "-v", f"{SOCKETS}:/run/nuthouse", joined, user, "/run/nuthouse")
    if inspect("container", PROXY):
        docker("rm", "-f", PROXY)
    docker("run", "-d", "--init", "--name", PROXY, "--label", f"nuthouse.bridge={bridge_image()}",
           "--label", f"nuthouse.image={built['Id']}", "--restart", "unless-stopped",
           "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
           "-v", f"{SOCKETS}:/run/nuthouse", "-v", f"{LOGINS}:{config.get('WorkingDir') or '/root'}",
           "--entrypoint", "/opt/nuthouse/bridge", joined, SOCKET, PORT,
           *(config.get("Entrypoint") or []), *(config.get("Cmd") or []))


def manage_proxy(args):
    prepare_docker()
    if args.action == "restart":
        start_proxy(args.image)
    elif args.action == "start":
        if ensure_proxy(args.image):
            say("The model proxy is already running")
    elif args.action == "stop":
        if inspect("container", PROXY):
            docker("rm", "-f", PROXY)
        say("The model proxy is stopped. Logins are kept")
    else:
        if args.action == "status":
            state = proxy_state(args.image)
            if not state:
                say("The model proxy is stopped")
                return 1
            if state == "outdated":
                say("The running model proxy is older than its image. To replace it: nuthouse proxy restart")
        else:
            ensure_proxy(args.image)
        command = ["akern-proxy", args.action, *([args.account] if args.account else [])]
        return subprocess.call(["docker", "exec", "-i", *terminal(), PROXY, *command])
    return 0


def terminal():
    return ["-t"] if sys.stdin.isatty() and sys.stdout.isatty() else []


# Projects

class Project:
    def __init__(self, path):
        self.root = project(path)
        self.key = hashlib.sha256(os.fsencode(self.root)).hexdigest()[:24]
        xdg = Path(os.getenv("XDG_CONFIG_HOME") or "~/.config").expanduser()
        self.file = xdg / "nuthouse" / "docker" / f"{self.key}.json"
        self.home = f"nuthouse-{self.key}-home"

    def settings(self):
        return json.loads(self.file.read_text()) if self.file.exists() else {}

    def save(self, **changes):
        self.file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.file.write_text(json.dumps({"project": str(self.root), **self.settings(), **changes}) + "\n")

    def internet(self):
        return self.settings().get("internet", False)

    def base(self):
        """Build the project's own image, or the default one."""
        own = self.root / ".nuthouse" / "Dockerfile"
        if not own.is_file():
            return build("nuthouse-default", str(HERE / "images/default"))
        # An agent can write this file, and a build has internet access even if the agent doesn't.
        digest = hashlib.sha256(own.read_bytes()).hexdigest()
        if digest != self.settings().get("dockerfile"):
            say(f"{own} is new or changed:\n\n{printable(own.read_text(errors='replace'))}")
            if not confirm("Build it, with internet access?"):
                raise Problem("not built. Run nuthouse in a terminal and say yes to approve it")
            self.save(dockerfile=digest)
        say("Building the project image from .nuthouse/Dockerfile...")
        return build(f"nuthouse-project-{self.key}", "-f", str(own), str(self.root))

    def mounts(self):
        """Share the project folder itself. Git's hooks and settings run commands, so keep them read-only."""
        if above_home(self.root):
            raise Problem(f"this would share all of {self.root} with the agent. "
                          "Run nuthouse in a project folder")
        flags = bind(self.root, "/workspace")
        git = self.root / ".git"
        if git.is_dir():
            (git / "hooks").mkdir(exist_ok=True)
            # As a mount of its own, .git can't be swapped for another folder.
            flags += bind(git, "/workspace/.git")
            for name in ("hooks", "config"):
                flags += bind(git / name, f"/workspace/.git/{name}", "readonly")
        elif git.exists():
            say("This is a Git worktree or submodule, so git won't work inside the container")
        return [*flags, "-v", f"{self.home}:{HOME}:nocopy"]

    def git_settings(self):
        """Settings for git in the container: trust the shared folder, and commit as you."""
        settings = {"safe.directory": "/workspace"}
        for name in ("user.name", "user.email"):
            value = subprocess.run(["git", "-C", str(self.root), "config", name],
                                   capture_output=True, text=True).stdout.strip()
            if value:
                settings[name] = value
        flags = ["-e", f"GIT_CONFIG_COUNT={len(settings)}"]
        for i, (name, value) in enumerate(settings.items()):
            flags += ["-e", f"GIT_CONFIG_KEY_{i}={name}", "-e", f"GIT_CONFIG_VALUE_{i}={value}"]
        return flags

    def prepare(self, joined, user):
        """Check that Docker can share the folder, and give the container's user its home."""
        try:
            docker("run", "--rm", "--network", "none", "--user", "0", "--entrypoint", "sh",
                   *self.mounts(), joined, "-ec",
                   f'[ "$(stat -c %u:%g {HOME})" = "$1" ] || chown -R "$1" {HOME}', "sh", user)
        except Problem as error:
            if "bind source path does not exist" not in str(error):
                raise
            raise Problem(f"Docker can't see {self.root}. Share it in your Docker app's settings") from None
        old = f"nuthouse-{self.key}-workspace"
        if inspect("volume", old):
            say(f"An older private workspace is still in the Docker volume {old}. See the README")


def csv_line(*values):
    """Quote values for options that are read as a line of CSV."""
    line = io.StringIO()
    csv.writer(line, lineterminator="").writerow(values)
    return line.getvalue()


def bind(source, target, *options):
    """A mount that fails if the source is missing."""
    return ["--mount", csv_line("type=bind", f"source={source}", f"target={target}", *options)]


def printable(text):
    """Text from a project, without control characters that could disguise it in a terminal."""
    return "".join(c if c.isprintable() or c in "\n\t" else "?" for c in text)


def run(args):
    here = Project(Path.cwd())
    here.mounts()  # refuse an unsuitable folder before doing any work
    args.publish = [(listen(port), inside) for port, inside in args.publish]
    vm = ProjectVM(here) if args.vm else None
    prepare_docker(None if vm else here.root)
    agent = image(args.image)
    if standalone(args.image):
        joined = join(f"nuthouse-run-{here.key}", here.base(), args.image)
    else:
        if (here.root / ".nuthouse" / "Dockerfile").is_file():
            raise Problem(f"{args.image} has no /opt/agent, so it can't be combined with "
                          ".nuthouse/Dockerfile. Use it as that file's FROM image instead")
        joined = join(f"nuthouse-run-{here.key}", args.image)
    command = args.command or [*(agent["Config"].get("Entrypoint") or []),
                               *(agent["Config"].get("Cmd") or [])]
    if not command:
        raise Problem(f"{args.image} has no default command, so name one")
    try:
        ensure_proxy(args.proxy_image)
    except Problem as error:
        say(f"Could not start the current model proxy: {error}")
    if vm:
        with vm.use(joined) as model:
            return launch(args, here, agent, joined, command, model)
    return launch(args, here, agent, joined, command, ["-v", f"{SOCKETS}:/run/nuthouse:ro"])


def launch(args, here, agent, joined, command, model):
    """Run the joined image on the project. The model argument mounts the proxy's socket."""
    # As you, so that files it makes are yours and it can write to the ones that you can.
    user = "0:0" if args.root else f"{os.getuid()}:{os.getgid()}"
    here.prepare(joined, user)
    internet = here.internet() if args.internet is None else args.internet
    if internet and not inspect("network", NETWORK):
        # Containers on this network can't talk to each other.
        docker("network", "create", "-o", "com.docker.network.bridge.enable_icc=false", NETWORK)
    say(f"Sharing {here.root}{' with its own VM' if args.vm else ''}. Internet is {'ON' if internet else 'off'} for this run")
    # The join takes the agent's files only, so pass on the settings its image came with.
    flags = [flag for value in agent["Config"].get("Env") or [] if not value.startswith("PATH=")
             for flag in ("-e", value)]
    for name in ("memory", "cpus"):
        if value := getattr(args, name):
            flags += [f"--{name}", value]
    for value in args.env:
        flags += ["-e", value]
    name = f"nuthouse-{here.key[:8]}-{os.getpid()}"
    # Docker can't publish a port of a container without a network, and this works either way.
    for server, inside in args.publish:
        say(f"Port {inside} in the container is at 127.0.0.1:{server.getsockname()[1]} here")
        relay(server, name, f"localhost:{inside}", dict(os.environ))
    return subprocess.call([
        "docker", "run", "--rm", "--init", "--name", name, "-i", *terminal(), *here.git_settings(), *flags,
        "--label", f"nuthouse.project={here.root}", "--user", user,
        "--network", NETWORK if internet else "none",
        "--security-opt", "no-new-privileges", "--pids-limit", "4096",
        *model, *here.mounts(),
        "-w", "/workspace", "-e", f"HOME={HOME}",
        "--entrypoint", "/opt/nuthouse/bridge", joined, PORT, SOCKET, *command])


def net(args):
    here = Project(Path.cwd())
    if args.state:
        here.save(internet=args.state == "on")
    say(f"Internet is {'ON' if here.internet() else 'off'} for {here.root}"
        + (". It applies from the next run" if args.state else ""))
    return 0


def parse(argv):
    parser = argparse.ArgumentParser(
        prog="nuthouse", description=__doc__, epilog="nuthouse IMAGE is short for nuthouse run IMAGE.")
    commands = parser.add_subparsers(dest="verb", required=True)
    proxy_image = dict(default=os.getenv("NUTHOUSE_PROXY_IMAGE", "akern-proxy:dev"),
                       help="the proxy's image (default: %(default)s)")
    one = commands.add_parser("run", help="run an agent image on this project")
    one.add_argument("--net", dest="internet", action="store_true", default=None,
                     help="allow internet access for this run")
    one.add_argument("--no-net", dest="internet", action="store_false", help="no internet for this run")
    one.add_argument("--vm", action="store_true", help="give this project a VM of its own, with Colima")
    one.add_argument("--root", action="store_true", help="run as root, to install packages for this run")
    one.add_argument("-e", "--env", action="append", default=[], metavar="NAME[=VALUE]")
    one.add_argument("-p", "--publish", action="append", default=[], type=ports, metavar="[HOST:]PORT",
                     help="open a port of the container on this computer only, at 127.0.0.1")
    one.add_argument("--memory", help="for example 4g")
    one.add_argument("--cpus")
    one.add_argument("--proxy-image", **proxy_image)
    one.add_argument("image")
    one.add_argument("command", nargs=argparse.REMAINDER, help="instead of the image's own")
    one.set_defaults(call=run)
    two = commands.add_parser("net", help="show or save this project's internet setting")
    two.add_argument("state", nargs="?", choices=["on", "off"])
    two.set_defaults(call=net)
    three = commands.add_parser("proxy", help="manage the model proxy and its logins")
    three.add_argument("--image", **proxy_image)
    three.add_argument("action", choices=["start", "stop", "restart", "status", "login", "logout"])
    three.add_argument("account", nargs="?", help="chatgpt or claude")
    three.set_defaults(call=manage_proxy)
    args = parser.parse_args(argv)
    if args.verb == "proxy" and args.action in ("login", "logout") and not args.account:
        parser.error(f"name an account: nuthouse proxy {args.action} chatgpt")
    return args


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] not in ("run", "net", "proxy", "-h", "--help"):
        argv.insert(0, "run")  # nuthouse IMAGE is short for nuthouse run IMAGE
    args = parse(argv)
    try:
        return args.call(args)
    except KeyboardInterrupt:
        return 130
    except (Problem, OSError, ValueError, subprocess.CalledProcessError) as error:
        say(f"nuthouse: {error}{advice(str(error))}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
