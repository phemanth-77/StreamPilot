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

## Optional local browser cookies

For YouTube requests from a trusted local backend, set
`YTDLP_COOKIES_FROM_BROWSER=chrome` before starting StreamPilot. yt-dlp reads
the browser profile on that PC; cookie data is not sent by the frontend or
included in StreamPilot's structured logs. Close Chrome first if yt-dlp cannot
read its cookie database. Keep the backend bound to localhost, a private LAN
address, or a Tailscale address. The backend refuses this option on wildcard or
public binds. Do not configure it on Render or share exported cookies.

The Render build installs the pinned `bgutil-ytdlp-pot-provider` and caches its
Deno HTTP-server dependencies. StreamPilot starts that server locally and uses
the provider's HTTP plugin, avoiding a Deno process/version check on every
YouTube extraction. If YouTube returns no player response or an HTTP 403, the
backend retries with Android, `mweb`, iOS, then `web_safari`; it avoids retries
for rate limits. The provider handles PO Token generation where those clients
request it. The `mweb` and `web_safari` retries also enable yt-dlp's official
EJS challenge components from GitHub. PO Tokens do not guarantee that YouTube
will accept requests from the hosting network.

## Extraction diagnostics

The backend writes structured extraction events to its standard logs. Events
include a request ID, yt-dlp version, primary, Android, `mweb`, iOS, and
`web_safari` attempt results, provider-server readiness, duration,
proxy-configured/used booleans, and a sanitized error category and detail.
Bounded verbose diagnostics retain relevant player and network-stage lines
while redacting URL paths and query strings and omitting proxy, cookie,
authentication-header, and PO Token values. The response includes the request
ID in its `X-Request-ID` header.
