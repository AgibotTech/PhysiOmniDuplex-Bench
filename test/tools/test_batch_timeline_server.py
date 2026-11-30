import hashlib
import http.client
import json
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from tools.batch_timeline import bundle, server
from test.tools.test_batch_timeline_model import _fdb_tree, _perception_tree


def _serve(tmp_path):
    class TestHandler(server.Handler):
        output_root = tmp_path
        proxy_dir = tmp_path / "_batch_timeline_proxy"
        proxy_enabled = False

        def log_message(self, _fmt, *_args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread


@pytest.fixture
def timeline_server(tmp_path):
    _run, case, _metrics = _fdb_tree(tmp_path)
    (case / "input.mp4").write_bytes(b"0123456789")
    httpd, thread = _serve(tmp_path)
    try:
        yield httpd, case
    finally:
        httpd.shutdown()
        thread.join()
        httpd.server_close()


@pytest.fixture
def perception_timeline_server(tmp_path):
    run_dir, case, *_ = _perception_tree(tmp_path)
    httpd, thread = _serve(tmp_path)
    try:
        yield httpd, run_dir, case
    finally:
        httpd.shutdown()
        thread.join()
        httpd.server_close()


def _request(httpd, method, path, headers=None):
    connection = http.client.HTTPConnection("127.0.0.1", httpd.server_address[1])
    connection.request(method, path, headers=headers or {})
    response = connection.getresponse()
    body = response.read()
    headers = dict(response.getheaders())
    connection.close()
    return response.status, headers, body


def _digest_tree(root):
    return {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in Path(root).rglob("*") if path.is_file()}


def test_catalog_cases_and_case_api(timeline_server):
    httpd, _case = timeline_server
    status, headers, body = _request(httpd, "GET", "/api/catalog")
    assert status == 200 and headers["Cache-Control"] == "no-store"
    assert json.loads(body)["schema_version"] == "1.0"

    status, _headers, body = _request(httpd, "GET", "/api/cases?batch=batch_a&run=odd_name")
    assert status == 200
    assert json.loads(body)["subsets"][0]["cases"][0]["case_id"] == "c1"

    status, _headers, body = _request(
        httpd, "GET", "/api/case?batch=batch_a&run=odd_name&subset=demo&case=c1")
    payload = json.loads(body)
    assert status == 200 and payload["adapter"]["id"] == "full_duplex_bench"
    assert payload["media"]["output_audio"]["endpoint"].endswith("/output_audio")


def test_perception_catalog_cases_and_case_api(perception_timeline_server):
    httpd, run_dir, _case = perception_timeline_server
    status, _headers, body = _request(httpd, "GET", "/api/catalog")
    runs = {row["id"]: row for row in json.loads(body)["batches"][0]["runs"]}
    assert runs[run_dir.name]["adapter"] == {"id": "perception_bench", "version": "1",
                                             "supported": True}

    status, _headers, body = _request(
        httpd, "GET", f"/api/cases?batch=batch_a&run={run_dir.name}")
    assert status == 200
    assert json.loads(body)["subsets"][0]["cases"][0]["case_id"] == "dq_001"

    status, _headers, body = _request(
        httpd, "GET", f"/api/case?batch=batch_a&run={run_dir.name}&subset=dq&case=dq_001")
    payload = json.loads(body)
    assert status == 200 and payload["adapter"]["id"] == "perception_bench"
    assert [lane["id"] for lane in payload["lanes"]] == [
        "ground_truth.turns", "model.speaker_reports", "model.speech"]
    assert payload["media"]["output_audio"]["available"] is False


def test_media_get_head_and_ranges(timeline_server):
    httpd, _case = timeline_server
    path = "/media/batch_a/odd_name/demo/c1/input_video"
    status, headers, body = _request(httpd, "GET", path)
    assert (status, body, headers["Accept-Ranges"]) == (200, b"0123456789", "bytes")

    status, headers, body = _request(httpd, "HEAD", path)
    assert status == 200 and body == b"" and headers["Content-Length"] == "10"

    for value, expected, content_range in [
        ("bytes=0-3", b"0123", "bytes 0-3/10"),
        ("bytes=4-", b"456789", "bytes 4-9/10"),
        ("bytes=-4", b"6789", "bytes 6-9/10"),
    ]:
        status, headers, body = _request(httpd, "GET", path, {"Range": value})
        assert status == 206 and body == expected and headers["Content-Range"] == content_range


@pytest.mark.parametrize("value", ["bytes=99-", "bytes=7-4", "bytes=x-y", "bytes=0-1,3-4", "bytes=-0"])
def test_invalid_ranges_return_416(timeline_server, value):
    httpd, _case = timeline_server
    status, headers, body = _request(
        httpd, "GET", "/media/batch_a/odd_name/demo/c1/input_video", {"Range": value})
    assert status == 416 and body == b"" and headers["Content-Range"] == "bytes */10"


def test_path_roles_queries_and_write_methods_are_restricted(timeline_server):
    httpd, _case = timeline_server
    for path in [
        "/media/batch_a/odd_name/demo/c1/run.json",
        "/media/batch_a/odd_name/demo/%2e%2e/input_video",
        "/api/case?batch=..&run=odd_name&subset=demo&case=c1",
    ]:
        status, _headers, _body = _request(httpd, "GET", path)
        assert status in (400, 404)
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        status, headers, _body = _request(httpd, method, "/api/catalog")
        assert status == 405 and headers["Allow"] == "GET, HEAD"


def test_api_requests_leave_fixture_tree_unchanged(timeline_server):
    httpd, case = timeline_server
    before = _digest_tree(case.parents[3])
    _request(httpd, "GET", "/api/catalog")
    _request(httpd, "GET", "/api/case?batch=batch_a&run=odd_name&subset=demo&case=c1")
    _request(httpd, "GET", "/media/batch_a/odd_name/demo/c1/input_video", {"Range": "bytes=0-2"})
    assert _digest_tree(case.parents[3]) == before


def test_html_is_self_contained_read_only_and_uses_view_model_contract():
    html = server.INDEX_HTML.read_text(encoding="utf-8")
    assert "https://" not in html and "http://" not in html
    assert 'id="outputAudio"' in html
    assert "schema_version" in html and ".lanes" in html and ".items" in html
    assert "clock_domains" in html and "warnings" in html and "provenance" in html
    assert "location.hash" in html and "requestAnimationFrame" in html
    assert 'method:"POST"' not in html and "/api/save" not in html
    assert "window_detail" not in html, "页面不应读取底层 metrics 字段"


def test_proxy_state_reports_cached_pending_and_failed(tmp_path, monkeypatch):
    source = tmp_path / "input.mp4"
    source.write_bytes(b"0123456789")
    proxy_dir = tmp_path / "proxy"

    assert server.proxy_state(source, proxy_dir) == "idle"

    target = server.proxy_target(source, proxy_dir)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"proxy")
    assert server.proxy_state(source, proxy_dir) == "ready"

    target.unlink()
    monkeypatch.setattr(server, "_proxy_jobs", {})
    job = server._proxy_job(target)
    job["thread"] = type("T", (), {"is_alive": lambda self: True})()
    assert server.proxy_state(source, proxy_dir) == "pending"

    job["thread"] = None
    job["error"] = "ffmpeg 失败"
    assert server.proxy_state(source, proxy_dir) == "failed"


def test_proxy_state_endpoint_and_warm_callback(timeline_server):
    httpd, case = timeline_server
    (case / "input.mp4").write_bytes(b"0123456789")
    query = "batch=batch_a&run=odd_name&subset=demo&case=c1"
    _status, _headers, body = _request(httpd, "GET", f"/api/proxy?{query}")
    # 测试夹具用 --no-proxy 形态，状态必须是 disabled 而不是假装 ready
    assert json.loads(body)["state"] == "disabled"

    warmed = []
    payload = bundle.case_bundle(
        httpd.RequestHandlerClass.output_root, "batch_a", "odd_name", "demo", "c1",
        probe=lambda _path: {"codec": "hevc", "duration_s": 1.0},
        state=lambda _path: "idle")
    # 只有浏览器确认解不了才转码：/api/case 不允许自己起预热
    assert payload["media"]["input_video"]["proxy_state"] == "idle"

    payload = bundle.case_bundle(
        httpd.RequestHandlerClass.output_root, "batch_a", "odd_name", "demo", "c1",
        probe=lambda _path: {"codec": "h264", "duration_s": 1.0},
        state=lambda _path: "idle")
    assert payload["media"]["input_video"]["proxy_state"] == "not_needed"
    assert warmed == []
