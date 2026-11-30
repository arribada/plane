# Copyright (c) 2026-present Arribada Initiative and contributors
# SPDX-License-Identifier: AGPL-3.0-only
# See the LICENSE file for details.

"""What a project has SPENT, what is still to come, and what was never estimated.

The budget used to answer one question, "what will this cost", and it answered
it from the calendar: a dated work item with no recorded effort was charged every
working day of its window. On Rewild Cyprus that was about 1,290 person-days, for
work whose items with a real figure ran at a day or two each. And nothing on the
page said how much of the total had already gone.

Three rules are pinned here, each in both directions, through the endpoint:

* an item nobody estimated is NOT costed from its window unless the project asks
  for that, and is named either way;
* a finished item costs what it took, a cancelled one only what was recorded;
* the total is cut into spent / unconfirmed / to come, and the project's basis
  decides which side finished-but-unconfirmed work falls on, without moving the
  total by a penny.

Run explicitly: `python -m pytest plane/arribada/test_cost_policy.py`
"""

from datetime import date, timedelta

import pytest
from django.urls import reverse
from django.utils import timezone

from plane.arribada.models import (
    IssueEffort,
    IssueRole,
    ProjectExpense,
    ProjectSchedule,
    ProjectTeamMember,
    WorkspaceRoleRate,
)
from plane.db.models import Issue, State

# A working week with nothing in the way: Monday 3rd to Friday 7th August 2026.
MONDAY = date(2026, 8, 3)
FRIDAY = date(2026, 8, 7)
# £100 x 7 hours: one person-day of firmware.
DAY = 700.0


def url(world, name):
    return reverse(name, kwargs={"slug": world["slug"], "project_id": world["project_id"]})


def budget(world, caller="member"):
    response = world["clients"][caller].get(url(world, "arribada-project-budget"))
    assert response.status_code == 200, response.data
    return response.data


@pytest.fixture
def costed(money_project):
    """The money project with a firmware rate and a GBP allocation, so every
    figure below is a recorded one and no exchange rate sits in the middle."""
    WorkspaceRoleRate.objects.create(
        workspace=money_project["workspace"],
        role="firmware",
        hourly_rate=100,
        hours_per_day=7,
        currency="GBP",
    )
    row, _ = ProjectSchedule.objects.get_or_create(project=money_project["project"])
    row.budget_amount = 100000
    row.budget_currency = "GBP"
    row.save()
    money_project["cancelled_state"] = State.objects.create(
        name="Cancelled",
        project=money_project["project"],
        workspace=money_project["workspace"],
        group="cancelled",
        sequence=3,
    )
    return money_project


def item(world, name, state=None, start=MONDAY, target=FRIDAY, days=None, actual=None, role="firmware"):
    issue = Issue.objects.create(
        name=name,
        project=world["project"],
        workspace=world["workspace"],
        state=state or world["state"],
        start_date=start,
        target_date=target,
        created_by=world["users"]["owner"],
    )
    if role:
        IssueRole.objects.create(issue=issue, role=role)
    if days is not None or actual is not None:
        IssueEffort.objects.create(
            issue=issue, days=days if days is not None else actual, actual_days=actual
        )
    return issue


def policy(world, **fields):
    ProjectSchedule.objects.filter(project=world["project"]).update(**fields)


def amount(totals):
    """The single GBP figure in a `totals` list, or 0 when it is empty."""
    assert len(totals) <= 1, totals
    return totals[0]["amount"] if totals else 0.0


# --- an item nobody estimated ------------------------------------------------


def test_an_unestimated_item_is_named_and_not_costed_until_the_project_asks(costed):
    """Mon-Fri with no effort is a window, not five person-days.

    Off (the default): out of every total, and named with what the window would
    be worth. On: in the total, from the span, and still named. Both halves in
    one test, because a switch that is only ever read one way proves nothing
    about the other.
    """
    item(costed, "Validate the server")

    payload = budget(costed)
    assert payload["cost_policy"] == {"count_unestimated": False, "spent_basis": "finished"}
    assert payload["labour"]["totals"] == []
    assert payload["labour"]["from_span"] == 0
    assert payload["allocation"]["committed"] == 0.0
    gap = payload["labour"]["unestimated"]
    assert (gap["items"], gap["open"], gap["finished"], gap["days"]) == (1, 1, 0, 5.0)
    assert gap["counted"] is False
    assert amount(gap["totals"]) == 5 * DAY

    policy(costed, cost_count_unestimated=True)

    payload = budget(costed)
    assert amount(payload["labour"]["totals"]) == 5 * DAY
    assert payload["labour"]["from_span"] == 1
    assert payload["allocation"]["committed"] == 5 * DAY
    assert payload["labour"]["unestimated"]["counted"] is True
    assert payload["labour"]["unestimated"]["items"] == 1


