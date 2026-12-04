# pbi-cicd-poc

POC: publish the Sessions Model and changed reports to Power BI automatically when a PR is merged to `main`.

## Layout

```
src/sessions/model/            Sessions Model.SemanticModel (dummy data, no gateway) + its report
src/sessions/reports/          thin reports bound byPath to the model
deploy/deploy.py               finds changed items and publishes them via the Fabric REST API
deploy/items.json              folder -> workspace item ID mapping, and folders never to publish
.github/workflows/
  check-connection.yml         manual: checks sign-in, tenant setting, workspace access, gateway
  pr-preview.yml               on PR to main: dry run listing what will publish
  publish-powerbi.yml          on push to main: publish changed model -> refresh -> publish changed reports
.github/pull_request_template.md
```

## How it decides what to publish

- `git diff` between the previous `main` commit and the merge commit, limited to `src/sessions/`.
- Each changed file maps to its `*.SemanticModel` or `*.Report` folder; `.pbi/` and `TMDLScripts/` are ignored.
- Target item: the ID in `deploy/items.json`, else the item with the same display name.
  Anything with no match fails the run, unless the manual run has `allow_create` ticked.
- All targets are checked before anything is published.
- The model publishes first and is refreshed; a failed publish or refresh stops the run before any report is touched.
- Existing items are updated in place (same ID).
- Reports bound `byPath` are rewritten to `byConnection` against the published model; `byConnection` reports publish unchanged.
- `definition.dev.pbir` / `definition.prod.pbir` are never uploaded. Deleted items are never removed from the workspace.

## Setup checklist

| # | Step | Who |
|---|------|-----|
| 1 | Entra App Registration + client secret, added to security group | Entra admin |
| 2 | Tenant setting "Service principals can call Fabric public APIs" for that group | Fabric admin |
| 3 | App added as Member of the workspace | Workspace admin |
| 4 | App added as User on the gateway connection (real model only) | Gateway connection owner |
| 5 | GitHub environment `powerbi-devtest` with secrets `AZURE_TENANT_ID`, `AZURE_CLIENT_ID`, `AZURE_CLIENT_SECRET`, `PBI_WORKSPACE_ID` | Repo admin |
| 6 | Branch protection on `main`: PR + 1 approval, status check "Power BI publish preview" | Repo admin |

Run **Actions > Power BI connection check** after each step; it ticks off what works and names what is missing.

## Local dry run

```
python deploy/deploy.py --all --dry-run
python deploy/deploy.py --base <old-sha> --head HEAD --dry-run
```
