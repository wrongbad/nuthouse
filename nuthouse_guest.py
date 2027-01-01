"""Guest-only startup payload. Also provides socket helpers for the host."""
import json
import os
from pathlib import Path
import selectors
import shutil
import socket
import subprocess
import sys
import tarfile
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


def provider(cfg):
    listen(("127.0.0.1", 8378), lambda c: forward(c, (2, cfg["egress"])))
    os.environ.update(HTTPS_PROXY="http://127.0.0.1:8378", NO_PROXY="localhost,127.0.0.1")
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
        elif action in (b"login", b"status"):
            with management:
                result = subprocess.run(["akern-proxy", action.decode(), "chatgpt"],
                                        stdout=client, stderr=client, stdin=subprocess.DEVNULL)
                client.sendall(f"\nexit {result.returncode}\n".encode())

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


def main():
    cfg = json.loads(sys.argv[1])
    root = Path.home() / ".nuthouse" / cfg["revision"]
    if not root.is_dir():
        stage = root.with_suffix(".tmp")
        if stage.exists():
            shutil.rmtree(stage)
        stage.mkdir(parents=True)
        with tarfile.open("/dev/vdb", "r|") as request:
            for item in request:
                if item.name == "runtime.tar.gz":
                    with tarfile.open(fileobj=request.extractfile(item), mode="r|gz") as archive:
                        archive.extractall(stage, filter="data")
                    break
            else:
                raise RuntimeError("missing runtime")
        stage.rename(root)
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
