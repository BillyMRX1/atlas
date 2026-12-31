"""The recipes in docs/providers.md, against stand-ins that answer only the paths which the real servers document."""
import http.server
import re
import threading
from pathlib import Path

import pytest
import yaml

from atlas_core import config, resolver

DOC = (Path(__file__).resolve().parents[1] / "docs/providers.md").read_text()
ANSWERS = {"llama.cpp `llama-server`": {"/health", "/v1/models"}, "Ollama": {"/api/version", "/v1/models"}, "LM Studio": {"/v1/models"},
           "another OpenAI-compatible server": {"/v1/models"}}


@pytest.fixture
def serve():
    servers = []

    def start(paths):
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path in paths else 404)
                self.end_headers()
                self.wfile.write(b'{"data": [{"id": "m"}]}')

            def log_message(self, *a):
                pass
        s = http.server.HTTPServer(("127.0.0.1", 0), H)
        servers.append(s)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        return s.server_port
    yield start
    for s in servers:
        s.shutdown()
        s.server_close()


@pytest.mark.parametrize("name", ANSWERS)
def test_the_documented_recipe_finds_the_server(atlas_env, serve, name):
    row = next(x for x in DOC.splitlines() if x.strip().startswith(f"| {name} |"))
    health = m[1] if (m := re.search(r"\| `(/[^`]*)` \|$", row)) else None
    entry = {"harness": "pi", "executor": "pi", "locality": "local", "auth": "local", "isolation": "kernel_sandbox", "delegation_authorized": True,
             "endpoint": f"http://127.0.0.1:{serve(ANSWERS[name])}/v1", "models": [{"id": "m"}], **({"health_path": health} if health else {})}
    f = atlas_env.config / "providers.yaml"
    f.write_text(yaml.safe_dump({"schema_version": 1, "providers": {"mine": entry}}))
    prov = config.providers(atlas_env)["mine"]
    assert resolver.probe_provider(prov)["healthy"] is True
    entry["endpoint"] = f"http://127.0.0.1:{serve(set())}/v1"
    assert resolver.probe_provider(entry)["healthy"] is False
