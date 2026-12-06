#!/usr/bin/env python3

import json
import os
import shutil
import subprocess
import sys
import tempfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote, urlparse


ROOT = Path(__file__).resolve().parents[1]
UI_DIR = Path(__file__).resolve().parent
DOWNLOAD_DIR = UI_DIR / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)
WEB_ORIGIN = os.environ.get("WEB_ORIGIN", "https://streampilot-eosin.vercel.app")


def add_cors_headers(handler):
    if handler.headers.get("Origin") == WEB_ORIGIN:
        handler.send_header("Access-Control-Allow-Origin", WEB_ORIGIN)
        handler.send_header("Access-Control-Allow-Private-Network", "true")
        handler.send_header("Vary", "Origin")


def json_response(handler, status, payload):
    data = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(data)))
    handler.send_header("Cache-Control", "no-store")
    add_cors_headers(handler)
    handler.end_headers()
    handler.wfile.write(data)


def read_json(handler):
    length = int(handler.headers.get("Content-Length", "0"))
    if not length:
        return {}
    return json.loads(handler.rfile.read(length).decode("utf-8"))


def yt_dlp_error(output):
    proxy = os.environ.get("YTDLP_PROXY", "").strip()
    if proxy:
        output = output.replace(proxy, "[configured proxy]")
        parsed_proxy = urlparse(proxy)
        if parsed_proxy.username or parsed_proxy.password:
            credentials = f"{parsed_proxy.username or ''}:{parsed_proxy.password or ''}@"
            output = output.replace(credentials, "[redacted]@")
    return output[-4000:]


def run_yt_dlp(url, extra_args):
    command_prefix = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-progress",
        "--force-ipv4",
        "--impersonate",
        "chrome",
    ]
    proxy = os.environ.get("YTDLP_PROXY", "").strip()
    host = (urlparse(url).hostname or "").lower()
    is_youtube = (
        host == "youtu.be"
        or host.endswith(".youtube.com")
        or host == "youtube.com"
        or host.endswith(".youtube-nocookie.com")
    )
    if proxy and is_youtube:
        command_prefix.extend(["--proxy", proxy])

    def run(player_client=None):
        command = command_prefix.copy()
        if player_client:
            command.extend(["--extractor-args", f"youtube:player_client={player_client}"])
        command.extend([*extra_args, url])
        return subprocess.run(
            command,
            cwd=str(ROOT),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=600,
            check=False,
        )

    result = run()
    if result.returncode and is_youtube and "Failed to extract any player response" in result.stdout:
        result = run("android")
    return result


def validate_url(url):
    if not isinstance(url, str):
        return "URL is required"
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return "Enter a valid HTTP or HTTPS URL"
    return None


