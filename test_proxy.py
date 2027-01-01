import contextlib
import fcntl
import hashlib
import io
import json
import os
import queue
from pathlib import Path
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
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
            path = str(self.folder / "admin.sock")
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
            with self.assertRaisesRegex(ValueError, "proxy restart"):
                proxy.manage(self.home, "login claude")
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
        for target in ("127.0.0.1:80", "chatgpt.com.evil.org:443", "chatgpt.com:80",
                       "api.anthropic.com:80", "statsig.anthropic.com:443"):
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

    def converse(self, script, typed):
        """Run a guest command against the host side, with typed as its terminal input."""
        host, guest = socket.socketpair()
        read, write = os.pipe()
        os.write(write, typed)
        os.close(write)

        def serve():
            with guest:
                code = transport.converse(guest, [sys.executable, "-c", script])
                guest.sendall(f"\nexit {code}\n".encode())

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        shown = io.StringIO()
        with host, open(read) as terminal, patch.object(sys, "stdin", terminal), \
                contextlib.redirect_stdout(shown):
            try:
                proxy.converse(host, "login claude", True)
            finally:
                worker.join(timeout=5)
        return shown.getvalue()

    def test_login_passes_on_a_typed_code(self):
        shown = self.converse("print('got', input('Paste code > '))", b"abc#def\n")
        self.assertEqual(shown.strip(), "Paste code > got abc#def")
        self.assertNotIn("exit", shown)

    def test_login_failure(self):
        with self.assertRaisesRegex(ValueError, "login claude failed"):
            self.converse("input(); raise SystemExit(3)", b"bad\n")

    def test_login_ends_when_host_hangs_up(self):
        host, guest = socket.socketpair()
        with guest:
            host.close()
            with self.assertRaises(ConnectionError):
                transport.converse(guest, ["sleep", "60"])

    def install(self, size=None):
        """Send a small archive to the guest side of the installer."""
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w:gz") as tar:
            tar.addfile(tarfile.TarInfo("package/claude"), io.BytesIO())
        host, guest = socket.socketpair()
        with guest:
            with host:
                host.sendall(data.getvalue())
            transport.receive(guest, size or len(data.getvalue()), self.home / "vm/claude-1")

    def test_guest_install(self):
        self.install()
        self.assertTrue((self.home / "vm/claude-1/package/claude").exists())
        self.assertEqual(len(list((self.home / "vm").iterdir())), 1)

    def test_interrupted_guest_install_leaves_nothing(self):
        with self.assertRaises(ConnectionError):
            self.install(size=1 << 20)
        self.assertFalse((self.home / "vm/claude-1").exists())

    def test_claude_downloads_only_when_missing(self):
        with patch.object(proxy, "admin", return_value=b"yes"), patch.object(proxy, "claude") as download:
            proxy.install_claude(self.home, {})
            download.assert_not_called()

    def test_download_progress(self):
        data = os.urandom(600_000)
        response = io.BytesIO(data)
        response.headers = {"Content-Length": str(len(data))}
        shown = io.StringIO()
        shown.isatty = lambda: True
        with patch("urllib.request.urlopen", return_value=response), contextlib.redirect_stderr(shown):
            target = proxy.fetch(self.home / "file", hashlib.sha256(data).hexdigest(), "file", "https://x")
        self.assertEqual(target.read_bytes(), data)
        self.assertTrue(shown.getvalue().endswith("(100%)\n"))

    def test_waiting_for_another_command_is_announced(self):
        self.folder.mkdir()
        shown = io.StringIO()
        with (self.folder / "operation").open("a") as other, contextlib.redirect_stderr(shown), \
                contextlib.redirect_stdout(None):
            fcntl.flock(other, fcntl.LOCK_EX)
            worker = threading.Thread(target=proxy.manage, args=(self.home, "status"), daemon=True)
            worker.start()
            worker.join(timeout=.5)
            self.assertTrue(worker.is_alive())
            fcntl.flock(other, fcntl.LOCK_UN)
            worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
        self.assertIn("Waiting for another", shown.getvalue())

    def test_stop_after_data_folder_moved(self):
        old, new = self.home / "old", self.home / "new"
        (old / "proxy").mkdir(parents=True)
        lock = (old / "proxy/running").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX)
        seen = []

        def guest(client):
            seen.extend([transport.read_line(client), transport.read_line(client)])
            client.sendall(b"stopping\n")
            lock.close()

        transport.listen(str(old / "proxy/admin.sock"), guest)
        (old / "proxy/state.json").write_text(json.dumps(
            dict(admin=str(old / "proxy/admin.sock"), secret="s")))
        old.rename(new)
        with contextlib.redirect_stdout(None):
            proxy.manage(new, "stop")
        self.assertEqual(seen, [b"s", b"stop"])

    def test_unreachable_proxy_is_reported_quickly(self):
        self.folder.mkdir()
        state = self.folder / "state.json"
        state.write_text(json.dumps(dict(admin="/moved/admin.sock", secret="s")))
        os.utime(state, (0, 0))
        expected = dict(ensure="proxy restart", status="proxy restart", stop="lsof", restart="lsof")
        with (self.folder / "running").open("a") as lock, contextlib.redirect_stderr(None):
            fcntl.flock(lock, fcntl.LOCK_EX)
            for action, fix in expected.items():
                with self.subTest(action):
                    began = time.monotonic()
                    with self.assertRaisesRegex(ValueError, "(?s)does not answer.*" + fix):
                        proxy.manage(self.home, action)
                    self.assertLess(time.monotonic() - began, 8)
            os.utime(state)
            with self.assertRaisesRegex(ValueError, "still starting"):
                proxy.manage(self.home, "stop")

    def test_failed_start_gives_the_reason(self):
        real = subprocess.Popen

        def launch(*args, **kwargs):
            child = real([sys.executable, "-c", "print('vfkit: bad disk')"], stdout=kwargs["stdout"])
            child.wait()
            return child

        with patch("platform.system", return_value="Darwin"), patch("shutil.which", return_value="vfkit"), \
                patch("nuthouse.architecture", return_value="arm64"), patch("nuthouse.install_base"), \
                patch("nuthouse_proxy.runtime"), patch("subprocess.Popen", launch), \
                contextlib.redirect_stderr(None):
            with self.assertRaisesRegex(ValueError, "stopped while starting: vfkit: bad disk"):
                proxy.manage(self.home, "start")
