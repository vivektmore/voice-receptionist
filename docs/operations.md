# Operating the service

What the owner of a running deployment checks and does. Setting it up is in
[deploying.md](deploying.md). Commands use the names fixed in `infra/main.tf`.

## Who does what

The owner approves each release, holds `ACCESS_KEY`, `infra/terraform.tfvars` and the Terraform
state, and receives the budget emails. The front desk answers handoffs and calls back the missed
ones listed on its page.

## Health

| Address | Checks | Used by |
|---|---|---|
| `/health` | The app is up and the database answers; 503 if not | Startup probe, Docker, the deploy workflow |
| `/live` | The process responds | Liveness probe |

A failed liveness probe restarts the app, which would cut off the calls in progress. That is why
`/live` leaves the database out.

## What to look at

- **The calls page** (`/calls`, behind the access key): each call's outcome, transcript, response
  latency, cost when prices are set, and recording.
- **Logs:** one JSON object per line from the app. Every finished call writes one line with
  `"event": "call_finished"` and its outcome, latency and token counts. Logs never hold names,
  numbers or what was said.
- **The `audit_log` table:** one row for each clinic tool call and its result.

Follow the logs live:

```sh
az containerapp logs show --name receptionist --resource-group rg-voice-receptionist --follow
```

Or list the last day's failures, in the Log Analytics workspace `log-voice-receptionist` (30 days
are kept):

```kusto
ContainerAppConsoleLogs_CL
| where TimeGenerated > ago(1d) and ContainerAppName_s == "receptionist"
| extend entry = parse_json(Log_s)
| where tostring(entry.level) == "ERROR"
    or (tostring(entry.event) == "call_finished" and tostring(entry.outcome) == "error")
| project TimeGenerated, message = tostring(entry.message), detail = tostring(entry.outcome_detail)
```

## Alerts

Both go to `budget_alert_email`:

- **Failures:** every 15 minutes, Azure runs the query above over the last 30. If it finds a failed
  call or an error, it sends one email, then another when the failures stop. Failures in between
  send no further emails, so check the calls page too.
- **Budget:** at 50% and 100% of the monthly amount.

The failure alert reads the app's own log. It can't see an app that doesn't start, or calls that
never reach it, such as when the Event Grid subscription is missing.

## When something is wrong

| Sign | Likely cause | What to do |
|---|---|---|
| `/health` answers 503; the log says "the database did not answer" | Postgres is down or restarting | Read its log: the command above with `--name receptionist-db` |
| Calls end as "voice service unavailable" | Voice Live is down, or its key or endpoint is wrong | Check Azure's service health, then the key (below) |
| "Refused a Call Automation token" | `ACS_RESOURCE_ID` doesn't match | [deploying.md](deploying.md), step 5 |
| "Refused an Event Grid delivery without the webhook secret" | `ACCESS_KEY` changed, but the subscription has the old address | Make the subscription again with the new address |
| Calls are never answered, and nothing is logged | The Event Grid subscription is missing, or the app was asleep | [deploying.md](deploying.md), step 4 and "Cold start" |
| Recordings are "not stored" | Copying to Blob Storage failed | Check the app identity's role on the container |

## Pause automation (kill switch)

Set `AUTOMATION_PAUSED=true` to stop automated actions within about a minute, without building or deploying a new image.

- **What stops:** the receptionist answers no new calls: phone calls to the clinic number and calls from the call page are rejected, and the call page gets no new call token. Calls already in progress carry on to their end.
- **What keeps working:** the front desk page, the calls page and recordings, the MCP tools, Event Grid deliveries and the health checks.

In Azure, change the setting on the running app (this starts a new revision of the same image):

```bash
az containerapp update --name <app-name> --resource-group <resource-group> \
  --set-env-vars AUTOMATION_PAUSED=true
```

Also set `automation_paused = true` in your `terraform.tfvars`, so the next `terraform apply` keeps it paused. Set both back to `false` to resume. `GET /health` reports `"automation": "paused"` while the switch is on.

## Rolling back

Every release has an image tagged with its commit. Point the app at the last good one:

```sh
az containerapp update --name receptionist --resource-group rg-voice-receptionist \
  --image ghcr.io/<github-owner>/voice-receptionist:sha-<first 12 characters of the commit>
```

- This starts a new revision. Wait until no call is in progress.
- It doesn't undo database migrations, so a migration has to keep working with the previous
  release.
- `v1.0.1` and older have no `/live`. With the current Terraform applied, the liveness probe would
  keep restarting them, so don't roll back that far.

## Changing keys

A running app keeps its old secrets until it is restarted, and a restart ends the calls in
progress. After any change below:

```sh
az containerapp revision list --name receptionist --resource-group rg-voice-receptionist \
  --query "[].name" --output tsv
az containerapp revision restart --name receptionist --resource-group rg-voice-receptionist \
  --revision <name>
```

| Key | How |
|---|---|
| `ACCESS_KEY` | Change `access_key` in `terraform.tfvars` and apply. Restart, then make the Event Grid subscription again: its address is derived from this key. |
| Voice Live | Regenerate key 1 of the Foundry resource, apply (Terraform reads the new key), restart. |
| Communication Services | Regenerate the primary key on the resource's **Keys** page, apply, restart. |
| Database password | Not a routine step: the Postgres image reads it only when it first creates the database. Changing it in Terraform alone locks the app out; the database role has to be changed too. |

GitHub signs in to Azure without a stored password, and recordings use the app's identity, so
neither has a key to change.

## Limits to know

- **One replica.** Calls in progress live in one process's memory. How many calls one replica
  holds at once has not been load-tested.
- **No backups are set up.** The database is one Postgres container on a file share. Move to
  Azure Database for PostgreSQL before keeping data that matters: it brings automatic backups.
- **Recordings and call records are kept until someone deletes them.** Decide how long to keep
  them before taking real calls.

Costs are in [deploying.md](deploying.md), "What costs money".
