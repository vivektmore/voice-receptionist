# Deploying to Azure

The infrastructure is Terraform in `infra/`; releases go out with the `Deploy` workflow
(`.github/workflows/deploy.yml`). This page lists the steps only the owner can take, in
order. Every value below is a placeholder: keep real ones in `infra/terraform.tfvars`,
`.env` and GitHub secrets, none of which is committed.

## What it creates

One resource group, `rg-voice-receptionist`, tagged `project=voice-receptionist`,
`env=prod`, `owner=vivek`:

| Resource | Purpose |
|---|---|
| Container Apps environment and Log Analytics workspace | Hosts the containers; logs kept 30 days, ingestion capped at 0.5 GB a day. |
| Container app `receptionist` | The app: 0 to 1 replicas, system-assigned managed identity, public HTTPS ingress. |
| Container app `receptionist-db` | Postgres 16 on an Azure Files share: exactly 1 replica, reachable only inside the environment over TCP. |
| Container apps job `receptionist-migrate` | Runs `alembic upgrade head` from the app's image, started by the deploy workflow. |
| Container apps job `receptionist-seed` | Runs `python scripts/seed.py` from the app's image; started only by hand (step 2). |
| Communication Services | Browser calling, Call Automation and (optionally) a phone number. |
| Foundry (AI Services) resource | Voice Live. Its models are fully managed, so no model deployment. |
| Storage account with a private `recordings` container | Recordings. Shared keys are off; the app's identity has Storage Blob Data Contributor on the container. |
| Storage account with a `pgdata` file share | The database files. |
| Log alert and action group | An email when a call fails or the app logs an error ([operations.md](operations.md), "Alerts"). |
| Budget | Emails at 50% and 100% of `monthly_budget_amount`, which you set in your billing currency. |

Globally unique names get a random suffix, so `terraform output` is the place to read them.

## What costs money

- **Container Apps**: the app is billed only while a replica runs (it scales to zero after
  about 5 idle minutes); the database replica runs all the time and is billed all the time.
- **Voice Live**: per token, for every call.
- **Communication Services**: per minute of browser calling and of call recording, and a
  monthly fee plus per-minute charges for a phone number.
- **Storage**: recordings, the database share and their transactions.
- **Log Analytics**: per GB ingested, capped at 0.5 GB a day.
- **Failure alert**: a monthly charge for a log rule that runs every 15 minutes.
- **Event Grid**: per event delivered.
- GHCR images of a public repository and the budget itself are free.

Prices change; check the Azure pricing pages before the first apply, and run
`terraform destroy` when the deployment is idle (below).

## Owner steps

### 1. Publish the first image

Terraform needs an image to start the app with. In GitHub, run the **Deploy** workflow by
hand with **deploy** unticked: it builds the image and pushes it to GHCR as
`ghcr.io/<github-owner>/voice-receptionist:sha-<commit>`. Then, under the package's
settings on GitHub, set its visibility to public: the container app pulls it without
credentials. Free.

### 2. Apply the infrastructure

Sign in with `az login`. The azurerm provider needs the subscription to deploy to; give it
in the environment, not in a file in the repository:

```sh
export ARM_SUBSCRIPTION_ID="<subscription-id>"   # az account show --query id --output tsv
```

Then:

```sh
cp infra/terraform.tfvars.example infra/terraform.tfvars   # fill it in
terraform -chdir=infra init
terraform -chdir=infra plan -out=main.tfplan
terraform -chdir=infra apply main.tfplan
```

This creates billable resources. State stays in `infra/` on your machine (git-ignored); it
holds secrets (the database password, the ACS connection string, the Voice Live key), so
keep it private and backed up.

Then run the migrations once by hand (the deploy workflow does this on every release):

```sh
az containerapp job start --name receptionist-migrate --resource-group rg-voice-receptionist
```

The deployed database then has the schema but no providers, patients or appointments.
Fill it with the synthetic set (the same Faker data as `scripts/seed.py` locally) by
starting the seed job once, after that first migration has succeeded:

```sh
az containerapp job start --name receptionist-seed --resource-group rg-voice-receptionist
```

The seed job **replaces** every provider, patient and appointment with synthetic data, so
run it on a fresh database, or again only when you mean to reset it: appointments booked on
calls are lost, and the calls log is kept but its patient references no longer match. The
deploy workflow keeps the job on the released image but never starts it.

### 3. Let the deploy workflow sign in (OIDC)

The workflow signs in to Azure with a federated credential: no client secret is stored in
GitHub.

```sh
az ad app create --display-name receptionist-deploy --query appId --output tsv   # <app-id>
az ad sp create --id <app-id>
az ad app federated-credential create --id <app-id> --parameters '{
  "name": "github-production",
  "issuer": "https://token.actions.githubusercontent.com",
  "subject": "repo:<github-owner>/voice-receptionist:environment:production",
  "audiences": ["api://AzureADTokenExchange"]
}'
az role assignment create --assignee <app-id> --role Contributor \
  --scope "$(terraform -chdir=infra output -raw resource_group_id)"
```

