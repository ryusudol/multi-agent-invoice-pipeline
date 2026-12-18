"""The FastAPI layer: runs in the background worker, polling, review, metrics. Agents replay scripted outputs."""

import io
import threading
from collections import Counter

import pytest
from fastapi.testclient import TestClient

import api.app as app_module
from api.app import app
from invoice_agent import config, db
from invoice_agent.ingestion.loader import invoice_files

from .scripted import ScriptedModels, load_fixture

INVOICES = config.ROOT / "data" / "invoices"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "UPLOAD_DIR", tmp_path / "uploads")
    with ScriptedModels().active() as models, TestClient(app) as client:
        client.models = models  # type: ignore[attr-defined]
        yield client
        app.state.worker.wait()  # finish background runs before tmp_db goes away


def run_sample(client, name: str, folder: str = "invoices") -> dict:
    client.models.load(load_fixture(name))
    started = client.post("/api/runs", data={"sample": f"{folder}/{name}"})
    assert started.status_code == 202, started.text
    app.state.worker.wait()
    return client.get(f"/api/invoices/{started.json()['id']}").json()


def test_samples_list_every_invoice(client):
    ids = [s["id"] for s in client.get("/api/samples").json()]
    assert "invoices/invoice_1001.txt" in ids and "invoices_extra/invoice_2001.txt" in ids
    assert len(ids) == 21


def test_review_from_the_dashboard_pays_what_is_due(client):
    first = run_sample(client, "invoice_1004.json")
    assert first["status"] == "paid"
    revised = run_sample(client, "invoice_1004_revised.json")
    assert revised["status"] == "needs_review"
    assert (revised["total_cents"], revised["due_on_approval_cents"]) == (594000, 405000)
    assert revised["headline"].startswith("Revision of INV-1004")

    paid = client.post(f"/api/invoices/{revised['id']}/review", json={"decision": "approve", "comment": "PO amended"})
    assert paid.status_code == 200, paid.text
    body = paid.json()
    assert body["status"] == "paid"
    assert body["state"]["payment"]["amount_cents"] == 405000
    assert body["state"]["decision"]["review"]["comment"] == "PO amended"
    assert [e["type"] for e in body["events"]][-1] == "run_finished"

    again = client.post(f"/api/invoices/{revised['id']}/review", json={"decision": "approve"})
    assert again.status_code == 409


def test_progress_list_and_metrics(client):
    rush = run_sample(client, "invoice_1010.txt")
    run_sample(client, "invoice_1011.pdf")
    run_sample(client, "invoice_1011.txt")
    run_sample(client, "invoice_1016.json")

    progress = client.get(f"/api/runs/{rush['id']}").json()
    assert (progress["status"], progress["stage"]) == ("needs_review", "needs_review")
    assert [r["file"] for r in client.get("/api/invoices").json()] == [
        "invoice_1016.json", "invoice_1011.txt", "invoice_1011.pdf", "invoice_1010.txt",
    ]  # fmt: skip
    assert [r["id"] for r in client.get("/api/invoices", params={"status": "needs_review"}).json()] == [rush["id"]]

    processed = [s["name"] for s in client.get("/api/samples").json() if s["processed"]]
    assert processed == ["invoice_1010.txt", "invoice_1011.pdf", "invoice_1011.txt", "invoice_1016.json"]

    m = client.get("/api/metrics").json()
    assert [r["file"] for r in m["runs"]] == ["invoice_1010.txt", "invoice_1011.pdf", "invoice_1011.txt", "invoice_1016.json"]
    assert [f["code"] for f in m["runs"][3]["findings"]] == ["unknown_item"]


def flow_ends(flow: list[dict]) -> Counter:
    """Invoices per final step; every path starts at received."""
    ends: Counter = Counter()
    for path in flow:
        assert path["steps"][0] == "received"
        ends[path["steps"][-1]] += path["value"]
    return ends


def test_flow_ends_where_the_invoices_did(client):
    for path in invoice_files(INVOICES):
        run_sample(client, path.name)
    statuses = Counter(r["status"] for r in client.get("/api/invoices").json())

    ends = flow_ends(client.get("/api/metrics").json()["flow"])
    assert ends == statuses and ends.total() == 20

    waiting = next(r for r in client.get("/api/invoices").json() if r["status"] == "needs_review")
    client.post(f"/api/invoices/{waiting['id']}/review", json={"decision": "approve"})
    after = flow_ends(client.get("/api/metrics").json()["flow"])
    assert (after["paid"], after["needs_review"]) == (ends["paid"] + 1, ends["needs_review"] - 1)

    runs = client.get("/api/metrics").json()["runs"]
    assert [r["file"] for r in runs] == sorted(r["file"] for r in runs)
    unknown = next(r for r in runs if r["file"] == "invoice_1008.txt")["findings"]
    assert [f["severity"] for f in unknown if f["code"] == "unknown_item"] == ["error", "error"]


