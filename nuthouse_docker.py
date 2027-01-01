"""Run an agent image on a project, in a container that reaches models but not the internet."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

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
# Images run as different users, so a changed image may need the files handed over.
PREPARE = f"""\
[ -z "$2" ] || tar -xf -
owner=$(id -u "${{1%%:*}}" 2>/dev/null || echo "${{1%%:*}}")
for folder in /workspace {HOME}; do
    [ -z "$2" ] && [ "$(stat -c %u "$folder")" = "$owner" ] || chown -R "$1" "$folder"
done
"""


class Problem(Exception):
    """Something the user can act on."""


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


def check_docker():
    try:
        docker("version", "--format", "{{.Server.Version}}")
    except FileNotFoundError:
        raise Problem("the docker command is missing. On a Mac: brew install docker colima") from None
    except Problem as error:
        raise Problem(f"{error}\nIs Docker running? With Colima: colima start --mount none") from None


def build(tag, *args, **options):
    """Build an image quietly, and show the whole log if that fails."""
    done = subprocess.run(["docker", "build", "-t", tag, *args], stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True, **options)
    if done.returncode:
        raise Problem(f"{done.stdout.strip()}\ncould not build {tag}")
    return tag


def image(name):
    """Describe an image, and pull it first if it is not here."""
    found = inspect("image", name)
    if not found:
        say(f"Pulling {name}...")
        if subprocess.run(["docker", "pull", "-q", name], stdout=subprocess.DEVNULL).returncode:
            raise Problem(f"there is no image {name}. Build or tag it first, or check the name")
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


# The proxy: the one container with the logins. It serves its API as a socket on a volume.

def proxy_running():
    found = inspect("container", PROXY)
    return bool(found and found["State"]["Running"])


def start_proxy(name):
    if not inspect("image", name):
        raise Problem(f"there is no proxy image {name}. Build it from an akern-python checkout:\n"
                      f"  docker build -t {name} --target proxy path/to/akern-python")
    if inspect("container", PROXY):
        docker("rm", "-f", PROXY)
    say("Starting the model proxy...")
    joined = join("nuthouse-run-proxy", name)
    config = inspect("image", name)["Config"]
    user = config.get("User") or "root"
    # A new volume belongs to root. The proxy's user has to create a socket there.
    docker("run", "--rm", "--network", "none", "--user", "0", "--entrypoint", "chown",
           "-v", f"{SOCKETS}:/run/nuthouse", joined, user, "/run/nuthouse")
    docker("run", "-d", "--init", "--name", PROXY, "--restart", "unless-stopped",
           "--security-opt", "no-new-privileges", "--cap-drop", "ALL",
           "-v", f"{SOCKETS}:/run/nuthouse", "-v", f"{LOGINS}:{config.get('WorkingDir') or '/root'}",
           "--entrypoint", "/opt/nuthouse/bridge", joined, SOCKET, PORT,
           *(config.get("Entrypoint") or []), *(config.get("Cmd") or []))


def manage_proxy(args):
    if args.action in ("start", "restart"):
        if args.action == "start" and proxy_running():
            say("The model proxy is already running")
        else:
            start_proxy(args.image)
    elif args.action == "stop":
        if inspect("container", PROXY):
            docker("rm", "-f", PROXY)
        say("The model proxy is stopped. Logins are kept")
    else:
        if not proxy_running():
            if args.action == "status":
                say("The model proxy is stopped")
                return 1
            start_proxy(args.image)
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
        self.workspace = f"nuthouse-{self.key}-workspace"
        self.home = f"nuthouse-{self.key}-home"

    def internet(self):
        return self.file.exists() and json.loads(self.file.read_text())["internet"]

    def save_internet(self, on):
        self.file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.file.write_text(json.dumps(dict(project=str(self.root), internet=on)) + "\n")

    def base(self):
        """Build the project's own image, or the default one."""
        own = self.root / ".nuthouse" / "Dockerfile"
        if own.is_file():
            say("Building the project image from .nuthouse/Dockerfile...")
            return build(f"nuthouse-project-{self.key}", "-f", str(own), str(self.root))
        return build("nuthouse-default", str(HERE / "images/default"))

    def prepare(self, joined, user):
        """Create the project's volumes. The workspace starts as a copy of the last commit."""
        snapshot, created = b"", []
        try:
            for volume in (self.home, self.workspace):
                if not inspect("volume", volume):
                    docker("volume", "create", "--label", f"nuthouse.project={self.root}", volume)
                    created.append(volume)
            if self.workspace in created:
                if (self.root / ".git").exists():
                    say(f"Copying the last commit of {self.root} into a new workspace...")
                    done = subprocess.run(["git", "-C", str(self.root), "archive", "--format=tar",
                                           "HEAD"], stdout=subprocess.PIPE)
                    if done.returncode:
                        raise Problem("could not read the last commit. Is there one yet?")
                    snapshot = done.stdout
                else:
                    say(f"{self.root} is not a Git repository, so the workspace starts empty")
            docker("run", "--rm", "-i", "--network", "none", "--user", "0", "--entrypoint", "sh",
                   *self.mounts(), "-w", "/workspace", joined, "-ec", PREPARE,
                   "sh", user, "unpack" if snapshot else "", input=snapshot, text=False)
        except BaseException:
            for volume in created:  # a half-made workspace must not look like a real one
                docker("volume", "rm", volume)
            raise

    def mounts(self):
        # Without nocopy, Docker gives an empty volume the contents and owner of the image's folder.
        return ["-v", f"{self.workspace}:/workspace:nocopy", "-v", f"{self.home}:{HOME}:nocopy"]


