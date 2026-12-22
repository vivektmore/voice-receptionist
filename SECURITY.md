# Security policy

## Supported versions

Only the latest release on `main` receives security fixes.

## Reporting a vulnerability

Please report security problems privately: open the **Security** tab of this repository and choose **Report a vulnerability**. Don't open a public issue for a security problem.

You can expect a first reply within 3 working days, and a fix or a mitigation plan within 14 days for a confirmed high or critical issue.

## Scope

- The application code, container setup and infrastructure code in this repository.
- All bundled data is fictional (the Swanvik Group, generated people, `example.com` addresses and 555 phone numbers), so no real customer data is in scope.

## What is already in place

- Secrets come from environment variables, never from committed files.
- CI scans every pull request for leaked secrets, known-vulnerable dependencies and code issues (CodeQL); container images are scanned with Trivy where the repository builds one.
- A software bill of materials (SBOM) is built on every change to `main` and attached to each release.
- Automated actions can be paused without a redeploy by setting `AUTOMATION_PAUSED=true` (see [docs/operations.md](docs/operations.md)).
