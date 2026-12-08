# Handover — Arribada Plane fork, 2026-08-10 (reconciled 2026-08-17)

State of the work after a four-agent audit and several fix passes. Written so a fresh
session can continue without re-deriving anything.

> **Reconciled 2026-08-17.** This file had production on `.89` / `c77edfad9e`. It was
> wrong by one deploy. Verified against the running system (`docker inspect` on image
> **ids**, not tags): production serves **`.90`**, both backend and frontend built from
> **`aa13efe486`** — the same commit that is now the tip of `arribada/main` on the remote.
> The three commits the old text called "neither built nor deployed" (the three-pass
> frontend, its CI floor, and the wiki-sync `external_edits` backend pass) are **all
> deployed**. DB reconciled too: migrations `0042` and `0043` are applied, 0 invalid
> indexes. Note: the **local** `arribada/main` branch ref on the droplet was left stranded
> at `c77edfad9e`; the remote and the running images are at `aa13efe486`.

## Where things stand

> **2026-12-08, measured on the running system: backend `.152`, frontend `.152`.**
>
> |                                    | Image                                                 | Id             | Commit       |
> | ---------------------------------- | ----------------------------------------------------- | -------------- | ------------ |
> | backend (api, worker, beat-worker) | `arribada/plane-backend:v1.3.1-arribada.152`          | `5c56edbac450` | `bac1e3b025` |
> | frontend                           | `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.152` | `f72a6d175779` | `bac1e3b025` |
>
> Ids from `docker inspect` on the CONTAINERS; OCI revision labels match. Frontend from CI run
> `48053321099` (dispatch, `build_web: true`, all three jobs green), artifact downloaded with the
> local GitHub credential and `scp`'d. **Migration `0048_project_cost_policy` applied** (migrator:
> `Applying arribada.0048_project_cost_policy... OK`, 12:03:37 UTC); 0 invalid indexes; the 11
> existing schedules carry `finished` / `False`. Pre-deploy dump
> `/opt/backups/archive/plane-db-predeploy-152-2026-12-08_120104.sql.gz` (191 MB, `gzip -t`
> clean, completion marker present). Rollback: see ROLLBACK.md — **the `.151` code cannot create
> a schedule while `0048` is applied** (the two columns are NOT NULL with no database default).
>
> **What `.152` is:** the cost policy of 2026-11-30 (block below, now live) plus:
>
> - **A project name refused for its characters says which** (`4172b0f`). Geoffrey renamed STUG
>   four times on 2026-12-08 and got "Something went wrong" each time: upstream refuses
>   `& + , : ; $ ^ } { * = ? @ # | ' < > . ( ) % ! -` in a NAME
>   (`PROJECT_NAME_CANNOT_CONTAIN_SPECIAL_CHARACTERS`) and the settings form and create modal
>   knew only the two "already taken" codes. He kept the rule ("ça me va de refuser mais le
>   message doit être clair"). `ce/components/projects/project-name-rule.ts` refuses in the
>   field before sending, naming the characters typed, and turns any server refusal into
>   words; used by settings, create and the template clone (which showed the bare code).
> - **The wiki is told why a name was refused** (`bac1e3b`): `wiki-projects/ mode=create`
>   answered every name refusal with 409 `identifier_taken`, which the wiki shows as "Plane
>   already has a project with the identifier X". Now 400 `invalid_name` whose `error` is the
>   sentence; the wiki prints it inside "Plane refused the request (...)" with no wiki change.
>   Proven live (in a rolled-back transaction): 400 with "a Plane project name cannot contain
>   “-” “(” “)”…", 409 still for a taken identifier, no project written.
>
> **Incident during the deploy, fixed:** the platform's v2.0.57 deploy (12:00 UTC, another
> session) copied `arribada-web-platform/tools/` over the droplet, which put back a
> `docker-compose.plane.yml` WITHOUT `WIKI_PROJECT_LINK_SECRET` (it had only ever been added on
> the server, at `.149`). The `.152` recreate at 12:04 therefore started api/worker/beat without
> it: the wiki's calls answered 503 `not_configured` until 12:14. Restored on the server
> (backup `docker-compose.plane.yml.pre-wiki-secret-20261208-121146`) and declared in the
> platform repo (`b59bb384` there, in `x-app-env`), so the next platform deploy keeps it. Live
> after the fix: the wiki list answers 200 with 53 projects. A names-only scan of `.env.plane`
> against the api container found no other variable lost.
>
> Verified: web **941 passed under both CI zones** (911 before), typecheck clean; backend
> **1003 passed** locally (1000 before); floors re-measured. The served translation chunk,
> fetched through the public domain, is byte-identical to the image's and holds the new
> sentence (absent before, control string present in both). After the deploy: 0 API 5xx,
> 0 tracebacks, 0 worker errors, beat on its schedule; REWLD's budget through the connector
> shows the new policy (18 items costed from effort, 0 from windows, 19 unestimated named and
> left out). **Nobody has opened the new name message in a browser.**

> **2026-11-30: written and tested; DEPLOYED 2026-12-08 as `.152` (block above).** Before that,
> production still served `.151` (the block
> below). If this paragraph is in a commit, it is committed; it is deployed only when a block
> above this one names the image ids. It carries **migration `0048`** (two defaulted columns on
> `arribada_project_schedule`, no `RunPython`), so backend and frontend ship together and the
> usual pre-deploy dump applies.
>
> **What it is (Geoffrey, 2026-11-30, five requests from the Overview of Rewild Cyprus).**
>
> - **"What it costs" was mostly date windows.** A dated work item with no recorded effort was
>   charged every working day between its dates: about 1,290 person-days on REWLD, measured
>   through the connector (REWLD-62 alone, done, 5 Jan to 30 Jun, about 125 days). Labour is now
>   costed from recorded effort: a finished item at its actual when there is one, an open item
>   at its estimate (plus what was already recorded on it), a cancelled item only at its
>   actual. Items with no effort are named with what their windows would be worth and **left
>   out by default**; `cost_count_unestimated` puts them back, per project. The total is also
>   cut into spent / unconfirmed / to come, and `cost_spent_basis` (`finished` | `recorded`)
>   decides which side finished-but-unconfirmed work falls on. Both switches are the lead's and
>   are saved on the project, so the screen and the funder report read one policy. The funder
>   report gains the spent / to come lines and a caveat naming the uncosted items. Rules in
>   `ARRIBADA.md`, Finance.
> - **Every labour figure on every project moves on deploy**, downward, by the windows that
>   were being charged. That is the fix, but a figure already sent to a funder was computed the
>   old way. A lead who wants the old reading back turns "Costed from their dates" on.
> - **Record effort** (`effort-gap/`, `effort-gap-modal.tsx`): the rows behind the gap, one
>   number each, an actual for finished work and an estimate for open work.
> - **Quick-fix rows open the work item.** A title in the dates / overdue / effort modals opens
>   the side panel (`gap-peek.tsx`); the modal steps aside, keeps what was typed, and refetches
>   on return because the panel can re-date or delete the row.
> - **The overdue warning** opens the rows with their dates in reach (`Review`, saving only the
>   rows somebody changed) and also offers `Timeline`. It used to link to the whole work-item
>   list. `undated-gap/?kind=overdue`.
> - **"This project has no planned start or end date"** has a `Set dates` button
>   (`project-dates-modal.tsx`), pre-filled from the span the work items cover where the window
>   is empty. Also offered as `Change dates` when the planned end is in the past.
> - **The Overview's shortcuts** (Work items, Sprints, Modules, Views, Pages, Timeline) sit
>   under the header, above Project documentation, instead of at the bottom of the page.
>
> Verified: backend **1000 collected** with the workflow's command; full run 999 passed and 1
> failed, the plan-guard sweep correctly refusing the undeclared `effort-gap` write, which is
> now declared in `DAY_TO_DAY` with its reason (that file re-run: 31 of 31). The 19 new tests
> were mutation-checked: breaking three costing rules on purpose failed exactly the five tests
> that name them. `makemigrations arribada --check`: no changes. Web **911 collected, 911
> passed** (875 before) under America/Los_Angeles; the overview folder 120 of 120 under
> Pacific/Auckland from PowerShell; `tsc --noEmit` exit 0; oxlint clean on the 20 touched
> files. Floors re-measured, not incremented (911 / 1000). Docker Desktop would not start on the
> author machine, so the backend ran in a throwaway WSL venv against a rootless Postgres
> (`pgserver`), with `psycopg-binary` in place of `psycopg-c`: not the shipped image.
>
> **Nobody has opened any of this in a browser.** Most worth a real mouse: a title click in the
> dates modal (does the panel open above the page and the modal come back), deleting an item
> from that panel, the two cost switches as a lead and as a member, and the "Record effort"
> pass on REWLD followed by a look at the total.