The deploy job runs in the GitHub environment `production`, which is what the subject
names. In the repository's settings, add these secrets (to that environment or to the
repository): `AZURE_CLIENT_ID` (`<app-id>`), `AZURE_TENANT_ID` and `AZURE_SUBSCRIPTION_ID`.
The workflow reads them and never prints them. Free.

Then set the repository variable `AZURE_DEPLOY` to `true` (**Settings > Secrets and variables >
Actions > Variables**). Without it a pushed tag runs CI and publishes the image but leaves Azure
alone; remove it when you destroy the infrastructure.

Protect the `production` environment (**Settings > Environments > production**): limit
deployment branches and tags to `v*` tags and `main`, and add yourself as a required
reviewer, so each deployment waits for your approval.

### 4. Subscribe to incoming calls and recordings

The Event Grid address holds a secret derived from `ACCESS_KEY`, so it is made on your
machine and stays out of Terraform and its state. The command loads every setting, so run
it in a clone with a complete `.env` ([running-locally.md](running-locally.md), step 1)
whose `ACCESS_KEY` is the same as `access_key` in `infra/terraform.tfvars`; otherwise the
address will not match the deployed app. Only the public address is taken from Terraform:

```sh
PUBLIC_BASE_URL="$(terraform -chdir=infra output -raw app_url)" \
  uv run --env-file .env python -m receptionist.calling event-grid-url
```

Don't put `ACCESS_KEY` on the command line: it would stay in your shell history.

Create the subscription as in [running-locally.md](running-locally.md), step 3, with
`--source-resource-id "$(terraform -chdir=infra output -raw communication_service_id)"`
and the printed address as the endpoint. Event Grid charges per event.

### 5. Set `ACS_RESOURCE_ID`

Follow [running-locally.md](running-locally.md), step 4, against the deployed app: place a
browser call, read the refused audience from the logs
(`az containerapp logs show --name receptionist --resource-group rg-voice-receptionist --follow`),
put it in `acs_resource_id` in `infra/terraform.tfvars` and apply again.

### 6. Release

Push a version tag (`git tag v1.0.0 && git push origin v1.0.0`). The workflow runs CI,
builds the image (tagged with the version and the commit SHA) and, with `AZURE_DEPLOY` set,
runs the migrations job on it, points the app at it and checks `GET /health`.

### 7. A phone number (optional)

Buying a number adds a monthly fee and per-minute charges. Microsoft's Communication
Services retirement guide says that phone numbers can be acquired only by customers with
an ACS resource created before October 23, 2026, and that phone number capabilities are
disabled for new resources created after the announcement; check it before planning on one
(see [ADR 0001](adr/0001-azure-voice-live-and-acs.md)). Where a number can be bought, buy it
on the ACS resource's **Phone numbers** page, then set `acs_phone_number` and
`allowed_caller_numbers` in `infra/terraform.tfvars` and apply again.

## Cold start

With `app_min_replicas = 0` the app has no replica after about 5 idle minutes, so the next
request (a page, or Event Grid posting an incoming call) waits while a replica starts and
passes its `/health` startup probe. An incoming phone call rings for about 30 seconds and
Event Grid's delivery has its own timeout, so the first call after an idle spell can be
missed. Open the app's page first to wake it, or set `app_min_replicas = 1` (billed all the
time) for a session of calls. Calls in progress keep the replica busy, so it does not scale
in mid-call.

## Postgres on Azure Files: caveats

Running Postgres as a container on an SMB file share is cheap, not robust. The choices made:

- **Ownership and modes.** SMB shares cannot `chown` or `chmod`, and Postgres refuses a data
  directory that its user does not own or that others can read ("data directory ... has
  wrong ownership"). The share is mounted with `uid=70,gid=70,dir_mode=0700,file_mode=0600`
  (the Alpine image's `postgres` user), and `PGDATA` is a subdirectory of the mount.
- **One writer only.** Two Postgres processes on the same files corrupt them, so the
  database app is pinned to exactly one replica. A change to that container app (image,
  settings) starts a new revision next to the old one; stop the old revision first, or make
  such changes only with the app stopped.
- **Shutdown.** Container Apps stops a replica with SIGTERM, which Postgres treats as a
  "smart" shutdown that waits for clients to disconnect; after the 60-second grace period it
  is killed and recovers from its write-ahead log on the next start.
- **Speed.** Every write and `fsync` goes over the network, so it is slower than local disk.
  Fine for a single clinic's test load, not for production volume.
- **Test calls only.** This setup has run in Azure for test calls, never under production load.
  If the database will not start, its log
  (`az containerapp logs show --name receptionist-db ...`) names the reason.

For anything beyond testing, use Azure Database for PostgreSQL Flexible Server instead.

## Removing it

```sh
terraform -chdir=infra destroy
```

This deletes everything in the resource group, the database and the recordings included.
Re-creating it is steps 2 to 5 again, the seed job included (the ACS resource, its Event
Grid subscription and `ACS_RESOURCE_ID` are new each time).
