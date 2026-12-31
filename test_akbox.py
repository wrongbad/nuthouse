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
        self.config = self.root / "config"
        self.env = dict(os.environ, AKBOX_HOME=str(self.home), XDG_CONFIG_HOME=str(self.config))
        self.personal = self.config / "akbox/config.toml"
        self.personal.parent.mkdir(parents=True)

    def plan(self, *args):
        return subprocess.run([sys.executable, CLI, "--plan", *args], cwd=self.root,
                              env=self.env,
                              capture_output=True, text=True)

    def test_override(self):
        self.personal.write_text("[vm]\ncpus=3\nmemory_mib=1024")
        result = json.loads(self.plan("--cpus", "4", "echo", "a b").stdout)
        self.assertEqual(result["vm"], dict(cpus=4, memory_mib=1024, disk_gib=16))
        self.assertEqual(result["guest"], ["echo", "a b"])
        self.assertFalse(list(self.home.iterdir()))

    def test_bad_settings(self):
        for value in ("cpus=true", "cpus=0", "disk_gib=-1", "mount='/'", "network=true"):
            self.personal.write_text("[vm]\n" + value)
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

    def test_mac_setup(self):
        base = self.home / "base path"
        missing = [str(base / f) for f in ("kernel", "initrd", "root.raw")]
        report = akbox.setup_report(base, "vfkit", "arm64", missing + ["vfkit"])
        self.assertIn("brew install vfkit", report)
        self.assertIn("Debian 13 arm64", report)
        self.assertIn("sudo ./guest/build.sh", report)
        self.assertIn(f"'{base}'/", report)
        self.assertNotIn("brew install", akbox.setup_report(base, "vfkit", "arm64", missing))

    def test_doctor_and_launch(self):
        def cli(*args):
            return subprocess.run([sys.executable, CLI, *args], cwd=self.root,
                                  env=dict(self.env, PATH=""),
                                  text=True, capture_output=True)
        doctor = cli("--doctor")
        launch = cli()
        self.assertEqual(doctor.returncode, 1)
        self.assertEqual(launch.returncode, 1)
        self.assertEqual(doctor.stdout, launch.stderr)
        self.assertIn("akbox --doctor && akbox bash -i", launch.stderr)
        machine = cli("--doctor", "--json")
        self.assertEqual(machine.returncode, 1)
        self.assertTrue(json.loads(machine.stdout)["missing"])
        self.assertFalse(list(self.home.iterdir()))

    def test_linux_setup(self):
        report = akbox.setup_report(self.home, "qemu-system-aarch64", "aarch64",
                                    ["qemu-system-aarch64", "/dev/kvm"])
        self.assertIn("sudo apt install qemu-system-arm", report)
        self.assertIn("ls -l /dev/kvm", report)
        self.assertNotIn("build.sh", report)

    def test_checkout_cannot_choose_settings(self):
        (self.root / ".akbox.toml").write_text('command=["untrusted"]\n[vm]\ncpus=15')
        result = json.loads(self.plan().stdout)
        self.assertEqual(result["guest"], ["bash", "-i"])
        self.assertEqual(result["vm"]["cpus"], 2)

    def test_personal_workspace(self):
        def cli(*args):
            return subprocess.check_output([sys.executable, CLI, *args], cwd=sub,
                                           env=self.env, text=True).strip()
        (self.root / ".git").mkdir()
        sub = self.root / "src"
        sub.mkdir()
        self.assertEqual(Path(cli("--global", "--init-config")), self.personal)
        self.personal.write_text('command=["akern"]\n[vm]\ncpus=3')
        self.assertEqual(json.loads(self.plan().stdout)["guest"], ["akern"])
        local = Path(cli("--init-config"))
        self.assertEqual(local, Path(cli("--config-path")))
        local.write_text('command=["omnigent","two words"]\n[vm]\nmemory_mib=1024')
        cli("--init-config")
        result = json.loads(self.plan().stdout)
        self.assertEqual(result["guest"], ["omnigent", "two words"])
        self.assertEqual(result["vm"]["cpus"], 3)
        self.assertEqual(result["vm"]["memory_mib"], 1024)
        self.assertEqual(json.loads(cli("--plan", "bash", "-i"))["guest"], ["bash", "-i"])

    def test_invalid_command(self):
        for value in ('[]', '[""]', '[42]', '"bash -i"'):
            self.personal.write_text("command=" + value)
            self.assertNotEqual(self.plan().returncode, 0)
