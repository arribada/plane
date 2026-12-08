# Rolling back plane.arribada.org

There was no rollback procedure. `grep -rn -i rollback` over this repository returned three
hits, none of them one. The two `rollback-*` images on the droplet are hand-made and
undocumented — genuine, but nobody except the person who tagged them could say what they
were, because **every backend image on that machine has `Labels: null`**.

This file is the procedure. Read the whole of §1 before touching anything: on this instance
a rollback of the code is not automatically a rollback of the database, and one of the two
directions is irreversible.

---

## 0. Facts you need before you start

|                |                                                                                                                                      |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------------ |
| Host           | `157.245.42.241`, `plane.arribada.org`                                                                                               |
| Compose file   | `/opt/arribada-platform/tools/docker-compose.plane.yml` (the one inside `/opt/plane-fork` is a **decoy**)                            |
| Env file       | `/opt/arribada-platform/tools/.env.plane`                                                                                            |
| Fork checkout  | `/opt/plane-fork` — remote is `arribada`, **not** `origin` (`origin` is upstream makeplane)                                          |
| Served tags    | compose pins `makeplane/plane-backend:${PLANE_RELEASE}` and `makeplane/plane-frontend:${PLANE_RELEASE}`, with `PLANE_RELEASE=v1.3.1` |
| Backend build  | on the **droplet** (`/opt/plane-fork/build-be.sh`), not in CI                                                                        |
| Frontend build | in **CI**, `workflow_dispatch` with `build_web: true`, downloaded as a tar artifact                                                  |

**`docker ps` will not tell you what is running.** The fork's images are re-tagged
`makeplane/plane-*:v1.3.1`, so `docker ps` shows an upstream name for our code. Resolve the
image id instead:

```bash
docker inspect arribada-plane-api-1 --format '{{.Image}}'
docker images --no-trunc --format '{{.ID}} {{.Repository}}:{{.Tag}}' | grep <that id>
```

From the next build onwards, `docker inspect <image> --format '{{index .Config.Labels "org.opencontainers.image.revision"}}'`
answers it directly — `.github/workflows/arribada-build.yml` now stamps the commit as an OCI
label, and `TAG` defaults to the commit SHA instead of overwriting `v1.3.1-arribada.1` on
every push.

### Which image is which commit

Labels only exist on images built after this change, so for anything older this table is the
record:

