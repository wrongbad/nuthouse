import contextlib
import fcntl
import json
import os
import queue
from pathlib import Path
import socket
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch

import nuthouse
import nuthouse_guest as transport
import nuthouse_proxy as proxy


class ProxyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.folder = self.home / "proxy"

    def test_launcher_reuse_shutdown_and_recovery(self):
        # Substitute only the VM boundary. Use real locks, state, and control sockets.
        starts = []
        channels = {}

        def dial(path, timeout):
            client, server = socket.socketpair()
            client.settimeout(timeout)
            channels[path].put(server)
            return client

        def launch(*args, **kwargs):
            token = str(len(starts))
            requests = queue.Queue()
            path = str(self.home / token)
            channels[path] = requests
            lock = (self.folder / "running").open("a")
            fcntl.flock(lock, fcntl.LOCK_EX)
            (self.folder / "state.json").write_text(json.dumps(dict(admin=path, secret=token)))

            def run():
                with lock:
                    while True:
                        client = requests.get(timeout=5)
                        with client:
                            if transport.read_line(client) != token.encode():
                                return
                            action = transport.read_line(client)
                            if action in (b"stop", b"crash"):
                                client.sendall(b"stopping\n")
                                return
                            client.sendall(b"ready\n")

            thread = threading.Thread(target=run, daemon=True)
            starts.append(thread)
            thread.start()
            return None

        with patch("platform.system", return_value="Darwin"), patch("shutil.which", return_value="vfkit"), \
                patch("nuthouse.architecture", return_value="arm64"), patch.object(transport, "connect", dial), \
                patch("nuthouse.install_base"), patch("nuthouse_proxy.runtime"), patch("subprocess.Popen", launch):
            state = proxy.manage(self.home, "ensure")
            self.assertEqual(state, proxy.manage(self.home, "ensure"))
            self.assertEqual(len(starts), 1)
            proxy.admin(state, "crash")
            starts[0].join(timeout=2)
            self.assertNotEqual(state, proxy.manage(self.home, "ensure"))
            proxy.manage(self.home, "restart")
            self.assertEqual(len(starts), 3)
            proxy.manage(self.home, "stop")
            proxy.manage(self.home, "stop")
            self.assertFalse(proxy.running(self.folder))

    def test_project_has_no_admin_or_egress_device(self):
        with patch("platform.system", return_value="Darwin"):
            cmd, opts = proxy.project_devices(self.folder, {"secret": "private"})
            self.assertIn("api.sock", str(cmd))
            self.assertNotIn("private", str(opts))
            self.assertNotIn("admin", str(cmd))
            self.assertNotIn("egress", str(cmd))

    def test_provider_workspace_empty(self):
        package = self.home / "tools"
        package.write_bytes(b"fake")
        path = self.home / "seed"
        with patch("nuthouse.make_seed", side_effect=AssertionError("project export")):
            proxy.seed(path, package, {"role": "provider"})
        with tarfile.open(path) as tar:
            self.assertEqual(tar.getnames(), ["argv.json", "source.tar", "runtime.tar.gz"])
            with tarfile.open(fileobj=tar.extractfile("source.tar")) as source:
                self.assertEqual(source.getnames(), [])

    def test_block_unapproved_destination(self):
        for target in ("127.0.0.1:80", "chatgpt.com.evil.org:443", "chatgpt.com:80"):
            client, server = socket.socketpair()
            with client, server, patch("socket.create_connection") as dial:
                client.sendall(f"CONNECT {target} HTTP/1.1\r\n".encode())
                proxy.egress(server)
                self.assertIn(b"403", client.recv(512))
                dial.assert_not_called()

    def test_streaming(self):
        client, front = socket.socketpair()
        backend, upstream = socket.socketpair()
        with client, front, backend, upstream:
            worker = threading.Thread(target=transport.bridge, args=(front, backend), daemon=True)
            worker.start()
            client.sendall(b"request")
            self.assertEqual(upstream.recv(7), b"request")
            for chunk in (b"first", b"next"):
                upstream.sendall(chunk)
                self.assertEqual(client.recv(10), chunk)
            upstream.shutdown(socket.SHUT_WR)
            client.shutdown(socket.SHUT_WR)
            worker.join(timeout=1)
            self.assertFalse(worker.is_alive())

    def test_status_does_not_install(self):
        with patch.dict(os.environ, NUTHOUSE_HOME=str(self.home)), \
                patch.object(sys, "argv", ["nuthouse", "proxy", "status"]), \
                patch("nuthouse.install_base") as install, contextlib.redirect_stdout(None):
            self.assertEqual(nuthouse.run(), 0)
            install.assert_not_called()

    def test_mac_ports(self):
        cmd = ["vfkit", "--device", "virtio-serial,stdio"]
        state = {}
        with patch("platform.system", return_value="Darwin"), patch.object(transport, "listen") as listener:
            proxy.configure(self.folder, state, cmd)
            listener.assert_called_once_with(str(self.folder / "egress.sock"), proxy.egress)
        self.assertIn("api.sock,connect", str(cmd))
        self.assertIn("admin.sock,connect", str(cmd))
        self.assertIn("egress.sock,listen", str(cmd))
        self.assertNotIn("stdio", str(cmd))

    def test_allowed_connect(self):
        client, front = socket.socketpair()
        backend, remote = socket.socketpair()
        with client, front, backend, remote, patch("socket.create_connection", return_value=backend) as dial:
            client.settimeout(2)
            remote.settimeout(2)
            worker = threading.Thread(target=proxy.egress, args=(front,), daemon=True)
            worker.start()
            client.sendall(b"CONNECT auth.openai.com:443 HTTP/1.1\r\nHost: auth.openai.com\r\n\r\n")
            self.assertIn(b"200 Connection Established", client.recv(512))
            dial.assert_called_once_with(("auth.openai.com", 443), timeout=15)
            client.sendall(b"payload")
            self.assertEqual(remote.recv(7), b"payload")
            client.shutdown(socket.SHUT_WR)
            remote.shutdown(socket.SHUT_WR)
            worker.join(timeout=2)
            self.assertFalse(worker.is_alive())
