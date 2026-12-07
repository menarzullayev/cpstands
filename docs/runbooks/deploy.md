# Runbook: deploy to the home PC

The bot runs as a Docker Compose stack (`db`, `migrate`, `bot`) on the maintainer's PC.
Only one instance may poll Telegram: stop any `uv run python -m cpstands run` before deploying.

## Manual (the path in use)

From the checkout on the PC, on the commit to deploy (normally `main` after CI is green):

```bash
git pull --ff-only
```

```bash
docker tag cpstands:latest cpstands:previous
```

```bash
GIT_SHA=$(git rev-parse HEAD) docker compose up -d --build
```

```bash
curl -s http://127.0.0.1:9180/readyz     # ready, commit, checks
```

The deploy is done when `/readyz` answers `ready: true` and its `commit` equals
`git rev-parse HEAD`. If it does not, roll back (below).

Secrets live in `.env` (or the file named by `CPSTANDS_ENV_FILE`), never in the repository.

## No deploy workflow

There is no deploy workflow. The self-hosted runner of ADR-015 was never registered, and on
2026-12-07 the owner chose to keep deploys manual on the PC and removed `deploy.yml`
(ADR-015 superseded). An SSH deploy from GitHub-hosted runners comes back when the bot
moves to a server.

## Rollback

```bash
docker tag cpstands:previous cpstands:latest
docker compose up -d --no-build bot
```

## Checks after a deploy

- `/readyz` answers 200 with the expected `commit`
- `/status` to the bot (owner only) shows the source ok and no open operator alerts
- `docker compose logs --tail 50 bot` has `bot_started` and no `*_failed` events
