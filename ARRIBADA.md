# Arribada customizations to Plane

Arribada's fork of [Plane](https://github.com/makeplane/plane) (`arribada/plane`, branch
**`arribada/main`**). Backend work lives in a self-contained Django app **`plane.arribada`**
(`apps/api/plane/arribada/`). Frontend work is split: new surfaces go in `apps/web/ce/`,
but ~87 upstream files under `apps/web/core/` are edited in place too, so "our changes are
all in `ce/`" is not true and never was.

> **No secrets in this repo.** Credentials live in `.env.plane` on the deploy host, never
> committed. Every integration is **dormant** until its env vars are set — no errors, no
> logs, just nothing happening. That is deliberate, and it is also how three separate
> features have been silently off for weeks.

## Orientation

Numbers, so you can tell at a glance when this file has rotted again:

|                                        |                                                          |
| -------------------------------------- | -------------------------------------------------------- |
| `plane.arribada` migrations            | `0001` → `0047` (own graph, see traps)                   |
| Models                                 | 28 (26 in `models.py`, 2 in `mcp_models.py`)             |
| Endpoint classes / routes in `urls.py` | 74 (72 in `views.py`, 2 in `mcp.py`) / 74                |
| Python files in the app                | 73                                                       |
| `arribada-*` celery beat entries       | 5                                                        |
| `@shared_task` functions               | 5                                                        |
| Backend tests (`test_*.py`)            | 979 on 2026-11-15 (746 before the review of that day)    |
| Web diff vs upstream                   | 292 files, ~33k insertions (147 in `ce/`, 87 in `core/`) |

Regenerate any of these rather than trusting them:

```sh
git log --oneline -- apps/api/plane/arribada/            # our backend commits
git diff --stat $(git merge-base preview arribada/main) arribada/main -- apps/web
```

---

## Traps

Each of these cost at least a day, or shipped broken and was reported by a user. They all
share one shape: **a green typecheck, a clean lint and a passing test suite, and the
feature is not there.**

### A route not declared in `apps/web/app/routes/core.ts` does not exist

React Router v7 with an **explicit route manifest** — the folders under `app/(all)/…` are
inert. Nothing else imports a page component, so Vite tree-shakes the whole page out of
the bundle. The symptom is that the source contains a string the _served bundle does not_.
Grep the built bundle, not the source. (`b2f049962f`)

Two sub-traps:

- **`extended.ts` is not a second `core.ts`.** Finance was declared there, at top level,
  which put it outside the project layout: no sidebar, no header, none of the scroll
  container `ContentWrapper` provides, and outside the project context the budget block
  reads from. `extended.ts` is for routes that must inherit _no_ wrapper — the public
  timeline is the only legitimate resident. (`95b7f17b90`, `4ec88aafc3`)
- Static segments must be declared **before** the `:param` route that would otherwise
  swallow them (see `profile/:userId/timeline` next to `activity`).

### A sidebar entry has to be registered in four places

Declaring a nav item and rendering one are different acts, and the second list is easy to
miss because the first one makes the feature reachable from _somewhere_.

**Project section** (e.g. Finance) — two live places, measured 2026-11-15:

1. `apps/web/core/components/workspace/sidebar/project-navigation.tsx` — the sidebar's own
   `baseNavigation` list (give the item an explicit `sortOrder`; Overview 0, Disciplines 1.5,
   Finance 7 today) **and** a `t()` key in `packages/i18n/src/locales/{en,fr}` (`sidebar.finance`,
   `sidebar.disciplines` were missing until 2026-11-15; the `name` fallback hid it)
2. `apps/web/app/routes/core.ts` — the route, nested in the project layout

`packages/constants/src/project.ts` (`EProjectFeatureKey`) and
`apps/web/ce/components/projects/navigation/helper.tsx` (the breadcrumb feature dropdown) have
**zero live importers** — Disciplines was added without an enum member and nothing noticed. They
are test-only; do not count them as a place a nav item must be declared.

**Workspace section** (e.g. GitHub triage, Portfolio, Workload):

1. `packages/constants/src/workspace.ts` → `WORKSPACE_SIDEBAR_STATIC_NAVIGATION_ITEMS` (declaration)
2. `packages/constants/src/workspace.ts` → `…STATIC_PINNED_NAVIGATION_ITEMS_LINKS` (**the array that is actually mapped over**)
3. `apps/web/core/components/workspace/sidebar/sidebar-item.tsx` — the `staticItems` allow-list
4. `apps/web/core/components/workspace/sidebar/sidebar-menu-items.tsx` — the renderer

There is no `sortOrder` on `IWorkspaceSidebarNavigationItem`: workspace items draw in the order
of the PINNED array (Projects, Portfolio, GitHub triage, Workload). (`4d98a1da71`, `2cbd04390f`)

### `@/plane-web/*` resolves to `apps/web/ce/*`

Defined once, in `apps/web/tsconfig.json` `paths`; Vite reads it via `vite-tsconfig-paths`
rather than redeclaring it. Upstream points this specifier at `ee/` in the enterprise
build — **this fork has no `ee/`**, so it is always `ce/`. `core/` and `ce/` hold
same-named siblings, so `@/components/x` and `@/plane-web/components/x` are _different
files_: edit the wrong one and you get a clean build and zero behaviour change.