| Image                                                 | Image id                 | Commit                      | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| ----------------------------------------------------- | ------------------------ | --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `arribada/plane-backend:v1.3.1-arribada.152`          | `5c56edbac450`           | `bac1e3b025`                | **currently served** (api, worker, beat-worker), built on the droplet 2026-12-08 11:49 UTC; cost policy + project-name refusals in words + wiki `invalid_name`. **Carries migration `0048`** (two NOT NULL columns on `arribada_project_schedule`, NO database default): rolling the code back to `.151` without `migrate arribada 0047` first makes every new schedule INSERT fail. `0047` drops the two columns (the per-project cost switches set since are lost; nothing else). Dump `/opt/backups/archive/plane-db-predeploy-152-2026-12-08_120104.sql.gz`. OCI revision label present |
| `arribada/plane-backend:v1.3.1-arribada.151`          | `bcd0d7bc1874`           | `6c34e217a1`                | served 2026-11-15 to 2026-12-08; **the roll-back target for `.152`** (after `migrate arribada 0047`); built on the droplet 2026-11-15 16:07 UTC; the full-fork review of 2026-11-15 (lead takeover, plan guard on v1, leaderless fallback, expense dating, GitHub routing, logger task). **No migration**; dump `C:/Program Files/Git/opt/backups/archive/plane-db-predeploy-151-2026-11-15_161358.sql.gz`. OCI revision label present                                                                                                                                                      |
| `arribada/plane-backend:v1.3.1-arribada.150`          | `b00da3f9598a`           | `4574f21783`                | served 2026-11-03 to 2026-11-15; **the roll-back target for `.151`**; the wiki secret holder is exempt from the anonymous throttle. **No migration**. OCI revision label present                                                                                                                                                                                                                                                                                                                                                                                                            |
| `arribada/plane-backend:v1.3.1-arribada.149`          | `b580f753899a`           | `3340de05a9`                | served 2026-11-03 ~15:00-18:45 UTC; **the roll-back target for `.150`**; wiki-projects endpoints (secret `WIKI_PROJECT_LINK_SECRET`) and the Create-the-wiki-project session endpoints. No migration                                                                                                                                                                                                                                                                                                                                                                                        |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.152` | `f72a6d175779`           | `bac1e3b025`                | **currently served** frontend (2026-12-08); cost breakdown and effort-gap modals, project-name refusal messages. CI run 48053321099 (dispatch). Roll back to `.151` together with the backend                                                                                                                                                                                                                                                                                                                                                                                               |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.151` | `daff3601d5a7`           | `6c34e217a1`                | served 2026-11-15 to 2026-12-08; **the roll-back target for `.152`**; gantt gestures honour the lock, expense "Incurred on", failed reads say so. CI run 43733676739 (dispatch). Roll back to `.149`                                                                                                                                                                                                                                                                                                                                                                                        |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.149` | `a523eb3680eb`           | `3340de05a9`                | served 2026-11-03 to 2026-11-15; **the roll-back target for `.151`**; "Create the wiki project" button in the Pages panel. CI run 41659415706                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `arribada/plane-backend:v1.3.1-arribada.146`          | `17ad038142fc`           | `db09bfb85c`                | served 2026-10-07 to 2026-11-03; **the roll-back target for `.149`** (before the wiki project link), built on the droplet 2026-10-07 07:42 UTC; work items can be filed under a completed sprint. **No migration**. OCI revision label present                                                                                                                                                                                                                                                                                                                                              |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.148` | `e3e738bed758`           | `b6b9912cbe`                | served 2026-10-19 to 2026-11-03; **the roll-back target for frontend `.149`**; resize grips no longer covered by the dependency dot; multi-day deliverables carry a diamond on their bar. CI run 39215865526                                                                                                                                                                                                                                                                                                                                                                                |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.147` | `a6a98d8c2e88`           | `ca5590f38b`                | served 2026-10-19 for ~40 min; **the roll-back target for `.148`**; timeline store reset moved to a layout effect (no more Oct -> Jun jump, bars no longer shifted). CI run 39214158551                                                                                                                                                                                                                                                                                                                                                                                                     |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.146` | `72aac5f5141e`           | `db09bfb85c`                | the roll-back target for `.147`; completed sprints in the cycle dropdown and as kanban drop targets; CI run 37588912565, artifact loaded 2026-10-07                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `arribada/plane-backend:v1.3.1-arribada.145`          | `d91de4394657`           | `7a7d971dbc`                | the previous serve; **the roll-back target for `.146`** (api, worker, beat-worker), built on the droplet 2026-09-28 05:20 UTC; MCP plan grant, `_integration_guard`; carries migration `0047` (two defaulted booleans, no `RunPython` CALL)                                                                                                                                                                                                                                                                                                                                                 |
| `arribada/plane-backend:v1.3.1-arribada.144`          | `12b96cd4a90e`           | `042eca7c0d`                | the previous serve; **the roll-back target for `.145`**; OAuth revocation + `/oauth/connections`; CSRF failures now 403; timezone-leak fix. **No migration**                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `arribada/plane-backend:v1.3.1-arribada.143`          | `82057e4c1ec5`           | `591174d297`                | the previous serve; **the roll-back target for `.144`**. Same migration set as `.142`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `arribada/plane-backend:v1.3.1-arribada.142`          | `603c4690dfc9`           | `9f65c443bc`                | MCP OAuth 2.1; migration `0046`; **the deploy that changed `plane_proxy`** — see below. Its consent form had no CSRF token, so the flow 403'd on Authorise; do not roll back TO this one                                                                                                                                                                                                                                                                                                                                                                                                    |
| `arribada/plane-backend:v1.3.1-arribada.141`          | `f2000b8324c9`           | `8d4eb530cb`                | former serve, built on the droplet 2026-09-14 17:35; MCP server; carries migration `0045`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `arribada/plane-backend:v1.3.1-arribada.140`          | `25c390d985ab`           | `5d03d63060`                | the MCP deploy an hour earlier; `0045` was applied by THIS one                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `arribada/plane-backend:v1.3.1-arribada.135`          | `d8d2186051d5`           | `b131d52c4e`                | the previous serve; **the roll-back target for the MCP deploy**                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.145` | `88edb60c642e`           | `403948a762`                | the previous serve; **the roll-back target for `.146`**; the External edits switch; CI run 36381166398, artifact loaded 2026-09-28 (5-day retention)                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.139` | `b243b5f81eac`           | `f9c01bdd3c`                | the previous serve; **the roll-back target for `.145`**; untouched by the MCP deploy, which was backend-only                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.114` | `-`                      | `1db0363e85`                | former frontend serve; free-canvas dashboard + multi project widgets; CI loaded 2026-08-24; **roll-back target is `.111`**                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.110` | `f5ed42ff0779`           | `ad4ad3782c`                | previous serve (**roll-back target for `.114`**); fix free-drag stickies snap-back (stale mobx memo)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.109` | `-`                      | `15283d9041`                | previous serve (**roll-back target for `.110`**); work-item project name + hide docked sticky preview when floating                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.108` | `ef383081f343`           | `aa1df053d8`                | previous serve; configurable per-project widget; CI artifact loaded 2026-08-19                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.107` | `d1f82fd628fe`           | `748bfa345f`                | previous frontend serve (**roll-back target for `.108`**); two-column drag-drop Home layout; OCI revision label present                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.106` | `0c558e199139`           | `24434dd7ef`                | previous frontend serve (**roll-back target for `.107`**); stickies hide-all + translucency; my-tasks "+"; OCI revision label present                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.105` | `dd96c7a401a2`           | `53aa7b643e`                | older frontend serve; stickies floating overlay (v1); OCI revision label present                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.104` | `1e5230bfc1ad`           | `2dda93197b`                | previous frontend serve (**roll-back target for `.105`**); Home my-tasks refresh (peek-close + button); OCI revision label present                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.103` | `79f576735eb5`           | `dab8d3f293`                | previous frontend serve (**the roll-back target for `.104`**); calendar duration bars + collapsible portfolio controls; OCI revision label present                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `arribada/plane-backend:31608607b1`                   | `41c2e1c34113`           | `31608607b1`                | **currently served backend** (= `makeplane/plane-backend:v1.3.1`), MyWorkEndpoint start_date+state; built on the droplet 2026-08-19; OCI revision label present. **The `.90` image below is its rollback target.**                                                                                                                                                                                                                                                                                                                                                                          |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.102` | `991cb8292461`           | `3480aaf0d5`                | previous frontend serve; **the frontend roll-back target for the `.103` deploy**; drag-to-un-nest + in-dropdown create                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.101` | `b79573b3469b`           | `cb28c2ed9f`                | previous serve; **the frontend roll-back target for the `.102` deploy**; milestone + auto-select + drag-to-nest                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.100` | `2a487692f76b`           | `dfb55ab323`                | previous serve; **the frontend roll-back target for the `.101` deploy** (esp. if drag-to-nest misbehaves); inline sprint/module create                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.99`  | (built, may be unloaded) | `6fea7ba658`                | Home my-tasks peek; the `.100` tree contains it, so `.100` was deployed directly                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.98`  | (built, may be unloaded) | `ef58520e7a`                | discipline+effort at creation; contained in `.100`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.97`  | `70ae4ec9baeb`           | `e34286014c`                | quick-add full-modal button; **the frontend roll-back target for the `.100` deploy** (last serve before it)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.96`  | `7c86b64a045d`           | `dfe3b539bb`                | gantt status dot; older serve; OCI revision label present                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.95`  | `61c7cb867329`           | `8c73cb6ac8`                | login correction; older serve; OCI revision label present                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.94`  | `9ade7a9552a4`           | `e7ee0d36be`                | older frontend serve; OCI revision label present                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.93`  | `cd36c65d2f45`           | `06bf6626d0`                | older frontend serve; OCI revision label present                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.92`  | `be1449169e9f`           | `f8902dcd15`                | older frontend serve; OCI revision label present                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.91`  | `d618eb235591`           | `386e622001`                | older frontend serve; OCI revision label present                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `arribada/plane-backend:v1.3.1-arribada.90`           | `6a0c7e1faffd`           | `aa13efe486`                | **the backend roll-back target** (served `.90`→`.102`; superseded by `31608607b1` on 2026-08-19). Built on the droplet 2026-08-12 16:49. To roll the backend back: `docker tag 6a0c7e1faffd makeplane/plane-backend:v1.3.1` + recreate api/worker/beat                                                                                                                                                                                                                                                                                                                                      |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.90`  | `d37d47244cf4`           | `aa13efe486`                | older frontend serve; OCI revision label present                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `arribada/plane-backend:v1.3.1-arribada.89`           | `7d7b3e85559a`           | `c77edfad9e`                | older backend serve, built on the droplet 2026-08-12 10:45                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.89`  | `976196a923c8`           | `c77edfad9e`                | the previous serve; pair with the backend above; CI artifact of run 31588685459 (past its 5-day window — may be gone)                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `arribada/plane-backend:v1.3.1-arribada.88`           | `950d044e64c0`           | `e75cd9a12f`                | one before that, built 2026-08-10 07:10                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.88`  | `d2afafdd41ad`           | `e75cd9a12f`                | one before that; pair it with the backend above                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `arribada/plane-backend:v1.3.1-arribada.87`           | `59d2c947c519`           | `170c639e7b`                | one before that                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `arribada/plane-frontend:v1.3.1-arribada.87`          | `7bbff227cf0b`           | `170c639e7b`                | one before that; pair it with the backend above                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `arribada/plane-backend:rollback-94f7adddea`          | `0bc09cf9a567`           | `94f7adddea`                | also tagged `v1.3.1-arribada.5`; **the rollback target**                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `arribada/plane-frontend:rollback-94f7adddea`         | `6a65bd4702e1`           | `94f7adddea`                | also tagged `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.85`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `arribada/plane-backend:rollback-20260730`            | `e2ce98341ca1`           | (undated, pre-`94f7adddea`) | older escape hatch, provenance not recorded                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `arribada/plane-frontend:rollback-20260730`           | `a60822d87386`           | (undated)                   | also tagged `v1.3.1-arribada.1`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |

