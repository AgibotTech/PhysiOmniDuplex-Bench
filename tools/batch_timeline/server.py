"""只读批次时间轴浏览器：稳定 API、媒体 Range 与可选 H.264 代理。"""

import argparse
import hashlib
import json
import mimetypes
import re
import subprocess
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tools.batch_timeline import bundle  # noqa: E402

INDEX_HTML = Path(__file__).with_name("index.html")
CHUNK = 1 << 20
_probe_cache = {}
_proxy_jobs = {}
_proxy_guard = threading.Lock()
# 快速翻看 case 会接连触发多个预热；并发转码抢 CPU 反而让每个都变慢。
_proxy_slots = threading.BoundedSemaphore(2)
_RANGE = re.compile(r"bytes=(\d*)-(\d*)$")


def _fps(rate):
    numerator, _, denominator = (rate or "").partition("/")
    try:
        return round(float(numerator) / float(denominator or 1), 3) or None
    except (ValueError, ZeroDivisionError):
        return None


def probe(path):
    """读取媒体元信息；ffprobe 失败时返回可降级的空值。"""
    path = Path(path)
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if key in _probe_cache:
        return _probe_cache[key]
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type,codec_name,codec_tag_string,width,height,r_frame_rate:format=duration",
             "-of", "json", str(path)], capture_output=True, text=True, check=False)
        payload = json.loads(result.stdout or "{}") if result.returncode == 0 else {}
    except (OSError, ValueError):
        payload = {}
    video = next((item for item in payload.get("streams") or []
                  if item.get("codec_type") == "video"), {})
    try:
        duration = float((payload.get("format") or {}).get("duration") or 0) or None
    except (TypeError, ValueError):
        duration = None
    value = {"duration_s": duration, "codec": video.get("codec_name"),
             "tag": video.get("codec_tag_string"), "width": video.get("width"),
             "height": video.get("height"), "fps": _fps(video.get("r_frame_rate"))}
    _probe_cache[key] = value
    return value


def proxy_target(path, proxy_dir):
    """代理文件名只取决于源路径、mtime 和大小，同一源文件恒等。"""
    path = Path(path)
    stat = path.stat()
    digest = hashlib.sha256(
        f"{path.resolve()}|{stat.st_mtime_ns}|{stat.st_size}".encode()).hexdigest()[:20]
    return Path(proxy_dir) / f"{digest}.mp4"


def _proxy_job(target):
    with _proxy_guard:
        return _proxy_jobs.setdefault(str(target), {
            "lock": threading.Lock(), "thread": None, "error": None})


def _encode(source, target):
    """HEVC 解码是这个转码的主要开销，能借到硬解就借；借不到退回软解。"""
    base = ["ffmpeg", "-y", "-loglevel", "error"]
    tail = ["-i", str(source), "-vf", "scale=-2:'min(720,ih)'",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(target)]
    for extra in (["-hwaccel", "auto"], []):
        try:
            subprocess.run(base + extra + tail, check=True)
            return
        except subprocess.CalledProcessError:
            if not extra:
                raise
            target.unlink(missing_ok=True)


def proxy_file(path, proxy_dir):
    """按源路径、mtime 和大小缓存 H.264 代理，临时文件成功后原子发布。"""
    path, proxy_dir = Path(path), Path(proxy_dir)
    target = proxy_target(path, proxy_dir)
    job = _proxy_job(target)
    with job["lock"]:
        if target.is_file():
            job["error"] = None
            return target
        proxy_dir.mkdir(parents=True, exist_ok=True)
        temporary = proxy_dir / f".{target.stem}.{threading.get_ident()}.part.mp4"
        with _proxy_slots:
            try:
                _encode(path, temporary)
                temporary.replace(target)
                job["error"] = None
            except (OSError, subprocess.SubprocessError) as error:
                job["error"] = str(error)
                raise
            finally:
                temporary.unlink(missing_ok=True)
    return target