> **2026-11-15, measured on the running system: backend `.151`, frontend `.151`.**
>
> |                                    | Image                                                 | Id             | Commit       |
> | ---------------------------------- | ----------------------------------------------------- | -------------- | ------------ |
> | backend (api, worker, beat-worker) | `arribada/plane-backend:v1.3.1-arribada.151`          | `bcd0d7bc1874` | `6c34e217a1` |
> | frontend                           | `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.151` | `daff3601d5a7` | `6c34e217a1` |
>
> Ids from `docker inspect` on the CONTAINERS; OCI revision labels match. Frontend from CI run
> `43733676739` (dispatch, `build_web: true`). **No migration** (latest `plane.arribada` migration
> is still `0047`); a pre-deploy dump was taken anyway: `C:/Program Files/Git/opt/backups/archive/plane-db-predeploy-151-2026-11-15_161358.sql.gz` (`gzip -t` clean, completion
> marker present). Rollback: backend `.150` (`b00da3f9598a`), frontend `.149` (`a523eb3680eb`),
> both on the disk; `plane_proxy` untouched (no route changed).
>
> **What `.151` is: the full-fork review of 2026-11-15 (Geoffrey: "une review en profondeur
> pour qu'il n'y ait plus de bugs et que tout soit prêt pour l'équipe").** Six read-only
> reviewers (money, planning, integrations/MCP, gantt/portfolio, finance screens, home/nav/i18n)
> over the whole fork, then six fixers by file ownership. Three commits: `39c31f3` (api),
> `aa85a21` (web), `6c34e21` (ci + ARRIBADA.md). The commit messages list every defect; the
> ones that matter most to the team:
>
> - **Any project member could make themselves the lead** by re-pointing the lead's roster row
>   (member_id or email) through the team PUT — then approve purchases and change governance.
> - **`lead_only_edits` was bypassed** by `IssueViewSet` PUT and by the public API v1 (every
>   member can mint an API key); **`allow_edit_others` was never enforced by the server.** One
>   decision function (`plan_write_refusal`, `plan_guard.py`) now answers the middleware on
>   `/api/` and a hook in `plane/api/views/base.py` on `/api/v1/`, for both switches; the MCP
>   plan guard mirrors `allow_edit_others`.
> - **MARLIN and COMM were leaderless in a way nobody could repair from the UI**: a roster lead
>   with no Plane account blocked the admin fallback, so nobody could approve a purchase, write
>   an expense, set the allocation or change governance there. A lead now counts only if they
>   can act (active member of the project, or an admin).
> - **Every expense was undated** (no screen ever set `incurred_on`), so the spend curve and the
>   monthly rhythm drew zero non-labour spend on every project; the rhythm also added raw,
>   unconverted expense amounts to converted labour, and its "current rate" was the mean of
>   three FUTURE planned months.
> - In the gantt, **drag-to-nest, dependency linking, undo and the portfolio drag ignored the
>   timeline lock and lead-only edits**; the picture export drew every bar flat.
> - A **failed read rendered as good news** on My tasks ("Nothing assigned to you"), the
>   checklist ("Nothing on it yet", cached for the session), evidence links, the project
>   spotlight, the GitHub digest and the sidebar folders.
> - GitHub sync **relocated an auto-filed item across projects keeping the old `sequence_id`**
>   (two items answering to one reference) and fetched repos of archived projects into the
>   triage queue; label hints matched substrings (`workflow` → low priority).
> - The worker logged **"Received unregistered task" 2,516 times in three days** for upstream's
>   `process_logs` (never imported by the worker); its 30 MB log rotation kept under two days.
>
> Verified: backend **979 collected, 979 passed** (746 before) on a local throwaway Postgres
> (recipe in the memory note `project_plane_local_backend_tests`), web **875 passed under both
> CI zones** (745 before), typecheck clean, oxlint clean on every touched file; floors
> re-measured with the workflow's own commands (875 / 979), never incremented. Production
> measured BEFORE the deploy: 0 API 5xx in 72 h from fork code, beat healthy (all five tasks on
> schedule, scope snapshots daily), migrations through `0047`, 0 invalid indexes, connector
> OAuth used daily (127 calls), `/.well-known/oauth-authorization-server` and `mcp/health`
> answering through the public domain. Real-data probes through the connector (budget on
> NATAV/REWLD/STUG/MARLIN, critical path on AVSM/PETRL/MARLIN, workload, deliverables, team)
> returned consistent figures (labour + expense = committed; curve = rhythm = by-sprint).
>
> **Nobody has opened any of this in a browser.** Plane's UI cannot be authenticated headless;
> every fix is proven by tests and by tracing. The gestures most worth a real mouse: the gantt
> drag-to-nest on a locked plan (should refuse), the expense modal's "Incurred on" field, the
> Reject reason box, the rates panel emptying a box.
>
> **Decided by nobody yet (product calls, written down, not built):**
>
> - _`timeline_locked` and `allow_add_items` are still UI-only on the server_ (every UI gesture
>   honours them now; agents are refused by `mcp_tools.py`). Enforcing the lock for people too
>   would bind the lead, as the MCP already does.
> - _The critical path (`issue_ids`, the longest chain by summed duration) and `slack.critical`
>   (zero total float) are two different answers_ and the gantt highlights the first: on AVSM
>   today 20 items are "on the critical path" while 13 of them have weeks of float. Pinned by
>   `test_the_chain_and_the_float_answer_two_different_questions`; the textbook definition is
>   the zero-float one. Worth a decision before a lead reads the red bars as "attack these".
> - _EUR default in a GBP organisation_: `WorkspaceCurrencySettings.display_currency` is EMPTY
>   on production, so a project with no allocation (REWLD, MARLIN) reads its labour converted
>   into EUR at 0.85 although every rate is sterling. One admin action fixes it (set the
>   display currency to GBP in Finance settings); a code default was not changed.
> - _Deadline-fitting in the setup wizard rewrites effort_ (client and server both scale
>   catalogue days to the window, and the scaled days become `IssueEffort`), so a plan
>   compressed to a funder's deadline costs LESS labour instead of flagging over-commitment.
> - _Rates have no effective date_ (changing one re-prices history already sent to a funder);
>   `ProjectExpense` has no `updated_by`; "Sync now" runs the whole workspace sync inline on
>   the ASGI thread (tens of seconds, minutes when GitHub is slow); `/oauth/connections` is now
>   linked from the account security page but the "Forty tests" era docs are the only guide.
> - _ChirpStack's json log is 11 GB_ on the same disk (the platform's, not Plane's); nothing in
>   `/etc/docker/daemon.json` rotates it because the container predates the config.

> **2026-11-03, measured on the running system: backend `.150`, frontend `.149`.**
>
> |                                    | Image                                                 | Id             | Commit       |
> | ---------------------------------- | ----------------------------------------------------- | -------------- | ------------ |
> | backend (api, worker, beat-worker) | `arribada/plane-backend:v1.3.1-arribada.150`          | `b00da3f9598a` | `4574f21783` |
> | frontend                           | `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.149` | `a523eb3680eb` | `3340de05a9` |
>
> Ids from `docker inspect` on the containers; OCI revision labels match. Frontend from CI run
> `41659415706`. **No migration** (latest `plane.arribada` migration is still `0047`), so no
> pre-deploy dump was taken. Rollback: backend `.149` (`b580f753899a`, same feature without the
> throttle fix) or `.146` (`17ad038142fc`, before the feature); frontend `.148`
> (`e3e738bed758`). All on the disk.
>
> **What it is: the wiki project template, linked both ways (Geoffrey, 2026-11-03).** The wiki
> (docs.arribada.org) can now create a project's pages from a template whose code is the Plane
> identifier; Plane is the other half.
>
> - `apps/api/plane/arribada/wiki_projects.py`. `WikiProjectsEndpoint`
>   (`/api/arribada/workspaces/<slug>/wiki-projects/`) is called **by the wiki server**,
>   authenticated by the header `X-Wiki-Secret` = env `WIKI_PROJECT_LINK_SECRET` (wired in
>   `docker-compose.plane.yml`, value in `.env.plane`, the same value as the wiki's
>   `projectLinks.secret`). GET lists projects (identifier, name, url, wiki_node_id, archived);
>   POST `mode=create` creates a project (default states, views on, `external_source
arribada-wiki`), `mode=link` links an existing one; both write `ProjectWikiDoc`. A project
>   already linked to another wiki page is refused, never re-pointed.
> - `ProjectWikiParentsEndpoint` / `ProjectWikiCreateEndpoint` are **session** endpoints
>   (project ADMIN/MEMBER) behind the **Create the wiki project** button of the Pages panel
>   (`ce/components/pages/wiki-project-create.tsx`, `wiki-links-panel.tsx`): they call the
>   wiki's `/client/v1/project-links/{parents,projects}` with `x-project-secret`.
> - `.150` (`4574f21`): the endpoint is `AllowAny` + secret, so it fell under the anonymous
>   throttle (30/min). Aligning 28 wiki projects in a row hit 429s and missed links.
>   `_AnonUnlessWikiSecret` exempts a caller holding the right secret; a wrong or missing
>   secret is still throttled (two locmem-cache tests, both directions).
>
> Verified: backend suite 746/746, floor 744 -> 746, measured; served chunk
> `wiki-links-panel-Tb5WfM3Z.js` fetched through the public domain is byte-identical to the
> image's. Used for real by the wiki: its task sync now matches 52 of the 53 Plane projects by
> code (was 51 by name), and the alignment linked 7 of 8 template projects (the eighth, REEFP, failed on
> the wiki side: no Overview page; fixed in the wiki, not yet deployed there).
> **Nobody has pressed "Create the wiki project" in a browser**: Plane's UI cannot be
> authenticated headless (see the Plane browser-testing note); the endpoints were exercised
> through the API only.

> **2026-10-19, measured on the running system: frontend `.148`, backend still `.146`.**
>
> Frontend `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.148`, id `e3e738bed758`, commit
> `b6b9912cbe` (CI run 39215865526). Rollback: `.147` (`a6a98d8c2e88`) or `.146`
> (`72aac5f5141e`), both on the disk. Backend untouched (`17ad038142fc`, `db09bfb85c`).
> Two frontend deploys that day:
>
> - **`.147` (`ca5590f`)** — Geoffrey's Portfolio timeline read "Sept, Oct, w43, Jun 2026 w25".
>   Pages that own a gantt called `initGantt()` from a mount `useEffect`, which React runs
>   AFTER the chart's own mount effects: the store went back to the view template (start =
>   today) while the drawn weeks started four months earlier. The first left-scroll then
>   prepended "four months before today" ahead of the real start, every bar was positioned
>   from the wrong origin (~4 months off), and the block ids the chart had just been given were
>   cleared. Now a layout effect (`ce/components/gantt-chart/use-init-gantt.ts`) on the
>   Portfolio, My timeline, the work-item gantt and the module wrapper (the last two upstream,
>   `ARRIBADA FIX`). `use-init-gantt.test.tsx` has a control that keeps the old order and
>   asserts the backwards jump.
> - **`.148` (`b6b9912`)** — (1) the dependency dot straddled each bar edge at z-20 with a
>   ~44px hit area (grown for touch on 09-04), covering the 12px resize grip: pressing an edge
>   armed a link. The dot now sits 14-26px outside the bar, hit area outward only. (2) A
>   deliverable spanning several days drew as a plain bar (the overlay diamond is one-day
>   only); the bar now shows a filled diamond before its name, titled kind + due date
>   (`blocks.tsx`, upstream, `ARRIBADA FIX`).
>
> Verified: marker `-left-[26px] after:right-0` in 0 assets of `.147`, 1 of `.148`; witness
> "Link this work item to another" 1 in both; the chunk fetched through the public domain is
> byte-identical to the image's. Web suite 741 under both CI zones; floor 735 -> 741, measured.
> **Nobody has dragged a grip or looked at the diamond in a browser yet.**
> Droplet disk cleaned the same day 93 % -> 82 % (old platform `pre-v2.0.8..13` rollbacks, two
> colanode builds, build cache > 72h); no Plane image removed. ChirpStack's json log is 7.8 GB
> with no rotation configured — untouched.