Why the numbered tags cannot be trusted as history: `v1.3.1-arribada.5` is dated 2026-08-05,
five days _after_ `.4`, and `.77`, `.78`, `.79` and `.80` are all the single image id
`9aac79315fc7`. The tag was a counter somebody typed, and CI's default overwrote `.1`
whenever anyone pushed. Go by image id.

> ### ⚠️ The registry story — corrected 2026-08-10
>
> An earlier version of this file said **`ghcr.io/arribada/plane-backend` is EMPTY** and
> that the backend's push step "fails on a ghcr credential that 403s". **Both claims are
> wrong**, and believing them during an incident would send you to rebuild from source
> when a good image was one `docker pull` away. What is actually true:
>
> **The backend IS in ghcr — roughly 49 tags, including the one serving production.**
> `.github/workflows/arribada-build.yml` pushes it on every push to `arribada/main`:
> the "Push image" step is `docker/build-push-action@v6` with `push: true` and
> `tags: ghcr.io/arribada/plane-backend:${TAG}`. Proven from the CI job logs, not
> inferred. The push succeeds; nothing 403s in CI, which authenticates with the job's
> own `secrets.GITHUB_TOKEN`.
>
> **The real problem is that the droplet cannot READ ghcr.** Its credential is a `gho_`
> OAuth token carrying `gist, repo, workflow` and **no package scopes at all**. Reproduce
> it from anywhere holding that token:
>
> ```bash
> curl -s -H "Authorization: Bearer $TOKEN" \
>   https://api.github.com/orgs/arribada/packages/container/plane-backend/versions
> # {"message":"You need at least read:packages scope to get a package's versions.", ... 403}
> ```
>
> That is why the backend is built **on the droplet** rather than pulled, and why the
> deploy path never depends on a registry read. It is a missing-scope problem, not a
> missing-image problem. **Fix: issue a token with `read:packages`** (a PAT or a
> fine-grained token with package read on the org) and `docker login ghcr.io` with it —
> then every backend rollback target becomes pullable and the droplet's disk stops being
> the only copy.
>
> **The FRONTEND is the genuine gap.** It stopped being pushed to ghcr on **2026-07-18**
> (`c233e5874e`, then `850fa62bca`). The `web` job now builds with
> `outputs: type=docker,dest=/tmp/frontend-image.tar` and uploads the gzipped tar via
> `actions/upload-artifact` with **`retention-days: 5`** — it never pushes. The ghcr-style
> name in the table above (`ghcr.io/arribada/plane-frontend:v1.3.1-arribada.88`) is only
> the tag baked _inside_ that tar; **there is no such image in the registry**. So a
> frontend older than five days exists **only** in this droplet's `/var/lib/docker`, and
> past that window rolling the frontend back means re-running the workflow at the old
> commit. Until the frontend is pushed again, `docker save` the frontend rollback images
> somewhere off the droplet.
>
> **`/opt/plane-fork/build-be.sh` on the droplet repeats the same disproven claim** in its
> comments. It cannot be edited from the repository — fix it in place on the droplet, or
> trust this file over it. Any `ghcr.io/...` name in the table below is the tag baked into
> a local image; for the frontend it does **not** imply a registry copy.