def test_upload_runs_the_file(client):
    client.models.load(load_fixture("invoice_1001.txt"))
    content = (INVOICES / "invoice_1001.txt").read_bytes()
    started = client.post("/api/runs", files={"file": ("invoice_1001.txt", io.BytesIO(content), "text/plain")})
    assert started.status_code == 202, started.text
    app.state.worker.wait()
    done = client.get(f"/api/invoices/{started.json()['id']}").json()
    assert (done["status"], done["state"]["payment"]["amount_cents"]) == ("paid", 500000)


@pytest.mark.parametrize(
    ("kwargs", "status"),
    [
        ({"data": {"sample": "../../README.md"}}, 404),
        ({"files": {"file": ("notes.exe", io.BytesIO(b"x"), "application/octet-stream")}}, 415),
        ({}, 422),
    ],
)
def test_bad_run_requests(client, kwargs, status):
    assert client.post("/api/runs", **kwargs).status_code == status


def test_unknown_invoice_is_404(client):
    assert client.get("/api/invoices/99").status_code == 404
    assert client.post("/api/invoices/99/review", json={"decision": "approve"}).status_code == 404


def test_stopping_the_server_fails_queued_runs(monkeypatch):
    """Ctrl-C on serve finishes the run in flight and does not work through the rest of the queue."""
    started, release = threading.Event(), threading.Event()

    def slow_run(path, on_event=None, run_id=None):
        started.set()
        release.wait(5)
        db.update_run(run_id, status="paid", stage="paid")

    monkeypatch.setattr(app_module, "run_pipeline", slow_run)
    with TestClient(app) as client:
        ids = [client.post("/api/runs", data={"sample": "invoices/invoice_1001.txt"}).json()["id"] for _ in range(3)]
        assert started.wait(5)
        assert client.get(f"/api/runs/{ids[2]}").json()["stage"] == "queued"
        threading.Timer(0.2, release.set).start()
    rows = [db.get_run(run_id) for run_id in ids]
    assert [r["status"] for r in rows] == ["paid", "failed", "failed"]
    assert rows[1]["error"] == "The server stopped before this run started"


def test_startup_fails_runs_a_killed_server_left_queued():
    """kill -9 skips Worker.stop(), and queued runs have no events for stale recovery to see."""
    run_id = db.create_run(str(INVOICES / "invoice_1001.txt"), "2026-01-01T00:00:00.000+00:00")
    with TestClient(app) as client:
        body = client.get(f"/api/runs/{run_id}").json()
    assert (body["status"], body["stage"]) == ("failed", "failed")
    assert db.get_run(run_id)["error"] == "The server stopped before this run started"


def test_superseded_version_shows_why_it_cannot_be_approved(client):
    first = run_sample(client, "invoice_1004.json")
    assert first["superseded_by"] is None
    older = run_sample(client, "invoice_1010.txt")
    assert older["status"] == "needs_review" and older["superseded_by"] is None
    # The same 1010 text re-sent as a revision without shipping, through an upload.
    revised = client.models  # type: ignore[attr-defined]
    fixture = load_fixture("invoice_1010.txt")
    fixture["intake"] = [{**fixture["intake"][-1], "stated_shipping": None, "stated_total": 7035.0}]
    revised.load(fixture)
    text = (INVOICES / "invoice_1010.txt").read_text()
    text = text.replace("                               Shipping:       $150.00\n", "").replace("$7,185.00", "$7,035.00")
    started = client.post("/api/runs", files={"file": ("invoice_1010_r1.txt", text.encode())})
    app.state.worker.wait()
    newer_id = started.json()["id"]
    detail = client.get(f"/api/invoices/{older['id']}").json()
    assert detail["superseded_by"] == {"run_id": newer_id, "file": "invoice_1010_r1.txt", "status": "needs_review"}
    refused = client.post(f"/api/invoices/{older['id']}/review", json={"decision": "approve"})
    assert refused.status_code == 409 and "can only be rejected" in refused.json()["detail"]