> **2026-10-07, measured on the running system: `.146`, backend AND frontend.**
>
> |                                    | Image                                                 | Id             | Commit       |
> | ---------------------------------- | ----------------------------------------------------- | -------------- | ------------ |
> | backend (api, worker, beat-worker) | `arribada/plane-backend:v1.3.1-arribada.146`          | `17ad038142fc` | `db09bfb85c` |
> | frontend                           | `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.146` | `72aac5f5141e` | `db09bfb85c` |
>
> Ids from `docker inspect` on the CONTAINERS; both images carry the OCI revision label
> `db09bfb85c`. Frontend from CI run `37588912565` (artifact `plane-frontend-image`). No
> migration. Pre-deploy dump anyway: `/opt/backups/archive/plane-db-146-2026-10-07_074259.sql.gz`
> (`gzip -t` clean, completion marker present). Rollback targets: backend `.145` /
> `d91de4394657`, frontend `.145` / `88edb60c642e`, both on the disk; see `ROLLBACK.md`.
>
> **What `.146` is.** Geoffrey asked (2026-10-07) to be able to file a work item under a
> sprint that has already ended. Upstream froze a completed cycle in five places; all five
> now accept it: the cycle dropdown (completed sprints listed after the open ones, most
> recently ended first), the kanban drop onto a completed cycle column, the app's
> `CycleIssueViewSet.create`, the public API `CycleIssueListCreateAPIEndpoint.post`, and the
> MCP `_resolve_cycle`. Archived sprints stay out everywhere. Upstream edits are marked
> `ARRIBADA FIX` (fork drift). **Deliberately left as upstream** (Geoffrey not yet asked):
> the completed-cycle page is still read-only, and a completed cycle still cannot be renamed
> or re-dated (`CycleViewSet.partial_update`). A cycle closed with a transfer keeps its frozen
> `progress_snapshot`, so an item added afterwards shows in it but not in those figures.
>
> **Verified**: backend markers (the two upstream "so no new issues can be added" strings and
> the MCP "Plane does not add work" refusal) present in `.145`, absent in `.146`, witness
> "so it cannot be edited" present in both. Frontend marker "cannot be moved to completed
> cycles" in 1 asset of `.145`, 0 of `.146`, witness "Create a new sprint" in both; the
> witness chunk fetched through the public domain is byte-identical to the image's. CI: web
> tsc + vitest 735, backend **725 collected, 725 passed** (floor re-measured 721 -> 725).
> **Nobody has picked a past sprint in a browser yet.**
>
> **Found, not fixed:** the worker logs `Received unregistered task of type
'plane.bgtasks.logger_task.process_logs'` (112 in the first two minutes after restart):
> the public-API request logs posted by `plane/middleware/logger.py` are discarded. Nothing
> in `celery.py`, `settings/` or `bgtasks/` changed between `.145` and `.146`, so it
> predates this deploy.
>
> **Test-environment trap:** run `plane/arribada/` against a throwaway Postgres WITH a Redis
> and the 22 `test_mcp_oauth.py` tests fail on `429 Too many registrations` — the
> registration limiter only counts when a cache is reachable. CI has no Redis, so they pass
> there. Same result on the parent commit; not a regression.

