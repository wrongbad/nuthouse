"""Runs the launcher against a stand-in for docker, which records each command."""
import contextlib
import io
import json
import os
from pathlib import Path
import queue
import socket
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
        self.up, self.address, self.ps = True, "unix:///var/run/docker.sock", ""
        self.proxy, self.execs = {}, None  # its labels, if not the current ones
        self.lima, self.colima = None, []  # the VM's shared folders, and the commands it got

    def run(self, command, **options):
        if command[0] == "limactl":
            vm = json.dumps({"config": {"mounts": self.lima}}) if self.lima is not None else ""
            return subprocess.CompletedProcess(command, int(self.lima is None), vm)
        if command[0] != "docker":
            return REAL(command, **options)
        self.calls.append(command[1:])
        out, code = "", 0
        match command[1:]:
            case ["version", *_]:
                code = int(not self.up)
            case ["context", "inspect", *_]:
                out = self.address
            case ["ps", *_]:
                out = self.ps
            case ["image", "inspect", name] if name in self.images:
                out = json.dumps([{"Id": f"id-{name}", "Config": self.images[name]}])
            case ["container", "inspect", nut.PROXY]:
                out = json.dumps([{"State": {"Running": True}, "ExecIDs": self.execs,
                    "Config": {"Labels": {"nuthouse.bridge": nut.bridge_image(), **self.proxy}}}])
            case ["volume", "inspect", name] if name in self.volumes:
                out = json.dumps([{"Name": name}])
            case [_, "inspect", _]:
                code = 1
            case ["create", name, "true"]:
                out = name
            case ["cp", source, "-"]:
                code = int("agent" not in source.split(":/opt")[0])
            case ["build", "-t", tag, *_]:
                self.images.setdefault(tag, {"User": "dev"})
            case ["run" | "pull", *_] if self.fail:
                code = 1
        text = options.get("text")
        error = (self.fail if command[1] in ("run", "pull") else "no such object") if code else ""
        return subprocess.CompletedProcess(
            command, code, out if text else out.encode(), error if text else error.encode())

    def call(self, command, **_):
        if command[0] == "colima":
            self.colima.append(command[1:])
            self.up = command[1] == "start"
            return 0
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
        which = patch("shutil.which", lambda name: name if self.docker.lima is not None else None)
        which.start()
        self.addCleanup(which.stop)
        self.home = self.root.parent / "home"
        (self.home / ".colima").mkdir(parents=True)
        home = patch.object(Path, "home", lambda: self.home)
        home.start()
        self.addCleanup(home.stop)
        env = patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root.parent / "config"))
        env.start()
        os.environ.pop("DOCKER_HOST", None)
        self.addCleanup(env.stop)

    def nut(self, *argv):
        if os.environ.get("DOCKER_HOST", "").endswith("/.colima/default/docker.sock"):
            del os.environ["DOCKER_HOST"]  # left by the last command, which was its own process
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

    def test_shares_the_folder_with_git_hooks_and_settings_read_only(self):
        call = self.launched("agent:dev")
        self.assertIn(f"type=bind,source={self.root},target=/workspace", call)
        self.assertFalse([part for part in call if ".git" in part and "target" in part])
        (self.root / ".git").mkdir()
        (self.root / ".git/config").touch()
        call = self.launched("agent:dev")
        for name in ("hooks", "config"):
            self.assertIn(f"type=bind,source={self.root}/.git/{name},"
                          f"target=/workspace/.git/{name},readonly", call)

    def test_runs_as_the_host_user(self):
        call = self.launched("agent:dev")
        self.assertEqual(call[call.index("--user") + 1], f"{os.getuid()}:{os.getgid()}")
        call = self.launched("--root", "agent:dev")
        self.assertEqual(call[call.index("--user") + 1], "0:0")

    def test_refuses_to_share_the_home_folder(self):
        for home in (self.root, self.root / "user"):
            with patch.object(Path, "home", return_value=home):
                self.assertEqual(self.nut("run", "agent:dev"), 1)
        self.assertFalse([c for c in self.docker.calls if c[0] == "run"])

    def test_worktree_says_that_git_will_not_work(self):
        (self.root / ".git").write_text("gitdir: /elsewhere")
        self.launched("agent:dev")
        self.assertIn("git won't work", self.said.getvalue())

    def test_folder_that_docker_cannot_see(self):
        self.docker.fail = "bind source path does not exist: /x"
        self.assertEqual(self.nut("run", "agent:dev"), 1)
        self.assertIn(f"Docker can't see {self.root}", self.said.getvalue())

    def test_rebuilt_proxy_image_replaces_the_running_proxy(self):
        self.docker.images["akern-proxy:dev"] = {"Cmd": ["serve"]}

        def started(answer=None):
            self.docker.calls.clear()
            with patch.object(nut, "confirm", return_value=answer) as confirm:
                self.nut("agent:dev")
            self.assertEqual(confirm.called, answer is not None)
            return ["rm", "-f", nut.PROXY] in self.docker.calls

        self.assertTrue(started())  # made before images were recorded, and nothing else runs
        self.docker.ps = "/other/project"
        self.assertFalse(started(answer=False))
        self.assertTrue(started(answer=True))
        self.docker.ps, self.docker.execs = "", ["one"]
        self.assertFalse(started(answer=False))
        self.docker.proxy = {"nuthouse.image": "id-akern-proxy:dev"}
        self.assertFalse(started())
        self.docker.proxy = {"nuthouse.image": "id-old"}
        del self.docker.images["akern-proxy:dev"]
        self.assertFalse(started())

    def test_published_port_reaches_the_container_without_a_network(self):
        with socket.create_server(("127.0.0.1", 0)) as free:
            port = free.getsockname()[1]
        piped, real = queue.Queue(), subprocess.Popen

        def start(command, **options):
            return piped.put(command) if command[0] == "docker" else real(command, **options)

        with patch("subprocess.Popen", start):
            call = self.launched("-p", f"{port}:6767", "agent:dev")
            socket.create_connection(("127.0.0.1", port)).close()
            pipe = piped.get(timeout=5)
        self.assertEqual(self.network(call), "none")
        self.assertEqual(pipe, ["docker", "exec", "-i", call[call.index("--name") + 1],
                                "/opt/nuthouse/bridge", "-", "localhost:6767"])

    def test_port_that_is_taken_stops_the_run_early(self):
        with socket.create_server(("127.0.0.1", 0)) as taken:
            self.assertEqual(self.nut("-p", str(taken.getsockname()[1]), "agent:dev"), 1)
        self.assertIn("-p OTHER:PORT", self.said.getvalue())
        self.assertFalse(self.docker.calls)

    def test_port_numbers(self):
        self.assertEqual(nut.ports("6767"), (6767, 6767))
        self.assertEqual(nut.ports("8000:6767"), (8000, 6767))
        for bad in ("", "x", "0", "65536", "1:", ":1:2", "0.0.0.0:1:2"):
            with self.assertRaises(ValueError):
                nut.ports(bad)

    def test_image_name_is_enough(self):
        full, short = self.launched("--net", "agent:dev", "ls"), None
        self.assertEqual(self.nut("--net", "agent:dev", "ls"), 7)
        self.assertEqual(self.docker.calls[-1], full)

    def test_changed_dockerfile_needs_approval(self):
        (self.root / ".nuthouse").mkdir()
        file = self.root / ".nuthouse/Dockerfile"
        file.write_text("FROM x")
        with patch("sys.stdin", io.StringIO("y\n")):  # not a terminal
            self.assertEqual(self.nut("run", "agent:dev"), 1)
        terminal = io.StringIO("n\ny\n")
        terminal.isatty = lambda: True
        with patch("sys.stdin", terminal):
            self.assertEqual(self.nut("run", "agent:dev"), 1)
            self.assertFalse([c for c in self.docker.calls if "nuthouse-project-" in str(c)])
            self.launched("agent:dev")
        self.launched("agent:dev")
        self.nut("net", "on")  # other settings keep the approval
        self.launched("agent:dev")
        file.write_text("FROM y")
        self.assertEqual(self.nut("run", "agent:dev"), 1)

    def test_points_out_an_older_private_workspace(self):
        self.launched("agent:dev")
        self.assertNotIn("older private workspace", self.said.getvalue())
        self.docker.volumes.add(f"nuthouse-{nut.Project(self.root).key}-workspace")
        self.launched("agent:dev")
        self.assertIn("older private workspace", self.said.getvalue())


    def on_colima(self, *folders, up=True):
        self.docker.up, self.docker.colima = up, []
        self.docker.lima = [dict(location=str(f), mountPoint=str(f), writable=True) for f in folders]
        self.docker.address = (f"unix://{self.home}/.colima/default/docker.sock" if up
                               else "unix:///var/run/docker.sock")

    def test_colima_already_shares_the_project(self):
        self.on_colima(self.root.parent)
        self.launched("agent:dev")
        self.assertFalse(self.docker.colima)

    def test_colima_shares_only_this_project_and_keeps_other_folders(self):
        self.on_colima("/other")
        self.docker.ps = f"{nut.PROXY}\tproxy"
        self.launched("agent:dev")
        self.assertEqual(self.docker.colima, [
            ["stop", "--profile", "default"],
            ["start", "--profile", "default", "--mount", "/other:w", "--mount", f"{self.root}:w"]])

    def test_colima_restart_needs_consent_when_it_stops_something(self):
        self.on_colima("/other")
        self.docker.ps = "busy\tagent:dev"
        self.assertEqual(self.nut("agent:dev"), 1)
        self.assertIn("busy", self.said.getvalue())
        self.assertFalse(self.docker.colima)

    def test_stopped_colima_is_started_with_its_folders(self):
        self.on_colima(self.root.parent, up=False)
        self.launched("agent:dev")
        self.assertEqual(self.docker.colima, [
            ["start", "--profile", "default", "--mount", f"{self.root.parent}:w"]])
        self.on_colima(up=False)
        self.nut("proxy", "status")
        self.assertEqual(self.docker.colima[0][-2:], ["--mount", "none"])

    def test_own_vm_needs_colima(self):
        self.assertEqual(self.nut("--vm", "agent:dev"), 1)
        self.assertIn("needs Colima", self.said.getvalue())

    def test_own_vm_leaves_the_shared_one_alone(self):
        self.on_colima("/other")
        with patch.object(nut.ProjectVM, "use") as use:
            use.return_value.__enter__.return_value = ["--mount", "model"]
            call = self.launched("--vm", "agent:dev")
        self.assertIn("model", call)
        self.assertNotIn(nut.SOCKETS, str(call))
        self.assertFalse(self.docker.colima)

    def test_colima_stands_in_for_docker_desktop_that_is_not_running(self):
        desktop = f"unix://{self.home}/.docker/run/docker.sock"
        self.on_colima(up=False)
        self.docker.address = desktop
        self.launched("agent:dev")
        self.assertEqual(self.docker.colima, [
            ["start", "--profile", "default", "--mount", f"{self.root}:w"]])
        self.assertIn("using Colima", self.said.getvalue())
        self.assertEqual(os.environ["DOCKER_HOST"], f"unix://{self.home}/.colima/default/docker.sock")

    def test_docker_address_set_for_the_shell_is_final(self):
        self.on_colima(up=False)
        for choice in (dict(DOCKER_HOST="unix:///somewhere.sock"), dict(DOCKER_CONTEXT="other")):
            with patch.dict(os.environ, choice):
                self.assertEqual(self.nut("agent:dev"), 1)
        self.assertFalse(self.docker.colima)

    def test_other_docker_is_left_alone(self):
        self.on_colima("/other")
        self.docker.address = "unix:///Users/me/.docker/run/docker.sock"
        self.launched("agent:dev")
        self.assertFalse(self.docker.colima)

    def test_missing_login_helper_is_explained(self):
        self.docker.fail = ('error getting credentials - err: exec: "docker-credential-desktop": '
                            'executable file not found in $PATH, out: ``')
        self.assertEqual(self.nut("other:dev"), 1)
        self.assertIn('entry for "desktop"', self.said.getvalue())
        self.docker.fail = "pull access denied"
        self.assertEqual(self.nut("other:dev"), 1)
        self.assertIn("pull access denied\ncould not get", self.said.getvalue())
        self.assertNotIn("login helper", self.said.getvalue())


if __name__ == "__main__":
    unittest.main()