### `t()` renders the missing key, not a fallback

Any string this fork adds has no upstream catalogue entry, so `t("sidebar.finance")` puts
the literal `sidebar.finance` on screen. Add real entries to `packages/i18n/src/locales/{en,fr}/`
**and** keep the defensive fallback to the nav item's `name`. Lowercase single-word keys
(`"portfolio"`, `"workload"`) read correctly by luck and hide the same bug. (`ac96d2892b`)

Vocabulary: **Plane's "Cycle" is a sprint here.** Only translation _values_ were changed —
keys are code and stay `cycle`. "V-cycle" in the setup wizard is the V-model, not a Plane
cycle, and is deliberately untouched. (`b5c3d30861`)

### `@shared_task` must sit directly on its `def`

Twice in one day an edit anchored on `\ndef github_plane_sync():` landed _between_ the
decorator and its function, so `@shared_task` decorated the helper above it. The module
imports, `manage.py check` is clean, every test passes — and Celery never registers the
task, beat schedules a name no worker knows, and the "Sync now" button 502s. (`1e27f8b553`)

Companion: Celery autodiscovery only scans `<app>/tasks.py`, and this app has a module per
task, so **every task module must be imported by name in `ArribadaConfig.ready()`**
(`apps.py`). `scope_snapshot_task` was missed and the snapshot table stayed empty for
weeks while beat fired daily. (`28e614c990`)

The same rule bit upstream: `plane.bgtasks.logger_task.process_logs` is posted by the
`APITokenLogMiddleware` on every `X-Api-Key` request, and only the web process imported that
module. The worker answered "Received unregistered task" 2,516 times in three days (measured
2026-11-15) and its 30 MB log rotation kept under two days of history. It is now listed in
`CELERY_IMPORTS` (`settings/common.py`, `ARRIBADA FIX`); the rows land in `APIActivityLog`,
which upstream's `delete_api_logs` prunes. Note upstream stores the request headers, API key
included, in that table — the same plaintext exposure as `db.APIToken` itself.

`test_beat_schedule.py` guards both. Do not delete it.

### `plane.arribada` has its own migration graph

`apps.py` sets `label = "arribada"`, so this app keeps a `django_migrations` lineage
independent of `plane.db`, and every table is namespaced `arribada_*` via `Meta.db_table`.
Cross-app dependencies on `db` are **named explicitly** in the migration, never inferred —
this app must not assume `db`'s history is applied (see `0036_expense_work_item.py`).

A migration that is written but not registered in the graph typecheck-passes and is
silently skipped. And a hand-written `AlterField` that disagrees with its model leaves the
graph permanently dirty, so every later `makemigrations` wants to correct it. (`7682930249`)

**A `RunPython` in this graph may not be reversible, and two of them are not.** `0038` and
`0014` both delete rows and both reverse to a no-op — `0038` says so in its own docstring,
and there is no dump from before `0014` anywhere. Before deploying anything that touches
`apps/api/plane/arribada/migrations/`, run
`git diff --name-only <deployed>..HEAD -- apps/api/plane/arribada/migrations/ | xargs -r grep -l RunPython`;
any output means you must take a pre-deploy dump first
(`/opt/arribada-platform/tools/plane-predeploy-dump.sh`). Full procedure, including what
"code back, database forward" costs you: **[`ROLLBACK.md`](ROLLBACK.md)**.

**Production has run unpushed code before.** The `ProjectAffineDoc` → `ProjectWikiDoc`
rename and its migration `0009` were already applied in prod while absent from git;
deploying the branch as it stood would have pointed code at a dropped table. To detect it:
`docker cp` the app out of the running container and diff it against HEAD, and compare
`select tablename from pg_tables where tablename like 'arribada%'` against the models'
`db_table` values. **`docker ps` will not tell you** — the fork images are re-tagged
`makeplane/plane-*:v1.3.1`. (`4ba6a175fc`)

### `Project.objects` is a `SoftDeletionManager`

Soft-deleting a project makes `Project.objects.filter(...)` stop matching it, and four
separate surfaces went silently empty — one of them rendering "Nothing is stuck" while 27
issues were stuck. Conversely `link.project` is a plain FK join and applies **no** manager,
so it returns rows `Project.objects` hides; a soft-deleted project stayed publicly
readable. Same for `issue.assignees`, which goes through a soft-deleted table — use the
explicit `IssueAssignee` join. (`e15bc97d29`, `4ec88aafc3`, `95b7f17b90`)

### Two smaller ones with a long tail

- **Unit mismatches discard rows silently.** `if rate.currency != allocation_currency:
continue` blanked the spend chart on all 52 projects, reported three times, because
  every rate is GBP and every allocation was the untouched EUR default. Name what you
  cannot convert; never `continue` past it. (`a97c9df93a`)
- **Python `round()` is banker's rounding.** `round(2.5) == 2`, so half-day effort was
  under-planned by a day. Use `ceil`. (`92e83ef6a5`)

### Money is `MONEY_ROLES` **and** `level="PROJECT"`