def test_an_estimated_item_is_never_in_the_unestimated_gap(costed):
    """The control for the test above: with an effort on it, the same item is
    costed whichever way the switch points and the gap is empty."""
    item(costed, "Bring up the radio", days=2)

    for flag in (False, True):
        policy(costed, cost_count_unestimated=flag)
        payload = budget(costed)
        assert amount(payload["labour"]["totals"]) == 2 * DAY
        assert payload["labour"]["unestimated"]["items"] == 0
        assert payload["labour"]["from_effort"] == 1


# --- what a finished, an open and a cancelled item cost ----------------------


def test_a_finished_item_costs_what_it_took_not_what_was_planned(costed):
    """Planned for a week, done in a day: one day. The estimate survives in the
    row (it is the only evidence of how good the estimate was) and is not money."""
    item(costed, "Configure the gateway", state=costed["done_state"], days=5, actual=1)

    payload = budget(costed)
    assert amount(payload["labour"]["totals"]) == 1 * DAY
    assert amount(payload["labour"]["buckets"]["recorded"]["totals"]) == 1 * DAY
    assert payload["labour"]["buckets"]["finished"]["items"] == 0
    assert payload["labour"]["buckets"]["open"]["items"] == 0


def test_an_open_item_with_days_already_on_it_is_part_spent_and_part_to_come(costed):
    """Two days recorded against an estimate of five: two spent, three to come.

    It used to cost two, full stop: the actual replaced the estimate the moment
    it was typed, so recording progress on a task made the project cheaper.
    """
    item(costed, "Long test", days=5, actual=2)

    labour = budget(costed)["labour"]
    assert amount(labour["buckets"]["recorded"]["totals"]) == 2 * DAY
    assert amount(labour["buckets"]["open"]["totals"]) == 3 * DAY
    assert amount(labour["totals"]) == 5 * DAY
    # One work item, two parts, counted once.
    assert labour["from_effort"] == 1


def test_an_open_item_that_overran_its_estimate_has_nothing_left_to_come(costed):
    """The other side of the split: six days on an estimate of five is six
    spent and no negative remainder."""
    item(costed, "Harder than it looked", days=5, actual=6)

    labour = budget(costed)["labour"]
    assert amount(labour["buckets"]["recorded"]["totals"]) == 6 * DAY
    assert labour["buckets"]["open"]["items"] == 0
    assert amount(labour["totals"]) == 6 * DAY


def test_a_cancelled_item_costs_only_what_was_recorded_against_it(costed):
    """Cancelled with nothing recorded is not money, and says so; cancelled with
    a day already spent is that day."""
    item(costed, "Dropped before it started", state=costed["cancelled_state"], days=5)

    payload = budget(costed)
    assert payload["labour"]["totals"] == []
    assert payload["labour"]["cancelled_items"] == 1

    item(costed, "Dropped after a day", state=costed["cancelled_state"], days=5, actual=1)

    payload = budget(costed)
    assert amount(payload["labour"]["totals"]) == 1 * DAY
    assert payload["labour"]["cancelled_items"] == 1


def test_a_cancelled_item_is_not_costed_from_its_window_even_when_the_project_counts_windows(costed):
    """The span switch is about items nobody estimated, not about work nobody
    will do. A cancelled item is outside it and outside the gap."""
    policy(costed, cost_count_unestimated=True)
    item(costed, "Dropped, never estimated", state=costed["cancelled_state"])

    payload = budget(costed)
    assert payload["labour"]["totals"] == []
    assert payload["labour"]["unestimated"]["items"] == 0
    assert payload["labour"]["cancelled_items"] == 1


