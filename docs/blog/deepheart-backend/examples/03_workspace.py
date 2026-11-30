from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory

from deepheart.runtime.workspace import Workspace

with TemporaryDirectory() as directory:
    root = Path(directory)
    repo = root / "shop"
    repo.mkdir()
    run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "fee.txt").write_bytes(b"600\n")
    run(["git", "add", "fee.txt"], cwd=repo, check=True)
    run(["git", "-c", "user.name=Demo", "-c", "user.email=demo@example.invalid",
         "commit", "-qm", "initial fee"], cwd=repo, check=True)

    work = Workspace.create(root / "workspaces", repo)
    (work.coder / "fee.txt").write_bytes(b"125\n")
    candidate = work.capture()

    with work.checkout(candidate) as testing:
        (testing / "fee.txt").write_bytes(b"999\n")
    with work.checkout(candidate) as reviewing:
        print("审查读到", (reviewing / "fee.txt").read_text().strip())

    patch = work.patch(candidate)
    run(["git", "apply", "--check", "-"], cwd=repo, input=patch, check=True)
    print("原仓库仍是", (repo / "fee.txt").read_text().strip())
    print("补丁可应用")
