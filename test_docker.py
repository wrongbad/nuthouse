"""Runs the launcher against a stand-in for docker, which records each command."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import nuthouse_docker as nut


class Docker:
    """Images and volumes by name. Anything else that is inspected does not exist."""

    def __init__(self, **images):
        self.images = {name.replace("_", ":"): config for name, config in images.items()}
        self.volumes, self.calls, self.fail = set(), [], None

    def run(self, command, **options):
        if command[0] != "docker":
            return REAL(command, **options)
        self.calls.append(command[1:])
        out, code = "", 0
        match command[1:]:
            case ["image", "inspect", name] if name in self.images:
                out = json.dumps([{"Config": self.images[name]}])
            case ["container", "inspect", nut.PROXY]:
                out = json.dumps([{"State": {"Running": True}}])
            case ["volume", "inspect", name] if name in self.volumes:
                out = json.dumps([{"Name": name}])
            case [_, "inspect", _]:
                code = 1
            case ["volume", "create", *_, name]:
                self.volumes.add(name)
            case ["volume", "rm", name]:
                self.volumes.remove(name)
            case ["create", name, "true"]:
                out = name
            case ["cp", source, "-"]:
                code = int("agent" not in source.split(":/opt")[0])
            case ["build", "-t", tag, *_]:
                self.images.setdefault(tag, {"User": "dev"})
            case ["run", *_] if self.fail:
                code = 1
        text = options.get("text")
        error = "no such object" if code else ""
        return subprocess.CompletedProcess(
            command, code, out if text else out.encode(), error if text else error.encode())

    def call(self, command, **_):
        self.calls.append(command[1:])
        return 7


REAL = subprocess.run


class Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "project"
        self.root.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        self.docker = Docker(agent_dev={"Cmd": ["go"], "Env": ["PATH=/x", "A=1"]},
                             plain_dev={"Cmd": ["sh"]})
        for target, value in (("subprocess.run", self.docker.run),
                              ("subprocess.call", self.docker.call)):
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root.parent / "config"))
        env.start()
        self.addCleanup(env.stop)

    def nut(self, *argv):
        with contextlib.redirect_stderr(io.StringIO()) as self.said:
            return nut.main(argv)

    def launched(self, *argv):
        """The final docker run, after checking that its exit status is passed on."""
        self.assertEqual(self.nut("run", *argv), 7, self.said.getvalue())
        return self.docker.calls[-1]

    def network(self, call):
        return call[call.index("--network") + 1]

    def test_internet_is_off_until_it_is_allowed(self):
        self.assertEqual(self.network(self.launched("agent:dev")), "none")
        self.assertEqual(self.network(self.launched("--net", "agent:dev")), nut.NETWORK)
        self.assertEqual(self.network(self.launched("agent:dev")), "none")
        self.nut("net", "on")
        self.assertEqual(self.network(self.launched("agent:dev")), nut.NETWORK)
        self.assertEqual(self.network(self.launched("--no-net", "agent:dev")), "none")

    def test_logins_never_reach_a_project(self):
        self.launched("agent:dev")
        self.assertFalse([c for c in self.docker.calls if nut.LOGINS in str(c)])
        self.assertIn(f"{nut.SOCKETS}:/run/nuthouse:ro", self.docker.calls[-1])

    def test_agent_settings_and_command_survive_the_join(self):
        call = self.launched("agent:dev")
        self.assertEqual(call[-3:], [nut.PORT, nut.SOCKET, "go"])
        self.assertIn("A=1", call)
        self.assertNotIn("PATH=/x", call)
        self.assertEqual(self.launched("agent:dev", "sh", "-c", "x")[-3:], ["sh", "-c", "x"])

    def test_plain_image_cannot_replace_the_projects_own(self):
        self.launched("plain:dev")
        (self.root / ".nuthouse").mkdir()
        (self.root / ".nuthouse/Dockerfile").write_text("FROM x")
        self.assertEqual(self.nut("run", "plain:dev"), 1)
        self.assertIn("FROM image", self.said.getvalue())
        self.launched("agent:dev")

    def test_failed_first_copy_leaves_no_workspace(self):
        self.docker.fail = True
        self.assertEqual(self.nut("run", "agent:dev"), 1)
        self.assertFalse(self.docker.volumes)
        self.docker.fail = None
        self.launched("agent:dev")
        self.assertEqual(len(self.docker.volumes), 2)
        self.docker.fail = True  # an existing workspace is never removed
        self.assertEqual(self.nut("run", "agent:dev"), 1)
        self.assertEqual(len(self.docker.volumes), 2)


if __name__ == "__main__":
    unittest.main()