def test_a_finished_item_with_no_dates_is_money_once_somebody_records_it(costed):
    """A quick job, never dated, finished, "took a day". It was left out for
    good by the dated-only filter. It lands on the day it was completed."""
    done = item(costed, "Hotfix", state=costed["done_state"], start=None, target=None, actual=1)
    assert Issue.objects.get(id=done.id).completed_at is not None, (
        "the fixture no longer stamps completed_at, so this test would pass for the wrong reason"
    )

    payload = budget(costed)
    assert amount(payload["labour"]["totals"]) == 1 * DAY
    assert payload["labour"]["undated_with_effort"] == 0

    # The control: an OPEN undated item with an estimate has no day to land on.
    # It stays out of the figures, and is counted so the omission is a stated one.
    item(costed, "Some day", start=None, target=None, days=3)

    payload = budget(costed)
    assert amount(payload["labour"]["totals"]) == 1 * DAY
    assert payload["labour"]["undated_with_effort"] == 1


# --- spent, unconfirmed, to come ---------------------------------------------


@pytest.fixture
def mixed(costed):
    """One of each: confirmed, finished-unconfirmed, open, plus a paid and a
    budgeted expense line."""
    item(costed, "Confirmed", state=costed["done_state"], days=2, actual=1)  # 700 recorded
    item(costed, "Finished, nobody said", state=costed["done_state"], days=3)  # 2100 finished
    item(costed, "Still to do", days=4)  # 2800 open
    ProjectExpense.objects.create(
        project=costed["project"],
        label="Boards",
        amount=500,
        currency="GBP",
        planned=False,
        incurred_on=MONDAY,
    )
    ProjectExpense.objects.create(
        project=costed["project"], label="Field trip", amount=300, currency="GBP", planned=True
    )
    return costed


def test_the_breakdown_cuts_the_total_by_what_is_known(mixed):
    payload = budget(mixed)
    cut = payload["allocation"]["breakdown"]

    assert cut["labour_recorded"] == 700.0
    assert cut["labour_finished"] == 2100.0
    assert cut["labour_open"] == 2800.0
    assert cut["expenses_actual"] == 500.0
    assert cut["expenses_planned"] == 300.0
    # Default basis: finished work is spent.
    assert cut["spent_basis"] == "finished"
    assert cut["spent"] == 700.0 + 2100.0 + 500.0
    assert cut["unconfirmed"] == 0.0
    assert cut["to_come"] == 2800.0 + 300.0
    # The three parts are the total, and the total is `committed` by another road.
    assert cut["spent"] + cut["unconfirmed"] + cut["to_come"] == cut["total"]
    assert cut["total"] == payload["allocation"]["committed"] == 6400.0
    # The single-currency reading carries the same cut.
    assert payload["display"]["breakdown"]["spent"] == cut["spent"]
    assert payload["display"]["breakdown"]["total"] == payload["display"]["committed"]


def test_the_recorded_basis_moves_unconfirmed_work_out_of_spent_and_nothing_else(mixed):
    """Same rows, the other basis. `spent` drops by exactly the finished-but-
    unconfirmed work, which appears on its own line, and the total does not move."""
    before = budget(mixed)["allocation"]

    policy(mixed, cost_spent_basis="recorded")
    after = budget(mixed)["allocation"]
    cut = after["breakdown"]

    assert cut["spent_basis"] == "recorded"
    assert cut["spent"] == 700.0 + 500.0
    assert cut["unconfirmed"] == 2100.0
    assert cut["to_come"] == before["breakdown"]["to_come"] == 3100.0
    assert cut["total"] == before["breakdown"]["total"] == 6400.0
    assert after["committed"] == before["committed"]


def test_the_curve_spends_the_same_labour_the_headline_does(mixed):
    """The line and the figure are one sum. Before, the curve's `spent` was paid
    expense lines only, so a project that had finished a third of its work drew
    a flat line at the price of its parts."""
    last = budget(mixed)["curve"]["points"][-1]
    assert last["committed"] == 700.0 + 2100.0 + 2800.0 + 500.0  # the undated budget line has no day
    assert last["spent"] == 700.0 + 2100.0 + 500.0

    policy(mixed, cost_spent_basis="recorded")
    last = budget(mixed)["curve"]["points"][-1]
    assert last["spent"] == 700.0 + 500.0
    assert last["committed"] == 700.0 + 2100.0 + 2800.0 + 500.0


# --- who may change the policy -----------------------------------------------