The rest of this app runs `allow_permission(..., level="WORKSPACE")` and scopes itself with
`_visible_projects`, which only asks whether the caller is on the project at all. That is
fine for `VIEWER_ROLES` — all three roles are on it — and wrong for money, because the role
tested is then the caller's _workspace_ role: a workspace MEMBER who is a project GUEST read
the budget. `level="PROJECT"` asks the project, and keeps upstream's explicit fall-through
for workspace admins. See the comment on `MONEY_ROLES` in `views.py` and
`test_money_permissions.py`.

---

## Backend (`apps/api/plane/arribada/`)

| File                                         | Purpose                                                                                                                                                          |
| -------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `models.py`                                  | The 26 models — schedules, baselines, effort/allocation, disciplines, finance, milestones, artifacts, checklists, folders, GitHub, public timelines, AI settings |
| `views.py`                                   | 72 endpoint classes; defines `VIEWER_ROLES`, `MONEY_ROLES`, `GANTT_RELATION_TYPES`                                                                               |
| `urls.py`                                    | 72 routes, all named `arribada-*`, mounted at `/api/arribada/`                                                                                                   |
| `serializers.py`                             | One DRF serializer (`ProjectScheduleSerializer`); the rest hand-serialize                                                                                        |
| `scheduling.py`                              | Pure FS/SS `cascade`, `critical_path`, `slack_for_issues` — no ORM                                                                                               |
| `blueprints.py`                              | Device-project blueprint (V-model tracks/phases/tasks) + working-day scheduler, sprint splitter, float — no ORM                                                  |
| `holidays.py`                                | GB/FR public holidays, computed, with substitute-day rules                                                                                                       |
| `rate_presets.py`                            | Indicative hourly rates per market + EUR/GBP conversion                                                                                                          |
| `ai.py`                                      | Provider-agnostic LLM client; key resolved workspace row → env → Plane instance config                                                                           |
| `github_sync_task.py`                        | GitHub → Plane ingestion and closure reconciliation                                                                                                              |
| `github_classification_task.py`              | Daily triage-queue warnings                                                                                                                                      |
| `github_enrich.py`                           | GitHub metadata → Plane fields; declines rather than guesses                                                                                                     |
| `reminder_task.py`                           | Daily overdue / due-today / due-tomorrow reminders                                                                                                               |
| `notify_forward.py`                          | Forwards Plane notifications to the Arribada dashboard                                                                                                           |
| `scope_snapshot_task.py`                     | Daily cycle scope row (burndown history)                                                                                                                         |
| `zulip_notify.py`                            | Best-effort Zulip poster                                                                                                                                         |
| `management/commands/retire_github_inbox.py` | One-shot: retired the GHIN inbox project (below)                                                                                                                 |

32 test files, run with `python -m pytest plane/arribada/` from `apps/api`. They need a real
Postgres (`pytest.ini` uses `--reuse-db --nomigrations`).

**`--nomigrations` has two consequences worth knowing before you trust a green run.**

- **No migration in this app has any test coverage.** pytest builds the schema straight from
  the models and never executes a migration file, so a `RunPython` is never run by the suite
  — `0038`'s `keep_one_discipline` and `unlink_shared_expenses` delete rows on production and
  have never been exercised by a test, in either direction. If you write a data migration,
  its correctness is on you and on the pre-deploy dump; CI will not tell you.
- **`--reuse-db` keeps a stale local database forever.** A model change with no matching
  local schema produces a wall of `column ... does not exist` errors that have nothing to do
  with the test that failed. `--create-db` once, or drop the `test_*` database, before
  believing any of them.

### Beat schedule (`apps/api/plane/celery.py`)

| Entry                                     | Schedule                                               |
| ----------------------------------------- | ------------------------------------------------------ |
| `arribada-cycle-scope-snapshot`           | 23:50 UTC — the last moment still "today" for the team |
| `arribada-due-date-reminders`             | 06:00 UTC                                              |
| `arribada-github-classification-warnings` | 06:30 UTC                                              |
| `arribada-github-plane-sync`              | every 30 min (no-op without `GITHUB_PAT`)              |
| `arribada-notification-forward`           | every 10 min, re-sending a 45-min window               |

All five take their retry policy from `plane/arribada/task_safety.py` — `bind=True`,
`autoretry_for`, `acks_late`, `reject_on_worker_lost`, and an `ArribadaTask` base whose
`on_failure` reports to `log_exception` **and** Zulip. Two of them take a Redis lock.
Two things to know before editing that file:

- **`expire_seconds`, never `expires`.** Beat runs `django_celery_beat`'s DatabaseScheduler,
  whose `ModelEntry._unpack_options` accepts `queue / exchange / routing_key / priority /
headers / expire_seconds` and drops everything else into `**kwargs` **in silence**. An
  entry spelled `expires` looks right in `celery.py` and sets no expiry at all.
- **`acks_late=True` is only safe because all five are idempotent** (`update_or_create` on
  the snapshot, a 20-hour dedup window on both notification tasks, `external_id` dedup on the
  forwarder). Do not copy the policy onto a task that appends.
- **`CELERY_TASK_TIME_LIMIT` is paired with RabbitMQ's `consumer_timeout`, which is 30
  minutes here because no `rabbitmq.conf` overrides the default.** Past that the broker closes
  the channel and requeues a delivery whose task is still running, which under `acks_late` is
  the same task running twice. The limits live in `settings/common.py` (soft 1500 s, hard
  1680 s) and both must stay under 1800 s. Raising either without raising `consumer_timeout`
  on the broker puts the bug straight back.