def warm_proxy(path, proxy_dir):
    """后台预热代理：转码要十几秒，页面不该等首个字节时才发起。"""
    path, proxy_dir = Path(path), Path(proxy_dir)
    target = proxy_target(path, proxy_dir)
    if target.is_file():
        return
    job = _proxy_job(target)
    with job["lock"]:
        if target.is_file() or (job["thread"] and job["thread"].is_alive()):
            return
        job["error"] = None
        job["thread"] = threading.Thread(target=_warm_worker, args=(path, proxy_dir), daemon=True)
        job["thread"].start()


def _warm_worker(path, proxy_dir):
    try:
        proxy_file(path, proxy_dir)
    except (OSError, subprocess.SubprocessError):
        pass


def proxy_state(path, proxy_dir):
    """ready / pending / failed / idle；页面据此决定是否先只放音频。"""
    target = proxy_target(path, proxy_dir)
    if target.is_file():
        return "ready"
    job = _proxy_job(target)
    if job["thread"] and job["thread"].is_alive():
        return "pending"
    return "failed" if job["error"] else "idle"


def parse_range(header, size):
    """解析一个 byte range。无 Range 返回 None，非法或多段抛 ValueError。"""
    if header is None:
        return None
    match = _RANGE.fullmatch(header.strip())
    if not match or "," in header or size <= 0:
        raise ValueError("非法 Range")
    first, last = match.groups()
    if not first and not last:
        raise ValueError("空 Range")
    if first:
        start = int(first)
        end = int(last) if last else size - 1
        if start >= size or end < start:
            raise ValueError("Range 越界")
        end = min(end, size - 1)
    else:
        length = int(last)
        if length <= 0:
            raise ValueError("非法后缀 Range")
        start, end = max(0, size - length), size - 1
    return start, end


