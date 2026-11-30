/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * A warning the reader cannot act on is noise, so each one is held to its button.
 *
 * Two of them had the wrong offer. "This project has no planned start or end
 * date" had none at all. "N open work item(s) are past their due date" sent the
 * reader to the whole work-item list to go and find them. Both are pinned here,
 * with a warning that must stay button-less as the control: a renderer that put
 * a button on everything would pass the first two on its own.
 */
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { OverviewWarnings } from "./warnings-block";

const { push } = vi.hoisted(() => ({ push: vi.fn() }));

vi.mock("next/navigation", () => ({ useParams: () => ({ workspaceSlug: "arribada", projectId: "rewld" }) }));
vi.mock("@/hooks/use-app-router", () => ({ useAppRouter: () => ({ push }) }));

type Severity = "error" | "warning" | "info";
const warning = (code: string, message: string, severity: Severity = "warning") => ({ code, message, severity });

const handlers = () => ({
  onConfigureLinks: vi.fn(),
  onFixDisciplines: vi.fn(),
  onFixAssignees: vi.fn(),
  onFixDates: vi.fn(),
  onFixOverdue: vi.fn(),
  onFixProjectDates: vi.fn(),
});

/** The row a message sits in, so a button is tied to ITS warning. */
const rowOf = (message: string) => screen.getByText(message).parentElement as HTMLElement;

beforeEach(() => push.mockReset());

describe("the overdue warning", () => {
  it("hands back the rows and also offers the timeline", async () => {
    const on = handlers();
    const user = userEvent.setup();
    render(
      <OverviewWarnings
        warnings={[warning("overdue_items", "2 open work item(s) are past their due date.", "error")]}
        {...on}
      />
    );
    const row = within(rowOf("2 open work item(s) are past their due date."));

    await user.click(row.getByRole("button", { name: "Review" }));
    expect(on.onFixOverdue).toHaveBeenCalledTimes(1);
    expect(push).not.toHaveBeenCalled();

    await user.click(row.getByRole("button", { name: "Timeline" }));
    expect(push).toHaveBeenCalledWith("/arribada/projects/rewld/timeline/");
    expect(on.onFixOverdue).toHaveBeenCalledTimes(1);
  });
});

describe("the project-window warnings", () => {
  it("offers the dates shortcut when the project has none", async () => {
    const on = handlers();
    const user = userEvent.setup();
    render(
      <OverviewWarnings
        warnings={[warning("no_project_dates", "This project has no planned start or end date.")]}
        {...on}
      />
    );

    await user.click(
      within(rowOf("This project has no planned start or end date.")).getByRole("button", { name: "Set dates" })
    );

    expect(on.onFixProjectDates).toHaveBeenCalledTimes(1);
    // Not the work-item dates modal, which is a different fix behind the same label.
    expect(on.onFixDates).not.toHaveBeenCalled();
  });

  it("offers the same shortcut when the planned end is in the past", async () => {
    const on = handlers();
    const user = userEvent.setup();
    render(
      <OverviewWarnings
        warnings={[warning("past_target", "The planned end date (2026-10-31) is in the past.")]}
        {...on}
      />
    );

    await user.click(screen.getByRole("button", { name: "Change dates" }));

    expect(on.onFixProjectDates).toHaveBeenCalledTimes(1);
  });

  it("keeps the work-item dates fix on the undated warning", async () => {
    const on = handlers();
    const user = userEvent.setup();
    render(<OverviewWarnings warnings={[warning("undated_items", "18 work item(s) have no dates.")]} {...on} />);

    await user.click(screen.getByRole("button", { name: "Set dates" }));

    expect(on.onFixDates).toHaveBeenCalledTimes(1);
    expect(on.onFixProjectDates).not.toHaveBeenCalled();
  });
});

describe("a warning with nothing to press", () => {
  it("draws no button", () => {
    render(
      <OverviewWarnings warnings={[warning("something_new", "A warning this build has no fix for.")]} {...handlers()} />
    );

    expect(screen.getByText("A warning this build has no fix for.")).toBeTruthy();
    expect(screen.queryAllByRole("button")).toHaveLength(0);
  });
});
