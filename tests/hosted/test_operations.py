import io
import json
from datetime import UTC, datetime, timedelta

from jurisync.core import service
from jurisync.hosted import cli, operations
from jurisync.hosted.access import CertificateInfo


def test_metrics_groups_only_selected_calls_and_distinguishes_missing_measurements(monkeypatch):
    event = {
        "event": "call",
        "tenant": "office-a",
        "tool": "example_read",
        "portal": "court",
        "ok": True,
        "duration_ms": 20,
        "message": "private",
    }
    lines = [
        "invalid",
        json.dumps(event),
        json.dumps(dict(event, tenant="other")),
        json.dumps(
            dict(
                event,
                duration_ms=200,
                ok=False,
                portal_requests=4,
                session_cache_hits=1,
                session_cache_misses=3,
                http_redirects=2,
                logins=1,
                session_retries=1,
            )
        ),
        json.dumps(dict(event, portal_requests=0, source="cache")),
    ]
    monkeypatch.setattr("sys.stdin", io.StringIO("\n".join(lines)))
    output = []
    cli.main(["metrics", "--tenant", "office-a"], say=output.append)
    assert "private" not in output[0]
    (group,) = json.loads(output[0])
    assert (group["calls"], group["measured_calls"], group["errors"]) == (3, 2, 1)
    assert (group["p95_ms"], group["mean_ms"], group["requests_per_call"]) == (200, 80, 2)
    assert (group["cached"], group["session_hit_rate"], group["http_redirects"]) == (1, 0.25, 2)


def test_alerts_omit_holder_and_credential_data():
    def cert(days):
        date = datetime.now(UTC) + timedelta(days=days)
        return CertificateInfo("Private", date.strftime("%d/%m/%Y"), days < 0)

    data = operations.office_alerts(
        [("one", cert(14)), ("two", cert(-1)), ("three", cert(60)), ("four", None)],
        [{"portal": "court", "refusals": 2, "secret": "Private"}],
    )
    assert [row["status"] for row in data] == ["expiring", "expired", "unreadable", "refusal_recorded"]
    assert "Private" not in json.dumps(data)


def test_redirects_do_not_double_count_explicit_reports():
    meter = service.Usage()
    token = service.usage.set(meter)
    try:
        service.count_request(200, transport=True, redirects=2)
        service.count_request(200)
        assert meter.fields()["portal_requests"] == 3
        assert meter.fields()["http_redirects"] == 2
    finally:
        service.usage.reset(token)
