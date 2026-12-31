import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import akbox

CLI = Path(akbox.__file__)
GUEST = CLI.parent / "guest/start.py"


class Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.home = self.root / "home"
        self.home.mkdir()

    def plan(self, *args):
        return subprocess.run([sys.executable, CLI, "--plan", *args], cwd=self.root,
                              env=dict(os.environ, AKBOX_HOME=str(self.home)),
                              capture_output=True, text=True)

    def test_override(self):
        (self.root / ".akbox.toml").write_text("[vm]\ncpus=3\nmemory_mib=1024")
        result = json.loads(self.plan("--cpus", "4", "echo", "a b").stdout)
        self.assertEqual(result["vm"], dict(cpus=4, memory_mib=1024, disk_gib=16))
        self.assertEqual(result["guest"], ["echo", "a b"])
        self.assertFalse(list(self.home.iterdir()))

    def test_bad_settings(self):
        for value in ("cpus=true", "cpus=0", "disk_gib=-1", "mount='/'", "network=true"):
            (self.root / ".akbox.toml").write_text("[vm]\n" + value)
            self.assertNotEqual(self.plan().returncode, 0)

    def test_backends(self):
        for system, arch in [("Linux", "aarch64"), ("Linux", "x86_64"), ("Darwin", "arm64")]:
            cmd = akbox.command(system, arch, self.home, "disk", "seed",
                                dict(cpus=2, memory_mib=1024))
            self.assertNotIn("virtio-net", str(cmd))
            self.assertNotIn("virtio-fs", str(cmd))
            if system == "Linux":
                self.assertEqual(cmd[cmd.index("-nic")+1], "none")

    def test_clone(self):
        src = self.root / "src"
        src.write_bytes(b"test")
        dst = self.root / "dest"
        akbox.clone(src, dst, 4096, "Linux")
        self.assertEqual(dst.stat().st_size, 4096)
        dst.write_bytes(b"changed")
        self.assertEqual(src.read_bytes(), b"test")

    def test_import_and_resume(self):
        def git(*args):
            subprocess.run(["git", "-C", self.root, "-c", "user.name=Test",
                            "-c", "user.email=test@example.org", *args], check=True)
        git("init", "-q")
        item = self.root / "sample"
        item.write_text("committed")
        git("add", "sample")
        git("commit", "-qm", "init")
        item.write_text("dirty")
        (self.root / ".env").write_text("secret")
        seed = self.root / "seed"
        runner = GUEST.read_text().replace('"/dev/vdb"', repr(str(seed)))
        for first in (True, False):
            akbox.make_seed(seed, self.root, ["echo", "hello; echo world"], first)
            result = subprocess.check_output([sys.executable, "-c", runner],
                                             env=dict(os.environ, HOME=str(self.home)))
            self.assertEqual(result, b"hello; echo world\n")
            workspace = self.home / "workspace"
            self.assertFalse((workspace / ".env").exists())
            self.assertEqual((workspace / "sample").read_text(),
                             "committed" if first else "edited")
            (workspace / "sample").write_text("edited")
