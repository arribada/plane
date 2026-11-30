# Copyright (c) 2026-present Arribada Initiative and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

import hmac
import html
import json
import math
import os
import re
import uuid
from collections import defaultdict
from datetime import date, timedelta

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, F, Max, Min, OuterRef, Q, Sum
from django.db.models.functions import Lower
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response

from plane.app.permissions import ROLE, allow_permission
from plane.app.serializers import ProjectSerializer
from plane.app.views.base import BaseAPIView
from plane.db.models import Cycle, CycleIssue, Issue, IssueAssignee, ModuleIssue, Project, ProjectMember, State, User, WorkspaceMember
from plane.db.models import IssueRelation

from plane.db.models import Workspace

from .holidays import COUNTRIES, DEFAULT_COUNTRY, holidays_for
from .models import (
    PROJECT_ROLES,
    canonical_role,
    IssueBaseline,
    BaselineEntry,
    IssueArtifact,
    GithubIssue,
    IssueChecklistItem,
    IssueEffort,
    IssueMilestone,
    IssueRole,
    ProjectDiscipline,
    ProjectFolder,
    ProjectIssueOrder,
    ProjectFolderItem,
    ProjectPublicTimeline,
    ProjectBaseline,
    ProjectSchedule,
    ProjectStatusUpdate,
    ProjectTeamMember,
    ProcurementRequest,
    ProjectExpense,
    ProjectWikiDoc,
    WorkspaceAiSettings,
    WorkspaceCurrencySettings,
    WorkspaceNonWorkingDay,
    WorkspaceRoleRate,
)
from .rate_presets import (
    DEFAULT_EUR_GBP_RATE,
    DEFAULT_RATE_CAPTURED_ON,
    DISPLAY_CURRENCIES,
    convert as _convert_money,
    preset_payload,
)
from .scheduling import (
    add_working_days,
    build_edges,
    cascade,
    critical_path,
    critical_path_report,
    slack_for_issues,
    weekdays_between,
)
from .serializers import COST_POLICY_FIELDS, MONEY_FIELDS, ProjectScheduleSerializer

VIEWER_ROLES = [ROLE.ADMIN, ROLE.MEMBER, ROLE.GUEST]

# What a money surface may be read or written by. A guest here is typically a
# funder or a partner invited to follow one project, and the allocation, the
# hourly rates, a supplier's name and the purchase queue are not what they were
# invited to read. The Finance tab has excluded guests since it shipped — but the
# client is not where that rule holds, and the same figures were reachable
# straight from the API and, until this landed, from the guest-visible Overview
# page.
#
# Deliberately a separate list rather than a narrowing of VIEWER_ROLES. Every
# other endpoint on that list — the schedule, the deliverables, the work items,
# the team — is meant to answer a guest, and editing it in place would silently
# close all of them.
MONEY_ROLES = [ROLE.ADMIN, ROLE.MEMBER]

# THE RULE: a route that names a project decides on the caller's role IN THAT
# PROJECT. `level="PROJECT"`, on every method, read and write alike.
#
# This started as a rule about money and it was never a rule about money. At
# level="WORKSPACE" the role `allow_permission` tests is the caller's WORKSPACE
# role, and the app then scopes itself with `_visible_projects`, which asks only
# "is the caller a member of this project at all" — a question a GUEST answers
# yes to. So the one person who matters — workspace MEMBER, project GUEST: the
# funder given an ordinary seat because they also work here, or anybody demoted
# on the one project they are not supposed to steer — was tested as a MEMBER on
# every endpoint in this file.
#
# The first fix argued that was harmless "while the role list is VIEWER_ROLES,
# because all three roles are on it and the role question has no answer to get
# wrong". That is true, and it is true only of reads. Every write here sits on
# `[ROLE.ADMIN, ROLE.MEMBER]`, where the role question does have an answer to get
# wrong, and it was getting it wrong on roughly thirty endpoints: a project guest
# could rewrite every date in the project, delete the baseline that records what
# was promised to a funder, replace the roster, and inflate the days that the
# printed cost annex multiplies by an hourly rate.
#
# So the level is now a property of the ROUTE, not of the handler's role list.
# If the URL says `<uuid:project_id>`, the decorator asks the project. There is
# no endpoint-by-endpoint judgement left to make and therefore none to get wrong,
# and `test_project_role_boundary.py` walks the URLconf and asserts it, so the
# next endpoint added is covered before anybody thinks about it.
#
# level="PROJECT" is upstream Plane's own idiom rather than something invented
# here: `allow_permission` falls through to an explicit second branch that admits
# a WORKSPACE ADMIN whatever their project role, so an admin is never locked out
# of a project they are on. See plane/app/permissions/base.py.
#
# What it does NOT admit is a workspace admin who is not on the project at all —
# and that costs nothing, because `_visible_projects` already refused that caller
# with a 404 before any of this. Nobody who was being served stops being served;
# on the reads the denial just moves one line earlier and says 403 instead of
# 404. Project scoping is a property of the whole fork: the same admin cannot
# read that project's schedule or work items either.
#
# TWO PLACES THE DECORATOR CANNOT REACH, both of which then belong to the view:
#
# 1. A workspace route with no project in the URL. `level="PROJECT"` reads
#    `kwargs["project_id"]` and would KeyError. The rate card and my-approvals
#    are genuinely workspace facts and stay at level="WORKSPACE" deliberately.
# 2. A project id taken from the request BODY — adopt-issues, the GitHub filing
#    endpoints, folder assignment. The decorator never sees it, so the view
#    scopes it itself: `_visible_projects` to read, `_writable_projects` to
#    write. The second exists precisely because the first admits guests.

# A PLAN DATE IS A PLAIN DAY, NOT AN INSTANT — so "today" here is
# `timezone.localdate()`, never `timezone.now().date()`.
#
# `TimezoneMixin`, which every view in this file inherits through `BaseAPIView`,
# activates the caller's own zone on each request (see plane/app/views/base.py).
# `localdate()` honours that activation; `now().date()` throws it away and answers
# the SERVER's UTC day. The difference is one day, for a third of every day, for
# everybody who is not sitting on the Greenwich meridian — and it is one day in
# the direction that matters: a lead in Auckland opening the planner at 9am on
# Tuesday was offered Monday, and the apply step then WROTE Monday onto real work
# items. The dates in this fork are not timestamps: a start date, a target date,
# a rate-capture date and a baseline's name are all statements about a calendar
# square that a human is looking at, and the only calendar that exists is theirs.
#
# The three ways a call is allowed to stay on `timezone.now()`:
#
#   * it wants an INSTANT, not a day — `completed_at`, `revoked_at`, `filed_at`,
#     a cache epoch. Those are DateTimeFields and UTC is exactly right.
#   * it is a bound rather than a day, where every caller must agree on the same
#     answer. `_plan_date_ceiling` is the one, and it says so in place.
#   * it runs with no request at all, so there is no caller's zone to honour —
#     the Celery jobs, which are in their own modules and not in this file.
#
# Anything else in here reading `timezone.now().date()` is a bug that has not
# been noticed yet.

# Only sequencing relations get drawn as gantt arrows; relates_to/duplicate are noise.
GANTT_RELATION_TYPES = ["finish_before", "start_before", "blocked_by", "finish_after", "start_after"]


# State groups in which the work is over, one way or the other. A finished
# item's dates are a record of what happened; nothing that plans may rewrite them.
FINISHED_STATE_GROUPS = ("completed", "cancelled")


def _project_graph(project_id, slug):
    """(issues-by-id dict of dates, list of relation dicts) for a project.

    Each issue also carries `finished`: whether its state group says the work
    is over. The reflow leaves those dates alone and still cascades FROM them;
    the float and critical-path readers ignore the key.
    """
    issues = {
        str(i["id"]): {
            "start": i["start_date"],
            "target": i["target_date"],
            "finished": i["state__group"] in FINISHED_STATE_GROUPS,
        }
        for i in Issue.issue_objects.filter(project_id=project_id, workspace__slug=slug).values(
            "id", "start_date", "target_date", "state__group"
        )
    }
    relations = list(
        IssueRelation.objects.filter(
            project_id=project_id,
            workspace__slug=slug,
            relation_type__in=GANTT_RELATION_TYPES,
            deleted_at__isnull=True,
        ).values("issue_id", "related_issue_id", "relation_type")
    )
    for r in relations:
        r["issue_id"] = str(r["issue_id"])
        r["related_issue_id"] = str(r["related_issue_id"])
    return issues, relations


def _delivery_floors(project_id):
    """{issue_id: date} an item cannot start before, because a part is not there yet.

    Empty unless the project asked for it. `schedule_from_deliveries` is off by
    default and deliberately per project: a planner that silently pushed
    somebody's dates because a colleague typed a supplier's promise into a
    purchase form is a planner nobody trusts, and most projects here have no
    hardware waiting on anything. A project that IS gated on a twelve-week chip
    lead time turns it on once and the floor then holds for every reflow — and,
    since this was lifted out of the auto-schedule endpoint, for every drag that
    pushes a chain as well. Two features disagreeing about whether a delivery is
    a constraint would be worse than neither respecting it.

    `received_on` wins over `expected_on` where both exist: once the parts are on
    the bench, what the supplier promised is history.
    """
    schedule_row = ProjectSchedule.objects.filter(project_id=project_id).first()
    if not schedule_row or not schedule_row.schedule_from_deliveries:
        return {}
    floors = {}
    for row in ProcurementRequest.objects.filter(
        project_id=project_id,
        issue__isnull=False,
        status__in=[
            ProcurementRequest.APPROVED,
            ProcurementRequest.ORDERED,
            ProcurementRequest.RECEIVED,
        ],
    ).only("issue_id", "expected_on", "received_on"):
        landing = row.received_on or row.expected_on
        if not landing:
            continue
        key = str(row.issue_id)
        # Two parts for one task: the later one is what it waits for.
        if key not in floors or landing > floors[key]:
            floors[key] = landing
    return floors


def _visible_projects(request, slug):
    """Projects of the workspace the requesting user is an active member of.

    Any role, GUEST included — this answers "may they SEE it". For anything that
    writes, use `_writable_projects` instead.
    """
    return Project.objects.filter(
        workspace__slug=slug,
        project_projectmember__member=request.user,
        project_projectmember__is_active=True,
    )


def _is_workspace_admin(user, slug):
    return WorkspaceMember.objects.filter(
        member=user, workspace__slug=slug, role=ROLE.ADMIN.value, is_active=True
    ).exists()


def _writable_projects(request, slug):
    """Projects of the workspace the caller may CHANGE. Same answer as the
    decorator, for the ids the decorator never sees.

    `allow_permission([ADMIN, MEMBER], level="PROJECT")` covers a project named in
    the URL. It cannot cover one named in the request body — adopt-issues, the
    GitHub filing endpoints, folder assignment — and those were all scoped with
    `_visible_projects`, which admits a GUEST. So a guest on a project could pass
    its id in a body and have work items created in it, or its backlog closed.
    This asks the same two questions the decorator asks, in the same order:

    - an active ProjectMember whose role is MEMBER or above, or
    - a workspace ADMIN who is on the project at all (upstream's fall-through).

    Both conditions on ONE `.filter()` call on purpose: split across two, Django
    joins the membership table twice and would match a project where *some* row is
    active and *some other* row is a member.
    """
    if _is_workspace_admin(request.user, slug):
        return _visible_projects(request, slug)
    return Project.objects.filter(
        workspace__slug=slug,
        project_projectmember__member=request.user,
        project_projectmember__is_active=True,
        project_projectmember__role__gte=ROLE.MEMBER.value,
    )


def _has_project_role(user, slug, project_id, roles):
    """Whether `user` would pass `allow_permission(roles, level="PROJECT")` here.

    For the one case a decorator cannot express: a single response carrying
    fields with two different audiences. The project schedule is the example —
    its dates are a guest's to read and the allocation beside them is not, and
    they arrive from the same row through the same serializer.
    """
    values = [role.value if isinstance(role, ROLE) else role for role in roles]
    on_project = ProjectMember.objects.filter(
        member=user, workspace__slug=slug, project_id=project_id, is_active=True
    )
    if on_project.filter(role__in=values).exists():
        return True
    return on_project.exists() and _is_workspace_admin(user, slug)


_GH_URL_RE = re.compile(r"https?://github\.com/[^\s\"'<>)]+", re.IGNORECASE)


def _github_url(text):
    """First github.com URL found in a blob of html/text, or None.

    The source is HTML, so decode entities (&amp; -> &) and cut at any quote/bracket
    that decoding reveals, otherwise a query-string URL leaks an `&amp;` into the link.
    """
    if not text:
        return None
    m = _GH_URL_RE.search(str(text))
    if not m:
        return None
    url = re.split(r"[\"'<>\s]", html.unescape(m.group(0)))[0]
    return url.rstrip(".,;") or None


def _ci(queryset, field, value):
    """`field` equals `value`, case-insensitively, USING THE INDEX.

    Django compiles `__iexact` to `UPPER(col) = UPPER(%s)`. Every case-insensitive
    index in this app is on `lower(col)` — that is what a `UniqueConstraint` over
    `Lower("name")` builds, and it is the shape Postgres needs to answer these
    lookups without reading the table. `UPPER(...)` matches none of them, so all
    four `__iexact` call sites in the fork sequential-scanned; EXPLAIN on
    production confirmed it. One of them sits inside `TeamSyncEndpoint`'s uncapped
    loop over the request body, where a five-thousand-entry push from the wiki was
    five thousand sequential scans.

    Annotating `Lower(field)` and comparing to a lowered value emits exactly
    `LOWER(col) = %s`, which the existing indexes serve. The answer is unchanged.

    NOT `filter(col=value.lower())`: the stored value keeps its own capitalisation
    ("Firmware" is a real row), so an exact match would miss it, fail to find the
    row it is supposed to update, and then try to insert a duplicate straight into
    a case-insensitive unique index.
    """
    key = f"_ci_{field}"
    return queryset.annotate(**{key: Lower(field)}).filter(**{key: str(value or "").lower()})


def _uuid_list(values):
    """Only the well-formed UUIDs in `values`, as strings.

    A malformed id in a request body must never reach a UUIDField lookup: Django
    raises there rather than simply not matching, which turns a client typo into a 500.
    """
    out = []
    for value in values or []:
        try:
            out.append(str(uuid.UUID(str(value))))
        except (AttributeError, TypeError, ValueError):
            continue
    return out


def _assignable_member_ids(project_id, member_ids=None):
    """Users Plane will accept as assignees on this project.

    Mirrors the check IssueSerializer.validate does (role >= MEMBER and is_active):
    a guest or a deactivated member cannot own a work item, so proposing them would
    produce a plan that silently fails to apply.
    """
    qs = ProjectMember.objects.filter(
        project_id=project_id, is_active=True, role__gte=ROLE.MEMBER.value
    )
    if member_ids is not None:
        qs = qs.filter(member_id__in=list(member_ids))
    return {str(m) for m in qs.values_list("member_id", flat=True)}


def _clean_roles(values):
    """A person's disciplines: trimmed, de-duplicated, bounded, order preserved.

    No membership test against PROJECT_ROLES — free text is accepted on purpose (see
    the constant); this only stops a client writing a novel into a JSON column.
    """
    out = []
    seen = set()
    for value in values or []:
        # Folds retired names onto the surviving one, so anything still writing
        # "project lead" (the wiki leader sync did) lands as "project manager"
        # instead of creating a second discipline nobody's tasks ask for.
        role = canonical_role(value)[:80]
        if not role or role.lower() in seen:
            continue
        seen.add(role.lower())
        out.append(role)
        if len(out) >= 12:
            break
    return out


def _team_rows(project_id):
    """The project roster in the shape the UI and the Overview both consume.

    `in_plane` and `assignable` are two different facts and the UI needs both to
    explain itself: someone can be on the roster with no Plane account at all, or have
    an account but not be a member of *this* project — in either case the assistant
    cannot hand them a work item, and the user deserves to be told which it is.
    """
    rows = list(ProjectTeamMember.objects.filter(project_id=project_id))
    linked = [str(r.member_id) for r in rows if r.member_id]
    assignable = _assignable_member_ids(project_id, linked) if linked else set()
    return [
        {
            "id": str(r.id),
            "member_id": str(r.member_id) if r.member_id else None,
            "name": r.name,
            "email": r.email or "",
            "roles": list(r.roles or []),
            "is_lead": bool(r.is_lead),
            "source": r.source,
            "in_plane": bool(r.member_id),
            "assignable": str(r.member_id) in assignable if r.member_id else False,
        }
        for r in rows
    ]


def _role_holders(project_id):
    """{lowercased discipline: user_id} — who a work item needing that discipline goes to.

    Only a roster entry Plane will actually accept as an assignee can hold a discipline
    here (linked account, active project member, role >= MEMBER). Everyone else holds it
    on paper, which is the normal state of this instance and not a failure: the
    requirement stays recorded on the item and materialises the day they get an account.

    Where two people share a discipline the lead wins, then the first by name. A stable
    tie-break, not an arbitrary one — otherwise every reconcile pass could hand the same
    work to a different engineer and the feed would fill with phantom re-assignments.
    """
    rows = list(ProjectTeamMember.objects.filter(project_id=project_id))
    linked = [str(r.member_id) for r in rows if r.member_id]
    assignable = _assignable_member_ids(project_id, linked) if linked else set()
    holders = {}
    for row in sorted(rows, key=lambda r: (not r.is_lead, (r.name or "").lower())):
        if not row.member_id or str(row.member_id) not in assignable:
            continue
        for role in row.roles or []:
            holders.setdefault(str(role).strip().lower(), str(row.member_id))
    return holders


def _role_vocabulary(project_id):
    """The disciplines the planning assistant may name on this project.

    The project's own roster comes first, because that is where the real vocabulary
    lives — a project with an acoustics person needs the model to be able to answer
    "acoustics". The standard list is appended as the floor, so a project whose roster
    is still empty does not leave the model with nothing to say.
    """
    out, seen = [], set()
    for roles in ProjectTeamMember.objects.filter(project_id=project_id).values_list("roles", flat=True):
        for role in _clean_roles(roles):
            if role.lower() not in seen:
                seen.add(role.lower())
                out.append(role)
    for value, _label in PROJECT_ROLES:
        if value.lower() not in seen:
            seen.add(value.lower())
            out.append(value)
    return out


def _materialise_issue_roles(project, actor_id, issue_ids=None, origin=None):
    """Point every work item carrying a discipline at whoever currently holds it.

    Called after anything that can change the answer — a roster edit, a wiki sync, a
    plan being applied — because the roles are the durable fact and the assignments are
    derived from them. ADD only: a person a human put on an item by hand is never taken
    off, the same rule apply-plan follows.

    Bounded and idempotent by construction: the roster, the roles and the current
    assignee rows are read in a fixed number of queries whatever the size of the
    project, and the write is one bulk_create whose ignore_conflicts absorbs both a
    re-run and the race with someone assigning by hand in the UI. Returns the ids of
    the issues that gained an owner.
    """
    from plane.bgtasks.issue_activities_task import issue_activity

    holders = _role_holders(project.id)
    if not holders:
        return set()

    role_rows = IssueRole.objects.filter(
        issue__project_id=project.id, issue__deleted_at__isnull=True
    )
    if issue_ids is not None:
        role_rows = role_rows.filter(issue_id__in=list(issue_ids))
    wanted = defaultdict(set)
    for issue_id, role in role_rows.values_list("issue_id", "role"):
        holder = holders.get(str(role).strip().lower())
        if holder:
            wanted[str(issue_id)].add(holder)
    if not wanted:
        return set()

    # Read through IssueAssignee and never the `assignees` m2m: assignee rows are
    # soft-deleted and a m2m join does not apply the through model's manager, so a
    # removed owner would still look present and the item would never be re-pointed.
    current = defaultdict(set)
    for a in IssueAssignee.objects.filter(
        issue_id__in=list(wanted.keys()), deleted_at__isnull=True
    ).values("issue_id", "assignee_id"):
        current[str(a["issue_id"])].add(str(a["assignee_id"]))

    new_links, gained = [], {}
    for issue_id, owners in wanted.items():
        to_add = owners - current[issue_id]
        if not to_add:
            continue
        gained[issue_id] = to_add
        for assignee_id in sorted(to_add):
            # bulk_create bypasses save(), so the denormalised project/workspace columns
            # have to be set here or the rows land with NULLs — same construction as
            # IssueSerializer.create upstream.
            new_links.append(
                IssueAssignee(
                    issue_id=issue_id,
                    assignee_id=assignee_id,
                    project_id=project.id,
                    workspace_id=project.workspace_id,
                    created_by_id=actor_id,
                )
            )
    if not new_links:
        return set()
    IssueAssignee.objects.bulk_create(new_links, batch_size=100, ignore_conflicts=True)

    # Writing the rows notifies nobody on its own; track_assignees inside this task is
    # what creates the activity, subscribes the new owner and sends the mail — an
    # assignment nobody is told about is not an assignment. Skipped entirely when there
    # is no actor to attribute it to: the notification fan-out dereferences actor_id, and
    # a silent hand-over beats a crashed roster sync.
    if actor_id:
        for issue_id, added in gained.items():
            issue_activity.delay(
                type="issue.activity.updated",
                requested_data=json.dumps({"assignee_ids": sorted(current[issue_id] | added)}),
                actor_id=str(actor_id),
                issue_id=str(issue_id),
                project_id=str(project.id),
                current_instance=json.dumps({"assignee_ids": sorted(current[issue_id])}),
                epoch=int(timezone.now().timestamp()),
                notification=True,
                origin=origin,
            )
    return set(gained.keys())


def _plan_candidates(project_id, load_projects):
    """The people the planning assistant may propose as owners, with the disciplines
    and the current load it needs in order to choose between them.

    Refs are opaque (P1, P2) for the same reason the work items get T-refs: a UUID in
    a prompt is tokens wasted and an invitation to hallucinate a plausible one back.

    Ordered by name rather than by load, so the ref a person gets does not move between
    two runs and P1 is not systematically the idlest (and so the likeliest to be picked).
    """
    member_ids = _assignable_member_ids(project_id)
    if not member_ids:
        return []
    roles_of = {}
    for row in ProjectTeamMember.objects.filter(project_id=project_id, member_id__in=list(member_ids)):
        if row.roles and str(row.member_id) not in roles_of:
            roles_of[str(row.member_id)] = _clean_roles(row.roles)
    load = _load_by_assignee(load_projects)
    people = []
    for user in User.objects.filter(id__in=list(member_ids)):
        stats = load.get(str(user.id), {})
        people.append(
            {
                "user_id": str(user.id),
                "name": user.display_name or user.first_name or user.email,
                "roles": roles_of.get(str(user.id), []),
                "assigned": stats.get("assigned", 0),
                "overdue": stats.get("overdue", 0),
            }
        )
    people.sort(key=lambda c: (c["name"] or "").lower())
    for index, person in enumerate(people):
        person["ref"] = f"P{index + 1}"
    return people


def _users_by_email(slug, emails):
    """{lowercased address: User} for active members of the workspace.

    The roster links a person to a Plane account through their address and nothing
    else. Matching on a display name would be a guess, and "Tom" is two different
    people here — a wrong link would hand someone else's work to the wrong person.
    """
    wanted = {str(e).strip().lower() for e in emails if e and str(e).strip()}
    if not wanted:
        return {}
    lookup = Q()
    for address in wanted:
        lookup |= Q(email__iexact=address)
    users = User.objects.filter(lookup).filter(
        id__in=WorkspaceMember.objects.filter(workspace__slug=slug, is_active=True).values("member_id")
    )
    return {u.email.lower(): u for u in users if u.email}


def _load_by_assignee(projects):
    """Open assigned work per user across `projects`: how much, how much overdue,
    how much due this week, and the estimate points behind it.

    Shared by the workload view and by the planning assistant, which needs the same
    numbers to spread work instead of piling it on whoever is already drowning.
    Counted through IssueAssignee and never through the `assignees` m2m: assignee rows
    are soft-deleted, and a m2m join does not apply the through model's manager, so an
    issue whose only assignee was removed would still count against them.
    """
    today = timezone.localdate()
    week = today + timedelta(days=7)
    active = IssueAssignee.objects.filter(
        issue__project__in=projects, issue__deleted_at__isnull=True, deleted_at__isnull=True
    ).exclude(issue__state__group__in=["completed", "cancelled"])
    return {
        str(r["assignee_id"]): r
        for r in active.values("assignee_id").annotate(
            assigned=Count("issue_id", distinct=True),
            overdue=Count("issue_id", filter=Q(issue__target_date__lt=today), distinct=True),
            due_week=Count(
                "issue_id",
                filter=Q(issue__target_date__gte=today, issue__target_date__lte=week),
                distinct=True,
            ),
            points=Sum("issue__point"),
        )
    }


class PortfolioEndpoint(BaseAPIView):
    """One row per project: the planned range, the range derived from its work
    items, and how many items cannot be placed on a timeline at all.

    The undated count is deliberately surfaced rather than hidden: a rolled-up bar
    built from 5 dated items out of 23 is a lie, and the caller must be able to say so.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        include_archived = request.GET.get("include_archived", "false") == "true"

        projects = _visible_projects(request, slug)
        if not include_archived:
            projects = projects.filter(archived_at__isnull=True)
        projects = projects.values(
            "id", "name", "identifier", "logo_props", "archived_at", "project_lead_id"
        )

        project_ids = [p["id"] for p in projects]

        schedules = {
            s.project_id: s
            for s in ProjectSchedule.objects.filter(project_id__in=project_ids)
        }

        # Baseline roll-up: the last committed target in each project's NEWEST
        # baseline, so the UI can show drift (current derived target vs the
        # frozen one).
        #
        # Read from `BaselineEntry`, not `IssueBaseline`. The per-issue row is
        # the old single-snapshot model; versioned baselines (`ProjectBaseline`
        # + `BaselineEntry`, models.py) replaced it and nothing writes it any
        # more, so this aggregate read a table that stopped moving the day they
        # shipped, and the portfolio showed no drift for anything frozen since.
        # The newest baseline per project, because that is the one the timeline
        # draws by default — and one query for the page, not one per project:
        # the correlated subquery picks each entry's own project's newest.
        from django.db.models import Subquery

        newest = (
            ProjectBaseline.objects.filter(project_id=OuterRef("baseline__project_id"))
            .order_by("-captured_at", "-id")
            .values("id")[:1]
        )
        baselines = {
            b["baseline__project_id"]: b["bmax"]
            for b in BaselineEntry.objects.filter(
                baseline__project_id__in=project_ids, baseline_id=Subquery(newest)
            )
            .order_by()
            .values("baseline__project_id")
            .annotate(bmax=Max("target_date"))
        }

        dated = Q(start_date__isnull=False) | Q(target_date__isnull=False)
        rollup = {
            r["project_id"]: r
            for r in Issue.issue_objects.filter(
                project_id__in=project_ids, workspace__slug=slug
            )
            .values("project_id")
            .annotate(
                derived_start_date=Min("start_date"),
                derived_target_date=Max("target_date"),
                item_count=Count("id"),
                dated_count=Count("id", filter=dated),
                completed_count=Count("id", filter=Q(state__group="completed")),
            )
        }

        # Whether THIS CALLER may change each plan, and whether each project
        # lets people move bars that are not theirs: the same two answers the
        # schedule GET gives as `can_edit_plan` and `allow_edit_others`, so the
        # board can draw a control the server will serve and hide one it would
        # refuse. The predicate is `_may_edit_plan`'s, by name —
        # `not lead_only_edits or lead or workspace admin` — and it is batched:
        # the three facts it needs are one query each across every project on
        # the page, not three per row. `_is_project_lead`'s admin-of-a-
        # leaderless-project branch is inside `is_admin` here.
        user_id = request.user.id
        is_admin = _is_workspace_admin(request.user, slug)
        roster_lead_of = set(
            ProjectTeamMember.objects.filter(
                project_id__in=project_ids, member_id=user_id, is_lead=True
            ).values_list("project_id", flat=True)
        )

        payload = []
        for p in projects:
            s = schedules.get(p["id"])
            r = rollup.get(p["id"], {})
            total = r.get("item_count", 0)
            with_dates = r.get("dated_count", 0)
            is_lead = p["project_lead_id"] == user_id or p["id"] in roster_lead_of
            payload.append(
                {
                    "id": str(p["id"]),
                    "name": p["name"],
                    "identifier": p["identifier"],
                    "logo_props": p["logo_props"],
                    "archived": bool(p["archived_at"]),
                    # planned: entered by a human, draggable in the UI
                    "start_date": s.start_date if s else None,
                    "target_date": s.target_date if s else None,
                    # Whether that drag is allowed. The portfolio spans many
                    # projects, each with its own lock, so the board cannot ask
                    # per project without N requests — and until it could ask at
                    # all, every bar here was draggable including the frozen ones.
                    # The schedule row is already loaded above; this costs nothing.
                    "timeline_locked": bool(s.timeline_locked) if s else False,
                    # About the caller, not the row: see the note above the loop.
                    "can_edit_plan": (not (s and s.lead_only_edits)) or is_lead or is_admin,
                    # About the row. True when no schedule row exists: that is the
                    # column's default, and a project nobody has configured has
                    # not asked for the restriction.
                    "allow_edit_others": bool(s.allow_edit_others) if s else True,
                    # derived: computed from the work items, read-only
                    "derived_start_date": r.get("derived_start_date"),
                    "derived_target_date": r.get("derived_target_date"),
                    "item_count": total,
                    "scheduled_item_count": with_dates,
                    "undated_item_count": total - with_dates,
                    "completed_item_count": r.get("completed_count", 0),
                    "baseline_target_date": baselines.get(p["id"]),
                }
            )
        return Response(payload, status=status.HTTP_200_OK)


class PortfolioItemsEndpoint(BaseAPIView):
    """Work items of one project, for expanding a portfolio row.

    Loaded per project on demand: expanding every project at once is what makes
    these views collapse, so the client never has to fetch what it does not show.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response(
                {"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND
            )

        only_undated = request.GET.get("undated", "false") == "true"
        items = Issue.issue_objects.filter(
            project_id=project_id, workspace__slug=slug
        )
        if only_undated:
            items = items.filter(start_date__isnull=True, target_date__isnull=True)

        item_list = list(
            items.order_by("start_date", "sequence_id").values(
                "id",
                "name",
                "sequence_id",
                "start_date",
                "target_date",
                "state_id",
                "parent_id",
                "priority",
            )[:500]
        )

        # Attach assignees (id + name + avatar) so the timeline can show who owns each bar.
        # select_related the avatar_asset too: avatar_url reads it, else it's an N+1 per assignee.
        assignees = defaultdict(list)
        for a in IssueAssignee.objects.filter(
            issue_id__in=[i["id"] for i in item_list]
        ).select_related("assignee", "assignee__avatar_asset"):
            u = a.assignee
            assignees[a.issue_id].append(
                {
                    "id": str(u.id),
                    "name": u.display_name or u.first_name or u.email,
                    "avatar": getattr(u, "avatar_url", None) or None,
                }
            )
        # The fields the portfolio's subgrouping bands by. Three bulk queries, not
        # one per row: the timeline offers Sprint / Module / Discipline as axes and
        # a portfolio item that does not carry them can only ever land in the
        # "unset" band, which looks exactly like a project nobody has organised.
        #
        # `cycle` is Plane's field name and stays; only the label is vocabulary,
        # and in this fork it is always a sprint.
        item_ids = [i["id"] for i in item_list]
        cycles = {
            row["issue_id"]: {"id": str(row["cycle_id"]), "name": row["cycle__name"]}
            for row in CycleIssue.objects.filter(issue_id__in=item_ids)
            .values("issue_id", "cycle_id", "cycle__name")
        }
        # An item can sit in several modules. The lowest-named one is the band it
        # is filed under — the same tie-break the work-item timeline uses, so the
        # two views agree about where a multi-module item lives.
        modules = defaultdict(list)
        for row in ModuleIssue.objects.filter(issue_id__in=item_ids).values(
            "issue_id", "module_id", "module__name"
        ):
            modules[row["issue_id"]].append(
                {"id": str(row["module_id"]), "name": row["module__name"] or ""}
            )
        roles = defaultdict(list)
        for row in IssueRole.objects.filter(issue_id__in=item_ids).values("issue_id", "role"):
            roles[row["issue_id"]].append(row["role"])

        for i in item_list:
            i["assignees"] = assignees.get(i["id"], [])
            i["cycle"] = cycles.get(i["id"])
            picked = sorted(modules.get(i["id"], []), key=lambda m: m["name"])
            i["module"] = picked[0] if picked else None
            i["disciplines"] = sorted(roles.get(i["id"], []))

        return Response(item_list, status=status.HTTP_200_OK)


class ProjectRelationsEndpoint(BaseAPIView):
    """Every sequencing dependency between a project's issues, in one call.

    Plane's per-issue relation endpoint would be one request per bar; the gantt
    needs them all at once to draw arrows, so this returns the whole project set.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        edges = IssueRelation.objects.filter(
            project_id=project_id,
            workspace__slug=slug,
            relation_type__in=GANTT_RELATION_TYPES,
            deleted_at__isnull=True,
        ).values("issue_id", "related_issue_id", "relation_type")
        return Response(list(edges), status=status.HTTP_200_OK)


class IssueArtifactsEndpoint(BaseAPIView):
    """Where the evidence for one work item lives.

    Pointers, never copies. The wiki stays the system of record for the durable
    material — hardware catalogue, unit serials, orders — and these rows say which
    page, file or repository proves THIS task. Two systems of record for the same
    devices is exactly the drift a review catches.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id, issue_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        # The join below already refuses a mismatched pair, by returning nothing.
        # Said explicitly anyway, so that every issue-scoped endpoint in this app
        # answers a mismatch the SAME way — "an empty list" and "a 404" are both
        # safe here, and a rule with two acceptable answers is a rule the test in
        # `test_project_issue_binding.py` cannot enforce for the next one written.
        if not Issue.issue_objects.filter(id=issue_id, project_id=project_id).exists():
            return Response({"error": "Work item not found in this project"}, status=status.HTTP_404_NOT_FOUND)
        rows = IssueArtifact.objects.filter(issue_id=issue_id, issue__project_id=project_id).select_related(
            "created_by"
        )
        return Response(
            {
                "artifacts": [
                    {
                        "id": str(r.id),
                        "kind": r.kind,
                        "url": r.url,
                        "label": r.label,
                        "created_by_name": (
                            r.created_by.display_name or r.created_by.email if r.created_by else None
                        ),
                        "created_at": r.created_at.isoformat(),
                    }
                    for r in rows
                ]
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id, issue_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        if not Issue.issue_objects.filter(id=issue_id, project_id=project_id).exists():
            return Response({"error": "Work item not found in this project"}, status=status.HTTP_404_NOT_FOUND)

        url = str(request.data.get("url") or "").strip()
        # Rejected rather than stored and rendered as a dead link: a link nobody can
        # follow is worse than no link, because it looks like the evidence exists.
        if not url.startswith(("http://", "https://")):
            return Response({"error": "That needs to be a http(s) link"}, status=status.HTTP_400_BAD_REQUEST)

        kind = str(request.data.get("kind") or "").strip().lower()
        valid = {choice for choice, _ in IssueArtifact.KIND_CHOICES}
        if kind not in valid:
            # Guessed from the host rather than refused: the person pasting a Drive
            # URL knows what it is, and making them say so twice is friction for
            # nothing.
            lowered = url.lower()
            if "github.com" in lowered:
                kind = IssueArtifact.GITHUB
            elif "drive.google" in lowered or "docs.google" in lowered:
                kind = IssueArtifact.DRIVE
            elif "docs.arribada.org" in lowered:
                kind = IssueArtifact.WIKI
            else:
                kind = IssueArtifact.OTHER

        row = IssueArtifact.objects.create(
            issue_id=issue_id,
            kind=kind,
            url=url[:2000],
            label=str(request.data.get("label") or "")[:255],
            created_by=request.user,
        )
        return Response(
            {
                "id": str(row.id),
                "kind": row.kind,
                "url": row.url,
                "label": row.label,
                "created_by_name": request.user.display_name or request.user.email,
                "created_at": row.created_at.isoformat(),
            },
            status=status.HTTP_201_CREATED,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def delete(self, request, slug, project_id, issue_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        # See the GET above: the join is already safe, the check is what makes the
        # rule uniform and therefore testable.
        if not Issue.issue_objects.filter(id=issue_id, project_id=project_id).exists():
            return Response({"error": "Work item not found in this project"}, status=status.HTTP_404_NOT_FOUND)
        deleted, _ = IssueArtifact.objects.filter(
            id=request.data.get("id"), issue_id=issue_id, issue__project_id=project_id
        ).delete()
        if not deleted:
            return Response({"error": "Link not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response({"deleted": True}, status=status.HTTP_200_OK)


class WorkspaceDeliverablesEndpoint(BaseAPIView):
    """Every marked deliverable across the workspace, soonest first.

    The Home widget's source. Per-project would be twenty-four requests to answer
    "what is due next", which is the one question the widget exists for.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        visible = _visible_projects(request, slug)
        rows = (
            # `issue` is a plain FK join and applies no manager, so a deleted
            # work item's deliverable kept being "due next" on the Home widget
            # for as long as the row existed — which is forever, since a soft
            # delete deletes nothing. Archived projects are left out the way the
            # portfolio leaves them out: nothing is due on a shelved project.
            IssueMilestone.objects.filter(
                issue__project__in=visible,
                issue__deleted_at__isnull=True,
                issue__project__archived_at__isnull=True,
            )
            .values(
                "issue_id",
                "kind",
                "label",
                "issue__name",
                "issue__target_date",
                "issue__state__group",
                "issue__project_id",
                "issue__project__name",
                "issue__project__identifier",
            )
            # Undated deliverables sort last rather than being dropped: an undated
            # deliverable is a real thing to chase, and hiding it is how it stays
            # undated.
            .order_by(F("issue__target_date").asc(nulls_last=True))[:40]
        )
        return Response(
            {
                "deliverables": [
                    {
                        "issue_id": str(r["issue_id"]),
                        "kind": r["kind"],
                        "label": r["label"] or r["issue__name"],
                        "target_date": r["issue__target_date"].isoformat() if r["issue__target_date"] else None,
                        "done": r["issue__state__group"] == "completed",
                        "project_id": str(r["issue__project_id"]),
                        "project_name": r["issue__project__name"],
                        "project_identifier": r["issue__project__identifier"],
                    }
                    for r in rows
                ]
            },
            status=status.HTTP_200_OK,
        )


class WorkspaceMyApprovalsEndpoint(BaseAPIView):
    """Purchase requests waiting on THIS user's decision, across every project.

    Today somebody has to open each project in turn to discover they are blocking
    a colleague. The lead test is the same one the project endpoint uses, asked
    once per project rather than reimplemented.

    MONEY_ROLES, at level="WORKSPACE" because it spans every project and so has no
    single one to scope to. It emits totals, suppliers and who asked, which is the
    procurement queue's payload by another route; the fact that it is empty for
    almost everyone is the lead test doing that, not a permission, and a guest set
    as a project lead would have read the lot.
    """

    @allow_permission(allowed_roles=MONEY_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        visible = _visible_projects(request, slug)
        pending = (
            ProcurementRequest.objects.filter(project__in=visible, status=ProcurementRequest.PENDING)
            .select_related("requested_by", "project")
            .order_by("created_at")
        )
        mine = []
        # Cached per project: a lead of one project usually has several requests on
        # it, and the roster lookup is the expensive half.
        lead_of = {}
        for row in pending:
            key = str(row.project_id)
            if key not in lead_of:
                lead_of[key] = _is_project_lead(request.user, row.project_id)
            if not lead_of[key]:
                continue
            mine.append(
                {
                    "id": str(row.id),
                    "label": row.label,
                    "total": float(row.total),
                    "currency": row.currency,
                    "supplier": row.supplier,
                    "requested_by_name": (
                        row.requested_by.display_name or row.requested_by.email if row.requested_by else None
                    ),
                    "needed_by": row.needed_by.isoformat() if row.needed_by else None,
                    "created_at": row.created_at.isoformat(),
                    "project_id": key,
                    "project_name": row.project.name,
                }
            )
        return Response({"requests": mine}, status=status.HTTP_200_OK)


class ProjectMilestonesEndpoint(BaseAPIView):
    """Which of a project's work items are deliverables, and what kind.

    A milestone used to be inferred from a zero-day duration. That is wrong both
    ways round: a one-day bench test drew as a gate, and a two-day review that IS
    a funder deliverable drew as an ordinary bar. For an organisation whose
    reporting unit is the deliverable — PDR, tag delivery, deployment window —
    that is the most important distinction on the chart, and it cannot be a side
    effect of how long something takes.

    Whole project in one call, same reasoning as ProjectRelationsEndpoint: the
    chart needs every bar's answer before it can draw any of them.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        # The item's own name and dates travel with the mark. A caller that only got
        # ids would have to fetch every item to render a list of deliverables, and
        # a funder report is exactly that list — with the dates, since a deliverable
        # with no date is not something anybody can be held to.
        # `issue__deleted_at`: the join applies no manager, and a deleted work
        # item's milestone otherwise stays on the chart and in the funder list.
        rows = IssueMilestone.objects.filter(
            issue__project_id=project_id, issue__deleted_at__isnull=True
        ).values(
            "issue_id",
            "kind",
            "label",
            "issue__name",
            "issue__start_date",
            "issue__target_date",
            "issue__state__group",
        )
        return Response(
            {
                "milestones": [
                    {
                        "issue_id": str(r["issue_id"]),
                        "kind": r["kind"],
                        # `label` is what a funder should read; the item's own name is
                        # written for the team and is the fallback.
                        "label": r["label"] or r["issue__name"],
                        # The same field UNcoalesced, because a form that edits it
                        # needs to know the difference between "nobody has written
                        # one" and "somebody wrote one that happens to match the
                        # item's name". Prefilling the box from `label` above would
                        # turn every mark into a custom label the first time
                        # anybody opened the field and pressed Enter.
                        "custom_label": r["label"],
                        "start_date": r["issue__start_date"].isoformat() if r["issue__start_date"] else None,
                        "target_date": r["issue__target_date"].isoformat() if r["issue__target_date"] else None,
                        "done": r["issue__state__group"] == "completed",
                    }
                    for r in rows
                ]
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        """Mark or unmark one item, or rename what a funder reads.

        `kind: null` removes the mark. `kind` ABSENT changes only the label —
        which is a different request and used to be the same one, because
        `request.data.get("kind")` answers None to both. A caller sending
        `{issue_id, label}` therefore deleted the milestone and never reached the
        line that writes a label, so the field existed, was read by the public
        funder timeline and by the PDF, and could not be set from anywhere.
        """
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        # A milestone is what a funder is shown as a deliverable. Marking one is a
        # statement about the plan, not a note on a task.
        denied = _plan_guard(request, project_id)
        if denied:
            return denied

        issue_id = request.data.get("issue_id")
        if not Issue.issue_objects.filter(id=issue_id, project_id=project_id).exists():
            return Response({"error": "Work item not found in this project"}, status=status.HTTP_404_NOT_FOUND)

        kind = request.data.get("kind")
        # Presence, not truthiness. "Take the mark off" and "leave the mark alone"
        # are opposite instructions and used to arrive identically.
        if "kind" in request.data:
            if kind is None:
                IssueMilestone.objects.filter(issue_id=issue_id).delete()
                return Response({"issue_id": str(issue_id), "kind": None}, status=status.HTTP_200_OK)
            valid = {choice for choice, _ in IssueMilestone.KIND_CHOICES}
            if kind not in valid:
                return Response(
                    {"error": f"kind must be one of {', '.join(sorted(valid))}"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            # Label-only. There is nothing to name unless the item is already a
            # milestone, and creating one here would let a stray label turn an
            # ordinary work item into a funder deliverable.
            row = IssueMilestone.objects.filter(issue_id=issue_id).first()
            if not row:
                return Response(
                    {"error": "That work item is not a milestone yet"}, status=status.HTTP_400_BAD_REQUEST
                )
            if "label" in request.data:
                row.label = str(request.data.get("label") or "")[:255]
                row.save(update_fields=["label", "updated_at"])
            return Response(
                {"issue_id": str(row.issue_id), "kind": row.kind, "label": row.label},
                status=status.HTTP_200_OK,
            )

        # The label is written ONLY when the caller sent the key. It always was,
        # coerced through `or ""` — so any surface that changed a kind without
        # re-sending the label silently erased it, and the label is the sentence
        # a funder reads. Now three surfaces can change a kind, so the odds of
        # that happening went from occasional to routine.
        defaults = {"kind": kind}
        if "label" in request.data:
            defaults["label"] = str(request.data.get("label") or "")[:255]
        row, _ = IssueMilestone.objects.update_or_create(issue_id=issue_id, defaults=defaults)
        return Response(
            {"issue_id": str(row.issue_id), "kind": row.kind, "label": row.label}, status=status.HTTP_200_OK
        )


class ProjectProgressEndpoint(BaseAPIView):
    """Per-issue completion % for a project, for filling gantt bars.

    A parent's % is the share of its sub-issues in a completed state; a leaf's %
    is 100 if its own state is completed, else 0. Computed in two grouped queries,
    not per issue.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        base = Issue.issue_objects.filter(project_id=project_id, workspace__slug=slug)
        # child rollup: completed children / total children, per parent
        child_stats = {
            row["parent_id"]: row
            for row in base.filter(parent__isnull=False)
            .values("parent_id")
            .annotate(
                total=Count("id"),
                done=Count("id", filter=Q(state__group="completed")),
            )
        }
        payload = []
        for issue in base.values("id", "state__group"):
            iid = issue["id"]
            stats = child_stats.get(iid)
            if stats and stats["total"]:
                percent = round(100 * stats["done"] / stats["total"])
            else:
                percent = 100 if issue["state__group"] == "completed" else 0
            payload.append({"issue_id": str(iid), "percent": percent})
        return Response(payload, status=status.HTTP_200_OK)


class ProjectBaselineEndpoint(BaseAPIView):
    """A project's named plan snapshots, and the ghosts of whichever one is asked for.

    A baseline is the plan as it was when it was PROMISED. Several can coexist —
    "PDR January 2026", "After amendment 2" — because a funder asking "what did
    you commit to" needs to be shown WHICH plan. The old model kept one row per
    work item and overwrote it, so that question had no answer.

    GET returns the list of snapshots plus the entries of one of them: the
    `baseline` query parameter, or the most recent. The entry shape is unchanged
    from before so the chart's ghost bars keep drawing without a client change.

    POST freezes the current dates as a NEW snapshot. It never overwrites: a plan
    that changed after it was agreed is a new baseline, and seeing both is the
    entire point.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        snapshots = list(
            ProjectBaseline.objects.filter(project_id=project_id)
            .select_related("captured_by")
            # Counted in the same query rather than one COUNT per snapshot below.
            # A project that baselines at every review holds dozens, and this
            # endpoint is called twice on every gantt mount.
            .annotate(entries_total=Count("entries"))
            # ORDERED EXPLICITLY, and not left to `Meta.ordering`.
            #
            # `Meta.ordering` is `("-captured_at",)`, and reading it off the model
            # is what the line below used to rely on. Django does not promise that
            # through an aggregate: `annotate()` builds a GROUP BY, the interaction
            # between default ordering and grouping has changed across Django
            # versions (it was deprecated in 3.1 and removed from GROUP BY in 4.0),
            # and the result here was a query whose row order was not guaranteed at
            # all. It held most of the time and did not hold in a full test run,
            # where this endpoint handed back the OLDER snapshot as the current one
            # — so the gantt drew January's ghost bars over a plan that had been
            # re-baselined in March, and the picker agreed with it.
            #
            # The id is a tie-break, not decoration: `captured_at` is `auto_now_add`
            # and two snapshots taken in the same request cycle can share it.
            .order_by("-captured_at", "-id")
        )
        wanted = request.query_params.get("baseline")
        chosen = None
        if wanted:
            chosen = next((b for b in snapshots if str(b.id) == wanted), None)
        # Newest by default: `ordering` on the model is -captured_at, so the first
        # is the most recent.
        if not chosen and snapshots:
            chosen = snapshots[0]

        entries = []
        if chosen:
            entries = [
                {
                    "issue_id": str(e.issue_id) if e.issue_id else None,
                    "name": e.issue_name,
                    "start_date": e.start_date.isoformat() if e.start_date else None,
                    "target_date": e.target_date.isoformat() if e.target_date else None,
                }
                for e in chosen.entries.all()
            ]

        return Response(
            {
                "baselines": [
                    {
                        "id": str(b.id),
                        "name": b.name,
                        "captured_at": b.captured_at.isoformat(),
                        "captured_by_name": (
                            b.captured_by.display_name or b.captured_by.email if b.captured_by else None
                        ),
                        "note": b.note,
                        "entry_count": b.entries_total,
                    }
                    for b in snapshots
                ],
                "selected": str(chosen.id) if chosen else None,
                "entries": entries,
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        # A baseline is the claim "this is what we promised". Capturing one on a
        # project whose plan is the lead's is making that claim on their behalf.
        denied = _plan_guard(request, project_id)
        if denied:
            return denied

        name = str(request.data.get("name") or "").strip()[:255]
        if not name:
            # Dated rather than refused: somebody capturing in a hurry should not be
            # stopped, and "Baseline 14 Mar 2026" is a usable name.
            name = f"Baseline {timezone.localdate().isoformat()}"

        issues = list(
            Issue.issue_objects.filter(project_id=project_id, workspace__slug=slug).values(
                "id", "name", "start_date", "target_date"
            )
        )

        with transaction.atomic():
            snapshot = ProjectBaseline.objects.create(
                project_id=project_id,
                name=name,
                captured_by=request.user,
                note=str(request.data.get("note") or "")[:2000],
            )
            BaselineEntry.objects.bulk_create(
                [
                    BaselineEntry(
                        baseline=snapshot,
                        issue_id=issue["id"],
                        # Copied in: a frozen plan has to stay readable after
                        # somebody renames or deletes the work item.
                        issue_name=(issue["name"] or "")[:255],
                        start_date=issue["start_date"],
                        target_date=issue["target_date"],
                    )
                    for issue in issues
                ],
                batch_size=500,
            )

        return Response(
            {
                "id": str(snapshot.id),
                "name": snapshot.name,
                "captured_at": snapshot.captured_at.isoformat(),
                "captured": len(issues),
            },
            status=status.HTTP_201_CREATED,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def delete(self, request, slug, project_id):
        """Remove one snapshot. Named in the body so a mis-click cannot wipe a plan."""
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        denied = _plan_guard(request, project_id)
        if denied:
            return denied
        deleted, _ = ProjectBaseline.objects.filter(
            id=request.data.get("id"), project_id=project_id
        ).delete()
        if not deleted:
            return Response({"error": "Baseline not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response({"deleted": True}, status=status.HTTP_200_OK)


class ProjectAutoScheduleEndpoint(BaseAPIView):
    """Forward-cascade a project's dates along its dependencies (respect links).

    User-triggered, not automatic: pushes any successor that would start before
    its predecessor allows, preserving durations, and writes the moved dates back.
    Returns the list of rescheduled issues so the UI can report the count.
    """

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        # The bluntest instrument in the app: one POST rewrites every date in the
        # project. If anything is the lead's on a project that has asked for it,
        # this is.
        denied = _plan_guard(request, project_id)
        if denied:
            return denied
        issues, relations = _project_graph(project_id, slug)

        # Delivery floors, and ONLY when this project asked for them. Lifted into
        # `_delivery_floors` so the drag-time push reads the same answer — see the
        # docstring there for why a delivery is not simply a predecessor.
        floors = _delivery_floors(project_id)

        # Completed and cancelled items are FIXED: never re-dated, still
        # predecessors with the dates they really ran on. The reflow used to move
        # them like any other row, so a test finished in March behind a
        # predecessor that slipped to May was re-dated to June, and the funder
        # report then said work that had happened had not.
        fixed = {issue_id for issue_id, v in issues.items() if v.get("finished")}
        changed = cascade(issues, relations, earliest_starts=floors, fixed=fixed)
        moved = []
        for iid, dates in changed.items():
            # `cascade` does not return a fixed node; this is the second lock on
            # the same door, so a change to the engine cannot reopen it here.
            if iid in fixed:
                continue
            # .update() bypasses per-issue activity/webhooks — intentional for a bulk reflow
            Issue.objects.filter(id=iid).update(start_date=dates["start"], target_date=dates["target"])
            moved.append(
                {"issue_id": iid, "start_date": dates["start"], "target_date": dates["target"]}
            )
        return Response(
            {"rescheduled": len(moved), "issues": moved, "delivery_constrained": len(floors)},
            status=status.HTTP_200_OK,
        )


class ProjectCriticalPathEndpoint(BaseAPIView):
    """The critical chain, and how much slack every other task has.

    `issue_ids` is kept for callers that only want the chain. `slack` is the more
    useful answer: "this can slip four days" is a decision, "this is not on the
    critical path" is trivia. Both come out of the same dates, so they cannot
    contradict each other.

    `diagnostics` is why the answer is what it is. An empty chain has four
    different causes and a chart that draws nothing looks the same for all of
    them — which is exactly how "I can't see what the critical path does" gets
    reported against a computation that ran correctly in 46 ms.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        issues, relations = _project_graph(project_id, slug)
        slack = slack_for_issues(issues, relations)
        return Response(
            {
                "issue_ids": sorted(critical_path(issues, relations)),
                "slack": {
                    issue_id: {"free": v["free"], "total": v["total"], "critical": v["critical"]}
                    for issue_id, v in slack.items()
                },
                "diagnostics": critical_path_report(issues, relations),
                # The dates an item cannot be planned before because a part is not
                # there yet. Sent with the graph rather than on its own endpoint
                # because the client that needs them is the one drawing the graph:
                # a drag that pushes a chain has to stop at the same floor the
                # auto-schedule button stops at, or the two features would disagree
                # about whether a delivery is a constraint. `{}` on a project that
                # has not asked for delivery scheduling, which is most of them.
                "delivery_floors": {
                    issue_id: landing.isoformat()
                    for issue_id, landing in _delivery_floors(project_id).items()
                },
            },
            status=status.HTTP_200_OK,
        )


class WorkspaceCriticalPathEndpoint(BaseAPIView):
    """Program-level critical path + all sequencing edges across the caller's visible
    projects, INCLUDING cross-project dependencies (edges are found by issue
    membership, not project, so an A->B link across two projects is captured)."""

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        visible = _visible_projects(request, slug)
        # Only dated issues can be edges or on the critical path, so load just those —
        # keeps the relation IN() set small instead of every issue in every project.
        rows = list(
            Issue.issue_objects.filter(
                project__in=visible, start_date__isnull=False, target_date__isnull=False
            ).values("id", "start_date", "target_date", "project_id")
        )
        issues = {str(r["id"]): {"start": r["start_date"], "target": r["target_date"]} for r in rows}
        proj_of = {str(r["id"]): str(r["project_id"]) for r in rows}
        dated = {i for i, v in issues.items() if v["start"] and v["target"]}
        issue_ids = set(issues.keys())

        rels = (
            IssueRelation.objects.filter(relation_type__in=GANTT_RELATION_TYPES, deleted_at__isnull=True)
            .filter(Q(issue_id__in=issue_ids) | Q(related_issue_id__in=issue_ids))
            .values("issue_id", "related_issue_id", "relation_type")
        )
        relations = [
            {"issue_id": str(r["issue_id"]), "related_issue_id": str(r["related_issue_id"]), "relation_type": r["relation_type"]}
            for r in rels
        ]
        critical = critical_path(issues, relations)

        # Normalize to predecessor -> successor edges (build_edges applies the relation
        # direction), keep only edges between two dated (bar-drawable) issues, and flag
        # cross-project + critical (both endpoints on the critical path).
        edges = []
        for pred, succ, kind in build_edges(relations):
            if pred in dated and succ in dated:
                edges.append(
                    {
                        "from": pred,
                        "to": succ,
                        "kind": kind,
                        "cross_project": proj_of.get(pred) != proj_of.get(succ),
                        "critical": pred in critical and succ in critical,
                    }
                )

        # Same counts as the per-project endpoint, over every project the caller
        # can see — so the portfolio's own toggle can say "no dependencies
        # recorded across these 9 projects" rather than highlight nothing and
        # leave the button looking dead.
        return Response(
            {
                "issue_ids": sorted(critical),
                "edges": edges,
                "diagnostics": critical_path_report(issues, relations),
            },
            status=status.HTTP_200_OK,
        )


# --- links on a project's documentation panel ---------------------------------
#
# Three of these columns are `CharField`, not `URLField`, and until this pass the
# endpoint below only `.strip()`ed them. A `javascript:` URL therefore stored
# cleanly and was rendered straight into an `href` on the Pages panel — a proven
# stored-XSS route, one click, any project member as the author.
#
# The scheme decision is `_expense_link`'s, reused rather than restated: it is
# the same question ("can a browser follow this without running it") and one
# implementation is the only way both answers stay the same. It lives beside the
# expense sheet because that is where it was first needed; being further down
# this file is not a reason to write a second one.

# What a documentation link may be, in characters. `chat_url` and the
# `google_drive_url` mirror are `CharField(max_length=1024)`, so anything longer
# does not fail validation — it raises `DataError` at the database, after the
# other fields in the same PUT have already been assigned.
DOC_LINK_MAX = 1024
# A project's files live in a handful of places, not a hundred. The cap is here
# so a client loop cannot grow a JSON column without bound.
DRIVE_LINKS_MAX = 20
DRIVE_LABEL_MAX = 120


def _doc_link(value):
    """A stored documentation link, or an error to return. `("", None)` clears it."""
    url, denied = _expense_link(value)
    if denied:
        return None, denied
    if len(url) > DOC_LINK_MAX:
        return None, Response(
            {"error": f"That link is too long to store (limit {DOC_LINK_MAX} characters)."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return url, None


def _drive_links(raw):
    """Normalised `[{"url", "label"}]`, or an error to return.

    Objects rather than the bare strings `github_repo_urls` holds. A repo URL
    labels itself — `arribada/linkit-v4-core` is right there in the path — and a
    Drive URL is an opaque folder id, so three of them stacked in a panel are
    three identical rows. "Field data", "CAD", "Reports" is the difference
    between a list and a list somebody can use.

    A bare string is accepted as `{"url": s, "label": ""}`, so a client written
    against the old single field, or a paste of the old value, is not a 400. An
    entry with an empty url is a removal rather than an error — the same rule
    `_expense_link` states for the single case.
    """
    if not isinstance(raw, list):
        return None, Response(
            {"error": "google_drive_links must be a list"}, status=status.HTTP_400_BAD_REQUEST
        )
    seen, out = set(), []
    for entry in raw:
        if isinstance(entry, str):
            raw_url, raw_label = entry, ""
        elif isinstance(entry, dict):
            raw_url, raw_label = entry.get("url"), entry.get("label")
        else:
            return None, Response(
                {"error": "Each Drive link must be a url, or an object with url and label."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        url, denied = _doc_link(raw_url)
        if denied:
            return None, denied
        if not url or url in seen:
            continue
        seen.add(url)
        out.append({"url": url, "label": str(raw_label or "").strip()[:DRIVE_LABEL_MAX]})
        if len(out) >= DRIVE_LINKS_MAX:
            break
    return out, None


def _drive_mirror(links):
    """The value of the deprecated `google_drive_url` column: the first link, or None.

    Derived in exactly one place. See the model: the column survives so a
    frontend built before this change — and this fork ships its two images on two
    schedules — keeps showing a Drive link instead of none, and so migration 0041
    has something real to reverse into.
    """
    for entry in links or []:
        url = entry.get("url") if isinstance(entry, dict) else entry
        if url:
            return str(url)[:DOC_LINK_MAX]
    return None


class ProjectWikiDocEndpoint(BaseAPIView):
    """Read or set where a project's documentation lives.

    The wiki doc (a private deep link), the Drive folders, the chat channel and
    the GitHub repos. Two of the four are lists, because one project's files and
    one project's code are both routinely in several places.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        mapping = ProjectWikiDoc.objects.filter(project_id=project_id).first()
        if not mapping:
            return Response(
                {
                    "doc_id": None,
                    "workspace_id": None,
                    "title": None,
                    "google_drive_url": None,
                    "google_drive_links": [],
                    "chat_url": None,
                    "github_repo_urls": [],
                },
                status=status.HTTP_200_OK,
            )
        return Response(self._serialize(mapping), status=status.HTTP_200_OK)

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def put(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        mapping, _ = ProjectWikiDoc.objects.get_or_create(project_id=project_id)
        # Partial update: only touch a field when its key is present, so editing the
        # wiki link never wipes the Drive link (and vice-versa).
        if "doc_id" in request.data:
            doc_id = (request.data.get("doc_id") or "").strip() or None
            if doc_id and "/" in doc_id:  # accept a full wiki url or a bare doc id
                doc_id = doc_id.rstrip("/").split("/")[-1]
            mapping.doc_id = doc_id
        if "title" in request.data:
            mapping.title = (request.data.get("title") or "").strip() or None
        if "google_drive_links" in request.data:
            links, denied = _drive_links(request.data.get("google_drive_links") or [])
            if denied:
                return denied
            mapping.google_drive_links = links
        elif "google_drive_url" in request.data:
            # An older client, which knows about one Drive link and is editing it.
            #
            # It replaces the FIRST entry and leaves the rest alone. Rewriting the
            # whole list to a single entry would be the obvious reading, and it
            # silently deletes links that client has never been able to see — the
            # exact shape of the roster bug this fork already fixed once, where a
            # stale tab removed people by omission.
            url, denied = _doc_link(request.data.get("google_drive_url"))
            if denied:
                return denied
            existing = list(mapping.google_drive_links or [])
            head = existing[0] if existing and isinstance(existing[0], dict) else {}
            rest = existing[1:]
            if url:
                mapping.google_drive_links = [{"url": url, "label": head.get("label", "")}, *rest]
            else:
                mapping.google_drive_links = rest
        if "chat_url" in request.data:
            chat_url, denied = _doc_link(request.data.get("chat_url"))
            if denied:
                return denied
            mapping.chat_url = chat_url or None
        if "github_repo_urls" in request.data:
            raw = request.data.get("github_repo_urls") or []
            if not isinstance(raw, list):
                return Response({"error": "github_repo_urls must be a list"}, status=status.HTTP_400_BAD_REQUEST)
            # normalize: trimmed non-empty strings, de-duplicated, order preserved
            seen, urls = set(), []
            for u in raw:
                # Same scheme rule as the other three. These are rendered into an
                # `href` on the same panel by the same component, so a
                # `javascript:` repo was the identical hole under a different name.
                s, denied = _doc_link(u)
                if denied:
                    return denied
                if s and s not in seen:
                    seen.add(s)
                    urls.append(s)
            mapping.github_repo_urls = urls
        # Derived, never typed. Kept in step here rather than at each of the two
        # write paths above, so it cannot drift out of step at one of them.
        #
        # The condition is not tidiness. A row whose links are still empty
        # because 0041 has not run yet — a container started against a database
        # mid-deploy — would otherwise have its legacy Drive link NULLED by
        # somebody saving a wiki doc id, which is silent data loss caused by a
        # field the request never mentioned. Touched only when there is something
        # to mirror, or when this request was about the Drive links at all.
        mirror = _drive_mirror(mapping.google_drive_links)
        if mirror or "google_drive_links" in request.data or "google_drive_url" in request.data:
            mapping.google_drive_url = mirror
        mapping.save()
        return Response(self._serialize(mapping), status=status.HTTP_200_OK)

    @staticmethod
    def _serialize(mapping):
        return {
            "doc_id": mapping.doc_id,
            "workspace_id": mapping.workspace_id,
            "title": mapping.title,
            # Deprecated, and answered from the list rather than from the column,
            # so a row written before 0041 ran still reads correctly.
            "google_drive_url": _drive_mirror(mapping.google_drive_links) or mapping.google_drive_url,
            "google_drive_links": mapping.google_drive_links or [],
            "chat_url": mapping.chat_url,
            "github_repo_urls": mapping.github_repo_urls or [],
        }


def _serialize_status(u):
    return {
        "id": str(u.id),
        "status": u.status,
        "message": u.message,
        "created_at": u.created_at,
        "author": getattr(u.created_by, "display_name", None) or getattr(u.created_by, "email", None),
    }


class ProjectStatusEndpoint(BaseAPIView):
    """Asana-style project status log: GET the recent updates, POST a new one."""

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        updates = ProjectStatusUpdate.objects.filter(
            project_id=project_id, project__workspace__slug=slug
        ).select_related("created_by")[:30]
        return Response([_serialize_status(u) for u in updates], status=status.HTTP_200_OK)

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        st = (request.data.get("status") or ProjectStatusUpdate.ON_TRACK).strip()
        if st not in {c[0] for c in ProjectStatusUpdate.STATUS_CHOICES}:
            return Response({"error": "invalid status"}, status=status.HTTP_400_BAD_REQUEST)
        project = _visible_projects(request, slug).filter(pk=project_id).first()
        if not project:
            return Response({"error": "project not found"}, status=status.HTTP_404_NOT_FOUND)
        update = ProjectStatusUpdate.objects.create(
            project=project,
            status=st,
            message=(request.data.get("message") or "").strip(),
            created_by=request.user,
        )
        return Response(_serialize_status(update), status=status.HTTP_201_CREATED)


class WorkspaceProjectStatusesEndpoint(BaseAPIView):
    """Latest status per project across the workspace (portfolio status pills)."""

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        latest = {}
        for u in (
            ProjectStatusUpdate.objects.filter(project__in=_visible_projects(request, slug))
            .order_by("project_id", "-created_at")
            .select_related("created_by")
        ):
            key = str(u.project_id)
            if key not in latest:
                latest[key] = _serialize_status(u)
        return Response(latest, status=status.HTTP_200_OK)


class ProjectTemplateCloneEndpoint(BaseAPIView):
    """Clone a project (used as a template) into a brand-new project: copies its
    states, work items (with parent links and dependencies), and — when a kickoff
    date is given — shifts every date so the earliest start lands on that date.
    Assignees, labels and estimates are intentionally not copied (a template is a
    plan, not an assignment). The source project is never modified."""

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        name = (request.data.get("name") or "").strip()
        identifier = (request.data.get("identifier") or "").strip().upper()
        kickoff = request.data.get("kickoff_date")

        if not name or not identifier:
            return Response({"error": "name and identifier are required"}, status=status.HTTP_400_BAD_REQUEST)
        # Bounded like every other plan date, BEFORE anything is written. The
        # kickoff is the anchor every cloned date is shifted to, so a kickoff of
        # 9999-12-31 planted one poisoned row per template item in a single
        # request — the date bomb, multiplied — and the old parse accepted any
        # year `date()` does. Refused out loud rather than quietly ignored: a
        # clone that silently kept the template's dates is a plan nobody asked for.
        kickoff_day = None
        if kickoff:
            kickoff_day = _parse_date(str(kickoff))
            if kickoff_day is None:
                return Response(
                    {"error": "kickoff_date must be a date between 1970 and fifty years from now"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        workspace = Workspace.objects.filter(slug=slug).first()
        if not workspace:
            return Response({"error": "workspace not found"}, status=status.HTTP_404_NOT_FOUND)
        # Scope the template to projects the caller is a member of (no Secret-project exfil).
        template = _visible_projects(request, slug).filter(pk=project_id).first()
        if not template:
            return Response({"error": "template project not found"}, status=status.HTTP_404_NOT_FOUND)

        # Validate name/identifier before opening the transaction.
        serializer = ProjectSerializer(data={"name": name, "identifier": identifier}, context={"workspace_id": workspace.id})
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        # The whole clone runs in one transaction: a mid-way failure rolls back cleanly
        # instead of leaving an orphaned partial project (with a now-taken identifier).
        with transaction.atomic():
            serializer.save()
            new_project = Project.objects.get(pk=serializer.data["id"])
            ProjectMember.objects.get_or_create(
                project=new_project, member=request.user, defaults={"role": ROLE.ADMIN.value}
            )

            # Copy the template's states so state mapping is 1:1 (keeps custom workflows).
            state_map = {}
            for st in State.objects.filter(project=template):
                state_map[st.id] = State.objects.create(
                    name=st.name,
                    color=st.color,
                    group=st.group,
                    sequence=st.sequence,
                    project=new_project,
                    workspace=workspace,
                    default=st.default,
                    created_by=request.user,
                )

            # Work out the date shift: earliest template start (or target) -> kickoff.
            tmpl_issues = list(
                Issue.issue_objects.filter(project=template, deleted_at__isnull=True).order_by("sort_order", "created_at")
            )
            shift_days = None
            if kickoff_day:
                starts = [i.start_date for i in tmpl_issues if i.start_date]
                targets = [i.target_date for i in tmpl_issues if i.target_date]
                anchor = min(starts) if starts else (min(targets) if targets else None)
                if anchor:
                    shift_days = (kickoff_day - anchor).days

            def _shift(d):
                if not d or shift_days is None:
                    return d
                # A template row planted before the date bounds existed can sit at
                # the end of the calendar; shifting it must not raise the clone.
                try:
                    return d + timedelta(days=shift_days)
                except OverflowError:
                    return d

            # Clone the work items (Issue.save() assigns fresh sequence_id/sort_order).
            issue_map = {}
            for src in tmpl_issues:
                issue_map[src.id] = Issue.objects.create(
                    name=src.name,
                    description_json=src.description_json,
                    description_html=src.description_html,
                    description_binary=src.description_binary,
                    priority=src.priority,
                    state=state_map.get(src.state_id),
                    start_date=_shift(src.start_date),
                    target_date=_shift(src.target_date),
                    project=new_project,
                    workspace=workspace,
                    created_by=request.user,
                )

            # Re-link parents via .update() (bypasses save() side effects / re-sequencing).
            for src in tmpl_issues:
                if src.parent_id and src.parent_id in issue_map:
                    Issue.objects.filter(pk=issue_map[src.id].id).update(parent_id=issue_map[src.parent_id].id)

            # Recreate dependency edges among the cloned items only.
            rel_created = 0
            for r in IssueRelation.objects.filter(issue__in=[i.id for i in tmpl_issues]):
                a = issue_map.get(r.issue_id)
                b = issue_map.get(r.related_issue_id)
                if a and b:
                    IssueRelation.objects.create(
                        issue=a,
                        related_issue=b,
                        relation_type=r.relation_type,
                        project=new_project,
                        workspace=workspace,
                        created_by=request.user,
                    )
                    rel_created += 1

        return Response(
            {
                "project_id": str(new_project.id),
                "identifier": new_project.identifier,
                "issues_created": len(issue_map),
                "relations_created": rel_created,
                "date_shifted": shift_days is not None,
            },
            status=status.HTTP_201_CREATED,
        )


class MyWorkEndpoint(BaseAPIView):
    """The requesting user's open assigned work items across the workspace, with
    dates — feeds the Home 'My tasks' widget (grouped overdue / this week / later)."""

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        # Through IssueAssignee, never the `assignees` m2m. Django does not apply a
        # through model's manager to an m2m join, so `assignees=request.user` matches
        # SOFT-DELETED assignment rows too — and upstream's issue serializer deletes
        # and re-inserts every assignee row on each edit, so they pile up. The m2m
        # version returned an item once per historical assignment and kept returning
        # it long after the person was taken off, until the [:150] slice was full of
        # work nobody owned.
        assigned_ids = IssueAssignee.objects.filter(
            assignee=request.user, deleted_at__isnull=True
        ).values_list("issue_id", flat=True)
        issues = (
            Issue.issue_objects.filter(workspace__slug=slug, id__in=assigned_ids, deleted_at__isnull=True)
            .exclude(state__group__in=["completed", "cancelled"])
            .select_related("project", "state")
            .values(
                "id",
                "name",
                # ARRIBADA: start_date + the state, so the Home calendar can draw a task as a
                # duration bar (start -> due) coloured by its status instead of a due-date dot.
                "start_date",
                "target_date",
                "priority",
                "sequence_id",
                "state_id",
                "state__group",
                "state__color",
                "state__name",
                "project_id",
                "project__identifier",
                "project__name",
            )
            .order_by("target_date")[:150]
        )
        payload = [
            {
                "id": str(i["id"]),
                "name": i["name"],
                "start_date": i["start_date"],
                "target_date": i["target_date"],
                "priority": i["priority"],
                "sequence_id": i["sequence_id"],
                # ARRIBADA: state, for the calendar's status colour. Null-safe — an item with
                # no state still serialises (group/colour/name come back null).
                "state_id": str(i["state_id"]) if i["state_id"] else None,
                "state_group": i["state__group"],
                "state_color": i["state__color"],
                "state_name": i["state__name"],
                "project_id": str(i["project_id"]),
                "project_identifier": i["project__identifier"],
                "project_name": i["project__name"],
            }
            for i in issues
        ]
        return Response(payload, status=status.HTTP_200_OK)


# A personal timeline is a workspace-wide scan for one person, so it needs a ceiling
# of its own: PortfolioItemsEndpoint's 500 is per project, and there is no project here.
USER_TIMELINE_LIMIT = 500


class UserTimelineEndpoint(BaseAPIView):
    """Every DATED work item assigned to one user, across every project the caller
    can see — the profile view's cross-project 'Timeline' tab.

    PortfolioItemsEndpoint answers the same row shape one project at a time, which a
    personal timeline cannot use: it would be one request per project and the project
    would be implied by the URL. Here the project id travels with each row instead.

    Undated items are counted and left out, not silently dropped: a timeline cannot
    place an item with no dates at all, and the caller has to be able to say how many
    are missing rather than showing a board that quietly omits half the work.

    Scoped to the CALLER's projects (`_visible_projects`), never the subject's, so
    viewing a colleague's profile can never leak a project you are not a member of.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug, user_id):
        visible = _visible_projects(request, slug).filter(archived_at__isnull=True)

        # Through IssueAssignee, never the `assignees` m2m — see MyWorkEndpoint above:
        # Django does not apply a through model's manager to an m2m join, so
        # `assignees=<user>` matches SOFT-DELETED assignment rows too, and upstream's
        # issue serializer deletes and re-inserts every assignee row on each edit.
        # The m2m form shows people work they were taken off months ago.
        assigned_ids = IssueAssignee.objects.filter(
            assignee_id=user_id, deleted_at__isnull=True
        ).values_list("issue_id", flat=True)

        assigned = Issue.issue_objects.filter(
            workspace__slug=slug,
            project__in=visible,
            id__in=assigned_ids,
            deleted_at__isnull=True,
        )

        dated = Q(start_date__isnull=False) | Q(target_date__isnull=False)
        counts = assigned.aggregate(
            total=Count("id", distinct=True),
            dated=Count("id", filter=dated, distinct=True),
        )

        # One row over the limit, so "there is more" is a fact rather than a guess.
        item_list = list(
            assigned.filter(dated)
            .order_by("start_date", "target_date", "sequence_id")
            .values(
                "id",
                "name",
                "sequence_id",
                "start_date",
                "target_date",
                "state_id",
                "parent_id",
                "priority",
                "project_id",
            )[: USER_TIMELINE_LIMIT + 1]
        )
        truncated = len(item_list) > USER_TIMELINE_LIMIT
        item_list = item_list[:USER_TIMELINE_LIMIT]

        # Same assignee attachment as PortfolioItemsEndpoint: the bars show every owner,
        # not just the person whose profile this is. select_related the avatar asset too,
        # or avatar_url is an N+1 per assignee.
        assignees = defaultdict(list)
        for a in IssueAssignee.objects.filter(
            issue_id__in=[i["id"] for i in item_list], deleted_at__isnull=True
        ).select_related("assignee", "assignee__avatar_asset"):
            u = a.assignee
            assignees[a.issue_id].append(
                {
                    "id": str(u.id),
                    "name": u.display_name or u.first_name or u.email,
                    "avatar": getattr(u, "avatar_url", None) or None,
                }
            )
        for i in item_list:
            i["assignees"] = assignees.get(i["id"], [])

        return Response(
            {
                "items": item_list,
                "total_count": counts["total"] or 0,
                "undated_count": (counts["total"] or 0) - (counts["dated"] or 0),
                "truncated": truncated,
            },
            status=status.HTTP_200_OK,
        )


def _capacity_by_assignee(request, slug, visible, weeks=8):
    """{user_id: {committed_days, available_days, committed_percent}} over a window.

    The bar used to be `assigned / maxAssigned` — a rank dressed as a capacity.
    The busiest person was always exactly 100% whether they held three items or
    thirty, and it could not express over-allocation at all because it had no
    denominator.

    NUMERATOR: for each dated item, its working days inside the window, times the
    person's recorded share of it, times the fraction of a week they are actually
    here. A missing share counts as 100% — somebody who has not said is assumed to
    be on it fully, which over-states load rather than under-stating it, and a
    planner that quietly reports spare capacity is the failure worth avoiding.

    DENOMINATOR: the working days that person actually has. `_merged_roster`
    already merges days_per_week across every project they are on, which is the
    only honest answer for somebody split three ways; public holidays come off it
    per their country. (Their recorded LEAVE does not, yet — `_merged_roster`
    unions it and the workload timeline sweeps it, but this reading has never
    subtracted it, so a fortnight in the field still counts as available here.)

    ─────────────────────────────────────────────────────────────────────────────
    BOTH SIDES ARE PERSON-DAYS, and that is the whole of the fix below.

    A bar on the chart is a CALENDAR SPAN, not an effort — and for a part-timer
    the span has already been stretched to hold the work: `_stretch_for_part_time`
    turns three days of work into five elapsed working days for somebody here
    three days a week, and that is exactly what the scheduler wrote onto the item.
    So the raw span already carries the part-time correction once. The denominator
    then applied it a second time, in the same direction, and a person booked
    exactly to the limit of their contract read:

        3 days/week   committed 40, available 24   ->  167%
        1 day/week    committed 40, available  8   ->  500%

    Permanently, and with no way to get to 100% short of refusing work. A capacity
    bar that says "over-allocated" about everybody who is part-time says nothing
    about anybody, which is worse than not drawing it — the one person genuinely
    drowning is indistinguishable from the three who are simply not full-time.

    Converting the span back to person-days on the numerator (the inverse of the
    stretch) makes the ratio dimensionally honest: person-days committed over
    person-days owned. A full-timer is untouched — their factor is 1.
    ─────────────────────────────────────────────────────────────────────────────

    Eight weeks: far enough to see a crunch forming, near enough that the dates
    are real rather than aspirational.
    """
    from .models import IssueAllocation

    today = timezone.localdate()
    window_end = today + timedelta(weeks=weeks)

    roster = _merged_roster(visible)

    rows = list(
        Issue.issue_objects.filter(
            project__in=visible,
            start_date__isnull=False,
            target_date__isnull=False,
            start_date__lte=window_end,
            target_date__gte=today,
        )
        .exclude(state__group__in=["completed", "cancelled"])
        # Supplier-delivered items book nobody. A six-week hardware run is six
        # weeks of a factory's time, not thirty days of the engineer who owns the
        # item — and counting it filled their bar with work they are not doing,
        # which is exactly the false crunch this view exists to find.
        .exclude(id__in=_supplied_issue_ids(project_ids=visible))
        .values("id", "start_date", "target_date")
    )
    by_issue = {str(r["id"]): r for r in rows}
    if not by_issue:
        return {}

    assignees = IssueAssignee.objects.filter(
        issue_id__in=list(by_issue), deleted_at__isnull=True
    ).values_list("issue_id", "assignee_id")

    shares = {
        (str(a.issue_id), str(a.assignee_id)): a.percent
        for a in IssueAllocation.objects.filter(issue_id__in=list(by_issue))
    }

    # One holiday set per COUNTRY, computed once for the whole window.
    #
    # `_holidays_for` queries WorkspaceNonWorkingDay every call, and this used to
    # sit inside the per-assignment loop below: two hundred dated items meant two
    # hundred identical queries. There are two countries and one window, so there
    # are two answers.
    by_country = {}

    def holidays_of(country):
        if country not in by_country:
            by_country[country] = _holidays_for(slug, country, today, window_end)
        return by_country[country]

    def week_fraction(person):
        """How much of a full week this person works, 0.2 to 1.0.

        Read once and used on BOTH sides of the ratio — see the docstring. The
        clamp mirrors `_merged_roster`'s: a roster row saying 0 or 9 days a week
        is a typo, and neither "infinite capacity" nor "divide by zero" is an
        answer a workload board may give.
        """
        info = roster.get(person) or {}
        return max(1, min(5, int(info.get("days_per_week") or 5))) / 5.0

    committed = {}
    for issue_id, assignee_id in assignees:
        row = by_issue.get(str(issue_id))
        if not row:
            continue
        # Clipped to the window: an item running six months is not six months of
        # this window's load.
        start = max(row["start_date"], today)
        end = min(row["target_date"], window_end)
        if end < start:
            continue
        person = str(assignee_id)
        country = (roster.get(person) or {}).get("work_country") or DEFAULT_COUNTRY
        # The window's set covers this item's span, which is inside it — days
        # outside [start, end] are simply never looked at.
        days = _working_days_between(start, end, holidays_of(country))
        share = shares.get((str(issue_id), person), 100) / 100.0
        # The span back into person-days, which is what the denominator counts.
        # Five elapsed working days of a three-day-a-week engineer is three days
        # of that engineer, and charging the elapsed five against a contract of
        # three is where the permanent 167% came from.
        committed[person] = committed.get(person, 0.0) + days * share * week_fraction(person)

    out = {}
    for person, days in committed.items():
        info = roster.get(person) or {}
        country = info.get("work_country") or DEFAULT_COUNTRY
        holidays = holidays_of(country)
        # Available = the working days in the window this person actually works,
        # scaled by how many days a week they are here.
        full = _working_days_between(today, window_end, holidays)
        available = full * week_fraction(person)
        out[person] = {
            "committed_days": round(days, 1),
            "available_days": round(available, 1),
            "committed_percent": round(100 * days / available) if available else None,
        }
    return out


class IssueAllocationEndpoint(BaseAPIView):
    """How much of each assignee's time this work item takes.

    A missing row means 100%. Recording a share is what turns the workload bar
    from a rank into a capacity: "a three-week task" is not fifteen person-days,
    and only the person doing it can say what fraction of them it is.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id, issue_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        # Same binding as the POST below, and for the same reason as IssueRole's
        # GET: a project the caller can see plus an issue id from anywhere else
        # was enough to read the row. No rows exist yet and nothing calls it,
        # which is precisely why it had to be fixed now rather than after.
        if not Issue.issue_objects.filter(id=issue_id, project_id=project_id).exists():
            return Response({"error": "Work item not found in this project"}, status=status.HTTP_404_NOT_FOUND)
        from .models import IssueAllocation

        rows = IssueAllocation.objects.filter(issue_id=issue_id).values("assignee_id", "percent")
        return Response(
            {"allocations": [{"assignee_id": str(r["assignee_id"]), "percent": r["percent"]} for r in rows]},
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id, issue_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        if not Issue.issue_objects.filter(id=issue_id, project_id=project_id).exists():
            return Response({"error": "Work item not found in this project"}, status=status.HTTP_404_NOT_FOUND)
        # How much of somebody's week this item is entitled to. Capacity is a
        # planning decision, and it is what the workload timeline is drawn from.
        denied = _plan_guard(request, project_id)
        if denied:
            return denied
        from .models import IssueAllocation

        assignee_id = request.data.get("assignee_id")
        if not IssueAssignee.objects.filter(issue_id=issue_id, assignee_id=assignee_id).exists():
            return Response(
                {"error": "That person is not assigned to this work item"}, status=status.HTTP_400_BAD_REQUEST
            )
        try:
            percent = int(request.data.get("percent"))
        except (TypeError, ValueError):
            return Response({"error": "percent must be a whole number"}, status=status.HTTP_400_BAD_REQUEST)
        if not 1 <= percent <= 100:
            # Above 100 would say somebody gives an item more time than they have,
            # which is a statement about the plan rather than about the item — and
            # the over-allocation it describes is what the workload bar is for.
            return Response({"error": "percent must be between 1 and 100"}, status=status.HTTP_400_BAD_REQUEST)

        # 100 is the default, so recording it is the same as saying nothing — and
        # a table full of rows that mean "no opinion" is a table nobody trusts.
        if percent == 100:
            IssueAllocation.objects.filter(issue_id=issue_id, assignee_id=assignee_id).delete()
        else:
            IssueAllocation.objects.update_or_create(
                issue_id=issue_id, assignee_id=assignee_id, defaults={"percent": percent}
            )
        return Response({"assignee_id": str(assignee_id), "percent": percent}, status=status.HTTP_200_OK)


class WorkloadEndpoint(BaseAPIView):
    """Per-person load across the workspace: how much active work each member
    carries, what's overdue, and what's due this week. Data already exists
    (assignees + dates + estimate points); this just aggregates it."""

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        # Scope to the caller's own projects so Secret-project load doesn't leak.
        visible = _visible_projects(request, slug)
        agg = _load_by_assignee(visible)
        capacity = _capacity_by_assignee(request, slug, visible)
        members = WorkspaceMember.objects.filter(workspace__slug=slug, is_active=True).values_list(
            "member_id", flat=True
        )
        # select_related('avatar_asset') avoids an N+1: user.avatar_url below
        # lazy-loads avatar_asset per user otherwise.
        users = {
            u.id: u
            for u in User.objects.filter(id__in=list(members)).select_related("avatar_asset")
        }
        payload = []
        for uid, user in users.items():
            a = agg.get(str(uid), {})
            payload.append(
                {
                    "user_id": str(uid),
                    "name": user.display_name or user.first_name or user.email,
                    "email": user.email,
                    "avatar": getattr(user, "avatar_url", None) or user.avatar,
                    "assigned": a.get("assigned", 0),
                    "overdue": a.get("overdue", 0),
                    "due_week": a.get("due_week", 0),
                    "points": a.get("points") or 0,
                    # Committed days over available days, in the window below.
                    # Absent when this person has no dated work at all — a
                    # percentage of nothing is not zero, and rendering it as an
                    # empty bar would read as spare capacity.
                    **(capacity.get(str(uid)) or {}),
                }
            )
        # Over-committed first: the whole point of the view is to find them, and a
        # rank sort buried anyone at 130% behind whoever simply holds more items.
        payload.sort(key=lambda x: (-(x.get("committed_percent") or 0), -x["assigned"]))
        return Response(payload, status=status.HTTP_200_OK)


class AdoptIssuesEndpoint(BaseAPIView):
    """Adopt work items into another project, losslessly.

    Plane CE cannot move an issue across projects. Instead this creates a copy in
    the target project, links it back to the original (relates_to), and marks the
    original as completed — so nothing is lost and traceability stays.

    Written for the GHIN staging inbox and now general: bulk operations use it to
    move a selection into another project. Nothing GitHub-related reaches it any
    more — a captured GitHub issue is not a work item, so there is nothing to
    copy; filing one creates the work item instead (see `_file_github_row`).

    Optional `target_parent_id`: when given, each copy is created as a sub-issue of
    that work item — this is how a single work item comes to "contain" several
    GitHub tasks. The parent must live in the target project (Plane CE only allows
    same-project parents).
    """

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def post(self, request, slug):
        source_ids = request.data.get("source_issue_ids", [])
        target_project_id = request.data.get("target_project_id")
        if not source_ids or not target_project_id:
            return Response({"error": "source_issue_ids and target_project_id required"}, status=status.HTTP_400_BAD_REQUEST)
        # Both ends are WRITES and both ends come from the body, which is exactly
        # what the decorator cannot reach: this route has no project in its URL,
        # so `level="PROJECT"` has nothing to read and the caller's WORKSPACE role
        # was the only role tested. Scoped through `_visible_projects`, a guest on
        # a project could name it as the source and have its backlog copied out
        # and every named item marked completed — an uncapped, body-supplied list
        # of ids, against a project they were invited to watch.
        target = _writable_projects(request, slug).filter(id=target_project_id).first()
        if not target:
            return Response({"error": "target project not found"}, status=status.HTTP_404_NOT_FOUND)

        # Optional: nest the adopted copies under an existing work item in the target
        # project, so that work item ends up containing several GitHub tasks.
        parent = None
        target_parent_id = request.data.get("target_parent_id")
        if target_parent_id:
            parent = Issue.issue_objects.filter(project=target, id=target_parent_id).first()
            if not parent:
                return Response(
                    {"error": "target_parent_id must be a work item in the target project"},
                    status=status.HTTP_404_NOT_FOUND,
                )

        # The source list is capped as well as scoped. It was neither: a single
        # request could name the whole of a backlog and close all of it, and the
        # loop below writes a row per item.
        writable = _writable_projects(request, slug)
        adopted = []
        for sid in _uuid_list(source_ids)[:200]:
            # A malformed request could list the parent itself as a source; adopting it
            # would nest a self-copy and (worse) mark the intended container completed.
            if parent and str(sid) == str(parent.id):
                continue
            # Scope sources to the caller's own projects — both the copy (read) and the
            # completed-state write must stay inside projects they can WRITE to.
            src = Issue.issue_objects.filter(project__in=writable, id=sid).first()
            if not src:
                continue
            # save() assigns sequence_id + the target project's default state
            new_issue = Issue.objects.create(
                workspace=target.workspace,
                project=target,
                name=src.name,
                description_html=src.description_html,
                priority=src.priority,
                parent=parent,
                created_by=request.user,
            )
            IssueRelation.objects.get_or_create(
                issue=new_issue,
                related_issue=src,
                defaults={"relation_type": "relates_to", "project": target, "workspace": target.workspace},
            )
            done = State.objects.filter(project=src.project, group="completed").first()
            if done:
                src.state = done
                # include completed_at: Issue.save() sets it from the state group, but
                # update_fields=["state"] alone would drop it (breaks burndown/velocity).
                src.completed_at = timezone.now()
                src.save(update_fields=["state", "completed_at"])
            adopted.append({"source_id": str(sid), "new_issue_id": str(new_issue.id), "sequence_id": new_issue.sequence_id})
        return Response(
            {"adopted": len(adopted), "issues": adopted, "parent_id": str(parent.id) if parent else None},
            status=status.HTTP_200_OK,
        )


def _github_queue(slug):
    """The GitHub inbox: captured, still open, filed nowhere, dismissed by nobody.

    One definition, used by everything that shows the inbox, because the four
    surfaces that read it disagreeing about what is in it is how three of them
    came to show an empty list while 39 issues were waiting.

    Closed rows are EXCLUDED rather than auto-dismissed, and the difference
    matters. Dismissing is a person's decision and carries their name in
    `dismissed_by`; writing it on their behalf would fabricate a decision nobody
    made, put rows nobody set aside into the archive list, and offer a "restore"
    button that puts them back into a queue that would only hide them again.
    Excluding on `state` reads GitHub's own answer, which the sync refreshes on
    every run — so an issue reopened upstream returns to the queue by itself,
    which is right: nobody has decided anything about an unfiled row, so there is
    no decision to overrule. Nothing is deleted either way; the row is what stops
    the next sync resurrecting the issue as new work.
    """
    return GithubIssue.objects.filter(
        workspace__slug=slug, filed_issue__isnull=True, dismissed_at__isnull=True
    ).exclude(state="closed")


def _file_github_row(row, project, user, parent=None, checklist_owner=None, discipline=None, assignee_id=None):
    """Turn one captured GitHub issue into a work item, and record where it went.

    Shared by the triage queue and the "link GitHub tasks to this work item"
    picker, which answer the same question — which project does this belong to —
    and differ only in how the result is attached to an existing item.
    `checklist_owner` puts it on a list; `parent` makes it a sub-issue. The
    triage queue offers only the first, deliberately, because a parent link
    propagates into every list, board and timeline belonging to people who never
    asked. The picker lives inside the sub-issues widget, where a sub-issue is
    exactly what was asked for.

    Enrichment is a guess made from what GitHub already said, and every part of
    it is silent when unsure — an explicit `discipline` or `assignee_id` from the
    caller always wins, because a person picking is not a guess.
    """
    from .github_enrich import discipline_from_labels, member_from_github_assignees

    state = (
        State.objects.filter(project=project, default=True).first()
        or State.objects.filter(project=project).order_by("sequence").first()
    )
    issue = Issue.objects.create(
        workspace=project.workspace,
        project=project,
        parent=parent,
        name=row.title[:250] or f"{row.repo}#{row.number}",
        description_html=f'<p><a href="{row.html_url}">{row.html_url}</a></p>',
        external_source="github",
        external_id=f"{row.repo}#{row.number}",
        state=state,
        created_by=user,
    )

    if checklist_owner:
        last = (
            IssueChecklistItem.objects.filter(owner_id=checklist_owner.id)
            .order_by("-sort_order")
            .values_list("sort_order", flat=True)
            .first()
        )
        IssueChecklistItem.objects.create(
            owner_id=checklist_owner.id,
            member_id=issue.id,
            sort_order=(last or 0) + 1000,
            created_by=user,
        )

    discipline = discipline or discipline_from_labels(
        row.labels or [], _project_role_options(project.id)
    )
    if discipline:
        IssueRole.objects.update_or_create(issue_id=issue.id, defaults={"role": str(discipline)[:80]})

    if not assignee_id:
        candidates = list(
            ProjectMember.objects.filter(project_id=project.id, is_active=True)
            .exclude(member__email__startswith="bot_user_")
            .values_list("member_id", "member__email", "member__display_name")
        )
        assignee_id = member_from_github_assignees(row.github_assignees, candidates)
    if assignee_id and ProjectMember.objects.filter(
        project_id=project.id, member_id=assignee_id, is_active=True
    ).exists():
        IssueAssignee.objects.get_or_create(
            issue_id=issue.id, assignee_id=assignee_id, defaults={"project_id": project.id}
        )

    row.filed_issue = issue
    row.filed_at = timezone.now()
    row.filed_by_rule = "manual"
    row.filed_by = user
    row.save(update_fields=["filed_issue", "filed_at", "filed_by_rule", "filed_by"])
    return issue


class GithubInboxEndpoint(BaseAPIView):
    """The GitHub inbox, for the "link GitHub tasks to this work item" picker.

    It used to list open work items in the GHIN staging project and hand them to
    adopt-issues. GHIN was retired and soft-deleted, `Project.objects` filters
    soft-deleted rows, so the query matched nothing and the picker has been
    permanently empty ever since — with 39 issues waiting in the table that
    replaced it.

    The inbox is `GithubIssue` now: what GitHub said, kept whole, before anybody
    decided it was this workspace's work. So there is nothing to adopt — the POST
    creates the work item and records that this GitHub issue became it, which is
    the same record the triage queue writes and the sync reads.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        rows = _github_queue(slug).order_by("repo", "-github_created_at")[:200]
        return Response(
            [
                {
                    "id": str(row.id),
                    "repo": row.repo,
                    "number": row.number,
                    "title": row.title,
                    "html_url": row.html_url,
                    "labels": row.labels or [],
                    "state": row.state,
                }
                for row in rows
            ],
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def post(self, request, slug):
        """File the picked issues as sub-issues of one work item.

        The parent must live in the target project: Plane CE only allows
        same-project parents, and a cross-project parent would be written and
        then quietly ignored by every view that reads it.
        """
        ids = _uuid_list(request.data.get("ids") or [])
        parent_id = request.data.get("parent_issue_id")
        project_id = request.data.get("project_id")
        if not ids:
            return Response({"error": "ids required"}, status=status.HTTP_400_BAD_REQUEST)

        # A body-supplied project id that this call CREATES WORK ITEMS IN, on a
        # route with no project in its URL — so `_writable_projects`, which asks
        # the role question the decorator could not.
        project = _writable_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        parent = Issue.issue_objects.filter(project=project, id=parent_id).first() if parent_id else None
        if parent_id and not parent:
            return Response(
                {"error": "parent_issue_id must be a work item in the target project"},
                status=status.HTTP_404_NOT_FOUND,
            )

        filed = 0
        for row in _github_queue(slug).filter(id__in=ids[:200]):
            _file_github_row(row, project, request.user, parent=parent)
            filed += 1
        return Response({"filed": filed, "skipped": len(ids) - filed}, status=status.HTTP_200_OK)


class HubProjectsEndpoint(BaseAPIView):
    """All non-archived projects with task counts, progress, and the links defined
    in each project's docs note (Wiki / Drive / Chat / GitHub) — powers the
    dashboard Team-Hub project directory. Server-to-server: authed by the shared
    HUB_LINKS_SECRET header, not a user session (the caller is the dashboard, which
    has no Plane session)."""

    authentication_classes = []
    permission_classes = [AllowAny]

    WIKI_BASE = "https://docs.arribada.org"
    PLANE_BASE = "https://plane.arribada.org"

    def get(self, request, slug):
        secret = os.environ.get("HUB_LINKS_SECRET")
        if not secret:
            return Response({"error": "not_configured"}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        # Constant-time, like `wiki_projects._secret_given`: `!=` on a secret
        # returns at the first differing byte, which is a timing oracle.
        given = request.headers.get("X-Hub-Secret") or ""
        if not hmac.compare_digest(given.encode(), secret.encode()):
            return Response({"error": "unauthorized"}, status=status.HTTP_401_UNAUTHORIZED)

        projects = list(
            Project.objects.filter(workspace__slug=slug, archived_at__isnull=True).values("id", "name", "identifier")
        )
        pids = [p["id"] for p in projects]
        agg = {
            r["project_id"]: r
            for r in Issue.issue_objects.filter(project_id__in=pids)
            .values("project_id")
            .annotate(total=Count("id"), completed=Count("id", filter=Q(state__group="completed")))
        }
        docs = {d.project_id: d for d in ProjectWikiDoc.objects.filter(project_id__in=pids)}

        out = []
        for p in projects:
            pid = p["id"]
            a = agg.get(pid, {})
            total = a.get("total", 0)
            completed = a.get("completed", 0)
            d = docs.get(pid)
            wiki_url = (
                f"{self.WIKI_BASE}/{d.workspace_id}/{d.doc_id}"
                if d and d.doc_id and d.workspace_id
                else None
            )
            out.append(
                {
                    "project_id": str(pid),
                    "name": p["name"],
                    "identifier": p["identifier"],
                    "plane_url": f"{self.PLANE_BASE}/{slug}/projects/{pid}/issues/",
                    "total_issues": total,
                    "completed_issues": completed,
                    "progress": round(100 * completed / total) if total else 0,
                    "wiki_url": wiki_url,
                    # From the list, so the Hub shows the same first link the
                    # panel does. `google_drive_url` is a mirror of exactly this
                    # and is kept for consumers built before the list existed.
                    "google_drive_url": _drive_mirror(d.google_drive_links if d else None)
                    or (d.google_drive_url if d else None)
                    or None,
                    "google_drive_links": (d.google_drive_links if d else []) or [],
                    "chat_url": (d.chat_url if d else None) or None,
                    "github_repo_urls": (d.github_repo_urls if d else []) or [],
                }
            )
        out.sort(key=lambda x: (-x["total_issues"], x["name"].lower()))
        return Response(out, status=status.HTTP_200_OK)


class TeamSyncEndpoint(BaseAPIView):
    """Push project leads and their disciplines from the wiki into the Plane roster.

    Server-to-server: the caller is a cron on the wiki host, which has no Plane
    session — same shared-secret auth as HubProjectsEndpoint above.

    Every entry that cannot be placed comes back in `unmatched` instead of raising. A
    cron that 500s on one renamed project stops syncing the other nineteen, and nobody
    notices for a week; a report the caller can log is worth more than a hard failure.
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, slug):
        secret = os.environ.get("HUB_LINKS_SECRET")
        if not secret:
            return Response({"error": "not_configured"}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        # Constant-time, like `wiki_projects._secret_given`: `!=` on a secret
        # returns at the first differing byte, which is a timing oracle.
        given = request.headers.get("X-Hub-Secret") or ""
        if not hmac.compare_digest(given.encode(), secret.encode()):
            return Response({"error": "unauthorized"}, status=status.HTTP_401_UNAUTHORIZED)

        entries = request.data.get("entries")
        if not isinstance(entries, list):
            return Response({"error": "entries must be a list"}, status=status.HTTP_400_BAD_REQUEST)

        projects = {str(p.id): p for p in Project.objects.filter(workspace__slug=slug)}
        by_identifier = {}
        for project in projects.values():
            by_identifier.setdefault((project.identifier or "").strip().upper(), project)
        # The wiki knows a project by the node id of its page, so that is a third way in
        # — the cron does not have to carry Plane UUIDs around to be useful.
        by_node = {
            str(d.doc_id): str(d.project_id)
            for d in ProjectWikiDoc.objects.filter(project__workspace__slug=slug)
            if d.doc_id
        }

        def resolve_project(entry):
            explicit = str(entry.get("project_id") or "").strip()
            if explicit and explicit in projects:
                return projects[explicit]
            identifier = str(entry.get("project_identifier") or "").strip().upper()
            if identifier and identifier in by_identifier:
                return by_identifier[identifier]
            node = str(entry.get("wiki_node_id") or "").strip()
            if node and node in by_node:
                return projects.get(by_node[node])
            return None

        # One query for every address in the batch, rather than one per entry.
        users = _users_by_email(slug, [e.get("email") for e in entries if isinstance(e, dict)])

        matched, updated, unmatched = 0, 0, []
        touched = {}

        def reject(entry, reason):
            unmatched.append(
                {
                    "name": str(entry.get("name") or "") if isinstance(entry, dict) else "",
                    "email": str(entry.get("email") or "") if isinstance(entry, dict) else "",
                    "project_id": str(entry.get("project_id") or "") if isinstance(entry, dict) else "",
                    "project_identifier": str(entry.get("project_identifier") or "")
                    if isinstance(entry, dict)
                    else "",
                    "wiki_node_id": str(entry.get("wiki_node_id") or "") if isinstance(entry, dict) else "",
                    "reason": reason,
                }
            )

        for entry in entries:
            if not isinstance(entry, dict):
                reject({}, "entry is not an object")
                continue
            name = str(entry.get("name") or "").strip()[:255]
            email = str(entry.get("email") or "").strip().lower()[:255]
            if not name and not email:
                reject(entry, "no name")
                continue
            if not name:
                name = email
            project = resolve_project(entry)
            if not project:
                reject(entry, "project not found")
                continue
            matched += 1

            # Match a person by address first. Falling back to the name is only safe
            # against a roster row that has no address yet — a row carrying a different
            # address is a different person, not a rename, and merging two people is a
            # far worse outcome than creating one duplicate row.
            if email:
                row = _ci(ProjectTeamMember.objects.filter(project=project), "email", email).first()
                if row is None:
                    row = _ci(
                        ProjectTeamMember.objects.filter(project=project, email=""), "name", name
                    ).first()
            else:
                row = _ci(ProjectTeamMember.objects.filter(project=project), "name", name).first()
            creating = row is None
            if creating:
                row = ProjectTeamMember(project=project, source=ProjectTeamMember.WIKI)

            before = (row.name, row.email, list(row.roles or []), row.is_lead, row.member_id)
            row.name = name
            # Only ever *adds* an address: the wiki not knowing someone's email must
            # never erase one Plane already has.
            if email:
                row.email = email
                # Linking on an address that belongs to a real workspace member is not
                # inventing a Plane user — it is exactly the key the model exists to
                # link on. Anything else leaves member null and the row stays truthful.
                user = users.get(email)
                if user is not None:
                    row.member_id = user.id
            roles = entry.get("roles")
            if isinstance(roles, list):
                row.roles = _clean_roles(roles)
            is_lead = bool(entry.get("is_lead", True))
            row.is_lead = is_lead
            written = 0
            try:
                # Savepoint per entry: a collision on one person must not abort the run
                # or leave the connection in a broken transaction for the next entry.
                with transaction.atomic():
                    if creating or before != (
                        row.name,
                        row.email,
                        list(row.roles or []),
                        row.is_lead,
                        row.member_id,
                    ):
                        row.save()
                        written += 1
                    if is_lead:
                        # The wiki's Project Leaders table is the register of record for
                        # who leads what, so naming a lead here means "this person, not
                        # the one who used to be" — otherwise a handover leaves two
                        # leads on the project forever.
                        written += (
                            ProjectTeamMember.objects.filter(project=project, is_lead=True)
                            .exclude(id=row.id)
                            .update(is_lead=False)
                        )
            except IntegrityError:
                # Rolled back, so nothing was written — report the entry instead.
                matched -= 1
                reject(entry, "conflicts with an existing roster entry")
                continue
            updated += written
            if written:
                touched[str(project.id)] = project

        # The wiki is where a handover is recorded, so this is the pass that actually
        # moves work when a project changes hands: every item asking for a discipline
        # goes to whoever now holds it. Only projects this run wrote to.
        reassigned = 0
        for touched_project in touched.values():
            # No user is signing this — the caller is a cron with no Plane session — so
            # the activity is attributed to the project lead, falling back to whoever
            # created the project.
            actor_id = touched_project.project_lead_id or touched_project.created_by_id
            reassigned += len(_materialise_issue_roles(touched_project, actor_id))

        return Response(
            # `matched` counts entries that found a project; `updated` counts roster
            # rows actually written, so a no-op sync answers matched=n, updated=0.
            # `reassigned` counts work items that gained an owner from the new roster.
            {
                "matched": matched,
                "updated": updated,
                "reassigned": reassigned,
                "unmatched": unmatched,
            },
            status=status.HTTP_200_OK,
        )


class ProjectFoldersEndpoint(BaseAPIView):
    """Workspace-shared folders that group projects in the sidebar."""

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        folders = ProjectFolder.objects.filter(workspace__slug=slug).values(
            "id", "name", "parent_id", "sort_order"
        )
        # Only projects the caller can see, and only live ones. The item row is a
        # plain FK join and applies no manager, so a soft-deleted project's id
        # stayed in its folder for good, and the ids of projects the caller is
        # not a member of went out too — the sidebar was handed ids it could not
        # resolve, and a folder's count said three where two projects showed.
        visible = _visible_projects(request, slug).values("id")
        items = ProjectFolderItem.objects.filter(
            folder__workspace__slug=slug, project_id__in=visible
        ).values("folder_id", "project_id", "sort_order")
        by_folder = defaultdict(list)
        for it in sorted(items, key=lambda x: x["sort_order"]):
            by_folder[str(it["folder_id"])].append(str(it["project_id"]))
        return Response(
            [
                {
                    "id": str(f["id"]),
                    "name": f["name"],
                    "parent_id": str(f["parent_id"]) if f["parent_id"] else None,
                    "sort_order": f["sort_order"],
                    "project_ids": by_folder.get(str(f["id"]), []),
                }
                for f in folders
            ],
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def post(self, request, slug):
        name = (request.data.get("name") or "").strip()
        if not name:
            return Response({"error": "name required"}, status=status.HTTP_400_BAD_REQUEST)
        workspace = Workspace.objects.filter(slug=slug).first()
        if not workspace:
            return Response({"error": "workspace not found"}, status=status.HTTP_404_NOT_FOUND)
        # `parent_id` is a body id, so the decorator never saw it and the URL does
        # not scope it. It went to the column unchecked, which meant a member of
        # ANY workspace could hang a folder under a folder in a workspace they
        # have no seat in — the sibling PATCH and assign handlers both look their
        # folder up with `workspace__slug=slug` and this one did not. It also
        # produced a tree whose two halves belong to different workspaces, which
        # is what the promote-on-delete below then has to walk.
        parent_id = request.data.get("parent_id") or None
        if parent_id and not ProjectFolder.objects.filter(workspace=workspace, id=parent_id).exists():
            return Response({"error": "parent folder not found"}, status=status.HTTP_404_NOT_FOUND)
        folder = ProjectFolder.objects.create(workspace=workspace, name=name, parent_id=parent_id)
        return Response({"id": str(folder.id), "name": folder.name}, status=status.HTTP_201_CREATED)


def _folder_reaches(start_id, target_id, parent_of, max_hops=64):
    """Whether walking up from `start_id` meets `target_id`.

    Used to refuse a move that would make a folder its own ancestor. The hop cap
    is a backstop: if the data is already cyclic — which nothing should be able to
    produce now, but a direct DB edit could — this returns instead of spinning.
    """
    cursor, hops = start_id, 0
    while cursor is not None and hops < max_hops:
        if cursor == target_id:
            return True
        cursor = parent_of.get(cursor)
        hops += 1
    return False


class ProjectFolderDetailEndpoint(BaseAPIView):
    """Rename, re-parent (PATCH) or delete (DELETE) a shared folder."""

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def patch(self, request, slug, folder_id):
        folder = ProjectFolder.objects.filter(workspace__slug=slug, id=folder_id).first()
        if not folder:
            return Response({"error": "not found"}, status=status.HTTP_404_NOT_FOUND)
        if "name" in request.data:
            folder.name = (request.data.get("name") or "").strip() or folder.name
        if "sort_order" in request.data:
            folder.sort_order = request.data["sort_order"]
        if "parent_id" in request.data:
            parent_id = request.data.get("parent_id") or None
            if parent_id:
                parent = ProjectFolder.objects.filter(workspace__slug=slug, id=parent_id).first()
                if not parent:
                    return Response(
                        {"error": "parent folder not found"}, status=status.HTTP_404_NOT_FOUND
                    )
                # A folder that is its own ancestor disappears from the tree and
                # hangs any renderer that walks it, so the cycle is refused here
                # rather than left for the sidebar to trip over. One query for the
                # whole workspace beats walking `cursor.parent` a row at a time.
                parent_of = dict(
                    ProjectFolder.objects.filter(workspace__slug=slug).values_list("id", "parent_id")
                )
                if _folder_reaches(parent.id, folder.id, parent_of):
                    return Response(
                        {"error": "A folder cannot be moved inside itself."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            folder.parent_id = parent_id
        folder.save()
        return Response(
            {
                "id": str(folder.id),
                "name": folder.name,
                "parent_id": str(folder.parent_id) if folder.parent_id else None,
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def delete(self, request, slug, folder_id):
        folder = ProjectFolder.objects.filter(workspace__slug=slug, id=folder_id).first()
        if not folder:
            return Response({"deleted": False}, status=status.HTTP_200_OK)
        # The FK cascades, so deleting a parent would take its subfolders with it
        # — a filing tool that destroys filing nobody asked it to destroy. The
        # children move up one level instead; deleting a folder removes only the
        # folder, exactly as it already promises for the projects inside.
        #
        # Scoped to this workspace, because promotion re-files a folder under a
        # folder in THIS one: until the POST above started checking `parent_id`,
        # a folder in another workspace could be parented here, and an unscoped
        # `.update()` would move it somewhere its own members cannot see.
        promoted = ProjectFolder.objects.filter(
            workspace__slug=slug, parent_id=folder.id
        ).update(parent_id=folder.parent_id)
        # And a foreign child cannot simply be left, either — `parent` is
        # on_delete=CASCADE, so skipping it would DELETE another workspace's
        # folder and everything under it because somebody tidied up in this one.
        # Detached to its own root instead: nothing destroyed, nothing filed
        # across the boundary. Only reachable for rows the unvalidated POST has
        # already created in production, which is why it is a cleanup and not a
        # branch anyone should be able to reach again.
        ProjectFolder.objects.filter(parent_id=folder.id).exclude(
            workspace__slug=slug
        ).update(parent_id=None)
        folder.delete()
        return Response({"deleted": True, "promoted": promoted}, status=status.HTTP_200_OK)


class ProjectFolderAssignEndpoint(BaseAPIView):
    """Put a project into a folder, or remove it (folder_id null)."""

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def put(self, request, slug):
        project_id = request.data.get("project_id")
        folder_id = request.data.get("folder_id")
        if not project_id:
            return Response({"error": "project_id required"}, status=status.HTTP_400_BAD_REQUEST)
        # `_writable_projects`, not `_visible_projects`: filing somebody's project
        # into a folder is a change to the shared sidebar every member of the
        # workspace reads, and a guest was invited to follow one project rather
        # than to rearrange the cabinet it sits in.
        if not _writable_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "project not found"}, status=status.HTTP_404_NOT_FOUND)
        if not folder_id:
            ProjectFolderItem.objects.filter(project_id=project_id).delete()
            return Response({"project_id": str(project_id), "folder_id": None}, status=status.HTTP_200_OK)
        if not ProjectFolder.objects.filter(workspace__slug=slug, id=folder_id).exists():
            return Response({"error": "folder not found"}, status=status.HTTP_404_NOT_FOUND)
        ProjectFolderItem.objects.update_or_create(
            project_id=project_id, defaults={"folder_id": folder_id}
        )
        return Response({"project_id": str(project_id), "folder_id": str(folder_id)}, status=status.HTTP_200_OK)


class ProjectScheduleEndpoint(BaseAPIView):
    """Read or set a project's planned range — and, on the same row, its budget.

    ONE ROW, TWO AUDIENCES, and that is the whole difficulty here. The dates, the
    lock flags and the delivery-floor switch are a guest's to read: they are the
    plan, and a funder invited to follow the project is being shown the plan. The
    allocation sitting in the next two columns is the same figure
    ProjectBudgetEndpoint serves behind MONEY_ROLES, and it was leaving through
    this door in both directions — read by any guest, and rewritten by anybody who
    could set a date. It never appeared in the money route list because the money
    route list was written by hand, from the URLs that have "budget" in them.

    A decorator asks one question, so the split is made in the handler: the money
    columns are stripped from the read for anyone outside MONEY_ROLES, and written
    only by the lead — the same person who signs off an expense line, which is
    what an allocation is the ceiling for. `MONEY_FIELDS` is imported rather than
    re-listed so a third money column added to the model lands under the rule by
    naming, not by somebody noticing.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response(
                {"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND
            )
        schedule, _ = ProjectSchedule.objects.get_or_create(project_id=project_id)
        data = ProjectScheduleSerializer(schedule).data
        # THE ANSWER THE CLIENT SHOULD ASK FOR RATHER THAN DERIVE.
        #
        # `lead_only_edits` is beside it in the same payload, and a client could
        # work this out from that flag plus a roster call — but it would be
        # working out a permission, and the two definitions would then have to be
        # kept in step by hand. This is the same predicate `_plan_guard` and the
        # middleware use, so a control the client draws is a control the server
        # will serve, and a control it hides is one the server would refuse.
        # Read-only and computed: they are about the caller, not about the row.
        #
        # Two answers because there are two questions, and conflating them is how
        # a workspace admin gets shown a switch that 403s. Changing the plan
        # admits an admin (`_may_edit_plan` — a plan needs a repair path);
        # changing WHO MAY CHANGE THE PLAN is `_lead_guard`, which does not.
        is_lead = _is_project_lead(request.user, project_id)
        data["can_set_governance"] = is_lead
        data["can_edit_plan"] = (
            not schedule.lead_only_edits or is_lead or _may_edit_plan(request.user, project_id)
        )
        # The third question, wider than `can_set_governance`: whether this caller
        # may let an INTEGRATION write here. A workspace admin is admitted (the
        # PATCH below says why), so this is `_may_edit_plan`, the predicate
        # `_integration_guard` refuses on, and not `is_lead`.
        data["can_set_external_edits"] = _may_edit_plan(request.user, project_id)
        if not _has_project_role(request.user, slug, project_id, MONEY_ROLES):
            # Absent, not nulled. A null would read as "nobody has set a budget",
            # which is a claim about the project rather than about the caller —
            # and the client renders that state with an inviting "set one" button.
            for field in MONEY_FIELDS:
                data.pop(field, None)
        return Response(data, status=status.HTTP_200_OK)

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def patch(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response(
                {"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND
            )
        payload = request.data
        # The settings that say who may change the plan are the lead's, and only
        # the lead's. A member who could unlock the timeline is not looking at a
        # locked timeline — the setting would only be documenting an intention,
        # and that goes double for `lead_only_edits`, which a member could
        # otherwise switch off in the same breath as the edit it refuses.
        governance = {
            "timeline_locked",
            "allow_edit_others",
            "allow_add_items",
            "lead_only_edits",
        }
        if governance & set(payload.keys()):
            denied = _lead_guard(request, project_id)
            if denied:
                return denied
        # Letting an integration write into the project is the same KIND of
        # decision as deciding who may change the plan: it is about who gets to
        # act here, not about what the plan says. A member who could switch this
        # on could grant the wiki write access to a project whose lead never
        # agreed to the sync, so a member is refused as before. Unlike the four
        # above it ADMITS A WORKSPACE ADMIN (decision of 2026-09-25): the admin
        # already decides who the lead is, so refusing them this was a lock with
        # its key hanging beside it, and in practice it meant the person who runs
        # the integrations could not switch one on for a project whose lead had
        # never opened Plane. `_integration_guard` is that predicate, by name.
        if "external_edits" in payload:
            denied = _integration_guard(request, project_id)
            if denied:
                return denied
        # The project's own dates and the delivery-floor switch are the plan at its
        # coarsest — the range every bar is read against — so they go behind the
        # same guard as the bars themselves once the project has opted in.
        plan = {"start_date", "target_date", "schedule_from_deliveries"}
        if plan & set(payload.keys()):
            denied = _plan_guard(request, project_id)
            if denied:
                return denied
        schedule, _ = ProjectSchedule.objects.get_or_create(project_id=project_id)

        # The allocation, if this request is touching it. Same guard as the
        # expense sheet, and for the same reason: the sheet is what gets spent
        # and this is the ceiling it is read against, so letting a member raise
        # the ceiling would make the guard on the sheet decorative. The client
        # already gates the field on exactly this (`canEdit = canApprove` in
        # budget-block.tsx) — this is the half that is a permission.
        money = [field for field in MONEY_FIELDS if field in payload]
        if money:
            denied = _lead_guard(request, project_id)
            if denied:
                return denied
        # Both money columns are validated BEFORE anything is written. The
        # serializer no longer looks at them, so leaving it until afterwards would
        # reject a bad amount only once the dates beside it had already been saved.
        amount = None
        if "budget_amount" in payload:
            raw = payload.get("budget_amount")
            if raw in (None, ""):
                # Clearing is a real answer: "nobody has said" is what the budget
                # view reports differently from an allocation of zero.
                amount = None
            else:
                try:
                    amount = round(float(raw), 2)
                except (TypeError, ValueError):
                    return Response(
                        {"budget_amount": "A budget must be a number."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if amount < 0:
                    return Response(
                        {"budget_amount": "A budget cannot be negative."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if amount >= 10**10:
                    # The column is DecimalField(max_digits=12, decimal_places=2),
                    # so anything larger raises at the database rather than here.
                    return Response(
                        {"budget_amount": "That is larger than a budget this can hold."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
        # How labour is costed. The lead's, like the allocation it is read against:
        # one switch here moves the committed total on the Finance page and in the
        # funder report, so a member who could flip it could make an overrun
        # disappear. Validated before anything is written, like the money above.
        policy = {}
        if set(COST_POLICY_FIELDS) & set(payload.keys()):
            denied = _lead_guard(request, project_id)
            if denied:
                return denied
            if "cost_count_unestimated" in payload:
                raw_flag = payload.get("cost_count_unestimated")
                if not isinstance(raw_flag, bool):
                    return Response(
                        {"cost_count_unestimated": "Must be true or false."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                policy["cost_count_unestimated"] = raw_flag
            if "cost_spent_basis" in payload:
                raw_basis = str(payload.get("cost_spent_basis") or "").strip().lower()
                if raw_basis not in dict(ProjectSchedule.COST_SPENT_BASIS_CHOICES):
                    return Response(
                        {"cost_spent_basis": "Must be 'finished' or 'recorded'."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                policy["cost_spent_basis"] = raw_basis

        currency = None
        if "budget_currency" in payload:
            # Nothing validated this before, because no UI had ever sent it. A typo
            # here is silent and expensive: the budget view only counts figures
            # matching the allocation's currency, so "EURO" would leave the bar
            # rendering against a committed total of zero. New choices are therefore
            # held to the currencies this fork can actually reason about.
            #
            # Only NEW choices. The client resends the current currency with every
            # allocation save, so validating unconditionally locked any project
            # already held in something else out of its own amount field — the
            # dropdown offers the stored value precisely so it is not silently
            # rewritten, and the server then refused the value it had just served.
            # Keeping what is already recorded is not a decision this needs to vet.
            wanted = str(payload.get("budget_currency") or "").strip().upper()
            stored = (schedule.budget_currency or "").strip().upper()
            if wanted not in DISPLAY_CURRENCIES and wanted != stored:
                return Response(
                    {
                        "budget_currency": f"A budget must be held in {' or '.join(DISPLAY_CURRENCIES)}.",
                        "detail": "An expense can be in any currency; the allocation it is read against cannot.",
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            currency = wanted

        # CHANGING THE CURRENCY CONVERTS THE AMOUNT. It used to just relabel
        # it: switching a €793,764 budget to GBP made it £793,764 — about a
        # 17% raise from a dropdown, applied to the ceiling every other
        # figure on the Finance page is read against, with nothing on screen
        # to say it had happened.
        #
        # Only when the amount is not itself part of this request. The
        # allocation form sends both, and there the number in the box is what
        # the human means; converting on top of it would double-apply the
        # rate. This branch is the API caller, and the client's own dropdown,
        # which change the currency alone.
        #
        # Decided HERE, before the serializer writes the dates beside it, for
        # the same reason the amount and the currency are validated above: a
        # refusal must leave the row exactly as it was. And it IS a refusal
        # when the pair cannot reach one of the two currencies. The amount used
        # to be kept and the currency written anyway, so CHF 100,000 became
        # £100,000 — the relabelling this branch exists to prevent, reached
        # through the one path it did not cover. A figure in the wrong currency
        # is worse than a 400; the caller sets the amount in the new currency.
        moved = None
        if (
            currency is not None
            and "budget_amount" not in payload
            and schedule.budget_amount is not None
        ):
            stored_ccy = (schedule.budget_currency or "").strip().upper()
            if stored_ccy and stored_ccy != currency:
                moved = _convert_money(
                    float(schedule.budget_amount),
                    stored_ccy,
                    currency,
                    _currency_settings(slug)["eur_gbp_rate"],
                )
                if moved is None:
                    return Response(
                        {
                            "budget_currency": (
                                f"This cannot convert {stored_ccy} to {currency}; "
                                "set the amount in the new currency instead."
                            ),
                            "detail": (
                                "Only EUR and GBP convert. Send budget_amount together with "
                                "budget_currency to restate the allocation in the new currency."
                            ),
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        serializer = ProjectScheduleSerializer(schedule, data=payload, partial=True)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        serializer.save()

        if money:
            if "budget_amount" in payload:
                schedule.budget_amount = amount
            if currency is not None:
                if moved is not None:
                    schedule.budget_amount = round(moved, 2)
                    if "budget_amount" not in money:
                        money.append("budget_amount")
                schedule.budget_currency = currency
            schedule.save(update_fields=[*money, "updated_at"])
        if policy:
            for field, value in policy.items():
                setattr(schedule, field, value)
            schedule.save(update_fields=[*policy, "updated_at"])
        # Re-serialized rather than returned from `serializer.data`, which was
        # rendered before the money columns were written and would answer the
        # caller with the allocation they just replaced.
        return Response(ProjectScheduleSerializer(schedule).data, status=status.HTTP_200_OK)


class ProjectTeamEndpoint(BaseAPIView):
    """Read or update who works on a project and what they do on it.

    The roster is people, not accounts (see ProjectTeamMember): it stays useful on an
    instance with two Plane users and a team of twenty, and it is what lets the
    planning assistant send firmware work to the firmware engineer.

    NOT A FULL REPLACE ANY MORE, and removals are the lead's.

    It used to be one: whoever was not in the payload was deleted. Two separate
    failures came out of that, and they need two different answers.

    The first is authority. A plain project MEMBER could empty the entire roster in
    one request. What that destroys is not recoverable from anywhere else in the
    product — `leave`, `days_per_week` and `work_country` are stored here and only
    here, they are what makes a schedule fit the people who have to run it, and
    nobody types them twice. There is no confirmation step and no undo. Taking
    somebody off a project is a staffing decision of exactly the same kind as naming
    its lead, which this handler already sends to `_lead_guard`, so removals go the
    same way. Adding a person, correcting an address and recording a discipline stay
    open to any member: those are the everyday edits, and none of them destroy
    anything.

    The second is a race, and it is the reason omission no longer deletes at all.
    Deleting by omission means the payload has to be a complete picture of the
    roster — but the client builds that picture when the page loads. Two people
    editing the team, or one person with a tab left open since this morning, and
    Save silently removes everybody added since. That is not a permission problem:
    the lead doing it has every right to remove people and did not intend to remove
    these. So removal is now something the payload SAYS, in `remove: [id, ...]`,
    rather than something it implies by leaving a name out. A stale tab can now only
    overwrite the rows it actually holds.

    The two together also make the endpoint safe to call with a partial roster,
    which is what any future screen editing one person will want.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response(
            {
                "roles_vocabulary": [{"value": v, "label": label} for v, label in PROJECT_ROLES],
                "team": _team_rows(project_id),
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def put(self, request, slug, project_id):
        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        payload = request.data.get("team")
        if not isinstance(payload, list):
            return Response({"error": "team must be a list"}, status=status.HTTP_400_BAD_REQUEST)

        cleaned, seen = [], set()
        for row in payload:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()[:255]
            email = str(row.get("email") or "").strip().lower()[:255]
            if not name and not email:
                continue
            if not name:
                name = email
            # A roster is a set of people. Two rows for the same person would trip the
            # partial unique index mid-write, so collapse them here and keep the first.
            key = ("email", email) if email else ("name", name.lower())
            if key in seen:
                continue
            seen.add(key)
            cleaned.append(
                {
                    "id": str(row.get("id") or "").strip(),
                    "member_id": str(row.get("member_id") or "").strip(),
                    "name": name,
                    "email": email,
                    "roles": _clean_roles(row.get("roles")),
                    "is_lead": bool(row.get("is_lead")),
                }
            )

        # An explicit member_id is only honoured for someone who actually has an active
        # account in this workspace — otherwise `in_plane` would claim a Plane user that
        # nobody can be assigned to, or point at an account outside the workspace.
        wanted_members = _uuid_list(c["member_id"] for c in cleaned)
        allowed_members = (
            {
                str(m)
                for m in WorkspaceMember.objects.filter(
                    workspace__slug=slug, is_active=True, member_id__in=wanted_members
                ).values_list("member_id", flat=True)
            }
            if wanted_members
            else set()
        )
        # Nobody typed a member_id? Then link on the address, the key the model exists
        # for — with two accounts and twenty people, doing it by hand would never happen.
        by_email = _users_by_email(slug, [c["email"] for c in cleaned if c["email"]])

        existing = list(ProjectTeamMember.objects.filter(project_id=project_id))
        # Snapshotted HERE, before the resolution loop below writes the incoming
        # `is_lead` onto these very objects — `resolved` reuses them, so reading
        # this set afterwards would be reading the payload back to itself and the
        # guard would never fire.
        current_leads = {str(r.id) for r in existing if r.is_lead}
        by_id = {str(r.id): r for r in existing}
        by_row_email = {r.email.lower(): r for r in existing if r.email}
        # Name matching only ever claims a row that has no address yet. A row that
        # already carries one is a known person, and quietly stripping their address
        # because someone re-typed the same name is not a trade worth making.
        by_row_name = {}
        for r in existing:
            if not r.email:
                by_row_name.setdefault(r.name.strip().lower(), r)

        resolved, keep = [], set()
        # Whether this request changes who leads. Decided ROW BY ROW rather than by
        # comparing the whole lead set against the payload's, because the payload is
        # no longer the whole roster: an edit naming one person would otherwise read
        # as "everybody else stopped being lead" and send the most ordinary change on
        # this screen to `_lead_guard`.
        lead_changed = False
        for c in cleaned:
            row = by_id.get(c["id"])
            if row is None and c["email"]:
                row = by_row_email.get(c["email"])
            if row is None and not c["email"]:
                row = by_row_name.get(c["name"].lower())
            if row is None or str(row.id) in keep:
                row = ProjectTeamMember(project_id=project_id, source=ProjectTeamMember.MANUAL)
            # Read before the payload is written over it. `resolved` reuses these very
            # objects, so asking afterwards would be asking the payload about itself.
            was_lead = str(row.id) in current_leads
            if c["is_lead"] != was_lead:
                lead_changed = True
            # An unusable member_id falls back to the address rather than dropping the
            # link entirely — the address is the more durable of the two.
            member_id = c["member_id"] if c["member_id"] in allowed_members else ""
            if not member_id and c["email"] in by_email:
                member_id = str(by_email[c["email"]].id)
            member_id = member_id or None
            # WHO THE LEAD ROW POINTS AT is the lead flag by another name.
            #
            # `_is_project_lead` asks for a roster row with `is_lead` AND
            # `member_id == caller`. So re-pointing an EXISTING lead row's account
            # at oneself — or its address, which is what the account is resolved
            # from when no member_id is sent — made the caller the lead without
            # the flag ever changing, and the guard below watched only the flag.
            # Any project member could do it in one PUT, after which governance,
            # allocation, expenses and procurement all answered to them.
            #
            # Compared against what the row holds NOW, before the payload is
            # written over it, on any row that is or becomes the lead. An
            # ordinary member editing the lead's roles sends the same account
            # and the same address, and still passes.
            if (c["is_lead"] or was_lead) and (
                member_id != (str(row.member_id) if row.member_id else None)
                or c["email"] != (row.email or "").strip().lower()
            ):
                lead_changed = True
            row.name = c["name"]
            row.email = c["email"]
            row.roles = c["roles"]
            row.is_lead = c["is_lead"]
            row.member_id = member_id
            resolved.append(row)
            keep.add(str(row.id))

        # WHO LEADS IS NOT A ROSTER FIELD, whatever the shape of the payload says.
        #
        # `is_lead` came straight off the body, and `_is_project_lead` consults
        # exactly that flag — so one PUT to this endpoint was the whole distance
        # between an ordinary member and approving spend: `_lead_guard` protects
        # the expense sheet, the allocation and the procurement decision that
        # creates a ProjectExpense, and every one of them asks a question this
        # handler let the caller answer about themselves. Worse than escalation,
        # because the handler is a full replace: the same request demoted the
        # incumbent lead and could delete the rest of the roster with them.
        #
        # So a request that would CHANGE the lead flag on any row has to come from
        # the lead. `lead_changed` is set in the loop above, per row, by comparing the
        # incoming flag against what that row currently holds — a newly created row
        # asking for `is_lead` counts, because its id is one nobody currently holds.
        #
        # Per row rather than by comparing whole sets, which is what this did while
        # the payload was the entire roster. It no longer is: an edit naming one
        # person would read as "everybody else stopped leading" and send the most
        # ordinary change on this screen to the guard.
        #
        # A roster edit that leaves the lead flags alone stays open to any member —
        # adding a person, fixing an address and recording a discipline are the
        # everyday uses and none of them are a permission.
        #
        # `_lead_guard` admits a workspace admin on a project that has NO lead
        # (see `_is_project_lead`), which is what keeps a first lead appointable.
        # A plain member cannot appoint themselves onto a leaderless project — on
        # such a project a workspace admin can already approve spending, so that
        # is the same door, not a new one.
        #
        # WHO IS ON THE PROJECT IS NOT A ROSTER FIELD EITHER.
        #
        # Removals are named, not implied — see the class docstring — and they are the
        # lead's to make, for the same reason `is_lead` is: this deletes the only copy
        # of somebody's leave, working pattern and holiday calendar, with no
        # confirmation and no undo. Ids that name nobody on this project are ignored
        # rather than refused: a client retrying a save it already made must not get
        # an error for work that is already done.
        wanted_gone = {str(x) for x in (request.data.get("remove") or []) if x}
        doomed = (
            {
                str(i)
                for i in ProjectTeamMember.objects.filter(
                    project_id=project_id, id__in=_uuid_list(wanted_gone)
                ).values_list("id", flat=True)
            }
            if wanted_gone
            else set()
        )
        # A row cannot be removed and written in the same request. The write is the
        # more specific instruction and wins, so a client that sends both gets the
        # person kept rather than a person silently deleted by a stale list.
        doomed -= keep

        # Any removal, and any change to who leads. The two are separate rules that
        # happen to share a guard — removing the incumbent lead is both — and if a
        # later change ever loosens removals it must not loosen `lead_changed` with
        # them.
        if lead_changed or doomed:
            denied = _lead_guard(request, project_id)
            if denied:
                return denied

        try:
            with transaction.atomic():
                # Deletions first, so a person renamed onto a freed name does not
                # collide with the row that is about to disappear. Only the rows the
                # caller NAMED: a row this payload simply did not mention belongs to
                # somebody else's edit, and leaving it alone is what stops a tab
                # opened this morning deleting everyone hired since.
                if doomed:
                    ProjectTeamMember.objects.filter(project_id=project_id, id__in=list(doomed)).delete()
                for row in resolved:
                    row.save()
        except IntegrityError:
            # Two people swapping names in one request is the realistic way to get here.
            return Response(
                {"error": "Two roster entries collide on the same person; give them distinct names or emails."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # A roster edit is exactly the event that changes who holds a discipline, so the
        # work items asking for one follow it here. Outside the transaction above: this
        # fans out notifications, and a slow queue must not hold a write lock on the
        # roster — and a failure here has not lost the roster edit.
        repointed = _materialise_issue_roles(
            project, request.user.id, origin=_notification_origin(request)
        )

        return Response(
            {
                "roles_vocabulary": [{"value": v, "label": label} for v, label in PROJECT_ROLES],
                "team": _team_rows(project_id),
                # How many work items the roster edit just handed to somebody.
                "reassigned": len(repointed),
                # How many people this request took off the project. Reported because
                # the client asks for removals by id and an id that named nobody is
                # quietly ignored — a caller that meant to remove three and removed
                # none is entitled to see that.
                "removed": len(doomed),
            },
            status=status.HTTP_200_OK,
        )


def cycle_day(cycle, project, field="start_date"):
    """The DAY a sprint boundary falls on, read in the PROJECT's timezone.

    A sprint is the one plan date in this fork that is not a plain day. Every
    other one — a work item's start and target, an expense date, the project
    window, a rate capture — is a `DateField` and answers the same everywhere.
    `Cycle.start_date` and `Cycle.end_date` are upstream `DateTimeField`s, and
    upstream writes them from a typed day through `convert_to_utc`: the start at
    project-local midnight PLUS ONE SECOND, the end at project-local 23:59.

    Which means `.date()` on the stored value is the UTC day, and the two ends
    fail in opposite directions:

        project tz          typed        stored (UTC)          .date() says
        ─────────────────   ──────────   ───────────────────   ─────────────
        Pacific/Auckland    start 2 Mar  1 Mar 11:00:01Z       1 March  ✗
        America/L_A         end  31 Mar  1 Apr 06:59Z          1 April  ✗

    A whole day, on the boundary a funder is told the sprint ran between. Both
    sites reading this were taking `.date()` while upstream's OWN Cycles page
    converts first (`user_timezone_converter`, `plane/app/views/cycle/base.py`),
    so ONE sprint showed TWO start dates on two pages of the same product — and
    the wrong one is the one that reaches the Finance per-sprint table and the
    printed cost annex, where nobody is in a position to notice.

    So the conversion happens ONCE, here, at the API edge, the same way upstream
    does it (`pytz.timezone(project.timezone)`, then `astimezone`). Not two copies
    to drift apart, and not in the client: the browser knows the reader's zone,
    which is a third answer again.

    `field` because a boundary has two ends and they are the same fact; the
    default is `start_date` so the common call reads as the name promises.
    `cycle` may be a model instance or a `.values()` row — both sites here query
    with `.values()`, and a helper that forced them to stop doing so would be
    paid for in queries.

    An unknown timezone string falls back to UTC rather than raising: a bad
    `project.timezone` must cost this reading its accuracy, not cost the whole
    Overview page a 500.
    """
    import pytz

    value = cycle.get(field) if isinstance(cycle, dict) else getattr(cycle, field, None)
    if not value:
        return None
    try:
        local = pytz.timezone(getattr(project, "timezone", None) or "UTC")
    except pytz.UnknownTimeZoneError:
        local = pytz.utc
    # Naive only if something wrote around the ORM (USE_TZ is on, so a stored
    # value is always aware). Read as UTC in that case, which is what the naive
    # column would have meant.
    if timezone.is_naive(value):
        value = pytz.utc.localize(value)
    return value.astimezone(local).date()


class ProjectOverviewEndpoint(BaseAPIView):
    """Everything the project Overview page shows, in one call.

    The alternative was five round trips (issues, cycles, modules, pages, links)
    plus client-side aggregation on data the client doesn't otherwise need; the
    counts are cheap grouped queries here and expensive fan-out there. Warnings
    are computed server-side too, so "no GitHub repo linked" means the same thing
    in the UI, in the Team-Hub and in any future digest.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        from plane.db.models import Cycle, Module, ProjectPage

        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        today = timezone.localdate()
        week = today + timedelta(days=7)
        issues = Issue.issue_objects.filter(project_id=project_id, workspace__slug=slug)

        still_open = ~Q(state__group__in=["completed", "cancelled"])
        counts = issues.aggregate(
            total=Count("id"),
            completed=Count("id", filter=Q(state__group="completed")),
            started=Count("id", filter=Q(state__group="started")),
            unstarted=Count("id", filter=Q(state__group="unstarted")),
            backlog=Count("id", filter=Q(state__group="backlog")),
            cancelled=Count("id", filter=Q(state__group="cancelled")),
            undated=Count("id", filter=Q(start_date__isnull=True, target_date__isnull=True)),
            overdue=Count("id", filter=Q(target_date__lt=today) & still_open),
            due_week=Count("id", filter=Q(target_date__gte=today, target_date__lte=week) & still_open),
            derived_start=Min("start_date"),
            derived_target=Max("target_date"),
        )
        # Separate query on purpose: `assignees` is a m2m, so joining it inside the
        # aggregate above would duplicate a row per assignee and inflate every count.
        # Counted through the join table rather than `assignees__isnull=True`: assignee
        # rows are soft-deleted, and a m2m join does not apply the through model's
        # manager, so an issue whose only assignee was removed still looks assigned.
        assigned_issue_ids = IssueAssignee.objects.filter(
            issue__project_id=project_id, deleted_at__isnull=True
        ).values("issue_id")
        unassigned = issues.filter(still_open).exclude(id__in=assigned_issue_ids).count()

        # Work items asking for a discipline nobody on the roster can be given work in.
        # Not a bug and not the same thing as `unassigned`: the requirement is recorded
        # and correct, there simply is no account to hand it to yet — which is the
        # normal state of this instance and the one thing the Overview must say out loud,
        # because otherwise it reads as the assistant having quietly done nothing.
        holders = _role_holders(project_id)
        roles_pending = len(
            {
                str(issue_id)
                for issue_id, role in IssueRole.objects.filter(
                    issue__project_id=project_id, issue__deleted_at__isnull=True
                ).values_list("issue_id", "role")
                if str(role).strip().lower() not in holders
            }
        )

        # Cycles and their roll-up: two grouped queries, not one per cycle.
        cycle_rows = list(
            Cycle.objects.filter(project_id=project_id, archived_at__isnull=True)
            .order_by("start_date", "-created_at")
            .values("id", "name", "start_date", "end_date")[:50]
        )
        # Aggregated from Issue.issue_objects rather than CycleIssue so archived, draft
        # and triage items are excluded — counting the join table directly makes this
        # page disagree with the Sprints page, which aggregates the same way as here.
        cycle_stats = {
            r["issue_cycle__cycle_id"]: r
            for r in Issue.issue_objects.filter(
                issue_cycle__cycle_id__in=[c["id"] for c in cycle_rows],
                issue_cycle__deleted_at__isnull=True,
            )
            .values("issue_cycle__cycle_id")
            .annotate(
                total=Count("id", distinct=True),
                completed=Count("id", filter=Q(state__group="completed"), distinct=True),
            )
        }
        cycles = []
        for c in cycle_rows:
            stats = cycle_stats.get(c["id"], {})
            # In the project's timezone, not the server's — see `cycle_day`.
            start = cycle_day(c, project, "start_date")
            end = cycle_day(c, project, "end_date")
            cycles.append(
                {
                    "id": str(c["id"]),
                    "name": c["name"],
                    "start_date": start,
                    "end_date": end,
                    "total": stats.get("total", 0),
                    "completed": stats.get("completed", 0),
                    "is_active": bool(start and end and start <= today <= end),
                    "is_upcoming": bool(start and start > today),
                }
            )

        module_rows = list(
            Module.objects.filter(project_id=project_id, archived_at__isnull=True)
            .order_by("sort_order")
            .values("id", "name", "status", "start_date", "target_date")[:50]
        )
        # Same reasoning as the cycle roll-up above: aggregate the work items, not the
        # join table, so archived/draft/triage items don't inflate the Modules numbers.
        module_stats = {
            r["issue_module__module_id"]: r
            for r in Issue.issue_objects.filter(
                issue_module__module_id__in=[m["id"] for m in module_rows],
                issue_module__deleted_at__isnull=True,
            )
            .values("issue_module__module_id")
            .annotate(
                total=Count("id", distinct=True),
                completed=Count("id", filter=Q(state__group="completed"), distinct=True),
            )
        }
        modules = [
            {
                "id": str(m["id"]),
                "name": m["name"],
                "status": m["status"],
                "start_date": m["start_date"],
                "target_date": m["target_date"],
                "total": module_stats.get(m["id"], {}).get("total", 0),
                "completed": module_stats.get(m["id"], {}).get("completed", 0),
            }
            for m in module_rows
        ]

        # Same filter Plane's own project-pages endpoints apply: top-level pages only
        # (so the count matches what the Pages tab lists), and never another member's
        # private page — access=0 is public, anything else is the owner's alone.
        page_qs = ProjectPage.objects.filter(
            project_id=project_id,
            page__archived_at__isnull=True,
            page__parent__isnull=True,
        ).filter(Q(page__owned_by=request.user) | Q(page__access=0))
        recent_pages = [
            {
                "id": str(p["page_id"]),
                "name": p["page__name"] or "Untitled",
                "updated_at": p["page__updated_at"],
            }
            for p in page_qs.order_by("-page__updated_at").values(
                "page_id", "page__name", "page__updated_at"
            )[:5]
        ]

        docs = ProjectWikiDoc.objects.filter(project_id=project_id).first()
        wiki_url = (
            f"{HubProjectsEndpoint.WIKI_BASE}/{docs.workspace_id}/{docs.doc_id}"
            if docs and docs.doc_id and docs.workspace_id
            else None
        )
        links = {
            "wiki_url": wiki_url,
            # `drive_url` stays singular for the Overview's one-line link row;
            # `drive_links` is the whole set for anything that wants to list them.
            "drive_url": _drive_mirror(docs.google_drive_links if docs else None)
            or (docs.google_drive_url if docs else None)
            or None,
            "drive_links": (docs.google_drive_links if docs else []) or [],
            "chat_url": (docs.chat_url if docs else None) or None,
            "github_repo_urls": (docs.github_repo_urls if docs else []) or [],
        }

        schedule = ProjectSchedule.objects.filter(project_id=project_id).first()
        latest_status = (
            ProjectStatusUpdate.objects.filter(project_id=project_id)
            .select_related("created_by")
            .first()
        )

        total = counts.get("total") or 0
        warnings = []

        def warn(code, message, severity="warning"):
            warnings.append({"code": code, "message": message, "severity": severity})

        if not links["github_repo_urls"]:
            warn("no_github", "No GitHub repository is linked to this project.")
        if not links["wiki_url"]:
            warn("no_wiki", "No wiki page is linked - project documentation belongs in the wiki.")
        if not links["chat_url"]:
            warn("no_chat", "No chat channel is linked.", "info")
        if not (schedule and (schedule.start_date or schedule.target_date)):
            warn("no_project_dates", "This project has no planned start or end date.")
        elif schedule and schedule.target_date and schedule.target_date < today:
            warn("past_target", f"The planned end date ({schedule.target_date}) is in the past.")
        if counts.get("undated"):
            warn("undated_items", f"{counts['undated']} work item(s) have no dates.")

        # A dated item with no discipline shows up on the Finance page as
        # "unassigned" days and nowhere else, so the only place it was visible was
        # the one place you cannot fix it. Every cost and capacity figure keys on
        # the trade: days without one are work nobody can price or staff.
        roleless = (
            Issue.issue_objects.filter(project_id=project_id, start_date__isnull=False, target_date__isnull=False)
            .exclude(id__in=IssueRole.objects.filter(issue__project_id=project_id).values("issue_id"))
            .count()
        )
        if roleless:
            warn(
                "no_discipline",
                f"{roleless} dated work item(s) have no discipline - their days cannot be costed or staffed.",
            )
        if counts.get("overdue"):
            warn("overdue_items", f"{counts['overdue']} open work item(s) are past their due date.", "error")
        if unassigned:
            warn("unassigned_items", f"{unassigned} open work item(s) have no assignee.")
        # A discipline the project says it needs and nobody covers. Not derivable
        # from the roster — that only knows who is here, and the gap is about who
        # is not. A person can hold several, so this is a set difference and not a
        # head count: five disciplines and five people can still leave two open.
        unheld = _unheld_disciplines(project_id)
        if unheld:
            warn(
                "unheld_disciplines",
                f"Nobody on this project covers: {', '.join(unheld[:4])}"
                + (f" (+{len(unheld) - 4} more)" if len(unheld) > 4 else "")
                + ".",
            )
        if roles_pending:
            warn(
                "roles_pending",
                f"{roles_pending} work item(s) need a discipline nobody on the roster can "
                "be given work in - add the person to the team, or invite them to Plane.",
                "info",
            )
        if project.cycle_view and not cycles:
            warn("no_cycles", "No sprint has been created yet.", "info")
        if not total:
            warn("no_items", "This project has no work items yet.", "info")
        if not (project.description or "").strip():
            warn("no_description", "This project has no description.", "info")

        return Response(
            {
                "project": {
                    "id": str(project.id),
                    "name": project.name,
                    "identifier": project.identifier,
                    "description": project.description,
                    "logo_props": project.logo_props,
                    "cycle_view": project.cycle_view,
                    "module_view": project.module_view,
                    "issue_views_view": project.issue_views_view,
                    "page_view": project.page_view,
                },
                "schedule": {
                    "start_date": schedule.start_date if schedule else None,
                    "target_date": schedule.target_date if schedule else None,
                },
                "derived": {
                    "start_date": counts.get("derived_start"),
                    "target_date": counts.get("derived_target"),
                },
                "items": {
                    "total": total,
                    "completed": counts.get("completed", 0),
                    "started": counts.get("started", 0),
                    "unstarted": counts.get("unstarted", 0),
                    "backlog": counts.get("backlog", 0),
                    "cancelled": counts.get("cancelled", 0),
                    "undated": counts.get("undated", 0),
                    "overdue": counts.get("overdue", 0),
                    "due_week": counts.get("due_week", 0),
                    "unassigned": unassigned,
                    "roles_pending": roles_pending,
                },
                "cycles": cycles,
                "modules": modules,
                "pages": {"count": page_qs.count(), "recent": recent_pages},
                "links": links,
                # Same shape the team endpoint returns, so the Overview keeps its
                # one-round-trip promise instead of the client chasing a second call.
                "team": _team_rows(project_id),
                "status": _serialize_status(latest_status) if latest_status else None,
                "member_count": ProjectMember.objects.filter(
                    project_id=project_id, is_active=True
                ).count(),
                "warnings": warnings,
            },
            status=status.HTTP_200_OK,
        )


def _ai_base_url_is_safe(url):
    """Whether the planning assistant may be pointed at `url` with the workspace key.

    https:// anywhere; http:// only to the host itself (localhost, 127.0.0.1),
    where a developer runs a local model and nothing crosses a wire. Everything
    else — a bare hostname, ftp://, http:// to a LAN address — is refused, because
    `ai.py` sends the key in a header to whatever this says.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower()
    if not host:
        return False
    if scheme == "https":
        return True
    return scheme == "http" and host in {"localhost", "127.0.0.1"}


class WorkspaceAiSettingsEndpoint(BaseAPIView):
    """Which LLM the planning assistant uses. The key is write-only: reads report
    whether one exists and where it came from, never what it is."""

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        from .ai import DEFAULT_PROVIDER, PROVIDERS, provider_choices, resolve_config

        workspace = Workspace.objects.filter(slug=slug).first()
        if not workspace:
            return Response({"error": "Workspace not found"}, status=status.HTTP_404_NOT_FOUND)
        row = WorkspaceAiSettings.objects.filter(workspace=workspace).first()
        active = resolve_config(workspace.id) or {}
        return Response(
            {
                "configured": bool(active),
                "provider": (row.provider if row else None) or active.get("provider") or DEFAULT_PROVIDER,
                "model": (row.model if row else "") or "",
                "base_url": (row.base_url if row else "") or "",
                "has_workspace_key": bool(row and row.encrypted_api_key),
                "source": active.get("source"),
                "active_model": active.get("model"),
                "providers": provider_choices(),
                "default_provider": DEFAULT_PROVIDER,
                "provider_defaults": {k: v["model"] for k, v in PROVIDERS.items()},
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN], level="WORKSPACE")
    def put(self, request, slug):
        from .ai import PROVIDERS, resolve_config

        workspace = Workspace.objects.filter(slug=slug).first()
        if not workspace:
            return Response({"error": "Workspace not found"}, status=status.HTTP_404_NOT_FOUND)
        row, _ = WorkspaceAiSettings.objects.get_or_create(workspace=workspace)

        if "provider" in request.data:
            provider = (request.data.get("provider") or "").strip().lower()
            if provider not in PROVIDERS:
                return Response({"error": "unknown provider"}, status=status.HTTP_400_BAD_REQUEST)
            row.provider = provider
        if "model" in request.data:
            row.model = (request.data.get("model") or "").strip()
        if "base_url" in request.data:
            base_url = (request.data.get("base_url") or "").strip()
            # `ai.py` POSTs the workspace's private key to whatever is stored here.
            # Anything but TLS hands that key to every hop on the way, so a plain
            # http:// URL is refused — except the two loopback names, which never
            # leave the host and are how a developer points this at a local model.
            if base_url and not _ai_base_url_is_safe(base_url):
                return Response(
                    {
                        "error": (
                            "The base URL must start with https:// "
                            "(http:// is allowed only for localhost / 127.0.0.1)."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            row.base_url = base_url
        # "custom" has no default endpoint, so a blank base URL would let the OpenAI
        # SDK fall back to api.openai.com and post this workspace's private key there.
        # Checked on the resulting row, so clearing the URL of a custom row fails too.
        if row.provider == "custom" and not (row.base_url or "").strip():
            return Response(
                {"error": "A base URL is required for the custom (OpenAI-compatible) provider."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if "api_key" in request.data:
            # An empty string clears the key (falling back to the deploy-wide one);
            # the sentinel means "leave it alone", so the UI can save a model change
            # without asking the user to retype a secret it was never shown.
            raw = request.data.get("api_key")
            if raw != "__unchanged__":
                row.set_api_key((raw or "").strip())
        row.updated_by = request.user
        row.save()

        active = resolve_config(workspace.id) or {}
        return Response(
            {
                "configured": bool(active),
                "provider": row.provider,
                "model": row.model,
                "base_url": row.base_url,
                "has_workspace_key": bool(row.encrypted_api_key),
                "source": active.get("source"),
                "active_model": active.get("model"),
            },
            status=status.HTTP_200_OK,
        )


# The window a date entered by a human — or proposed by a model, or pushed by the
# wiki — is allowed to land in.
#
# Not decoration. Every date that reaches this fork's calendar arithmetic comes
# through here, and a single work item dated 9999-12-31 used to make the gantt and
# the budget endpoints answer 500 *permanently*: nothing in the product could
# undo it, because the endpoints that would show you the offending row were the
# ones raising. 2500 was survivable and merely cost 41 seconds a request. The
# arithmetic is bounded now, but a plan reaching past the horizon below is bad
# data whatever it costs, and refusing it at the door is where that is cheapest
# to say.
#
# The floor is 1970 rather than date.min because these are project dates, expense
# dates and rate-capture dates — not birthdays.
PLAN_DATE_FLOOR = date(1970, 1, 1)
PLAN_DATE_HORIZON_YEARS = 50


def _plan_date_ceiling():
    """The latest date this instance will accept, moving with the calendar.

    THE ONE PLACE IN THIS FILE THAT KEEPS `timezone.now()` ON PURPOSE, and the
    exception that proves the rule at the top: this is not somebody's today, it
    is a validation bound, and a bound has to give every caller the same answer.
    On `localdate()` two people either side of midnight on 31 December would
    disagree by a whole YEAR about whether a date is plantable — the same request
    accepted from Auckland and refused from London, an hour apart, for reasons
    neither could see. Fifty years of headroom does not need to be anybody's
    fifty years.
    """
    return date(timezone.now().date().year + PLAN_DATE_HORIZON_YEARS, 12, 31)


def _parse_date(value):
    """'YYYY-MM-DD' -> date, or None. Models like to append a time or a comment.

    None also means "outside the plausible window" — see PLAN_DATE_FLOOR. Every
    caller already treats None as "no date given", so a refused date lands on a
    path that exists. The one place where the difference is worth reporting is
    `ProjectUndatedGapEndpoint.post` — the bulk button that plants these — and it
    counts a refusal as a `rejected` rather than skipping the row in silence.
    """
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None
    if parsed < PLAN_DATE_FLOOR or parsed > _plan_date_ceiling():
        return None
    return parsed


class ProjectAiDraftItemEndpoint(BaseAPIView):
    """Fill in a work item from its title, and hand the result back UNSAVED.

    Nothing here writes. The client shows what came back in the create form with
    every field editable, and only the human's Save creates anything — the same
    contract the planning assistant follows when it proposes dates. A guessed
    priority or discipline written straight to the database is a field nobody ever
    re-reads, and on a plan that feeds a funder report that is worse than a blank.

    The model is given the project's real vocabulary rather than left to invent
    one: the roles below are what the roster routes work by, so a role it made up
    would match nobody and silently lose the assignment.
    """

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        title = str(request.data.get("title") or "").strip()[:255]
        if not title:
            return Response({"error": "Give it a title first"}, status=status.HTTP_400_BAD_REQUEST)

        from .ai import chat_json, resolve_config

        config = resolve_config(project.workspace_id)
        if not config:
            return Response(
                {"error": "No AI provider is configured for this workspace."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        roles = ", ".join(value for value, _ in PROJECT_ROLES)
        # Sibling titles give the model the project's register — a firmware project
        # and a field programme use the same words for different work.
        siblings = list(
            Issue.issue_objects.filter(project_id=project_id).order_by("-created_at").values_list("name", flat=True)[:15]
        )

        system = (
            "You fill in a work item for a conservation-technology engineering team "
            "(GPS and satellite wildlife trackers, thermal cameras, field deployments). "
            "Answer with a single JSON object and nothing else. Keys: "
            "description (2-4 sentences of plain prose saying what doing this involves "
            "and how somebody would know it is finished; no markdown headings), "
            f"role (exactly one of: {roles}), "
            "priority (one of: urgent, high, medium, low, none), "
            "estimate_days (integer working days, 1-30), "
            "is_milestone (true only if this is a deliverable a funder would track, "
            "such as a design review or a hardware delivery — not for ordinary work), "
            "confidence (one of: high, medium, low). "
            "Set confidence to low when the title is too vague to judge, and keep the "
            "description short rather than inventing specifics you were not given."
        )
        user = f"Project: {project.name}\nWork item title: {title}"
        if siblings:
            user += "\nOther work items in this project, for register only:\n- " + "\n- ".join(siblings)

        data, error = chat_json(config, system, user, max_tokens=800)
        if error:
            return Response({"error": error}, status=status.HTTP_502_BAD_GATEWAY)

        valid_roles = {value for value, _ in PROJECT_ROLES}
        role = str(data.get("role") or "").strip().lower()
        priority = str(data.get("priority") or "").strip().lower()
        try:
            estimate = max(1, min(30, int(data.get("estimate_days") or 0)))
        except (TypeError, ValueError):
            estimate = None

        return Response(
            {
                "description": str(data.get("description") or "")[:4000],
                # Dropped rather than coerced when the model invents one: a role the
                # roster does not know assigns the work to nobody, and a wrong-but-
                # plausible one is harder to notice than an empty field.
                "role": role if role in valid_roles else None,
                "priority": priority if priority in {"urgent", "high", "medium", "low", "none"} else None,
                "estimate_days": estimate,
                "is_milestone": bool(data.get("is_milestone")),
                "confidence": str(data.get("confidence") or "low"),
                "provider": config["provider"],
                "model": config["model"],
            },
            status=status.HTTP_200_OK,
        )


class ProjectAiPlanEndpoint(BaseAPIView):
    """Ask the model to complete a project's work items: dates, and an owner.

    Two modes. With no `issue_ids` it takes the project's undated items, which is the
    project-setup case. With `issue_ids` it takes exactly those items whether or not
    they already have dates - the motivating case being a batch just imported from
    GitHub, where the dates came across but nobody owns anything.

    It only ever *proposes*: the response is a list of suggestions with a one-line
    rationale each, which the UI shows for review. Nothing here writes to an issue -
    applying is a separate, explicit call.

    Every assignment also carries a `role` - the discipline the work needs. That is what
    makes the assistant useful at all on this instance: there are two Plane accounts and
    twenty people on the team, so on most projects there is nobody the model is allowed
    to name and an assignee-only answer would come back empty every time. The discipline
    is always answerable, it is recorded on the item, and it turns into a real assignment
    by itself the day someone holding it gets an account.
    """

    SYSTEM = (
        "You are a project scheduler for a conservation-technology engineering team. "
        "Given a project window, its work items, their likely durations, their "
        "dependencies and the people on the team, you give every item you are asked "
        "about a start date, a target date, a discipline and an owner. Rules: use ISO "
        "dates (YYYY-MM-DD); never start an item before a dependency it is blocked by "
        "has finished; keep every date inside the project window when one is given; "
        "prefer Monday-Friday for start dates; give shorter durations to small items and "
        "longer ones to items with many sub-items; never invent work items. "
        "For the owner, match the work to the discipline - firmware work to the "
        "embedded firmware engineer, a schematic or a PCB to the hardware engineer, an "
        "enclosure to the mechanical engineer, a deployment to field ops - and spread "
        "the work across the team instead of piling it on one person, taking their "
        "current load into account. Use only the P-refs listed under Team, and return "
        'assignee_ref: null when you genuinely cannot tell who should own an item. '
        "Always answer `role` as well, chosen from the Disciplines list you are given: "
        "most of this team has no account on this instance, so when no candidate fits - "
        "or nobody is assignable at all - naming the discipline the work needs is the "
        "answer, and it is what gets the item to the right person later. Return "
        "role: null only for an item that needs no particular discipline. "
        "Reply with JSON only, no prose, in exactly this shape: "
        '{"assignments":[{"ref":"T1","start_date":"YYYY-MM-DD","target_date":"YYYY-MM-DD",'
        '"assignee_ref":"P1","role":"embedded firmware","reason":"one short sentence"}],'
        '"notes":"one short paragraph"}'
    )

    # How many work items one request may describe to the model. A hard cap, so the
    # prompt (and the answer budget derived from it) stays bounded on a huge project.
    MAX_ITEMS = 300
    ROW_FIELDS = (
        "id",
        "name",
        "sequence_id",
        "start_date",
        "target_date",
        "priority",
        "parent_id",
        "state__group",
    )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        from .ai import chat_json, resolve_config

        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        config = resolve_config(project.workspace_id)
        if not config:
            return Response(
                {"error": "No AI provider is configured for this workspace."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        schedule = ProjectSchedule.objects.filter(project_id=project_id).first()
        window_start = _parse_date(request.data.get("start_date")) or (schedule.start_date if schedule else None)
        window_end = _parse_date(request.data.get("target_date")) or (schedule.target_date if schedule else None)
        try:
            raw_days = request.data.get("default_duration_days")
            default_days = max(1, min(90, int(raw_days))) if raw_days is not None else 5
        except (TypeError, ValueError):
            default_days = 5

        base = (
            Issue.issue_objects.filter(project_id=project_id, workspace__slug=slug)
            .exclude(state__group="cancelled")
            .order_by("sequence_id")
        )
        # An explicit selection wins over "whatever has no dates": the caller has just
        # imported a batch and knows which items need finishing, dated or not.
        raw_chosen = request.data.get("issue_ids")
        chosen_ids = _uuid_list(raw_chosen if isinstance(raw_chosen, list) else [])
        explicit = bool(chosen_ids)
        # The items to complete are the whole point of the request, so they claim the
        # budget first and the rest only fill what is left (as dependency context).
        # Slicing one sequence_id-ordered query instead would answer "everything is
        # already scheduled" on any project whose oldest N items happen to be dated.
        if explicit:
            target_qs = base.filter(id__in=chosen_ids)
            context_qs = base.exclude(id__in=chosen_ids)
        else:
            target_qs = base.filter(start_date__isnull=True, target_date__isnull=True)
            context_qs = base.exclude(start_date__isnull=True, target_date__isnull=True)
        target_total = target_qs.count()
        context_total = context_qs.count()
        target_rows = list(target_qs.values(*self.ROW_FIELDS)[: self.MAX_ITEMS])
        context_rows = list(context_qs.values(*self.ROW_FIELDS)[: self.MAX_ITEMS - len(target_rows)])
        # Bounded on purpose: the prompt must not grow with the size of the project.
        truncated = target_total > len(target_rows) or context_total > len(context_rows)
        rows = sorted(target_rows + context_rows, key=lambda r: r["sequence_id"])
        if not rows:
            return Response({"error": "This project has no work items."}, status=status.HTTP_400_BAD_REQUEST)
        if explicit and not target_rows:
            return Response(
                {"error": "None of the selected work items belong to this project."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        target_ids = {str(r["id"]) for r in target_rows}
        ref_of = {str(r["id"]): f"T{i + 1}" for i, r in enumerate(rows)}
        id_of = {v: k for k, v in ref_of.items()}

        relations = IssueRelation.objects.filter(
            project_id=project_id, relation_type__in=GANTT_RELATION_TYPES, deleted_at__isnull=True
        ).values("issue_id", "related_issue_id", "relation_type")
        edges = []
        for pred, succ, kind in build_edges(
            [
                {
                    "issue_id": str(r["issue_id"]),
                    "related_issue_id": str(r["related_issue_id"]),
                    "relation_type": r["relation_type"],
                }
                for r in relations
            ]
        ):
            if pred in ref_of and succ in ref_of:
                edges.append(f"{ref_of[pred]} -> {ref_of[succ]} ({kind})")

        targets = [r for r in rows if str(r["id"]) in target_ids]
        undated_count = sum(1 for r in targets if not r["start_date"] and not r["target_date"])
        # Only fires when the caller asked for "whatever has no dates". An explicit
        # selection means these items are the job, dates or no dates.
        if not explicit and not targets:
            return Response(
                {
                    "assignments": [],
                    "skipped": [],
                    "notes": "Every work item already has dates.",
                    "undated_count": 0,
                    "requested_count": 0,
                    # Undated items are selected first, so an empty set here really
                    # does mean the whole project is scheduled, cap or no cap.
                    "truncated": truncated,
                    "provider": config["provider"],
                    "model": config["model"],
                },
                status=status.HTTP_200_OK,
            )

        # Who the model may hand work to. Restricted to active project members with at
        # least MEMBER access because Plane refuses any other assignee: proposing a
        # roster entry with no Plane account would produce a plan that cannot be applied.
        candidates = _plan_candidates(project_id, _visible_projects(request, slug))
        candidate_by_ref = {c["ref"]: c for c in candidates}
        ref_by_user = {c["user_id"]: c["ref"] for c in candidates}

        # Current owners, read through IssueAssignee and never through the `assignees`
        # m2m: assignee rows are soft-deleted and the m2m join ignores the through
        # model's manager, so a removed assignee would still look like the owner.
        owners = defaultdict(list)
        for a in IssueAssignee.objects.filter(
            issue_id__in=list(ref_of.keys()), deleted_at__isnull=True
        ).values("issue_id", "assignee_id"):
            ref = ref_by_user.get(str(a["assignee_id"]))
            if ref:
                owners[str(a["issue_id"])].append(ref)

        def describe(r):
            issue_id = str(r["id"])
            ref = ref_of[issue_id]
            bits = [f'{ref}: "{r["name"][:120]}"', f"priority={r['priority']}", f"state={r['state__group']}"]
            if r["parent_id"] and str(r["parent_id"]) in ref_of:
                bits.append(f"sub-item of {ref_of[str(r['parent_id'])]}")
            if r["start_date"] or r["target_date"]:
                bits.append(f"currently scheduled {r['start_date']} -> {r['target_date']}")
            if owners.get(issue_id):
                bits.append(f"currently owned by {', '.join(sorted(owners[issue_id]))}")
            if issue_id in target_ids:
                bits.append(
                    "SELECTED - you must complete this one"
                    if explicit
                    else "NO DATES - you must schedule this one"
                )
            return " | ".join(bits)

        prompt = [
            f'Project: "{project.name}" ({project.identifier}).',
            f"Today is {timezone.localdate().isoformat()}.",
            f"Project window: {window_start or 'not set'} to {window_end or 'not set'}.",
            f"When no better signal exists, assume an item takes about {default_days} working days.",
        ]
        context = (request.data.get("context") or "").strip()
        if context:
            prompt.append(f"Extra context from the project lead: {context[:1500]}")
        prompt.append("")
        if candidates:
            prompt.append(f"Team ({len(candidates)}) - the only people you may assign work to:")
            prompt.extend(
                " | ".join(
                    [
                        f"{c['ref']}: {c['name']}",
                        f"roles: {', '.join(c['roles']) if c['roles'] else 'not recorded'}",
                        f"currently {c['assigned']} open item(s), {c['overdue']} overdue",
                    ]
                )
                for c in candidates
            )
        else:
            prompt.append(
                "Team: nobody on this project can be given work, so return assignee_ref: null "
                "for every item - and name the discipline each item needs in `role` instead, "
                "which is the answer that will actually be used."
            )
        prompt.append("")
        # Given even when the team is empty: the discipline is the part of the answer
        # that survives an instance where almost nobody has an account.
        role_vocabulary = _role_vocabulary(project_id)
        prompt.append(
            f"Disciplines ({len(role_vocabulary)}) - choose `role` from this list: "
            + ", ".join(role_vocabulary)
        )
        prompt.append("")
        prompt.append(f"Work items ({len(rows)}):")
        prompt.extend(describe(r) for r in rows)
        if edges:
            prompt.append("")
            prompt.append("Dependencies (predecessor -> successor; FS = finish-to-start, SS = start-to-start):")
            prompt.extend(edges[:200])
        prompt.append("")
        marker = "marked SELECTED" if explicit else "marked NO DATES"
        prompt.append(
            f"Return dates, a discipline and an owner ONLY for the {len(targets)} item(s) "
            f"{marker}: " + ", ".join(ref_of[str(r["id"])] for r in targets)
        )
        if explicit:
            # Say why they are in the list, so a model that sees dates already there
            # does not decide the item needs nothing and drop it from the answer.
            line = "These were chosen by hand, so plan every one of them even if it already looks scheduled."
            if undated_count < len(targets):
                line += " Where an item already has dates, replace them with your best plan for the batch as a whole."
            prompt.append(line + " Give each of them a discipline, and an owner where you can name one.")

        # The answer grows with the number of items (~60 output tokens per assignment now
        # that each carries an owner and a discipline), so a fixed budget truncates the
        # JSON — and 502s with "did not return usable JSON" — past roughly a hundred
        # items. Size it from the work being planned; len(targets) is capped by MAX_ITEMS.
        max_tokens = max(2500, min(20000, 1200 + 100 * len(targets)))
        data, error = chat_json(config, self.SYSTEM, "\n".join(prompt), max_tokens=max_tokens)
        if error:
            return Response({"error": error}, status=status.HTTP_502_BAD_GATEWAY)

        allowed = {ref_of[str(r["id"])] for r in targets}
        name_of = {str(r["id"]): r["name"] for r in rows}
        seq_of = {str(r["id"]): r["sequence_id"] for r in rows}
        proposals, skipped = [], []
        for item in data.get("assignments") or []:
            if not isinstance(item, dict):
                continue
            ref = str(item.get("ref") or "").strip()
            if ref not in allowed:
                skipped.append(ref or "?")
                continue
            start = _parse_date(item.get("start_date"))
            target = _parse_date(item.get("target_date"))
            if not start or not target or target < start:
                skipped.append(ref)
                continue
            issue_id = id_of[ref]
            # An owner the model made up is dropped rather than rejecting the whole row:
            # a good set of dates with no owner is still worth reviewing.
            owner = candidate_by_ref.get(str(item.get("assignee_ref") or "").strip())
            # The discipline is kept even when it is not one we offered - roles are free
            # text everywhere else here (see PROJECT_ROLES), and a model answering
            # "acoustics" on a project that has just hired one is right, not wrong.
            role = str(item.get("role") or "").strip()[:80] or None
            proposals.append(
                {
                    "issue_id": issue_id,
                    "name": name_of[issue_id],
                    "sequence_id": seq_of[issue_id],
                    "start_date": start.isoformat(),
                    "target_date": target.isoformat(),
                    "assignee_id": owner["user_id"] if owner else None,
                    "assignee_name": owner["name"] if owner else None,
                    "role": role,
                    "reason": str(item.get("reason") or "")[:280],
                }
            )

        notes = str(data.get("notes") or "")[:1200]
        if not candidates:
            # A silent no-op on owners would read as "the model had no opinion".
            notes = (
                "Nobody on this project can be given work yet - an owner must be an "
                "active project member with member access - so each item was given the "
                "discipline it needs instead. Those are recorded when you apply, and the "
                "work is handed over automatically as soon as somebody holding one joins "
                "the project. " + notes
            )
        if truncated:
            # Say it out loud: quietly planning a subset of a big project while
            # reporting a smaller count is how a plan goes wrong unnoticed.
            warning = (
                f"This project has more work items than one request covers, so only "
                f"{len(rows)} of them were sent to the model. "
            )
            if target_total > len(targets):
                warning += (
                    f"{len(targets)} of {target_total} item(s) were planned - "
                    "apply these, then re-run to finish the rest. "
                )
            notes = warning + notes

        return Response(
            {
                "assignments": proposals,
                "skipped": skipped,
                "notes": notes,
                # Both counts are about what was offered to the model, not what the
                # project holds — `truncated` and the notes above carry the difference.
                # `undated_count` keeps its old meaning (of these, how many had no dates)
                # so the setup flow reads the same as before.
                "undated_count": undated_count,
                "requested_count": len(targets),
                "truncated": truncated,
                "provider": config["provider"],
                "model": config["model"],
            },
            status=status.HTTP_200_OK,
        )


class ProjectApplyPlanEndpoint(BaseAPIView):
    """Write an approved set of dates - owners, and the disciplines the work needs -
    onto a project's work items.

    Deliberately dumb and explicit: it takes exactly the rows the user reviewed and
    accepted. Dates go in through a bulk .update(), same trade-off as auto-schedule -
    it skips the activity feed and webhooks, because one reflow should not generate
    eighty notifications.

    Owners are the opposite case and are noisy on purpose: an assignment nobody is told
    about is not an assignment. Each issue that gains one gets an issue_activity, which
    is what writes the feed entry, the subscriber row and the notification.

    A `roles` list on a row is the durable half of the answer: it is recorded whether or
    not anybody currently holds the discipline, and it is re-materialised at the end of
    this call - so a plan applied against a roster of two accounts is not lost work, it
    is work waiting for the person who will do it.
    """

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        from plane.bgtasks.issue_activities_task import issue_activity
        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        # Dates, disciplines and assignees, in bulk, from a proposal. Anybody may
        # ASK the assistant for a plan — the draft endpoints are ungated on
        # purpose — but writing one over the project is the lead's.
        denied = _plan_guard(request, project_id)
        if denied:
            return denied

        rows = request.data.get("issues") or []
        if not isinstance(rows, list) or not rows:
            return Response({"error": "issues is required"}, status=status.HTTP_400_BAD_REQUEST)

        valid_ids = {
            str(i)
            for i in Issue.issue_objects.filter(
                project_id=project_id, workspace__slug=slug
            ).values_list("id", flat=True)
        }

        # Every proposed owner in the batch checked in one query, against exactly the
        # rule Plane's own issue serializer applies (active project member, role >= 15).
        # Per-row queries would mean one round trip per work item for the same answer.
        wanted_assignees, touched_ids = set(), set()
        for row in rows:
            if isinstance(row, dict):
                wanted_assignees.update(_uuid_list(row.get("assignee_ids")))
                touched_ids.update(_uuid_list([row.get("issue_id")]))
        allowed_assignees = (
            _assignable_member_ids(project_id, wanted_assignees) if wanted_assignees else set()
        )
        assignees_rejected = sorted(wanted_assignees - allowed_assignees)

        # The owners the reviewed items already have, so the write below only adds what
        # is missing. Read through IssueAssignee (never the `assignees` m2m): assignee
        # rows are soft-deleted and a m2m join does not apply the through model's manager.
        current = defaultdict(set)
        if touched_ids:
            for a in IssueAssignee.objects.filter(
                issue__project_id=project_id, issue_id__in=list(touched_ids), deleted_at__isnull=True
            ).values("issue_id", "assignee_id"):
                current[str(a["issue_id"])].add(str(a["assignee_id"]))

        applied, rejected = 0, []
        new_links, gained = [], {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            issue_id = str(row.get("issue_id") or "")
            if issue_id not in valid_ids:
                rejected.append(issue_id or "?")
                continue
            start = _parse_date(row.get("start_date"))
            target = _parse_date(row.get("target_date"))
            row_assignees = _uuid_list(row.get("assignee_ids"))
            if start and target and target >= start:
                Issue.objects.filter(id=issue_id).update(start_date=start, target_date=target)
                applied += 1
            elif row.get("start_date") or row.get("target_date") or not row_assignees:
                # Dates were offered but unusable (or the row says nothing at all).
                # Report it, and still honour the owners - they are an independent fact.
                rejected.append(issue_id)

            to_add = {a for a in row_assignees if a in allowed_assignees}
            to_add -= current[issue_id]
            if not to_add:
                continue
            # Add, never replace: a human may already have picked an owner, and this
            # action is called "complete", not "overwrite".
            gained[issue_id] = to_add
            for assignee_id in sorted(to_add):
                # bulk_create bypasses save(), so the denormalised project/workspace
                # columns and the audit user have to be set here or the rows land with
                # NULLs — same construction as IssueSerializer.create upstream.
                new_links.append(
                    IssueAssignee(
                        issue_id=issue_id,
                        assignee_id=assignee_id,
                        project_id=project_id,
                        workspace_id=project.workspace_id,
                        created_by_id=request.user.id,
                    )
                )

        # The disciplines each reviewed item needs. Recorded before the owners are
        # materialised below, so an item whose role does have a holder gets pointed at
        # them in the same call the user clicked Apply in.
        #
        # ONE discipline per item — see IssueRole. This loop used to write a row per
        # entry in a plural `roles` list, which is how items ended up holding two:
        # the panel then showed one and the budget charged the other's rate, and any
        # later attempt to set the discipline 500'd on MultipleObjectsReturned. The
        # payload keeps its plural shape because the assistant proposes in the plural
        # and the reviewer edits what it proposed; only the FIRST survives the write,
        # and the response says how many items had a second one dropped so the
        # reviewer is told rather than left to notice.
        existing_roles = set()
        if touched_ids:
            existing_roles = {
                str(i)
                for i in IssueRole.objects.filter(
                    issue__project_id=project_id, issue_id__in=list(touched_ids)
                ).values_list("issue_id", flat=True)
            }
        new_roles, roles_set, roles_truncated = [], set(), 0
        for row in rows:
            if not isinstance(row, dict):
                continue
            issue_id = str(row.get("issue_id") or "")
            if issue_id not in valid_ids:
                continue
            roles = _clean_roles(row.get("roles"))
            if not roles:
                continue
            roles_set.add(issue_id)
            if len(roles) > 1:
                roles_truncated += 1
            # An item that already has one keeps it. A discipline on the record is
            # either a human's answer or one this endpoint wrote earlier, and
            # replacing it from a re-run of the assistant would silently re-price
            # the item — the rate is looked up by exactly this word.
            if issue_id in existing_roles:
                continue
            existing_roles.add(issue_id)
            # Provenance, not policy: both kinds of row arrive through this endpoint
            # (the assistant's proposal, and whatever the reviewer typed over it), and
            # only the caller knows which is which.
            source = IssueRole.AI if str(row.get("source") or "ai") == "ai" else IssueRole.MANUAL
            new_roles.append(IssueRole(issue_id=issue_id, role=roles[0], source=source))
        if new_roles:
            # Same race as the assignee write below: two reviewers applying overlapping
            # plans must not turn into a 500 on the unique index.
            IssueRole.objects.bulk_create(new_roles, batch_size=100, ignore_conflicts=True)

        if new_links:
            # ignore_conflicts covers the race with someone assigning by hand in the UI
            # between the read above and this write.
            IssueAssignee.objects.bulk_create(new_links, batch_size=100, ignore_conflicts=True)

        for issue_id, added in gained.items():
            # Writing IssueAssignee rows notifies nobody on its own; track_assignees
            # inside this task is what creates the activity, subscribes the new owner
            # and sends the notification. Dates keep their deliberate silence above.
            issue_activity.delay(
                type="issue.activity.updated",
                requested_data=json.dumps({"assignee_ids": sorted(current[issue_id] | added)}),
                actor_id=str(request.user.id),
                issue_id=str(issue_id),
                project_id=str(project_id),
                current_instance=json.dumps({"assignee_ids": sorted(current[issue_id])}),
                epoch=int(timezone.now().timestamp()),
                notification=True,
                origin=_notification_origin(request),
            )

        # Runs after both writes, so it reads the owners just added and only fires for an
        # item whose discipline points somewhere the explicit owner did not. On the usual
        # plan the model names the same person twice and this is a no-op.
        repointed = _materialise_issue_roles(
            project,
            request.user.id,
            issue_ids=roles_set,
            origin=_notification_origin(request),
        )

        return Response(
            {
                "applied": applied,
                "rejected": rejected,
                # Issues that gained at least one owner, and the proposed owners this
                # project would not accept — an empty screen deserves an explanation.
                # The two writes can touch the same item, so the union, not the sum.
                "assigned": len(set(gained.keys()) | repointed),
                "assignees_rejected": assignees_rejected,
                # Issues that now carry a discipline. Deliberately independent of
                # `assigned`: recording one when nobody holds it is the expected
                # outcome here, not a half-failure.
                "roles_set": len(roles_set),
                # Items where more than one discipline was proposed and only the
                # first was kept. A work item holds one — the rate is looked up by
                # that word and nothing records how its days would split between
                # two. Reported rather than silent: a reviewer who typed a second
                # one is entitled to know it did not land.
                "roles_truncated": roles_truncated,
            },
            status=status.HTTP_200_OK,
        )


# ---------------------------------------------------------------------------
# Project setup: from an empty project to a dated, owned, sprint-cut plan
# ---------------------------------------------------------------------------


def _capacity_from_roster(project_id):
    """{discipline: how many people hold it} — the default width of each track.

    Counts the roster, not Plane accounts: two firmware engineers who have never
    signed in still mean firmware work can run two-abreast, and that is the fact the
    schedule needs. Whether either of them can be *assigned* is a different question,
    answered by _role_holders.
    """
    counts = defaultdict(int)
    for roles in ProjectTeamMember.objects.filter(project_id=project_id).values_list("roles", flat=True):
        for role in _clean_roles(roles):
            counts[role.strip().lower()] += 1
    return dict(counts)


def _schedulable_people(project_id):
    """The roster entries Plane will accept as an assignee, with what each covers.

    The planner schedules against these rather than against disciplines, because a
    person holding two disciplines is one pair of hands: their tasks have to queue,
    not run side by side. Anyone without a usable Plane account is left out — they
    cannot be given a work item, so pretending they are available would produce a
    plan that shortens on paper and not in life.
    """
    rows = list(ProjectTeamMember.objects.filter(project_id=project_id))
    linked = [str(r.member_id) for r in rows if r.member_id]
    assignable = _assignable_member_ids(project_id, linked) if linked else set()
    if not assignable:
        return []

    names = {
        str(u.id): (u.display_name or u.first_name or u.email)
        for u in User.objects.filter(id__in=list(assignable))
    }
    people, seen = [], set()
    # Leads first, then by name — a stable order, so an equal-first tie in the
    # scheduler always resolves the same way between two runs.
    for row in sorted(rows, key=lambda r: (not r.is_lead, (r.name or "").lower())):
        user_id = str(row.member_id) if row.member_id else None
        if not user_id or user_id not in assignable or user_id in seen:
            continue
        seen.add(user_id)
        people.append(
            {
                "id": user_id,
                "name": names.get(user_id) or row.name,
                "roles": [r.strip().lower() for r in _clean_roles(row.roles)],
                # How much of a week this person gives the project, and when they
                # are away. The scheduler assumed five days and no absences for
                # everyone, which is how a plan around a three-day-a-week engineer
                # came out nearly twice as fast as it runs.
                "days_per_week": row.days_per_week,
                "leave": row.leave or [],
            }
        )
    return people


class ProjectBlueprintEndpoint(BaseAPIView):
    """The generic task catalogue the setup wizard ticks through.

    Served rather than duplicated in the frontend so the two cannot drift: the same
    list is what the planner schedules and what apply writes.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        from .blueprints import agile_catalogue, catalogue

        # Both shapes in one answer: the V for a project run as a continuous flow,
        # the iteration blocks for one run in sprints. Which the wizard shows follows
        # from the cadence the lead picks, and it asks that before the tasks.
        return Response({**catalogue(), "agile": agile_catalogue()}, status=status.HTTP_200_OK)


class ProjectSetupPlanEndpoint(BaseAPIView):
    """Turn the wizard's answers into a dated, owned, sprint-cut plan. Writes nothing.

    The split matters: **dates are computed here, never by the model**. A deterministic
    pass walks the dependency graph in topological order, counts in working days, and
    lets each discipline run as many tasks side by side as it has people — which is why
    the proposed end date moves when the lead says they have two firmware engineers
    rather than one. Ask a language model for eighty consistent dates and some of them
    will be wrong; nobody will notice which.

    The model, when one is configured, is asked the question it is actually good at:
    what does *this* project need that the generic list misses, and are these durations
    plausible. Its answer feeds back through the same scheduler.
    """

    SYSTEM = (
        "You are an engineering project manager for a conservation-technology team that "
        "builds wildlife tracking devices (GPS/satellite tags, cameras, sensors). You are "
        "given a project and the generic V-cycle task list chosen for it. Your job is to "
        "adapt it: adjust durations that are clearly wrong for this project, and add the "
        "tasks this specific project needs that a generic list cannot know about. "
        "Rules: never remove a task; never renumber or rename an existing key; keep added "
        "tasks few (at most 8) and concrete; every added task must name a role from the "
        "Disciplines list and may only depend on keys that exist. Durations are working "
        "days, between 1 and 120. "
        "Reply with JSON only, no prose, in exactly this shape: "
        '{"durations":{"hw.layout":12},"extra":[{"key":"hw.antenna","name":"Antenna tuning '
        'and range test","track":"hardware","phase":"verification","role":"hardware engineer",'
        '"days":5,"after":["hw.bringup"]}],"notes":"one short paragraph"}'
    )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        from .blueprints import (
            TASK_BY_KEY,
            assign_sprints,
            build_agile_tasks,
            build_tasks,
            compute_float,
            default_selection,
            schedule,
            split_into_sprints,
            sprints_from_agile_keys,
        )

        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        tracks = [str(t).strip() for t in (request.data.get("tracks") or []) if str(t).strip()]
        raw_keys = request.data.get("task_keys")
        keys = (
            [str(k).strip() for k in raw_keys if str(k).strip() in TASK_BY_KEY]
            if isinstance(raw_keys, list)
            else default_selection(tracks)
        )
        if not keys:
            return Response(
                {"error": "Pick at least one component, or one task."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        schedule_row = ProjectSchedule.objects.filter(project_id=project_id).first()
        start = (
            _parse_date(request.data.get("start_date"))
            or (schedule_row.start_date if schedule_row else None)
            or timezone.localdate()
        )

        def _positive(value, ceiling):
            try:
                return max(1, min(ceiling, int(value)))
            except (TypeError, ValueError):
                return None

        field_days = _positive(request.data.get("field_days"), 365)
        production_days = _positive(request.data.get("production_days"), 365)

        overrides = {}
        for key, value in (request.data.get("duration_overrides") or {}).items():
            days = _positive(value, 365)
            if days and str(key) in TASK_BY_KEY:
                overrides[str(key)] = days

        # {task key: discipline}. The lead moving a task off a discipline nobody holds
        # — take "reviewer" off the roster and the review tasks can be handed to the
        # hardware engineer instead of falling back to one anonymous pair of hands.
        # Not filtered against TASK_BY_KEY on purpose: the builders only apply an
        # override to a key they actually emit, and that covers model-proposed tasks
        # and the agile blocks too, neither of which is in the V-cycle catalogue.
        role_overrides = {}
        for key, value in (request.data.get("role_overrides") or {}).items():
            role = str(value or "").strip()[:80]
            if role:
                role_overrides[str(key)] = role

        # Roster width first, then whatever the lead typed over it. Only consulted for
        # disciplines nobody on the roster covers — where somebody is named, the
        # scheduler counts that person's calendar instead.
        capacity = _capacity_from_roster(project_id)
        for role, value in (request.data.get("capacity") or {}).items():
            seats = _positive(value, 50)
            if seats:
                capacity[str(role).strip().lower()] = seats

        # Dates a human typed on the review table, and dependencies they redrew.
        # Both outrank the generated plan; everything else reflows around them.
        pinned_dates = {}
        for key, value in (request.data.get("fixed_dates") or {}).items():
            if not isinstance(value, dict):
                continue
            begins = _parse_date(value.get("start_date"))
            ends = _parse_date(value.get("target_date"))
            if begins and ends and ends >= begins:
                pinned_dates[str(key)] = (begins, ends)

        dependency_overrides = {}
        for key, value in (request.data.get("dependencies") or {}).items():
            if isinstance(value, list):
                # A predecessor is either a bare key or {key, lag, type}. Both are
                # accepted: every stored plan uses the first, and the second is what
                # lets someone say "five days after", which the first cannot.
                links = []
                for entry in value[:20]:
                    if isinstance(entry, dict):
                        pred = str(entry.get("key") or "").strip()
                        if not pred:
                            continue
                        try:
                            lag = max(-365, min(365, int(entry.get("lag") or 0)))
                        except (TypeError, ValueError):
                            lag = 0
                        kind = "SS" if str(entry.get("type") or "").upper() == "SS" else "FS"
                        links.append({"key": pred, "lag": lag, "type": kind})
                    elif entry:
                        links.append(str(entry))
                dependency_overrides[str(key)] = links

        people = _schedulable_people(project_id)
        pinnable = {p["id"] for p in people}
        # Optional, per task: the lead naming who does this one instead of leaving it
        # to whoever holds the discipline. Anyone Plane would refuse is dropped here
        # rather than producing a plan that cannot be applied.
        pinned = {}
        for key, value in (request.data.get("assignees") or {}).items():
            user_id = str(value).strip() if value else ""
            if user_id in pinnable:
                pinned[str(key)] = user_id

        notes, provider, model_name = "", None, None
        extra, ai_durations = [], {}
        # Tasks the model added on an earlier pass, handed back so re-planning after a
        # change of owner does not spend another model call — or, worse, quietly
        # produce a different set of tasks than the one on screen.
        carried = [e for e in (request.data.get("extra_tasks") or []) if isinstance(e, dict)][:12]
        if carried:
            extra = carried
        elif request.data.get("use_ai"):
            from .ai import chat_json, resolve_config

            config = resolve_config(project.workspace_id)
            if config:
                provider, model_name = config["provider"], config["model"]
                vocabulary = _role_vocabulary(project_id)
                context = (request.data.get("context") or "").strip()[:1500]
                prompt = [
                    f'Project: "{project.name}" ({project.identifier}).',
                    f"Components: {', '.join(tracks) or 'not stated'}.",
                    f"Starts {start.isoformat()}.",
                ]
                if field_days:
                    prompt.append(f"A field mission of about {field_days} working days is planned.")
                if production_days:
                    prompt.append(f"A production run of about {production_days} working days is planned.")
                if context:
                    prompt.append(f"Extra context from the project lead: {context}")
                prompt.append("")
                prompt.append(f"Disciplines available: {', '.join(vocabulary)}")
                prompt.append("")
                prompt.append(f"Chosen tasks ({len(keys)}) — key | name | role | days:")
                prompt.extend(
                    f"{k} | {TASK_BY_KEY[k]['name']} | {TASK_BY_KEY[k]['role']} | "
                    f"{overrides.get(k, TASK_BY_KEY[k]['days'])}"
                    for k in keys
                )
                data, error = chat_json(config, self.SYSTEM, "\n".join(prompt), max_tokens=3000)
                if error:
                    # A plan without the model is still a plan — say so and carry on
                    # rather than failing the whole step.
                    notes = f"The assistant could not be reached ({error}); this is the generic plan."
                else:
                    for key, value in (data.get("durations") or {}).items():
                        days = _positive(value, 120)
                        if days and str(key) in TASK_BY_KEY:
                            ai_durations[str(key)] = days
                    extra = [e for e in (data.get("extra") or []) if isinstance(e, dict)][:8]
                    notes = str(data.get("notes") or "")[:1200]

        # The lead's own overrides outrank the model's.
        merged = {**ai_durations, **overrides}
        sprint_cfg = request.data.get("sprints") or {}
        in_sprints = str(sprint_cfg.get("mode") or "flow") == "sprints"
        sprint_length = _positive(sprint_cfg.get("length_days"), 90) or 14
        sprint_count = _positive(sprint_cfg.get("count"), 52)

        if in_sprints and str(request.data.get("method") or "agile") == "agile":
            # Sprints are not a way of slicing a V — they are a different shape of
            # work. An iteration plans, builds, tests and shows an increment, and the
            # next one starts from what that taught you.
            ceremonies = request.data.get("ceremonies")
            tasks = build_agile_tasks(
                tracks,
                sprint_count=sprint_count or 6,
                # A fortnight is ten working days; the ceremonies take their share of
                # it and the increment gets the rest.
                sprint_working_days=max(2, round(sprint_length * 5 / 7)),
                ceremonies=ceremonies if isinstance(ceremonies, list) else None,
                duration_overrides=merged,
                role_overrides=role_overrides,
                assignees=pinned,
                extra=extra,
                dependency_overrides=dependency_overrides,
            )
        else:
            tasks = build_tasks(
                keys,
                field_days=field_days,
                production_days=production_days,
                duration_overrides=merged,
                role_overrides=role_overrides,
                extra=extra,
                assignees=pinned,
                dependency_overrides=dependency_overrides,
            )
        # The plan is only as honest as the calendar it is built on: holidays,
        # part-time weeks and booked leave all move the end date, and none of them
        # were known to the scheduler before.
        #
        # `_holidays_for` NEEDS A RANGE or the statutory half of that calendar is
        # not computed at all and only the workspace's hand-entered closures come
        # back — which is how this call, alone among the four in this file, placed
        # tasks on Christmas Day. It is also the only one whose answer is WRITTEN:
        # setup-apply stores these dates on real work items, so unlike a bar drawn
        # a day wide the mistake outlives the request and has to be found by hand.
        #
        # The end of the plan is not known until `schedule` has run, so the range
        # is an UPPER BOUND rather than the answer: every task serial, at five
        # working days a week (7/5 of the worked days in calendar terms), plus a
        # year for the leave and closures that push the tail out, and never less
        # than the furthest date a human pinned. Overshooting costs eight dict
        # entries per extra year and nothing else — `holidays_for` builds a year
        # at a time and caps itself at MAX_SPAN_YEARS — while undershooting books
        # Christmas again in silence, so the bound leans long on purpose.
        #
        # Clamped against `date.max` rather than added blind: a project whose
        # stored start date is already bad data must not turn a holiday lookup
        # into the OverflowError that `test_date_bomb.py` exists to keep out.
        #
        # DEFAULT_COUNTRY because `schedule` takes ONE holiday set for the whole
        # plan and cannot hold a calendar per person — the same compromise, for
        # the same reason, as the budget's span fallback.
        serial_days = min(sum(_positive(t.get("days"), 365) or 1 for t in tasks), 20_000)
        reach = min(serial_days * 7 // 5 + 366, (date.max - start).days)
        horizon = max([start + timedelta(days=reach)] + [ends for _, ends in pinned_dates.values()])
        placed, warnings = schedule(
            tasks,
            start,
            capacity,
            people,
            pinned_dates,
            _holidays_for(slug, DEFAULT_COUNTRY, start, horizon),
        )
        end = max((v["target"] for v in placed.values()), default=start)

        # ARRIBADA: fit the plan into an optional deadline. When a target date is given and the
        # computed plan overruns it, scale every task's days to the window and reschedule, so the
        # proposed durations reflect the working days actually available between start and end —
        # never below one day. Pinned tasks keep their fixed dates (schedule honours them), so
        # scaling their days is a no-op. Absent a target, nothing changes.
        from .scheduling import weekdays_between as _weekdays_between

        target = _parse_date(request.data.get("target_date"))
        if target and target >= start:
            available = _weekdays_between(start, target)
            planned = _weekdays_between(start, end)
            if available >= 1 and planned > available:
                factor = available / planned
                for _t in tasks:
                    _t["days"] = max(1, round((_positive(_t.get("days"), 365) or 1) * factor))
                placed, warnings = schedule(
                    tasks,
                    start,
                    capacity,
                    people,
                    pinned_dates,
                    _holidays_for(slug, DEFAULT_COUNTRY, start, horizon),
                )
                end = max((v["target"] for v in placed.values()), default=start)

        # How much each task can slip. Derived from the dates that were just placed,
        # so it can never disagree with them — which a separate critical-path
        # endpoint computed from the database eventually would.
        slack = compute_float(tasks, placed, end)

        sprints = []
        sprint_of = {}
        if in_sprints:
            # Agile blocks carry their sprint in the key, so read it rather than
            # re-derive it from dates: the calendar split turned six sprints into
            # twenty cycles the moment contention stretched an increment.
            agile_membership, agile_sprints = sprints_from_agile_keys(placed)
            if agile_membership:
                sprint_of, sprints = agile_membership, agile_sprints
            else:
                # Continuous-flow work has no block structure to read, so the
                # fixed-length split is still the only available answer there.
                sprints = split_into_sprints(start, end, length_days=sprint_length, count=sprint_count)
                sprint_of = assign_sprints(placed, sprints)

        # Owners now come out of the schedule itself — it is what decided which of
        # several holders each task went to, and it is the only thing that knows
        # somebody covering two disciplines could not be in both places at once.
        names = {p["id"]: p["name"] for p in people}
        counts = _capacity_from_roster(project_id)
        missing = sorted(
            {
                t["role"]
                for t in tasks
                if t.get("role") and not counts.get(t["role"].strip().lower())
            }
        )

        rows = []
        for task in tasks:
            dates = placed[task["key"]]
            owner = dates.get("assignee_id")
            rows.append(
                {
                    **task,
                    "start_date": dates["start"].isoformat(),
                    "target_date": dates["target"].isoformat(),
                    "assignee_id": owner,
                    "assignee_name": names.get(owner) if owner else None,
                    "pinned": task["key"] in pinned,
                    "date_pinned": task["key"] in pinned_dates,
                    "sprint": sprint_of.get(task["key"]),
                    # Working days of slack. `free` moves nothing else; `total` holds
                    # the delivery date but shifts what comes after. Zero total float
                    # is the definition of the critical path.
                    "free_float": slack.get(task["key"], {}).get("free"),
                    "total_float": slack.get(task["key"], {}).get("total"),
                    "critical": slack.get(task["key"], {}).get("critical", False),
                }
            )
        rows.sort(key=lambda r: (r["start_date"], r["target_date"], r["key"]))

        return Response(
            {
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "tasks": rows,
                "sprints": [
                    {
                        "index": s["index"],
                        "name": s["name"],
                        "start_date": s["start"].isoformat(),
                        "end_date": s["end"].isoformat(),
                        "task_count": sum(1 for k in sprint_of.values() if k == s["index"]),
                    }
                    for s in sprints
                ],
                # The chain with no slack at all: lose a day on any of these and the
                # end date moves. Sent as a count so the plan step can say it in one
                # line rather than making the lead scan a column.
                "critical_count": sum(1 for v in slack.values() if v.get("critical")),
                "capacity": capacity,
                "role_counts": counts,
                # Who the lead may name on a task. Sent back so the review table can
                # offer exactly the people Plane would accept, and no one else.
                "people": people,
                # The disciplines this plan needs and nobody on the roster holds. Not an
                # error: the requirement is recorded on the item either way, and the work
                # is handed over the day somebody picks the discipline up.
                "missing_roles": missing,
                "warnings": warnings,
                "notes": notes,
                "provider": provider,
                "model": model_name,
            },
            status=status.HTTP_200_OK,
        )


class ProjectAiDraftEndpoint(BaseAPIView):
    """Fill in a work item from the one line somebody typed into the title box.

    Creating a task by hand means writing a title, then a description, then guessing
    a duration, then picking a discipline, then finding whoever covers it — and most
    people stop after the title. This answers the rest from the title plus what the
    project already knows: its window, the disciplines its roster holds, and how the
    existing items are written.

    It proposes. Nothing is written, and every field lands in a form the person can
    still edit before saving — which is the only reason it is safe to be wrong.
    """

    SYSTEM = (
        "You help an engineer finish writing a work item for a conservation-technology "
        "team that builds wildlife tracking devices (GPS/satellite tags, cameras, "
        "sensors). Given a short title, write the item out. Rules: the description is "
        "two or three sentences of plain HTML (<p> only) saying what has to be done and "
        "what done looks like — no headings, no lists, no restating the title. Estimate "
        "the working days honestly; most items are 1 to 10. Choose the discipline from "
        "the Disciplines list you are given, and only from it. Reply with JSON only, no "
        "prose, in exactly this shape: "
        '{"description_html":"<p>...</p>","role":"embedded firmware","days":5,'
        '"reason":"one short sentence"}'
    )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        from .ai import chat_json, resolve_config
        from .blueprints import add_working_days, next_working_day

        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        title = (request.data.get("title") or "").strip()
        if len(title) < 3:
            return Response(
                {"error": "Give the item a title first — that is what this works from."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        config = resolve_config(project.workspace_id)
        if not config:
            return Response(
                {"error": "No AI provider is configured for this workspace."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        vocabulary = _role_vocabulary(project_id)
        schedule = ProjectSchedule.objects.filter(project_id=project_id).first()

        # A handful of existing titles so the draft matches how this project writes,
        # rather than how a language model writes. Cheap, and it is what makes the
        # output feel like it belongs.
        samples = list(
            Issue.issue_objects.filter(project_id=project_id)
            .order_by("-created_at")
            .values_list("name", flat=True)[:8]
        )

        prompt = [
            f'Project: "{project.name}" ({project.identifier}).',
            f"Title the engineer typed: {title[:300]}",
        ]
        context = (request.data.get("context") or "").strip()
        if context:
            prompt.append(f"Extra context: {context[:1000]}")
        if schedule and (schedule.start_date or schedule.target_date):
            prompt.append(f"Project window: {schedule.start_date} to {schedule.target_date}.")
        if samples:
            prompt.append("")
            prompt.append("How work items are named on this project:")
            prompt.extend(f"- {name[:120]}" for name in samples)
        prompt.append("")
        prompt.append(f"Disciplines — choose `role` from this list: {', '.join(vocabulary)}")

        data, error = chat_json(config, self.SYSTEM, "\n".join(prompt), max_tokens=900)
        if error:
            return Response({"error": error}, status=status.HTTP_502_BAD_GATEWAY)

        try:
            days = max(1, min(120, int(data.get("days") or 5)))
        except (TypeError, ValueError):
            days = 5

        # Dates are computed, not asked for — the same rule as the planner. The model
        # estimates an effort; turning that into a window is arithmetic.
        start = next_working_day(timezone.localdate())
        if schedule and schedule.start_date and schedule.start_date > start:
            start = next_working_day(schedule.start_date)
        target = add_working_days(start, days)

        role = str(data.get("role") or "").strip()[:80] or None
        # Whoever holds the discipline, if anyone does. Same resolution the planner
        # uses, so a draft and a plan never disagree about who owns what.
        owner = _role_holders(project_id).get(role.lower()) if role else None
        owner_name = None
        if owner:
            user = User.objects.filter(id=owner).first()
            owner_name = (user.display_name or user.first_name or user.email) if user else None

        description = str(data.get("description_html") or "").strip()[:4000]
        return Response(
            {
                "description_html": description or None,
                "role": role,
                "days": days,
                "start_date": start.isoformat(),
                "target_date": target.isoformat(),
                "assignee_id": owner,
                "assignee_name": owner_name,
                "reason": str(data.get("reason") or "")[:280],
                "provider": config["provider"],
                "model": config["model"],
            },
            status=status.HTTP_200_OK,
        )


class ProjectCleanEndpoint(BaseAPIView):
    """Empty a project, one category at a time.

    Setting a project up is now a five-minute job, which makes getting it wrong
    cheap — but only if starting over is cheap too. Without this, a lead who ran the
    wizard with the wrong components had forty work items to delete by hand.

    Work items, cycles and modules are **soft**-deleted the way Plane's own delete
    does, so a mistake is recoverable from the database rather than gone. The
    fork's own rows (disciplines, the roster, the baseline, the schedule) have no
    soft-delete and are removed outright — they are small and re-derivable.

    Nothing happens without `confirm` matching the project identifier: a modal that
    deletes on a single click is one people delete a project with.
    """

    CATEGORIES = ["work_items", "cycles", "modules", "roles", "team", "schedule", "links"]

    @allow_permission(allowed_roles=[ROLE.ADMIN], level="PROJECT")
    def post(self, request, slug, project_id):
        from plane.db.models import Cycle, CycleIssue, Module, ModuleIssue

        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        # Deletes the plan wholesale — items, relations, disciplines, sprints and
        # modules. The typed confirmation stops an accident; this stops the person.
        denied = _plan_guard(request, project_id)
        if denied:
            return denied

        confirm = str(request.data.get("confirm") or "").strip()
        if confirm.upper() != (project.identifier or "").upper():
            return Response(
                {"error": f"Type the project identifier ({project.identifier}) to confirm."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        wanted = {c for c in self.CATEGORIES if request.data.get(c)}
        if not wanted:
            return Response({"error": "Nothing selected."}, status=status.HTTP_400_BAD_REQUEST)

        now = timezone.now()
        removed = {}
        with transaction.atomic():
            if "work_items" in wanted:
                issue_ids = list(
                    Issue.issue_objects.filter(project_id=project_id).values_list("id", flat=True)
                )
                # The links first: a soft-deleted issue still has hard rows pointing at
                # it, and a dangling relation would draw an arrow to nothing on the gantt.
                IssueRelation.objects.filter(
                    Q(issue_id__in=issue_ids) | Q(related_issue_id__in=issue_ids)
                ).delete()
                IssueAssignee.objects.filter(issue_id__in=issue_ids).delete()
                IssueRole.objects.filter(issue_id__in=issue_ids).delete()
                CycleIssue.objects.filter(issue_id__in=issue_ids).delete()
                ModuleIssue.objects.filter(issue_id__in=issue_ids).delete()
                IssueBaseline.objects.filter(issue_id__in=issue_ids).delete()
                removed["work_items"] = Issue.objects.filter(id__in=issue_ids).update(deleted_at=now)
            else:
                # Cleaning cycles or modules without cleaning the work items must not
                # leave the items pointing at something that no longer exists.
                if "cycles" in wanted:
                    CycleIssue.objects.filter(project_id=project_id).delete()
                if "modules" in wanted:
                    ModuleIssue.objects.filter(project_id=project_id).delete()
                if "roles" in wanted:
                    removed["roles"] = IssueRole.objects.filter(issue__project_id=project_id).delete()[0]

            if "cycles" in wanted:
                removed["cycles"] = Cycle.objects.filter(project_id=project_id, deleted_at__isnull=True).update(
                    deleted_at=now
                )
            if "modules" in wanted:
                removed["modules"] = Module.objects.filter(project_id=project_id, deleted_at__isnull=True).update(
                    deleted_at=now
                )
            if "roles" in wanted and "roles" not in removed:
                removed["roles"] = IssueRole.objects.filter(issue__project_id=project_id).delete()[0]
            if "team" in wanted:
                removed["team"] = ProjectTeamMember.objects.filter(project_id=project_id).delete()[0]
            if "schedule" in wanted:
                removed["schedule"] = ProjectSchedule.objects.filter(project_id=project_id).delete()[0]
            if "links" in wanted:
                removed["links"] = ProjectWikiDoc.objects.filter(project_id=project_id).delete()[0]

        return Response({"removed": removed}, status=status.HTTP_200_OK)


class ProjectSetupApplyEndpoint(BaseAPIView):
    """Write an approved plan into the project: work items, dependencies, disciplines,
    owners, modules per component and cycles per sprint.

    Re-runnable on purpose. A task whose name already exists in the project is skipped
    rather than duplicated, so a double click — or a lead running the wizard again after
    adding a track — extends the plan instead of doubling it.

    Owners are not written directly: the discipline goes on the item and
    _materialise_issue_roles resolves it, which is also what fires the activity, the
    subscription and the notification. An assignment nobody is told about is not one.
    """

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        from plane.bgtasks.issue_activities_task import issue_activity
        from plane.db.models import Cycle, CycleIssue, Module, ModuleIssue
        from plane.utils.timezone_converter import convert_to_utc
        from .blueprints import TRACKS

        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        # Creates dated work items, relations, efforts, sprints and modules in one
        # request — every category the setting names, at once.
        denied = _plan_guard(request, project_id)
        if denied:
            return denied

        rows = [r for r in (request.data.get("tasks") or []) if isinstance(r, dict)]
        if not rows:
            return Response({"error": "Nothing to apply."}, status=status.HTTP_400_BAD_REQUEST)
        if len(rows) > 400:
            return Response(
                {"error": "That is more work items than one plan should create at once."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        state = (
            State.objects.filter(project_id=project_id, default=True).first()
            or State.objects.filter(project_id=project_id, group="backlog").order_by("sequence").first()
            or State.objects.filter(project_id=project_id).order_by("sequence").first()
        )
        if not state:
            return Response(
                {"error": "This project has no states to create work items in."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        existing = {
            name.strip().lower()
            for name in Issue.issue_objects.filter(project_id=project_id).values_list("name", flat=True)
        }
        track_labels = {t["key"]: t["label"] for t in TRACKS}
        track_labels["pm"] = "Project management"

        assignable_ids = _assignable_member_ids(project_id)
        created, skipped = {}, []
        issue_track, issue_role, issue_sprint, issue_owner = {}, {}, {}, {}
        issue_effort = {}
        with transaction.atomic():
            for row in rows:
                name = str(row.get("name") or "").strip()[:255]
                key = str(row.get("key") or "").strip()[:60]
                if not name or not key:
                    continue
                if name.lower() in existing:
                    skipped.append(name)
                    continue
                existing.add(name.lower())
                issue = Issue.objects.create(
                    name=name,
                    state=state,
                    start_date=_parse_date(row.get("start_date")),
                    target_date=_parse_date(row.get("target_date")),
                    project=project,
                    workspace_id=project.workspace_id,
                    created_by=request.user,
                )
                created[key] = issue
                issue_track[key] = str(row.get("track") or "pm")
                role = str(row.get("role") or "").strip()[:80]
                if role:
                    issue_role[key] = role
                # The estimate the plan was built from. It was on the wire all along
                # (`TPlannedTask.days`) and this endpoint dropped it, which is how a
                # wizard-built project came out over-costed.
                #
                # The budget prefers a recorded effort and falls back to the calendar
                # span. Nothing wrote an effort here, so every wizard task fell through
                # to the span — and the span is not the effort: `_stretch_for_part_time`
                # widens a task for whoever is part-time, so three days of work for a
                # three-day-a-week engineer is a five-day bar. Charged as person-days
                # that is 67% too much, and 150% at one day a week. Somebody working
                # Mondays does not cost five times somebody working Mondays to Fridays.
                try:
                    effort = round(float(row.get("days") or 0), 1)
                except (TypeError, ValueError):
                    effort = 0.0
                if 0 < effort <= 999:
                    issue_effort[key] = effort
                # The plan already worked out who does this one — honouring it here is
                # what makes naming somebody in the wizard mean anything. Anyone Plane
                # would refuse is dropped, and the discipline still carries the item.
                owner = str(row.get("assignee_id") or "").strip()
                if owner in assignable_ids:
                    issue_owner[key] = owner
                sprint = row.get("sprint")
                if isinstance(sprint, int):
                    issue_sprint[key] = sprint

            # Dependencies. blocked_by reads (issue = the one that waits,
            # related_issue = the one it waits on) — see _EDGE in scheduling.py.
            links = []
            for row in rows:
                key = str(row.get("key") or "").strip()
                successor = created.get(key)
                if not successor:
                    continue
                for pred_key in row.get("after") or []:
                    predecessor = created.get(str(pred_key))
                    if predecessor and predecessor.id != successor.id:
                        links.append(
                            IssueRelation(
                                issue=successor,
                                related_issue=predecessor,
                                relation_type="blocked_by",
                                project=project,
                                workspace_id=project.workspace_id,
                                created_by=request.user,
                            )
                        )
            if links:
                IssueRelation.objects.bulk_create(links, batch_size=100, ignore_conflicts=True)

            if issue_role:
                IssueRole.objects.bulk_create(
                    [
                        IssueRole(issue_id=created[key].id, role=role, source=IssueRole.AI)
                        for key, role in issue_role.items()
                    ],
                    batch_size=100,
                    ignore_conflicts=True,
                )

            if issue_effort:
                # Written beside the dates so the budget costs the WORK rather than
                # the bar. See the comment where these are collected.
                IssueEffort.objects.bulk_create(
                    [
                        IssueEffort(issue_id=created[key].id, days=days, updated_by=request.user)
                        for key, days in issue_effort.items()
                    ],
                    batch_size=100,
                    ignore_conflicts=True,
                )

            # One module per component, so the Overview's progress bars line up with the
            # way the work was actually chosen.
            modules_created = 0
            if request.data.get("create_modules") and created:
                by_track = defaultdict(list)
                for key, issue in created.items():
                    by_track[issue_track.get(key, "pm")].append(issue)
                for track, issues in by_track.items():
                    label = track_labels.get(track, track.title())
                    module = Module.objects.filter(project_id=project_id, name=label).first()
                    if not module:
                        starts = [i.start_date for i in issues if i.start_date]
                        targets = [i.target_date for i in issues if i.target_date]
                        module = Module.objects.create(
                            name=label,
                            project=project,
                            workspace_id=project.workspace_id,
                            start_date=min(starts) if starts else None,
                            target_date=max(targets) if targets else None,
                            created_by=request.user,
                        )
                        modules_created += 1
                    ModuleIssue.objects.bulk_create(
                        [
                            ModuleIssue(
                                module=module,
                                issue=issue,
                                project=project,
                                workspace_id=project.workspace_id,
                                created_by=request.user,
                            )
                            for issue in issues
                        ],
                        batch_size=100,
                        ignore_conflicts=True,
                    )

            cycles_created = 0
            sprint_rows = [s for s in (request.data.get("sprints") or []) if isinstance(s, dict)][:52]
            if sprint_rows and issue_sprint:
                cycle_by_index = {}
                for sprint in sprint_rows:
                    index = sprint.get("index")
                    start = _parse_date(sprint.get("start_date"))
                    end = _parse_date(sprint.get("end_date"))
                    if not isinstance(index, int) or not start or not end:
                        continue
                    name = str(sprint.get("name") or f"Sprint {index}").strip()[:255]
                    cycle = Cycle.objects.filter(project_id=project_id, name=name).first()
                    if not cycle:
                        # Cycle stores instants where everything else here stores
                        # days, and the instant has to be the PROJECT's midnight.
                        # `timezone.make_aware` reads the active zone, which
                        # `TimezoneMixin` set to the CALLER's; upstream's own cycle
                        # create goes through `convert_to_utc` with the project's
                        # zone, and `cycle_day` reads the stored instant back in
                        # that same zone. Built the other way, a London project
                        # set up by a UTC user in summer had its sprint end a day
                        # late on the Overview and Finance tables — one sprint,
                        # two end dates, and the wrong one in the cost annex.
                        cycle = Cycle.objects.create(
                            name=name,
                            project=project,
                            workspace_id=project.workspace_id,
                            owned_by=request.user,
                            start_date=convert_to_utc(
                                date=str(start), project_id=project_id, is_start_date=True
                            ),
                            end_date=convert_to_utc(date=str(end), project_id=project_id),
                            created_by=request.user,
                        )
                        cycles_created += 1
                    cycle_by_index[index] = cycle
                CycleIssue.objects.bulk_create(
                    [
                        CycleIssue(
                            cycle=cycle_by_index[index],
                            issue=created[key],
                            project=project,
                            workspace_id=project.workspace_id,
                            created_by=request.user,
                        )
                        for key, index in issue_sprint.items()
                        if index in cycle_by_index and key in created
                    ],
                    batch_size=100,
                    ignore_conflicts=True,
                )

            if issue_owner:
                IssueAssignee.objects.bulk_create(
                    [
                        # bulk_create bypasses save(), so the denormalised columns have
                        # to be set here or the rows land with NULLs.
                        IssueAssignee(
                            issue_id=created[key].id,
                            assignee_id=owner,
                            project_id=project.id,
                            workspace_id=project.workspace_id,
                            created_by_id=request.user.id,
                        )
                        for key, owner in issue_owner.items()
                        if key in created
                    ],
                    batch_size=100,
                    ignore_conflicts=True,
                )

            # The window the gantt and the Overview draw against.
            if request.data.get("set_project_window") and created:
                starts = [i.start_date for i in created.values() if i.start_date]
                targets = [i.target_date for i in created.values() if i.target_date]
                if starts and targets:
                    ProjectSchedule.objects.update_or_create(
                        project_id=project_id,
                        defaults={"start_date": min(starts), "target_date": max(targets)},
                    )

        # Writing the assignee row notifies nobody on its own — this is what creates
        # the activity, subscribes the new owner and sends the mail. Outside the
        # transaction, because a slow mail server must not hold a lock over the plan.
        origin = _notification_origin(request)
        for key, owner in issue_owner.items():
            if key not in created:
                continue
            issue_activity.delay(
                type="issue.activity.updated",
                requested_data=json.dumps({"assignee_ids": [owner]}),
                actor_id=str(request.user.id),
                issue_id=str(created[key].id),
                project_id=str(project.id),
                current_instance=json.dumps({"assignee_ids": []}),
                epoch=int(timezone.now().timestamp()),
                notification=True,
                origin=origin,
            )

        # Anything the plan could not name an owner for is still carrying its
        # discipline; this hands those over to whoever holds it.
        by_role = _materialise_issue_roles(
            project,
            request.user.id,
            issue_ids=[i.id for i in created.values()],
            origin=origin,
        )
        # One number for "got an owner", however they got one.
        assigned = len({str(created[k].id) for k in issue_owner if k in created} | by_role)

        return Response(
            {
                "created": len(created),
                "skipped": skipped,
                "relations": len(links),
                "roles_set": len(issue_role),
                "assigned": assigned,
                "modules_created": modules_created,
                "cycles_created": cycles_created,
            },
            status=status.HTTP_201_CREATED,
        )


# ---------------------------------------------------------------------------
# Cost: what a plan is worth in money, not only in days
# ---------------------------------------------------------------------------


def _holidays_for(slug, country=None, start=None, end=None):
    """Dates this person does not work. Read once per plan, not per task.

    Two sources, deliberately kept apart:

    * WorkspaceNonWorkingDay — the organisation's own closures, entered by hand.
      Those are decisions rather than law, they differ from one year to the next,
      and they apply to everybody.
    * the statutory holidays of the person's country, computed. The 14th of July
      is not a British engineer's day off and Boxing Day is not a French one's,
      so a single workspace calendar is wrong for a team that spans both.

    `country` empty or unknown falls back to GB, the workspace default. A range is
    needed to compute the statutory half; without one only the hand-entered days
    come back, which is exactly what this function returned before.
    """
    days = {
        row.date
        for row in WorkspaceNonWorkingDay.objects.filter(workspace__slug=slug).only("date")
    }
    if start and end:
        days |= set(holidays_for(country or DEFAULT_COUNTRY, start, end))
    return days


def _finite_number(value, lo, hi):
    """`value` as a float, clamped into [lo, hi]. ValueError on NaN or infinity.

    `max(0, min(10**9, float("nan")))` is 10**9: every comparison against NaN is
    False, so `min` keeps its first argument and `max` keeps the cap. A body
    carrying `"amount": "nan"` therefore became a billion-unit expense line, and
    `"inf"` the same. Both are refused here, through the `ValueError` the
    callers' existing 400 branches already catch for text.
    """
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("not a finite number")
    return max(lo, min(hi, number))


def _percent(numerator, denominator):
    """`numerator` as a whole-number share of `denominator`, half rounded UP.

    Python's `round()` is banker's rounding — `round(12.5) == 12` and
    `round(13.5) == 14` — which is the right choice for a column of figures that
    must not drift and the wrong one for a percentage a funder reads once: 12.5%
    committed is "13%" to every human and every spreadsheet, and the two were
    disagreeing. None when there is nothing to divide by.
    """
    if not denominator:
        return None
    return int(math.floor(100.0 * numerator / denominator + 0.5))


def _rate_map(slug):
    """{discipline: {hourly, hours_per_day, currency}} for a workspace."""
    return {
        row.role.strip().lower(): {
            "hourly_rate": float(row.hourly_rate),
            "hours_per_day": float(row.hours_per_day) or 7.0,
            "currency": row.currency,
        }
        for row in WorkspaceRoleRate.objects.filter(workspace__slug=slug)
    }


def _costed_issues(project_id):
    """Work items whose cost belongs in this project's budget.

    NOT `Issue.issue_objects`, which is the manager every planning surface uses and
    the wrong one here. It excludes archived items and items in archived projects —
    correct for a board, a capacity bar or a timeline, all of which answer questions
    about work still to come, and wrong for money.

    `bgtasks/issue_automation_task.py` archives completed items automatically once a
    project sets `archive_in`. So committed labour DECREASED over time: work that was
    finished — and therefore actually paid for — aged off the budget, `remaining` grew
    back, and a funder report understated the cost of the project by exactly the work
    it had delivered. Expenses are queried by `project_id` and stay forever, so the
    two halves drifted apart with nothing on screen to say why.

    The neighbouring axis already decided this the right way round and says so out
    loud: `_cost_by_cycle` keeps archived SPRINTS, and the Finance page labels them
    "Its cost is kept — money it consumed was still spent." An item is the same fact
    at a smaller grain.

    What is still excluded, and why each one is not money:

    * soft-deleted — `Issue.objects` is a SoftDeletionManager; a deleted item is not
      a thing that happened;
    * triage — not yet accepted into the project, so nobody has agreed to do it;
    * drafts — a half-typed item nobody has posted.
    """
    return (
        Issue.objects.filter(project_id=project_id)
        .exclude(state__group="triage")
        .exclude(is_draft=True)
    )


def _labour_cost(tasks, rates):
    """Cost of the human time in a task list, grouped by discipline.

    Days x hours-per-day x hourly rate. Deliberately from the *plan* rather than
    from anything recorded afterwards: this is an estimate, and the honest thing
    is that it moves whenever the plan moves.

    Currencies are kept apart rather than summed. A subcontractor billed in
    dollars beside a salaried engineer costed in euros has no meaningful total,
    and inventing one would be worse than showing two numbers.
    """
    by_role = {}
    for task in tasks:
        role = (task.get("role") or "").strip().lower()
        if not role:
            # Counted, not dropped. The days are known; only the discipline is
            # missing, and skipping the row entirely made a project whose tasks
            # carry no role report NOTHING — no days, no cost, an empty panel
            # that reads as "this feature is broken" rather than "nobody has said
            # who does this work".
            #
            # The same reasoning as the no-rate branch below, which already keeps
            # the days so the gap is visible. Doing it for one and not the other
            # was the inconsistency.
            role = "unassigned"
        rate = rates.get(role)
        # Fractional and floored at zero, not int(...) with a minimum of one.
        # The old form existed when the input was a calendar span, which is always
        # a whole day or more; now that a recorded effort feeds this, half a day
        # has to stay half a day — int() would truncate 2.5 to 2, and the minimum
        # would bill a fifteen-minute errand as a full day.
        days = max(0.0, float(task.get("days") or 0))
        entry = by_role.setdefault(
            role,
            {"role": role, "days": 0, "hours": 0.0, "cost": 0.0, "currency": None, "rated": False},
        )
        entry["days"] += days
        if not rate:
            # No rate recorded: the days still count, so the gap is visible rather
            # than the discipline silently vanishing from the estimate.
            continue
        hours = days * rate["hours_per_day"]
        entry["hours"] += hours
        entry["cost"] += hours * rate["hourly_rate"]
        entry["currency"] = rate["currency"]
        entry["rated"] = True

    for row in by_role.values():
        row["days"] = round(row["days"], 2)
        row["hours"] = round(row["hours"], 2)
    rows = sorted(by_role.values(), key=lambda r: (-r["cost"], r["role"]))
    totals = {}
    for row in rows:
        if not row["rated"]:
            continue
        totals[row["currency"]] = totals.get(row["currency"], 0.0) + row["cost"]
    return {
        "by_role": rows,
        "totals": [{"currency": c, "amount": round(v, 2)} for c, v in sorted(totals.items())],
        "unrated_roles": sorted(r["role"] for r in rows if not r["rated"]),
    }


class WorkspaceCalendarEndpoint(BaseAPIView):
    """The days nobody works. Workspace-wide: a holiday is a fact about the
    calendar, not about a project."""

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        rows = WorkspaceNonWorkingDay.objects.filter(workspace__slug=slug)
        # The statutory holidays alongside the hand-entered closures, so a chart can
        # draw both. Two years forward and one back covers every timeline anyone
        # scrolls to; computing more would be arithmetic nobody reads.
        #
        # `country` lets a caller ask for the other one — the two genuinely differ,
        # which is why this is a parameter rather than a workspace-wide answer.
        today = timezone.localdate()
        wanted = (request.query_params.get("country") or DEFAULT_COUNTRY).upper()
        # WHOLE YEARS, never `today.replace(year=…)`.
        #
        # 29 February has no counterpart in a common year, so
        # `date(2028, 2, 29).replace(year=2027)` raises ValueError — not a wrong
        # answer, a 500 on the workspace calendar for the whole of 29 February
        # 2028, and again in 2032, and so on for as long as this line survives.
        # It is the same shape of defect as the date bomb: arithmetic that is
        # correct on 1,460 days out of 1,461.
        #
        # Whole years rather than a leap-safe shift because `holidays_for` builds
        # calendars a YEAR at a time and then trims to the range: January-to-
        # December bounds are the shape it already has, and the couple of extra
        # days this returns at each end are days the chart is happy to draw. A
        # `try/except ValueError` around a `replace` would have preserved the
        # exact old window and left the next person to rediscover why it is there.
        statutory = holidays_for(wanted, date(today.year - 1, 1, 1), date(today.year + 2, 12, 31))
        return Response(
            {
                "days": [{"id": str(r.id), "date": r.date.isoformat(), "name": r.name} for r in rows],
                "country": wanted,
                "countries": COUNTRIES,
                "statutory": [
                    {"date": day.isoformat(), "name": name} for day, name in sorted(statutory.items())
                ],
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def post(self, request, slug):
        workspace = Workspace.objects.filter(slug=slug).first()
        if not workspace:
            return Response({"error": "Workspace not found"}, status=status.HTTP_404_NOT_FOUND)
        day = _parse_date(request.data.get("date"))
        if not day:
            return Response({"error": "A valid date is required"}, status=status.HTTP_400_BAD_REQUEST)
        row, _created = WorkspaceNonWorkingDay.objects.update_or_create(
            workspace=workspace,
            date=day,
            defaults={"name": str(request.data.get("name") or "")[:120]},
        )
        return Response({"id": str(row.id), "date": row.date.isoformat(), "name": row.name}, status=status.HTTP_200_OK)

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def delete(self, request, slug):
        day = _parse_date(request.query_params.get("date"))
        if not day:
            return Response({"error": "A valid date is required"}, status=status.HTTP_400_BAD_REQUEST)
        WorkspaceNonWorkingDay.objects.filter(workspace__slug=slug, date=day).delete()
        return Response({"deleted": True}, status=status.HTTP_200_OK)


class WorkspaceRoleRatesEndpoint(BaseAPIView):
    """What an hour of each discipline costs. Reading takes a member — a rate is a
    commercial fact, and MONEY_ROLES says who is entitled to one; writing is
    admin-only on top of that.

    The one money endpoint that stays at level="WORKSPACE" on purpose. A rate card
    has no project dimension — there is no project in the URL to scope it to, and
    it would be the same card whichever one you named. So the workspace role IS
    the right question here: a workspace GUEST is the funder or partner this rule
    exists for and is refused, and a workspace MEMBER is somebody who works here
    and bills against these figures, whatever their role on any one project.
    """

    @allow_permission(allowed_roles=MONEY_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        rows = WorkspaceRoleRate.objects.filter(workspace__slug=slug)
        return Response(
            {
                "rates": [
                    {
                        "role": r.role,
                        "hourly_rate": float(r.hourly_rate),
                        "hours_per_day": float(r.hours_per_day),
                        "currency": r.currency,
                    }
                    for r in rows
                ],
                # The vocabulary a rate can attach to, so the UI offers the
                # disciplines that exist rather than a free-text box. Same
                # {value,label} shape ProjectTeamEndpoint returns — it used to be
                # list(PROJECT_ROLES), which DRF renders as bare 2-tuples, and no
                # caller had ever read it closely enough to notice.
                "known_roles": [{"value": v, "label": label} for v, label in PROJECT_ROLES],
                # Indicative starting figures, per market. The server is the only
                # place these numbers exist: the client renders what it is given
                # rather than carrying a second copy that drifts from this one.
                "presets": preset_payload(),
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN], level="WORKSPACE")
    def put(self, request, slug):
        workspace = Workspace.objects.filter(slug=slug).first()
        if not workspace:
            return Response({"error": "Workspace not found"}, status=status.HTTP_404_NOT_FOUND)
        rows = request.data.get("rates")
        if not isinstance(rows, list):
            return Response({"error": "rates must be a list"}, status=status.HTTP_400_BAD_REQUEST)

        saved = []
        # Roles whose row was deleted because the rate sent for them was zero.
        # A rate of 0 is not a price, it is "this discipline has no rate" — and
        # stored as 0 it costed every hour of that discipline at nothing while
        # the row's existence said a rate had been set. Reported, so the client
        # can take the row off the card rather than redraw it at 0.
        removed = []
        # Roles whose numbers could not be read at all (text, NaN, infinity).
        # Skipped rather than stored, as before, and now named rather than
        # silently dropped from the response.
        rejected = []
        for entry in rows[:100]:
            if not isinstance(entry, dict):
                continue
            role = str(entry.get("role") or "").strip().lower()[:80]
            if not role:
                continue
            try:
                hourly = _finite_number(entry.get("hourly_rate") or 0, 0, 100000)
                per_day = _finite_number(entry.get("hours_per_day") or 7, 0.5, 24)
            except (TypeError, ValueError):
                rejected.append(role)
                continue
            if hourly <= 0:
                WorkspaceRoleRate.objects.filter(workspace=workspace, role=role).delete()
                removed.append(role)
                continue
            row, _ = WorkspaceRoleRate.objects.update_or_create(
                workspace=workspace,
                role=role,
                defaults={
                    "hourly_rate": hourly,
                    "hours_per_day": per_day,
                    "currency": str(entry.get("currency") or "EUR").strip().upper()[:3],
                },
            )
            saved.append(
                {
                    "role": row.role,
                    "hourly_rate": float(row.hourly_rate),
                    "hours_per_day": float(row.hours_per_day),
                    "currency": row.currency,
                }
            )
        return Response({"rates": saved, "removed": removed, "rejected": rejected}, status=status.HTTP_200_OK)


def _currency_settings(slug):
    """{display_currency, eur_gbp_rate, rate_captured_on} for a workspace.

    No row means nobody has chosen a display currency, which is deliberately not
    the same as choosing EUR: with no row every project is read in its own
    allocation currency and nothing anywhere is converted.
    """
    row = WorkspaceCurrencySettings.objects.filter(workspace__slug=slug).first()
    if not row:
        return {
            "display_currency": "",
            "eur_gbp_rate": float(DEFAULT_EUR_GBP_RATE),
            # Deliberately None, not DEFAULT_RATE_CAPTURED_ON. That constant is the
            # day the fallback was written into this repository, and reporting it
            # here would put a date on a rate nobody chose — the client renders it
            # as "recorded <date>", which reads as a person's decision. The whole
            # point of this feature is that a converted figure can be defended six
            # months later; a fabricated provenance is worse than none.
            "rate_captured_on": None,
            "configured": False,
        }
    return {
        "display_currency": (row.display_currency or "").upper(),
        "eur_gbp_rate": float(row.eur_gbp_rate),
        "rate_captured_on": row.rate_captured_on.isoformat() if row.rate_captured_on else None,
        "configured": True,
    }


class WorkspaceCurrencyEndpoint(BaseAPIView):
    """The currency budgets are read in, and the one rate used to get there.

    Deliberately not an FX feed. A rate that moves under the reader is a rate
    nobody can defend six months later when the figure is questioned; a rate a
    named person typed on a named day is wrong in a way that is visible and
    fixable. Everything derived from it is reported separately and marked as an
    approximation — the recorded amounts are never rewritten.

    Reading is open to anyone who can see the workspace; writing is admin-only,
    the same gate as the hourly rates, because both are commercial facts about the
    organisation rather than decisions about one project.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        payload = dict(_currency_settings(slug))
        payload["available"] = list(DISPLAY_CURRENCIES)
        return Response(payload, status=status.HTTP_200_OK)

    @allow_permission(allowed_roles=[ROLE.ADMIN], level="WORKSPACE")
    def put(self, request, slug):
        workspace = Workspace.objects.filter(slug=slug).first()
        if not workspace:
            return Response({"error": "Workspace not found"}, status=status.HTTP_404_NOT_FOUND)

        row, _ = WorkspaceCurrencySettings.objects.get_or_create(workspace=workspace)

        if "display_currency" in request.data:
            wanted = str(request.data.get("display_currency") or "").strip().upper()
            # "" is a real answer: read every project in its own currency and
            # convert nothing. Anything else has to be a pair we can actually do.
            if wanted and wanted not in DISPLAY_CURRENCIES:
                return Response(
                    {
                        "error": f"Only {' and '.join(DISPLAY_CURRENCIES)} can be displayed.",
                        "detail": "Amounts in any other currency stay in their own — nothing is guessed.",
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            row.display_currency = wanted

        if "eur_gbp_rate" in request.data:
            try:
                rate = float(request.data.get("eur_gbp_rate") or 0)
            except (TypeError, ValueError):
                return Response({"error": "The rate must be a number"}, status=status.HTTP_400_BAD_REQUEST)
            # Bounds wide enough for any rate this pair has ever held, narrow
            # enough that a slipped decimal point is caught rather than shipped
            # into every figure on the page.
            if not 0.1 <= rate <= 10:
                return Response(
                    {"error": "That rate is not plausible for EUR/GBP.", "detail": "Expected something near 0.85."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            row.eur_gbp_rate = rate
            # A rate without a date cannot be told apart from a rate from four
            # years ago, so changing one always restamps the other. An explicit
            # date wins — somebody entering last month's rate should say so.
            row.rate_captured_on = _parse_date(request.data.get("rate_captured_on")) or timezone.localdate()
        elif "rate_captured_on" in request.data:
            row.rate_captured_on = _parse_date(request.data.get("rate_captured_on"))

        row.updated_by = request.user
        row.save()

        payload = dict(_currency_settings(slug))
        payload["available"] = list(DISPLAY_CURRENCIES)
        return Response(payload, status=status.HTTP_200_OK)


def _notification_origin(request):
    """The base URL a notification's links point at, or "" when there is none.

    `base_host` RAISES `ImproperlyConfigured` when neither `WEB_URL` nor
    `APP_BASE_URL` is set, and every caller here used it in the response path —
    after the roster, the plan or the dates had already been written and
    committed. The caller was then answered 500 and told to try again, for a
    setting that has nothing to do with what they asked for.

    Both are set in production, so what this actually meant is that these
    endpoints could not be exercised anywhere else, which is why the largest
    write handler in this app had no test until the money pass. An origin is a
    link inside a notification; not having one is a reason to send the
    notification without a link, not to fail a save that is already on disk.
    """
    from plane.utils.host import base_host

    try:
        return base_host(request=request, is_app=True)
    except ImproperlyConfigured:
        return ""


def _is_project_lead(user, project_id):
    """Whether this person owns the project's budget.

    Two ways to be the lead, because the fork has two rosters and both are real:
    Plane's own `Project.project_lead`, and an arribada roster row flagged
    `is_lead` — which exists precisely because most of the team has no Plane
    account. Either counts.

    A workspace admin is deliberately NOT included while the project HAS a lead.
    Admin is a permission level; owning a budget is a job. Letting every admin
    approve spending on every project is how "the lead approves it" becomes
    "somebody approved it".

    The one exception is a project with no lead at all. Somebody still has to be
    able to unblock a purchase, and the alternative — the request sits until a
    lead is appointed — means the parts do not get ordered. So when nobody owns
    the budget, a workspace admin may approve. This is narrow on purpose: naming
    a lead takes the power straight back off them, and it is a rule about the
    ROLE rather than about one person, so it survives that person leaving.
    """
    if not user or not getattr(user, "id", None):
        return False
    if Project.objects.filter(id=project_id, project_lead_id=user.id).exists():
        return True
    if ProjectTeamMember.objects.filter(
        project_id=project_id, member_id=user.id, is_lead=True
    ).exists():
        return True
    return _is_admin_of_leaderless_project(user, project_id)


def _project_has_a_lead_who_can_act(project_id, workspace_id, project_lead_id):
    """Whether somebody who could actually press Approve owns this budget.

    "Has a lead" used to mean "the lead column is set, or a roster row is
    flagged" — and both of those are true of a lead who cannot act. A roster row
    with `member_id=None` is a NAME: the model allows it on purpose, because most
    of the team has no Plane account, and on production today MARLIN and COMM
    each have exactly that — one roster lead, no account, no `project_lead`. A
    `project_lead` who has been deactivated from the workspace, or taken off the
    project, is the same shape with a different history. In every one of these
    the answer to "who approves this purchase" was "the lead", the lead could
    not log in, and the admin fallback was refused because a lead existed. Nobody
    could approve a purchase, write an expense line, set the allocation or change
    governance on those projects.

    So a lead counts only if they can act: an ACTIVE workspace member who is
    either an active member of this project or a workspace admin (admins pass
    `allow_permission` on any project they are on, and are the people who would
    be repairing this). Anyone else named as lead is a name, and the project is
    leaderless for the purpose of the fallback.
    """
    candidates = set(
        ProjectTeamMember.objects.filter(
            project_id=project_id, is_lead=True, member_id__isnull=False
        ).values_list("member_id", flat=True)
    )
    if project_lead_id:
        candidates.add(project_lead_id)
    if not candidates:
        return False
    active = dict(
        WorkspaceMember.objects.filter(
            workspace_id=workspace_id, member_id__in=candidates, is_active=True
        ).values_list("member_id", "role")
    )
    if not active:
        return False
    on_project = set(
        ProjectMember.objects.filter(
            project_id=project_id, member_id__in=active.keys(), is_active=True
        ).values_list("member_id", flat=True)
    )
    return any(
        member_id in on_project or role == ROLE.ADMIN.value for member_id, role in active.items()
    )


def _is_admin_of_leaderless_project(user, project_id):
    """A workspace admin, on a project nobody who can act leads. See
    `_is_project_lead` and `_project_has_a_lead_who_can_act`."""
    project = Project.objects.filter(id=project_id).values("workspace_id", "project_lead_id").first()
    if not project:
        return False
    if _project_has_a_lead_who_can_act(project_id, project["workspace_id"], project["project_lead_id"]):
        return False
    return WorkspaceMember.objects.filter(
        workspace_id=project["workspace_id"], member_id=user.id, is_active=True, role=ROLE.ADMIN.value
    ).exists()


def _lead_guard(request, project_id):
    """403 body when the caller is not the lead, else None."""
    if _is_project_lead(request.user, project_id):
        return None
    return Response(
        {
            "error": "Only the project lead can do this.",
            "detail": "Anyone on the project can raise a purchase request; the lead approves it.",
        },
        status=status.HTTP_403_FORBIDDEN,
    )


def _integration_guard(request, project_id):
    """403 body when the caller may not let an integration write here, else None.

    The lead, or a workspace admin: `_may_edit_plan`, by name, so the answer the
    schedule GET reports as `can_set_external_edits` and the answer this refuses
    on are one answer. See the PATCH on `ProjectScheduleEndpoint` for why an
    admin is admitted here and not in `_lead_guard`.
    """
    if _may_edit_plan(request.user, project_id):
        return None
    return Response(
        {
            "error": "Only the project lead or a workspace admin can let an integration write here.",
            "detail": (
                "External edits decide whether the wiki sync and connected agents may write "
                "into this project. Ask the lead, or a workspace admin."
            ),
        },
        status=status.HTTP_403_FORBIDDEN,
    )


# WHERE THE LINE IS, in one sentence, in one place.
#
# This string is the setting's help text, the 403's `detail`, and the comment
# explaining every call to `_plan_guard` below. A permission whose boundary is
# described in three places is a permission that ends up meaning three things,
# and the whole risk of this switch is somebody being refused something they had
# no way to predict.
PLAN_LINE_LEAD = (
    "dates, effort estimates, disciplines, parents, dependencies, "
    "sprint and module membership, and the planning tools "
    "(auto-schedule, apply plan, baselines, the gap fillers)"
)
PLAN_LINE_EVERYONE = (
    "move a work item's state, comment, tick a checklist, "
    "record the effort you actually spent, add a link, and raise a purchase request"
)


def _may_edit_plan(user, project_id):
    """Whether `user` may change this project's plan while `lead_only_edits` is on.

    The lead, by `_is_project_lead` — and, DELIBERATELY UNLIKE `_lead_guard`, a
    workspace admin as well, whether or not the project already has a lead.

    That divergence is a decision rather than an oversight, so here is the
    argument. `_lead_guard` protects acts of AUTHORITY — approving a purchase,
    signing the expense sheet, publishing a schedule to the open internet — and
    for those, "somebody approved it" is exactly the failure mode to avoid, so an
    admin who is not the budget owner is correctly refused. This guard protects
    the CONTENTS of a plan, and the plan needs a repair path. A lead on leave, a
    lead who has left the organisation, a lead flagged on a roster row nobody has
    updated: with no admin override, the only way to fix a wrong date is to turn
    the setting off, and a permission whose failure mode is "switch the
    permission off" protects nothing. The workspace admin is also already the
    person who decides WHO the lead is, so refusing them the plan is a lock with
    its key hanging beside it — two clicks, not a boundary.

    Scoped to the project's own workspace: an admin somewhere else is nobody here.
    """
    if _is_project_lead(user, project_id):
        return True
    workspace_id = (
        Project.objects.filter(id=project_id).values_list("workspace_id", flat=True).first()
    )
    if not workspace_id:
        return False
    return WorkspaceMember.objects.filter(
        workspace_id=workspace_id, member_id=user.id, is_active=True, role=ROLE.ADMIN.value
    ).exists()


def plan_edits_are_lead_only(project_id):
    """Whether this project has asked for the plan to be the lead's.

    Its own function rather than an inline `.filter().first()` because the
    middleware that covers upstream's routes asks the same question, and the two
    answers have to be the same answer. A project with no schedule row has never
    opted in — `default=False` on a row that does not exist is still False.
    """
    return ProjectSchedule.objects.filter(
        project_id=project_id, lead_only_edits=True
    ).exists()


def external_edits_allowed(project_id):
    """Whether this project accepts writes that declare themselves external.

    Deliberately NOT `plan_edits_are_lead_only` with a different name, and not a
    branch inside it. The two settings answer different questions — one is about
    which PERSON may change the plan, the other about whether an INTEGRATION may
    write here at all — and a project can want either without the other. See the
    comment on `ProjectSchedule.external_edits` for why reusing `lead_only_edits`
    would produce a permission nobody could predict.

    Same shape and same reasoning as the function above: one definition, because
    the middleware asks this question on upstream's routes and the arribada
    handlers ask it on their own, and the two answers have to be one answer.

    A project with no schedule row has never opted in. `default=False` on a row
    that does not exist is still False, so the absence of a row REFUSES — which
    is the direction that costs an integration a day and not a project its data.
    """
    return ProjectSchedule.objects.filter(
        project_id=project_id, external_edits=True
    ).exists()


def _plan_guard(request, project_id):
    """403 body when this project's plan is the lead's and the caller is not, else None.

    Same shape as `_lead_guard` on purpose — call it first thing in a handler,
    return what it returns — and the same shape the middleware in `plan_guard.py`
    uses for the upstream routes this app does not own. One predicate, two
    delivery mechanisms, because the gantt's bar drag posts to upstream's
    `IssueBulkUpdateDateEndpoint` and a rule that stopped at this app's URL prefix
    would leave the most obvious way to move a date completely unguarded.

    Costs one indexed row read per guarded write, and only reaches the second
    query on a project that has opted in.
    """
    if not plan_edits_are_lead_only(project_id):
        return None
    if _may_edit_plan(request.user, project_id):
        return None
    return Response(
        {
            "error": "Only the project lead can change the plan.",
            "detail": (
                f"This project is set so that only its lead (or a workspace admin) changes "
                f"{PLAN_LINE_LEAD}. You can still {PLAN_LINE_EVERYONE}."
            ),
        },
        status=status.HTTP_403_FORBIDDEN,
    )


class ProjectExpensesEndpoint(BaseAPIView):
    """Everything a project spends that is not somebody's time.

    MONEY_ROLES: the sheet names suppliers and amounts, which is not a guest's
    to read.
    """

    @allow_permission(allowed_roles=MONEY_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        # select_related, because every row now names its work item and a lazy
        # `row.issue` would be one query per line on a sheet with fifty of them.
        rows = ProjectExpense.objects.filter(project_id=project_id).select_related("issue")
        return Response({"expenses": [_serialize_expense(r) for r in rows]}, status=status.HTTP_200_OK)

    @allow_permission(allowed_roles=MONEY_ROLES, level="PROJECT")
    def post(self, request, slug, project_id):
        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        # The sheet is the record of what was committed, so only its owner writes
        # to it. Everyone else raises a request, which the lead turns into a line.
        denied = _lead_guard(request, project_id)
        if denied:
            return denied
        label = str(request.data.get("label") or "").strip()[:255]
        if not label:
            return Response({"error": "A label is required"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            # `_finite_number`, not a bare clamp: "nan" and "inf" parse as floats
            # and the clamp turned both into the cap, a billion-unit line.
            amount = _finite_number(request.data.get("amount") or 0, 0, 10**9)
            quantity = _finite_number(request.data.get("quantity") or 1, 0, 100000)
        except (TypeError, ValueError):
            return Response({"error": "Amount and quantity must be numbers"}, status=status.HTTP_400_BAD_REQUEST)

        url, denied = _expense_link(request.data.get("url"))
        if denied:
            return denied

        issue_id, denied = _expense_issue(request.data.get("issue_id"), project_id)
        if denied:
            return denied
        lead_time, denied = _expense_lead_time(request.data.get("lead_time_days"))
        if denied:
            return denied

        row = ProjectExpense.objects.create(
            project=project,
            category=str(request.data.get("category") or ProjectExpense.OTHER)[:16],
            label=label,
            amount=amount,
            quantity=quantity,
            currency=str(request.data.get("currency") or "EUR").strip().upper()[:3],
            planned=bool(request.data.get("planned", True)),
            incurred_on=_parse_date(request.data.get("incurred_on")),
            notes=str(request.data.get("notes") or "")[:2000],
            url=url,
            manufacturer_part_number=str(request.data.get("manufacturer_part_number") or "").strip()[:120],
            issue_id=issue_id,
            # Never true without a work item: a line attached to nothing has no
            # labour to replace, and a stray flag would be an exclusion that
            # excludes nothing while reading on the Finance page as if it did.
            replaces_labour=bool(request.data.get("replaces_labour")) and bool(issue_id),
            supplier=str(request.data.get("supplier") or "").strip()[:255],
            lead_time_days=lead_time,
            created_by=request.user,
        )
        return Response(_serialize_expense(row), status=status.HTTP_201_CREATED)


class ProjectExpenseDetailEndpoint(BaseAPIView):
    @allow_permission(allowed_roles=MONEY_ROLES, level="PROJECT")
    def patch(self, request, slug, project_id, expense_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        denied = _lead_guard(request, project_id)
        if denied:
            return denied
        row = ProjectExpense.objects.filter(id=expense_id, project_id=project_id).first()
        if not row:
            return Response({"error": "Expense not found"}, status=status.HTTP_404_NOT_FOUND)

        if "label" in request.data:
            label = str(request.data.get("label") or "").strip()[:255]
            if not label:
                return Response({"error": "A label is required"}, status=status.HTTP_400_BAD_REQUEST)
            row.label = label
        for field, cap in (("amount", 10**9), ("quantity", 100000)):
            if field in request.data:
                try:
                    setattr(row, field, _finite_number(request.data.get(field) or 0, 0, cap))
                except (TypeError, ValueError):
                    return Response({"error": f"{field} must be a number"}, status=status.HTTP_400_BAD_REQUEST)
        if "category" in request.data:
            row.category = str(request.data.get("category") or ProjectExpense.OTHER)[:16]
        if "currency" in request.data:
            row.currency = str(request.data.get("currency") or "EUR").strip().upper()[:3]
        if "planned" in request.data:
            row.planned = bool(request.data.get("planned"))
        if "incurred_on" in request.data:
            row.incurred_on = _parse_date(request.data.get("incurred_on"))
        if "notes" in request.data:
            row.notes = str(request.data.get("notes") or "")[:2000]
        if "url" in request.data:
            url, denied = _expense_link(request.data.get("url"))
            if denied:
                # Before `row.save()`, so a rejected link leaves the whole line as
                # it was rather than half-applying the edits above it.
                return denied
            row.url = url
        if "manufacturer_part_number" in request.data:
            row.manufacturer_part_number = str(request.data.get("manufacturer_part_number") or "").strip()[:120]
        if "supplier" in request.data:
            row.supplier = str(request.data.get("supplier") or "").strip()[:255]
        if "lead_time_days" in request.data:
            lead_time, denied = _expense_lead_time(request.data.get("lead_time_days"))
            if denied:
                return denied
            row.lead_time_days = lead_time
        if "issue_id" in request.data:
            issue_id, denied = _expense_issue(request.data.get("issue_id"), project_id)
            if denied:
                return denied
            row.issue_id = issue_id
        if "replaces_labour" in request.data:
            row.replaces_labour = bool(request.data.get("replaces_labour"))
        # After both, so unlinking a line in the same request that leaves the flag
        # set cannot leave an exclusion pointing at nothing.
        if not row.issue_id:
            row.replaces_labour = False
        row.save()
        return Response(_serialize_expense(row), status=status.HTTP_200_OK)

    @allow_permission(allowed_roles=MONEY_ROLES, level="PROJECT")
    def delete(self, request, slug, project_id, expense_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        denied = _lead_guard(request, project_id)
        if denied:
            return denied
        ProjectExpense.objects.filter(id=expense_id, project_id=project_id).delete()
        return Response({"deleted": True}, status=status.HTTP_200_OK)


def _serialize_expense(row):
    # `row.issue` costs a query unless the caller select_related it. Every list
    # read here does; the write paths touch one row, where one extra query for
    # the item's name is cheaper than a second round trip from the browser.
    issue = row.issue if row.issue_id else None
    return {
        "id": str(row.id),
        "category": row.category,
        "label": row.label,
        "amount": float(row.amount),
        "quantity": float(row.quantity),
        "total": float(row.total),
        "currency": row.currency,
        "planned": row.planned,
        "incurred_on": row.incurred_on.isoformat() if row.incurred_on else None,
        "notes": row.notes,
        "url": row.url,
        "manufacturer_part_number": row.manufacturer_part_number,
        "supplier": row.supplier,
        "lead_time_days": row.lead_time_days,
        # The work item this line belongs to, named rather than only identified:
        # a ledger row that says "→ 4f3a-…" is a row nobody reads.
        "issue_id": str(row.issue_id) if row.issue_id else None,
        "issue_name": issue.name if issue else None,
        "issue_sequence_id": issue.sequence_id if issue else None,
        # True = this line IS that item's cost, so the item is not costed as our
        # time anywhere. The Finance page shows the two kinds apart on the
        # strength of this flag.
        "replaces_labour": row.replaces_labour,
    }


def _supplied_issue_ids(project_ids=None, issue_ids=None):
    """Work items whose cost is somebody's invoice rather than our time.

    One place, because three readers need exactly the same answer and three
    slightly different versions of it is how a budget and a capacity bar come to
    disagree about the same task: the labour estimate must not charge person-days
    for it, the capacity bar must not book anybody for it, and the workload
    timeline must not call it a clash.

    Returns a set of string ids. Filtered by project or by issue depending on
    which the caller already has in hand — both narrow the same index.
    """
    rows = ProjectExpense.objects.filter(issue__isnull=False, replaces_labour=True)
    if project_ids is not None:
        rows = rows.filter(project_id__in=project_ids)
    if issue_ids is not None:
        rows = rows.filter(issue_id__in=issue_ids)
    return {str(i) for i in rows.values_list("issue_id", flat=True)}


def _expense_link(value):
    """A stored link, or an error to return. `("", None)` clears it.

    The same rule IssueArtifactsEndpoint applies, for the same reason: a link
    nobody can follow is worse than no link, because it looks like the thing at
    the other end exists. An empty string is not a bad link — it is somebody
    removing one, which has to stay possible.
    """
    url = str(value or "").strip()
    if not url:
        return "", None
    if not url.startswith(("http://", "https://")):
        return None, Response(
            {"error": "That needs to be a http(s) link"}, status=status.HTTP_400_BAD_REQUEST
        )
    return url[:2000], None


def _expense_issue(value, project_id):
    """The work item id to store, or an error to return. `(None, None)` unlinks.

    Scoped to the project, so a line can never be attached to an item in a
    project the sheet does not belong to — that would take a work item out of one
    project's labour estimate on the strength of a number in another's budget.
    """
    if not value:
        return None, None
    if not Issue.issue_objects.filter(id=value, project_id=project_id).exists():
        return None, Response(
            {"error": "That work item is not in this project"}, status=status.HTTP_400_BAD_REQUEST
        )
    return str(value), None


def _expense_lead_time(value):
    """Calendar days the supplier quoted, or an error. `(None, None)` clears it.

    Capped at five years. Anything longer is a typo — and it feeds a suggested
    target date, so a stray zero would offer to move a bar into the next decade.
    """
    if value in (None, ""):
        return None, None
    try:
        days = int(value)
    except (TypeError, ValueError):
        return None, Response(
            {"error": "The lead time must be a whole number of days"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not 0 < days <= 1825:
        return None, Response(
            {"error": "The lead time must be between 1 and 1825 days"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return days, None


def _spend_curve(
    labour_by_day,
    expenses,
    allocation,
    currency,
    eur_gbp,
    start_date,
    target_date,
    labour_spent_by_day=None,
):
    """Cumulative committed and spent, against the allocation, over the project's span.

    Computed here rather than in the chart component, because every one of the three
    things wrong with the old client-side version needed something the client does
    not have.

    * It summed `expense.total` RAW, across currencies. €5,000 and £3,000 became
      "8000" drawn against a ceiling in one of them. Every sibling figure on that
      page converts through the recorded EUR/GBP rate and names what it could not
      reach; the curve did neither, and it is the one drawn against the ceiling.
    * It OMITTED LABOUR while labelling its series "Committed" and drawing it against
      the full allocation. Most projects here cost almost entirely people: £750,000 of
      work and £15,000 of parts rendered as a line at about 2% of a full budget. The
      chart said a project was barely started on the day it ran out of money.
    * It dropped rows outside the span UNCOUNTED — the axis was clipped to the
      project's window and the buckets were not, so a receipt dated before the start
      contributed to no point at all and simply left the chart.

    The axis is therefore widened to cover every dated figure rather than clipped to
    the project window, and `outside_span` says how many fell outside it. Money that
    exists has to appear somewhere; a reader can be told the window is wrong, but not
    shown a total that quietly excludes it.

    `committed` is labour plus every expense line. `spent` is the expense lines
    somebody has marked as paid, plus the labour in `labour_spent_by_day`: the share
    of `labour_by_day` the project counts as spent (recorded actuals, and finished
    work when its basis says so). The caller decides that share; a caller that
    passes none gets the old reading, where no labour is ever spent.
    """
    by_day = {}

    def add(day, amount, spent):
        bucket = by_day.setdefault(day, {"committed": 0.0, "spent": 0.0})
        bucket["committed"] += amount
        if spent:
            bucket["spent"] += amount

    for day, amount in labour_by_day.items():
        add(day, amount, spent=False)
    # Already inside `committed` through the loop above, so this adds to `spent`
    # only. `setdefault` rather than a lookup: a day the caller names here and not
    # there would otherwise vanish, and money that exists has to appear somewhere.
    for day, amount in (labour_spent_by_day or {}).items():
        by_day.setdefault(day, {"committed": 0.0, "spent": 0.0})["spent"] += amount

    undated = 0
    unconvertible = set()
    converted = False
    for row in expenses:
        if not row.incurred_on:
            # No date, no position on a time axis. Counted so the caption can say
            # so — a curve missing a third of the spend in silence is worse than
            # one that names what it could not place.
            undated += 1
            continue
        value = _convert_money(float(row.total), row.currency, currency, eur_gbp)
        if value is None:
            unconvertible.add((row.currency or "?").strip().upper())
            continue
        if (row.currency or "").strip().upper() != (currency or "").strip().upper():
            converted = True
        add(row.incurred_on, value, spent=not row.planned)

    if not by_day:
        return {
            "currency": currency,
            "points": [],
            "allocation": allocation,
            "undated_expenses": undated,
            "outside_span": 0,
            "unconvertible": sorted(unconvertible),
            "converted": converted,
        }

    # The span, widened to hold everything. `outside_span` is the count of days
    # carrying money outside the project's own window — the reading is usually that
    # the window is wrong, and it is a fact about the project rather than a rounding
    # detail, so it is reported and not swallowed.
    outside = 0
    if start_date or target_date:
        for day in by_day:
            if (start_date and day < start_date) or (target_date and day > target_date):
                outside += 1

    days = sorted(by_day)
    first = min([days[0]] + ([start_date] if start_date else []))
    last = max([days[-1]] + ([target_date] if target_date else []))

    committed = spent = 0.0
    points = []
    # The span's ends are always drawn, so the curve starts at zero on day one and
    # runs to the target rather than stopping at the last receipt. The gap between
    # those two IS the reading.
    for day in sorted({first, last, *days}):
        bucket = by_day.get(day)
        if bucket:
            committed += bucket["committed"]
            spent += bucket["spent"]
        points.append(
            {"date": day.isoformat(), "committed": round(committed, 2), "spent": round(spent, 2)}
        )

    return {
        "currency": currency,
        "points": points,
        "allocation": allocation,
        "undated_expenses": undated,
        "outside_span": outside,
        "unconvertible": sorted(unconvertible),
        "converted": converted,
    }


def _cost_breakdown(labour_buckets, expenses, currency, eur_gbp, spent_basis):
    """Spent, still to come, and finished work nobody confirmed, in one currency.

    The committed total answers "what will this project cost". It cannot answer
    "how much of that has already gone", and reading the first as the second is
    how a project that has spent a third of its money looks fully committed on
    day one. Same figures, cut by how much is known about each:

    * `spent` is money that has left: expense lines marked as paid, and labour
      that counts as spent under the project's basis (see
      `ProjectSchedule.cost_spent_basis`).
    * `unconfirmed` is finished work with no recorded actual, valued at its
      estimate. Zero when the basis is "finished", because that basis counts it
      as spent; its own line when the basis is "recorded".
    * `to_come` is open work and expense lines still only budgeted.

    The three sum to `total`. A currency the EUR/GBP pair cannot reach is left
    out, exactly as it is left out of `committed`, which names it.
    """

    def labour_sum(name):
        total = 0.0
        for row in (labour_buckets.get(name) or {}).get("totals", []):
            value = _convert_money(row["amount"], row["currency"], currency, eur_gbp)
            if value is not None:
                total += value
        return total

    recorded = labour_sum("recorded")
    finished = labour_sum("finished")
    still_open = labour_sum("open")
    planned = actual = 0.0
    for row in expenses:
        value = _convert_money(float(row.total), row.currency, currency, eur_gbp)
        if value is None:
            continue
        if row.planned:
            planned += value
        else:
            actual += value

    by_recorded_only = spent_basis == ProjectSchedule.COST_SPENT_RECORDED
    labour_spent = recorded if by_recorded_only else recorded + finished
    unconfirmed = finished if by_recorded_only else 0.0
    return {
        "currency": currency,
        "spent_basis": ProjectSchedule.COST_SPENT_RECORDED
        if by_recorded_only
        else ProjectSchedule.COST_SPENT_FINISHED,
        # The three labour figures as they are, whatever the basis does with them.
        "labour_recorded": round(recorded, 2),
        "labour_finished": round(finished, 2),
        "labour_open": round(still_open, 2),
        "expenses_actual": round(actual, 2),
        "expenses_planned": round(planned, 2),
        "labour_spent": round(labour_spent, 2),
        "spent": round(labour_spent + actual, 2),
        "unconfirmed": round(unconfirmed, 2),
        "to_come": round(still_open + planned, 2),
        "total": round(recorded + finished + still_open + planned + actual, 2),
    }


def _budget_display(
    wanted,
    settings,
    allocated,
    allocation_currency,
    labour_totals,
    expenses,
    labour_buckets=None,
    spent_basis=None,
):
    """One currency's worth of the same figures, marked as an approximation.

    A sibling of `allocation`/`labour`/`expenses`, never a replacement for them:
    the recorded amounts stay exactly as recorded and remain in the response, so
    nothing downstream silently changes meaning and a reader can always get back
    to the number somebody actually typed.

    Only EUR and GBP convert. A third currency is not guessed at — it is named in
    `unconvertible` and left out of the totals, which is the same treatment
    `excluded_currencies` already gives it, so a toggle can never make a line
    disappear quietly.
    """
    currency = (wanted or "").strip().upper()
    if currency not in DISPLAY_CURRENCIES:
        # Nobody has chosen one: read the project in its own currency, which
        # converts nothing and reproduces the figures above exactly.
        currency = (allocation_currency or "EUR").upper()
    rate = settings["eur_gbp_rate"]

    unconvertible = set()
    converted = False

    def take(amount, source):
        """Amount in the display currency, or None; records what it could not do."""
        nonlocal converted
        code = (source or "").strip().upper()
        value = _convert_money(amount, code, currency, rate)
        if value is None:
            unconvertible.add(code or "?")
            return None
        if code != currency:
            converted = True
        return value

    labour_total = 0.0
    for row in labour_totals:
        value = take(row["amount"], row["currency"])
        if value is not None:
            labour_total += value

    planned = actual = 0.0
    for row in expenses:
        value = take(float(row.total), row.currency)
        if value is None:
            continue
        if row.planned:
            planned += value
        else:
            actual += value

    committed = labour_total + planned + actual

    allocation = None
    if allocated is not None:
        allocation = take(allocated, allocation_currency)

    return {
        "currency": currency,
        # GBP per 1 EUR, and the day a human wrote it down. Both travel with the
        # figures so the caveat cannot be separated from the number.
        "rate": rate,
        "rate_captured_on": settings["rate_captured_on"],
        # False when the rate is the built-in starting value rather than one
        # somebody set. Without this the client cannot tell "nobody has chosen a
        # rate" from "somebody chose one and left the date blank", and the two
        # deserve different words.
        "rate_configured": settings["configured"],
        # False when every figure was already in this currency: the client then
        # has no reason to mark anything as approximate.
        "converted": converted,
        "allocation": None if allocation is None else round(allocation, 2),
        "committed": round(committed, 2),
        "remaining": None if allocation is None else round(allocation - committed, 2),
        "percent": _percent(committed, allocation),
        "labour_total": round(labour_total, 2),
        "expenses_planned": round(planned, 2),
        "expenses_actual": round(actual, 2),
        # Currencies this pair cannot reach. Left out of every total above and
        # named here, exactly as they are left out of `allocation.committed`.
        "unconvertible": sorted(unconvertible),
        # The same cut `allocation.breakdown` makes, in THIS currency. Absent for
        # a caller that passed no buckets, which is only the pure tests.
        "breakdown": None
        if labour_buckets is None
        else _cost_breakdown(labour_buckets, expenses, currency, rate, spent_basis),
    }


class ProjectBudgetEndpoint(BaseAPIView):
    """What this project costs: the human time its plan implies, plus what it spends.

    The two halves are reported apart and never blended, because they are known to
    different degrees. Labour is *derived* — it moves the moment somebody drags a
    bar — while an expense is a number a person typed and often has a receipt for.
    Presenting a single figure would give the estimate the authority of the receipt.

    MONEY_ROLES: this is the allocation and what has been drawn against it.
    """

    @allow_permission(allowed_roles=MONEY_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        # Work items whose cost is somebody's invoice, not our time. Read first
        # because everything derived from the plan below has to skip them.
        #
        # Without this, "hardware production — six weeks, £4,000 to the supplier"
        # was costed as about thirty working days of an internal rate ON TOP of
        # the £4,000 sitting in the ledger, and the project was billed twice for
        # one thing. Its span is lead time; there are no person-days in it.
        supplied = _supplied_issue_ids(project_ids=[project_id])

        # Labour from the work items that exist, not from a plan preview: this is
        # the cost of what the project actually holds.
        #
        # `_costed_issues`, not `Issue.issue_objects`: archiving a finished item must
        # not un-spend the money it cost. See the helper.
        # THE POLICY THIS PROJECT IS COSTED UNDER. Read first: it decides which rows
        # are money at all. See the two columns on ProjectSchedule.
        schedule_row = ProjectSchedule.objects.filter(project_id=project_id).first()
        count_unestimated = bool(schedule_row and schedule_row.cost_count_unestimated)
        spent_basis = (
            schedule_row.cost_spent_basis if schedule_row else None
        ) or ProjectSchedule.COST_SPENT_FINISHED

        # Effort, not the calendar window. "Post the parcel some time this week"
        # occupies five working days and costs about an hour, and charging the
        # span put five person-days of somebody's rate against it.
        #
        # BOTH numbers are kept, not collapsed into one. The estimate is the plan
        # and the actual is the work, and the difference between a task that is
        # still to come and one that has been paid for is exactly which of the two
        # is speaking.
        effort = {
            str(e.issue_id): (float(e.days), None if e.actual_days is None else float(e.actual_days))
            for e in IssueEffort.objects.filter(issue__project_id=project_id).only(
                "issue_id", "days", "actual_days"
            )
        }
        # Dated items, as before, PLUS any item somebody put a figure on. The
        # second half is new: a quick job finished without ever being given dates
        # and then recorded as "took a day" is a day that was paid for, and the
        # dated-only filter left it out of the project's cost for good.
        rows = list(
            _costed_issues(project_id)
            .filter(workspace__slug=slug)
            .exclude(id__in=supplied)
            .filter(
                Q(start_date__isnull=False, target_date__isnull=False)
                | Q(id__in=IssueEffort.objects.filter(issue__project_id=project_id).values("issue_id"))
            )
            .values("id", "start_date", "target_date", "state__group", "completed_at")
        )
        roles = {
            str(r.issue_id): r.role
            for r in IssueRole.objects.filter(issue__project_id=project_id).only("issue_id", "role")
        }
        # The days nobody works, for the span reading below.
        #
        # `_working_days_between` takes an optional holiday set and every caller here
        # omitted it while the capacity reading passed one, so the same two dates
        # were worth eight days of somebody's rate on the Finance page and seven on
        # the capacity bar, and neither screen said which. A bank holiday is not a
        # person-day whichever screen is asking.
        #
        # The workspace's own closures plus the default country's statutory days, not
        # a person's: the span is only read for items nobody has estimated, and those
        # have no owner to take a calendar from. Computed once over the span of every
        # dated item rather than per task.
        dated_rows = [r for r in rows if r["start_date"] and r["target_date"]]
        holidays = frozenset()
        if dated_rows:
            holidays = _holidays_for(
                slug,
                DEFAULT_COUNTRY,
                min(r["start_date"] for r in dated_rows),
                max(r["target_date"] for r in dated_rows),
            )

        # Every costed PART. One work item is usually one part; an open item with
        # some days already recorded is two (what was spent, and what is left of
        # the estimate). Feeds the total and every timeline below, so they are
        # sums over the same rows by construction.
        tasks = []
        # The same parts, by how much is known about them:
        #   recorded  days somebody typed as actually spent
        #   finished  completed work nobody confirmed; valued at its estimate
        #   open      still to come
        buckets = {"recorded": [], "finished": [], "open": []}
        # Dated items nobody put an effort on. Costed from their window only when
        # the project asked for that; named either way.
        unestimated = []
        from_effort = from_span = 0
        cancelled_dropped = 0
        undated_left_out = 0

        def add_part(row, role, ends, bucket, days):
            task = {
                # Carried so the per-sprint breakdown below can place this task's
                # cost. `_labour_cost` takes only `role` and `days`.
                "id": row["id"],
                "role": role,
                "days": float(days),
                # The month this work lands in, so the timeline costs the SAME
                # days the total does.
                "ends": ends,
                "bucket": bucket,
            }
            tasks.append(task)
            buckets[bucket].append(task)

        for r in rows:
            key = str(r["id"])
            group = r["state__group"]
            est, act = effort.get(key, (None, None))
            # Where this lands in time. The target date when there is one (as
            # before); for a finished item that never had one, the day it was
            # completed. An item with neither cannot be placed on a timeline, and
            # one figure that is in the total but on no chart is how two screens
            # stop agreeing, so it is left out of both and counted.
            ends = r["target_date"]
            if ends is None and r["completed_at"]:
                ends = timezone.localtime(r["completed_at"]).date()
            role = roles.get(key)

            if group == "cancelled":
                # Work nobody is going to do costs nothing, whatever its window
                # says. It used to be charged in full: a three-month item cancelled
                # on day two stayed in the committed total as sixty-five days.
                # What WAS spent on it before it was cancelled is still money, and
                # that is the recorded actual when somebody gave one.
                if act is None:
                    cancelled_dropped += 1
                elif ends is None:
                    undated_left_out += 1
                else:
                    add_part(r, role, ends, "recorded", act)
                    from_effort += 1
                continue

            finished = group == "completed"
            if est is None and act is None:
                # No figure at all, so the queryset admitted this row on its dates.
                span = _working_days_between(r["start_date"], r["target_date"], holidays)
                unestimated.append({"id": r["id"], "role": role, "days": span, "finished": finished})
                if count_unestimated:
                    add_part(r, role, ends, "finished" if finished else "open", span)
                    from_span += 1
                continue
            if ends is None:
                undated_left_out += 1
                continue
            from_effort += 1
            if act is not None:
                add_part(r, role, ends, "recorded", act)
                # Still open with days already on it: what is left of the estimate
                # is still to come. A finished item keeps only its actual, which is
                # the whole point: planned for a week, done in a day, costs a day.
                if not finished and est is not None and est > act:
                    add_part(r, role, ends, "open", est - act)
            else:
                add_part(r, role, ends, "finished" if finished else "open", est)

        rate_map = _rate_map(slug)
        labour = _labour_cost(tasks, rate_map)
        labour["from_effort"] = from_effort
        labour["from_span"] = from_span
        # The three degrees of certainty, each costed by the same function as the
        # total so they cannot disagree with it about a rate or a rounding.
        labour["buckets"] = {}
        for name, parts in buckets.items():
            costed = _labour_cost(parts, rate_map)
            labour["buckets"][name] = {
                "items": len({str(t["id"]) for t in parts}),
                "days": round(sum(t["days"] for t in parts), 2),
                "totals": costed["totals"],
            }
        # A stated omission rather than a silent one. `counted` says whether the
        # figures above include these; `totals` is what they are worth if the whole
        # window were worked, which is the number a lead needs to decide whether to
        # go and record the real one.
        would_cost = _labour_cost(unestimated, rate_map)
        labour["unestimated"] = {
            "items": len(unestimated),
            "finished": sum(1 for u in unestimated if u["finished"]),
            "open": sum(1 for u in unestimated if not u["finished"]),
            "days": round(sum(u["days"] for u in unestimated), 2),
            "totals": would_cost["totals"],
            "counted": count_unestimated,
        }
        # Cancelled items with nothing recorded against them: not money.
        labour["cancelled_items"] = cancelled_dropped
        # Items carrying an effort but no date to place them on. Left out of every
        # figure here; dating them brings them in.
        labour["undated_with_effort"] = undated_left_out
        # A stated omission rather than a silent one. A panel that simply showed a
        # smaller number would look like the estimate had shrunk; this says which
        # items are not in it and why, which is the only way a reader can tell
        # "supplied" from "forgotten".
        labour["supplied_items"] = len(supplied)

        # Read before the expense loop below, which needs the allocation's
        # currency to bucket a composition chart in. Nothing here depends on the
        # expenses, so the move is only a reordering.
        # `schedule_row` was read at the top, with the costing policy.
        allocated = float(schedule_row.budget_amount) if schedule_row and schedule_row.budget_amount is not None else None
        allocation_currency = (schedule_row.budget_currency if schedule_row else None) or "EUR"
        currency_settings = _currency_settings(slug)
        eur_gbp = currency_settings["eur_gbp_rate"]

        # THE BASIS EVERY CONVERTED FIGURE BELOW IS SUMMED IN.
        #
        # Not simply the allocation's currency, which is what it used to be. Only
        # EUR and GBP convert, and `ProjectScheduleEndpoint` deliberately grandfathers
        # a `budget_currency` already recorded outside that pair rather than rewriting
        # somebody's stored value. A project held in, say, CHF therefore reached this
        # code with a target currency `_convert_money` cannot produce — so every rate
        # in the workspace, every expense line and the whole cost of the project were
        # "excluded", `committed` came out 0, `remaining` reported the entire budget
        # still available, and the rhythm chart, the sprint breakdown and the funder
        # report were all empty. That is the €793,764 / €0 shape, reachable again
        # through data alone.
        #
        # So when the allocation cannot be converted INTO, the sums are taken in a
        # currency that can be — and `remaining` and `percent` are then withheld,
        # because a total in sterling has no honest comparison against a ceiling in
        # francs. Withholding two figures is a smaller lie than reporting zero.
        basis_currency = allocation_currency.strip().upper()
        if basis_currency not in DISPLAY_CURRENCIES:
            fallback = (currency_settings["display_currency"] or "").strip().upper()
            basis_currency = fallback if fallback in DISPLAY_CURRENCIES else DISPLAY_CURRENCIES[0]
        # True when the allocation is held in something this pair cannot reach, so
        # every figure below is in `basis_currency` and not in the allocation's.
        basis_mismatch = basis_currency != allocation_currency.strip().upper()

        expenses = list(ProjectExpense.objects.filter(project_id=project_id).select_related("issue"))
        by_category = {}
        # True when any line had to be converted to get into the bucket above, so
        # the reader can be shown a "≈".
        category_converted = False
        spend_totals = {}
        # The same totals, restricted to the lines that stand in for our time.
        # Somebody looking at a budget needs to know what is our time and what is
        # somebody's invoice — adding them into one bar hides the only lever a
        # manager has, because you can move people and you cannot move a quote.
        supplied_totals = {}
        for row in expenses:
            # `by_category` is a COMPOSITION: every figure in it is read as a
            # share of one total, so every figure has to be in one currency.
            #
            # It used to key on the category alone and take `currency` from
            # whichever row happened to create the bucket — and the queryset has
            # no ordering, so which row that was is up to Postgres. EUR 5,000 and
            # GBP 3,000 of hardware became "8000" stamped with one of them, and
            # adding an unrelated line could flip a whole category's currency.
            # That figure reaches the funder's printed annex.
            #
            # So the same policy the rest of this endpoint already uses for a sum
            # across currencies: convert what the EUR/GBP pair can reach into the
            # allocation's currency, and leave out what it cannot — which is
            # already named in `allocation.excluded_currencies`, computed from
            # this very list. `spend_totals` below is deliberately NOT converted:
            # it is the record, per currency, and stays exactly as entered.
            value = _convert_money(float(row.total), row.currency, basis_currency, eur_gbp)
            if value is not None:
                if (row.currency or "").strip().upper() != basis_currency:
                    category_converted = True
                bucket = by_category.setdefault(
                    row.category,
                    {"category": row.category, "planned": 0.0, "actual": 0.0, "currency": basis_currency},
                )
                bucket["planned" if row.planned else "actual"] += value
            key = (row.currency, row.planned)
            spend_totals[key] = spend_totals.get(key, 0.0) + float(row.total)
            if row.replaces_labour:
                supplied_totals[key] = supplied_totals.get(key, 0.0) + float(row.total)

        # --- rhythm -----------------------------------------------------------
        #
        # A cumulative curve answers "how much so far". A project manager's
        # question is "will this hold", and that needs a RATE. Monthly buckets are
        # the smallest grain where a spend pattern is legible — weekly is noise on
        # a project that buys parts twice a quarter.
        #
        # Only actual spend, and only rows carrying a date: a planned line has no
        # month because it is an intention, and putting it on a rhythm chart would
        # report money as spent that nobody has spent.
        #
        # CONVERTED into `basis_currency`, like every sibling figure. This loop
        # used to add `row.total` raw, so a £850 receipt landed in a euro month
        # as 850 beside labour that HAD been converted — and `_spend_rhythm`
        # then derived `rate`, `sustainable`, `exhausted_on` and `over_rate`
        # from that sum. A currency the pair cannot reach is left out and named
        # in `rhythm.unconvertible`, exactly as the sprint loop below does.
        expense_by_month = {}
        rhythm_unconvertible = set()
        for row in expenses:
            if row.planned or not row.incurred_on:
                continue
            value = _convert_money(float(row.total), row.currency, basis_currency, eur_gbp)
            if value is None:
                rhythm_unconvertible.add((row.currency or "?").strip().upper())
                continue
            key = f"{row.incurred_on.year}-{row.incurred_on.month:02d}"
            expense_by_month[key] = expense_by_month.get(key, 0.0) + value

        # Labour belongs on the same timeline. A task that finished last month IS
        # money the project spent, whether or not anybody typed an expense line —
        # and a project whose cost is entirely people (most of them here) had an
        # empty rhythm chart while carrying forty thousand euros of work.
        #
        # Attributed to the month a task ENDS rather than spread across its span.
        # Spreading implies a precision nobody has: nothing here records when the
        # hours were actually worked, and a smooth line invented from a start and
        # an end date would read as measurement rather than as arithmetic.
        #
        # CONVERTED into the allocation's currency rather than dropped when the two
        # differ. The old `rate.get("currency") != allocation_currency: continue`
        # looked like a prudence and was a blackout: every rate in this workspace is
        # sterling and every allocation defaults to euros, so it discarded 100% of
        # the labour on 100% of the projects. The chart was empty on a project
        # carrying £86,820 of work, and the panel underneath said "nothing has been
        # spent yet" beside a figure that said otherwise. A currency the pair cannot
        # reach is still left out — and named, so it is a stated omission and not a
        # silent one.
        #
        # The same arithmetic also feeds the per-sprint breakdown, from the same
        # loop rather than a second one: two passes over the same tasks is how a
        # project ends up with a monthly total and a sprint total that do not add
        # up to each other.
        labour_by_month = {}
        labour_by_cycle = {}
        # The same figures at the grain the cumulative curve draws in. Built in the
        # same loop, from the same converted amounts, for the reason stated above:
        # two passes over one set of tasks is how a chart and a total stop agreeing.
        labour_by_day = {}
        # The share of it that counts as SPENT under this project's basis: recorded
        # actuals always, finished-but-unconfirmed work when the basis is
        # "finished". The curve's spent series reads this, so the line and the
        # headline figure are the same sum.
        labour_spent_by_day = {}
        spent_buckets = (
            {"recorded"}
            if spent_basis == ProjectSchedule.COST_SPENT_RECORDED
            else {"recorded", "finished"}
        )
        labour_unconvertible = set()
        # Which sprint each work item sits in. Read from the join table directly —
        # `CycleIssue.objects` already drops soft-deleted rows — because this map
        # has to be able to place EVERY item that carries money, including the
        # ones `Issue.issue_objects` hides. An item this map cannot place has its
        # cost reported as unsprinted, which is a claim, so it had better be true.
        #
        # An item in two sprints keeps whichever the dict saw last. Deliberate:
        # the alternative is to count its cost in both, and a chart whose rows
        # add up to more than the project costs is worse than one that puts a
        # rare item under one of its two sprints.
        cycle_of_issue = dict(
            CycleIssue.objects.filter(cycle__project_id=project_id).values_list("issue_id", "cycle_id")
        )
        for task in tasks:
            role = (task["role"] or "").strip().lower()
            rate = rate_map.get(role) if role else None
            if not rate or not task["ends"]:
                continue
            cost = task["days"] * float(rate.get("hours_per_day") or 0) * float(rate.get("hourly_rate") or 0)
            if cost <= 0:
                continue
            value = _convert_money(cost, rate.get("currency"), basis_currency, eur_gbp)
            if value is None:
                labour_unconvertible.add((rate.get("currency") or "?").strip().upper())
                continue
            key = f"{task['ends'].year}-{task['ends'].month:02d}"
            labour_by_month[key] = labour_by_month.get(key, 0.0) + value
            labour_by_day[task["ends"]] = labour_by_day.get(task["ends"], 0.0) + value
            if task["bucket"] in spent_buckets:
                labour_spent_by_day[task["ends"]] = labour_spent_by_day.get(task["ends"], 0.0) + value
            # `None` is a real bucket here, not a miss: work in no sprint is the
            # figure a sprint view exists to expose.
            cycle_key = cycle_of_issue.get(task["id"])
            labour_by_cycle[cycle_key] = labour_by_cycle.get(cycle_key, 0.0) + value

        # Expenses beside that labour, in the same buckets. Planned lines are
        # counted here although the monthly rhythm leaves them out, and the two
        # are answering different questions: the rhythm is about the pace money
        # has actually left the account, while a sprint is a thing somebody
        # COMMITS to — a £4,000 board order budgeted into next sprint is exactly
        # what they need to see before they commit to it.
        expense_by_cycle = {}
        cycle_unconvertible = set()
        for row in expenses:
            value = _convert_money(float(row.total), row.currency, basis_currency, eur_gbp)
            if value is None:
                cycle_unconvertible.add((row.currency or "?").strip().upper())
                continue
            cycle_key = cycle_of_issue.get(row.issue_id) if row.issue_id else None
            expense_by_cycle[cycle_key] = expense_by_cycle.get(cycle_key, 0.0) + value

        # What has been committed against the allocation, converted into the
        # allocation's own currency at the rate a human recorded.
        #
        # There used to be TWO answers to this in one payload. This one counted
        # only rows already in the allocation's currency and dropped the rest;
        # `display.committed` converted them. Every rate in this workspace is
        # sterling and every allocation defaults to euros, so the match-only sum
        # was zero on every project that had one — and the two figures then went
        # to different screens. Rewild Cyprus read €793,764 committed on the
        # Finance page and €0 in the PDF a funder receives. Sea Turtle Tag GPS
        # read €62,470 and €0, live, with `remaining` reporting the whole budget
        # still available on a project already fully committed.
        #
        # Refusing to convert was the right instinct for a RECORDED amount, and
        # `allocation.amount`, `labour.totals` and the expense lines still are
        # exactly as recorded, per currency, unconverted. But `committed` was
        # never a recorded amount — it is a sum across currencies, and the only
        # ways to produce one are to convert or to discard. Discarding is not
        # neutrality: it reported £53,100 of committed work as nothing.
        #
        # So: convert what the pair can reach, name what it cannot, and say
        # whether any conversion happened at all so the reader can be shown a "≈".
        # The rhythm chart already used exactly this figure; now the headline and
        # the funder report use it too, because one thing cannot have two numbers.
        committed = 0.0
        other_currencies = set()
        converted_any = False
        for amount, ccy in [(r["amount"], r["currency"]) for r in labour["totals"]] + [
            (float(r.total), r.currency) for r in expenses
        ]:
            value = _convert_money(amount, ccy, basis_currency, eur_gbp)
            if value is None:
                # Outside the EUR/GBP pair: no honest position in this total, so
                # it is left out and named rather than guessed at.
                other_currencies.add((ccy or "?").strip().upper())
                continue
            if (ccy or "").strip().upper() != basis_currency:
                converted_any = True
            committed += value

        # The same figures read in one currency. A sibling block, never a
        # rewrite: `allocation`/`labour`/`expenses` below are untouched, so the
        # amounts somebody actually recorded stay available beside the estimate.
        # `?display=` overrides the workspace's choice for one read — looking at a
        # budget in sterling should not require changing it for everybody.
        display = _budget_display(
            request.query_params.get("display") or currency_settings["display_currency"],
            currency_settings,
            allocated,
            allocation_currency,
            labour["totals"],
            expenses,
            labour_buckets=labour["buckets"],
            spent_basis=spent_basis,
        )

        by_cycle = _cost_by_cycle(
            project_id,
            labour_by_cycle,
            expense_by_cycle,
            basis_currency,
            sorted(cycle_unconvertible | labour_unconvertible),
        )

        return Response(
            {
                "display": display,
                # The project's own span, so a spend curve can run to the target
                # rather than stopping at the last receipt — the gap between those
                # two is most of the reading. Falls back to the schedule's dates,
                # which is where this fork records a project's plan.
                "span": {
                    "start_date": schedule_row.start_date.isoformat() if schedule_row and schedule_row.start_date else None,
                    "target_date": schedule_row.target_date.isoformat() if schedule_row and schedule_row.target_date else None,
                },
                # Whether a reflow waits for deliveries. Surfaced here because this
                # is the screen where deliveries are recorded, so it is where the
                # question "should the plan care about this date" is asked.
                "schedule_from_deliveries": bool(schedule_row and schedule_row.schedule_from_deliveries),
                # How this project is costed, so the screen can show the switches
                # in the state the figures were computed under. Changed through
                # the schedule PATCH, by the lead.
                "cost_policy": {
                    "count_unestimated": count_unestimated,
                    "spent_basis": spent_basis,
                },
                "allocation": {
                    "amount": allocated,
                    "currency": allocation_currency,
                    "committed": round(committed, 2),
                    # The currency `committed` is actually in. Equal to `currency`
                    # in every ordinary case, and different exactly when the
                    # allocation is held outside the EUR/GBP pair — see
                    # `basis_currency`. A client that formats `committed` with
                    # `currency` would otherwise stamp francs on a sterling total.
                    "committed_currency": basis_currency,
                    # None rather than 0 when nothing is allocated: a project with no
                    # budget recorded is not a project that is 100% over.
                    #
                    # Also None when the two bases differ, because subtracting a
                    # sterling total from a franc ceiling is not arithmetic. This
                    # used to answer with the whole allocation still available on a
                    # fully committed project, which is the worst of the three
                    # possible answers.
                    "remaining": None
                    if allocated is None or basis_mismatch
                    else round(allocated - committed, 2),
                    "percent": None if basis_mismatch else _percent(committed, allocated),
                    # True when `committed` could not be expressed in the
                    # allocation's own currency, so `remaining` and `percent` are
                    # withheld above and the client has to say why rather than
                    # render two blanks.
                    "basis_mismatch": basis_mismatch,
                    # Currencies the EUR/GBP pair cannot reach, so no figure here
                    # includes them. It used to mean "not the allocation's
                    # currency", which on this instance was every rate in the
                    # workspace — a caveat that named the whole cost of the
                    # project as excluded from the project's cost.
                    "excluded_currencies": sorted(other_currencies),
                    # True when some of `committed` was converted, so a reader can
                    # be shown "≈". False means every figure was already in this
                    # currency and the total is exact — marking that would train
                    # people to ignore the mark.
                    "converted": converted_any,
                    # Spent, still to come, and finished work nobody confirmed, in
                    # the currency `committed` is in. Its `total` is `committed`
                    # reached by another road (bucket by bucket), so the two agree
                    # to the cent or one of them is wrong.
                    "breakdown": _cost_breakdown(
                        labour["buckets"], expenses, basis_currency, eur_gbp, spent_basis
                    ),
                },
                # Cumulative committed and spent against the allocation. Computed
                # here rather than in the chart because it has to convert across
                # currencies and to include labour, and the client has neither the
                # rate nor the labour. See `_spend_curve`.
                "curve": _spend_curve(
                    labour_by_day,
                    expenses,
                    # No ceiling when the allocation is in a currency these figures
                    # are not: a dashed line at 793,764 francs drawn across a
                    # sterling curve is a comparison the reader would make and the
                    # data does not support. The same reason `remaining` is None.
                    None if basis_mismatch else allocated,
                    basis_currency,
                    eur_gbp,
                    schedule_row.start_date if schedule_row else None,
                    schedule_row.target_date if schedule_row else None,
                    labour_spent_by_day=labour_spent_by_day,
                ),
                "rhythm": _spend_rhythm(
                    expense_by_month,
                    labour_by_month,
                    # Same: `sustainable` and `exhausted_on` are both derived from
                    # `allocated - committed`, which has no meaning across bases.
                    None if basis_mismatch else allocated,
                    committed,
                    schedule_row.target_date if schedule_row else None,
                    basis_currency,
                    # Both halves of the timeline name what they could not place.
                    sorted(labour_unconvertible | rhythm_unconvertible),
                    # The caller's day, so `rate` is a burn and not a forecast:
                    # `labour_by_month` carries task end dates in the future.
                    today=timezone.localdate(),
                ),
                # Cost per sprint. A cycle is the unit a project manager commits
                # to and reports on, and until now the only time axis on this page
                # was the calendar month — which nobody plans in.
                "by_cycle": by_cycle,
                "labour": labour,
                "expenses": {
                    "by_category": sorted(
                        by_category.values(), key=lambda c: -(c["planned"] + c["actual"])
                    ),
                    # Whether any line in the composition above was converted to
                    # get there. False means every one was already in this
                    # currency and the shares are exact — marking those too would
                    # train people to ignore the mark.
                    "by_category_converted": category_converted,
                    "planned": [
                        {"currency": c, "amount": round(v, 2)}
                        for (c, planned), v in sorted(spend_totals.items())
                        if planned
                    ],
                    "actual": [
                        {"currency": c, "amount": round(v, 2)}
                        for (c, planned), v in sorted(spend_totals.items())
                        if not planned
                    ],
                    "count": len(expenses),
                    # The subset that stands in for our time. Reported as its own
                    # figure rather than folded in, because "£4,000 of this is a
                    # supplier's quote" and "£4,000 of this is parts we bought"
                    # lead to different conversations — one is a negotiation, the
                    # other is a purchase order.
                    "supplied": {
                        "planned": [
                            {"currency": c, "amount": round(v, 2)}
                            for (c, planned), v in sorted(supplied_totals.items())
                            if planned
                        ],
                        "actual": [
                            {"currency": c, "amount": round(v, 2)}
                            for (c, planned), v in sorted(supplied_totals.items())
                            if not planned
                        ],
                        "items": len(supplied),
                    },
                },
            },
            status=status.HTTP_200_OK,
        )


def _working_days_between(start, end, holidays=None):
    """How LONG a piece of work is: inclusive working days, never fewer than one.

    `holidays` is optional and every existing caller omits it, so their answers do
    not move. It exists for the capacity reading, where counting a bank holiday as
    a working day would report spare time that does not exist.

    ─────────────────────────────────────────────────────────────────────────────
    NOT the same function as `_count_working_days` below, and they must not be
    collapsed. They disagree on two points, deliberately:

                                this                  _count_working_days
      empty range (end<start)   1                     0
      all days non-working      1  (floored)          0  (not floored)
      what it measures          a task's DURATION     a person's CAPACITY
      who reads it              the budget            the workload board

    A task takes at least one day — there is no such thing as work that costs
    zero person-days, and this is the fallback the budget charges when nobody
    recorded an effort, so a zero here would bill a real task at nothing. A
    person's week can genuinely contain zero working days (leave, closure), and
    flooring THAT at one would invent capacity nobody has and quietly under-report
    every over-allocation on the board.

    So: same calendar, two different questions, two right answers. The calendar
    arithmetic itself lives in exactly one place — `scheduling.weekdays_between`
    — so the two cannot drift about which days exist, only about what to do with
    an empty answer, which is the part that is supposed to differ.
    ─────────────────────────────────────────────────────────────────────────────

    Arithmetic rather than a day-by-day walk: see `weekdays_between` for why (a
    single work item dated 9999 used to make this raise `OverflowError`, i.e. a
    permanent 500 on the budget endpoint).
    """
    if not start or not end or end < start:
        return 1
    count = weekdays_between(start, end)
    if holidays:
        count -= sum(1 for day in holidays if day.weekday() < 5 and start <= day <= end)
    return max(1, count)


def _serialize_request(row):
    return {
        "id": str(row.id),
        "category": row.category,
        "label": row.label,
        "amount": float(row.amount),
        "quantity": float(row.quantity),
        "total": float(row.total),
        "currency": row.currency,
        "supplier": row.supplier,
        "justification": row.justification,
        "needed_by": row.needed_by.isoformat() if row.needed_by else None,
        # The four that used to exist on the expense line and not here, so a
        # request could not carry them through the yes.
        "url": row.url,
        "manufacturer_part_number": row.manufacturer_part_number,
        "lead_time_days": row.lead_time_days,
        "replaces_labour": row.replaces_labour,
        "order_reference": row.order_reference,
        "ordered_on": row.ordered_on.isoformat() if row.ordered_on else None,
        "expected_on": row.expected_on.isoformat() if row.expected_on else None,
        "received_on": row.received_on.isoformat() if row.received_on else None,
        "issue_id": str(row.issue_id) if row.issue_id else None,
        "status": row.status,
        "requested_by": str(row.requested_by_id) if row.requested_by_id else None,
        "requested_by_name": (
            row.requested_by.display_name or row.requested_by.email if row.requested_by else None
        ),
        "decided_by_name": (
            row.decided_by.display_name or row.decided_by.email if row.decided_by else None
        ),
        "decided_at": row.decided_at.isoformat() if row.decided_at else None,
        "decision_note": row.decision_note,
        "expense_id": str(row.expense_id) if row.expense_id else None,
        "created_at": row.created_at.isoformat(),
    }


class ProjectProcurementEndpoint(BaseAPIView):
    """Purchase requests: anyone on the project may raise one, the lead answers.

    The split is the point. The expense sheet is what the project has committed,
    so it belongs to whoever answers for the budget; everybody else asks. A request
    is inert until approved — approval is what writes the money down.

    MONEY_ROLES on the read as well as the write. "Anyone on the project" was
    already ADMIN or MEMBER on the POST; the queue itself names suppliers, prices
    and who was refused, so a guest could not raise a request and could read
    every one of them.
    """

    @allow_permission(allowed_roles=MONEY_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        rows = ProcurementRequest.objects.filter(project_id=project_id).select_related(
            "requested_by", "decided_by"
        )
        return Response(
            {
                "requests": [_serialize_request(r) for r in rows],
                # The client needs to know whether to render an approve button at
                # all; asking it to infer that from the roster would be a second
                # implementation of the same rule.
                "can_approve": _is_project_lead(request.user, project_id),
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=MONEY_ROLES, level="PROJECT")
    def post(self, request, slug, project_id):
        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        label = str(request.data.get("label") or "").strip()[:255]
        if not label:
            return Response({"error": "Say what you need"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            # `_finite_number`, not a bare clamp: "nan" and "inf" parse as floats
            # and the clamp turned both into the cap, a billion-unit line.
            amount = _finite_number(request.data.get("amount") or 0, 0, 10**9)
            quantity = _finite_number(request.data.get("quantity") or 1, 0, 100000)
        except (TypeError, ValueError):
            return Response({"error": "Amount and quantity must be numbers"}, status=status.HTTP_400_BAD_REQUEST)
        if amount <= 0:
            return Response({"error": "A price is required"}, status=status.HTTP_400_BAD_REQUEST)

        # The same three validators the expense sheet uses, so a request and a
        # line cannot disagree about what a valid link, a valid work item or a
        # valid lead time is. All three refuse BEFORE anything is written.
        url, denied = _expense_link(request.data.get("url"))
        if denied:
            return denied
        issue_id, denied = _expense_issue(request.data.get("issue_id"), project_id)
        if denied:
            return denied
        lead_time, denied = _expense_lead_time(request.data.get("lead_time_days"))
        if denied:
            return denied

        row = ProcurementRequest.objects.create(
            project=project,
            requested_by=request.user,
            category=str(request.data.get("category") or ProjectExpense.OTHER)[:16],
            label=label,
            amount=amount,
            quantity=quantity,
            currency=str(request.data.get("currency") or "EUR").strip().upper()[:3],
            supplier=str(request.data.get("supplier") or "")[:255],
            justification=str(request.data.get("justification") or "")[:2000],
            needed_by=_parse_date(request.data.get("needed_by")),
            url=url,
            manufacturer_part_number=str(request.data.get("manufacturer_part_number") or "").strip()[:120],
            # The work item this purchase is for. It was on the model, it was
            # copied on approval, and no write path had ever set it — so the
            # only way a line ever named an item was for the lead to type it
            # onto the sheet afterwards.
            issue_id=issue_id,
            lead_time_days=lead_time,
            # Never true without a work item, exactly as on the expense line: a
            # flag with nothing to exclude reads on the Finance page as if it
            # were excluding something.
            replaces_labour=bool(request.data.get("replaces_labour")) and bool(issue_id),
        )
        return Response(_serialize_request(row), status=status.HTTP_201_CREATED)


class ProjectProcurementDecisionEndpoint(BaseAPIView):
    """Approve or reject a request. Lead only, and approval is what spends.

    Every read of the request that decides an EXPENSE LINE — `post` and `delete`
    — happens under `select_for_update`, inside the transaction that will do the
    writing. `patch` is the purchasing record and creates and destroys nothing, so
    it stays an ordinary update.

    That is not a style preference. The decision used to be taken from a copy of
    the row fetched before the transaction opened, and the idempotency guard then
    tested that copy — so two clicks on Approve were two requests that both saw an
    empty `expense_id`, both created a line, and the second overwrote the pointer
    to the first. The project paid twice and the surviving orphan could never be
    removed, because reject and delete both clean up through that one pointer.

    The same stale read made Approve racing Reject worse than either alone: the
    reject evaluated its own copy, found the `expense_id` empty because the approve
    had not yet committed, skipped the delete, and then wrote the link to null. The
    outcome was a REJECTED request that permanently cost the project money, with
    nothing on any screen pointing at the line.

    `select_for_update` serialises the two and re-reads committed state, so the
    second one in sees what the first one did. `ProcurementRequest.expense` is a
    OneToOne on top of that, so even a path that skipped this lock cannot produce
    the two-lines-one-request shape.
    """

    @allow_permission(allowed_roles=MONEY_ROLES, level="PROJECT")
    def post(self, request, slug, project_id, request_id):
        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        denied = _lead_guard(request, project_id)
        if denied:
            return denied

        decision = str(request.data.get("decision") or "").strip().lower()
        if decision not in {ProcurementRequest.APPROVED, ProcurementRequest.REJECTED}:
            return Response(
                {"error": "decision must be 'approved' or 'rejected'"}, status=status.HTTP_400_BAD_REQUEST
            )

        note = str(request.data.get("note") or "")[:2000]

        with transaction.atomic():
            # Inside the transaction and locked: see the class docstring. Everything
            # below reads `row` to decide whether money already exists, so a copy
            # taken before this line is a copy that can be wrong by the time it is
            # believed.
            row = (
                ProcurementRequest.objects.select_for_update()
                .filter(id=request_id, project_id=project_id)
                .first()
            )
            if not row:
                return Response({"error": "Request not found"}, status=status.HTTP_404_NOT_FOUND)

            if decision == ProcurementRequest.APPROVED:
                # Approving twice must not spend twice. The existing line is reused
                # rather than a second one created — an idempotent approve is worth
                # more than an error message about a button somebody pressed again.
                if row.expense_id:
                    # Scope by project_id so the expense lookup can't reach across
                    # projects, consistent with the rest of this file.
                    expense = ProjectExpense.objects.filter(
                        id=row.expense_id, project_id=project_id
                    ).first()
                else:
                    expense = None
                if not expense:
                    expense = ProjectExpense.objects.create(
                        project=project,
                        category=row.category,
                        label=row.label,
                        amount=row.amount,
                        quantity=row.quantity,
                        currency=row.currency,
                        # Approved is committed, not yet paid: it belongs in the
                        # budget half until somebody marks it spent.
                        planned=True,
                        notes=(
                            f"Requested by {row.requested_by.display_name or row.requested_by.email}"
                            if row.requested_by
                            else "From a purchase request"
                        )
                        + (f" — {row.supplier}" if row.supplier else ""),
                        # Both were on the request all along and approval dropped
                        # them: the sheet then held a line that could not say who
                        # was supplying it or what it was for.
                        supplier=row.supplier,
                        issue_id=row.issue_id,
                        # The rest of the shape, so approval stays a copy. These
                        # used to exist only on the expense line, which meant a
                        # requester could type a part number and a link and watch
                        # them disappear the moment somebody said yes.
                        url=row.url,
                        manufacturer_part_number=row.manufacturer_part_number,
                        lead_time_days=row.lead_time_days,
                        # `replaces_labour` is now the requester's answer rather
                        # than a hardcoded False. The old comment was right that
                        # it must not be DERIVED from the link — a purchase is
                        # usually for parts a task waits on, not for the task
                        # itself — but the form now asks, and refusing to carry
                        # an answer somebody gave is a different failure: the
                        # item goes back to being costed as person-days on top
                        # of the invoice, which is the double count this whole
                        # feature exists to stop. Guarded on the link for the
                        # same reason the write paths guard it.
                        replaces_labour=row.replaces_labour and bool(row.issue_id),
                        # The day the money was committed. The line used to be
                        # created with no date at all, so every approved purchase
                        # was "undated" on the curve and in the ledger. The caller
                        # may say which day (a backdated approval); the request
                        # may already know (a delivery recorded before the
                        # paperwork); otherwise it is the day of the decision —
                        # the caller's day, see the note on `localdate()` above.
                        incurred_on=(
                            _parse_date(request.data.get("incurred_on"))
                            or row.received_on
                            or row.ordered_on
                            or timezone.localdate()
                        ),
                        created_by=request.user,
                    )
                    row.expense = expense
            else:
                # Rejecting something previously approved takes the money back out.
                # Leaving the line would make a rejected request cost the project.
                #
                # `row.expense_id` is trustworthy here and was not before: under the
                # lock above it is what the last committed approve wrote, so an
                # approve that landed a moment ago is seen and its line removed.
                # Read outside the lock it was whatever the row said when the request
                # arrived, which is how a reject used to skip the delete and then null
                # the only pointer to a line the project was still paying for.
                if row.expense_id:
                    # Scope the delete by project_id so it can't remove another
                    # project's expense line, consistent with the rest of this file.
                    ProjectExpense.objects.filter(id=row.expense_id, project_id=project_id).delete()
                    row.expense = None

            row.status = decision
            row.decided_by = request.user
            row.decided_at = timezone.now()
            row.decision_note = note
            row.save()

        return Response(_serialize_request(row), status=status.HTTP_200_OK)

    @allow_permission(allowed_roles=MONEY_ROLES, level="PROJECT")
    def patch(self, request, slug, project_id, request_id):
        """The purchasing record after the money decision: ordered, expected, arrived.

        Separate from `post` on purpose. Approving is what commits the budget and
        writes an expense line, and only the lead may do it. Recording that the
        parts shipped is bookkeeping — whoever placed the order should be able to
        say so — and it must not be able to spend anything.

        `expected_on` is the date a schedule can be asked to respect; `received_on`
        is what actually happened, and wins over it once set.
        """
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        row = ProcurementRequest.objects.filter(id=request_id, project_id=project_id).first()
        if not row:
            return Response({"error": "Request not found"}, status=status.HTTP_404_NOT_FOUND)
        if row.status == ProcurementRequest.PENDING:
            return Response(
                {"error": "Nothing has been ordered yet — this request is still waiting for a decision."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if row.status == ProcurementRequest.REJECTED:
            return Response(
                {"error": "This request was rejected, so there is no order to track."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if "status" in request.data:
            wanted = str(request.data.get("status") or "").strip().lower()
            # Only the two tracking states. Approving and rejecting stay on `post`,
            # where the expense-line side effects live.
            if wanted not in {ProcurementRequest.APPROVED, ProcurementRequest.ORDERED, ProcurementRequest.RECEIVED}:
                return Response(
                    {"error": "status must be 'approved', 'ordered' or 'received'"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            row.status = wanted

        for field in ("ordered_on", "expected_on", "received_on"):
            if field in request.data:
                setattr(row, field, _parse_date(request.data.get(field)))
        if "order_reference" in request.data:
            row.order_reference = str(request.data.get("order_reference") or "")[:255]

        if "issue_id" in request.data:
            issue_id = request.data.get("issue_id")
            if issue_id and not Issue.issue_objects.filter(id=issue_id, project_id=project_id).exists():
                return Response(
                    {"error": "That work item is not in this project"}, status=status.HTTP_400_BAD_REQUEST
                )
            row.issue_id = issue_id or None

        row.save()
        return Response(_serialize_request(row), status=status.HTTP_200_OK)

    @allow_permission(allowed_roles=MONEY_ROLES, level="PROJECT")
    def delete(self, request, slug, project_id, request_id):
        """Withdraw a request. The person who raised it may take it back while it is
        still pending; the lead may remove any of them."""
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        row = ProcurementRequest.objects.filter(id=request_id, project_id=project_id).first()
        if not row:
            return Response({"error": "Request not found"}, status=status.HTTP_404_NOT_FOUND)

        is_lead = _is_project_lead(request.user, project_id)

        def may_withdraw(current):
            """The requester while it is still pending; the lead, always."""
            return is_lead or (
                current.requested_by_id == request.user.id
                and current.status == ProcurementRequest.PENDING
            )

        if not may_withdraw(row):
            return Response(
                {"error": "You can only withdraw your own request while it is still pending."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Locked and re-read for the same reason as `post`: this deletes an expense
        # line chosen from `row.expense_id`, and a withdrawal racing an approval read
        # that column before the approval had written it. The request then disappeared
        # and its money stayed, attached to nothing.
        with transaction.atomic():
            locked = (
                ProcurementRequest.objects.select_for_update()
                .filter(id=request_id, project_id=project_id)
                .first()
            )
            if not locked:
                return Response({"error": "Request not found"}, status=status.HTTP_404_NOT_FOUND)
            # Asked AGAIN, of the locked row. The check above read the row before
            # the lock, so a requester whose request was approved a moment ago
            # passed it on a "pending" that no longer held — and then deleted
            # the approved line from underneath the lead.
            if not may_withdraw(locked):
                return Response(
                    {"error": "You can only withdraw your own request while it is still pending."},
                    status=status.HTTP_403_FORBIDDEN,
                )
            # What happens to the money depends on how far the purchase got.
            # Approved and not yet ordered: the line is a commitment this
            # withdrawal takes back, so it goes with the request. Ordered or
            # received: a supplier holds an order and the money has left, or is
            # about to, whether or not this row survives — so the line stays on
            # the sheet and only the link to it goes. The OneToOne lives on the
            # request; deleting the request is what clears it.
            expense_kept = False
            if locked.expense_id:
                if locked.status in (ProcurementRequest.ORDERED, ProcurementRequest.RECEIVED):
                    expense_kept = True
                else:
                    # Scope the delete by project_id so it can't remove another
                    # project's expense line, consistent with the rest of this file.
                    ProjectExpense.objects.filter(id=locked.expense_id, project_id=project_id).delete()
            locked.delete()
        return Response({"deleted": True, "expense_kept": expense_kept}, status=status.HTTP_200_OK)


# ---------------------------------------------------------------------------
# Workload timeline: when each person is booked, and where two things collide
# ---------------------------------------------------------------------------

# The default span the timeline answers for. A month back, because work that
# started before this week still has to be visible; two quarters forward, because
# that is as far ahead as this team commits. Overridable with ?from= / ?to=.
WORKLOAD_WINDOW_BACK_DAYS = 30
WORKLOAD_WINDOW_FORWARD_DAYS = 180
# The widest window a caller may ask for. Without a ceiling, ?from=1970&to=2100
# turns a bounded query into a scan of every dated item this workspace ever had.
WORKLOAD_WINDOW_MAX_DAYS = 1096
# And a ceiling on the rows themselves. WorkspaceCriticalPathEndpoint loads every
# dated issue in every visible project with no cap at all; on two dozen projects
# that is the shape of query that stops answering. Truncation is reported rather
# than hidden, so the UI can say the board is incomplete instead of implying it.
WORKLOAD_ITEM_CAP = 2000

# Work items nobody owns still have to go somewhere. They get their own row under
# this id rather than being dropped, because "no owner" is the most actionable
# thing a plan can tell you — but they are never overlap-checked: an unowned
# backlog is not one pair of hands, so two of them running at once is not a clash.
UNASSIGNED_ROW_ID = "unassigned"


def _workload_window(request, today):
    """The [from, to] the timeline answers for, from the query string or defaults.

    A malformed date falls back to the default rather than raising: a typo in a
    bookmarked URL should show the normal window, not a 500.
    """

    def _read(name, fallback):
        raw = (request.GET.get(name) or "").strip()
        if not raw:
            return fallback
        try:
            return date.fromisoformat(raw)
        except ValueError:
            return fallback

    win_from = _read("from", today - timedelta(days=WORKLOAD_WINDOW_BACK_DAYS))
    win_to = _read("to", today + timedelta(days=WORKLOAD_WINDOW_FORWARD_DAYS))
    if win_to < win_from:
        win_from, win_to = win_to, win_from
    if (win_to - win_from).days > WORKLOAD_WINDOW_MAX_DAYS:
        win_to = win_from + timedelta(days=WORKLOAD_WINDOW_MAX_DAYS)
    return win_from, win_to


def _working_day_test(holidays, leave):
    """A predicate for "does this person work on this day".

    Weekends and workspace holidays are answered by the scheduler's own
    `next_working_day` — a day is a working day exactly when advancing to the next
    one does not move. Reusing it rather than re-testing `weekday() < 5` here is
    the point: the planner and the timeline must not be able to disagree about
    which days exist, and a second copy of that rule would eventually drift.

    The person's own leave is layered on top, which is why this is a closure per
    person and not a workspace constant.
    """
    from .blueprints import next_working_day

    def is_working(day):
        if next_working_day(day, holidays) != day:
            return False
        return not any(start <= day <= end for start, end in leave)

    return is_working


def _count_working_days(start, end, is_working):
    """How much CAPACITY a person has: working days in [start, end], 0 if empty.

    Deliberately NOT `_working_days_between`, which floors at one — see the table
    in that docstring for why the two differ and why collapsing them would be
    wrong. Zero is a real answer here: a fortnight entirely on leave is zero
    working days, and reporting it as one would invent capacity.

    `is_working` is a per-person predicate (weekends + workspace closures + that
    person's own leave), so this cannot be closed-form arithmetic the way
    `weekdays_between` is — hence the loop, hence the ceiling.
    """
    if end < start:
        return 0
    day, count = start, 0
    # Bounded exactly as next_working_day is: a pair of dates from bad data must
    # not be able to spin this loop.
    for _ in range(WORKLOAD_WINDOW_MAX_DAYS + 2):
        if day > end:
            break
        if is_working(day):
            count += 1
        day += timedelta(days=1)
    return count


def _overlap_regions(windows, is_working):
    """Periods where two or more of `windows` are live on a day the person works.

    `windows` is [(start, end, issue_id)] with INCLUSIVE ends — Plane's target_date
    is the last day of the work, not the day after it.

    Two rules keep this a conflict report rather than a red wash:

    * end-to-start is not a conflict. A task finishing on the Friday and the next
      starting on the Monday share no day at all, so the intersection is empty and
      nothing is emitted. That falls out of inclusive ranges; it is stated here
      because it is the first thing anybody will ask.
    * a region must contain at least one WORKING day. Two tasks that meet only
      across a weekend, or only inside somebody's fortnight of leave, intersect on
      the calendar and cost nobody an hour. Flagging those would paint a real board
      solid red, and a warning everybody has learned to ignore is worse than none.

    Regions separated only by non-working days are merged, so one double-booking
    that happens to straddle a weekend is reported once rather than twice.

    The predicate is the same one the scheduler's `_earliest_free` uses at heart
    (`b[0] <= end and candidate <= b[1]`) — an inclusive interval intersection.
    """
    if len(windows) < 2:
        return []
    # Sweep the segment boundaries: between two consecutive edges the set of live
    # tasks cannot change, so each segment is either a conflict or it is not.
    edges = sorted({w[0] for w in windows} | {w[1] + timedelta(days=1) for w in windows})
    raw = []
    for index in range(len(edges) - 1):
        seg_start = edges[index]
        seg_end = edges[index + 1] - timedelta(days=1)
        if seg_end < seg_start:
            continue
        active = [w for w in windows if w[0] <= seg_end and seg_start <= w[1]]
        if len(active) < 2:
            continue
        days = _count_working_days(seg_start, seg_end, is_working)
        if not days:
            continue
        raw.append(
            {
                "start": seg_start,
                "end": seg_end,
                "days": days,
                "issue_ids": [w[2] for w in active],
            }
        )

    merged = []
    for region in raw:
        previous = merged[-1] if merged else None
        gap = (
            _count_working_days(
                previous["end"] + timedelta(days=1),
                region["start"] - timedelta(days=1),
                is_working,
            )
            if previous
            else 1
        )
        # Same tasks, no working day between them: one double-booking that happens
        # to straddle a weekend, reported once.
        #
        # The set has to MATCH, not merely touch. Unioning across a change of cast
        # was the bug: A+B on Mon-Tue followed by C+D on Wed-Thu has no gap, and
        # folding them together produced one region carrying four issue_ids, which
        # the tooltip reads out as "on 4 things at once". The person was never on
        # more than two. Two consecutive but different clashes are two facts, and
        # saying so is both true and more useful — it names which pair collides when.
        same_cast = previous is not None and set(previous["issue_ids"]) == set(region["issue_ids"])
        if previous and not gap and same_cast:
            previous["end"] = region["end"]
            previous["days"] += region["days"]
        else:
            merged.append(region)
    return merged


def _merged_roster(projects):
    """{user_id: {days_per_week, leave, roles}} merged across the visible projects.

    The arribada roster is per PROJECT: somebody on five projects has five
    ProjectTeamMember rows, five independent leave lists and five days_per_week
    values, and this fork has no workspace-level person record to fold them into.
    Merging is therefore a judgement call, and it is written down rather than made
    silently:

    * leave is UNIONED — away on one project is away, full stop. Somebody cannot be
      in the field for the turtle programme and at their desk for the bird one.
    * days_per_week is the MINIMUM anybody recorded. It is the capacity the whole
      workspace can safely believe; taking the maximum would let a timeline promise
      five days from a person one project already knows works three.

    Rows with no linked Plane account are skipped: they own no work items, so there
    is nothing here for them to qualify.
    """
    from .blueprints import _parse_leave

    out = {}
    rows = ProjectTeamMember.objects.filter(
        project__in=projects, member_id__isnull=False
    ).values("member_id", "days_per_week", "leave", "roles", "work_country")
    for row in rows:
        user_id = str(row["member_id"])
        entry = out.setdefault(user_id, {"days_per_week": 5, "leave": [], "roles": [], "work_country": ""})
        # First non-empty wins: it is one person's country, cached from one central
        # profile, so the rows cannot honestly disagree — and if they do, refusing
        # to choose would silently drop their holidays altogether.
        if not entry["work_country"] and row.get("work_country"):
            entry["work_country"] = row["work_country"]
        try:
            per_week = int(row["days_per_week"] or 5)
        except (TypeError, ValueError):
            per_week = 5
        entry["days_per_week"] = min(entry["days_per_week"], max(1, min(5, per_week)))
        for span in _parse_leave(row["leave"]):
            if span not in entry["leave"]:
                entry["leave"].append(span)
        for role in _clean_roles(row["roles"]):
            if role not in entry["roles"]:
                entry["roles"].append(role)
    for entry in out.values():
        entry["leave"].sort()
    return out


class WorkloadTimelineEndpoint(BaseAPIView):
    """Every dated work item each person owns, across every project the caller can
    see, plus the periods where two of their own items collide.

    The workload table answers "how much". This answers "when", which is the only
    way to see the thing that actually hurts a small team on many projects: one
    engineer committed to two of them in the same fortnight.

    Two deliberate choices.

    The bars come from Plane (IssueAssignee joined to the issue dates) and the
    availability comes from the arribada roster (ProjectTeamMember.leave and
    .days_per_week). Only the first is a record of an assignment — a roster row does
    not require a Plane account, and most of this instance's roster holds a
    discipline on paper — so a timeline built from the roster would draw rows for
    people who provably own nothing. The roster is an overlay, never the source.

    Overlap is computed HERE and not in the browser. The leave and part-time data
    has never left the server, and a second implementation of "these two collide" in
    TypeScript would drift from the scheduler's — precisely what compute_float's
    docstring warns about. One definition, one place.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        today = timezone.localdate()
        win_from, win_to = _workload_window(request, today)
        include_empty = request.GET.get("include_empty", "false") == "true"

        visible = _visible_projects(request, slug)

        # Anything with at least one date and any part of it inside the window. An
        # item with only one of the two dates cannot be a bar and cannot be
        # overlap-checked, but it is still returned: hiding it would let the view
        # claim somebody with a wall of half-dated work is free.
        has_date = Q(start_date__isnull=False) | Q(target_date__isnull=False)
        touches_window = (
            Q(start_date__gte=win_from, start_date__lte=win_to)
            | Q(target_date__gte=win_from, target_date__lte=win_to)
            | Q(start_date__lte=win_from, target_date__gte=win_to)
        )
        rows = list(
            Issue.issue_objects.filter(project__in=visible)
            .filter(has_date)
            .filter(touches_window)
            .exclude(state__group__in=["completed", "cancelled"])
            .values(
                "id",
                "name",
                "sequence_id",
                "start_date",
                "target_date",
                "priority",
                "state__group",
                "project_id",
                "project__identifier",
                "project__name",
            )
            .order_by("start_date", "target_date", "sequence_id")[: WORKLOAD_ITEM_CAP + 1]
        )
        truncated = len(rows) > WORKLOAD_ITEM_CAP
        rows = rows[:WORKLOAD_ITEM_CAP]

        # Through IssueAssignee with deleted_at__isnull=True, never the `assignees`
        # m2m: Django does not apply a through model's manager to an m2m join, and
        # upstream's issue serializer deletes and re-inserts every assignee row on
        # each edit, so a m2m read hands a person work they were taken off months ago.
        issue_ids = [r["id"] for r in rows]
        by_issue = defaultdict(list)
        by_user = defaultdict(list)
        for link in IssueAssignee.objects.filter(
            issue_id__in=issue_ids, deleted_at__isnull=True
        ).values("issue_id", "assignee_id"):
            issue_id, user_id = str(link["issue_id"]), str(link["assignee_id"])
            if user_id in by_issue[issue_id]:
                continue
            by_issue[issue_id].append(user_id)
            by_user[user_id].append(issue_id)

        # Items a supplier delivers. Still drawn — the lead time is real and
        # belongs on the board — but they occupy nobody, so they are kept out of
        # the overlap sweep below. A six-week hardware run running "alongside" the
        # owner's firmware work is not a double-booking; calling it one trains
        # people to ignore the warning that matters.
        supplied = _supplied_issue_ids(issue_ids=issue_ids)

        items = []
        item_by_id = {}
        unassigned_ids = []
        for row in rows:
            issue_id = str(row["id"])
            owners = by_issue.get(issue_id, [])
            item = {
                "id": issue_id,
                "name": row["name"],
                "sequence_id": row["sequence_id"],
                "start_date": row["start_date"],
                "target_date": row["target_date"],
                "priority": row["priority"],
                "state_group": row["state__group"],
                "project_id": str(row["project_id"]),
                "project_identifier": row["project__identifier"],
                "project_name": row["project__name"],
                "assignee_ids": owners,
                "supplied": issue_id in supplied,
            }
            items.append(item)
            item_by_id[issue_id] = item
            if not owners:
                unassigned_ids.append(issue_id)

        # How much work each person carries that this timeline CANNOT draw. Counted
        # over all their open work, not just the window, because "9 items with no
        # dates" is the honest caveat on an empty-looking row.
        # Scoped through `Issue.issue_objects`, not through a raw join on the issues
        # table. IssueAssignee reaches every row: triage, archived, issues in an
        # archived project, and drafts — which in Plane are visible only to the person
        # who wrote them. Counting those told the reader "40 open items have no dates"
        # about work that is finished and filed, and leaked the size of a colleague's
        # private drafts. It also put a different population next to `unowned_undated`
        # on the same banner, which has always used the manager.
        drawable = Issue.issue_objects.filter(project__in=visible)
        open_assignments = IssueAssignee.objects.filter(
            issue__in=drawable,
            deleted_at__isnull=True,
        ).exclude(issue__state__group__in=["completed", "cancelled"])
        undrawable = {
            str(r["assignee_id"]): r
            for r in open_assignments.values("assignee_id").annotate(
                undated=Count(
                    "issue_id",
                    filter=Q(issue__start_date__isnull=True, issue__target_date__isnull=True),
                    distinct=True,
                ),
                partial=Count(
                    "issue_id",
                    filter=Q(issue__start_date__isnull=True, issue__target_date__isnull=False)
                    | Q(issue__start_date__isnull=False, issue__target_date__isnull=True),
                    distinct=True,
                ),
            )
        }

        # Open work with no dates AND no owner. The most actionable number on the
        # page, so it is counted rather than left as an implied zero on the
        # Unassigned row — that row would otherwise claim the unowned backlog is empty
        # simply because none of it can be drawn.
        unowned_undated = (
            Issue.issue_objects.filter(
                project__in=visible, start_date__isnull=True, target_date__isnull=True
            )
            .exclude(state__group__in=["completed", "cancelled"])
            .exclude(
                id__in=IssueAssignee.objects.filter(
                    issue__project__in=visible, deleted_at__isnull=True
                ).values("issue_id")
            )
            .count()
        )

        counts = _load_by_assignee(visible)
        active_member_ids = {
            str(m)
            for m in WorkspaceMember.objects.filter(workspace__slug=slug, is_active=True).values_list(
                "member_id", flat=True
            )
        }
        # Anyone who actually owns something is listed even if their workspace
        # membership has since been deactivated. Dropping them would make their work
        # vanish from the board while it is still on the project.
        known_ids = active_member_ids | set(by_user.keys())
        # select_related('avatar_asset') avoids an N+1 on avatar_url lazy-loading.
        users = {
            str(u.id): u
            for u in User.objects.filter(id__in=list(known_ids)).select_related("avatar_asset")
        }
        roster = _merged_roster(visible)

        # One holiday set per COUNTRY, over the window this timeline draws.
        #
        # The RANGE is what was missing: `_holidays_for` computes the statutory
        # half only when it is given one, so this call returned nothing but the
        # workspace's hand-entered closures and the overlap sweep counted Christmas
        # Day, Good Friday and the August bank holiday as ordinary working days.
        # It reported conflict days on dates nobody could have worked — and this is
        # the screen whose entire job is to be believed about a double-booking.
        #
        # Per country rather than one set for the workspace, for the reason
        # `holidays.py` exists: the 14th of July is not a British engineer's day
        # off and Boxing Day is not a French one's. The memo is the shape
        # `_capacity_by_assignee` already uses — two countries and one window means
        # two answers, not one WorkspaceNonWorkingDay query per person on the board.
        holidays_by_country = {}

        def holidays_of(country):
            if country not in holidays_by_country:
                holidays_by_country[country] = _holidays_for(slug, country, win_from, win_to)
            return holidays_by_country[country]

        people = []
        hidden = 0
        for user_id in known_ids:
            user = users.get(user_id)
            if not user:
                continue
            aggregate = counts.get(user_id, {})
            profile = roster.get(user_id, {})
            leave = profile.get("leave", [])
            owned = by_user.get(user_id, [])

            if not owned and not aggregate.get("assigned") and not include_empty:
                hidden += 1
                continue

            # Clamped to the window before the sweep. Clamping can only SHRINK a
            # range, so it can never invent an overlap — and it bounds the day-count
            # loop, which a task dated to 2035 otherwise would not.
            windows = []
            for issue_id in owned:
                item = item_by_id.get(issue_id)
                if not item or not item["start_date"] or not item["target_date"]:
                    continue
                # Waiting on a supplier is not being busy. See `supplied` above.
                if item["supplied"]:
                    continue
                low, high = sorted((item["start_date"], item["target_date"]))
                low, high = max(low, win_from), min(high, win_to)
                if high < low:
                    continue
                windows.append((low, high, issue_id))

            holidays = holidays_of(profile.get("work_country") or DEFAULT_COUNTRY)
            overlaps = _overlap_regions(windows, _working_day_test(holidays, leave))
            extra = undrawable.get(user_id, {})
            people.append(
                {
                    "user_id": user_id,
                    "name": user.display_name or user.first_name or user.email or "Unnamed",
                    "email": user.email or "",
                    "avatar": getattr(user, "avatar_url", None) or user.avatar,
                    "is_unassigned": False,
                    "is_active_member": user_id in active_member_ids,
                    "assigned": aggregate.get("assigned", 0),
                    "overdue": aggregate.get("overdue", 0),
                    "due_week": aggregate.get("due_week", 0),
                    "points": aggregate.get("points") or 0,
                    "days_per_week": profile.get("days_per_week", 5),
                    "roles": profile.get("roles", []),
                    "leave": [{"start": start, "end": end} for start, end in leave],
                    "item_ids": owned,
                    "dated_count": len(windows),
                    "partial_count": extra.get("partial", 0),
                    "undated_count": extra.get("undated", 0),
                    "conflict_count": len(overlaps),
                    "conflict_days": sum(o["days"] for o in overlaps),
                    "overlaps": overlaps,
                }
            )

        # Conflicts first, and by how bad they are — the whole point of the view is
        # that a double-booking must be impossible to scroll past.
        people.sort(
            key=lambda p: (
                -p["conflict_count"],
                -p["conflict_days"],
                -p["dated_count"],
                -p["assigned"],
                (p["name"] or "").lower(),
            )
        )

        if unassigned_ids or unowned_undated:
            people.append(
                {
                    "user_id": UNASSIGNED_ROW_ID,
                    "name": "Unassigned",
                    "email": "",
                    "avatar": None,
                    "is_unassigned": True,
                    "is_active_member": True,
                    "assigned": len(unassigned_ids) + unowned_undated,
                    "overdue": 0,
                    "due_week": 0,
                    "points": 0,
                    "days_per_week": 5,
                    "roles": [],
                    "leave": [],
                    "item_ids": unassigned_ids,
                    "dated_count": sum(
                        1
                        for i in unassigned_ids
                        if item_by_id[i]["start_date"] and item_by_id[i]["target_date"]
                    ),
                    "partial_count": sum(
                        1
                        for i in unassigned_ids
                        if bool(item_by_id[i]["start_date"]) != bool(item_by_id[i]["target_date"])
                    ),
                    "undated_count": unowned_undated,
                    # Never overlap-checked: work with no owner is not one pair of
                    # hands, so two of it at once is a staffing question, not a clash.
                    "conflict_count": 0,
                    "conflict_days": 0,
                    "overlaps": [],
                }
            )

        return Response(
            {
                "window": {"from": win_from, "to": win_to},
                "today": today,
                # The SHADING, which is one shared axis and therefore cannot be
                # anybody's personal calendar: the workspace's own closures plus
                # the default country's statutory days. The per-person answer is
                # the one the conflict sweep above uses, where it belongs.
                #
                # Still filtered to the window because `_holidays_for` range-limits
                # only the computed half — the hand-entered closures come back in
                # full, and a chart does not need the ones it cannot draw.
                "holidays": sorted(
                    d for d in holidays_of(DEFAULT_COUNTRY) if win_from <= d <= win_to
                ),
                "people": people,
                "items": items,
                "hidden_people_count": hidden,
                "truncated": truncated,
            },
            status=status.HTTP_200_OK,
        )


def _may_publish(request, project):
    """Who may put a project's schedule outside the login.

    The project lead, a project admin, or a workspace admin. Deliberately NOT any
    member: publishing is irreversible in the only way that matters — whoever read
    the page has read it, and revoking afterwards cannot take that back.
    """
    if project.project_lead_id and str(project.project_lead_id) == str(request.user.id):
        return True
    if ProjectMember.objects.filter(
        project_id=project.id, member=request.user, is_active=True, role=ROLE.ADMIN.value
    ).exists():
        return True
    return WorkspaceMember.objects.filter(
        workspace_id=project.workspace_id, member=request.user, is_active=True, role=ROLE.ADMIN.value
    ).exists()


def _public_timeline_payload(project):
    """Everything the public page shows, built field by field.

    Written as an explicit whitelist rather than a serializer with `exclude`: an
    exclude list starts leaking the day someone adds a field upstream, and the
    fields next door here are assignees, rates and expenses.

    Deliberately absent: assignees, budgets, expenses, rates, estimates,
    priorities, descriptions, comments, artifact links (they point into the wiki
    and Drive), state NAMES (a custom state can read "blocked on funder" — the
    group is enough to colour a bar), and every other project.
    """
    schedule = ProjectSchedule.objects.filter(project_id=project.id).first()

    issues = list(
        Issue.issue_objects.filter(project_id=project.id)
        .filter(Q(start_date__isnull=False) | Q(target_date__isnull=False))
        .values("id", "name", "start_date", "target_date", "state__group")
    )
    milestones = {
        str(m.issue_id): m for m in IssueMilestone.objects.filter(issue__project_id=project.id)
    }

    items = []
    for row in issues:
        milestone = milestones.get(str(row["id"]))
        items.append(
            {
                # `label` exists for exactly this: the internal name is written for
                # the team, and a funder reads a different one.
                "name": (milestone.label or row["name"]) if milestone else row["name"],
                "start_date": row["start_date"],
                "target_date": row["target_date"],
                "state_group": row["state__group"],
                "milestone": {"kind": milestone.kind} if milestone else None,
            }
        )
    # Undated items are filtered out above, so both keys below are always a date.
    items.sort(key=lambda i: (i["start_date"] or i["target_date"], i["target_date"] or i["start_date"]))

    return {
        "project": {
            "name": project.name,
            "start_date": schedule.start_date if schedule else None,
            "target_date": schedule.target_date if schedule else None,
        },
        "items": items,
    }


def _public_link_json(link):
    if not link:
        return None
    return {
        "anchor": link.anchor,
        "created_at": link.created_at,
        "created_by_name": (link.created_by.display_name if link.created_by else None),
    }


class ProjectPublicTimelineEndpoint(BaseAPIView):
    """Create, read and revoke one project's public schedule link."""

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        link = ProjectPublicTimeline.objects.filter(
            project_id=project_id, revoked_at__isnull=True
        ).select_related("created_by").first()
        return Response(
            {
                "link": _public_link_json(link),
                "may_publish": _may_publish(request, project),
                # So the dialog can state how many bars go out, rather than asking
                # someone to publish first and look afterwards.
                "item_count": len(_public_timeline_payload(project)["items"]),
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        if not _may_publish(request, project):
            return Response(
                {"error": "Only the project lead or an admin can publish this project"},
                status=status.HTTP_403_FORBIDDEN,
            )
        existing = (
            ProjectPublicTimeline.objects.filter(project_id=project_id, revoked_at__isnull=True)
            .select_related("created_by")
            .first()
        )
        if existing:
            # A second click hands back the live link rather than minting a new
            # anchor: a fresh one would silently kill a URL already sitting in
            # somebody's inbox.
            return Response(_public_link_json(existing), status=status.HTTP_200_OK)
        try:
            link = ProjectPublicTimeline.objects.create(project_id=project_id, created_by=request.user)
        except IntegrityError:
            # Two clicks landing together both pass the check above and both try to
            # insert; the partial unique index rejects the loser. That is the
            # constraint doing its job, not an error worth showing — hand back the
            # link the winner created.
            existing = (
                ProjectPublicTimeline.objects.filter(project_id=project_id, revoked_at__isnull=True)
                .select_related("created_by")
                .first()
            )
            if not existing:
                raise
            return Response(_public_link_json(existing), status=status.HTTP_200_OK)
        return Response(_public_link_json(link), status=status.HTTP_201_CREATED)

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def delete(self, request, slug, project_id):
        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        if not _may_publish(request, project):
            return Response(
                {"error": "Only the project lead or an admin can revoke this link"},
                status=status.HTTP_403_FORBIDDEN,
            )
        # Revoked, never deleted: the row is the only record that the link existed,
        # who published it, and when it stopped working.
        updated = ProjectPublicTimeline.objects.filter(
            project_id=project_id, revoked_at__isnull=True
        ).update(revoked_at=timezone.now(), revoked_by=request.user)
        if not updated:
            return Response({"error": "No live link for this project"}, status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)


class WorkspacePublicTimelinesEndpoint(BaseAPIView):
    """Every live public link in the workspace, in one place.

    A link with no expiry that nobody can enumerate is a link nobody remembers to
    revoke. This makes "what of ours is readable without a login" answerable in
    one look.
    """

    # Members and admins, NOT guests. This list names every published project in
    # the workspace, and a guest is an outside collaborator scoped to the one
    # project they were invited to — handing them the full project list would be
    # the leak this page exists to prevent.
    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def get(self, request, slug):
        links = (
            ProjectPublicTimeline.objects.filter(
                project__workspace__slug=slug,
                revoked_at__isnull=True,
                # A soft-deleted project's link is dead to readers already; listing
                # it here would just be a row nobody can act on.
                project__deleted_at__isnull=True,
            )
            .select_related("project", "created_by")
            .order_by("-created_at")
        )
        # Every member sees the whole list, including projects they are not in: a
        # link outside the login is everyone's business, and hiding rows would
        # defeat the point. Only the project NAME and who published it appear —
        # never the project's contents.
        return Response(
            {
                "links": [
                    {
                        "project_id": str(link.project_id),
                        "project_name": link.project.name,
                        "anchor": link.anchor,
                        "created_at": link.created_at,
                        "created_by_name": (link.created_by.display_name if link.created_by else None),
                    }
                    for link in links
                ]
            },
            status=status.HTTP_200_OK,
        )


class PublicTimelineEndpoint(BaseAPIView):
    """The page itself, read with no account.

    The anchor is the only credential, so this view never accepts a project id or
    a workspace slug from the caller: every field it returns is derived from the
    row the anchor resolves to.
    """

    permission_classes = [AllowAny]

    def get(self, request, anchor):
        link = ProjectPublicTimeline.objects.filter(anchor=anchor).first()
        if not link:
            return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        # Resolved through the default manager rather than `link.project`, and NOT
        # with select_related: a FK traversal is a plain join, so it applies no
        # manager and happily returns a SOFT-DELETED project. Project.objects is a
        # SoftDeletionManager, so asking it is what makes deleting a project take
        # its public page down with it — and it keeps doing so if upstream adds
        # another state later, which enumerating the states here would not.
        project = Project.objects.filter(id=link.project_id, archived_at__isnull=True).first()
        if not link.is_live or project is None:
            # 410 rather than 404: whoever holds this URL already knew the page
            # existed, so saying "it was turned off" tells them nothing new and
            # saves them chasing a link they think is merely broken.
            return Response({"error": "This link has been revoked"}, status=status.HTTP_410_GONE)
        return Response(_public_timeline_payload(project), status=status.HTTP_200_OK)


class ProjectAiSprintTasksEndpoint(BaseAPIView):
    """Propose the work for one sprint from a sentence, and hand it back UNSAVED.

    The setup wizard could only ever offer the catalogue's tasks. That is the
    right default for a whole project — a V-cycle has a known shape — but it is
    the wrong tool for "add a sprint to this project", where the work is whatever
    this fortnight happens to be about and no catalogue can know it.

    The defaults are passed IN rather than replaced: a team that always runs a
    planning session and a review still wants those, and a model told nothing
    about them cheerfully invents "Sprint Planning Meeting" beside the one
    already on the list. It is told which ones are already there and asked to add
    to them, not to restate them.

    Nothing here writes, like every other assistant endpoint in this app: the
    wizard shows the result with each row editable and removable, and only the
    human's Create makes anything.
    """

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        context = str(request.data.get("context") or "").strip()[:2000]
        if not context:
            return Response(
                {"error": "Say what this sprint is about first"}, status=status.HTTP_400_BAD_REQUEST
            )

        raw_defaults = request.data.get("defaults") or []
        if not isinstance(raw_defaults, list):
            raw_defaults = []
        defaults = [str(d).strip()[:255] for d in raw_defaults if str(d).strip()][:40]

        try:
            wanted = int(request.data.get("count") or 8)
        except (TypeError, ValueError):
            wanted = 8
        # A sprint nobody can read in one screen is a sprint nobody plans from.
        wanted = max(1, min(wanted, 20))

        from .ai import chat_json, resolve_config

        config = resolve_config(project.workspace_id)
        if not config:
            return Response(
                {"error": "No AI provider is configured for this workspace."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        roles = ", ".join(value for value, _ in PROJECT_ROLES)
        # The project's own register, same reasoning as the draft endpoint: a
        # firmware sprint and a field season use the same words differently.
        siblings = list(
            Issue.issue_objects.filter(project_id=project_id)
            .order_by("-created_at")
            .values_list("name", flat=True)[:15]
        )

        system = (
            "You plan one sprint for a conservation-technology engineering team "
            "(GPS and satellite wildlife trackers, thermal cameras, field deployments). "
            "Answer with a single JSON object and nothing else. One key, tasks: an "
            "array of objects with name (short imperative, under 80 characters), "
            f"role (exactly one of: {roles}), and estimate_days (integer working days, 1-15). "
            f"Return at most {wanted} tasks. "
            "Each task must be something one person could finish inside a single sprint; "
            "split anything larger. Do not invent a delivery date, an assignee, or a "
            "dependency. Prefer fewer, real tasks over padding the list to the maximum."
        )

        parts = [f"The sprint is about: {context}"]
        if defaults:
            # Named explicitly so the model adds to them instead of restating them
            # under a slightly different name, which is what produces two planning
            # sessions on the same board.
            parts.append(
                "These tasks are ALREADY on the sprint and must not be repeated or "
                "reworded: " + "; ".join(defaults)
            )
        if siblings:
            parts.append("Recent work items in this project, for vocabulary only: " + "; ".join(siblings))

        data, error = chat_json(config, system, "\n\n".join(parts))
        if error:
            return Response({"error": error}, status=status.HTTP_502_BAD_GATEWAY)

        tasks = []
        seen = {d.strip().lower() for d in defaults}
        for row in (data or {}).get("tasks") or []:
            if not isinstance(row, dict):
                continue
            name = str(row.get("name") or "").strip()[:255]
            if not name:
                continue
            # The instruction not to repeat a default is a request, not a
            # guarantee; this is what makes it one.
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            role = canonical_role(row.get("role"))
            try:
                days = int(row.get("estimate_days") or 3)
            except (TypeError, ValueError):
                days = 3
            tasks.append({"name": name, "role": role, "estimate_days": max(1, min(days, 15))})
            if len(tasks) >= wanted:
                break

        return Response({"tasks": tasks}, status=status.HTTP_200_OK)


class IssueEffortEndpoint(BaseAPIView):
    """How much work a task is, in person-days.

    Deliberately separate from Plane's estimate points. Points are a team-relative
    currency that refuses to convert into time, which is right for a sprint board
    and useless for the two questions this fork actually has: how long should this
    bar be when nobody typed a date, and what does the work cost at a per-day rate.

    Setting an effort never moves a date on its own. The suggestion is returned and
    the caller decides — the same contract every assistant surface here follows,
    because a bar that silently changed length the moment somebody recorded an
    estimate is a bar nobody trusts afterwards.

    MONEY_ROLES on the WRITE, and only on the write. Days are one of the two
    numbers labour cost is made of — `_labour_cost` multiplies them by the
    discipline's hourly rate — so a guest 403'd from the budget who could POST
    `{"days": 999}` was still moving the figure in the funder's printed annex, one
    step further back. The READ stays VIEWER_ROLES: an estimate on its own is not
    an amount, and without the rate card (MONEY_ROLES, workspace-scoped) it cannot
    be turned into one. A guest reading the plan is entitled to know how big the
    work is; they are not entitled to change it.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id, issue_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        from .models import IssueEffort

        row = IssueEffort.objects.filter(issue_id=issue_id).first()
        issue = Issue.issue_objects.filter(id=issue_id, project_id=project_id).values(
            "start_date", "target_date"
        ).first()
        if not issue:
            return Response({"error": "Work item not found in this project"}, status=status.HTTP_404_NOT_FOUND)

        days = float(row.days) if row else None
        return Response(
            {
                "days": days,
                # What it actually took, when somebody has said. Separate from the
                # estimate so both survive: replacing one with the other loses the
                # only evidence of how good the estimate was.
                "actual_days": float(row.actual_days) if row and row.actual_days is not None else None,
                # What the dates already imply, when nobody has recorded an
                # effort. Effort is not duration: a fortnight worked by two people
                # is twenty person-days, not ten — so the span is multiplied by
                # the assignees. Offered as a default the field pre-fills, never
                # written on its own, because the moment two people are on an item
                # the honest number is one only they can give.
                "derived": None if row else _effort_from_dates(issue_id, issue),
                # Only offered when there is nothing to overwrite. A task that
                # already has dates has been decided by a human, and proposing a
                # replacement for it is noise.
                "suggested_dates": _suggest_dates_from_effort(project_id, issue_id, days, issue)
                if days and not (issue["start_date"] and issue["target_date"])
                else None,
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=MONEY_ROLES, level="PROJECT")
    def post(self, request, slug, project_id, issue_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        if not Issue.issue_objects.filter(id=issue_id, project_id=project_id).exists():
            return Response({"error": "Work item not found in this project"}, status=status.HTTP_404_NOT_FOUND)
        from .models import IssueEffort

        # An actual on its own: the finished-task prompt sends only this, and it
        # must not be read as "clear the estimate".
        if "actual_days" in request.data and "days" not in request.data:
            raw_actual = request.data.get("actual_days")
            if raw_actual in (None, ""):
                IssueEffort.objects.filter(issue_id=issue_id).update(actual_days=None)
                return Response({"actual_days": None}, status=status.HTTP_200_OK)
            try:
                actual = round(float(raw_actual), 1)
            except (TypeError, ValueError):
                return Response({"error": "actual_days must be a number"}, status=status.HTTP_400_BAD_REQUEST)
            if not 0 < actual <= 999:
                return Response(
                    {"error": "actual_days must be between 0.1 and 999"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            row = IssueEffort.objects.filter(issue_id=issue_id).first()
            if row:
                row.actual_days = actual
                row.updated_by = request.user
                row.save(update_fields=["actual_days", "updated_by", "updated_at"])
            else:
                # No estimate was ever recorded. The actual becomes both, because
                # a project with an outcome and no estimate should still be able
                # to cost the work.
                IssueEffort.objects.create(
                    issue_id=issue_id, days=actual, actual_days=actual, updated_by=request.user
                )
            return Response({"actual_days": actual}, status=status.HTTP_200_OK)

        # THE LINE, at its sharpest, and the reason the guard is here rather than
        # at the top of the handler: the ESTIMATE is the plan and the ACTUAL is
        # the work. "How big do we say this is" is the lead's answer on a project
        # that has opted in; "how long it actually took me" is the person who did
        # it reporting a fact, and a tool that refuses that report is a tool whose
        # actuals are all missing. The branch above has already returned for an
        # actual sent on its own, so everything from here down is the estimate.
        denied = _plan_guard(request, project_id)
        if denied:
            return denied

        raw = request.data.get("days")
        if raw in (None, ""):
            # Clearing is a real answer: "we no longer claim to know" is different
            # from "zero days", and a stale estimate feeding a capacity figure is
            # worse than no estimate at all.
            IssueEffort.objects.filter(issue_id=issue_id).delete()
            return Response({"days": None}, status=status.HTTP_200_OK)
        try:
            days = round(float(raw), 1)
        except (TypeError, ValueError):
            return Response({"error": "days must be a number"}, status=status.HTTP_400_BAD_REQUEST)
        if not 0 < days <= 999:
            return Response(
                {"error": "days must be between 0.1 and 999"}, status=status.HTTP_400_BAD_REQUEST
            )

        IssueEffort.objects.update_or_create(
            issue_id=issue_id, defaults={"days": days, "updated_by": request.user}
        )
        issue = Issue.issue_objects.filter(id=issue_id).values("start_date", "target_date").first()
        return Response(
            {
                "days": days,
                "suggested_dates": _suggest_dates_from_effort(project_id, issue_id, days, issue)
                if issue and not (issue["start_date"] and issue["target_date"])
                else None,
            },
            status=status.HTTP_200_OK,
        )


def _suggest_dates_from_effort(project_id, issue_id, days, issue):
    """Turn person-days into a start and a target, without writing either.

    Effort is not duration: six person-days is a fortnight for one person and
    three days for two. The divisor is how many people on the roster actually
    hold this item's discipline — which is the same rule the setup planner uses,
    so a task estimated here and a task planned there do not disagree about how
    long the same work takes.

    Weekends are skipped. Public holidays are NOT, deliberately: this is an
    estimate offered for a human to accept or ignore, and pulling a per-person
    holiday calendar in to shift a suggestion by a day would cost a query per
    call to move a number nobody has agreed to yet.
    """
    if not days or days <= 0:
        return None
    from .models import IssueRole

    role = IssueRole.objects.filter(issue_id=issue_id).values_list("role", flat=True).first()
    people = 1
    if role:
        # `roles`, plural, and it is a JSONField holding a list — not `role`.
        #
        # This filtered on `role=role`, a column that does not exist, so Django
        # raised FieldError and the effort endpoint answered 500 on exactly the
        # state the feature is for: an item that HAS a discipline and is MISSING a
        # date, which is the only path that reaches here. The crash was not the
        # damage. On POST the estimate is written before this line runs, so the
        # user saw "Couldn't save the effort — It was not changed", watched the box
        # revert, and the budget charged the new number anyway.
        #
        # Compared case-insensitively in Python rather than with `roles__contains`,
        # because IssueRole.role is free text typed on one screen and the roster's
        # entries are typed on another: "Firmware" and "firmware" are one discipline
        # to every other reader here (`_role_holders` lowercases both sides) and a
        # containment lookup on a JSON array is exact. One query either way — the
        # roster is a project's team, not a table scan.
        wanted = str(role).strip().lower()
        people = max(
            1,
            sum(
                1
                for roles in ProjectTeamMember.objects.filter(project_id=project_id).values_list(
                    "roles", flat=True
                )
                if any(str(r).strip().lower() == wanted for r in (roles or []))
            ),
        )
    # ceil, not round: Python rounds half to EVEN, so round(2.5) is 2 and every
    # half-day estimate on the board would have been quietly under-planned. An
    # estimate that errs long is a late bar; one that errs short is a missed date.
    span = max(1, math.ceil(float(days) / people))

    # Anchor on whichever end is already known, so accepting the suggestion never
    # contradicts a date somebody already typed.
    start = issue.get("start_date")
    target = issue.get("target_date")
    if start and not target:
        return {"start_date": str(start), "target_date": str(_add_working_days(start, span - 1))}
    if target and not start:
        return {"start_date": str(_add_working_days(target, -(span - 1))), "target_date": str(target)}
    begins = timezone.localdate()
    while begins.weekday() >= 5:
        begins += timedelta(days=1)
    return {"start_date": str(begins), "target_date": str(_add_working_days(begins, span - 1))}


def _add_working_days(start, count):
    """`count` working days from `start`, forwards or backwards, weekends skipped.

    Arithmetic, not a walk — `scheduling.add_working_days`, which has the exact
    semantics of the loop that used to be here. The loop took one step per
    calendar day between `start` and the answer, which was a forty-second
    response for a start in 2500 and an `OverflowError` past `date.max`: the
    undated-gap screen reads its default start from the project window, and the
    window's serializer accepted 9999-12-31. The serializer is bounded now too;
    this is the lock that holds for a row already in the database.
    """
    return add_working_days(start, count)


class IssueFixedCostEndpoint(BaseAPIView):
    """A work item that is bought rather than done: a price, a supplier, a wait.

    "Hardware production — six weeks, £4,000 to the supplier" broke every figure
    this fork derives from a plan. The budget costed the item's calendar window as
    about thirty person-days of an internal rate, on top of the invoice somebody
    had already recorded, so the project was billed twice for one thing. The
    capacity bar booked its owner for those six weeks, and the workload timeline
    called it a clash with the work they were actually doing.

    None of that is a new kind of money, and there is none here: the figure is a
    row in the same ProjectExpense ledger the Finance page reads, with `issue`
    saying which item it belongs to. One number, one place.

    READ ONLY, deliberately. This used to accept a POST as well, so a price could
    be typed straight from the work item panel. It no longer can: money is
    entered on the expense form and nowhere else. Two entry points meant two sets
    of fields and two sets of validation for one ledger row, and this one had
    also had to invent a rule for WHICH of an item's several lines it was editing
    — a rule no other screen knew about.

    The read is the other half of that decision. An item whose cost is a
    supplier's invoice still has to SAY so on the screen somebody opens it from,
    or the panel shows no effort, no cost and no explanation, and the only
    conclusion available is that the thing is free.

    MONEY_ROLES: it is a line of the same ledger the Finance page reads, so it
    answers the same people. A guest sees the work item without its price rather
    than the price without the page it belongs to.
    """

    @allow_permission(allowed_roles=MONEY_ROLES, level="PROJECT")
    def get(self, request, slug, project_id, issue_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        issue = Issue.issue_objects.filter(id=issue_id, project_id=project_id).values(
            "name", "start_date", "target_date"
        ).first()
        if not issue:
            return Response({"error": "Work item not found in this project"}, status=status.HTTP_404_NOT_FOUND)

        rows = list(ProjectExpense.objects.filter(issue_id=issue_id, project_id=project_id))
        row = _primary_fixed_cost(rows)
        return Response(
            {
                **_serialize_fixed_cost(row, issue),
                # More than one line can be attached — a purchase request that
                # was approved against this item leaves one too. The panel shows a
                # single line, so it has to be able to say the sheet holds others
                # rather than silently representing the part as the whole.
                "other_lines": max(0, len(rows) - (1 if row else 0)),
            },
            status=status.HTTP_200_OK,
        )


def _primary_fixed_cost(rows):
    """The one line of several that the work item panel shows.

    Prefers the line that stands in for labour, because that is the one whose
    flag changes what the item costs everywhere else; then the largest, which on
    a task with a build and its shipping is the build. Deterministic on purpose —
    a panel that named a different figure depending on query ordering would look
    like it had lost somebody's number.
    """
    if not rows:
        return None
    return sorted(rows, key=lambda r: (not r.replaces_labour, -float(r.total), str(r.id)))[0]


def _serialize_fixed_cost(row, issue):
    """The panel's view of one ledger line, plus the date its lead time implies."""
    lead = row.lead_time_days if row else None
    return {
        "expense_id": str(row.id) if row else None,
        "amount": float(row.amount) if row else None,
        "quantity": float(row.quantity) if row else 1.0,
        "total": float(row.total) if row else None,
        "currency": row.currency if row else "EUR",
        "category": row.category if row else ProjectExpense.SERVICES,
        "planned": row.planned if row else True,
        "supplier": row.supplier if row else "",
        "lead_time_days": lead,
        "replaces_labour": row.replaces_labour if row else True,
        # Offered, never applied — the server does not move dates. Same contract
        # as the effort field: a number that silently redrew somebody's bar the
        # moment they typed it is a number they stop typing.
        "suggested_target": _target_from_lead_time(issue, lead),
    }


def _target_from_lead_time(issue, lead_time_days):
    """Where a supplier's quoted wait lands, from the item's start.

    CALENDAR days, because a factory does not observe our weekends — six weeks is
    forty-two days whatever our calendar says. Only the landing date is nudged
    off a weekend, since a plan that finishes on a Sunday is a plan nobody reads.

    None once the item already has a target: it has been decided by a human, and
    offering to replace it is noise.
    """
    if not lead_time_days or issue.get("target_date"):
        return None
    start = issue.get("start_date") or timezone.localdate()
    landing = start + timedelta(days=int(lead_time_days))
    while landing.weekday() >= 5:
        landing += timedelta(days=1)
    return str(landing)


class GithubSyncNowEndpoint(BaseAPIView):
    """Pull GitHub issues now, instead of waiting for the nightly run.

    The sync itself has existed and run on a schedule; what was missing was the
    ability to ask for it. That matters at exactly the moment somebody cares: a
    lead who has just linked a repo, or who opened an issue on GitHub two minutes
    ago and wants it on the board before the stand-up, has otherwise no answer
    but "tomorrow".

    Runs INLINE rather than through the queue. The caller is watching, and a
    queued job that returns "accepted" tells them nothing about whether the PAT
    is set, the repos are mapped, or anything actually arrived — which are the
    three things that go wrong and the three things they need to see.
    """

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        project = _visible_projects(request, slug).filter(id=project_id).first()
        if not project:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        from .github_sync_task import github_plane_sync

        try:
            # `.run()` on the shared task calls the function body directly: no
            # broker, no worker, and the real return value rather than an id.
            result = github_plane_sync.run()
        except Exception as exc:  # noqa: BLE001 — the reason is shown verbatim
            return Response(
                {"error": f"The sync failed ({exc.__class__.__name__})."},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        if isinstance(result, dict) and result.get("skipped"):
            # A configuration answer, not a failure: 200 with the reason, so the
            # button can say "nothing to do, and here is why" instead of going red.
            # `skipped` stays reserved for exactly these two answers — the caller
            # reads it as "nothing happened at all".
            return Response({"skipped": result["skipped"], "created": 0, "updated": 0}, status=status.HTTP_200_OK)

        # Everything the run distinguishes, because collapsing it to created and
        # updated is how a successful sync came to report "0 created, 0 updated"
        # after capturing 39 issues and filing 11. Those two count only work items
        # written into a project; capturing an issue, routing it to the triage
        # queue, and skipping one somebody dismissed are three other things that
        # happened, and each answers a different worry about whether the button
        # did anything.
        result = result or {}
        return Response(
            {
                "created": result.get("created", 0),
                "updated": result.get("updated", 0),
                "fetched": result.get("fetched", 0),
                "repos": result.get("repos", 0),
                "captured": result.get("captured", 0),
                "filed": result.get("filed", 0),
                "queued": result.get("queued", 0),
                # Items the run would once have moved to the repo's new owner
                # and now leaves where they are; a person moves them on purpose.
                "relocation_refused": result.get("relocation_refused", []),
                "dismissed_skipped": result.get("dismissed_skipped", 0),
                # What the run CLOSED. A state change on somebody's board is the
                # outcome most worth being able to see, and summarising it away
                # would leave a person wondering why an item moved to Done on its
                # own. `close_skipped` is the guards that declined to move one.
                "closed_rows": result.get("closed_rows", 0),
                "closed_items": result.get("closed_items", 0),
                "closed_items_manual": result.get("closed_items_manual", 0),
                "close_skipped": result.get("close_skipped", {}),
                "close_unconfirmed": result.get("close_unconfirmed", 0),
                "close_deferred": result.get("close_deferred", 0),
                # Repos whose issues could not be placed in any workspace. A list
                # of names, not a count: this is a mapping somebody has to fix and
                # they cannot fix what they cannot see. Kept out of `skipped` on
                # purpose, which the caller treats as "nothing to do".
                "skipped_no_workspace": result.get("skipped_no_workspace", []),
                # Repos whose open list came back short, so nothing there could be
                # reconciled. Also names, for the same reason.
                "skipped_partial_fetch": result.get("skipped_partial_fetch", []),
                "skipped": None,
            },
            status=status.HTTP_200_OK,
        )


def _github_untriaged(project_ids):
    """Per project: GitHub-sourced items nobody has finished dealing with.

    "Untriaged" is deliberately not "unread". An issue arrives with a title, a
    link and nothing else — no dates, no owner, not attached to anything. It stops
    being a queue item when somebody has made ANY of those three decisions, which
    is why the test is a disjunction rather than a flag somebody has to remember
    to set. A flag would need maintaining; this reads the work itself.
    """
    # `~Exists`, not `.exclude(issue_assignee__deleted_at__isnull=True)`. On a
    # reverse relation Django turns `isnull=True` into a LEFT JOIN with an IS NULL
    # test, which matches rows that have NO related record at all — so excluding
    # it removed every issue, assigned or not, and the counter read zero forever.
    # Verified against production: 34 GitHub issues, 34 "already assigned", 0 left.
    assigned = IssueAssignee.objects.filter(issue_id=OuterRef("id"), deleted_at__isnull=True)
    rows = (
        Issue.issue_objects.filter(project_id__in=list(project_ids), external_source="github")
        .filter(start_date__isnull=True, target_date__isnull=True, parent__isnull=True)
        .filter(~Exists(assigned))
        # Finished work is not a gap. The sync now moves a work item to done when
        # its GitHub issue closes, and without this the counter would answer
        # "still untriaged" about the very items it had just closed — nagging
        # somebody to date and assign work nobody is going to do.
        .exclude(state__group__in=("completed", "cancelled"))
        .values("project_id")
        .annotate(n=Count("id", distinct=True))
    )
    return {str(r["project_id"]): r["n"] for r in rows}


class GithubTriageEndpoint(BaseAPIView):
    """How much GitHub work is still sitting untouched, and where.

    Two readings from one call, because they are the same question at two
    altitudes: the workspace total belongs on Home, where somebody decides
    whether to spend the morning on it, and the per-project split belongs beside
    each project, where somebody can actually act.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        projects = _visible_projects(request, slug).filter(archived_at__isnull=True)
        by_project = _github_untriaged(projects.values_list("id", flat=True))
        names = {str(p["id"]): p["name"] for p in projects.values("id", "name")}
        rows = [
            {"project_id": pid, "project_name": names.get(pid, ""), "untriaged": n}
            for pid, n in by_project.items()
            if n
        ]
        rows.sort(key=lambda r: -r["untriaged"])
        return Response(
            {"total": sum(r["untriaged"] for r in rows), "projects": rows},
            status=status.HTTP_200_OK,
        )


def _cost_by_cycle(project_id, labour_by_cycle, expense_by_cycle, currency, unconvertible):
    """What each sprint costs, and what falls outside every one of them.

    The Finance page could read a project by discipline and by calendar month.
    Neither is a unit anybody commits to: a month is an accounting artefact and a
    discipline has no dates. A cycle is what a manager promises a funder and what
    they review at the end of, so it is the grain a budget conversation actually
    happens in.

    Both halves arrive already converted into the allocation's currency, because
    a reader compares these rows against each other — bar against bar — and two
    rows in two currencies have no comparable length. The recorded amounts are
    untouched and still in `expenses` and `labour` beside this.

    Three decisions worth stating:

    - The unsprinted bucket is always reported when it holds anything, and never
      folded into a total. Work nobody has put in a sprint is the single most
      useful thing on this chart: it is either work about to arrive unannounced
      or work somebody has quietly stopped tracking.
    - Archived cycles stay. The Sprints page hides them because they are done
      being planned; money they consumed did not stop having been spent, and
      dropping them here would silently reclassify their cost as unsprinted.
      They are flagged so a reader can tell.
    - `items` counts the work items in the cycle, not the costed ones. A sprint
      showing "9 items · nothing" is a sprint whose items carry no dates or no
      discipline — which the warnings panel above already names, and which a
      count of only the costed items would have hidden.
    """
    # Counted from the same set the money comes from — `_costed_issues`, which keeps
    # archived items. It used to count from `Issue.issue_objects`, which drops them:
    # a finished sprint whose items had all been auto-archived would have reported
    # its cost against "0 items", and a row that says a sprint holds nothing while
    # charging four thousand euros to it explains neither figure.
    rows = list(
        Cycle.objects.filter(project_id=project_id)
        .order_by("start_date", "created_at")
        .values("id", "name", "start_date", "end_date", "archived_at")
    )
    # One row, for one field: `cycle_day` needs the project's timezone to turn a
    # stored instant back into the day somebody typed. Fetched here rather than
    # taken as an argument because this function is called with a project ID —
    # by the budget endpoint and by `test_cost_by_cycle.py` — and widening the
    # signature would break a caller to save a query the endpoint already makes
    # several of.
    project = Project.objects.filter(id=project_id).only("timezone").first()

    # Grouped, not one query per cycle — and counted from the JOIN TABLE, not
    # through the issue's multi-valued relation.
    #
    # `_costed_issues(...).filter(issue_cycle__deleted_at__isnull=True)` read as
    # a LEFT JOIN with a null key for unsprinted items, and it was one — for an
    # item that had NEVER been in a sprint. An item REMOVED from a sprint has a
    # join row with `deleted_at` set; the filter dropped that row, the item came
    # back under no key at all, and its money — computed through
    # `CycleIssue.objects`, which hides deleted rows — landed under "Not in any
    # sprint" while its count did not. "0 items · €4,000", on production.
    #
    # So: live join rows grouped by cycle, and the unsprinted bucket is every
    # costed item with no live join row to a live cycle. An item may still sit
    # in two cycles and count in both, so the group totals can exceed the
    # project's item count — which is why this never subtracts.
    costed = _costed_issues(project_id)
    live_joins = CycleIssue.objects.filter(issue__in=costed, deleted_at__isnull=True)
    grouped = {
        r["cycle_id"]: r["n"]
        for r in live_joins.values("cycle_id").annotate(n=Count("issue_id", distinct=True))
    }
    live_cycles = {row["id"] for row in rows}
    items_by_cycle = {key: n for key, n in grouped.items() if key in live_cycles}
    # Never in a sprint, taken out of every sprint, or claimed only by a cycle
    # that no longer exists — a soft-deleted cycle leaves its join rows behind,
    # and an item whose only sprint has been deleted is, for every purpose this
    # chart has, unsprinted.
    if live_cycles:
        placed = live_joins.filter(cycle_id__in=live_cycles).values("issue_id")
        loose_items = costed.exclude(id__in=placed).count()
    else:
        loose_items = costed.count()

    def fold(bucket):
        """Money against a cycle nobody can see any more belongs to nobody.

        The caller keyed on whatever the join table said, which still names
        soft-deleted cycles. Left as-is, that money would simply vanish off this
        chart — the one failure mode a budget screen may not have.
        """
        out = {}
        for key, value in bucket.items():
            out.setdefault(key if key in live_cycles else None, 0.0)
            out[key if key in live_cycles else None] += value
        return out

    labour_by_cycle = fold(labour_by_cycle)
    expense_by_cycle = fold(expense_by_cycle)

    cycles = []
    for row in rows:
        labour = round(labour_by_cycle.get(row["id"], 0.0), 2)
        expense = round(expense_by_cycle.get(row["id"], 0.0), 2)
        # Cycles store datetimes where the rest of this app stores dates, so the
        # day has to be read back in the project's own timezone — see `cycle_day`.
        # These two are the Finance per-sprint table and the printed cost annex; a
        # boundary off by a day here is a boundary off by a day in front of a
        # funder, on the one page where nobody can check it against anything.
        began = cycle_day(row, project, "start_date")
        ended = cycle_day(row, project, "end_date")
        cycles.append(
            {
                "cycle_id": str(row["id"]),
                "name": row["name"],
                "start_date": began.isoformat() if began else None,
                "end_date": ended.isoformat() if ended else None,
                "archived": row["archived_at"] is not None,
                "labour": labour,
                "expense": expense,
                "amount": round(labour + expense, 2),
                "items": items_by_cycle.get(row["id"], 0),
            }
        )

    loose_labour = round(labour_by_cycle.get(None, 0.0), 2)
    loose_expense = round(expense_by_cycle.get(None, 0.0), 2)
    if loose_labour or loose_expense or loose_items:
        cycles.append(
            {
                # Null rather than a sentinel string: there is no cycle to link to,
                # and a client that keys on this must not be able to route to one.
                "cycle_id": None,
                "name": "Not in any sprint",
                "start_date": None,
                "end_date": None,
                "archived": False,
                "labour": loose_labour,
                "expense": loose_expense,
                "amount": round(loose_labour + loose_expense, 2),
                "items": loose_items,
            }
        )

    return {
        "cycles": cycles,
        # The currency every figure above was converted into, so the client
        # formats them rather than assuming the allocation's.
        "currency": currency,
        # Currencies the EUR/GBP pair cannot reach. Their money is in `expenses`
        # and `labour` as recorded; only this chart cannot place it.
        "unconvertible": list(unconvertible),
    }


def _spend_rhythm(
    expense_by_month,
    labour_by_month,
    allocated,
    committed,
    target_date,
    currency,
    unconvertible,
    today=None,
):
    """Monthly cost, the rate that would still fit, and when the money runs out.

    `today` is the caller's day. With it, `rate` is taken only from months up
    to and including the current one — `labour_by_month` is keyed on task END
    dates, and a plan has those in the future, so without it the "current
    rate" was the mean of three months that had not happened yet and
    `exhausted_on` extrapolated the plan rather than the burn. Future months
    stay in `months` for the chart. None keeps every month in the rate (the
    pure tests, and any caller with no calendar to speak of).

    This is the only part of the budget view that turns a figure into a decision.
    "60% spent" is healthy at month eight of twelve and a crisis at month three,
    and every percentage renders those identically.

    Three numbers, each with a reason to be separate:

    - `months` is what the project cost, month by month. Gaps are filled with
      zero rather than skipped: a month with no spend is a fact about the
      project, and a chart that omits it makes a stop-start pattern look steady.
    - `sustainable` is what could be spent per month from now to the target date
      and still land on the allocation. It is the line a bar is read against.
    - `exhausted_on` is where the CURRENT rate lands. Null when there is no
      allocation, no history, or the rate is zero — three different "we cannot
      say", none of which should render as a date.

    The rate is the mean of the last three months WITH spend, not of the last
    three calendar months. A project that bought nothing in August is not a
    project whose rate fell by a third; it is a project that bought nothing in
    August.

    The two halves arrive separately and stay separately reported inside each
    month. `amount` is their sum because the rate arithmetic needs one figure,
    but `labour` and `expense` travel beside it so the chart can show which is
    which — an estimate derived from a plan and a number somebody has a receipt
    for are not the same kind of fact, and a bar that blends them silently gives
    the estimate the receipt's authority.
    """
    from datetime import date as _date

    months = []
    keys = sorted(set(expense_by_month) | set(labour_by_month))
    if keys:
        first_y, first_m = (int(x) for x in keys[0].split("-"))
        last_y, last_m = (int(x) for x in keys[-1].split("-"))
        y, m = first_y, first_m
        while (y, m) <= (last_y, last_m):
            key = f"{y}-{m:02d}"
            labour = round(labour_by_month.get(key, 0.0), 2)
            expense = round(expense_by_month.get(key, 0.0), 2)
            months.append(
                {
                    "month": key,
                    "amount": round(labour + expense, 2),
                    "labour": labour,
                    "expense": expense,
                }
            )
            m += 1
            if m > 12:
                y, m = y + 1, 1

    # The rate reads only months that have happened (see the docstring on
    # `today`); the chart keeps the rest.
    cutoff = f"{today.year}-{today.month:02d}" if today is not None else None
    spent_months = [
        row["amount"]
        for row in months
        if row["amount"] > 0 and (cutoff is None or row["month"] <= cutoff)
    ]
    recent = spent_months[-3:]
    rate = round(sum(recent) / len(recent), 2) if recent else None
    if today is None:
        today = timezone.localdate()

    remaining = None if allocated is None else allocated - committed

    # Whole months left, floored at zero: a target date in the past leaves no
    # runway, and a negative divisor would produce a sustainable rate above the
    # money that exists.
    months_left = None
    if target_date:
        months_left = max(0, (target_date.year - today.year) * 12 + (target_date.month - today.month))

    sustainable = None
    if remaining is not None and months_left:
        sustainable = round(remaining / months_left, 2)

    exhausted_on = None
    if remaining is not None and rate and rate > 0 and remaining > 0:
        months_of_runway = int(remaining // rate)
        # `date()` refuses a year past 9999, and this arithmetic reaches one
        # easily. `rate` is the mean of the last three months WITH spend, so a
        # single €1 test line after a quiet stretch is a rate of €1 — against
        # €100,000 remaining that is 100,000 months, the year 10,359, and a
        # ValueError out of a helper nothing catches. It would 500 the whole
        # budget payload: the allocation, the labour, the ledger and the funder
        # report all travel in the same response.
        #
        # None rather than a clamped date. "The budget runs out around the year
        # 9999" is not a reading anybody can act on, and the honest statement is
        # that at this rate it does not run out on any horizon this project has.
        # `months_left` two lines up already floors itself for the mirror-image
        # reason; this is the ceiling it was missing.
        if months_of_runway <= (_date.max.year - today.year) * 12:
            y = today.year + (today.month - 1 + months_of_runway) // 12
            m = (today.month - 1 + months_of_runway) % 12 + 1
            exhausted_on = str(_date(y, m, 1))

    return {
        "months": months,
        "rate": rate,
        "sustainable": sustainable,
        "months_left": months_left,
        "exhausted_on": exhausted_on,
        # True only when both are known AND the current rate exceeds what fits.
        # Missing either one is not "on track", it is "no opinion".
        "over_rate": bool(rate and sustainable and rate > sustainable),
        # The currency every figure above is in, so the client formats them rather
        # than assuming the allocation's — it was assuming, and it was right only
        # by luck.
        "currency": currency,
        # Rates held in a currency this pair cannot reach. Their days are still in
        # the labour breakdown; only the timeline cannot place them.
        "unconvertible": list(unconvertible),
    }


class IssueRoleEndpoint(BaseAPIView):
    """Which discipline a work item belongs to, and who that implies.

    The role has existed since the setup wizard was written and only the wizard
    could ever write one — no screen, no endpoint. So a project set up by hand had
    eight dated tasks, ten priced roles, and not a single task that knew which
    discipline it was: no cost, no per-role breakdown, no capacity.

    Role and assignee are two answers to the same question at different times.
    Early on you know the discipline and not the person; later you know the person
    and the discipline follows from them. So each infers the other, and neither
    overwrites a human's answer:

    - Setting a ROLE assigns the person who holds it, but only when exactly one
      person on the roster does. Two candidates is a choice, not a default, and
      picking one would put work on somebody's plate that nobody gave them.
    - Setting an ASSIGNEE adopts their role, but only when they hold exactly one
      and the item has none. Somebody who wears three hats has not told you which
      one this task is.

    MONEY_ROLES on the WRITE, for the same reason as IssueEffortEndpoint: the
    discipline is the key `_labour_cost` looks the hourly rate up by, so setting
    it is the other lever on what the project is reported to cost. Reading it
    stays VIEWER_ROLES — a word like "embedded firmware" is not a rate.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id, issue_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        # Bound to the project, not merely to a project the caller can see. This
        # GET filtered on the issue id alone, so passing a project one is a member
        # of together with an issue id from any other project — including a Secret
        # one — returned that item's discipline. The POST below already binds
        # correctly; the read did not. See `test_project_issue_binding.py`, which
        # walks the URLconf so the next endpoint written cannot repeat it.
        if not Issue.issue_objects.filter(id=issue_id, project_id=project_id).exists():
            return Response({"error": "Work item not found in this project"}, status=status.HTTP_404_NOT_FOUND)

        role = IssueRole.objects.filter(issue_id=issue_id).values_list("role", flat=True).first()
        return Response(
            {
                "role": role,
                # The inference the other way round: an item with no discipline
                # whose one assignee holds exactly one is not ambiguous, so the
                # field offers it. Offered, not applied — writing a discipline
                # because somebody was assigned would put a word on the record
                # that no human chose, and every cost figure keys on it.
                "inferred": None if role else _role_from_assignees(project_id, issue_id),
                # The disciplines this project can actually route work to: the
                # roster's own, plus the standard vocabulary so a project with an
                # empty roster is not offered an empty list.
                "options": _project_role_options(project_id),
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=MONEY_ROLES, level="PROJECT")
    def post(self, request, slug, project_id, issue_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        if not Issue.issue_objects.filter(id=issue_id, project_id=project_id).exists():
            return Response({"error": "Work item not found in this project"}, status=status.HTTP_404_NOT_FOUND)
        # The discipline decides which rate the cost annex multiplies and which
        # half of the roster the item is counted against. Named in the setting.
        denied = _plan_guard(request, project_id)
        if denied:
            return denied

        role = str(request.data.get("role") or "").strip()[:80]
        if not role:
            # Clearing is a real answer. "We no longer say" is not "unassigned".
            IssueRole.objects.filter(issue_id=issue_id).delete()
            return Response({"role": None, "assigned": None}, status=status.HTTP_200_OK)

        IssueRole.objects.update_or_create(issue_id=issue_id, defaults={"role": role})

        # Who holds this discipline on this project, and has a Plane account to
        # be assigned with.
        holders = list(
            ProjectTeamMember.objects.filter(project_id=project_id, member_id__isnull=False)
            .filter(roles__contains=[role])
            .values_list("member_id", flat=True)
        )
        assigned = None
        if len(holders) == 1 and not IssueAssignee.objects.filter(
            issue_id=issue_id, deleted_at__isnull=True
        ).exists():
            # Only onto an EMPTY item. Adding somebody beside an existing assignee
            # because a role was set would be the tool making a staffing decision
            # nobody asked it to make.
            issue = Issue.objects.filter(id=issue_id).values("workspace_id", "project_id").first()
            IssueAssignee.objects.get_or_create(
                issue_id=issue_id,
                assignee_id=holders[0],
                defaults={"workspace_id": issue["workspace_id"], "project_id": issue["project_id"]},
            )
            assigned = str(holders[0])

        return Response({"role": role, "assigned": assigned}, status=status.HTTP_200_OK)


def _project_role_options(project_id):
    """The roster's disciplines first, then this project's own, then the standard
    vocabulary.

    The project's own come second rather than last because a discipline somebody
    deliberately added to this project is a better guess than a generic one, and
    it has to appear at all: before this, a discipline nobody held yet could be
    created and then not be offered anywhere.
    """
    seen, options = set(), []
    for roles in ProjectTeamMember.objects.filter(project_id=project_id).values_list("roles", flat=True):
        for role in roles or []:
            key = str(role).strip().lower()
            if key and key not in seen:
                seen.add(key)
                options.append(str(role).strip())
    for name in ProjectDiscipline.objects.filter(project_id=project_id).values_list("name", flat=True):
        key = str(name).strip().lower()
        if key and key not in seen:
            seen.add(key)
            options.append(str(name).strip())
    for value, _label in PROJECT_ROLES:
        if value not in seen:
            seen.add(value)
            options.append(value)
    return options


def _roles_from_assignees(project_id, issue_ids):
    """{issue_id: discipline} for MANY items, in two queries whatever the count.

    Silent on anything ambiguous, and the ambiguity is the point: two assignees,
    or one who wears three hats, is a person who has not told you which hat this
    task is. Guessing there is how a rate lands on the wrong trade.

    Plural because the singular version was being called from inside a response
    comprehension over an unsliced queryset — the discipline-gap endpoint spent 84
    queries answering one request, 77 of them byte-identical. That endpoint exists
    to list every dated item with no discipline, so its row count IS the size of
    the problem it reports: the worse the project's data, the more queries it ran.
    """
    ids = [str(i) for i in issue_ids]
    if not ids:
        return {}

    by_issue = defaultdict(list)
    for issue_id, assignee_id in IssueAssignee.objects.filter(
        issue_id__in=ids, deleted_at__isnull=True
    ).values_list("issue_id", "assignee_id"):
        by_issue[str(issue_id)].append(assignee_id)

    # Exactly one assignee, or there is nothing to infer from.
    lone = {issue_id: holders[0] for issue_id, holders in by_issue.items() if len(holders) == 1}
    if not lone:
        return {}

    # First row per member wins, under the model's own ordering — the same row
    # `.first()` used to pick, so an instance with a duplicated roster entry keeps
    # answering exactly as it did.
    role_of_member = {}
    for member_id, roles in ProjectTeamMember.objects.filter(
        project_id=project_id, member_id__in=set(lone.values())
    ).values_list("member_id", "roles"):
        key = str(member_id)
        if key in role_of_member:
            continue
        cleaned = [str(r).strip() for r in (roles or []) if str(r).strip()]
        role_of_member[key] = cleaned[0] if len(cleaned) == 1 else None

    return {issue_id: role_of_member.get(str(member)) for issue_id, member in lone.items()}


def _role_from_assignees(project_id, issue_id):
    """The discipline ONE item's assignees imply, when they imply exactly one.

    A thin call through to the batch above rather than a second implementation:
    two copies of "when may we infer a discipline" is how the panel and the bulk
    fix come to offer different answers for the same row.
    """
    return _roles_from_assignees(project_id, [issue_id]).get(str(issue_id))


def _effort_from_dates(issue_id, issue):
    """Working days between the dates, times the number of assignees.

    The inverse of the suggestion this endpoint already makes. Dates usually
    exist first — somebody drags a bar long before anybody estimates — so the
    common case is reading effort off the plan, not the other way round.

    Weekends are excluded; an unassigned item counts as one person, because the
    work still takes what it takes and pretending it is zero would hide it from
    every capacity figure.
    """
    start, target = issue.get("start_date"), issue.get("target_date")
    if not start or not target or target < start:
        return None
    span = sum(
        1
        for offset in range((target - start).days + 1)
        if (start + timedelta(days=offset)).weekday() < 5
    )
    if span <= 0:
        return None
    people = max(
        1,
        IssueAssignee.objects.filter(issue_id=issue_id, deleted_at__isnull=True).count(),
    )
    return round(span * people, 1)




def _uuid_keys(mapping, limit=500):
    """The well-formed UUIDs among a payload's keys.

    Django raises on a malformed UUID inside `id__in`, and BaseAPIView turns that
    into a flat 400 — so one bad key from a browser failed the whole batch
    instead of being skipped, and the caller was told nothing useful. Filtering
    first means a junk key is ignored exactly like an id that is not ours.
    """
    out = []
    for key in list(mapping)[:limit]:
        try:
            out.append(uuid.UUID(str(key)))
        except (ValueError, AttributeError, TypeError):
            continue
    return out


def _unheld_disciplines(project_id):
    """Disciplines the project has recorded that nobody on the roster covers.

    A person can hold several, so this is a set difference and not a count
    comparison: five disciplines and five people can still leave two uncovered.
    """
    held = set()
    for roles in ProjectTeamMember.objects.filter(project_id=project_id).values_list("roles", flat=True):
        for role in roles or []:
            key = str(role).strip().lower()
            if key:
                held.add(key)
    return [
        name
        for name in ProjectDiscipline.objects.filter(project_id=project_id).values_list("name", flat=True)
        if str(name).strip().lower() not in held
    ]


def _assignable_members(project_id):
    """Everyone on this project, and whether they can actually take work.

    Two populations that look the same to a reader and are not the same to the
    database. Plane's assignee is a foreign key to a user account, so only people
    with an account can be put on a work item. But most of this project's roster
    has no account — the instance has a handful and the team is twenty — and a
    picker that silently omitted them read as broken: the disciplines are right
    there on the rows, and the people who hold them were missing from the list
    with nothing saying why.

    So they are listed, marked, and not selectable. "H.C.C holds mechanical but
    has no Plane account" is an answer; an absence is not.
    """
    rows = (
        ProjectMember.objects.filter(project_id=project_id, is_active=True)
        .exclude(member__email__startswith="bot_user_")
        .select_related("member")
        .values("member_id", "member__display_name", "member__email")
    )
    people = [
        {
            "id": str(r["member_id"]),
            "name": r["member__display_name"] or r["member__email"],
            "email": r["member__email"] or "",
            "assignable": True,
            "roles": [],
        }
        for r in rows
    ]
    have_account = {p["id"] for p in people}

    for name, email, roles, member_id in ProjectTeamMember.objects.filter(
        project_id=project_id
    ).values_list("name", "email", "roles", "member_id"):
        if member_id and str(member_id) in have_account:
            # Already in the list with an account; lend it their disciplines so
            # the picker can say what each person covers.
            for person in people:
                if person["id"] == str(member_id):
                    person["roles"] = [str(r).strip() for r in (roles or []) if str(r).strip()]
            continue
        if not (name or "").strip():
            continue
        people.append(
            {
                # No account, so no id to assign with. The name is the key the
                # client renders; it is never sent back.
                "id": "",
                "name": name.strip(),
                "email": (email or "").strip(),
                "assignable": False,
                "roles": [str(r).strip() for r in (roles or []) if str(r).strip()],
            }
        )

    # Assignable first, then alphabetical: the list is for picking somebody, and
    # the people you cannot pick belong underneath.
    people.sort(key=lambda p: (not p["assignable"], p["name"].lower()))
    return people





class WorkspaceGithubUnclassifiedEndpoint(BaseAPIView):
    """The GitHub inbox items no project claims, and where they could go.

    The daily digest notification says "12 unclassified GitHub tasks" and carries
    no work item, so Plane's own pane has nothing to peek at. This is the list
    behind the number, with the projects each could be filed into, which turns
    the digest into a place to do the work rather than a number that only makes
    somebody feel behind.

    It read open work items in the GHIN project until GHIN was soft-deleted, at
    which point it returned an empty list to 32 outstanding notifications. The
    inbox is `GithubIssue` now.

    A thinner projection of the same rows as the triage queue, on purpose: this
    pane renders a title, a repo and a picker, and paying per row for the
    discipline suggestion it does not show would make the notification pane the
    most expensive thing in the bell.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        # Imported here rather than at module scope: the task modules import
        # from this one, and a top-level import would close the circle.
        from .github_sync_task import _repo_owners

        visible = _visible_projects(request, slug).filter(archived_at__isnull=True)
        # owner/repo -> the project that linked it. A repo two projects claim is
        # absent from this map, so its issues stay in the list — which is right:
        # nobody but a person can settle that one. A repo exactly one project
        # claims files itself on the next sync, and showing it here would invite
        # somebody to do by hand what already happens.
        claimed = _repo_owners()

        items = [
            {
                "id": str(row.id),
                "name": row.title,
                "repo": row.repo,
                "number": row.number,
                "html_url": row.html_url,
            }
            for row in _github_queue(slug).order_by("repo", "-github_created_at")[:300]
            if row.repo not in claimed
        ]

        projects = [
            {"id": str(p["id"]), "name": p["name"]}
            for p in visible.values("id", "name").order_by("name")
        ]
        return Response({"items": items, "projects": projects}, status=status.HTTP_200_OK)


# Gaps of 1000, matching what dragging produces: a later drop between two
# neighbours takes their midpoint, and a gap of one would run out of room.
#
# The client depends on the exact value: a drag that begins by freezing the
# sequence on screen computes its own midpoint against `(index + 1) * ORDER_STEP`
# rather than the sort_orders its store still holds from before the freeze. See
# `apps/web/ce/components/gantt-chart/reorder.ts`.
ORDER_STEP = 1000

# The most items one saved or frozen arrangement may carry. Both halves of the
# feature use it: freezing wrote 2000 while saving silently kept 500.
ORDER_CAP = 2000


def _apply_issue_order(project_id, issue_ids):
    """Rewrite sort_order so the project's items sit in exactly this sequence.

    Ids that are not this project's are ignored rather than rejected: a saved
    order outlives the items it named, and refusing the whole restore because one
    work item was deleted would make old arrangements unusable exactly when they
    are most wanted.

    Items the list does not mention keep their current sort_order, which puts
    them wherever they already were relative to the rest.
    """
    known = {
        str(i): i
        for i in Issue.issue_objects.filter(project_id=project_id).values_list("id", flat=True)
    }
    # One UPDATE per id was two thousand round trips on a full freeze — every
    # drag on a sorted or grouped timeline freezes first, so that was the cost of
    # every drag. One batched statement per five hundred rows instead. The last
    # mention of a repeated id wins, as it did when each was its own UPDATE.
    orders = {}
    applied = 0
    for index, issue_id in enumerate(issue_ids or []):
        real = known.get(str(issue_id))
        if not real:
            continue
        orders[real] = (index + 1) * ORDER_STEP
        applied += 1
    if orders:
        # Unsaved instances carrying only the pk and the one column; bulk_update
        # writes the named fields and calls no save(), so nothing else is touched.
        Issue.objects.bulk_update(
            [Issue(id=real, sort_order=order) for real, order in orders.items()],
            ["sort_order"],
            batch_size=500,
        )
    return applied


class ProjectIssueOrdersEndpoint(BaseAPIView):
    """The arrangements saved for this project, and saving the current one.

    Plane has one manual order and dragging rewrites it in place, so arranging a
    board for a review and then sorting by due date loses the arrangement. A save
    is a snapshot of the sequence under a name; restoring rewrites sort_order back
    to it, which means a restored arrangement IS the live manual order rather than
    a fourth sort mode the rest of the product knows nothing about.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        rows = ProjectIssueOrder.objects.filter(project_id=project_id).values(
            "id", "name", "issue_ids", "updated_at"
        )
        return Response(
            {
                "orders": [
                    {
                        "id": str(r["id"]),
                        "name": r["name"],
                        "count": len(r["issue_ids"] or []),
                        "updated_at": r["updated_at"].isoformat() if r["updated_at"] else None,
                    }
                    for r in rows
                ]
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        name = str(request.data.get("name") or "").strip()[:80]
        if not name:
            return Response({"error": "name required"}, status=status.HTTP_400_BAD_REQUEST)

        # The client sends what it is showing, because what is on screen is what
        # somebody means by "this order" — a server-side read of sort_order would
        # save a different sequence whenever the view is sorted by anything else.
        # ORDER_CAP, not the helper's 500 default. Saving is the other half of
        # freezing, and freezing caps at 2000 — so a board with 700 items froze
        # all 700 and then saved the first 500, reporting success and a count
        # that made the truncation look like the real length. The two halves of
        # one feature have to agree about how big an order can be.
        sent = _uuid_keys({str(i): 1 for i in (request.data.get("issue_ids") or [])}, limit=ORDER_CAP)
        ordered = [str(i) for i in sent]
        if not ordered:
            ordered = [
                str(i)
                for i in Issue.issue_objects.filter(project_id=project_id)
                .order_by("sort_order")
                .values_list("id", flat=True)
            ]

        row = _ci(ProjectIssueOrder.objects.filter(project_id=project_id), "name", name).first()
        overwrote = bool(row)
        if row:
            row.name = name
            row.issue_ids = ordered
            row.save(update_fields=["name", "issue_ids", "updated_at"])
        else:
            row = ProjectIssueOrder.objects.create(
                project_id=project_id, name=name, issue_ids=ordered, created_by=request.user
            )
        # 201 only when something was created. Saving over "Review board" with a
        # new sequence is an update, and reporting it as a creation would be a
        # small lie that a client is entitled to believe.
        return Response(
            {"id": str(row.id), "name": row.name, "count": len(ordered), "overwrote": overwrote},
            status=status.HTTP_200_OK if overwrote else status.HTTP_201_CREATED,
        )


class ProjectIssueOrderDetailEndpoint(BaseAPIView):
    """Restore a saved arrangement (POST), or forget it (DELETE)."""

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id, order_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        row = ProjectIssueOrder.objects.filter(project_id=project_id, id=order_id).first()
        if not row:
            return Response({"error": "Saved order not found"}, status=status.HTTP_404_NOT_FOUND)
        applied = _apply_issue_order(project_id, row.issue_ids)
        return Response(
            {"applied": applied, "saved": len(row.issue_ids or [])}, status=status.HTTP_200_OK
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def delete(self, request, slug, project_id, order_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        deleted, _ = ProjectIssueOrder.objects.filter(project_id=project_id, id=order_id).delete()
        return Response({"deleted": bool(deleted)}, status=status.HTTP_200_OK)


class ProjectIssueOrderApplyEndpoint(BaseAPIView):
    """Freeze an exact sequence as the project's manual order.

    Used when somebody drags a row while the view is sorted by something else.
    Switching to manual order alone would reshuffle the list to whatever
    sort_order happens to hold, so the sequence they were looking at is written
    down first and the move applies on top of it. Otherwise the drag would appear
    to scramble the board.
    """

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        ids = request.data.get("issue_ids") or []
        if not isinstance(ids, list) or not ids:
            return Response({"error": "issue_ids required"}, status=status.HTTP_400_BAD_REQUEST)
        applied = _apply_issue_order(project_id, [str(i) for i in ids][:ORDER_CAP])
        return Response({"applied": applied}, status=status.HTTP_200_OK)


class WorkspaceGithubTriageQueueEndpoint(BaseAPIView):
    """The GitHub issues nobody could route, with everything already guessed.

    The router files what it can — a repo exactly one project claims — so what
    reaches this queue is the residue: repos two projects claim, and repos
    nobody has linked. Those are decisions, and a decision is what a person is
    for.

    Every row still arrives filled in as far as the evidence goes: the projects
    that claim the repo, the discipline its labels imply, the person its GitHub
    assignee resolves to. Filled in, not applied — the POST is what writes.

    Filing accepts a `checklist_owner_id`, because several GitHub issues
    routinely belong to one piece of work. Three reports of the same regression
    are one task, and forcing them to become three is how a board fills with
    noise. Grouping is checklist membership, never a parent link: a parent
    propagates into every list, board and timeline, and a report grouped for
    convenience must not rearrange the boards of everybody who never asked.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        from .github_enrich import discipline_from_labels, member_from_github_assignees
        from .github_sync_task import _repo_owners

        visible = _visible_projects(request, slug).filter(archived_at__isnull=True)
        writable_for_picker = _writable_projects(request, slug).filter(archived_at__isnull=True)
        project_names = {str(p["id"]): p["name"] for p in visible.values("id", "name")}
        claimed = _repo_owners()

        # Which projects name each repo, so a contested one can say who wants it.
        claims = defaultdict(list)
        for doc in ProjectWikiDoc.objects.filter(
            project__in=visible, project__archived_at__isnull=True
        ).select_related("project"):
            for url in doc.github_repo_urls or []:
                key = _repo_key_for(url)
                if key:
                    claims[key].append(str(doc.project_id))

        # `_github_queue`, not a copy of its filter. This was a second, identical
        # definition of "what is in the inbox" — and a second definition is how the
        # first one gaining a condition (closed rows leave the queue) silently
        # leaves this page showing work that is already done.
        rows = list(_github_queue(slug).order_by("repo", "-github_created_at")[:300])

        items = []
        for row in rows:
            # A repo one project claims is the router's job, not this queue's.
            if row.repo in claimed:
                continue
            candidates = claims.get(row.repo, [])
            suggested_project = candidates[0] if len(candidates) == 1 else None
            items.append(
                {
                    "id": str(row.id),
                    "repo": row.repo,
                    "number": row.number,
                    "title": row.title,
                    "html_url": row.html_url,
                    "labels": row.labels or [],
                    "github_assignees": [a.get("login") for a in (row.github_assignees or [])],
                    "milestone": row.milestone,
                    "state": row.state,
                    "created_at": row.github_created_at.isoformat() if row.github_created_at else None,
                    # Who has named this repo. Several names is exactly why this
                    # row is here rather than filed already.
                    "claimed_by": [
                        {"id": pid, "name": project_names.get(pid, "")} for pid in candidates
                    ],
                    "suggested_project": suggested_project,
                    "suggested_discipline": discipline_from_labels(
                        row.labels or [], _project_role_options(suggested_project)
                    )
                    if suggested_project
                    else None,
                }
            )

        return Response(
            {
                "items": items,
                # What the picker may offer, which is what the POST will ACCEPT —
                # `_writable_projects`, the same queryset the filing endpoint scopes
                # itself with. It used to be `visible`, which admits a guest, so the
                # dropdown listed destinations that were guaranteed to be refused and
                # the refusal was then reported as a success.
                #
                # `claimed_by` above still comes from everything visible: "two projects
                # claim this repo" is a fact about the repo, and hiding one of the two
                # because the reader cannot write to it would make a contested row look
                # uncontested.
                "projects": [
                    {"id": str(p["id"]), "name": p["name"]}
                    for p in writable_for_picker.values("id", "name").order_by("name")
                ],
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def post(self, request, slug):
        """File a batch.

        Each entry names a GitHub issue and where it goes. `checklist_owner_id`
        additionally puts the new work item on an existing one's checklist, which
        is how several issues come to share one task without any of them becoming
        a sub-issue of it.

        The owner may live in another project — checklist membership crosses
        projects by design, unlike a parent — so it is checked against
        everything the caller can see rather than against the target project.
        """
        entries = request.data.get("items") or []
        if not isinstance(entries, list):
            return Response({"error": "items must be a list"}, status=status.HTTP_400_BAD_REQUEST)

        # Two different questions, deliberately two different querysets. Filing
        # CREATES a work item in the named project, so the destination has to be
        # one the caller may write to — the project id arrives in each entry's
        # body and no decorator ever sees it. The checklist owner below is only
        # POINTED AT, so it stays scoped to what they can see.
        writable = _writable_projects(request, slug)
        visible = _visible_projects(request, slug)
        allowed_projects = {str(p) for p in writable.values_list("id", flat=True)}

        # Refused, not counted. A project the caller cannot write to used to fall
        # into the same `skipped` counter as a row that was already filed, and the
        # page then explained the whole number as "they had already been filed
        # elsewhere" — in a GREEN success toast. Somebody triaging a morning's
        # backlog was told their work had landed when none of it had, and the only
        # way to find out was to go and look at a project.
        #
        # Checked in a pass of its own, BEFORE anything is written, so the answer is
        # all-or-nothing: a batch half-filed and half-refused leaves the caller with
        # no way to know which half without re-reading the queue.
        refused = sorted(
            {
                str(e.get("project_id"))
                for e in entries[:200]
                if isinstance(e, dict) and e.get("project_id") and str(e.get("project_id")) not in allowed_projects
            }
        )
        if refused:
            # Named where they can be named. A project id in a 403 is useless to the
            # person reading the toast; a project id they cannot see stays a bare id,
            # which is the correct amount to tell them about it. The lookup is wrapped
            # because `refused` is unvalidated client input and a non-UUID in an
            # `id__in` raises rather than matching nothing.
            names = {}
            try:
                names = {str(k): v for k, v in visible.filter(id__in=refused).values_list("id", "name")}
            except (ValueError, ValidationError):
                pass
            listed = ", ".join(names.get(pid, pid) for pid in refused)
            return Response(
                {
                    "error": f"You cannot file work items into {listed}. Nothing was filed.",
                    "refused_projects": refused,
                },
                status=status.HTTP_403_FORBIDDEN,
            )

        filed, skipped = 0, 0

        for entry in entries[:200]:
            if not isinstance(entry, dict):
                skipped += 1
                continue
            row = GithubIssue.objects.filter(
                workspace__slug=slug, id=entry.get("id"), filed_issue__isnull=True
            ).first()
            project_id = str(entry.get("project_id") or "")
            if not row or project_id not in allowed_projects:
                skipped += 1
                continue
            project = writable.filter(id=project_id).first()

            checklist_owner = None
            # `parent_issue_id` is the name this field had while grouping was
            # still (wrongly) a parent link. Still read so an open tab filing a
            # batch across the deploy groups instead of silently flattening.
            owner_id = entry.get("checklist_owner_id") or entry.get("parent_issue_id")
            if owner_id:
                # Scoped to what the caller can see rather than to the target
                # project: a checklist may legitimately gather work from several
                # projects. Refused rather than ignored — filing a grouped issue
                # as a loose one loses the only thing the caller decided.
                checklist_owner = Issue.issue_objects.filter(project__in=visible, id=owner_id).first()
                if not checklist_owner:
                    skipped += 1
                    continue

            _file_github_row(
                row,
                project,
                request.user,
                checklist_owner=checklist_owner,
                discipline=entry.get("discipline"),
                assignee_id=entry.get("assignee_id"),
            )
            filed += 1

        return Response({"filed": filed, "skipped": skipped}, status=status.HTTP_200_OK)


class WorkspaceGithubTriageArchiveEndpoint(BaseAPIView):
    """The rows somebody decided were nothing, and the way back.

    The queue only ever had one exit — file it into a project — so an issue that
    belongs in no project could only be cleared by putting it in one. That is a
    bad trade twice over: a project gains work nobody intends to do, and the
    queue is only briefly shorter because the next sync brings the row back.

    Dismissing sets `dismissed_at` on the raw GitHub record, which is the thing
    the sync writes and the queue reads, so it survives a resync by construction
    rather than by a filter somebody has to remember to add. Nothing is deleted:
    the archive is a list, every entry restores, and a wrong dismissal costs a
    click rather than a lost issue.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        rows = GithubIssue.objects.filter(
            workspace__slug=slug, dismissed_at__isnull=False
        ).order_by("-dismissed_at")[:300]
        return Response(
            {
                "items": [
                    {
                        "id": str(row.id),
                        "repo": row.repo,
                        "number": row.number,
                        "title": row.title,
                        "html_url": row.html_url,
                        "dismissed_at": row.dismissed_at.isoformat() if row.dismissed_at else None,
                    }
                    for row in rows
                ]
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def post(self, request, slug):
        """Set rows aside. Already-filed rows are refused, not silently archived —
        they left the queue by a different door and hiding one would only make the
        work item it became harder to trace back."""
        ids = _uuid_list(request.data.get("ids") or [])
        if not ids:
            return Response({"error": "ids required"}, status=status.HTTP_400_BAD_REQUEST)
        dismissed = GithubIssue.objects.filter(
            workspace__slug=slug, id__in=ids[:200], filed_issue__isnull=True, dismissed_at__isnull=True
        ).update(dismissed_at=timezone.now(), dismissed_by=request.user)
        return Response({"dismissed": dismissed}, status=status.HTTP_200_OK)

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def delete(self, request, slug):
        """Put rows back in the queue. Clears who dismissed them as well as when:
        a restored row is undecided again, and a name beside it would suggest
        somebody still stands behind a decision that has been undone."""
        ids = _uuid_list(request.data.get("ids") or [])
        if not ids:
            return Response({"error": "ids required"}, status=status.HTTP_400_BAD_REQUEST)
        restored = GithubIssue.objects.filter(
            workspace__slug=slug, id__in=ids[:200], dismissed_at__isnull=False
        ).update(dismissed_at=None, dismissed_by=None)
        return Response({"restored": restored}, status=status.HTTP_200_OK)


class WorkspaceGithubRepoClaimEndpoint(BaseAPIView):
    """Settle a contested repository once, instead of once per issue.

    A repo two projects both list in `github_repo_urls` is unroutable by
    construction: the router will not guess, so every issue it ever produces
    arrives in the triage queue and is answered the same way by hand. The
    decision is not really about the issue in front of you — it is about the
    repository — and this is where that decision can be said out loud.

    It EDITS ANOTHER PROJECT'S CONFIGURATION, which is why nothing calls it
    implicitly. Picking a project for one row must stay a one-row act; unlinking
    a repo from a team's project is a different size of change and the caller has
    to ask for it by name.

    Scoped to projects the caller can see, both ways round: a repo may be claimed
    by a project outside their visibility, and this must not strip a link they
    were never shown. Those are reported back as `untouched` rather than quietly
    dropped, because the caller was promised "no more issues from this repo" and
    an invisible rival claim would break that promise.
    """

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def post(self, request, slug):
        repo = str(request.data.get("repo") or "").strip().lower()
        project_id = str(request.data.get("project_id") or "")
        if not repo or "/" not in repo:
            return Response({"error": "repo required, as owner/name"}, status=status.HTTP_400_BAD_REQUEST)

        # `_writable_projects` on BOTH sides. This endpoint's own docstring says
        # it edits another project's configuration; the queryset it did that
        # through was `_visible_projects`, which answers yes for a guest. So a
        # guest could hand a repo to a project and strip the link from every other
        # project they happened to be a guest of, which routes that team's issues
        # into somebody else's board. The `untouched` report keeps its meaning:
        # anything the caller may not write to is named back to them rather than
        # silently skipped, which is why it is the same queryset in both places.
        writable = _writable_projects(request, slug)
        winner = writable.filter(id=project_id).first() if _uuid_list([project_id]) else None
        if not winner:
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        removed_from, untouched = [], []
        for doc in ProjectWikiDoc.objects.filter(project__workspace__slug=slug).select_related("project"):
            urls = doc.github_repo_urls or []
            if not any(_repo_key_for(url) == repo for url in urls):
                continue
            if str(doc.project_id) == str(winner.id):
                continue
            # Claimed by something the caller may not edit. Refusing the whole
            # request would be worse — the half they own is still worth settling —
            # but saying nothing would leave them believing it was settled.
            if not writable.filter(id=doc.project_id).exists():
                untouched.append({"id": str(doc.project_id), "name": doc.project.name})
                continue
            doc.github_repo_urls = [url for url in urls if _repo_key_for(url) != repo]
            doc.save(update_fields=["github_repo_urls"])
            removed_from.append({"id": str(doc.project_id), "name": doc.project.name})

        # The winner must end up holding the claim, otherwise "this repo belongs
        # to this project" would have unlinked everybody and routed nothing.
        doc, _ = ProjectWikiDoc.objects.get_or_create(project=winner)
        urls = doc.github_repo_urls or []
        added = not any(_repo_key_for(url) == repo for url in urls)
        if added:
            doc.github_repo_urls = [*urls, f"https://github.com/{repo}"]
            doc.save(update_fields=["github_repo_urls"])

        return Response(
            {
                "repo": repo,
                "kept": {"id": str(winner.id), "name": winner.name},
                "removed_from": removed_from,
                "untouched": untouched,
                "added": added,
            },
            status=status.HTTP_200_OK,
        )


def _repo_key_for(url):
    """owner/repo from a GitHub url. Shared with the classification task, imported
    lazily there to keep this module free of a circular import."""
    from .github_classification_task import _repo_key

    return _repo_key(url)


class IssueChecklistEndpoint(BaseAPIView):
    """The work items on another work item's checklist.

    Not sub-issues. A parent link propagates into every list, board and timeline;
    this does not, which is the whole reason it exists as its own relation.

    `done` is read from each member's state group rather than stored. Ticking a
    box IS finishing the work item, so there is one fact and one place it lives —
    a stored flag beside a state is two answers to one question.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id, issue_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        # Bound to the project, not merely to a project the caller can see. The
        # POST on this class already does this; GET and DELETE did not, so any
        # guest on any one project could read — and a member could delete — the
        # checklist of any work item in the database by knowing its id.
        if not Issue.issue_objects.filter(id=issue_id, project_id=project_id).exists():
            return Response({"error": "Work item not found in this project"}, status=status.HTTP_404_NOT_FOUND)

        rows = (
            # A deleted member is a line pointing at nothing the reader can open.
            # The FK cascades only on a hard delete, and Plane never hard-deletes.
            IssueChecklistItem.objects.filter(owner_id=issue_id, member__deleted_at__isnull=True)
            .select_related("member", "member__state", "member__project")
            .order_by("sort_order")
        )
        items = []
        for row in rows:
            member = row.member
            # A member may live in another project — work really is shared — so
            # the project is named rather than assumed.
            items.append(
                {
                    "id": str(row.id),
                    "issue_id": str(member.id),
                    "name": member.name,
                    "sequence_id": member.sequence_id,
                    "project_id": str(member.project_id),
                    "project_identifier": member.project.identifier if member.project else "",
                    "state_id": str(member.state_id) if member.state_id else None,
                    "done": bool(member.state and member.state.group == "completed"),
                    "target_date": str(member.target_date) if member.target_date else None,
                }
            )
        return Response({"items": items}, status=status.HTTP_200_OK)

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id, issue_id):
        """Put a work item on the checklist, or create one and put it there.

        `name` creates a new work item in this project and adds it — which is
        what typing a line into a checklist means. `member_issue_id` adds one
        that already exists.
        """
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        owner = Issue.issue_objects.filter(id=issue_id, project_id=project_id).first()
        if not owner:
            return Response({"error": "Work item not found in this project"}, status=status.HTTP_404_NOT_FOUND)

        member = None
        name = str(request.data.get("name") or "").strip()[:250]
        member_id = request.data.get("member_issue_id")
        if member_id:
            # Scoped to what the caller can see, not to this project: a checklist
            # may legitimately point at work in another project.
            member = Issue.issue_objects.filter(
                project__in=_visible_projects(request, slug), id=member_id
            ).first()
            if not member:
                return Response({"error": "Work item not found"}, status=status.HTTP_404_NOT_FOUND)
        elif name:
            state = (
                State.objects.filter(project_id=project_id, default=True).first()
                or State.objects.filter(project_id=project_id).order_by("sequence").first()
            )
            member = Issue.objects.create(
                workspace=owner.workspace,
                project_id=project_id,
                name=name,
                state=state,
                created_by=request.user,
            )
        else:
            return Response(
                {"error": "name or member_issue_id required"}, status=status.HTTP_400_BAD_REQUEST
            )

        if str(member.id) == str(owner.id):
            return Response(
                {"error": "A work item cannot be on its own checklist."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        last = (
            IssueChecklistItem.objects.filter(owner_id=issue_id)
            .order_by("-sort_order")
            .values_list("sort_order", flat=True)
            .first()
        )
        row, created = IssueChecklistItem.objects.get_or_create(
            owner_id=issue_id,
            member_id=member.id,
            defaults={"sort_order": (last or 0) + 1000, "created_by": request.user},
        )
        return Response(
            {"id": str(row.id), "issue_id": str(member.id), "created": created},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def delete(self, request, slug, project_id, issue_id):
        """Take a work item off the checklist. The work item itself survives —
        removing a line from a list is not deleting the work it named."""
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        if not Issue.issue_objects.filter(id=issue_id, project_id=project_id).exists():
            return Response({"error": "Work item not found in this project"}, status=status.HTTP_404_NOT_FOUND)
        deleted, _ = IssueChecklistItem.objects.filter(
            owner_id=issue_id, id=request.data.get("id")
        ).delete()
        return Response({"deleted": bool(deleted)}, status=status.HTTP_200_OK)


class ProjectChecklistSummaryEndpoint(BaseAPIView):
    """done/total for every work item in this project that owns a checklist.

    One call for a whole list view. Without it the list had to ask per row, and
    even lazily — only visible rows, queued, cached — scrolling a long board
    still issued a small request per row it passed. That is the classic N+1: it
    passes every test, because a test never scrolls.

    Only owners WITH members are returned. A row with no checklist has nothing to
    show, and sending a zero for every work item in the project would make the
    payload grow with the project rather than with the feature.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        # Owners are this project's items; members may live anywhere, so the
        # state is read through the join rather than assumed local.
        #
        # Grouped by the database rather than by a Python loop over every checklist
        # line in the project. The old version read one row per membership and
        # tallied them here, so the work — and the transferred payload — grew with
        # the number of checklist ENTRIES while the answer is one pair per owner.
        rows = (
            # Neither end may be a deleted work item: a deleted member counted
            # against its owner's total forever (never done, since its state is
            # whatever it was), and a deleted owner kept a summary nobody could
            # open. Soft deletes leave both rows in place, so the join has to ask.
            IssueChecklistItem.objects.filter(
                owner__project_id=project_id,
                owner__deleted_at__isnull=True,
                member__deleted_at__isnull=True,
            )
            # `.order_by()` before `.values()`, or the model's default ordering on
            # `sort_order` joins the GROUP BY and every line becomes its own group —
            # the aggregate would return one row per membership again, silently.
            .order_by()
            .values("owner_id")
            .annotate(
                total=Count("id"),
                done=Count("id", filter=Q(member__state__group="completed")),
            )
        )
        summary = {
            str(r["owner_id"]): {"done": r["done"], "total": r["total"]} for r in rows
        }
        return Response({"summaries": summary}, status=status.HTTP_200_OK)

class WorkspaceDirectoryEndpoint(BaseAPIView):
    """Everyone the workspace knows about, for the roster's name field.

    Not ProjectMember: the instance has a handful of Plane accounts and the real
    team is twenty people, so a directory keyed on accounts would suggest almost
    nobody. The roster rows themselves are the directory — somebody entered on
    one project is a person this workspace knows, and typing their name on
    another project should not mean typing their email and their trades again.

    Merged by email where there is one, by lowercased name otherwise: the same
    person entered twice with different capitalisation is one suggestion, and
    two genuinely different people without emails stay two.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="WORKSPACE")
    def get(self, request, slug):
        query = str(request.GET.get("q") or "").strip().lower()

        people = {}
        # Name -> the key its entry lives under, so a row carrying no email can
        # still join the person it belongs to. Without this, somebody entered
        # once with an address and once without came back as two suggestions —
        # which is the duplicate this field exists to prevent.
        by_name = {}

        def merge(key, name, email, roles, member_id):
            key = by_name.get(name.strip().lower(), key) if not email else key
            entry = people.setdefault(
                key, {"name": name, "email": email or "", "roles": [], "member_id": member_id}
            )
            by_name.setdefault(name.strip().lower(), key)
            # First non-empty wins for the scalars; a later blank must not erase
            # an address somebody already recorded.
            if not entry["email"] and email:
                entry["email"] = email
            if not entry["member_id"] and member_id:
                entry["member_id"] = str(member_id)
            seen = {r.lower() for r in entry["roles"]}
            for role in roles or []:
                value = str(role).strip()
                if value and value.lower() not in seen:
                    seen.add(value.lower())
                    entry["roles"].append(value)

        roster = [
            row
            for row in ProjectTeamMember.objects.filter(project__workspace__slug=slug).values_list(
                "name", "email", "roles", "member_id"
            )
            if (row[0] or "").strip()
        ]
        # Addressed rows first: they are the ones that can anchor a person, and a
        # nameless-key entry created before them would never be joined.
        roster.sort(key=lambda row: 0 if (row[1] or "").strip() else 1)
        for name, email, roles, member_id in roster:
            key = (email or "").strip().lower() or f"name:{name.strip().lower()}"
            merge(key, name.strip(), (email or "").strip(), roles, member_id)

        # Plane accounts too, so somebody who has signed in but was never put on
        # a roster is still offered.
        for member_id, display, email in WorkspaceMember.objects.filter(
            workspace__slug=slug, is_active=True
        ).exclude(member__email__startswith="bot_user_").values_list(
            "member_id", "member__display_name", "member__email"
        ):
            name = (display or email or "").strip()
            if not name:
                continue
            key = (email or "").strip().lower() or f"name:{name.lower()}"
            merge(key, name, (email or "").strip(), [], member_id)

        rows = sorted(people.values(), key=lambda r: r["name"].lower())
        if query:
            rows = [
                r for r in rows if query in r["name"].lower() or query in (r["email"] or "").lower()
            ]
        # Capped: this feeds a type-ahead, and a list nobody can scan is the same
        # as no list.
        return Response({"people": rows[:20], "total": len(people)}, status=status.HTTP_200_OK)

class ProjectDisciplinesEndpoint(BaseAPIView):
    """The disciplines this project needs, and adding one.

    Creating a discipline is deliberately separate from giving it to somebody.
    The reason a project manager opens this is usually that the work needs a
    trade nobody here covers - forcing them to pick a holder first would mean
    inventing one, and the gap is the thing worth recording.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response(
            {
                "options": _project_role_options(project_id),
                "unheld": _unheld_disciplines(project_id),
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        # The list every work item's discipline is chosen from. Adding to it is
        # the same decision as setting one, taken one level up.
        denied = _plan_guard(request, project_id)
        if denied:
            return denied
        name = str(request.data.get("name") or "").strip()[:80]
        if not name:
            return Response({"error": "name required"}, status=status.HTTP_400_BAD_REQUEST)
        # Case-insensitive, matching the constraint: adding "Firmware" when
        # "firmware" is already there is a no-op, not an error.
        existing = _ci(ProjectDiscipline.objects.filter(project_id=project_id), "name", name).first()
        if not existing:
            ProjectDiscipline.objects.create(project_id=project_id, name=name, created_by=request.user)
        return Response(
            {"name": name, "options": _project_role_options(project_id)},
            status=status.HTTP_200_OK if existing else status.HTTP_201_CREATED,
        )


class ProjectAssigneeGapEndpoint(BaseAPIView):
    """Open work items with nobody on them, and one call to staff them.

    Suggests the holder of the item's discipline when exactly one person on the
    roster covers it - the same rule the discipline field uses, read the other
    way round.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        assigned = IssueAssignee.objects.filter(issue_id=OuterRef("id"), deleted_at__isnull=True)
        rows = list(
            Issue.issue_objects.filter(project_id=project_id)
            .exclude(state__group__in=["completed", "cancelled"])
            .annotate(has_assignee=Exists(assigned))
            .filter(has_assignee=False)
            .values("id", "name", "sequence_id", "start_date", "target_date")
            .order_by("start_date", "sequence_id")
        )

        roles = dict(IssueRole.objects.filter(issue__project_id=project_id).values_list("issue_id", "role"))
        # One query for the roster rather than one per row.
        holders = defaultdict(list)
        for member_id, member_roles in ProjectTeamMember.objects.filter(
            project_id=project_id, member_id__isnull=False
        ).values_list("member_id", "roles"):
            for role in member_roles or []:
                holders[str(role).strip().lower()].append(str(member_id))

        items = []
        for r in rows:
            role = roles.get(r["id"])
            people = holders.get(str(role).strip().lower()) if role else None
            items.append(
                {
                    "id": str(r["id"]),
                    "name": r["name"],
                    "sequence_id": r["sequence_id"],
                    "start_date": str(r["start_date"]) if r["start_date"] else None,
                    "target_date": str(r["target_date"]) if r["target_date"] else None,
                    "role": role,
                    # Only when there is no choice to make. Two holders is a
                    # decision, and pre-filling it would be making it for them.
                    "suggested": people[0] if people and len(people) == 1 else None,
                }
            )

        return Response({"items": items, "members": _assignable_members(project_id)}, status=status.HTTP_200_OK)

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        # One of the three gap fillers, and they go together. Gating the dates and
        # the disciplines but not the assignees would be a boundary nobody could
        # predict from the same screen.
        denied = _plan_guard(request, project_id)
        if denied:
            return denied
        assignments = request.data.get("assignments") or {}
        if not isinstance(assignments, dict):
            return Response({"error": "assignments must be an object"}, status=status.HTTP_400_BAD_REQUEST)

        allowed = set(
            str(i)
            for i in Issue.issue_objects.filter(
                project_id=project_id, id__in=_uuid_keys(assignments)
            ).values_list("id", flat=True)
        )
        # Only people who are actually on this project: an id arriving from a
        # browser is not permission to put somebody on work they cannot see.
        members = set(
            str(m)
            for m in ProjectMember.objects.filter(project_id=project_id, is_active=True).values_list(
                "member_id", flat=True
            )
        )

        written = 0
        for issue_id, user_id in assignments.items():
            if str(issue_id) not in allowed or str(user_id) not in members:
                continue
            _, created = IssueAssignee.objects.update_or_create(
                issue_id=issue_id,
                assignee_id=user_id,
                defaults={"deleted_at": None, "project_id": project_id},
            )
            if created:
                written += 1
        return Response({"written": written}, status=status.HTTP_200_OK)


class ProjectUndatedGapEndpoint(BaseAPIView):
    """Work items missing a start or an end, and one call to date them.

    "Open timeline" was the only offer, which is a place to go rather than a fix
    - and the items are undated precisely because they are not on the timeline,
    so it opens on a chart that does not show them.

    Suggests a span from the recorded effort where there is one, so a row is
    usually a confirmation rather than a decision.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        today = timezone.localdate()
        # `?kind=overdue`: the open items past their due date, in the same shape,
        # so the warning that counts them can hand back the rows behind the
        # number. The SAME predicate the Overview counts with (`target_date <
        # today` and still open), or the modal and the warning would disagree
        # about how many there are.
        overdue = (request.query_params.get("kind") or "").strip().lower() == "overdue"
        open_items = Issue.issue_objects.filter(project_id=project_id).exclude(
            state__group__in=["completed", "cancelled"]
        )
        if overdue:
            picked = open_items.filter(target_date__lt=today).order_by("target_date", "sequence_id")
        else:
            picked = open_items.filter(
                Q(start_date__isnull=True) | Q(target_date__isnull=True)
            ).order_by("sequence_id")
        rows = list(picked.values("id", "name", "sequence_id", "start_date", "target_date", "state__name"))
        effort = dict(IssueEffort.objects.filter(issue__project_id=project_id).values_list("issue_id", "days"))
        schedule = ProjectSchedule.objects.filter(project_id=project_id).first()
        default_start = (schedule.start_date if schedule else None) or today

        items = []
        for r in rows:
            # An overdue item with no start is a one-day item on its due date:
            # suggesting the project's start would stretch it back over months.
            start = r["start_date"] or (r["target_date"] if overdue else default_start)
            days = effort.get(r["id"])
            # ceil, not round: half a day of effort still needs a whole day on a
            # calendar, and banker's rounding would send 2.5 down to 2.
            length = max(int(math.ceil(float(days))) - 1, 0) if days else 0
            items.append(
                {
                    "id": str(r["id"]),
                    "name": r["name"],
                    "sequence_id": r["sequence_id"],
                    "start_date": str(r["start_date"]) if r["start_date"] else None,
                    "target_date": str(r["target_date"]) if r["target_date"] else None,
                    "suggested_start": str(start),
                    "suggested_target": str(r["target_date"] or _add_working_days(start, length)),
                    "effort_days": float(days) if days is not None else None,
                    "state": r["state__name"],
                    # Calendar days past due, for the overdue reading. None for an
                    # item that is not late, so a client cannot print "0 days late".
                    "days_late": (today - r["target_date"]).days
                    if r["target_date"] and r["target_date"] < today
                    else None,
                }
            )
        return Response({"items": items}, status=status.HTTP_200_OK)

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        denied = _plan_guard(request, project_id)
        if denied:
            return denied
        dates = request.data.get("dates") or {}
        if not isinstance(dates, dict):
            return Response({"error": "dates must be an object"}, status=status.HTTP_400_BAD_REQUEST)

        allowed = set(
            str(i)
            for i in Issue.issue_objects.filter(
                project_id=project_id, id__in=_uuid_keys(dates)
            ).values_list("id", flat=True)
        )
        written, rejected = 0, 0
        for issue_id, span in dates.items():
            if str(issue_id) not in allowed or not isinstance(span, dict):
                continue
            start = _parse_date(span.get("start_date"))
            target = _parse_date(span.get("target_date"))
            if not start or not target:
                # A value that was SENT but did not survive parsing is a refusal,
                # not an omission, and it has to be counted as one: this is the
                # bulk "fix all undated items" action, and it is how a target of
                # 9999-12-31 used to get written — after which the gantt and the
                # budget answered 500 for good, including the screens that would
                # have shown you the row to correct.
                if span.get("start_date") or span.get("target_date"):
                    rejected += 1
                continue
            # An end before its start is not a span. Silently swapping them would
            # be guessing; refusing says which row needs a second look.
            if target < start:
                rejected += 1
                continue
            Issue.objects.filter(id=issue_id).update(start_date=start, target_date=target)
            written += 1
        return Response({"written": written, "rejected": rejected}, status=status.HTTP_200_OK)


class ProjectEffortGapEndpoint(BaseAPIView):
    """The dated items nobody has put an effort on, and one call to record them.

    These are exactly the items the budget cannot cost: it knows when they may
    happen and not how much work they are. It names them (`labour.unestimated`)
    and, unless the project asked otherwise, leaves them out of the total. A
    stated gap nobody can close is still a gap, so this is the way to close it:
    the rows behind that number, answered in one pass.

    One number per row, and the item's state decides what it means:

    * a FINISHED item is asked what it actually took, and the answer is written
      as its actual (which also becomes its estimate when it never had one, the
      same rule the finished-task prompt follows);
    * an OPEN item is asked how big it is, and the answer is its estimate.

    The estimate is the plan, so it goes behind `_plan_guard` like every other
    way of changing one. The actual is the person who did the work reporting a
    fact, and is not refused: on a project with lead-only edits a member can
    still confirm what finished work took, and their estimates are counted as
    refused rather than dropped in silence.
    """

    @staticmethod
    def _rows(slug, project_id):
        # THE SAME POPULATION `ProjectBudgetEndpoint` calls unestimated: costed
        # (so archived items stay, triage and drafts do not), not supplied by a
        # third party, not cancelled, both dates, and no effort row at all. A
        # test holds the two counts together.
        return (
            _costed_issues(project_id)
            .filter(workspace__slug=slug)
            .exclude(id__in=_supplied_issue_ids(project_ids=[project_id]))
            .exclude(state__group="cancelled")
            .filter(start_date__isnull=False, target_date__isnull=False)
            .exclude(id__in=IssueEffort.objects.filter(issue__project_id=project_id).values("issue_id"))
        )

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        rows = list(
            self._rows(slug, project_id)
            .values("id", "name", "sequence_id", "start_date", "target_date", "state__group", "state__name")
            .order_by("target_date", "sequence_id")
        )
        roles = dict(IssueRole.objects.filter(issue__project_id=project_id).values_list("issue_id", "role"))
        holidays = frozenset()
        if rows:
            holidays = _holidays_for(
                slug,
                DEFAULT_COUNTRY,
                min(r["start_date"] for r in rows),
                max(r["target_date"] for r in rows),
            )
        return Response(
            {
                "items": [
                    {
                        "id": str(r["id"]),
                        "name": r["name"],
                        "sequence_id": r["sequence_id"],
                        "start_date": str(r["start_date"]),
                        "target_date": str(r["target_date"]),
                        "state": r["state__name"],
                        "finished": r["state__group"] == "completed",
                        "role": roles.get(r["id"]),
                        # What the budget charges for this row when the project
                        # counts unestimated items. Shown beside the box so the
                        # reader sees what their answer replaces.
                        "window_days": _working_days_between(r["start_date"], r["target_date"], holidays),
                    }
                    for r in rows
                ]
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=MONEY_ROLES, level="PROJECT")
    def post(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        efforts = request.data.get("efforts") or {}
        if not isinstance(efforts, dict):
            return Response({"error": "efforts must be an object"}, status=status.HTTP_400_BAD_REQUEST)

        # Only rows still in the gap. An item somebody estimated since the list
        # was loaded is skipped rather than overwritten: this tool fills holes, it
        # does not replace answers.
        states = {
            str(r["id"]): r["state__group"]
            for r in self._rows(slug, project_id)
            .filter(id__in=_uuid_keys(efforts))
            .values("id", "state__group")
        }
        # Asked once, and only if an estimate is actually in the payload. Held as a
        # plain boolean: the guard answers with a Response or None, and the truth
        # value of a Response is not something to build a permission on.
        plan_allowed = None
        written = rejected = refused = 0
        for issue_id, raw in efforts.items():
            group = states.get(str(issue_id))
            if group is None:
                continue
            try:
                days = round(float(raw), 1)
            except (TypeError, ValueError):
                rejected += 1
                continue
            # The same bounds as IssueEffortEndpoint, so a figure refused there
            # cannot be written here.
            if not 0 < days <= 999:
                rejected += 1
                continue
            if group == "completed":
                IssueEffort.objects.create(
                    issue_id=issue_id, days=days, actual_days=days, updated_by=request.user
                )
            else:
                if plan_allowed is None:
                    plan_allowed = _plan_guard(request, project_id) is None
                if not plan_allowed:
                    refused += 1
                    continue
                IssueEffort.objects.create(issue_id=issue_id, days=days, updated_by=request.user)
            written += 1
        return Response(
            {"written": written, "rejected": rejected, "refused": refused},
            status=status.HTTP_200_OK,
        )


class ProjectDisciplineGapEndpoint(BaseAPIView):
    """The dated items with no discipline, and one call to fix them all.

    The Overview warning used to send people to the work item list, which is a
    navigation dressed as a correction: seven items meant opening seven panels.
    A warning that names a number should hand back the rows behind it.

    GET lists them with what each one would be assigned to if a role were set.
    POST takes {issue_id: role} and applies the same rules the single-item
    endpoint does — including assigning the one person who holds the discipline,
    onto items that have nobody.
    """

    @allow_permission(allowed_roles=VIEWER_ROLES, level="PROJECT")
    def get(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)

        rows = list(
            Issue.issue_objects.filter(
                project_id=project_id, start_date__isnull=False, target_date__isnull=False
            )
            .exclude(id__in=IssueRole.objects.filter(issue__project_id=project_id).values("issue_id"))
            .values("id", "name", "sequence_id", "start_date", "target_date")
            .order_by("start_date")
        )
        # ONE grouped read for the whole page, before the comprehension rather than
        # inside it. This used to be a call per row: 84 queries for 77 rows, and
        # the count grew with exactly the thing the endpoint is here to report.
        suggested = _roles_from_assignees(project_id, [r["id"] for r in rows])
        return Response(
            {
                "items": [
                    {
                        "id": str(r["id"]),
                        "name": r["name"],
                        "sequence_id": r["sequence_id"],
                        "start_date": str(r["start_date"]),
                        "target_date": str(r["target_date"]),
                        # What its assignee already implies, so the common row is a
                        # confirmation rather than a decision.
                        "suggested": suggested.get(str(r["id"])),
                    }
                    for r in rows
                ],
                "options": _project_role_options(project_id),
            },
            status=status.HTTP_200_OK,
        )

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="PROJECT")
    def post(self, request, slug, project_id):
        if not _visible_projects(request, slug).filter(id=project_id).exists():
            return Response({"error": "Project not found"}, status=status.HTTP_404_NOT_FOUND)
        denied = _plan_guard(request, project_id)
        if denied:
            return denied

        assignments = request.data.get("assignments") or {}
        if not isinstance(assignments, dict):
            return Response({"error": "assignments must be an object"}, status=status.HTTP_400_BAD_REQUEST)

        # Only items of THIS project, checked against the database rather than
        # trusted from the payload: the keys arrive from a browser.
        allowed = set(
            str(i)
            for i in Issue.issue_objects.filter(
                project_id=project_id, id__in=_uuid_keys(assignments)
            ).values_list("id", flat=True)
        )

        written, assigned = 0, 0
        for issue_id, role in assignments.items():
            if str(issue_id) not in allowed:
                continue
            role = str(role or "").strip()[:80]
            if not role:
                continue
            IssueRole.objects.update_or_create(issue_id=issue_id, defaults={"role": role})
            written += 1

            # Same rule as the single-item endpoint: exactly one holder, and only
            # onto an item nobody is on. Duplicated deliberately rather than
            # extracted — bulk and single must not drift apart silently, and a
            # shared helper that one of them stops calling is how they do.
            holders = list(
                ProjectTeamMember.objects.filter(project_id=project_id, member_id__isnull=False)
                .filter(roles__contains=[role])
                .values_list("member_id", flat=True)
            )
            if len(holders) == 1 and not IssueAssignee.objects.filter(
                issue_id=issue_id, deleted_at__isnull=True
            ).exists():
                issue = Issue.objects.filter(id=issue_id).values("workspace_id", "project_id").first()
                IssueAssignee.objects.get_or_create(
                    issue_id=issue_id,
                    assignee_id=holders[0],
                    defaults={"workspace_id": issue["workspace_id"], "project_id": issue["project_id"]},
                )
                assigned += 1

        return Response({"written": written, "assigned": assigned}, status=status.HTTP_200_OK)


class WorkspaceGithubInboxGapEndpoint(BaseAPIView):
    """Which repos are keeping issues in the inbox, and why.

    Two different problems wear the same face on the board. A repo NO project
    claims is a link somebody forgot — one edit and its issues file themselves.
    A repo SEVERAL projects claim cannot be routed at all, because guessing an
    owner would put work under a project that never asked for it.

    Reporting them together as "unrouted" is what makes the fixable ones look
    unfixable, so they come back apart.

    It used to count work items in the GHIN project and gave up early when that
    project was missing. GHIN was retired and soft-deleted, so the early return
    fired on every call: the Home widget received nothing and rendered its empty
    state, which asserts "every synced repo belongs to exactly one project" — a
    sentence that was flatly untrue while 27 issues sat in contested repos. A
    dashboard that asserts something false is worse than a blank one, so
    `tracked` now says how many issues this answer was computed from, and the
    widget stays silent about the happy path when the answer is "nothing has
    been captured yet".
    """

    @allow_permission(allowed_roles=[ROLE.ADMIN, ROLE.MEMBER], level="WORKSPACE")
    def get(self, request, slug):
        from .github_sync_task import _repos_to_sync
        from .models import ProjectWikiDoc

        claims = {}
        for pid, urls in ProjectWikiDoc.objects.filter(project__workspace__slug=slug).exclude(
            github_repo_urls=[]
        ).values_list("project_id", "github_repo_urls"):
            for url in urls or []:
                key = _repo_key_for(url)
                if key:
                    claims.setdefault(key, set()).add(pid)

        # Counted from the issues actually stuck, not from the repo list: a repo
        # whose issues have all been filed or dismissed is not a problem to
        # report, however it is linked.
        counts = defaultdict(int)
        for repo in _github_queue(slug).values_list("repo", flat=True):
            counts[repo] += 1

        synced = _repos_to_sync()
        names = dict(Project.objects.filter(workspace__slug=slug).values_list("id", "name"))

        unclaimed, contested = [], []
        for repo, count in sorted(counts.items(), key=lambda x: -x[1]):
            owners = claims.get(repo, set())
            if len(owners) == 0:
                unclaimed.append({"repo": repo, "count": count, "synced": repo in synced})
            elif len(owners) > 1:
                contested.append(
                    {
                        "repo": repo,
                        "count": count,
                        "projects": sorted(str(names.get(p, "")) for p in owners),
                    }
                )

        return Response(
            {
                "unclaimed": unclaimed,
                "contested": contested,
                "total": sum(counts.values()),
                # How much GitHub this workspace has ever captured. Zero means
                # the sync has never brought anything back — not that nothing is
                # stuck — and the widget has to be able to tell those apart.
                "tracked": GithubIssue.objects.filter(workspace__slug=slug).count(),
                # The sync is workspace-wide; its endpoint takes a project only
                # to anchor the permission check. The widget has no project of
                # its own, so one is chosen here — and it has to be a project
                # that will actually PASS that check.
                #
                # It used to be `_visible_projects(...).first()` with no
                # `order_by`, which is wrong twice. `_visible_projects` admits a
                # GUEST while GithubSyncNowEndpoint requires ADMIN or MEMBER, so
                # the button could be anchored on the one project in the
                # workspace where the caller is a viewer and 403 for a person who
                # is a member of nine others. And an unordered `.first()` on a
                # join has no defined answer at all: Postgres returns whatever the
                # plan happens to emit, so which project gates the button changed
                # between calls, which makes the failure unreproducible on top of
                # being wrong.
                #
                # `_writable_projects` asks the same two questions the decorator
                # asks, and `order_by("created_at", "id")` makes the pick stable —
                # `id` breaks the tie, because created_at is not unique.
                "sync_project_id": str(
                    _writable_projects(request, slug)
                    .filter(archived_at__isnull=True)
                    .order_by("created_at", "id")
                    .values_list("id", flat=True)
                    .first()
                    or ""
                )
                or None,
            },
            status=status.HTTP_200_OK,
        )