def test_the_cost_policy_is_the_leads_to_change(costed):
    """One switch moves the committed total in the funder report, so a member
    who could flip it could make an overrun disappear. Refused, then allowed."""
    schedule = url(costed, "arribada-project-schedule")

    refused = costed["clients"]["member"].patch(
        schedule, {"cost_count_unestimated": True}, format="json"
    )
    assert refused.status_code == 403, refused.data
    assert ProjectSchedule.objects.get(project=costed["project"]).cost_count_unestimated is False

    ProjectTeamMember.objects.create(
        project=costed["project"],
        name="Lead",
        email="lead@arribada.test",
        member=costed["users"]["lead"],
        is_lead=True,
    )
    allowed = costed["clients"]["lead"].patch(
        schedule, {"cost_count_unestimated": True, "cost_spent_basis": "recorded"}, format="json"
    )
    assert allowed.status_code == 200, allowed.data
    assert allowed.data["cost_count_unestimated"] is True
    assert allowed.data["cost_spent_basis"] == "recorded"
    row = ProjectSchedule.objects.get(project=costed["project"])
    assert (row.cost_count_unestimated, row.cost_spent_basis) == (True, "recorded")

    # And a value that is not one of the two is a 400 that writes nothing.
    bad = costed["clients"]["lead"].patch(schedule, {"cost_spent_basis": "vibes"}, format="json")
    assert bad.status_code == 400, bad.data
    bad = costed["clients"]["lead"].patch(schedule, {"cost_count_unestimated": "yes"}, format="json")
    assert bad.status_code == 400, bad.data
    row = ProjectSchedule.objects.get(project=costed["project"])
    assert (row.cost_count_unestimated, row.cost_spent_basis) == (True, "recorded")


def test_setting_a_date_does_not_need_the_lead_and_does_not_touch_the_policy(costed):
    """The guard is on the two policy columns, not on the row: a member setting
    the project's dates is not asked the lead question because of them."""
    response = costed["clients"]["member"].patch(
        url(costed, "arribada-project-schedule"), {"start_date": "2026-08-03"}, format="json"
    )
    assert response.status_code == 200, response.data
    row = ProjectSchedule.objects.get(project=costed["project"])
    assert row.start_date == MONDAY
    assert (row.cost_count_unestimated, row.cost_spent_basis) == (False, "finished")


# --- closing the gap ---------------------------------------------------------


def test_the_effort_gap_lists_exactly_what_the_budget_calls_unestimated(costed):
    """Two screens, one population. The fixture carries one of everything that
    must NOT be listed, so an empty filter cannot pass for a correct one."""
    open_gap = item(costed, "Open, no figure")
    done_gap = item(costed, "Done, no figure", state=costed["done_state"])
    item(costed, "Has an estimate", days=2)
    item(costed, "Cancelled", state=costed["cancelled_state"])
    item(costed, "No dates", start=None, target=None)

    response = costed["clients"]["member"].get(url(costed, "arribada-project-effort-gap"))
    assert response.status_code == 200, response.data
    listed = {row["id"]: row for row in response.data["items"]}

    assert set(listed) == {str(open_gap.id), str(done_gap.id)}
    assert listed[str(open_gap.id)]["finished"] is False
    assert listed[str(done_gap.id)]["finished"] is True
    assert listed[str(open_gap.id)]["window_days"] == 5
    assert budget(costed)["labour"]["unestimated"]["items"] == len(listed) == 2


