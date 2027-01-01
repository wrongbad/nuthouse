"""One explicitly stopped provider VM per NUTHOUSE_HOME."""
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import secrets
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


def runtime(home, arch):
    target = home / f"runtime-{arch}-{REV}.tar.gz"
    if not target.exists():
        print("Downloading pinned akern runtime...", file=sys.stderr)
        url = f"https://github.com/wrongbad/nuthouse/releases/download/runtime-{REV}/runtime-{arch}.tar.gz"
        with tempfile.TemporaryDirectory(dir=home) as tmp:
            download = Path(tmp) / "runtime"
            with urllib.request.urlopen(url, timeout=90) as response, download.open("wb") as out:
                while chunk := response.read(1024 * 1024):
                    if out.tell() + len(chunk) > 512 << 20:
                        raise ValueError("runtime exceeds size limit")
                    out.write(chunk)
            verify(download, arch)
            download.replace(target)
    else:
        verify(target, arch)
    return target


def verify(path, arch):
    with path.open("rb") as src:
        if hashlib.file_digest(src, "sha256").hexdigest() != DIGEST[arch]:
            raise ValueError(f"runtime checksum mismatch: {path}")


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


def egress(client):
    """Accept only HTTPS CONNECT to ChatGPT and its device login service."""
    client.settimeout(10)
    line = transport.read_line(client).rstrip(b"\r")
    allowed = {f"CONNECT {host}:443 HTTP/1.1".encode(): host
               for host in ("auth.openai.com", "chatgpt.com")}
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
                            dict(cpus=2, memory_mib=1024))
        state = dict(secret=secrets.token_hex(32))
        configure(folder, state, cmd)
        seed(request, runtime(home, nuthouse.architecture()), dict(
            role="provider", secret=state["secret"], egress=state["egress"]))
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
        if action in ("login", "status"):
            sock.settimeout(1200)
            while True:
                line = transport.read_line(sock, 16384)
                if line.startswith(b"exit "):
                    if line != b"exit 0":
                        raise ValueError(f"proxy {action} failed")
                    return
                print(line.decode(errors="replace"), flush=True)
        else:
            return transport.read_line(sock)


def ready(folder):
    try:
        state = json.loads((folder / "state.json").read_text())
        if admin(state, "ping") == b"ready":
            return state
    except (OSError, json.JSONDecodeError):
        pass
    return None


def manage(home, action):
    import nuthouse
    folder = home / "proxy"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    log = folder / "daemon.log"
    with (folder / "operation").open("a") as operation:
        fcntl.flock(operation, fcntl.LOCK_EX)
        live = running(folder)
        if action == "status":
            if not live:
                print("Proxy stopped")
                return
            state = ready(folder)
            if not state:
                raise ValueError(f"proxy running but not ready; see {log}")
            print("Proxy ready")
            admin(state, "status")
            return
        if action in ("stop", "restart"):
            if live:
                state = json.loads((folder / "state.json").read_text())
                admin(state, "stop")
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
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if child and child.poll() is not None:
                break
            state = ready(folder) if running(folder) else None
            if state:
                if action == "login":
                    admin(state, "login")
                elif action != "ensure":
                    print("Proxy ready")
                return state
            time.sleep(.3)
        raise ValueError(f"proxy failed to become ready; see {log}")


if __name__ == "__main__":
    raise SystemExit("Use nuthouse proxy start")