> ### ⚠️ There are no DigitalOcean droplet backups
>
> Droplet backups are **deliberately not enabled** on `157.245.42.241`. Nothing snapshots
> this machine. `/opt/backups/images/` — and every pre-deploy dump in
> `/opt/backups/archive` — sits on the **same disk as the data it protects**, so a disk or
> droplet loss takes the database, the uploads, the images and the backups together.
>
> **A monthly manual download to a workstation is the only off-machine copy.** It is not
> automated and nothing will remind you. Pull at minimum the newest pre-deploy dump, the
> matching uploads tarball, and a `docker save` of the current + rollback images.

---

## 1. Decide: code only, or code **and** database?

> **2026-09-28, the plan-grant deploy (`.145`, backend and frontend).** One migration,
> `0047_mcp_plan_grant`: two `AddField`s (`allow_plan` on `arribada_mcp_token`,
> `granted_plan` on `arribada_mcp_authorization_code`), both `BooleanField(default=False)`.
> **No `RunPython` call**, checked in the §5 form with the positive control: matching the
> CALL `migrations.RunPython(` finds 0 in `0047` and 2 in `0038`. The bare word does appear
> in `0047`, in its docstring, so the one-line `grep -l RunPython` in
> `plane-predeploy-dump.sh`'s header reports it: a false positive. A dump was taken anyway:
> `/opt/backups/archive/plane-db-predeploy-145-2026-09-28_051954.sql.gz`.
>
> Code-only rollback is safe in both halves: `.144`'s code never reads the two columns.
> Backend: `docker tag arribada/plane-backend:v1.3.1-arribada.144 makeplane/plane-backend:v1.3.1`
>
> - `--force-recreate --no-deps api worker beat-worker`. Frontend: `docker tag
ghcr.io/arribada/plane-frontend:v1.3.1-arribada.139 makeplane/plane-frontend:v1.3.1` +
>   `--force-recreate --no-deps web`. `plane_proxy` is untouched by this deploy. Rolling back
>   the backend alone after someone has turned External edits on as a workspace admin leaves
>   the flag on (it is data); only the guard on who may flip it goes back to lead-only.