def test_recording_the_gap_writes_an_actual_for_finished_work_and_an_estimate_for_open(costed):
    open_gap = item(costed, "Open, no figure")
    done_gap = item(costed, "Done, no figure", state=costed["done_state"])
    estimated = item(costed, "Already estimated", days=2)

    response = costed["clients"]["member"].post(
        url(costed, "arribada-project-effort-gap"),
        {
            "efforts": {
                str(open_gap.id): 3,
                str(done_gap.id): "1.5",
                # Not in the gap any more: skipped, never overwritten.
                str(estimated.id): 99,
            }
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    assert response.data == {"written": 2, "rejected": 0, "refused": 0}

    open_row = IssueEffort.objects.get(issue=open_gap)
    assert (float(open_row.days), open_row.actual_days) == (3.0, None)
    done_row = IssueEffort.objects.get(issue=done_gap)
    assert (float(done_row.days), float(done_row.actual_days)) == (1.5, 1.5)
    assert float(IssueEffort.objects.get(issue=estimated).days) == 2.0

    payload = budget(costed)
    assert payload["labour"]["unestimated"]["items"] == 0
    assert amount(payload["labour"]["buckets"]["recorded"]["totals"]) == 1.5 * DAY
    # The open three days and the two that were already estimated.
    assert amount(payload["labour"]["buckets"]["open"]["totals"]) == 5 * DAY


def test_the_gap_refuses_a_figure_the_effort_endpoint_would_refuse(costed):
    zero = item(costed, "Zero")
    huge = item(costed, "Huge")
    words = item(costed, "Words")
    good = item(costed, "Good")

    response = costed["clients"]["member"].post(
        url(costed, "arribada-project-effort-gap"),
        {
            "efforts": {
                str(zero.id): 0,
                str(huge.id): 1000,
                str(words.id): "a week",
                str(good.id): 2,
            }
        },
        format="json",
    )
    assert response.status_code == 200, response.data
    assert response.data == {"written": 1, "rejected": 3, "refused": 0}
    assert IssueEffort.objects.filter(issue__project=costed["project"]).count() == 1


def test_under_lead_only_edits_a_member_confirms_actuals_and_is_refused_estimates(costed):
    """The estimate is the plan and the actual is the work. A member on a
    governed project can still say what finished work took; their estimate for
    open work is counted as refused, not dropped in silence."""
    ProjectTeamMember.objects.create(
        project=costed["project"],
        name="Lead",
        email="lead@arribada.test",
        member=costed["users"]["lead"],
        is_lead=True,
    )
    policy(costed, lead_only_edits=True)
    open_gap = item(costed, "Open")
    done_gap = item(costed, "Done", state=costed["done_state"])
    body = {"efforts": {str(open_gap.id): 3, str(done_gap.id): 1}}

    response = costed["clients"]["member"].post(
        url(costed, "arribada-project-effort-gap"), body, format="json"
    )
    assert response.status_code == 200, response.data
    assert response.data == {"written": 1, "rejected": 0, "refused": 1}
    assert not IssueEffort.objects.filter(issue=open_gap).exists()
    assert IssueEffort.objects.filter(issue=done_gap).exists()

    # The lead is not refused: the same estimate lands.
    response = costed["clients"]["lead"].post(
        url(costed, "arribada-project-effort-gap"), {"efforts": {str(open_gap.id): 3}}, format="json"
    )
    assert response.data == {"written": 1, "rejected": 0, "refused": 0}
    assert float(IssueEffort.objects.get(issue=open_gap).days) == 3.0


# --- the overdue rows behind the warning --------------------------------------


def test_the_overdue_list_is_the_rows_the_overview_counts(costed):
    """`?kind=overdue` hands back the rows behind "N open work item(s) are past
    their due date". Same predicate, so the same N, with one of each thing that
    must not be in it."""
    today = timezone.localdate()
    late = item(costed, "Late", start=today - timedelta(days=10), target=today - timedelta(days=3))
    late_no_start = item(costed, "Late, no start", start=None, target=today - timedelta(days=1))
    item(costed, "Due today", start=today, target=today)
    item(costed, "Future", start=today, target=today + timedelta(days=5))
    item(
        costed,
        "Late but finished",
        state=costed["done_state"],
        start=today - timedelta(days=10),
        target=today - timedelta(days=3),
    )

    response = costed["clients"]["member"].get(
        url(costed, "arribada-project-undated-gap"), {"kind": "overdue"}
    )
    assert response.status_code == 200, response.data
    rows = response.data["items"]

    # Most overdue first.
    assert [row["id"] for row in rows] == [str(late.id), str(late_no_start.id)]
    assert rows[0]["days_late"] == 3
    assert rows[0]["suggested_target"] == str(today - timedelta(days=3))
    # No start: a one-day item on its due date, not stretched back to the
    # project's start.
    assert rows[1]["suggested_start"] == str(today - timedelta(days=1))

    overview = costed["clients"]["member"].get(url(costed, "arribada-project-overview"))
    assert overview.status_code == 200, overview.data
    assert overview.data["items"]["overdue"] == len(rows) == 2


def test_the_undated_list_is_unchanged_by_the_new_parameter(costed):
    """Without `kind`, the endpoint answers what it always did: open items
    missing a date, and not the overdue ones."""
    today = timezone.localdate()
    undated = item(costed, "No dates", start=None, target=None)
    item(costed, "Late", start=today - timedelta(days=10), target=today - timedelta(days=3))

    response = costed["clients"]["member"].get(url(costed, "arribada-project-undated-gap"))
    assert [row["id"] for row in response.data["items"]] == [str(undated.id)]
    assert response.data["items"][0]["days_late"] is None
