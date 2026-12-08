#!/usr/bin/env python3

import http.client
import ipaddress
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

import yt_dlp


ROOT = Path(__file__).resolve().parents[1]
UI_DIR = Path(__file__).resolve().parent
POT_PROVIDER_HOME = ROOT / "bgutil-ytdlp-pot-provider" / "server"
POT_PROVIDER_PORT = 4416
POT_PROVIDER_BASE_URL = f"http://127.0.0.1:{POT_PROVIDER_PORT}"
POT_PROVIDER_READY = False
DOWNLOAD_DIR = UI_DIR / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)
WEB_ORIGIN = os.environ.get("WEB_ORIGIN", "https://streampilot-eosin.vercel.app")
YT_DLP_VERSION = yt_dlp.version.__version__
LOGGER = logging.getLogger("streampilot")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def log_event(level, event, **fields):
    LOGGER.log(level, json.dumps({"event": event, **fields}, sort_keys=True))


def extraction_error_category(output):
    output = output.lower()
    if "timed out" in output or "timeout" in output:
        return "timeout"
    if "could not start yt-dlp" in output:
        return "process_start_error"
    if "http error 429" in output or "too many requests" in output:
        return "rate_limited"
    if "http error 403" in output or "403 forbidden" in output:
        return "http_403"
    if "proxy" in output and any(word in output for word in ("error", "failed", "unable")):
        return "proxy_error"
    if any(word in output for word in ("urlopen error", "connection error", "network is unreachable")):
        return "network_error"
    if "requested format is not available" in output:
        return "format_unavailable"
    if "failed to extract any player response" in output:
        return "player_response_unavailable"
    return "other"


def youtube_video_id(url):
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if host == "youtu.be":
        return parsed.path.strip("/").split("/", 1)[0] or None
    if (
        host == "youtube.com"
        or host.endswith(".youtube.com")
        or host == "youtube-nocookie.com"
        or host.endswith(".youtube-nocookie.com")
    ):
        video_id = parse_qs(parsed.query).get("v", [None])[0]
        if video_id:
            return video_id
        path_parts = parsed.path.strip("/").split("/")
        if len(path_parts) > 1 and path_parts[0] in ("embed", "live", "shorts", "v"):
            return path_parts[1]
    return None


def redact_diagnostic_url(match):
    value = match.group(0)
    trimmed = value.rstrip(".,;:)]")
    suffix = value[len(trimmed):]
    parsed = urlparse(trimmed)
    if not parsed.hostname:
        return "[URL]" + suffix
    return f"{parsed.scheme}://{parsed.hostname}/[redacted]" + suffix


def sanitized_error_detail(output, url):
    output = yt_dlp_error(output or "")
    output = output.replace(url, "[requested URL]")
    output = re.sub(r"https?://[^\s\"'<>]+", "[URL]", output)
    video_id = youtube_video_id(url)
    if video_id:
        output = output.replace(video_id, "[video ID]")
    output = re.sub(
        r"(?im)\b(authorization|cookie|set-cookie)\s*:\s*[^\r\n]*",
        r"\1: [redacted]",
        output,
    )
    output = re.sub(
        r"(?i)\b(po[_ -]?token|pot)\s*[:=]\s*[^,\s]+",
        r"\1=[redacted]",
        output,
    )
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    error_lines = [line for line in lines if "error:" in line.lower()]
    detail = error_lines[-1] if error_lines else (lines[-1] if lines else "")
    return detail[-500:]


def sanitized_verbose_diagnostics(output, url):
    output = yt_dlp_error(output or "").replace(url, "[requested URL]")
    output = re.sub(r"https?://[^\s\"'<>]+", redact_diagnostic_url, output)
    video_id = youtube_video_id(url)
    if video_id:
        output = output.replace(video_id, "[video ID]")

    details = []
    relevant_markers = (
        "yt-dlp version",
        "[youtube]",
        "player_client",
        "requesting",
        "http error",
        "error:",
        "warning:",
    )
    sensitive_markers = (
        "authorization",
        "cookie",
        "command-line config",
        "proxy",
        "request headers",
        "response headers",
        "set-cookie",
    )
    for line in output.splitlines():
        lowered = line.lower()
        if any(marker in lowered for marker in sensitive_markers):
            continue
        if re.search(r"\b(po[_ -]?token|pot)\s*[:=]\s*\S+", lowered):
            continue
        if not any(marker in lowered for marker in relevant_markers):
            continue
        details.append(line[:300])
    return details[-24:]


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
    request_id = getattr(handler, "request_id", None)
    if request_id:
        handler.send_header("X-Request-ID", request_id)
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


