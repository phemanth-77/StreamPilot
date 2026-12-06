# StreamPilot backend

## Optional YouTube proxy

To route YouTube extraction through a proxy, set `YTDLP_PROXY` in the backend
host's environment settings. Use a URL supported by yt-dlp, such as
`http://user:password@proxy.example:8080` or an appropriate SOCKS URL. The
proxy is used for YouTube domains only; other media URLs continue to connect
directly.

Keep proxy credentials in the hosting provider's secret environment settings.
Do not add them to this repository. Error responses redact the configured
proxy URL and credentials.

If yt-dlp's default YouTube player clients return no player response, the
backend retries extraction with the Android player client.
