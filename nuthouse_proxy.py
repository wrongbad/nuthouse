"""One explicitly stopped provider VM per NUTHOUSE_HOME."""
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import secrets
import select
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request

import nuthouse_guest as transport

REV = "1a545368d8168290022607b420cf86c3062a1810"
DIGEST = {
    "amd64": "1c341a13edc67129a37cc31c3943d2694fd22b3139871f40b20fe47f7f4a1e98",
    "arm64": "8a8ff5ead37aaabe28c7c05bff82eb474417d4e2679d472e68d16524d79406f7",
}


BOOT_SECONDS = 90

# Anthropic's own build of the Claude CLI, from its npm platform packages.
CLAUDE = "2.1.352"
CLAUDE_DIGEST = {
    "amd64": "aa6c5fe617c96991641336efaa28c37f302a8cd4ea30b7b2c1fae20c0932b2b6",
    "arm64": "34f415063aba3eb8e8289d446cb1ceac4dc07021a9c81ee54d3e8d488e900b31",
}


def runtime(home, arch):
    return fetch(home / f"runtime-{arch}-{REV}.tar.gz", DIGEST[arch], "akern runtime",
                 f"https://github.com/wrongbad/nuthouse/releases/download/runtime-{REV}/runtime-{arch}.tar.gz")


def claude(home, arch):
    name = "claude-code-linux-" + {"amd64": "x64", "arm64": "arm64"}[arch]
    return fetch(home / f"{name}-{CLAUDE}.tgz", CLAUDE_DIGEST[arch], "Claude CLI",
                 f"https://registry.npmjs.org/@anthropic-ai/{name}/-/{name}-{CLAUDE}.tgz")


def fetch(target, digest, label, url):
    if not target.exists():
        print(f"Downloading pinned {label}...", file=sys.stderr)
        with tempfile.TemporaryDirectory(dir=target.parent) as tmp:
            download = Path(tmp) / "download"
            with urllib.request.urlopen(url, timeout=90) as response, download.open("wb") as out:
                total = int(response.headers.get("Content-Length") or 0)
                report = progress(total)
                while chunk := response.read(256 * 1024):
                    if out.tell() + len(chunk) > 512 << 20:
                        raise ValueError(f"{label} exceeds size limit")
                    out.write(chunk)
                    report(out.tell())
            verify(download, digest)
            download.replace(target)
    else:
        verify(target, digest)
    return target


def progress(total):
    """Report bytes so far: one updating line on a terminal, else a line every 10 s."""
    live = sys.stderr.isatty()
    last = time.monotonic()

    def report(done):
        nonlocal last
        now = time.monotonic()
        finished = done == total
        if not finished and now - last < (.2 if live else 10):
            return
        last = now
        size = f"{done >> 20} of {total >> 20} MiB ({done * 100 // total}%)" if total else f"{done >> 20} MiB"
        end = "\n" if finished or not live else ""
        print(("\r" if live else "") + f"  {size}", end=end, file=sys.stderr, flush=True)

    return report


def verify(path, digest):
    with path.open("rb") as src:
        if hashlib.file_digest(src, "sha256").hexdigest() != digest:
            raise ValueError(f"checksum mismatch: {path}")


def seed(path, package, cfg, root=None, fresh=False):
    import nuthouse
    payload = Path(transport.__file__).read_text()
    argv = ["python3", "-I", "-c", payload, json.dumps(dict(cfg, revision=REV))]
    if root is None:
        # The base guest expects a workspace archive on its first boot.
        with tarfile.open(path, "w") as tar:
            for name, data in [("argv.json", json.dumps(argv).encode()), ("source.tar", bytes(10240))]:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    else:
        nuthouse.make_seed(path, root, argv, fresh)
    with tarfile.open(path, "a") as tar:
        tar.add(package, arcname="runtime.tar.gz", recursive=False)


# ChatGPT and its device login, then the Claude API and its sign-in.
EGRESS = ("auth.openai.com", "chatgpt.com",
          "api.anthropic.com", "claude.ai", "platform.claude.com")