def is_local_bind_address(host):
    host = host.strip().lower()
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return not address.is_unspecified and (
        address.is_loopback
        or address.is_private
        or address in ipaddress.ip_network("100.64.0.0/10")
    )


def validate_browser_cookie_configuration(host):
    browser = os.environ.get("YTDLP_COOKIES_FROM_BROWSER", "").strip()
    if browser and not is_local_bind_address(host):
        raise RuntimeError(
            "YTDLP_COOKIES_FROM_BROWSER requires HOST to be a loopback, "
            "private, or Tailscale address"
        )


def stop_pot_provider(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def start_pot_provider():
    entry_point = POT_PROVIDER_HOME / "src" / "main.ts"
    node_modules = POT_PROVIDER_HOME / "node_modules"
    if not entry_point.is_file() or not node_modules.is_dir():
        log_event(
            logging.WARNING,
            "pot_provider_start_skipped",
            error_category="provider_files_missing",
        )
        return None

    deno = shutil.which("deno")
    if not deno:
        log_event(
            logging.ERROR,
            "pot_provider_start_failed",
            error_category="runtime_missing",
            error_detail="Deno executable was not found",
        )
        return None

    command = [
        deno,
        "run",
        "--allow-env",
        "--allow-net",
        f"--allow-ffi={node_modules}",
        f"--allow-read={node_modules}",
        str(entry_point),
        "--host",
        "127.0.0.1",
    ]
    provider_env = os.environ.copy()
    provider_env.update({
        "DENO_NO_PROMPT": "1",
        "DENO_NO_UPDATE_CHECK": "1",
        "FORCE_COLOR": "false",
    })
    try:
        process = subprocess.Popen(
            command,
            cwd=str(POT_PROVIDER_HOME),
            env=provider_env,
        )
    except OSError as error:
        log_event(
            logging.ERROR,
            "pot_provider_start_failed",
            error_category="process_start_error",
            error_detail=error.strerror or type(error).__name__,
        )
        return None

    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if process.poll() is not None:
            log_event(
                logging.ERROR,
                "pot_provider_start_failed",
                error_category="provider_process_exit",
                exit_code=process.returncode,
            )
            return None
        try:
            with http.client.HTTPConnection(
                "127.0.0.1", POT_PROVIDER_PORT, timeout=1
            ) as connection:
                connection.request("GET", "/ping")
                response = connection.getresponse()
                ping = json.loads(response.read()) if response.status == 200 else {}
        except (OSError, http.client.HTTPException, json.JSONDecodeError, UnicodeDecodeError):
            time.sleep(0.5)
            continue

        if isinstance(ping, dict) and ping.get("version"):
            log_event(
                logging.INFO,
                "pot_provider_ready",
                provider_version=ping["version"],
            )
            return process
        time.sleep(0.5)

    log_event(
        logging.ERROR,
        "pot_provider_start_failed",
        error_category="provider_start_timeout",
        error_detail="HTTP provider did not become ready within 90 seconds",
    )
    stop_pot_provider(process)
    return None


def run_yt_dlp(url, extra_args, request_id):
    extraction_started = time.monotonic()
    command_prefix = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--verbose",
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
    browser = os.environ.get("YTDLP_COOKIES_FROM_BROWSER", "").strip()
    if browser and is_youtube:
        command_prefix.extend(["--cookies-from-browser", browser])
    if proxy and is_youtube:
        command_prefix.extend(["--proxy", proxy])

    def run(player_client=None):
        attempt = {
            "android": "android_fallback",
            "mweb": "mweb_fallback",
            "ios": "ios_fallback",
            "web_safari": "web_safari_fallback",
        }.get(player_client, "primary_extraction")
        attempt_started = time.monotonic()
        attempt_fields = {
            "request_id": request_id,
            "yt_dlp_version": YT_DLP_VERSION,
            "player_client": player_client or "default",
            "pot_provider_http_server_ready": is_youtube and POT_PROVIDER_READY,
            "proxy_configured": bool(proxy),
            "proxy_used": bool(proxy and is_youtube),
        }
        log_event(logging.INFO, f"{attempt}_started", **attempt_fields)
        command = command_prefix.copy()
        if player_client:
            command.extend(["--extractor-args", f"youtube:player_client={player_client}"])
        if is_youtube and POT_PROVIDER_READY:
            command.extend([
                "--extractor-args",
                f"youtubepot-bgutilhttp:base_url={POT_PROVIDER_BASE_URL}",
            ])
        if player_client in ("mweb", "web_safari"):
            command.extend(["--remote-components", "ejs:github"])
        command.extend([*extra_args, url])
        try:
            result = subprocess.run(
                command,
                cwd=str(ROOT),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=600,
                check=False,
            )
        except subprocess.TimeoutExpired:
            result = subprocess.CompletedProcess(
                args=[],
                returncode=124,
                stdout="ERROR: yt-dlp extraction timed out",
                stderr="",
            )
        except OSError as error:
            result = subprocess.CompletedProcess(
                args=[],
                returncode=127,
                stdout=f"ERROR: Could not start yt-dlp: {error}",
                stderr="",
            )

        diagnostic_output = result.stderr or ""
        if result.returncode:
            result.stdout = "\n".join(
                output for output in (result.stdout, result.stderr) if output
            )
        succeeded = result.returncode == 0
        log_event(
            logging.INFO if succeeded else logging.ERROR,
            f"{attempt}_{'succeeded' if succeeded else 'failed'}",
            **attempt_fields,
            duration_ms=round((time.monotonic() - attempt_started) * 1000),
            error_category=None if succeeded else extraction_error_category(result.stdout or ""),
            error_detail=None if succeeded else sanitized_error_detail(result.stdout, url),
            verbose_diagnostics=sanitized_verbose_diagnostics(diagnostic_output, url),
        )
        return result

    result = run()
    for player_client in ("android", "mweb", "ios", "web_safari"):
        if not (
            result.returncode
            and is_youtube
            and extraction_error_category(result.stdout or "")
            in ("http_403", "player_response_unavailable")
        ):
            break
        result = run(player_client)
    succeeded = result.returncode == 0
    log_event(
        logging.INFO if succeeded else logging.ERROR,
        "extraction_completed",
        request_id=request_id,
        yt_dlp_version=YT_DLP_VERSION,
        proxy_configured=bool(proxy),
        proxy_used=bool(proxy and is_youtube),
        duration_ms=round((time.monotonic() - extraction_started) * 1000),
        status="success" if succeeded else "failure",
        error_category=None if succeeded else extraction_error_category(result.stdout or ""),
        error_detail=None if succeeded else sanitized_error_detail(result.stdout, url),
    )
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
        self.request_id = uuid.uuid4().hex
        log_event(
            logging.INFO,
            "request_received",
            request_id=self.request_id,
            endpoint=urlparse(self.path).path,
            yt_dlp_version=YT_DLP_VERSION,
            proxy_configured=bool(os.environ.get("YTDLP_PROXY", "").strip()),
        )
        try:
            payload = read_json(self)
        except (json.JSONDecodeError, UnicodeDecodeError):
            log_event(logging.ERROR, "request_rejected", request_id=self.request_id, error_category="invalid_json")
            json_response(self, 400, {"error": "Invalid JSON"})
            return

        url = str(payload.get("url", "")).strip()
        error = validate_url(url)
        if error:
            log_event(logging.ERROR, "request_rejected", request_id=self.request_id, error_category="invalid_url")
            json_response(self, 400, {"error": error})
            return

        if self.path == "/api/info":
            result = run_yt_dlp(
                url,
                ["--dump-single-json", "--no-warnings"],
                self.request_id,
            )
            if result.returncode:
                json_response(self, 400, {"error": sanitized_error_detail(result.stdout, url)})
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
                    self.request_id,
                )
                if result.returncode:
                    json_response(self, 400, {"error": sanitized_error_detail(result.stdout, url)})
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
        request_id = getattr(self, "request_id", "-")
        sys.stderr.write("%s request_id=%s - %s\n" % (self.address_string(), request_id, format % args))


if __name__ == "__main__":
    log_event(logging.INFO, "yt_dlp_version_detected", yt_dlp_version=YT_DLP_VERSION)
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8787"))
    validate_browser_cookie_configuration(host)
    server = ThreadingHTTPServer((host, port), Handler)
    pot_provider_process = start_pot_provider()
    POT_PROVIDER_READY = pot_provider_process is not None
    print(f"StreamPilot: http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if pot_provider_process is not None:
            stop_pot_provider(pot_provider_process)
