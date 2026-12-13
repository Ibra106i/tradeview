# Deploying to Fly.io

One app, one machine, one volume. The terminal is stateful — SQLite, a parquet
candle cache and a background alert evaluator — so it must never be scaled to
two machines or put on a serverless runner.

The container serves three things on one port:

| Surface | URL | Credential |
| --- | --- | --- |
| Chart + screener | `https://<app>.fly.dev/` | profile password at `/login` |
| REST API | `https://<app>.fly.dev/api...` | profile cookie **or** `Authorization: Bearer` |
| MCP tools | `https://<app>.fly.dev/mcp` | `Authorization: Bearer` |

There are exactly two profiles, **Ibrahim** and **Johnny**, shown as cards on the
sign-in page. Each is claimed once with a username and password; after that the
password is required every visit. Each profile gets its own `$100,000` paper
account and its own watchlists, alerts and settings — stored in its own SQLite
file, so one person's ledger cannot appear in the other's. Prices and candles are
shared. The bearer token below is for scripts and MCP, not for the browser.

## 1. Install `flyctl` and sign in

```bash
curl -L https://fly.io/install.sh | sh
fly auth signup        # or: fly auth login
```

## 2. Pick a name and a region

Edit [`fly.toml`](../fly.toml):

- `app` — must be globally unique; it becomes `https://<app>.fly.dev`.
- `primary_region` — run `fly platform regions` and pick the closest one. The
  volume is region-bound, so decide before creating it.

## 3. Create the app and its volume

```bash
fly launch --no-deploy          # keep the existing Dockerfile and fly.toml
                                # answer "no" to Postgres, Redis and Sentry
fly volumes create tradeview_data --size 1 --region <region> -a <app>
```

`fly.toml` already mounts that volume at `/data`, points `DATA_DIR` there, and
sets `TRADEVIEW_PUBLIC_HOST` to the app's Fly hostname.

### Why `TRADEVIEW_PUBLIC_HOST` matters

The MCP transport validates the incoming `Host` header to defeat DNS rebinding.
Locally every request carries `127.0.0.1`, which the SDK allow-lists by default;
behind Fly's proxy the header is `tradeview-terminal.fly.dev`, so an app that
never declared its public name answers **421 Misdirected Request** to every MCP
call. `FLY_APP_NAME` is read automatically when present, but the explicit env var
keeps the behaviour visible in `fly.toml`. For a custom domain, append it:

```toml
  TRADEVIEW_PUBLIC_HOST = "tradeview-terminal.fly.dev,tv.example.com"
```

## 4. Set the secrets

```bash
TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
fly secrets set TRADEVIEW_ACCESS_TOKEN="$TOKEN" -a <app>
echo "$TOKEN"        # store this: it is the script/MCP bearer token
```

The token is what makes the deployment private — a public bind refuses to start
without it. People do **not** type it into the site: they claim a profile with a
username and password instead. Keep the token for `curl` and MCP clients.

Optional:

```bash
# Stable cookie key. If omitted, sessions are signed with the access token and
# rotating that token also signs every browser out. Setting this lets you
# rotate the login without dropping existing sessions.
fly secrets set TRADEVIEW_SESSION_SECRET="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

# A second bearer token for scripts, separate from the main token.
fly secrets set TRADEVIEW_MCP_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"

# Which profile a bearer request acts as (MCP, curl, scripts). Default ibrahim.
fly secrets set TRADEVIEW_API_PROFILE=ibrahim

# Register the paper/watchlist/alert write tools (off by default).
fly secrets set TRADEVIEW_MCP_ALLOW_WRITES=1

# Optional Alpaca fallback for quotes.
fly secrets set ALPACA_KEY_ID=... ALPACA_SECRET=...
```

`TRADEVIEW_COOKIE_SECURE=true` is already set in `fly.toml`; Fly terminates TLS,
so the session cookie is only sent over HTTPS.

## 5. Deploy

```bash
fly deploy -a <app>
fly logs -a <app>          # "terminal started", "MCP adapter mounted at /mcp"
```

A public bind without `TRADEVIEW_ACCESS_TOKEN` refuses to start
([`scripts/serve.py`](../scripts/serve.py)), so a broken secret is a failed
deploy rather than an open terminal.

## 6. Verify

```bash
BASE=https://<app>.fly.dev

curl -s -o /dev/null -w '%{http_code}\n' "$BASE/health"          # 200
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' \
     -H 'accept: text/html' "$BASE/"                              # 302 -> /login
curl -s -o /dev/null -w '%{http_code}\n' "$BASE/history?symbol=AAPL&tf=1d"   # 401
curl -s "$BASE/auth/profiles"                                     # both claimed=false
```

