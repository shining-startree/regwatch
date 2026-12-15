# Keeping the free instance awake ($0)

Render Free sleeps a web service after **15 minutes without traffic**, and the first
request afterwards can take up to a minute (Render shows its own loading page). For an
MCP endpoint that a marketplace listing, an auditor (`mcpize.com/check`) or a new
customer opens cold, that is the worst first impression we can give — and the audit's
"Endpoint reachable / latency" checks are the ones that notice.

A five-minute ping of `/healthz` is ordinary inbound traffic, so the idle timer never
runs out. A month is about 730 hours and the free plan includes 750 instance-hours, so
staying awake fits.

Three ways to ping, in order of preference:

## 1. Pickle scheduled action (used now, no account, no 2FA)

`scheduled-actions/🩺-regwatch-keepalive/` runs a small condition program every five
minutes: it calls `GET /healthz` with a 90-second timeout and three attempts.

- Service healthy → the program exits non-zero, so **no run is opened** and the user is
  not disturbed; the ping itself is what keeps Render awake.
- Service really down → it exits 0 and the run wakes the assistant, which can fix it.

This costs no new account and nothing per month. It is the mechanism in use as of
2026-12-16.

## 2. GitHub Actions workflow (needs `workflows` write permission)

`docs/keepalive-workflow.yml` is a ready workflow that pings every five minutes on
GitHub's side: no computer has to stay on, no uptime service, unlimited minutes on a
public repository (a private one could not carry ~8,600 runs a month).

It could not be installed by the automation that deployed the service: pushing a file
under `.github/workflows/` was rejected with

```
refusing to allow a GitHub App to create or update workflow
`.github/workflows/keepalive.yml` without `workflows` permission
```

To use it, copy it to `.github/workflows/keepalive.yml` in this repository from an
account with workflow permission (the GitHub web editor works), then delete the Pickle
scheduled action so the free instance is pinged by one thing, not two.

## 3. UptimeRobot / cron-job.org free plan

Works (5-minute interval on the free tier) but creates an account the user owns, so it
was not chosen while options 1 and 2 were enough.

## Verifying it

```bash
curl -s https://mcp.starlightweblab.com/healthz
# {"ok": true, "documents": 27334, "last_collection": "2026-12-15T19:45:30Z", "sources": {...}}
```

A sleeping instance answers the same, just after a pause; a suspended or out-of-hours
instance does not answer at all.
