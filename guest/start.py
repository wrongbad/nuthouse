"""Runs as the unprivileged dev user, entirely inside the guest."""
import json
import os
from pathlib import Path
import shutil
import tarfile

workspace = Path.home() / "workspace"
with tarfile.open("/dev/vdb", "r|") as request:
    argv = json.load(request.extractfile(request.next()))
    if not workspace.exists():
        staging = Path.home() / ".import"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir()
        entry = request.next()
        if not entry or entry.name != "source.tar":
            raise RuntimeError("missing initial source snapshot")
        with tarfile.open(fileobj=request.extractfile(entry), mode="r|") as source:
            source.extractall(staging, filter="data")
        staging.rename(workspace)
os.chdir(workspace)
os.execvp(argv[0], argv)
