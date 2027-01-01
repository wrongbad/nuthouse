"""Guest-only startup payload. Also provides socket helpers for the host."""
import json
import os
from pathlib import Path
import selectors
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading


def bridge(a, b):
    with selectors.DefaultSelector() as poll:
        poll.register(a, selectors.EVENT_READ, b)
        poll.register(b, selectors.EVENT_READ, a)
        while poll.get_map():
            for key, _ in poll.select():
                data = key.fileobj.recv(65536)
                if not data:
                    poll.unregister(key.fileobj)
                    key.data.shutdown(socket.SHUT_WR)
                else:
                    key.data.sendall(data)


def connect(address, timeout=8):
    family = socket.AF_UNIX if isinstance(address, str) else (
        socket.AF_INET if isinstance(address[0], str) else socket.AF_VSOCK)
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(address)
        return sock
    except Exception:
        sock.close()
        raise


def listen(address, handler):
    family = socket.AF_UNIX if isinstance(address, str) else (
        socket.AF_INET if isinstance(address[0], str) else socket.AF_VSOCK)
    server = socket.socket(family, socket.SOCK_STREAM)
    if family == socket.AF_INET:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(address)
    server.listen(32)

    def serve_one(client):
        with client:
            try:
                handler(client)
            except OSError:
                pass

    def accept():
        while True:
            client, _ = server.accept()
            threading.Thread(target=serve_one, args=(client,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    return server.getsockname()


def forward(client, address, prefix=b""):
    with connect(address) as upstream:
        upstream.sendall(prefix)
        upstream.settimeout(None)
        bridge(client, upstream)


def read_line(sock, limit=256):
    data = bytearray()
    while len(data) < limit:
        char = sock.recv(1)
        if char == b"\n":
            return bytes(data)
        if not char:
            break
        data.extend(char)
    raise ConnectionError("incomplete control message")


def converse(client, command):
    """Run a command on the host's terminal. It ends early if the host hangs up."""
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, bufsize=0, start_new_session=True)
    try:
        with process.stdin, process.stdout, selectors.DefaultSelector() as poll:
            poll.register(client, selectors.EVENT_READ)
            poll.register(process.stdout, selectors.EVENT_READ)
            while True:
                for key, _ in poll.select():
                    if key.fileobj is client:
                        data = client.recv(4096)
                        if not data:
                            raise ConnectionError("host hung up")
                        try:
                            process.stdin.write(data)
                        except BrokenPipeError:
                            pass  # It has finished. Its output is still to come.
                    elif data := process.stdout.read(65536):
                        client.sendall(data)
                    else:
                        return process.wait()
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()


def provider(cfg):
    cli = Path.home() / ".nuthouse" / f"claude-{cfg['claude']}"
    os.environ["PATH"] = f"{cli / 'package'}:{os.environ['PATH']}"  # installed on first login
    listen(("127.0.0.1", 8378), lambda c: forward(c, (2, cfg["egress"])))
    os.environ.update(HTTPS_PROXY="http://127.0.0.1:8378", NO_PROXY="localhost,127.0.0.1",
                      DISABLE_UPDATES="1", DISABLE_TELEMETRY="1", DISABLE_ERROR_REPORTING="1")
    service = subprocess.Popen(["akern-proxy", "serve", "--port", "8377"])
    done = threading.Event()
    management = threading.Lock()

    def admin(client):
        client.settimeout(5)
        if read_line(client) != cfg["secret"].encode():
            return
        action = read_line(client)
        if action == b"ping":
            with connect(("127.0.0.1", 8377)):
                client.sendall(b"ready\n")
        elif action == b"stop":
            client.sendall(b"stopping\n")
            done.set()
        elif action == b"has claude":
            client.sendall(b"yes\n" if cli.is_dir() else b"no\n")
        elif action == b"install claude":
            size = int(read_line(client))
            client.settimeout(60)
            with management:
                if not cli.is_dir():
                    receive(client, size, cli)
                client.sendall(b"installed\n")
        elif action in (b"login chatgpt", b"login claude", b"status"):
            client.settimeout(None)
            verb, *names = action.decode().split()
            with management:
                if not names:
                    names = ["chatgpt", "claude"] if cli.is_dir() else ["chatgpt"]
                codes = [converse(client, ["akern-proxy", verb, name]) for name in names]
                # Status is good when either account is signed in.
                client.sendall(f"\nexit {min(map(abs, codes))}\n".encode())

    try:
        listen((socket.VMADDR_CID_ANY, 8380), admin)
        listen((socket.VMADDR_CID_ANY, 8377), lambda c: forward(c, ("127.0.0.1", 8377)))
        while service.poll() is None and not done.wait(0.5):
            pass
    finally:
        if service.poll() is None:
            service.terminate()
            try:
                service.wait(timeout=12)
            except subprocess.TimeoutExpired:
                service.kill()
                service.wait()


def unpack(archive, target):
    """Extract a stream, complete or not at all."""
    stage = target.with_name(target.name + ".tmp")
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    with tarfile.open(fileobj=archive, mode="r|gz") as source:
        source.extractall(stage, filter="data")
    stage.rename(target)


def receive(client, size, target):
    """Install an archive of a known size sent by the host."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=target.parent) as archive:
        while size:
            data = client.recv(min(size, 1 << 20))
            if not data:
                raise ConnectionError("incomplete archive")
            archive.write(data)
            size -= len(data)
        archive.seek(0)
        unpack(archive, target)


def main():
    cfg = json.loads(sys.argv[1])
    root = Path.home() / ".nuthouse" / cfg["revision"]
    if not root.is_dir():
        with tarfile.open("/dev/vdb", "r|") as request:
            for item in request:
                if item.name == "runtime.tar.gz":
                    unpack(request.extractfile(item), root)
                    break
            else:
                raise RuntimeError("missing runtime")
    os.environ["PATH"] = str(root / "bin") + ":" + os.environ["PATH"]
    if cfg["role"] == "provider":
        provider(cfg)
        return
    listen(("127.0.0.1", 8377), lambda c: forward(c, (2, cfg["port"]), cfg["prefix"].encode()))
    os.environ.update(AKERN_BASE_URL="http://127.0.0.1:8377/v1", AKERN_MODEL=cfg["model"])
    child = subprocess.Popen(cfg["argv"])
    while True:
        try:
            sys.exit(child.wait())
        except KeyboardInterrupt:
            if child.poll() is not None:
                return


if __name__ == "__main__":
    main()
