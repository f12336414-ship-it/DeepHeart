from pathlib import Path
from tempfile import TemporaryDirectory

from starlette.testclient import TestClient

from deepheart.channels import LocalChannels
from deepheart.entrypoints.web import create_app

with TemporaryDirectory() as directory:
    state = Path(directory) / "state"
    channels = LocalChannels(state)
    with TestClient(create_app(state)) as http:
        payload = {"task_id": "shipping-note", "request": "解释自提柜运费规则"}
        submitted = http.post("/api/v1/tasks/readonly", json=payload)
        assert submitted.status_code == 201, submitted.text

        fetched = http.get("/api/v1/tasks/shipping-note")
        assert fetched.status_code == 200, fetched.text
        print("HTTP", submitted.status_code, fetched.json()["status"])
        print("Python", channels.status("shipping-note").status)

        changed = {**payload, "request": "改为解释送货上门"}
        conflict = http.post("/api/v1/tasks/readonly", json=changed)
        print("更换要求后", conflict.status_code)
        assert conflict.status_code == 409, conflict.text