def run(args):
    here = Project(Path.cwd())
    agent = image(args.image)
    if standalone(args.image):
        base = here.base()
        joined = join(f"nuthouse-run-{here.key}", base, args.image)
    else:
        if (here.root / ".nuthouse" / "Dockerfile").is_file():
            raise Problem(f"{args.image} has no /opt/agent, so it can't be combined with "
                          ".nuthouse/Dockerfile. Use it as that file's FROM image instead")
        joined = join(f"nuthouse-run-{here.key}", args.image)
    config = inspect("image", joined)["Config"]
    command = args.command or [*(agent["Config"].get("Entrypoint") or []),
                               *(agent["Config"].get("Cmd") or [])]
    if not command:
        raise Problem(f"{args.image} has no default command, so name one")
    if not proxy_running():
        try:
            start_proxy(args.proxy_image)
        except Problem as error:
            say(f"Models are unavailable: {error}")
    here.prepare(joined, config.get("User") or "root")
    internet = here.internet() if args.internet is None else args.internet
    if internet and not inspect("network", NETWORK):
        # Containers on this network can't talk to each other.
        docker("network", "create", "-o", "com.docker.network.bridge.enable_icc=false", NETWORK)
    say(f"Internet is {'ON' if internet else 'off'} for this run")
    # The join takes the agent's files only, so pass on the settings its image came with.
    flags = [flag for value in agent["Config"].get("Env") or [] if not value.startswith("PATH=")
             for flag in ("-e", value)]
    for name in ("memory", "cpus"):
        if value := getattr(args, name):
            flags += [f"--{name}", value]
    for value in args.env:
        flags += ["-e", value]
    return subprocess.call([
        "docker", "run", "--rm", "--init", "-i", *terminal(), *flags,
        "--label", f"nuthouse.project={here.root}",
        "--network", NETWORK if internet else "none",
        "--security-opt", "no-new-privileges", "--pids-limit", "4096",
        "-v", f"{SOCKETS}:/run/nuthouse:ro",
        *here.mounts(),
        "-w", "/workspace", "-e", f"HOME={HOME}",
        "--entrypoint", "/opt/nuthouse/bridge", joined, PORT, SOCKET, *command])


def net(args):
    here = Project(Path.cwd())
    if args.state:
        here.save_internet(args.state == "on")
    say(f"Internet is {'ON' if here.internet() else 'off'} for {here.root}"
        + (". It applies from the next run" if args.state else ""))
    return 0


def parse(argv):
    parser = argparse.ArgumentParser(prog="nuthouse", description=__doc__)
    commands = parser.add_subparsers(dest="verb", required=True)
    proxy_image = dict(default=os.getenv("NUTHOUSE_PROXY_IMAGE", "akern-proxy:dev"),
                       help="the proxy's image (default: %(default)s)")
    one = commands.add_parser("run", help="run an agent image on this project")
    one.add_argument("--net", dest="internet", action="store_true", default=None,
                     help="allow internet access for this run")
    one.add_argument("--no-net", dest="internet", action="store_false", help="no internet for this run")
    one.add_argument("-e", "--env", action="append", default=[], metavar="NAME[=VALUE]")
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
    args = parse(argv)
    try:
        if args.verb != "net":
            check_docker()
        return args.call(args)
    except KeyboardInterrupt:
        return 130
    except (Problem, OSError, ValueError, subprocess.CalledProcessError) as error:
        say(f"nuthouse: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
