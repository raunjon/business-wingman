# Staging and PR previews

Wingman runs on a staging server, apart from anything else hosted there. `example.com` below stands for the
domain in `PREVIEW_DOMAIN`:

| What | URL | Built by |
| --- | --- | --- |
| master | https://wingman.example.com | `.github/workflows/deploy-staging.yml`, on every push to master |
| each open PR | https://bw-&lt;n&gt;.example.com (`pr-<n>` if the branch has no BW number) | `.github/workflows/preview.yml`; removed when the PR closes |

Both are skipped until the branch has a `Dockerfile` (BW-23). Each container gets its own SQLite database on a
Docker volume: a preview's is deleted with it, master's survives redeploys. All of them read one `.env` on the
server (fake drafter by default) and serve `wingman serve` on port 8000, with `/healthz` as the health check.

**A new preview starts from a copy of master's data.** When a preview gets a fresh volume (its first deploy, or
another branch taking over its slot), `preview.sh` copies master's `wingman.db` into it before it starts, with
`wingman copy-db` run from the preview's own image: a consistent snapshot, master's file opened read-only. Later
pushes keep the preview's own data. The copy is the preview's alone: its migrations, worker and fake drafts never
reach master's database, and previews never hold master's WhatsApp secrets, so nothing they do reaches a lead.
It starts empty instead when master has no data yet, when master's schema is newer than the branch knows (a branch
behind master: rebase it, then close and reopen the PR or remove the preview, to get a fresh copy), or for a
branch from before this change. Set `PREVIEW_COPY_STAGING_DATA=no` in `.env` to keep previews empty.

The copy holds master's real leads (names, numbers, messages), so every preview shows them, behind the dashboard
password.

## On the server

```
/var/www/docker/wingman/
├── preview.sh     copy of deploy/preview.sh
├── .env           from deploy/preview.env.example (chmod 600)
├── master.env     optional: master's own secrets, e.g. the WhatsApp number (chmod 600; previews never read it)
└── knowledge/     optional: the knowledge folder master runs on (never in this repo)
~/actions-runners/wingman/   self-hosted runner for raunjon/business-wingman, label wingman-staging
```

**Knowledge.** If `knowledge/` exists, master mounts it read-only over the image's eventco example, so it
survives redeploys. Each deploy runs `wingman check` on it first and leaves the running container alone if that
fails. To change it, replace the files and press **Reload** on the Settings page (or
`docker restart wingman-wingman`). Previews always use the example knowledge built into their image.
If its `settings.yaml` sets `offerings_url`, the offerings are fetched from that API (with `OFFERINGS_API_TOKEN`
from `.env`) on start, on Reload and every five minutes, and the deploy check fetches them too; the last
accepted copy is kept on master's data volume. A system that sends the offerings itself (`PUT /api/offerings`)
replaces both, with no `offerings_url` and no token.

**WhatsApp.** The staging number's settings go in `master.env`, never in `.env` (every preview reads `.env`,
and a pull request's code must not hold the number's token) and never in this repo:

```
WHATSAPP_ACCESS_TOKEN=...
WHATSAPP_PHONE_NUMBER_ID=...
WHATSAPP_BUSINESS_ACCOUNT_ID=...
WHATSAPP_APP_SECRET=...
WHATSAPP_VERIFY_TOKEN=...
```

Meta's webhook is `https://wingman.example.com/webhooks/whatsapp`; the rest of the setup is the README's
"Connect WhatsApp". After changing `master.env`, redeploy master (re-run the latest *Deploy staging* workflow) or
run `./preview.sh staging <checkout>` on the server; `docker restart` keeps the old settings.

```
cd /var/www/docker/wingman
./preview.sh list
./preview.sh down bw-23
docker logs --tail=50 wingman-bw-23
```

After changing `deploy/preview.sh`, copy it to the server:
`scp deploy/preview.sh <user>@<staging-server>:/var/www/docker/wingman/preview.sh`.

**Routing** reuses a Traefik that already runs on the server, with a wildcard `*.example.com` reaching it (a
Cloudflare tunnel, say): the containers join its Docker network and carry `traefik.*` labels. Three settings say
which, and `preview.sh` refuses to deploy without them:

| Setting | Example |
| --- | --- |
| `PREVIEW_DOMAIN` | `example.com` |
| `PREVIEW_NETWORK` | `staging_default` |
| `PREVIEW_TRAEFIK_CONTAINER` | `staging-traefik-1` |

Set them as repository variables (Settings > Secrets and variables > Actions > Variables), which the workflows
pass in, or in the server's `.env`; a repository variable wins when both are set.

## Security: this repo is public

The runner has the Docker socket, which is root on the staging server, and a pull request's workflow runs the
PR's own copy of the workflow files. The workflows skip fork PRs, but a fork can edit that check away, so the real
guard is the repo setting **Actions > General > Approval for running fork pull request workflows: Require approval
for all external contributors**. Never approve a fork's run without reading everything under `.github/` and
`deploy/` in it, and never use this runner from a `pull_request_target` workflow.
