"""The live smoke script's safety rules. These tests never touch the network."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

import live_plan
from market_fixtures import RUNPOD_URL, VAST_URL, FakeRunPod, FakeVast, runpod_type, vast_row

CLORE_URL = "https://api.clore.ai/v1/marketplace"
LIUM_URL = "https://lium.io/api/public/v1/nodes"


@pytest.fixture(autouse=True)
def _outside_ci(monkeypatch, request):
    """Clear CI variables so each test checks one rule. The CI test sets its own."""
    for name in live_plan.CI_VARIABLES:
        monkeypatch.delenv(name, raising=False)


def test_refuses_to_write_inside_the_repository(repo_root: Path, capsys):
    for target in (repo_root / "out", repo_root / "cli" / "tests" / "out", repo_root):
        assert live_plan.cli([str(target)]) == 2
        assert not (repo_root / "out").exists()
    assert "refusing to write inside the repository" in capsys.readouterr().err


def test_refuses_a_path_that_reaches_into_the_repository_through_dots(repo_root: Path):
    sneaky = repo_root.parent / "elsewhere" / ".." / repo_root.name / "out"
    assert live_plan.cli([str(sneaky)]) == 2


@pytest.mark.parametrize("existing", ["results", "hidden", "subdirectory", "file"])
def test_refuses_used_output_paths_without_changing_them(tmp_path, monkeypatch, capsys, existing):
    output = tmp_path / "live"
    if existing == "file":
        output.write_bytes(b"keep this file\n")
    else:
        output.mkdir()
        if existing == "results":
            (output / "index.json").write_text('{"previous-model": {"complete": true}}\n')
            (output / "requests.log").write_text("previous request\n")
        elif existing == "hidden":
            (output / ".previous-run").write_bytes(b"keep this file\n")
        else:
            (output / "previous-run").mkdir()

    def snapshot():
        return {str(path.relative_to(tmp_path)): None if path.is_dir() else path.read_bytes()
                for path in tmp_path.rglob("*")}

    before = snapshot()
    monkeypatch.setattr(live_plan, "run", lambda *args: pytest.fail("used output path reached the live check"))
    assert live_plan.cli([str(output)]) == 2
    assert snapshot() == before
    assert "empty output directory" in capsys.readouterr().err


@pytest.mark.parametrize("already_exists", [False, True])
def test_allows_new_or_empty_output_directories(tmp_path, monkeypatch, already_exists):
    output = tmp_path / "live"
    if already_exists:
        output.mkdir()
    calls = []
    monkeypatch.setattr(live_plan, "run", lambda directory, hours: calls.append((directory, hours)) or 0)
    assert live_plan.cli([str(output)]) == 0
    assert calls == [(output, 1.0)]


def test_a_file_parent_is_a_usage_error_before_searches(tmp_path, monkeypatch, capsys):
    parent = tmp_path / "parent-file"
    parent.write_bytes(b"keep this file\n")
    monkeypatch.setattr(live_plan, "run", lambda *args: pytest.fail("unusable output path started searches"))
    assert live_plan.cli([str(parent / "reports")]) == 2
    assert parent.read_bytes() == b"keep this file\n"
    assert "cannot prepare output directory" in capsys.readouterr().err


@pytest.mark.parametrize("operation", ["iterdir", "mkdir"])
def test_output_setup_errors_stop_before_searches(tmp_path, monkeypatch, capsys, operation):
    output = tmp_path / "live"
    output.mkdir()
    original = getattr(Path, operation)

    def fail_for_output(path, *args, **kwargs):
        if path == output:
            raise PermissionError("output access denied")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, operation, fail_for_output)
    monkeypatch.setattr(live_plan, "run", lambda *args: pytest.fail("output setup failure started searches"))
    assert live_plan.cli([str(output)]) == 2
    assert "cannot prepare output directory" in capsys.readouterr().err


def test_refuses_to_run_in_ci(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("CI", "true")
    assert live_plan.cli([str(tmp_path / "out")]) == 2
    assert "never run in CI" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("hours", ["inf", "1e309", "nan", "-inf", "0", "-1"])
def test_invalid_hours_stop_before_creating_files_or_starting_searches(tmp_path, monkeypatch, capsys, hours):
    output = tmp_path / "live"
    monkeypatch.setattr(live_plan, "run", lambda *args: pytest.fail("invalid hours must stop before searches"))
    assert live_plan.cli([str(output), f"--hours={hours}"]) == 2
    assert not output.exists()
    assert "above zero" in capsys.readouterr().err


@pytest.mark.parametrize("hours", ["0.25", "24"])
def test_finite_positive_hours_reach_the_smoke_check(tmp_path, monkeypatch, hours):
    calls = []
    output = tmp_path / "live"
    monkeypatch.setattr(live_plan, "run", lambda directory, duration: calls.append((directory, duration)) or 0)
    assert live_plan.cli([str(output), f"--hours={hours}"]) == 0
    assert calls == [(output, float(hours))]


@pytest.mark.parametrize("catalog_case", ["empty", "invalid", "schema", "unreadable", "mixed"])
def test_catalog_problems_stop_before_marketplace_searches(tmp_path, monkeypatch, capsys, entry_files, catalog_case):
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    if catalog_case != "empty":
        content = b"\xff" if catalog_case == "unreadable" else b"{}\n" if catalog_case == "schema" else b"[]\n"
        (catalog / "broken.yaml").write_bytes(content)
    if catalog_case == "mixed":
        source = entry_files[0]
        (catalog / source.name).write_bytes(source.read_bytes())
    monkeypatch.setenv("ABLIT_CATALOG", str(catalog))
    monkeypatch.setattr(live_plan, "main", lambda *args, **kwargs: pytest.fail("invalid catalog started searches"))
    output = tmp_path / "live"
    assert live_plan.cli([str(output)]) == 1
    assert not (output / "requests.log").exists()
    assert not (output / "index.json").exists()
    message = capsys.readouterr().err
    expected = "catalog has no valid entries" if catalog_case == "empty" else "broken.yaml"
    assert expected in message


@pytest.fixture
def refuse_network():
    def refuse(request):
        pytest.fail("A refused request reached the network transport")
    return httpx.MockTransport(refuse)


def test_transport_allows_only_search_endpoints_and_plain_queries(tmp_path: Path, monkeypatch, refuse_network):
    transport = live_plan.ReadOnlyTransport(tmp_path / "requests.log")
    monkeypatch.setattr(transport, "_inner", refuse_network)
    client = httpx.Client(transport=transport)
    for method, url in (
        ("GET", VAST_URL), ("POST", "https://example.com/graphql"),
        ("POST", "https://console.vast.ai/api/v0/instances/"),
        ("POST", CLORE_URL), ("POST", LIUM_URL),
        ("GET", "https://api.clore.ai/v1/my_orders"), ("POST", "https://api.clore.ai/v1/create_order"),
        ("POST", "https://lium.io/api/executors/invented/rent"), ("DELETE", "https://lium.io/api/pods/invented"),
        ("GET", CLORE_URL.replace("https:", "http:")),
    ):
        with pytest.raises(RuntimeError, match="not an allowed search endpoint"):
            client.request(method, url, json={})
    with pytest.raises(RuntimeError, match="not a plain query"):
        client.post(RUNPOD_URL, json={"query": "mutation { podTerminate(input: {podId: \"x\"}) }"})
    with pytest.raises(RuntimeError, match="Authorization"):
        client.post(VAST_URL, json={}, headers={"Authorization": "Bearer invented-test-key"})


@pytest.mark.parametrize(("method", "url", "body"), [
    ("POST", VAST_URL, {}), ("POST", RUNPOD_URL, {"query": "query { gpuTypes { id } }"}),
    ("GET", CLORE_URL, None), ("GET", LIUM_URL, None),
])
def test_transport_sends_and_logs_each_anonymous_search(tmp_path, monkeypatch, method, url, body):
    log_path = tmp_path / "requests.log"
    transport = live_plan.ReadOnlyTransport(log_path)
    sent = []

    def respond(request):
        sent.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(transport, "_inner", httpx.MockTransport(respond))
    with httpx.Client(transport=transport) as client:
        assert client.request(method, url, json=body).status_code == 200
    assert len(sent) == transport.count == 1
    logged = json.loads(log_path.read_text())
    assert logged["method"] == method and logged["host"] == httpx.URL(url).host


@pytest.mark.parametrize(("url", "header"), [(CLORE_URL, "auth"), (LIUM_URL, "X-API-Key")])
def test_transport_rejects_provider_key_headers(tmp_path, monkeypatch, refuse_network, url, header):
    transport = live_plan.ReadOnlyTransport(tmp_path / "requests.log")
    monkeypatch.setattr(transport, "_inner", refuse_network)
    with httpx.Client(transport=transport) as client:
        with pytest.raises(RuntimeError, match="header in an anonymous run"):
            client.get(url, headers={header: "invented-test-key"})


def test_a_full_run_writes_one_file_per_entry_and_a_request_log(tmp_path: Path, monkeypatch, repo_root: Path):
    monkeypatch.setattr(live_plan, "MIN_SECONDS_BETWEEN_REQUESTS", 0.0)
    for name in ("VAST_API_KEY", "RUNPOD_API_KEY", "CLORE_API_KEY", "LIUM_API_KEY"):
        monkeypatch.setenv(name, "invented-test-key")  # must not be sent
    seen_headers = []

    def vast(request: httpx.Request):
        seen_headers.append(dict(request.headers))
        return FakeVast([vast_row(9600 + i, base=0.4 + i * 0.1, allocated=600) for i in range(3)])(request)

    router = respx.mock(assert_all_called=False)
    router.post(VAST_URL).mock(side_effect=vast)
    router.post(RUNPOD_URL).mock(side_effect=FakeRunPod([runpod_type("NVIDIA L40S", "L40S", 48, price=0.9)]))
    def public_feed(request):
        seen_headers.append(dict(request.headers))
        data = {"code": 0, "servers": []} if request.url.host == "api.clore.ai" else {"nodes": []}
        return httpx.Response(200, json=data)

    router.get(CLORE_URL).mock(side_effect=public_feed)
    router.get(LIUM_URL).mock(side_effect=public_feed)
    out = tmp_path / "live"
    with router:
        assert live_plan.cli([str(out)]) == 0
    files = sorted(p.name for p in out.glob("*.json"))
    assert "index.json" in files and "llama31-8b-abliterated-q4km.json" in files
    index = json.loads((out / "index.json").read_text())
    assert len(index) == 9
    assert all(row["complete"] for row in index.values())
    plan = json.loads((out / "llama31-8b-abliterated-q4km.json").read_text())
    assert plan["schema"] == 1
    assert {row["name"] for row in plan["backends"] if row["status"] == "ok"} == {"clore", "lium", "runpod", "vast"}
    log = [json.loads(line) for line in (out / "requests.log").read_text().splitlines()]
    assert {entry["host"] for entry in log} == {"console.vast.ai", "api.runpod.io", "api.clore.ai", "lium.io"}
    assert {entry["method"] for entry in log} == {"GET", "POST"}
    assert {entry["model"] for entry in log} == set(index)
    assert not any(key in headers for headers in seen_headers for key in ("authorization", "auth", "x-api-key"))


@pytest.mark.parametrize("code,text,complete", [
    (0, '{"complete": true}', True),
    (3, '{"complete": true}', True),
    (0, '{"complete": false}', False),
    (3, '{"complete": false}', False),
    (2, '', False),
    (0, 'invalid JSON', False),
])
def test_smoke_check_reports_incomplete_plans_and_finishes_saving_results(tmp_path, monkeypatch, capsys, code, text, complete):
    from types import SimpleNamespace

    entries = [SimpleNamespace(id="first-model"), SimpleNamespace(id="second-model")]
    monkeypatch.setattr(live_plan, "load_catalog", lambda: SimpleNamespace(entries=entries, problems={}))

    def plan(argv, **kwargs):
        assert kwargs["environ"] == {}
        if argv[1] == "first-model":
            print(text, end="")
            return code
        print('{"complete": true}')
        return 0

    monkeypatch.setattr(live_plan, "main", plan)
    output = tmp_path / "live"
    assert live_plan.cli([str(output)]) == (0 if complete else 1)
    index = json.loads((output / "index.json").read_text())
    assert index["first-model"] == {"exit_code": code, "bytes": len(text), "complete": complete}
    assert index["second-model"]["complete"] is True
    assert (output / "first-model.json").read_text() == text
    assert json.loads((output / "second-model.json").read_text())["complete"] is True
    assert f"{0 if complete else 1} incomplete or failed plans" in capsys.readouterr().err


def test_smoke_check_stops_on_interrupt_and_saves_partial_index(tmp_path, monkeypatch, capsys):
    entries = [SimpleNamespace(id="first-model"), SimpleNamespace(id="second-model")]
    calls = []
    monkeypatch.setattr(live_plan, "load_catalog", lambda: SimpleNamespace(entries=entries, problems={}))

    def plan(argv, **kwargs):
        calls.append(argv[1])
        assert kwargs["propagate_keyboard_interrupt"] is True
        print('{"partial": true}')
        raise KeyboardInterrupt

    monkeypatch.setattr(live_plan, "main", plan)
    output = tmp_path / "live"
    assert live_plan.cli([str(output)]) == 130
    assert calls == ["first-model"]
    index = json.loads((output / "index.json").read_text())
    assert index == {"first-model": {"exit_code": 130, "bytes": len('{"partial": true}\n'), "complete": False}}
    assert (output / "first-model.json").read_text() == '{"partial": true}\n'
    assert not (output / "second-model.json").exists()
    assert "first-model: interrupted" in capsys.readouterr().err


@pytest.mark.parametrize("outcome", ["complete", "incomplete", "catalog_error", "plan_error", "interrupted"])
def test_run_closes_its_http_client_on_success_and_failure(tmp_path, monkeypatch, outcome):
    clients = []
    client_class = httpx.Client

    def make_client(*args, **kwargs):
        client = client_class(*args, **kwargs)
        clients.append(client)
        return client

    def catalog():
        if outcome == "catalog_error":
            raise RuntimeError("catalog read failed")
        return SimpleNamespace(entries=[SimpleNamespace(id="test-model")], problems={})

    def plan(argv, **kwargs):
        assert not clients[0].is_closed
        if outcome == "plan_error":
            raise RuntimeError("plan failed")
        if outcome == "interrupted":
            raise KeyboardInterrupt
        print(json.dumps({"complete": outcome == "complete"}))
        return 0

    monkeypatch.setattr(live_plan.httpx, "Client", make_client)
    monkeypatch.setattr(live_plan, "load_catalog", catalog)
    monkeypatch.setattr(live_plan, "main", plan)
    if outcome == "interrupted":
        assert live_plan.run(tmp_path, 1.0) == 130
    elif outcome in ("catalog_error", "plan_error"):
        error = RuntimeError
        with pytest.raises(error):
            live_plan.run(tmp_path, 1.0)
    else:
        assert live_plan.run(tmp_path, 1.0) == (0 if outcome == "complete" else 1)
    assert len(clients) == 1
    assert clients[0].is_closed