class Handler(BaseHTTPRequestHandler):
    output_root = ROOT / "output"
    proxy_dir = ROOT / "output" / "_batch_timeline_proxy"
    proxy_enabled = True

    def log_message(self, fmt, *args):
        if not self.path.startswith(("/media/", "/proxy/")):
            sys.stderr.write("%s %s\n" % (self.log_date_time_string(), fmt % args))

    def do_GET(self):
        self._route(head=False)

    def do_HEAD(self):
        self._route(head=True)

    def do_POST(self):
        self._method_not_allowed()

    do_PUT = do_POST
    do_PATCH = do_POST
    do_DELETE = do_POST

    def _route(self, *, head):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        try:
            if url.path in ("/", "/index.html"):
                return self._send_bytes(INDEX_HTML.read_bytes(), "text/html; charset=utf-8", head=head)
            if url.path == "/api/catalog":
                return self._send_json(bundle.catalog(self.output_root), head=head)
            if url.path == "/api/cases":
                return self._send_json(bundle.list_cases(
                    self.output_root, self._one(query, "batch"), self._one(query, "run")), head=head)
            if url.path == "/api/case":
                value = bundle.case_bundle(
                    self.output_root, self._one(query, "batch"), self._one(query, "run"),
                    self._one(query, "subset"), self._one(query, "case"), probe=probe,
                    proxy=self.proxy_enabled, state=self._proxy_state)
                return self._send_json(value, head=head)
            if url.path == "/api/proxy":
                return self._send_json({"state": self._proxy_state_for_query(query)}, head=head)
            if url.path.startswith(("/media/", "/proxy/")):
                return self._media(url.path, head=head)
            return self._error(HTTPStatus.NOT_FOUND, "not_found", "资源不存在", head=head)
        except bundle.BundleError as error:
            return self._error(HTTPStatus.BAD_REQUEST, "invalid_selection", str(error), head=head)
        except (KeyError, ValueError) as error:
            return self._error(HTTPStatus.BAD_REQUEST, "bad_request", str(error), head=head)
        except subprocess.CalledProcessError as error:
            return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "proxy_failed",
                               f"视频代理失败：{error}", head=head)
        except (BrokenPipeError, ConnectionResetError):
            return None
        except OSError as error:
            # 源文件被删、代理目录不可写之类，别让连接直接断在半路
            return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "media_failed",
                               str(error), head=head)

    @staticmethod
    def _one(query, key):
        values = query.get(key)
        if not values or not values[0]:
            raise ValueError(f"缺少参数 {key}")
        return values[0]

    def _warm(self, path):
        """浏览器报解码失败时才调用：起后台转码，避免同一份文件被反复排队。"""
        if self.proxy_enabled:
            warm_proxy(path, self.proxy_dir)

    def _proxy_state(self, path):
        if not self.proxy_enabled:
            return "disabled"
        return proxy_state(path, self.proxy_dir)

    def _proxy_state_for_query(self, query):
        source = bundle.media_file(
            self.output_root, self._one(query, "batch"), self._one(query, "run"),
            self._one(query, "subset"), self._one(query, "case"), "input_video")
        # warm=1：浏览器已经试过直放源文件并失败，才值得花十几秒转码
        if query.get("warm", ["0"])[0] == "1":
            self._warm(source)
        return self._proxy_state(source)

    def _media(self, path, *, head):
        is_proxy = path.startswith("/proxy/")
        prefix = "/proxy/" if is_proxy else "/media/"
        parts = [unquote(item) for item in path[len(prefix):].split("/")]
        if len(parts) != 5:
            raise bundle.BundleError("媒体路径形状非法")
        batch_id, run_id, subset_id, case_id, role = parts
        if is_proxy and (not self.proxy_enabled or role != "input_video"):
            return self._error(HTTPStatus.NOT_FOUND, "proxy_unavailable", "视频代理未启用", head=head)
        source = bundle.media_file(self.output_root, batch_id, run_id, subset_id, case_id, role)
        target = proxy_file(source, self.proxy_dir) if is_proxy else source
        return self._send_file(target, head=head)

    def _send_json(self, payload, status=HTTPStatus.OK, *, head=False):
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._send_bytes(body, "application/json; charset=utf-8", status, head=head)

    def _error(self, status, code, message, *, head=False):
        self._send_json({"error": {"code": code, "message": message}}, status, head=head)

    def _send_bytes(self, body, content_type, status=HTTPStatus.OK, *, head=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def _send_file(self, path, *, head=False):
        size = path.stat().st_size
        try:
            selected = parse_range(self.headers.get("Range"), size)
        except (ValueError, OverflowError):
            self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        start, end = selected or (0, size - 1)
        self.send_response(HTTPStatus.PARTIAL_CONTENT if selected else HTTPStatus.OK)
        self.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(max(0, end - start + 1)))
        if selected:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if head or size == 0:
            return
        with path.open("rb") as stream:
            stream.seek(start)
            remaining = end - start + 1
            while remaining:
                data = stream.read(min(CHUNK, remaining))
                if not data:
                    break
                self.wfile.write(data)
                remaining -= len(data)

    def _method_not_allowed(self):
        self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
        self.send_header("Allow", "GET, HEAD")
        self.send_header("Content-Length", "0")
        self.end_headers()


def main(argv=None):
    parser = argparse.ArgumentParser(description="只读批次时间轴浏览器")
    parser.add_argument("--output-root", type=Path, default=ROOT / "output")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8767)
    parser.add_argument("--proxy-dir", type=Path, default=None)
    parser.add_argument("--no-proxy", action="store_true", help="不生成 H.264 视频代理")
    args = parser.parse_args(argv)
    output_root = args.output_root.resolve()
    if not output_root.is_dir():
        parser.error(f"output 根不存在：{output_root}")
    Handler.output_root = output_root
    Handler.proxy_dir = (args.proxy_dir or output_root / "_batch_timeline_proxy").resolve()
    Handler.proxy_enabled = not args.no_proxy
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"批次时间轴：http://{args.host}:{args.port}/  数据：{output_root}  只读")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