> **Previous: 2026-09-28, measured on the running system: `.145`, backend AND frontend.**
>
> |                                    | Image                                                 | Id             | Commit       |
> | ---------------------------------- | ----------------------------------------------------- | -------------- | ------------ |
> | backend (api, worker, beat-worker) | `arribada/plane-backend:v1.3.1-arribada.145`          | `d91de4394657` | `7a7d971dbc` |
> | frontend                           | `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.145` | `88edb60c642e` | `403948a762` |
>
> Ids from `docker inspect` on the CONTAINERS. The frontend was built by CI run
> `36381166398` from `403948a762`; `7a7d971dbc` changes only the workflow file, so the
> served web code is main's. Migrations applied through **`0047_mcp_plan_grant`** (migrator
> log: `Applying arribada.0047_mcp_plan_grant... OK`). Pre-deploy dump:
> `/opt/backups/archive/plane-db-predeploy-145-2026-09-28_051954.sql.gz` (`gzip -t` clean,
> completion marker present). Rollback targets: backend `.144` / `12b96cd4a90e`, frontend
> `.139` / `b243b5f81eac`, both still on the disk; see `ROLLBACK.md`.
>
> **What `.145` is.** Decisions taken by Geoffrey on 2026-09-25, after his Claude connector
> could neither write into REWLD nor move a date there:
>
> - **External edits has a switch**: Settings, General, "External edits: accept edits from
>   integrations", under the lead-only switch. Until now it was API-only, so the refusal
>   "turn on external edits" pointed at nothing a person could find.
> - **A workspace admin may flip it**, not only the lead (`_integration_guard`). The other
>   four governance flags are still the lead's alone.
> - **MCP plan grant** (`allow_plan`): with it, `create_work_item` / `update_work_item`
>   write dates, parent, estimate, sprint and modules, refused wherever `lead_only_edits` or
>   the timeline lock would refuse the token's user. `whoami` now says a connector token
>   renews itself. Details in `ARRIBADA.md`, "The plan: a fourth gate".
>
> **Verified live, not just in tests**: the marker string `accept edits from integrations`
> was absent from the `.139` bundle and is present in `.145`, fetched through the public
> domain (`/assets/page-Bv_t64_k.js`), with a witness string present in both. The live MCP
> `whoami` returns the new fields, and `get_schedule` on REWLD answers
> `can_set_external_edits: true`, `can_set_governance: false` for Geoffrey (workspace admin,
> not the lead), which is the rule as decided. **Nobody has clicked the switch in a
> browser yet**, and no token carries the plan grant yet: the claude.ai connector has to be
> re-authorised with the plan box ticked (a connector also keeps its connect-time tool list
> until it reconnects).
>
> **CI: the backend suite had not run since 2026-09-14.** An apostrophe in a comment
> ("author's machine") inside the `sh -lc '...'` block closed the quote, and every push
> since was red on `syntax error near unexpected token '('`, before pytest started. Fixed in
> `7a7d971dbc`; that push is the first green backend job since: **721 collected, 721
> passed**. Floors re-measured, never incremented: backend 721, web 735.

> **Reconciled 2026-09-14, measured on the running system.** The paragraph below was
> stale by fourteen frontend tags and several backend builds — it named `.125` while the
> machine was serving `.139`. Read this box, not it. This is the third time this file has
> named an image production had stopped serving, which is the exact failure it exists to
> prevent; the numbers here came from `docker inspect` on the CONTAINERS, and the commits
> from the `org.opencontainers.image.revision` label `build-be.sh` now stamps.
>
> |          | Image                                                 | Id             | Commit       |
> | -------- | ----------------------------------------------------- | -------------- | ------------ |
> | backend  | `arribada/plane-backend:v1.3.1-arribada.135`          | `d8d2186051d5` | `b131d52c4e` |
> | frontend | `ghcr.io/arribada/plane-frontend:v1.3.1-arribada.139` | `b243b5f81eac` | `f9c01bdd3c` |
>
> `f9c01bdd3c` is the tip of `arribada/main`. The backend is four commits behind it and
> that is **not** drift: those four commits (`ac4b968ad0`, `b19929eef9`, `79d8741969`,
> `f9c01bdd3c`) touch **zero files under `apps/api/`**, so the deployed backend code is
> byte-identical to main's. Verified with
> `git diff --stat b131d52c4e..arribada/main -- apps/api/` — empty.
>
> Database: `arribada` migrations applied through `0044_project_schedule_lifecycle_status`.
>
> **Superseded the same day by the MCP deploy.** Production now serves backend
> **`v1.3.1-arribada.141`** (`f2000b8324c9`, commit `8d4eb530cb` = the tip of
> `arribada/main`), frontend unchanged at `.139`. Migrations applied through
> `0045_mcp_token`. Backend rollback target is `.135` / `d8d2186051d5`; see `ROLLBACK.md`,
> which has the dump and the RunPython check for this deploy.

## The MCP server — new, and live

> **Updated the same evening: OAuth 2.1 shipped in `.142`, fixed in `.143` (`591174d297`, image `82057e4c1ec5`) — `.142`'s consent form carried no CSRF token, so pressing Authorise would have failed. `.143` is the rollback floor for this feature; do not roll back to `.142`. The full connector flow has since been completed in a browser against `.143`.** There are now
> two ways in. Claude Code uses a bearer token in `~/.claude.json`; the claude.ai /
> Claude Desktop **Connectors** UI uses OAuth, because it registers itself and expects to
> sign a human in — it cannot use a pasted token, and trying produced "impossible to
> register with the login service". Endpoints, the Caddyfile mount and the security
> ordering are in [`ARRIBADA.md`](ARRIBADA.md). Two traps from that deploy:
>
> - **The Caddyfile is now a MOUNT**, `/opt/arribada-platform/tools/plane-proxy/Caddyfile`
>   over the vendored one, with `Caddyfile.orig` beside it. A Plane upgrade that changes
>   upstream's file will be silently masked. Re-extract and re-apply the two `reverse_proxy`
>   lines after any proxy image bump.
> - **`plane_proxy` must be recreated with the backend** on any deploy that touches those
>   routes. It is not in `ROLLBACK.md`'s usual service list, so it is easy to leave behind.

`POST /api/arribada/mcp/` lets an AI agent read this instance. The design and the three
gates are in [`ARRIBADA.md`](ARRIBADA.md); what a fresh session needs to know here:

- **Nothing is on until a token exists.** `manage.py mcp_token issue|list|revoke|calls`,
  run in the api container. One token exists today: read-only, no finance, every project,
  for `geoffrey@arribada.org`, expiring 2026-12-13.
- **Writes need TWO consents** — a `--scope write` token AND `ProjectSchedule.external_edits`
  on the project, which is off everywhere. So no project accepts an agent's writes today,
  and turning one on is a deliberate act by a lead.
- **Verified against production**, not just in tests: `tools/list` returns 13 tools for a
  read-only no-money token (the 3 money and 3 write tools correctly absent), `whoami`
  answers, `list_projects` returns the real 23 active projects, and `get_project_budget`
  and `create_work_item` are both refused with a message naming the missing grant.
- **The whole flow has now run in a real browser, on `.143`.** Verified from the database
  rather than from anybody's say-so: two clients registered from
  `https://claude.ai/api/mcp/auth_callback` at 19:47:46 and 19:48:39 UTC, one authorization
  code issued and consumed, and an access token minted at 19:48:49 with `scope=write` and
  `allow_money=True`. `.143` went in at ~19:43, so the successful consent ran on the build
  that carries the CSRF token — which is also the cleanest evidence that `.142`'s missing
  one was a real defect and not a theoretical one.
  **Still unexercised: the tools themselves over OAuth.** `MCPCallLog` has zero rows for a
  token of `kind="oauth"`, so the connector has authorised and not yet called anything. The
  bearer-token path is exercised; this one is authorised but unused.
- **OAuth 2.1 is built** (`.142`, corrected in `.143`). Registration is open by protocol and grants nothing —
  no token exists until a signed-in human presses a button on the consent screen. The
  consent screen never asks for a password: it reads Plane's own session, so Google and
  GitLab SSO keep working.

Production `plane.arribada.org` serves **frontend `29c6d130ee`** (image tag
`v1.3.1-arribada.125`) and **backend `e8db146a39`** (image `arribada/plane-backend:31608607b1`,
served digest `41c2e1c34113`), deployed 2026-08-19. Frontend since `.105`:
`.106` (stickies hide-all + translucency; my-tasks "+"), `.107` (two-column drag-drop Home
layout), `.108` `aa1df053d8` (a **configurable per-project widget** — tasks / budget / spend,
frontend-only, reusing getProjectAnalyticsCount + Finance getBudget). All frontend-only, backend
unchanged.