> **2026-09-14, the five-points deploy (`.144`).** **No migration at all** — `0046` is still
> the head. So this one is code-only in both directions: re-tag `.143` and force-recreate,
> nothing to dump and nothing to strand. `plane_proxy` is untouched too, unlike `.142`.
>
> One behaviour change to know about when judging a rollback: `.144` makes a CSRF failure
> answer **403** instead of **200**. Rolling back restores the 200, which is the defect, not
> a safe state — a refused request reporting success. Prefer rolling forward.

> **2026-09-14, the OAuth deploy (`.142`).** One migration, `0046_mcp_oauth`: two
> `CreateModel`s and four `AddField`s, every column nullable or defaulted, **no
> `RunPython`** (checked in the §5 form, with the positive control — the same loop finds 2
> in `0038_one_discipline_one_expense.py`). Safe to strand on a code-only rollback:
> `.141`'s code never reads `kind`, `client_id`, `refresh_hash` or
> `refresh_token_expires_at`, and the two new tables stay empty until somebody authorises a
> connector. Pre-deploy dump:
> `/opt/backups/archive/plane-db-predeploy-2026-09-14_185701.sql.gz`, `gzip -t` clean and
> carrying the `PostgreSQL database dump complete` marker.
>
> **THIS DEPLOY ALSO CHANGED THE PROXY, and a rollback that forgets it leaves the routes
> pointing at Django endpoints that no longer exist.** `plane_proxy` now mounts
> `/opt/arribada-platform/tools/plane-proxy/Caddyfile`, which adds two lines sending
> `/.well-known/oauth-*` and `/oauth/*` to `api:8000`. To roll back completely:
>
> ```bash
> cd /opt/arribada-platform/tools
> docker tag arribada/plane-backend:v1.3.1-arribada.141 makeplane/plane-backend:v1.3.1
> cp plane-proxy/Caddyfile.orig plane-proxy/Caddyfile      # or drop the volume line
> docker compose -f docker-compose.plane.yml --env-file .env.plane >   up -d --force-recreate --no-deps api worker beat-worker plane_proxy
> ```
>
> Leaving the proxy lines in place while rolling the backend back is harmless — they route
> to an `api` that answers 404 on those paths, which is what it did before any of this.

> **2026-09-14, the MCP deploy (`.140` then `.141`).** One migration, `0045_mcp_token`,
> **pure DDL, no `RunPython`** — two `CreateModel`s and nothing else. Both tables are new
> and nothing outside `plane/arribada/mcp*.py` reads them, so rolling the code back to
> `.135` and leaving the migration applied is safe and is the recommended direction: two
> empty-ish tables the old code has never heard of cost nothing.
>
> The `RunPython` check was run in the §5 form (read from the object database, match the
> CALL) **and proved with a positive control first** — the same loop over every migration
> in the app finds five that DO contain `RunPython` (`0013`, `0014`, `0023`, `0038`,
> `0041`), so a "no RunPython" answer from it means something. Note the file is
> `0038_one_discipline_one_expense.py`; `0038_one_discipline_per_issue.py` is a
> plausible-sounding name that does not exist, and asking the grep about it returned a
> confident 0.
>
> Pre-deploy dump, taken and verified beyond `gzip -t`:
> `/opt/backups/archive/plane-db-predeploy-2026-09-14_172059.sql.gz` — ends with
> `PostgreSQL database dump complete`, md5 `6a98a51f62a18d353762a7ff9b254347`,
> 667,849 bytes compressed / 3,606,858 raw, 136 `COPY` blocks.
>
> **That is half the size of the August dumps, and it is not a truncated dump.** Both have
> the same 136 `COPY` blocks; the difference is `api_activity_logs`, which held 1,151 rows
> in August and holds 0 now. The real data matches the live database exactly — 947 issues
> and 54 projects in both. Checked rather than shrugged at, because "the backup got
> smaller" is the sentence that precedes finding out it was empty.
>
> 0 invalid indexes in the database after the deploy (`pg_index.indisvalid`).

