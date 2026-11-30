# 03 · 哪一版代码通过了测试？

假设自提柜原来收 600 分，现在要改成 125 分。编码助手把 125 写进文件，测试程序读到了 125。正好这时，另一个步骤又把文件改成了 999。审查者打开文件，到底应该看哪个数？

DeepHeart 给每份候选代码拍一张 Git “快照”。这里的快照是 Git 保存的文件树，里面记着文件名和内容的对应关系。拿到这棵树的编号，之后就能取回那个时刻的全部文件。

## 让测试亲手把文件改坏一次

这个实验会在临时目录创建一个只有 `fee.txt` 的 Git 仓库。先运行，再看中间的两个 `with`。[完整脚本](examples/03_workspace.py)

```bash
uv run --locked python docs/blog/deepheart-backend/examples/03_workspace.py
```

```python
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
```

输出是 `审查读到 125`、`原仓库仍是 600`、`补丁可应用`。第一次 `checkout` 里的 999 只写在测试副本。第二次从同一棵树取文件，读回的仍然是 125。最后的 `git apply --check` 验证补丁能应用到原始版本。`--check` 让 Git 做完检查就停下。

## 三个名字别混在一起

| 在哪里看到它 | 它标识什么 |
| --- | --- |
| `base_commit` | 接单时锁定的起始提交。源仓库里尚未提交的修改不在其中 |
| `candidate` / `tree` | 这次准备送测和送审的整套文件内容 |
| `candidate.patch` | 从起点变成候选版本需要改哪些行，方便人看，也方便 Git 应用 |

这里手动改数字，是为了单独观察文件流转。接入编码工具后，助手在 `work.coder` 中编辑，后面的固定版本、取副本和生成补丁仍由后端处理。即使两次测试间隔几分钟，审查意见也能准确落在某一版上。[工作区实现](../../../src/deepheart/runtime/workspace.py) · [对应回归用例](../../../tests/test_workspace.py)

[下一篇 · 审查打回，代码怎样改到通过？](04-review.md) · [系列目录](README.md)