**The backend moved for the first time since `.90`.** `31608607b1` adds `start_date` + the
state to `MyWorkEndpoint` (for the Home calendar's duration bars); no migration, no schema
change. It was built on the droplet with `build-be.sh`, retagged `makeplane/plane-backend:v1.3.1`,
and api/worker/beat force-recreated (API back in ~64s). The backend rollback target is now
`.90` = `6a0c7e1faffd`.

Frontend tags since `.96`: `.97` quick-add→full modal, `.98` discipline+effort at creation,
`.99` Home my-tasks peek, `.100` inline sprint/module create, `.101` `cb28c2ed9f`
(milestone + auto-select + drag-to-nest), `.102` `3480aaf0d5` (drag-to-un-nest + "+"
in the dropdown), `.103` `dab8d3f293` (calendar duration bars coloured by status +
collapsible portfolio controls). **NONE browser-verified** — the owner ships and verifies in
bulk. `.101`/`.102`'s gantt drag (nest/un-nest changes the DnD hitbox) is the highest-risk —
smoke-test reorder before trusting.

**Deferred / blocked:** Plane→GitHub write-back (close a Plane-done item's GitHub issue) is
NOT implemented — it needs a **write-scoped GitHub PAT** (`GITHUB_PAT` today is read-only) plus
a backend build. Plan is ready (a function over `GithubIssue.state="open"` whose `filed_issue`
is in a `completed` state → PATCH `issues/{n}` state=closed, gated on a new write-PAT env).

Verified end-to-end over the public domain: `/assets/root-*.js` carries
`VITE_APP_VERSION:"v1.3.1-arribada.92"` / `VITE_APP_COMMIT:"f8902dcd…"`. The bottom-right
build-version badge (added in `f8902dcd15`) surfaces this on every page — the fastest way to
confirm a deploy actually reached the browser is now to read that corner.

**Above that line is empty.** `f8902dcd15` is the tip of `arribada/main` on the remote;
nothing is committed ahead of what production serves.

| Commit       | Deployed?                   | What                                                                                                                                                                                                                                                                                                                                                                                                          |
| ------------ | --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `29c6d130ee` | **serving now**             | Frontend `.125`: **Asana CSV import** — upload an Asana export, map each Section to a new/existing module (or discard), import names/notes/dates/assignee(by email)/parent tree/blocked-by/Asana-id. Entry points: create-project wizard step + existing project card menu.                                                                                                                                   |
| `e8db146a39` | yes (backend still serving) | Frontend+Backend `.124`: profile **Your work** by project + by discipline (new stats distributions); dashboard **semi-free** mode (snap grid, no overlap); sub-items hidden in list / shown in timeline; project widgets managed in Manage; floating stickies load on first paint; My-tasks reference tooltip+link; gantt one-day label; free reflow fix; GitHub picker search/filter. (.121-.123 folded in.) |
| `1feb183274` | yes                         | Frontend `.120`: Gantt one-day item no longer prints its name twice (diamond owns the label); free dashboard widgets no longer reflow when one is moved (stable-index slots); Link-GitHub picker gains a search box + defaults to this project's linked repos with a 'show other projects' toggle. (.119 folded in.)                                                                                          |
| `07c661d553` | yes                         | Frontend `.118`: free dashboard fills full width (drops the 800px centre cap in free mode); create-project form completed — optional Budget (amount+currency) + Team (members + role) alongside status/dates. (.117 full-width folded in.)                                                                                                                                                                    |
| `94c2adc5ee` | yes                         | Frontend `.116`: project **lifecycle status** UI — create form gains optional Status + Start/Target dates (written to schedule); projects view gains a Status filter + a badge on non-active cards. Backend `.115` (`90488f172c`) adds `lifecycle_status` on ProjectSchedule (migration 0044).                                                                                                                |
| `90488f172c` | yes                         | **Backend `.115`**: `lifecycle_status` (active/on_hold/completed/cancelled) on ProjectSchedule, writable via /schedule/, read on ProjectListSerializer. Migration 0044. Also seeds `arribada_project_spotlight` widget key (backend `.111` was folded up to here).                                                                                                                                            |
| `1db0363e85` | yes                         | Frontend `.114`: free-canvas dashboard — a straight<->free toggle next to Manage widgets (keeps placements), drag/resize each widget; Project Spotlight now in Manage; **Add project widget** button spawns independent per-project cards (own project + Tasks/Budget/Spend + remove). (.112/.113 folded in; backend `.111` seeds the arribada_project_spotlight preference.)                                 |
| `ad4ad3782c` | yes                         | Frontend `.110`: fix free-drag stickies snapping back on drop — `placedBoxes` was a `useMemo` on the mobx observable (mutated in place → stale Map); build it in render so the observer tracks position changes. PATCH already saved (200); only the screen reverted. Fixes floating overlay + docked board.                                                                                                  |
| `15283d9041` | yes                         | Frontend `.109`: work-item header shows the **project name** next to the ID; floating stickies hide the docked preview while floating.                                                                                                                                                                                                                                                                        |
| `aa1df053d8` | yes                         | Frontend `.108`: a **configurable per-project widget** (pick a project → Tasks counts / Budget / Spend-over-time), reusing existing endpoints (project-stats + Finance getBudget), permission-safe. Frontend-only widget in the Home layout; project+view persist per browser. First slice of the #3 "managed widgets" enhancement.                                                                           |
| `748bfa345f` | yes                         | Frontend `.107`: customisable two-column drag-and-drop Home layout (Customise/Reset, saved).                                                                                                                                                                                                                                                                                                                  |
| `24434dd7ef` | yes                         | Frontend `.106`: stickies hide-all (eye) + translucent floating notes; my-tasks "+" opens the full create modal (any project from Home).                                                                                                                                                                                                                                                                      |
| `53aa7b643e` | yes                         | Frontend `.105`: Home stickies can float over the whole page (v1) via a Move toggle (`StickiesFree` `overlay` mode). Fold = v2.                                                                                                                                                                                                                                                                               |
| `2dda93197b` | yes                         | Frontend `.104`: Home my-tasks list refreshes when the peek closes + an icon-only refresh button.                                                                                                                                                                                                                                                                                                             |
| `dab8d3f293` | yes                         | Frontend `.103`: Home calendar duration bars coloured by **status**; portfolio timeline toolbar+legend behind a Show/Hide bar (collapsed on mobile). Reads the new `MyWorkEndpoint` fields.                                                                                                                                                                                                                   |
| `31608607b1` | **serving now**             | **Backend** (first change since `.90`): `MyWorkEndpoint` returns `start_date` + state. No migration.                                                                                                                                                                                                                                                                                                          |
| `3480aaf0d5` | yes                         | Frontend `.102`: drag-to-un-nest + the sprint/module create "+" moved into the dropdown footer.                                                                                                                                                                                                                                                                                                               |
| `cb28c2ed9f` | yes                         | Frontend `.101`: milestone kind+label at creation; auto-select the sprint/module made via "+"; drag-to-nest (drop on a row's centre → sub-task).                                                                                                                                                                                                                                                              |
| `dfb55ab323` | yes                         | Frontend `.100`: inline "+" to create a sprint/module from the work-item form.                                                                                                                                                                                                                                                                                                                                |
| `6fea7ba658` | yes                         | Frontend `.99`: Home "my tasks" click opens the peek overview (full detail + built-in full-screen button) instead of navigating away.                                                                                                                                                                                                                                                                         |
| `ef58520e7a` | yes                         | Frontend `.98`: set Discipline + Effort at creation via the modal-additional-properties seam; applied after create (`handleCreateUpdatePropertyValues`), no-op unless set. Milestone deferred.                                                                                                                                                                                                                |
| `e34286014c` | yes                         | Frontend `.97`: the gantt quick-add gains an "expand" control that opens the full CreateUpdateIssueModal seeded with the typed title + project.                                                                                                                                                                                                                                                               |
| `dfe3b539bb` | yes                         | Frontend `.96`: a state-colour status dot in the gantt "Work items" sidebar (green when the state is completed).                                                                                                                                                                                                                                                                                              |
| `8c73cb6ac8` | yes                         | Frontend `.95`: **login correction** — the "GitLab" provider IS the Arribada dashboard SSO (`GITLAB_HOST=devices.arribada.org`); restored + rebranded "Arribada", GitHub/Gitea buttons dropped. Visible login: Arribada SSO + Google + email/password. VERIFIED in bundle.                                                                                                                                    |
| `e7ee0d36be` | yes                         | Frontend `.94`: expense EDITING (modal edit mode + per-row button, PATCHes the pre-existing `ProjectExpenseDetailEndpoint`); new-expense currency defaults to the project budget currency not EUR; **`.94` wrongly removed the GitLab button — corrected in `.95`**; mobile pass 2.                                                                                                                           |
| `06bf6626d0` | yes                         | Frontend: safe responsive first pass (kanban columns + module side-panels, all gated `<sm`, desktop-neutral). Was `.93`.                                                                                                                                                                                                                                                                                      |
| `f8902dcd15` | yes                         | Frontend: tiny bottom-right build-version badge (tag · commit · build time), injected via new `VITE_APP_*` build-args. Was frontend `.92`.                                                                                                                                                                                                                                                                    |
| `386e622001` | yes                         | Frontend: home quickstart "Set up your workspace" pointed at a bare relative `settings` link → error page; now `/${slug}/settings`. Was frontend `.91`.                                                                                                                                                                                                                                                       |
| `5658072476` | n/a — docs only             | Reconciled HANDOVER/ROLLBACK to `.90`; corrected a false RunPython claim about `0042`/`0043`.                                                                                                                                                                                                                                                                                                                 |
| `aa13efe486` | yes                         | Backend: wiki-sync `external_edits` flag + a filter so the sync finds its own writes. Migrations `0042` + `0043`. Backend of `.90` + `.91`.                                                                                                                                                                                                                                                                   |
| `7fbc60ae36` | yes                         | CI: web floor 725, measured on the merged tree.                                                                                                                                                                                                                                                                                                                                                               |
| `09115501c3` | yes                         | Frontend — timeline state groups, gestures and arrows (three passes, one commit).                                                                                                                                                                                                                                                                                                                             |
| `05c24aacc4` | n/a — docs only             | Recorded what `.89` served, and the grep that lies about RunPython.                                                                                                                                                                                                                                                                                                                                           |
| `c77edfad9e` | yes                         | CI: web suite under two non-UTC zones, `WEB_URL`, `freezegun`, measured floors (569 web / 580 backend). Was `.89`.                                                                                                                                                                                                                                                                                            |
| `d830927388` | yes                         | Frontend — nested timeline, colours, exports, and dates that mean one day. 110 files.                                                                                                                                                                                                                                                                                                                         |
| `6448e35fd9` | yes                         | Backend — plan governance, portfolio nesting, caller's-day dates. 30 files; migrations `0040` + `0041`.                                                                                                                                                                                                                                                                                                       |
| `ac98514a4d` | yes                         | Timeline refresh: the write landed, the screen kept the old answer (MobX/React memo staleness).                                                                                                                                                                                                                                                                                                               |
| `63c1896a20` | n/a — docs only             | The handover named a commit production had not run for five deploys.                                                                                                                                                                                                                                                                                                                                          |
| `a79290d0fe` | n/a — docs only             | `ROLLBACK.md`. No image, nothing to ship.                                                                                                                                                                                                                                                                                                                                                                     |
| `e75cd9a12f` | yes                         | Celery ceiling + fencing-token lock; order tracking; three surfaces that lied to non-admins. Backend 432 → 468, web 121 → 151.                                                                                                                                                                                                                                                                                |
| `145ae6c08a` | yes                         | The date bomb (two permanent-500 classes), four proven seq scans, the 84-query endpoint, migration `0039_roster_lookup_indexes`.                                                                                                                                                                                                                                                                              |
| `6b3b8bcd5c` | yes                         | Ops floors: cache `IGNORE_EXCEPTIONS`, socket timeouts, `CONN_MAX_AGE`, Celery retry/lock policy.                                                                                                                                                                                                                                                                                                             |
| `170c639e7b` | yes                         | Notifications (point 5). Backend 381 → 396, web 106.                                                                                                                                                                                                                                                                                                                                                          |
| `0cbf11817e` | yes                         | Money integrity (point 2), nine defects + migration `0038`. Backend 308 → 381, web 75 → 96.                                                                                                                                                                                                                                                                                                                   |
| `f36ea2d9c7` | yes                         | Permission-level class fixed (point 1). Backend tests 210 → 308.                                                                                                                                                                                                                                                                                                                                              |
| `876cc26b2c` | yes                         | Silent-failure class fixed (point 3). Web tests 24 → 75.                                                                                                                                                                                                                                                                                                                                                      |

`94f7adddea` — which an earlier version of this file named as production — is now
six deploys behind (production is `.90`). It survives on the droplet only as the rollback image
`arribada/plane-backend:rollback-94f7adddea`. See `ROLLBACK.md`, which is the
authority on what is on that disk and what is not.

The CI backend job now has a real Postgres service — before this, ~48 tests errored
on every run and the floor only counted collection. A security fix shipped with five
holes open under a green tick because of it.

## The "red every UTC afternoon" backend test — diagnosed and fixed

`test_capacity_part_time.py::test_a_fully_booked_full_timer_reads_one_hundred_percent` was
called "time-of-day sensitive" here. That described the symptom. The cause is an **activated
timezone leaking between tests**, and it accounts for both halves of the behaviour, which no
flaky-test story does.

`TimezoneMixin.initial` — inherited by every view in this app through `BaseAPIView` — calls
`django.utils.timezone.activate()` with the caller's zone and calls `deactivate()` only for
an ANONYMOUS caller. `activate` writes a thread-local that outlives the request.
`test_caller_day.py` puts a user in `Pacific/Auckland` and drives requests through that
mixin, so every test after it in the same process computes `timezone.localdate()` in
Auckland — which from **12:00 UTC** onwards is already tomorrow.

The capacity test then builds its fixture dates from a leaked-Auckland `today` while the
endpoint recomputes `today` in UTC (the mixin re-activates the requesting user's own zone),
the two windows are one day apart, and one working day of forty falls outside: `98 == 100`.

That is why the file **passes when run alone at any hour** and **fails in the full suite only
after noon UTC**, and it is why the earlier measurements looked contradictory — 10:44 and
11:05 UTC green, 16:40 onwards red, with the boundary at exactly noon.

Fixed by an autouse fixture in `plane/arribada/conftest.py` that deactivates before and
after every test. `test_timezone_leak.py` demonstrates the mechanism in four lines, proves
the cleanup happens, and drives a real request through the mixin to show the leak is a fact
about the product and not about `activate()`.

**Not changed: the product's own behaviour.** `TimezoneMixin` still leaves a zone activated
after an authenticated request. In the web process that is harmless — the next request
re-activates — but a Celery worker sharing the process would inherit it. Nothing in this
fork's tasks reads `localdate()` that way today. Worth a look, separately.

## A CSRF failure now says 403 — fixed

`CSRF_FAILURE_VIEW` called `render()` with no `status=`, so a request Django had just
REFUSED was answered **200 OK**. Nothing was ever written — only the status line lied — but
every caller that judges by the status code, which is every programmatic one, was told the
write had succeeded.

Found while writing an OAuth consent test that asserted 403 and failed against a guard that
was working perfectly. That is the dangerous direction: the obvious response to that failing
test is to go looking for why CSRF "is not enforced" and switch something off.

Fixed with `status=403` in `plane/authentication/views/common.py` — fork drift, one line, in
an upstream file, commented `ARRIBADA FIX`. The rendered page, its template and its context
are untouched, so a browser shows exactly what it showed before; only the status differs.
**Nobody has watched the sign-in page meet it in a browser**, which is the residual risk and
is small for that reason.

## The repository

`github.com/arribada/plane` is a **public fork** of `makeplane/plane`. All our work —
227 commits as of today — lives on exactly one branch, **`arribada/main`**, which is
what production is built from. The other ~554 branches on the fork are inherited from
upstream and are the reference for future merges; leave them alone.

As of 2026-08-10 the fork's **default branch is `arribada/main`** (it was upstream's
`preview`). A fresh `git clone` therefore checks out our production branch, and new PRs
target it by default. `arribada/main` has **no branch protection** — nothing stops a
direct push or a force-push to the branch production is built from.

## Done — all of the below is in production

**Point 1 — permissions.** Rule: _a route that names a project decides on the caller's
role in that project._ 57 decorators moved to `level="PROJECT"`. Body-supplied project
ids scoped via a new `_writable_projects()`. Budget writes and `is_lead` changes are
lead-only. `budget_amount`/`budget_currency` are now `read_only_fields` on the
serializer and stripped from GET for non-`MONEY_ROLES`. Structural tests read the
decorator's **closure**, not the source, and sweep every routed handler.

**Point 3 — silent failures.** Root cause was in `arribada.service.ts`: 104 catches
rethrew `error?.response?.data`, which is `undefined` on a dropped connection and HTML
on a 502. One `rethrow` helper (`ce/services/api-error.ts`) now preserves status and an
offline flag. Dashboards distinguish failed from empty; the funder report refuses to
download when a money section fails; bulk operations report per-item outcomes.

**Point 2 — money integrity.** Closed by `0cbf11817e`. All nine defects listed as open
in the 2026-08-08 draft of this file are fixed: archived items no longer drop their cost;
one discipline per item, enforced on `issue` alone with existing rows collapsed by
migration `0038`; the `role=`/`roles` `FieldError` gone; Approve now reads inside its own
transaction under `select_for_update` with a `OneToOne` and an in-flight guard on the
button (`select_for_update` went from **0** occurrences in this fork to 8); the spend
curve is computed server-side, converted, labour included, omissions named; part-time
staffing writes `IssueEffort` instead of billing elapsed days; `budget_currency` converts
instead of relabelling; a non-EUR/GBP budget no longer reports the whole project as zero.
The point of the pass was the tests — `_labour_cost`, `_budget_display`, `_cost_by_cycle`
and `ProjectBudgetEndpoint` had none, and the two files that came near the area faked
their own subject. 41 backend and 16 web tests fail against the parent commit.

**The delete escalation — closed** in the same commit. `ProjectTeamEndpoint.put` was a
full replace (`.exclude(id__in=keep).delete()`), so a plain project MEMBER could delete
the whole roster by omission, destroying leave, working pattern and holiday calendar.
Removals must now be **named** in the payload and are the lead's — which also fixes the
stale-tab race that deleted whoever had been added since the page loaded.

**Point 5 — notifications.** See the Notifications section below. Done and deployed.

**Ops and performance.** `6b3b8bcd5c` gave five production defaults a floor (cache
`IGNORE_EXCEPTIONS` — a Valkey blip used to 500 the bootstrap request with Postgres
perfectly healthy; socket timeouts; `CONN_MAX_AGE` + `CONN_HEALTH_CHECKS` set together;
Celery retry policy and locking). `145ae6c08a` defused the date bomb — `working_days`
walked the calendar one day at a time, so one work item dated 9999-12-31 raised
`OverflowError` and 500'd every request **permanently**, including the screens that
would have shown you the row to correct. Now arithmetic, exact at every distance,
8 µs at year 9999. `e75cd9a12f` capped the Celery tasks (soft 1500 s / hard 1680 s, both
under RabbitMQ's 1800 s `consumer_timeout`, which was requeueing still-running tasks
under `acks_late`) and replaced the `finally`-released lock with a fencing token, so a
SIGKILLed worker's redelivery recognises its own dead predecessor instead of being
refused by our own lock.

## Not done — in priority order

### Point 4 — rendering and mobile — BLOCKED on a human

Needs a signed-in browser. `e2e/` harness is committed and works
(`pnpm install --ignore-workspace && pnpm exec playwright install chromium && pnpm auth
&& pnpm test`). `pnpm auth` opens Chromium and waits for a manual login to write
`.auth/storageState.json`. Nobody has ever opened this software in a browser — no drag
confirmed by a real mouse, no Finance page seen, no expense modal filled in.

### Notifications — DONE

Fixed in the notifications commit. Backend tests 381 → 396, web 106; both CI floors raised.

- Click guard split (`item.tsx`): selection and mark-read happen for every notification,
  only the peek still needs `data.issue.id`. `!projectId` dropped from the render guard,
  so both GitHub triage rows draw. `arribada-detail.tsx` now renders for the reminder
  and the digest (pinned in `root.test.tsx`).
- Reminder text is `Project · ARB-42 — overdue since 1 Aug (In progress)`; `data.issue`
  is populated (identifier/sequence_id/name/state_name, **no `id`** — an id would send
  the pane to upstream's peek instead of ours); `message_html` is now empty, which also
  removes the XSS at the old `reminder_task.py:85`.
- Forwarding chunks the window into 200-item POSTs (the dashboard's cap is exactly 200);
  `_plain_text` decodes before stripping; `_post` refuses redirects and requires https.
- Forwarded upstream activity is a real sentence built from `data.issue_activity`.
- The digest dedupes on the sender, not on its own count, and links to `/github-triage`.
- Both `message_html` writers escape user text (`django.utils.html.escape`).

**Still not built: web push.** There is none anywhere in either codebase — the service
worker is a dead `next-pwa` relic that is never registered. The Windows toasts are the
mail client (`email_notification_task`, every 5 min) and that link is correct. The fork's
own notifications never email, so the overdue reminder — the one most worth a toast —
still cannot raise one. Whether to build it is a product call.

### Other open items

- ~26 read handlers now answer 403 instead of 404 to a workspace admin outside a project.
  Frontend error handling should account for it.
- `ProjectTeamEndpoint.put` 500s when neither `APP_BASE_URL` nor `WEB_URL` is set
  (pre-existing, outside `plane.arribada`, set in production).
- Expenses cannot be edited, and `ProjectExpense` has no `updated_by`.
- Rates have no effective date — changing one silently re-prices history, including
  figures already sent to a funder.
- All five Home widgets ship enabled, contradicting their own comment.
- Everything defaults to EUR in a GBP organisation.
- The sign-in copy ("Welcome back to Plane", "Sign in with GitLab") is still there — see the
  **2026-08-18 audit** below, which supersedes this line. The "~40 hardcoded cycle strings"
  once listed here are **resolved** (0 in the i18n values).
- Droplet was at 90% disk; 18 GB reclaimed, now 80%. Docker log rotation is configured but
  has never taken effect — the daemon has not reloaded since before the config was written.

Everything in this list except the two re-verified above was last checked **2026-08-08**
and has not been re-confirmed against the deployed commit. Treat it as a lead, not a fact.

### Frontend audit — re-verified 2026-08-18 (against `06bf6626d0`)

A four-dimension read of `apps/web` (features, i18n, design, mobile). Corrections and adds:

- **`cycle` strings — RESOLVED, remove from the list above.** `grep` over the i18n **values**
  (not keys) returns **0** occurrences of user-visible "cycle"; the rename to Sprint is
  complete in the copy. (A subagent that lacked `packages/i18n` wrongly "confirmed" both this
  AND the login copy — do not trust an i18n conclusion from a tree without the i18n package.)
- **Login — the "GitLab" provider IS the Arribada dashboard SSO. Corrected in `.95`.**
  ⚠️ `.94` removed the GitLab button thinking it was GitLab. It is NOT: Plane is configured
  `GITLAB_CLIENT_ID=plane`, `GITLAB_HOST=https://devices.arribada.org` (verified in
  `instance_configurations`), so `/auth/gitlab/` redirects to the **device dashboard SSO** —
  the team's primary login. The dashboard runs a GitLab-compatible OAuth provider; Plane was
  registered against it via `arribada-web-platform/packages/api/scripts/register-oauth-client.js`.
  `.95` (`oauth/core.tsx`) restores that provider (endpoint unchanged, `/auth/gitlab/`),
  rebranded "Sign in with **Arribada**" with the Arribada mark, and **drops the GitHub + Gitea
  buttons** per the owner. Net visible login: **Arribada SSO + Google + email/password**
  (Google is the same accounts as the dashboard; email/password kept as a fallback). The
  `auth-header.tsx` copy is already "Welcome back to Arribada" from `.94`.
  LESSON: a provider labelled "GitLab" here can be a white-label SSO — check `GITLAB_HOST`
  before touching it.
- **EUR default — FIXED in `.94`.** A NEW expense now defaults to the project's own budget
  currency (`allocCcy`) instead of hardcoded EUR; editing keeps the line's currency. NOT
  browser-verified (no session). Other `?? "EUR"` fallbacks in read paths (spend-curve,
  funder-report) are display fallbacks off server data and were left as-is.
- **Expense edit — ADDED in `.94`.** KEY FACT: the backend already had a full edit endpoint
  (`ProjectExpenseDetailEndpoint.patch`, MONEY_ROLES + lead guard) AND the frontend already
  had `updateExpense()` — only the UI was missing. Added an edit mode to the ExpenseModal
  (prefill + PATCH) and a per-row Edit button. PATCH is partial, so `notes`/`incurred_on` are
  preserved. `ProjectExpense` still has no `updated_by` — an audit-trail nicety, not shipped.
  NOT browser-verified.
- **Arribada/Finance strings hardcoded, not translatable** — user said leave i18n for now.

**Mobile — the app is desktop-centric; nobody has opened an authed screen on a phone.**
`.93` + `.94` shipped _safe, desktop-neutral_ responsive fixes (kanban columns, module
side-panels, spreadsheet row min-width, image/upload modals, `workload/list.tsx` grid now
scrolls instead of crushing, Power-K width). All gated `<sm`, so desktop is provably
unchanged — but the authed mobile result is NOT visually confirmed. A `sidebar-menu-hamburger-toggle.tsx`
exists, so the main sidebar has a mobile toggle. Real verified mobile work still needs a
signed-in device session (Point 4).

### GitHub sync — how it works, and a requested TODO (2026-08-18)

Established by reading `plane/arribada/github_sync_task.py`:

- **Routing.** A repo is mapped to a project via that project's `ProjectWikiDoc.github_repo_urls`.
  At sync, a GitHub issue becomes a work item **only when exactly ONE project claims the repo**
  (`_repo_owners` keeps repos with `len(owners) == 1`). A repo claimed by **two projects, or
  none, goes to the triage queue** (`/github-triage`) for manual routing — deliberate, so work
  is never filed under a project that did not ask.
- **No shared/cross-project work item.** A Plane `Issue` has exactly one `project_id`; there is
  no native "one work item in two projects, tick-one-ticks-both". The sync never duplicates an
  issue into multiple projects. Building that would be a real feature against the data model.
- **Direction is GitHub → Plane only.** Verified: **zero writes to the GitHub API** anywhere
  (`GITHUB_API` is used only for GET list + GET single issue). The one reverse behaviour is
  closure reconciliation: an issue **closed on GitHub** → the row is marked closed and its work
  item moved to the project's done state. Finishing a task **in Plane does NOT touch GitHub.**

- **TODO (requested by owner 2026-08-18, not started):** _Plane → GitHub write-back_ — when a
  GitHub-linked work item goes to done in Plane, close the issue on GitHub. Needs a PAT with
  write scope (`GITHUB_PAT` today is read-only), a new backend task/hook in `plane.arribada`,
  and a backend build+deploy. Scope to be agreed (only auto-created linked items? confirmation?
  what about re-opening?). Owner chose "not now, but write it down" — this is the note.

### Timeline / gantt sidebar — 2026-08-18

- **DONE (`.96`):** a state-colour status dot per row in the "Work items" column
  (`issue-layouts/gantt/blocks.tsx`, `IssueGanttSidebarBlock`), off `getProjectStates`.
- **Drag-and-drop is REORDER-ONLY, not re-parent.** `gantt-dnd-HOC.tsx` handles only
  `reorder-above`/`reorder-below`; there is no "make-child" instruction, and `canDrop`
  requires an equal `dragScope` (rows position among their siblings). So dropping a top-level
  item onto another to nest it is refused — the tree is rebuilt from `parent_id`, which the
  drag never sets. To nest today, set the work item's **Parent** in its detail panel.
- **TODO (open, not started):** _drag-to-nest in the timeline_ — attach a make-child
  instruction, call the parent/sub-issue update, refresh the tree. Owner asked whether to
  build it; awaiting go-ahead. Non-trivial (touches sort_order + parent_id + the scope rule).

### Order tracking — closed 2026-08-10

`trackPurchase` had zero call sites, so an approved purchase could never be marked ordered
or received, the decided list drew both states as "Rejected" in red in the list a grant
reviewer reads, and "wait for deliveries" could not do anything because auto-schedule
builds its floors from `expected_on`/`received_on`. Fixed in `e75cd9a12f`: the form exists
(`budget-block.tsx:396`), the two-way ternary is a lookup that cannot call a non-refusal a
refusal, and the status is derived from the dates rather than picked separately — the
scheduler reads the dates, so the dates are the fact.

## Traps that cost real time this week

- **A push does not build the frontend.** The `web` job is gated on `workflow_dispatch`
  with `build_web: true`. Judge the **web job's** conclusion, not the run's.
- **Building is not deploying.** Compose serves `makeplane/plane-*:v1.3.1`; re-tag and
  force-recreate or `docker ps` shows the right tag while serving old code.
- Compose lives at `/opt/arribada-platform/tools/docker-compose.plane.yml`. The one inside
  `/opt/plane-fork` is a decoy. On the droplet the fork remote is `arribada`, not `origin`.
- Frontend `.108` (= `aa1df053d8`) is deployed; backend is `31608607b1` (image
  `arribada/plane-backend:31608607b1`), the `.90` image `6a0c7e1faffd` being its rollback
  target. Next frontend tag should be `.109` or higher — but prefer the commit SHA:
  `TAG` now defaults to `github.sha`, and the numbered tags are not a history (`.77`–`.80`
  are all one image id). See `ROLLBACK.md`.
- **The droplet cannot pull from ghcr.** Its credential is a `gho_` OAuth token with no
  package scopes. The backend images _are_ in ghcr; the droplet just cannot read them, and
  builds locally instead. The frontend is not in ghcr at all — it is a 5-day CI artifact.
  `ROLLBACK.md` §0 has the detail; this is the single biggest gap in the recovery story.
- The frontend image is nginx serving a Vite build at `/usr/share/nginx/html/assets` —
  not Next.js.
- **Take grep markers from the actual diff.** Inventing plausible-sounding strings
  produced a false failure once; minified symbol names are not greppable, string literals
  are.
- `lint-staged` runs its own internal `git stash`. Never run `git stash` yourself — another
  agent may be in the tree.
- Prove a permission test **both ways**: a check that only proves denial passes on an
  endpoint that refuses everyone.
- **`oxlint --fix` is not safe to run in bulk.** `lint-staged` runs it, so a large
  commit invokes it over every staged file at once. Two of its autofixes are wrong
  in this repo: it rewrites `.sort()` into `.toSorted()`, which is ES2023 and does
  not compile against this workspace's lib (five files, and the codebase already
  carries half a dozen comments explaining exactly this); and it **deletes React
  dependencies it cannot see**, which in `portfolio/root.tsx` removed
  `ganttDisplay.showCompleted` from a dependency array whose own comment, two
  lines above, says it must be there. Neither is caught by tests — the first is a
  typecheck failure, the second is silent. Run `oxlint` WITHOUT `--fix` to see
  what is wrong, fix it by hand, and put an `oxlint-disable-next-line` (with the
  reason) on anything the rule is wrong about. Note the directive must be the LAST
  comment line before the code — a `-- reason` that wraps onto a second line
  silently does nothing.
- **Never `rm -rf` a directory that contains a Windows junction into this workspace.** A
  throwaway worktree or a scratch copy made with `mklink /J` (or `New-Item
-ItemType Junction`) looks like a directory to `rm`, which follows it and deletes the
  real files on the other side. This happened three times in one day: one agent lost
  **1242 tracked source files, twice**. Remove the junction first with `rmdir` (cmd) or
  `Remove-Item` on the link itself, verify with `dir /AL`, and only then delete the
  parent. `git worktree remove` is the safe way to drop a worktree.
- **`node_modules` is not reliable while another agent is working.** Concurrent
  `pnpm install`s tear it down: packages extract EMPTY (the directory and the symlink
  both exist, so nothing looks wrong) and `typescript` or
  `@atlaskit/pragmatic-drag-and-drop` vanish mid-run. It presents as a phantom `TS2307`
  in a file nobody touched, or as jsdom failing to boot with `Cannot find module
'@csstools/css-calc'` so that the whole web suite collects **zero** tests and says so
  quietly. Do not chase the bug: check the package directory is non-empty, then
  `Remove-Item -Recurse` the broken `.pnpm` entry and re-run `pnpm install
--frozen-lockfile` — a plain re-install will NOT repair it, because pnpm sees the
  directory and believes the package is already there.
- **`TZ=… <command>` does nothing from Git Bash on Windows**, and it fails as a FALSE
  GREEN. MSYS strips `TZ` when it spawns a native Windows process, so `process.env.TZ`
  arrives `undefined`, `vitest.config.ts`'s `??=` default takes over, and BOTH halves of
  the two-zone loop run under `America/Los_Angeles`. Turbo is then right to hash them
  the same, hits its cache on the second, and prints `FULL TURBO` in under a second —
  which looks like the cache doing its job and is really the eastern zone never
  executing. The tell is the replayed run reporting the SAME `Start at` timestamp and
  the same duration as the first. Nothing is wrong on CI, which is Linux. To check both
  zones on Windows use PowerShell, which does not strip it:
  `$env:TZ='Pacific/Auckland'; pnpm turbo run test --filter=web`. Confirm with
  `node -e "console.log(process.env.TZ)"` before trusting a two-zone result.