class Handler(BaseHTTPRequestHandler):
    def do_OPTIONS(self):
        if self.headers.get("Origin") != WEB_ORIGIN:
            self.send_error(403)
            return
        self.send_response(204)
        add_cors_headers(self)
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        if self.path == "/" or self.path == "/index.html":
            content = (UI_DIR / "StreamPilot.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            return
        if self.path.startswith("/files/"):
            name = Path(unquote(self.path.removeprefix("/files/"))).name
            path = DOWNLOAD_DIR / name
            if path.is_file():
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(path.stat().st_size))
                add_cors_headers(self)
                self.end_headers()
                return
        json_response(self, 404, {"error": "Not found"})

    def do_GET(self):
        if self.path == "/" or self.path == "/index.html":
            content = (UI_DIR / "StreamPilot.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)
            return

        if self.path.startswith("/files/"):
            name = Path(unquote(self.path.removeprefix("/files/"))).name
            path = DOWNLOAD_DIR / name
            if not path.is_file():
                json_response(self, 404, {"error": "File not found"})
                return
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            ascii_name = name.encode("ascii", "replace").decode("ascii")
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{quote(name)}',
            )
            self.send_header("Content-Length", str(len(data)))
            add_cors_headers(self)
            self.end_headers()
            self.wfile.write(data)
            return

        json_response(self, 404, {"error": "Not found"})

    def do_POST(self):
        try:
            payload = read_json(self)
        except (json.JSONDecodeError, UnicodeDecodeError):
            json_response(self, 400, {"error": "Invalid JSON"})
            return

        url = str(payload.get("url", "")).strip()
        error = validate_url(url)
        if error:
            json_response(self, 400, {"error": error})
            return

        if self.path == "/api/info":
            result = run_yt_dlp(url, ["--dump-single-json", "--no-warnings"])
            if result.returncode:
                json_response(self, 400, {"error": yt_dlp_error(result.stdout)})
                return
            try:
                info = json.loads(result.stdout)
            except json.JSONDecodeError:
                json_response(self, 500, {"error": "Could not parse yt-dlp output"})
                return

            formats = []
            for item in info.get("formats", []):
                formats.append({
                    "format_id": item.get("format_id"),
                    "ext": item.get("ext"),
                    "resolution": item.get("resolution") or item.get("format_note") or "",
                    "height": item.get("height"),
                    "abr": item.get("abr"),
                    "fps": item.get("fps"),
                    "vcodec": item.get("vcodec"),
                    "acodec": item.get("acodec"),
                    "filesize": item.get("filesize") or item.get("filesize_approx"),
                })

            json_response(self, 200, {
                "title": info.get("title"),
                "uploader": info.get("uploader"),
                "duration": info.get("duration"),
                "thumbnail": info.get("thumbnail"),
                "formats": formats,
                "subtitles": {
                    language: tracks[0].get("name") or language
                    for language, tracks in info.get("subtitles", {}).items()
                },
            })
            return

        if self.path == "/api/download":
            mode = payload.get("mode", "video")
            format_id = str(payload.get("format", "")).strip()
            extra_args = []

            if mode == "audio":
                if format_id:
                    extra_args = ["-f", format_id]
                else:
                    extra_args = ["-x", "--audio-format", "mp3"]
            elif format_id:
                selected_format = format_id
                if mode == "video" and payload.get("needs_audio"):
                    selected_format = f"{format_id}+bestaudio/{format_id}"
                extra_args = ["-f", selected_format]
            elif mode == "trim":
                start = str(payload.get("start", "")).strip()
                end = str(payload.get("end", "")).strip()
                if not start or not end:
                    json_response(self, 400, {"error": "Enter both a start and end time"})
                    return
                extra_args = ["--download-sections", f"*{start}-{end}", "--force-keyframes-at-cuts"]
            elif mode == "subtitle":
                language = str(payload.get("language", "")).strip()
                if not language:
                    json_response(self, 400, {"error": "Select a subtitle language"})
                    return
                extra_args = ["--write-subs", "--sub-langs", language, "--skip-download"]

            with tempfile.TemporaryDirectory(dir=str(DOWNLOAD_DIR)) as temp_name:
                temp_dir = Path(temp_name)
                result = run_yt_dlp(
                    url,
                    [*extra_args, "-o", str(temp_dir / "StreamPilot - %(title)s [%(id)s].%(ext)s")],
                )
                if result.returncode:
                    json_response(self, 400, {"error": yt_dlp_error(result.stdout)})
                    return

                files = [path for path in temp_dir.iterdir() if path.is_file()]
                if not files:
                    json_response(self, 500, {"error": "yt-dlp did not create any files"})
                    return

                downloads = []
                for source in files:
                    if len(files) == 1:
                        destination = DOWNLOAD_DIR / source.name
                    else:
                        destination = DOWNLOAD_DIR / source.name
                    shutil.move(str(source), str(destination))
                    downloads.append({
                        "name": destination.name,
                        "url": "/files/" + destination.name,
                        "size": destination.stat().st_size,
                    })

                json_response(self, 200, {"files": downloads})
            return

        json_response(self, 404, {"error": "Not found"})

    def log_message(self, format, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), format % args))


if __name__ == "__main__":
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8787"))
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"StreamPilot: http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