def egress(client):
    """Accept only HTTPS CONNECT to the providers in EGRESS."""
    client.settimeout(10)
    line = transport.read_line(client).rstrip(b"\r")
    allowed = {f"CONNECT {host}:443 HTTP/1.1".encode(): host
               for host in EGRESS}
    if line not in allowed:
        client.sendall(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
        return
    for _ in range(32):
        if transport.read_line(client, 2048) == b"\r":
            break
    else:
        return
    with socket.create_connection((allowed[line], 443), timeout=15) as upstream:
        client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        client.settimeout(None)
        upstream.settimeout(None)
        transport.bridge(client, upstream)


def device(port, path, direction="listen"):
    if len(os.fsencode(path)) >= 104 or any(c in str(path) for c in ',\n"'):
        raise ValueError("use a shorter NUTHOUSE_HOME without commas or quotes")
    return ["--device", f"virtio-vsock,port={port},socketURL={path},{direction}"]


def cid():
    return secrets.randbelow(2**30) + 10


def project_devices(folder, state):
    if platform.system() == "Darwin":
        return device(8377, folder / "api.sock"), dict(port=8377, prefix="")
    return ["-device", f"vhost-vsock-pci,guest-cid={cid()}"], dict(
        port=state["port"], prefix=state["key"] + "\n")


def configure(folder, state, cmd):
    if platform.system() == "Darwin":
        cmd[cmd.index("virtio-serial,stdio")] = f"virtio-serial,logFilePath={folder / 'console.log'}"
        for name, port in [("api", 8377), ("admin", 8380), ("egress", 8378)]:
            path = folder / (name + ".sock")
            path.unlink(missing_ok=True)
            cmd += device(port, path, "listen" if name == "egress" else "connect")
        transport.listen(str(folder / "egress.sock"), egress)
        state.update(admin=str(folder / "admin.sock"), egress=8378)
    else:
        provider_id = cid()
        cmd += ["-device", f"vhost-vsock-pci,guest-cid={provider_id}"]
        any_port = (socket.VMADDR_CID_ANY, socket.VMADDR_PORT_ANY)

        def outbound(client):
            if client.getpeername()[0] == provider_id:
                egress(client)

        def inference(client):
            client.settimeout(5)
            if transport.read_line(client) == state["key"].encode():
                client.settimeout(None)
                transport.forward(client, (provider_id, 8377))

        state.update(admin=[provider_id, 8380], key=secrets.token_hex(32),
                     egress=transport.listen(any_port, outbound)[1],
                     port=transport.listen(any_port, inference)[1])


def supervise(folder):
    import nuthouse
    home = folder.parent
    disk, request = folder / "provider.raw", folder / "request.raw"
    base = home / "base"
    system = platform.system()
    with (folder / "running").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not disk.exists():
            nuthouse.clone(base / "root.raw", disk, 8 << 30, system)
        cmd = nuthouse.command(system, platform.machine(), base, disk, request,
                            dict(cpus=2, memory_mib=2048))
        state = dict(secret=secrets.token_hex(32), claude=CLAUDE)
        configure(folder, state, cmd)
        seed(request, runtime(home, nuthouse.architecture()), dict(
            role="provider", secret=state["secret"], egress=state["egress"], claude=CLAUDE))
        state_file = folder / "state.json"
        state_file.write_text(json.dumps(state))
        try:
            return subprocess.call(cmd, pass_fds=(lock.fileno(),))
        finally:
            state_file.unlink(missing_ok=True)
            request.unlink(missing_ok=True)


def running(folder):
    with (folder / "running").open("a") as probe:
        try:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def admin(state, action):
    address = state["admin"]
    if isinstance(address, list):
        address = tuple(address)
    with transport.connect(address, 2) as sock:
        sock.sendall(f"{state['secret']}\n{action}\n".encode())
        if action == "status" or action.startswith("login "):
            # Only the Claude CLI asks for input, the code its sign-in page shows.
            return converse(sock, action, action == "login claude")
        return transport.read_line(sock)


def install_claude(home, state):
    """Give the running proxy VM the Claude CLI, unless its disk has it already."""
    import nuthouse
    if admin(state, "has claude") == b"yes":
        return
    package = claude(home, nuthouse.architecture())
    print("Installing Claude CLI in the proxy VM...", file=sys.stderr)
    address = state["admin"]
    with transport.connect(tuple(address) if isinstance(address, list) else address) as sock, \
            package.open("rb") as src:
        sock.settimeout(120)
        sock.sendall(f"{state['secret']}\ninstall claude\n{package.stat().st_size}\n".encode())
        while chunk := src.read(1 << 20):
            sock.sendall(chunk)
        if transport.read_line(sock) != b"installed":
            raise ValueError("could not install the Claude CLI in the proxy VM")


def converse(sock, action, typed):
    """Show a guest command's output, pass on typed lines, and check its exit status."""
    sock.settimeout(30)
    sources = [sock, sys.stdin] if typed else [sock]
    tail = b""
    sent = False
    while True:
        readable = select.select(sources, [], [], 1200)[0]
        if not readable:
            raise ValueError(f"proxy {action} timed out")
        if sock in readable:
            data = sock.recv(16384)
            if not data:
                raise ConnectionError("incomplete control message")
            *lines, tail = (tail + data).split(b"\n")
            for line in lines:
                if line.startswith(b"exit "):
                    if line != b"exit 0":
                        raise ValueError(f"proxy {action} failed")
                    return
                show(line + b"\n")
            # A prompt has no newline. Hold back only what may become the exit line.
            if not b"exit ".startswith(tail[:5]):
                show(tail)
                tail = b""
        elif typed:
            line = os.read(sys.stdin.fileno(), 4096)
            if line:
                sock.sendall(line)
                sent = True
            elif sent:
                sources.remove(sys.stdin)
            else:
                raise ValueError("sign-in needs a terminal to paste the code into")


def show(data):
    sys.stdout.write(data.decode(errors="replace"))
    sys.stdout.flush()


def load(folder):
    state = json.loads((folder / "state.json").read_text())
    if isinstance(state["admin"], str):
        # The socket moves with the folder, even while its VM runs.
        state["admin"] = str(folder / "admin.sock")
    return state


def ready(folder):
    try:
        state = load(folder)
        if admin(state, "ping") == b"ready":
            return state
    except (OSError, json.JSONDecodeError):
        pass
    return None


def age(folder):
    """Seconds since the running VM was launched, or 0 while that is being prepared."""
    try:
        return time.time() - (folder / "state.json").stat().st_mtime
    except FileNotFoundError:
        return 0


def unreachable(folder, stopping=False):
    """Explain a proxy that is running but does not answer, and how to get out of it."""
    if age(folder) < BOOT_SECONDS:
        return f"the proxy VM is still starting; try again in a minute, or see {folder / 'daemon.log'}"
    since = time.strftime("%b %d %H:%M", time.localtime(time.time() - age(folder)))
    problem = f"a proxy VM has been running since {since}, but does not answer"
    if not stopping:
        return f"{problem}.\nRestart it with: nuthouse proxy restart"
    # Its processes hold this file open, whatever version or path started them.
    holders = f"lsof {shlex.quote(str(folder / 'running'))}"
    return (f"{problem}, so it cannot be shut down cleanly.\n"
            f"See its processes with: {holders}\n"
            f"As a last resort, kill them and retry. That is like cutting its power: "
            f"recent changes to saved logins may be lost.")


def start_failure(folder, child):
    log = folder / "daemon.log"
    if child.poll() is None:
        console = folder / "console.log"
        where = f"{console} and {log}" if console.exists() else log
        return f"the proxy VM started but did not answer within {BOOT_SECONDS} seconds; see {where}"
    lines = log.read_text(errors="replace").strip().splitlines()
    reason = lines[-1][:300] if lines else "no output"
    return f"the proxy VM stopped while starting: {reason}\nFull log: {log}"


def manage(home, action):
    import nuthouse
    folder = home / "proxy"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    log = folder / "daemon.log"
    with (folder / "operation").open("a") as operation:
        try:
            fcntl.flock(operation, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Waiting for another nuthouse proxy command to finish...", file=sys.stderr)
            fcntl.flock(operation, fcntl.LOCK_EX)
        live = running(folder)
        if action == "status":
            if not live:
                print("Proxy stopped")
                return
            state = ready(folder)
            if not state:
                raise ValueError(unreachable(folder))
            print("Proxy ready")
            admin(state, "status")
            return
        if action in ("stop", "restart"):
            if live:
                try:
                    admin(load(folder), "stop")
                except OSError as exc:
                    if running(folder):
                        raise ValueError(unreachable(folder, stopping=True)) from exc
                print("Stopping the proxy VM...", file=sys.stderr)
                deadline = time.monotonic() + 40
                while running(folder):
                    if time.monotonic() >= deadline:
                        raise ValueError(f"shutdown timed out; see {log}")
                    time.sleep(.2)
            if action == "stop":
                print("Proxy stopped")
                return
            live = False
        child = None
        if not live:
            if platform.system() == "Linux" and not os.access("/dev/vhost-vsock", os.R_OK | os.W_OK):
                raise ValueError("proxy requires /dev/vhost-vsock access; use --offline for a plain VM")
            binary = "vfkit" if platform.system() == "Darwin" else "qemu-system-" + platform.machine()
            if not shutil.which(binary):
                raise ValueError(f"missing {binary}; run nuthouse --doctor")
            nuthouse.install_base(home / "base", nuthouse.architecture())
            runtime(home, nuthouse.architecture())
            print("Starting shared proxy VM...", file=sys.stderr)
            bootstrap = ("import sys;sys.path.insert(0,sys.argv[1]);"
                         "from nuthouse_proxy import supervise,Path;sys.exit(supervise(Path(sys.argv[2])))")
            with log.open("wb") as output:
                child = subprocess.Popen([sys.executable, "-I", "-c", bootstrap,
                                          str(Path(__file__).resolve().parent), str(folder)],
                                         start_new_session=True, stdin=subprocess.DEVNULL,
                                         stdout=output, stderr=subprocess.STDOUT)
        elif not ready(folder):
            print("Waiting for the proxy VM to respond...", file=sys.stderr)
        # One that had time to boot gets a few tries, not another full wait.
        patience = BOOT_SECONDS if child or age(folder) < BOOT_SECONDS else 5
        deadline = time.monotonic() + patience
        while time.monotonic() < deadline:
            if child and child.poll() is not None:
                break
            state = ready(folder) if running(folder) else None
            if state:
                if action.startswith("login "):
                    if state.get("claude") != CLAUDE:
                        raise ValueError("the running proxy is from another version; "
                                         "run nuthouse proxy restart, then log in")
                # Once Claude is set up, a new version or disk gets its CLI again too.
                if action == "login claude" or child and any(home.glob("claude-code-linux-*.tgz")):
                    install_claude(home, state)
                if action.startswith("login "):
                    print("Starting sign-in...", file=sys.stderr)
                    admin(state, action)
                elif action != "ensure":
                    print("Proxy ready")
                return state
            time.sleep(.3)
        raise ValueError(start_failure(folder, child) if child else unreachable(folder))


if __name__ == "__main__":
    raise SystemExit("Use nuthouse proxy start")
