import json
import shlex
from configparser import ConfigParser
from pathlib import Path

import pytest

from deepheart.entrypoints import cli
from deepheart.runtime.sandbox import ToolBlockedError


@pytest.mark.parametrize("failure", [False, True])
def test_preflight_reports_shared_isolation_without_loading_task_or_model_state(tmp_path, monkeypatch, capsys, failure):
    bwrap = tmp_path / "configured-bwrap"
    state = tmp_path / "deepheart-state"
    monkeypatch.setenv("DEEPHEART_BWRAP_BIN", str(bwrap))
    monkeypatch.setenv("DEEPHEART_MODEL_ROUTER_CONFIG", str(tmp_path / "unavailable-model-config.json"))
    monkeypatch.delenv("DEEPHEART_MODEL_API_KEY", raising=False)

    def unexpected(*args, **kwargs):
        pytest.fail("Deployment preflight does not initialize task state or model clients")

    def preflight(sandbox, *, model_capability=False):
        assert sandbox.bwrap == bwrap and model_capability is False
        if failure:
            raise ToolBlockedError("required Linux executable is unavailable: /usr/bin/systemd-run")

    monkeypatch.setattr(cli, "SQLiteRuntimeStores", unexpected)
    monkeypatch.setattr(cli, "RelayEngine", unexpected)
    monkeypatch.setattr(cli, "LocalChannels", unexpected)
    monkeypatch.setattr(cli.LinuxSandbox, "preflight", preflight)
    assert cli.main(["--state-dir", str(state), "preflight"], runner_factory=unexpected,
                    assistant_model_factory=unexpected) == int(failure)
    output = capsys.readouterr()
    assert not state.exists()
    if failure:
        assert not output.out
        assert output.err == "deepheart: required Linux executable is unavailable: /usr/bin/systemd-run\n"
    else:
        assert not output.err
        assert json.loads(output.out) == {"status": "ok", "bubblewrap": str(bwrap), "cgroup": "v2"}


def test_deployed_worker_only_starts_after_the_shared_preflight():
    parser = ConfigParser(interpolation=None)
    unit = Path(__file__).resolve().parents[1] / "deploy" / "systemd" / "deepheart-worker@.service"
    with unit.open(encoding="utf-8") as file:
        parser.read_file(file)
    service = parser["Service"]
    executable, *_ = shlex.split(service["ExecStart"])
    assert shlex.split(service["ExecCondition"]) == [executable, "preflight"]
    assert service["Restart"] == "on-failure"