Claim each profile once (this is the same JSON the sign-in page posts). Do it
from a browser at `/login`, or from the shell:

```bash
curl -s -c ibrahim.jar "$BASE/register" -H 'content-type: application/json' \
  -d '{"profile":"ibrahim","username":"ibrahim","password":"<a long password>"}'
curl -s -c johnny.jar  "$BASE/register" -H 'content-type: application/json' \
  -d '{"profile":"johnny","username":"johnny","password":"<another password>"}'
curl -s -b ibrahim.jar "$BASE/auth/me"      # {"profile":"ibrahim", ..., "$100k" seeded}
curl -s -b ibrahim.jar "$BASE/paper/account" | head -c 200
```

Each claim seeds a `$100,000` paper account for that profile. A second claim of
the same profile is refused with 409; usernames are unique across both profiles.

MCP initialize:

```bash
curl -s -D - "$BASE/mcp" \
  -H "authorization: Bearer $TOKEN" \
  -H "content-type: application/json" \
  -H "accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"1"}}}' \
  | head -c 300
```

Expect `HTTP/1.1 200`, an `mcp-session-id` header and an `event: message` body.

Then open `https://<app>.fly.dev/`, pick a profile and sign in with its password.

## Data on the volume

```
/data/accounts.db            # usernames + scrypt digests (no plaintext)
/data/profiles/ibrahim.db    # owner's paper ledger, watchlists, alerts
/data/profiles/johnny.db     # guest's, in a separate file
/data/state.db               # system state (provider health)
```

An older single-user `/data/state.db` is copied into the `ibrahim` profile on the
first boot after upgrading, so the existing paper account and lists are kept.
The copy leaves the original in place as a fallback.

## 7. Point an MCP client at it

Remote (streamable HTTP):

```json
{
  "mcpServers": {
    "tradeview": {
      "type": "http",
      "url": "https://<app>.fly.dev/mcp",
      "headers": { "Authorization": "Bearer <the access token>" }
    }
  }
}
```

Or run the adapter locally against the hosted API, which keeps the tools on your
machine but the data in the cloud:

```bash
TRADEVIEW_BASE_URL=https://<app>.fly.dev \
TRADEVIEW_MCP_UPSTREAM_TOKEN="$TOKEN" \
.venv/bin/python -m app.mcp.server
```

## What persists

The volume at `/data` holds `state.db` (watchlists, paper account, alerts),
`candles/` and `corporate_actions.parquet`. The market directory ships inside the
image, not the volume.

A brand-new volume starts empty: the first chart request re-fetches history from
yfinance. Alerts and the paper account survive redeploys because they are in
`state.db`.

## Cost and limits

- `shared-cpu-1x` / 512 MB plus a 1 GB volume is roughly $3–4 per month.
- The alert evaluator needs the machine running, so `auto_stop_machines` is off.
- If a long history request is killed for memory, raise `memory` in `fly.toml`
  to `1gb` and redeploy.
- Fly's proxy sets `fly-client-ip`; the login throttle uses it, so brute-force
  attempts are counted per real client rather than per proxy.

## Custom domain later

```bash
fly certs add tv.example.com -a <app>
# then add the A/AAAA records fly prints: fly certs show tv.example.com -a <app>
```

Cookies are host-agnostic, but the MCP transport is not: add the new hostname to
`TRADEVIEW_PUBLIC_HOST` (see above) and redeploy, or `/mcp` will answer 421 on the
new domain.

## Troubleshooting

| Symptom | Cause | Fix |
| --- | --- | --- |
| `421 Misdirected Request` on `/mcp` | Public hostname missing from the allow-list | Set `TRADEVIEW_PUBLIC_HOST` to the served hostname, redeploy |
| Container exits with `refusing to bind 0.0.0.0` | No access token | `fly secrets set TRADEVIEW_ACCESS_TOKEN=...` |
| Login succeeds but every request still 401 | `TRADEVIEW_COOKIE_SECURE=true` over plain HTTP | Only use `false` for local runs; Fly is HTTPS-only |
| `sqlite3.OperationalError` on first boot | Volume not mounted at `/data` | Check `[[mounts]]` in `fly.toml` and `fly volumes list` |
| Charts empty, health OK | No outbound egress to yfinance | `fly ssh console -C "curl -sI https://query1.finance.yahoo.com"` |

## Local dry run of the production entry point

```bash
TRADEVIEW_ACCESS_TOKEN=local-test-token \
TRADEVIEW_COOKIE_SECURE=false \
HOST=127.0.0.1 PORT=8080 DATA_DIR=/tmp/tradeview-data \
.venv/bin/python -m scripts.serve
```

This is the same command the container runs.