- **The Redis lock is fenced on the delivery's `task_id`.** Its release is in a `finally`,
  which a SIGKILL never runs, so a killed worker used to leave the key held for its whole TTL
  and the `acks_late` redelivery was refused by its own corpse — `acks_late` bought the two
  locked tasks nothing. `task_lock(..., owner=self.request.id)` lets a redelivery reclaim the
  lock its own dead run left, and only its own.

---

## Feature areas

**Portfolio & Gantt.** Project-level planned dates (`ProjectSchedule`, upstream has none),
dependency arrows and drag-to-link, % complete fill, undo, weekend-aware cascade
auto-schedule, cross-project critical path, gantt grouping bands.

**Baselines & progress.** Versioned `ProjectBaseline` / `BaselineEntry` snapshots plus
per-issue `IssueBaseline`, variance chips, and `CycleScopeSnapshot` for scope creep the
burndown cannot show (it recomputes history from the cycle's _current_ total).

**Effort vs dates.** `IssueEffort` is person-days, independent of duration. `IssueAllocation`
is a percent **per assignee** (two people on one item routinely give it different shares),
and **a missing row means 100%** — deliberately over-stating load, because a planner that
quietly reports spare capacity is the worse failure. Workload and workload-timeline sit on
top of both.

**Disciplines & roster.** `ProjectDiscipline` (what the project needs, covered or not),
`IssueRole` (what an item needs, independent of who is assigned), `ProjectTeamMember` (who
is on it, which disciplines, which country → which holiday table). Gap endpoints for
discipline / assignee / undated.

**Finance.** `ProjectBudget` endpoint (allocation and what is drawn against it),
`ProjectExpense` (non-labour spend, with supplier link and part number), `ProcurementRequest`
(purchase request → lead's decision → expense line), `WorkspaceRoleRate` (hourly cost per
discipline), `IssueFixedCost` (an item a supplier delivers: priced, not costed as our time),
`WorkspaceCurrencySettings`, cost-by-sprint, spend rhythm, and a cross-project my-approvals
queue. Read/write rules: see the money trap above. There is no funder-report _route_ — the
funder report is a payload shape assembled from the milestones and budget endpoints.

Rules decided on 2026-11-15, each after a defect: approving a purchase request dates the
expense line it creates (`incurred_on` = the decision day unless the caller names one; the
expense modal now has an "Incurred on" field — before it no line ever carried a date, so the
spend curve and the rhythm drew zero spend); a rates `PUT` carrying `hourly_rate: 0` for a role
**deletes** that rate (there was no other way to remove one); deleting an `ordered` or
`received` request **keeps** its expense line (the money was spent) while deleting a merely
`approved` one still removes it; the spend-rhythm `rate` is the mean of the last three months
with spend **up to today** (future planned labour stays on the chart but no longer drives
`exhausted_on`); and "the project has a lead" — the condition that keeps a workspace admin out
of the budget — means a lead who can act: an active member of the project, or an admin. A
roster lead with no Plane account, or a `project_lead` who has left, leaves the project
leaderless for that purpose (MARLIN and COMM were in exactly that state, and nobody could
approve a purchase there).

Rules decided on 2026-11-30 (Geoffrey: "on a une vision super chère et erronée"), migration
`0048`. Labour is costed from **recorded effort, never from the length of a date window**,
unless the project asks. Measured on Rewild Cyprus through the connector: the dated items
came to about 1,290 working days of windows (REWLD-62, "validate the server", is done and runs
5 Jan to 30 Jun: about 125 days) while the items carrying a real figure ran at a day or two.
What an item costs now depends on its state:

- **finished**: its recorded actual (`IssueEffort.actual_days`) when there is one, its
  estimate otherwise. Planned for a week, done in a day, costs a day.
- **open**: its estimate. With days already recorded on it, those are spent and
  `max(estimate - actual, 0)` is still to come (it used to cost only the actual, so logging
  progress made the project cheaper).
- **cancelled**: only the recorded actual. With none it is not money (it used to be charged
  in full) and is counted in `labour.cancelled_items`.
- **no effort at all, both dates set**: named in `labour.unestimated` (count, days, and what
  the windows would be worth) and left out, unless `ProjectSchedule.cost_count_unestimated`
  is on, in which case it is costed from its window as before.
- **an effort but no dates**: a finished item lands on `completed_at`; an open one has no day
  to land on, stays out, and is counted in `labour.undated_with_effort`.

The committed total is unchanged in meaning (the whole plan) and is now also cut, in
`allocation.breakdown` and `display.breakdown`, into `spent` / `unconfirmed` / `to_come`.
`ProjectSchedule.cost_spent_basis` decides where finished-but-unconfirmed work falls:
`finished` (default) counts it as spent, `recorded` gives it its own line. The total is the
same under both, and the curve's `spent` series reads the same buckets as the headline. Both
switches are **per project and lead-only** (`COST_POLICY_FIELDS`, read-only in the serializer,
written in `ProjectScheduleEndpoint.patch` after `_lead_guard`): a per-reader toggle would let
the screen and the funder report quote two totals. `ProjectEffortGapEndpoint` (`effort-gap/`)
lists exactly the `labour.unestimated` population and records one figure per row: an actual
for a finished item, an estimate for an open one (the estimate goes behind `_plan_guard`, the
actual does not). `undated-gap/?kind=overdue` hands back the rows behind the overdue warning,
with the same predicate the Overview counts with.

**Milestones & evidence.** `IssueMilestone` marks an item as a deliverable and carries the
funder-facing label; `IssueArtifact` records where the proof lives. A milestone used to be
inferred from a zero-day duration, which was wrong in both directions.

**Checklists.** `IssueChecklistItem` — a work item that belongs to another work item's
checklist, plus a per-project summary.

**Saved orders.** `ProjectIssueOrder` — a named, saved arrangement of a project's items,
appliable later.

**GitHub.** Sync into real projects plus a **triage queue** (`GithubIssue`, keyed by
workspace/repo/number, with a `dismissed` flag). The old "GitHub Inbox" (GHIN) project is
**retired** — `retire_github_inbox.py` moved untouched mirrored issues into `GithubIssue`
and archived rather than deleted anything a human had touched. (`e15bc97d`, `9adb1a52`)

Two routing rules since 2026-11-15: a repo claimed only by archived or soft-deleted projects is
**not fetched** (`_repos_to_sync` is built from the live claims, so a retired project's issues
stop filling the triage queue and the morning digest); and when a repo's single owner changes,
an auto-filed item **stays in its project** and the run reports it under `relocation_refused`
(the toast names it) — moving it carried the old project's `sequence_id` into the new one and
produced two items answering to the same reference. Label hints (`github_enrich.py`) match whole
tokens, not substrings (`workflow` is no longer `low`).

**Published timelines.** `ProjectPublicTimeline` — a read-only, no-login schedule link.
`public/timeline/<anchor>/` deliberately carries no slug and no project id: the anchor is
the only credential, so nothing the caller supplies can widen what is read.
`test_public_timeline.py` pins the exact published field set.

**Your work / home.** A my-work panel and per-user timeline; project folders in the
sidebar (`ProjectFolder` + `ProjectFolderItem`, cycle-checked on move); `ProjectStatusUpdate`
health posts.

**Stickies.** Upstream's notes, extended in `apps/web/core/components/stickies` with free
positioning, resize and a one-click tidy. (`84383153a9`)

**AI planning assistant.** Draft an item, draft a plan, generate sprint tasks, apply a
plan; provider and key per workspace (`WorkspaceAiSettings`).

**Team Hub.** `hub-projects` feeds the Arribada dashboard, gated on `HUB_LINKS_SECRET`.
`ProjectWikiDoc` is the per-project link record (wiki, Drive, chat, GitHub repos).

**MCP server.** `POST /api/arribada/mcp/` — an AI agent (Claude Code, Claude Desktop) reads
this instance through nineteen tools. See the section below; the short version is that every
tool calls the endpoints above rather than the database, so there is one implementation of
each number and one implementation of each permission.

---

## MCP server (`mcp.py`, `mcp_tools.py`, `mcp_auth.py`, `mcp_models.py`)

`POST /api/arribada/mcp/` speaks the Model Context Protocol's Streamable HTTP transport
with the streaming half declined — the spec allows a single `application/json` answer to a
POST, every tool answers in one shot, and an SSE channel held open through the Caddy proxy
would buy nothing. `GET` and `DELETE` answer 405 on purpose, which is what tells a client
there is no server-initiated stream — 405 to a caller holding a token, that is.
Authentication runs first, so an unauthenticated `GET` is a 401 like any other,
and this endpoint tells a stranger nothing about which methods it supports. `GET /api/arribada/mcp/health/` is unauthenticated and
says nothing but the server name and version, so a deploy can prove the route is wired
before anybody pastes a credential into a config.

**Every tool calls an endpoint, not the database.** That is the design and it buys two
things this fork cannot afford to lose. One implementation of every number: `get_project_budget`
IS `ProjectBudgetEndpoint`, so an agent and the web app cannot disagree about a figure a
funder will read. And one implementation of every permission: `allow_permission` runs on a
synthesised request carrying the token's user, so _a route that names a project decides on
the caller's role in that project_ holds for an agent without being restated — and restating
it is how it rots. The handful of tools with no endpoint behind them (`get_work_item`,
`create_work_item`, `add_comment`) do their own ORM work and ask the same predicates by name.

### Three gates, and only the first is ours

1. **The token's grant** — scope (`read` / `write`), `allow_money`, and a project
   allow-list. This can only SUBTRACT. A token can never do anything its owner could not.
2. **The user's role**, asked by the endpoint itself. A GUEST holding a token with
   `allow_money=True` is still refused the budget, because `MONEY_ROLES` is the other half
   of the intersection. `test_mcp.py` pins exactly that.
3. **The project's consent to be written into**: `ProjectSchedule.external_edits`, the
   same switch the wiki sync answers to, **off by default**. No project accepts an agent's
   writes until the lead or a workspace admin turns it on, in Settings, General,
   **External edits** (a switch since `.145`; before that the field was API-only, and a
   lead told to "turn on external edits" found nothing by that name anywhere).

   Who may flip it is `_integration_guard` in `views.py`: the lead OR a workspace admin
   (`_may_edit_plan`, by name), decided 2026-09-25. The other four governance flags
   (`timeline_locked`, `allow_edit_others`, `allow_add_items`, `lead_only_edits`) stay
   behind `_lead_guard`, and a PATCH carrying both kinds is refused whole. The schedule GET
   reports the answer as `can_set_external_edits`, next to `can_set_governance`.

   Which of those four the SERVER enforces, as of 2026-11-15: `lead_only_edits` and
   `allow_edit_others` (a plan write is refused unless the caller is assigned to every item it
   touches, or is the lead or an admin) — both through one decision function,
   `plan_write_refusal` in `plan_guard.py`, used by the middleware on `/api/` **and**, since
   the middleware sees an API-key caller as anonymous, by a hook in `plane/api/views/base.py`
   (`ARRIBADA FIX`) on `/api/v1/`. `GUARDED` also names `IssueViewSet` PUT and POST (a create
   counts as a plan write only when it carries a plan VALUE: the create modal posts every field
   as null). `timeline_locked` and `allow_add_items` remain UI controls for a person (every
   gesture honours them since `.151`: drag-to-nest, dependency linking, undo and the portfolio
   drag used not to) and are enforced only for agents, in `mcp_tools.py`.

A tool the token can never call is not advertised in `tools/list`. That is politeness to
the model, not a control: calling it by name anyway is refused by the grant.

### The plan: a fourth gate, off by default

**The plan** (dates, parent, estimate, sprint and module membership) is writable through
`create_work_item` and `update_work_item` only with the token's **`allow_plan`** grant
(migration `0047`, since `.145`). Until then these tools refused every plan field outright;
an agent proposed a date in a comment and a person set it. That is still what happens
without the grant, and the refusal says how to get it.

With the grant, `_plan_write_guard` in `mcp_tools.py` asks, in order:

1. `allow_plan` on the token (and a write scope, which the grant implies at consent and
   requires at `mcp_token issue`).
2. **The timeline lock.** In the product it is a UI control, not a permission; here it is
   enforced, because an agent that walked through "this plan is agreed" is exactly what the
   padlock exists to stop, and it binds the lead too.
3. **`lead_only_edits`**, answered by `plan_edits_are_lead_only` and `_may_edit_plan` by
   name: the predicates the gantt's own routes decide on, so an agent is refused exactly
   where its user would be refused and admitted exactly where they would be admitted (the
   lead, or a workspace admin).
4. **`allow_edit_others`** (`_own_items_guard`, since `.151`): with the switch off, the
   token's user must be assigned to the item being updated — or to the parent a new item is
   filed under — unless they are the lead or an admin. The same `_all_assigned` predicate
   `plan_guard.py` uses for a person.

Every plan argument is **resolved before anything is written**: a bad sprint name or a start
after the (final) target refuses the whole call, so a state change in the same call does
not half-land. `PLAN_ARGS` maps each argument onto the field in `plan_guard.PLAN_FIELDS` it
writes, and `test_every_plan_argument_names_a_guarded_field` fails if the guard gains a
field nobody decided about. Sprint and module membership REPLACE and soft-delete, like
Plane's own viewsets; a finished sprint is refused as upstream refuses it; a parent that
would close a loop is refused (Plane's own serializer does not check). Write tools also
refuse **unknown arguments**, so `parent_id` or `due_date` is an error rather than a field
silently dropped from a call that reports success.

Created rows are stamped `external_source='arribada-mcp'`, which migration `0043`
already indexed and the v1 `?external_source=` filter already reads, so everything an agent
touched can be found in one query.

Like `ProjectApplyPlanEndpoint` and auto-schedule, these writes **skip the activity feed**,
so they raise no notification. The tool result says so in its own payload rather than
leaving it to be discovered.

### Credentials

`MCPToken` is deliberately not `db.APIToken`: upstream's key is stored in plaintext (and
this fork dumps the database before every migration), carries its owner's whole authority,
cannot be narrowed to a project or kept out of the money, and never expires. Ours stores
SHA-256 of the secret, is narrow by default, expires (90 days, capped at 365), and writes an
`MCPCallLog` row for every call — refusals included. The log keeps the ARGUMENTS and not the
result: a tool result can be a whole budget, and a log that mirrors what it guards is a
second copy of the thing to protect.

The secret is printed once, by the command that mints it, and cannot be read back.

```sh
# on the droplet, in the api container
python manage.py mcp_token issue --name "Claude Code" --email you@arribada.org
python manage.py mcp_token issue --name "Funder report" --email you@arribada.org     --projects TAG,SEA --allow-money --days 30
python manage.py mcp_token issue --name "Planner" --email you@arribada.org --scope write --allow-plan
python manage.py mcp_token list
python manage.py mcp_token revoke --prefix arb_mcp_1a2b3c4d
python manage.py mcp_token calls --limit 20
```

A management command rather than a settings page, because issuing one of these is a rare
deliberate act and a button would let any workspace admin mint an agent credential from a
browser tab somebody left open. The shell is the second factor.

### OAuth 2.1 — built, for the Connectors UI

There are now **two ways in**, and which one a client uses is decided by the client:

- **A bearer token in a config file.** Claude Code. `manage.py mcp_token issue`, the secret
  in an environment variable, `${PLANE_MCP_TOKEN}` in the header — the extension's settings
  schema documents that expansion, so the secret never goes in the JSON.
- **OAuth 2.1.** The claude.ai / Claude Desktop **Connectors** UI, which registers itself
  and expects to sign a human in. It cannot use a pasted token, which is why the first
  attempt produced "impossible to register with the login service" — the connector probed
  for metadata and Plane's Caddy answered `/.well-known/oauth-authorization-server` with
  the SPA's HTML and a 200.

Endpoints, all at the domain root (`oauth_urls.py`, mounted on the root URLconf because RFC
8414 and RFC 9728 derive these paths from the issuer):

| Path                                                                        | What                                                                          |
| --------------------------------------------------------------------------- | ----------------------------------------------------------------------------- |
| `/.well-known/oauth-protected-resource` (+ the RFC 9728 path-suffixed form) | which AS guards the MCP endpoint                                              |
| `/.well-known/oauth-authorization-server`                                   | issuer, endpoints, S256 only                                                  |
| `/oauth/register`                                                           | RFC 7591 dynamic registration, rate-limited                                   |
| `/oauth/authorize`                                                          | consent screen (GET) and the decision (POST)                                  |
| `/oauth/token`                                                              | `authorization_code` and `refresh_token`                                      |
| `/oauth/revoke`                                                             | RFC 7009. Always 200, scoped to the calling client's own tokens               |
| `/oauth/connections`                                                        | the page a person uses: what this account has authorised, and a Revoke button |

**The proxy had to learn about them.** Upstream's Caddyfile routes `/api/*`, `/auth/*` and
`/static/*` here and everything else to the frontend. The patched copy lives at
`/opt/arribada-platform/tools/plane-proxy/Caddyfile` — mounted over the vendored one,
with the untouched original beside it as `Caddyfile.orig`. **A Plane upgrade that changes
the vendored file will be masked by that mount**: re-extract and re-apply the two lines.

**The access token is an ordinary `MCPToken` row** with `kind="oauth"` and a client
attached. `MCPTokenAuthentication` needed no change to accept it, and neither did the three
gates or the audit log. That was the whole point — a second credential type would have been
a second copy of every permission check.

Two deliberate departures from the wiki's version, both because Plane is a different shape:

- **No password is asked for.** Colanode's consent screen takes an email and a password
  because it has no browser session at that point. `/oauth/authorize` is a plain Django view
  behind the session middleware, so a signed-in user lands straight on consent and everyone
  else goes to Plane's own sign-in with `next_path` back here. This code never sees a
  password, and Google/GitLab SSO keeps working — which it could not if the form demanded one.
- **Scope is the grant this fork already has.** Colanode issues one `wiki` scope; the
  consent screen here offers read / finance / write / plan (`plane:plan`, since `.145`) and
  writes them onto the token, so an OAuth token is attenuated by the same gates as a CLI
  one. Read is the floor; ticking plan implies write. A refresh carries the whole grant,
  plan included, onto the new row.
- **A connector's `expires_at` is not a deadline.** The access token lives 24 hours and the
  client renews it by itself for as long as the refresh token lives (180 days). `whoami`
  says so (`renews_automatically`, `renewable_until`) because an agent reading
  `expires_at` alone once told a person their connection would die that afternoon.

The security is in the ORDER, and it is the one thing to preserve if this is ever edited:
the client and its `redirect_uri` are validated **before** anything is reported by
redirecting. Reverse that and this becomes an open redirector wearing a trusted hostname.
Beyond it: PKCE S256 required (`plain` neither advertised nor accepted), codes single-use
through a conditional UPDATE rather than read-then-write, refresh tokens rotated on every
use, and the refresh prefix `arb_mcpr_` deliberately NOT starting with `arb_mcp_` so a
refresh token sent as a bearer dies at the prefix check.

Registration is open because the protocol requires it, and grants nothing: no token exists
until a signed-in human presses a button on the consent screen.

**Revocation is self-service, and that was a gap worth closing.** The flow let anybody on
the team authorise a connector from a browser while taking it back still needed a shell on
the droplet — a grant a person can give and cannot take back is not a grant they control.
`/oauth/connections` is session-authenticated, lists both kinds of token (a connector and a
`mcp_token issue` one look different now, which they did not before), and revokes by
queryset rather than by trusting the id in the form. `/oauth/revoke` is the machine half:
naming either the access or the refresh secret kills the row, because they are one row.

Two rules on that endpoint that look like quirks and are not. It answers **200 whether or
not anything matched** — RFC 7009 says so, and an endpoint that said "no such token" would
be an unauthenticated oracle for whether a string is a live credential. And it is **scoped
to the calling client**: registration is open, so without that, any registered client could
cut anybody's integration by presenting a token it had seen.

`test_mcp_oauth.py` walks the whole chain — register, authorize, consent, exchange, then
call the MCP server with what came out — because every piece can be individually right and
the chain still not work. Fifty tests (the refresh rotation is atomic since `.151`: a mint
that fails leaves the old refresh token usable).

---

## Configuration

All read directly via `os.environ` inside the app — nothing arribada-specific is in
`plane/settings/`, with the three infrastructure knobs noted below as the exception:
`CONN_MAX_AGE` / `CONN_HEALTH_CHECKS` (must be set together — see the comment in
`plane/settings/common.py`) and `REDIS_SOCKET_TIMEOUT` / `REDIS_SOCKET_CONNECT_TIMEOUT`.
Their defaults are correct; they exist so a bad day can be tuned without a rebuild.

| Env var(s)                                                                                 | Enables                                                                                                                                                                                          | Without it                                                                      |
| ------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------- |
| `GITHUB_PAT` (+ `GITHUB_SYNC_REPOS`)                                                       | GitHub sync. `GITHUB_SYNC_REPOS` **adds to** the repos mapped on `ProjectWikiDoc`, it does not replace them                                                                                      | sync is a silent no-op                                                          |
| `ARRIBADA_TASK_ALERT_STREAM` / `_TOPIC`                                                    | Where a dead scheduled task is reported (reuses the `ARRIBADA_ZULIP_*` bot)                                                                                                                      | defaults to stream `alerts`, topic `plane tasks`                                |
| `ARRIBADA_NOTIFY_URL` + `ARRIBADA_NOTIFY_SECRET`                                           | Forwarding Plane notifications to the dashboard bell                                                                                                                                             | no-op                                                                           |
| `HUB_LINKS_SECRET`                                                                         | `hub-projects` and `team-sync` (server-to-server, `X-Hub-Secret`)                                                                                                                                | endpoints answer 503 `not_configured`                                           |
| `WIKI_PROJECT_LINK_SECRET` (+ `WIKI_BASE_URL`)                                             | The wiki project template link: `wiki-projects` (wiki → Plane, `X-Wiki-Secret`) and "Create the wiki project" (Plane → wiki, `X-Project-Secret`). Same value as the wiki's `projects.linkSecret` | `wiki-projects` answers 503; the button reports the link is not set up          |
| `ARRIBADA_AI_API_KEY` (or `GROQ_API_KEY`), `ARRIBADA_AI_PROVIDER` / `_BASE_URL` / `_MODEL` | AI assistant, deploy-wide. Falls back to the workspace row, then Plane instance config                                                                                                           | assistant unavailable                                                           |
| `ARRIBADA_ZULIP_SITE` / `_BOT_EMAIL` / `_API_KEY`                                          | Reminders → Zulip channel                                                                                                                                                                        | no-op                                                                           |
| `WEB_URL`                                                                                  | Correct links in reminders and forwarded notifications                                                                                                                                           | reminders default to `https://plane.arribada.org`; forwarded links are relative |

---

## CI (`.github/workflows/arribada-build.yml`)

Builds on GitHub Actions, **not** on the droplet: the web build peaks at 2-4 GB and the
droplet has ~3.8 GB free next to a live Postgres, so the OOM killer would take out
production rather than the build. The backend image is pushed to
`ghcr.io/arribada/plane-backend:$TAG`; the web image is `workflow_dispatch` only (30-40 min)
and ships as a gzipped tar artifact.

> ⚠️ **That backend push does not work.** `ghcr.io/arribada/plane-backend` holds **zero**
> images — the credential 403s, which is why the deploy script judges the _web_ job's
> conclusion and ignores the run's, and why the backend is in practice built on the droplet
> by `/opt/plane-fork/build-be.sh`. Every backend image that exists, **including both
> rollback targets**, lives only in that droplet's `/var/lib/docker`. See
> [`ROLLBACK.md`](ROLLBACK.md).

`TAG` defaults to `github.sha`, not to a fixed string. It used to default to
`v1.3.1-arribada.1`, so any plain push overwrote that tag and a tag identified nothing — the
droplet has `.5` dated five days after `.4`, and `.77`–`.80` sharing one image id. Both build
steps also stamp `org.opencontainers.image.revision`, so `docker inspect` answers "which
commit is this?" without trusting a tag.

Four guards, each earned:

1. `makemigrations arribada --check --dry-run`, run **inside the shipped image** and scoped
   to `arribada`. On the runner it reports phantom drift, because Plane derives timezone
   choices from the system tz database and a newer tzdata reports changes in upstream's
   `db` app.
2. A route assertion — the app can be in `INSTALLED_APPS` and still be unreachable if
   `urls.py` is not wired.
3. The arribada test suite, in the candidate image **before** the push, so a red test
   cannot produce a deployable artifact.
4. A **minimum collected-test count**. `pytest.ini` collects `test_*.py`, and these files
   were once `tests_*.py`: the run collected zero and went green while testing nothing.
   Exit code 5 catches losing them all; the floor catches losing some. **Raise the floor
   when you add tests.**

Gotchas in that file: `+` is legal semver build metadata and **illegal** in a Docker tag; a
multi-line `python -c` inside a `run: |` block is a parse error whether or not you indent
it, hence the deliberate one-liners; `grep -c` exits 1 on zero, so the count is guarded with
`|| true` or `set -e` kills the script before the diagnostic prints.

`pnpm/action-setup@v4` takes **no** `version:` — pnpm is pinned by `packageManager` in
`package.json` and passing both makes the action error. `turbo.json` has
`check:types` `dependsOn: ["^build"]`, so workspace packages must build before `apps/web`
typechecks; running `tsc` directly in `apps/web` gives misleading errors.