> **2026-08-18 (frontend `.100`).** Current serve `.100` = `dfb55ab323` (inline sprint/module
> create). `.97`–`.100` (quick-add full-modal button, discipline+effort at creation, Home
> my-tasks peek, inline create) shipped in one deploy of `.100`, whose tree contains them;
> `.98`/`.99` were never served alone, so the roll-back target is **`.97`** = `70ae4ec9baeb`.
> All frontend-only, **no migrations**. Backend still `.90`.
>
> **2026-08-18 (frontend `.96`).** Current frontend serve is `.96` = `dfe3b539bb` (gantt
> status dot). `.95` = `8c73cb6ac8` (login correction: the "GitLab" button IS the Arribada
> dashboard SSO — restored + rebranded, GitHub/Gitea buttons dropped). `.94` = `e7ee0d36be`
> (expense editing, currency default, mobile pass 2). All three are frontend-only, **no
> migrations**. Rollback is pure `docker tag <target-id> makeplane/plane-frontend:v1.3.1` +
> `--force-recreate web`; targets in the table above. Backend still the `.90` image.
>
> **2026-08-18 (frontend `.93`).** `.93` = `06bf6626d0` (safe responsive pass, frontend-only).
>
> **2026-08-17 (frontend `.92`).** The frontend serve `.92` = `f8902dcd15`
> (the bottom-right build-version badge). `.91` = `386e622001` was the home-quickstart link
> fix. Both are frontend-only and carry **no migrations** — a `.92 → .91` (or `→ .90`)
> frontend rollback is pure `docker tag` + `--force-recreate web`, no DB action. The backend
> was not rebuilt for either and remains the `.90` image; the migration notes below (for
> `aa13efe486`) still describe the deployed backend.
>
> **2026-08-17 (reconciled).** Backend `aa13efe486` carries **two**
> migrations on top of `.89`: `0042` and `0043`. **Both are safe to strand on a rollback and
> neither needed a pre-deploy dump** — read them, do not grep them (`grep -l RunPython` over
> these two files gives a FALSE positive, matching the word in each docstring's prose; there
> is no `RunPython` in either).
>
> - `0042_project_schedule_external_edits` — `AddField`, a boolean `external_edits`
>   `default=False`. Schema only, reversible, safe to strand. Rolling code back to `.89`
>   just drops the answer to a question `.89`'s code never asks.
> - `0043_issue_external_source_index` — `RunSQL` `CREATE INDEX CONCURRENTLY` (partial, on
>   `issues (project_id, external_source) WHERE external_source IS NOT NULL`), `atomic=False`.
>   Reversible via `DROP INDEX CONCURRENTLY`; leaving it applied under `.89` costs nothing.
>   If ever reported failed, check for an INVALID index and drop it (see §2's index query).
>
> So a `.90 → .89` code rollback needs **no** database action. `git diff --name-only
c77edfad9e..aa13efe486 -- apps/api/plane/arribada/migrations/` lists `0042`+`0043`; both
> are schema/DDL only.

> **2026-08-12.** `c77edfad9e` (`.89`) carries **two** migrations, `0040` and `0041`.
>
> - `0040_project_schedule_lead_only_edits` — `AddField`, a boolean with `default=False`.
>   Schema only; safe to strand.
> - `0041_project_wiki_doc_drive_links` — `AddField` **plus a `RunPython`** that copies each
>   existing `google_drive_url` into the new `google_drive_links` list. Unlike `0038` and
>   `0014` this one has a **real reverse** (`list_to_single`), which rewrites
>   `google_drive_url` from `links[0]["url"]`. The stated caveat is that reversing a row
>   that has since gained a SECOND link keeps the first and drops the rest — a `CharField`
>   cannot hold three URLs.
>
> So rolling the code back to `.88` and leaving both applied is safe: `google_drive_url` is
> never dropped, it is kept as a derived mirror, and `.88`'s code still reads it.
>
> Measured on production at the moment of the deploy: 22 `arribada_project_wiki_doc` rows,
> 9 with a non-empty `google_drive_url`, 9 with links afterwards, **0** rows where
> `links[0].url` disagreed with the column. All 6 `arribada_project_schedule` rows took
> `lead_only_edits = false`, so nobody lost the timeline at the moment the image rolled.
>
> Pre-deploy dump, taken and verified before migrating:
> `/opt/backups/archive/plane-db-predeploy-2026-08-12_104407.sql.gz` — `gzip -t` clean, ends
> with `PostgreSQL database dump complete`, 1,232,152 bytes compressed / 7,252,433 raw,
> md5 `0f5b85b15ffde41481ca505ea5109e1e`, and both affected tables present in it.
>
> ⚠️ **The §5 recipe below has a trap this deploy walked into.** `git diff --name-only
<old>..<new> -- .../migrations/ | xargs -r grep -l RunPython` greps the **working tree**,
> so if `/opt/plane-fork` is still checked out at the OLD commit the new migration files do
> not exist yet and the grep finds nothing — it reports "no RunPython" for a deploy that has
> one. Either check out the new commit first, or read the file out of the object database:
> `git show <new>:<path> | grep -q RunPython`.

Run this against the commit that is actually deployed:

```bash
cd /opt/plane-fork
git diff --name-only <target-sha>..<deployed-sha> -- apps/api/plane/arribada/migrations/
```

If that is empty, you are in the easy case — skip to §2.

If it is not empty, the question is what those migrations _did_. A schema-only migration
(`AddField`, `AddIndex`) is reversible and harmless to leave applied. A `RunPython` may not
be:

```bash
git diff --name-only <target>..<deployed> -- apps/api/plane/arribada/migrations/ \
  | xargs -r grep -l RunPython
```

### The state as of 2026-08-08

Rolling back to `94f7adddea` leaves **exactly one** migration applied ahead of the code:
`0038_one_discipline_one_expense`, applied 2026-08-08 09:28:36 UTC. `94f7adddea` contains
migrations up to `0037`; `0038` arrived with `0cbf11817e`.

**Leave `0038` applied.** Do not reverse it. Its `RunPython`s reverse to a documented `noop`:

> _"Backwards: the constraints come off, and neither deletion can be undone."_

So `migrate arribada 0037` drops the unique indexes and gives nothing back — you would lose
the constraint and keep none of the data. There is nothing to gain and a guarantee to lose.

**Code-back / DB-forward is survivable, and lossy in one specific way.** `0038` replaced
`UNIQUE(issue, role)` on `arribada_issue_role` with `UNIQUE(issue)`. The code at
`94f7adddea` writes disciplines with
`IssueRole.objects.bulk_create(new_roles, batch_size=100, ignore_conflicts=True)`
(`views.py:3599` and `:4383` at that commit), having filtered only against roles the issue
_already has by name_. Under the old two-column index that legitimately added a **second,
different** discipline to a work item. Under `UNIQUE(issue)` the same insert conflicts on
`issue` alone, and `ignore_conflicts=True` swallows it: **the write silently does nothing and
the endpoint still reports success.**

Concretely, while rolled back: applying an assistant plan, or the blueprint that creates work
items, cannot give a discipline to a work item that already has one. It will not error. It
will not warn. Nothing else in `0038` bites — nothing on this instance ever held two
disciplines for one issue (verified: 110 rows, 110 distinct `issue_id`, in the pre-migration
dump, and the same 110 ids live afterwards, so `keep_one_discipline` deleted nothing here).

**If you must also restore the database**, see §4. It is a destructive, whole-database
restore; there is no partial path.

---

## 2. Roll the code back

Nothing below rebuilds anything — both images are already on the disk.

```bash
cd /opt/arribada-platform/tools

# 1. Record what is running now, so you can go forward again.
docker inspect arribada-plane-api-1 --format '{{.Image}}'
docker inspect arribada-plane-web-1 --format '{{.Image}}'

# 2. Point the served tags at the rollback images. Compose serves the makeplane/* names;
#    re-tagging is the whole mechanism. Skip this and `docker ps` shows the tag you expect
#    while serving the code you are trying to escape.
docker tag arribada/plane-backend:rollback-94f7adddea  makeplane/plane-backend:v1.3.1
docker tag arribada/plane-frontend:rollback-94f7adddea makeplane/plane-frontend:v1.3.1

# 3. Recreate. --force-recreate is required: without it compose sees no change in the
#    compose file and does nothing at all.
docker compose -f docker-compose.plane.yml --env-file .env.plane \
  up -d --force-recreate --no-deps web api worker beat-worker

# 4. Verify — the image ids must now be the rollback ones, not the ones from step 1.
docker inspect arribada-plane-api-1 --format '{{.Image}}'
curl -s -o /dev/null -w '%{http_code}\n' https://plane.arribada.org/api/instances/
```

The `migrator` service is deliberately **not** in that list. It runs `migrate` on start; with
older code and a newer database it has nothing to do, but there is no reason to start it.

### Verify by observation, not by the tag

```bash
# a string that exists only in the version you rolled AWAY from must now be absent
docker exec arribada-plane-web-1 sh -lc \
  'grep -rl "<a literal string from the new build>" /usr/share/nginx/html/assets | wc -l'
```

Take that string **from the actual diff**. Inventing a plausible-sounding one has produced a
false "it worked" here before, and minified symbol names are not greppable — string literals
are.

### Uptime-Kuma

Monitor 4 is `https://plane.arribada.org/api/instances/` with the keyword
`"is_setup_done":true`, and monitor 8 (`plane stack`) is fed every 10 minutes by
`/root/uptime-kuma/ping-plane.sh`. Both should stay green throughout; monitor 4 will blip
DOWN for the recreation window, which is correct and is the point — the old monitor requested
the static SPA shell and reported `200 - OK` straight through a 48-second API outage on
2026-08-08.

---

## 3. Roll forward again

Exactly §2 with the image ids you recorded in step 1:

```bash
docker tag <recorded backend image id>  makeplane/plane-backend:v1.3.1
docker tag <recorded frontend image id> makeplane/plane-frontend:v1.3.1
docker compose -f docker-compose.plane.yml --env-file .env.plane \
  up -d --force-recreate --no-deps web api worker beat-worker
```

If the forward code needs migrations the database does not have, start `migrator` too, and
take a dump first (§5).

---

## 4. Restoring the database (last resort)

This replaces the **whole** database. Every change made since the dump is gone — including
anything users did between the dump and now. Do not do this to undo one migration.

```bash
# 1. Stop everything that writes, or the restore fights live traffic.
cd /opt/arribada-platform/tools
docker compose -f docker-compose.plane.yml --env-file .env.plane stop api worker beat-worker live

# 2. Dump what you are about to destroy. You will want it.
/opt/arribada-platform/tools/plane-predeploy-dump.sh before-restore

# 3. Restore. pg_dump output from this instance is plain SQL with CREATE/COPY, so it needs a
#    clean database to land in.
docker exec arribada-plane-plane-db-1 sh -c \
  'PGPASSWORD=$POSTGRES_PASSWORD psql -U $POSTGRES_USER -d postgres \
     -c "DROP DATABASE $POSTGRES_DB WITH (FORCE)" -c "CREATE DATABASE $POSTGRES_DB"'
zcat /opt/backups/archive/plane-db-predeploy-2026-08-08_090518.sql.gz \
  | docker exec -i arribada-plane-plane-db-1 sh -c \
      'PGPASSWORD=$POSTGRES_PASSWORD psql -U $POSTGRES_USER -d $POSTGRES_DB'

# 4. Start back up, with the code that matches that database.
docker compose -f docker-compose.plane.yml --env-file .env.plane start api worker beat-worker live
```

Uploads are separate — they live in MinIO, not Postgres. The matching
`plane-uploads-predeploy-*.tar.gz` sits next to the dump in `/opt/backups/archive`.

---

## 5. Before every deploy that carries a `RunPython` migration

**Run this. It is not optional.**

```bash
/opt/arribada-platform/tools/plane-predeploy-dump.sh
```

It dumps, checks the archive is non-trivial, checks `gzip -t`, checks for pg_dump's
`PostgreSQL database dump complete` marker (a truncated dump passes `gzip -t` quite happily),
and only then gives the file its final name. It writes to `/opt/backups/archive`, which the
nightly rotation never touches — `backup-tools.sh` walks `/opt/backups/tools` at
`-maxdepth 1` only.

How to know a deploy needs it:

```bash
cd /opt/plane-fork
git diff --name-only <deployed-sha>..<new-sha> -- apps/api/plane/arribada/migrations/ \
  | xargs -r grep -l RunPython
```

Any output at all means the deploy can destroy data that `migrate <previous>` will not give
back.

### The two migrations this rule exists for

- **`0038_one_discipline_one_expense`** — `keep_one_discipline` deletes `IssueRole` rows;
  `unlink_shared_expenses` nulls `ProcurementRequest.expense`. Reverse is `noop`, and the
  file says so. Applied on production 2026-08-08 09:28:36 UTC. The only dump from before it
  is
  `/opt/backups/archive/plane-db-predeploy-2026-08-08_090518.sql.gz`, taken 23 minutes
  earlier and now held outside the 14-day rotation. Verified: `gzip -t` clean, ends with
  `PostgreSQL database dump complete`, 7,187,989 bytes raw, md5 identical to the original.
  (It turned out to have cost nothing — 110 `IssueRole` rows before, the same 110 ids after
  — but that was luck, not design.)

- **`0014_merge_project_lead_role`** — ⚠️ **same irreversible shape, and there is no dump
  from before it.** `merge_backward` is `pass`; forward it rewrites
  `ProjectTeamMember.roles` in place and deletes `IssueRole` rows whose role collides after
  the rename. It has been in production since long before any of this, so which rows used to
  say "project lead" is simply not recorded anywhere. **Do not try to fix it** — there is
  nothing to reconstruct from. It is listed here so nobody plans a rollback that assumes it
  can be undone.

`0013_wiki_workspace_default` and `0023_versioned_baselines` also contain `RunPython`, but
both pass a real reverse function (`unrepoint`, `drop_carried_baselines`) rather than a
no-op.

---

## 6. What still has no rollback

- **The frontend build is not reproducible from the droplet.** It comes from a CI artifact
  that is retained for 5 days, and since 2026-07-18 it is **not pushed to ghcr at all**.
  Past that window, rolling the frontend back means re-running the workflow at the old
  commit — a 30–40 minute build, during an incident. This is the worst remaining gap.
- **The droplet's own copy is the only copy of anything it holds.** DigitalOcean droplet
  backups are deliberately off and `/opt/backups/` is on the same disk as the data (see §0).
  The backend rollback images are recoverable from ghcr _once a `read:packages` credential
  exists_; today the droplet cannot pull them.
- **MinIO uploads** are backed up nightly and pre-deploy, but there is no procedure here for
  restoring a single asset — only the whole tarball.
- **`django_celery_beat`'s `PeriodicTask` rows** are written from `app.conf.beat_schedule` on
  beat start. Rolling code back rewrites them to the old schedule automatically; rolling
  forward does the same. Nothing to do, but do not be surprised to see the table change.
