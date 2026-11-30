/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * The dates modal: opening a work item from a row, and the overdue reading.
 *
 * Two things here are easy to get wrong and invisible when they are.
 *
 * The side panel can re-date or delete the row it was opened from. If the modal
 * comes back showing the list it had, the reader saves a date onto a deleted
 * item and is told it worked. So the list is refetched on return, and what was
 * typed on the OTHER rows has to survive that refetch.
 *
 * The overdue reading opens on the dates the items already have. If "ready to
 * save" counted every row, pressing Save would rewrite every overdue item with
 * its own dates and report "2 rescheduled" for a no-op. Only changed rows go.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { OverdueGapModal, UndatedGapModal } from "./undated-gap-modal";

const { getUndatedGap, getOverdueGap, setUndatedGap, setToast, peekStore } = vi.hoisted(() => ({
  getUndatedGap: vi.fn(),
  getOverdueGap: vi.fn(),
  setUndatedGap: vi.fn(),
  setToast: vi.fn(),
  // The slice of the issue-detail store the hook reads. A plain object: the
  // tests re-render by hand when they change it, which is what a MobX observer
  // would do for them in the app.
  peekStore: { peekIssue: undefined as { issueId: string } | undefined, setPeekIssue: vi.fn() },
}));

vi.mock("@plane/propel/toast", () => ({
  TOAST_TYPE: { ERROR: "error", SUCCESS: "success", WARNING: "warning" },
  setToast,
}));
vi.mock("next/navigation", () => ({ useParams: () => ({ workspaceSlug: "arribada", projectId: "rewld" }) }));
vi.mock("@/hooks/store/use-issue-detail", () => ({ useIssueDetail: () => peekStore }));
vi.mock("@/components/issues/peek-overview", () => ({
  IssuePeekOverview: () => <div data-testid="side-panel" />,
}));
vi.mock("@/plane-web/services/arribada.service", () => ({
  ArribadaService: class {
    getUndatedGap = getUndatedGap;
    getOverdueGap = getOverdueGap;
    setUndatedGap = setUndatedGap;
  },
}));

const row = (id: string, name: string, over: Record<string, unknown> = {}) => ({
  id,
  name,
  sequence_id: Number(id.replace(/\D/g, "")) || 1,
  start_date: null,
  target_date: null,
  suggested_start: "2026-11-30",
  suggested_target: "2026-11-30",
  effort_days: null,
  ...over,
});

const noop = () => {};

beforeEach(() => {
  getUndatedGap.mockReset();
  getOverdueGap.mockReset();
  setUndatedGap.mockReset();
  setToast.mockReset();
  peekStore.peekIssue = undefined;
  peekStore.setPeekIssue.mockReset();
  peekStore.setPeekIssue.mockImplementation((next: { issueId: string } | undefined) => {
    peekStore.peekIssue = next;
  });
  setUndatedGap.mockResolvedValue({ written: 1, rejected: 0 });
});

describe("opening a work item from a row", () => {
  it("opens that item's side panel and steps aside", async () => {
    getUndatedGap.mockResolvedValue({ items: [row("i44", "Year 2"), row("i45", "Software optimisation")] });
    const user = userEvent.setup();
    render(<UndatedGapModal isOpen onClose={noop} onDone={noop} onOpenTimeline={noop} />);

    await user.click(await screen.findByRole("button", { name: /Year 2/ }));

    expect(peekStore.setPeekIssue).toHaveBeenCalledWith({
      workspaceSlug: "arribada",
      projectId: "rewld",
      issueId: "i44",
    });
    expect(await screen.findByTestId("side-panel")).toBeTruthy();
    // Stepped aside, not layered: two overlays each trapping focus is a dead end.
    expect(screen.queryByText("Give these work items dates")).toBeNull();
  });

  it("comes back refetched, keeping what was typed on the other rows", async () => {
    getUndatedGap.mockResolvedValueOnce({
      items: [row("i44", "Year 2"), row("i45", "Software optimisation")],
    });
    const onDone = vi.fn();
    const user = userEvent.setup();
    const view = render(<UndatedGapModal isOpen onClose={noop} onDone={onDone} onOpenTimeline={noop} />);

    fireEvent.change(await screen.findByLabelText("Due date for Software optimisation"), {
      target: { value: "2027-06-30" },
    });
    await user.click(screen.getByRole("button", { name: /Year 2/ }));
    await screen.findByTestId("side-panel");

    // "Year 2" was deleted in the panel: the server no longer lists it. The
    // panel closes, which the store reports by clearing the peeked item.
    getUndatedGap.mockResolvedValueOnce({ items: [row("i45", "Software optimisation")] });
    peekStore.peekIssue = undefined;
    // A NEW `onClose` identity, on purpose. The modal is a MobX observer, which
    // is memoised: re-rendering it with the very same props is skipped, and in
    // the app it is the store that wakes it. This stands in for that wake-up.
    view.rerender(<UndatedGapModal isOpen onClose={() => {}} onDone={onDone} onOpenTimeline={noop} />);

    expect(await screen.findByText("Give these work items dates")).toBeTruthy();
    await waitFor(() => expect(screen.queryByRole("button", { name: /Year 2/ })).toBeNull());
    expect(getUndatedGap).toHaveBeenCalledTimes(2);
    expect((screen.getByLabelText("Due date for Software optimisation") as HTMLInputElement).value).toBe("2027-06-30");
    expect(screen.queryByTestId("side-panel")).toBeNull();

    // The page behind is told on close, even though nothing was saved from here:
    // its "18 work items have no dates" is now wrong.
    expect(onDone).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onDone).toHaveBeenCalledTimes(1);
  });

  it("does not refetch the page when the panel was never opened", async () => {
    // The control for the test above: Cancel on its own changes nothing, so it
    // must not cost the page a reload.
    getUndatedGap.mockResolvedValue({ items: [row("i44", "Year 2")] });
    const onDone = vi.fn();
    const user = userEvent.setup();
    render(<UndatedGapModal isOpen onClose={noop} onDone={onDone} onOpenTimeline={noop} />);

    await user.click(await screen.findByRole("button", { name: "Cancel" }));

    expect(onDone).not.toHaveBeenCalled();
    expect(getUndatedGap).toHaveBeenCalledTimes(1);
  });
});

describe("the overdue reading", () => {
  const late = [
    row("i66", "Consolidate documentation", {
      start_date: "2026-09-07",
      target_date: "2026-09-25",
      suggested_start: "2026-09-07",
      suggested_target: "2026-09-25",
      days_late: 66,
    }),
    row("i69", "Confirm data flow", {
      start_date: "2026-09-14",
      target_date: "2026-09-18",
      suggested_start: "2026-09-14",
      suggested_target: "2026-09-18",
      days_late: 73,
    }),
  ];

  it("reads the overdue rows, not the undated ones, and saves nothing untouched", async () => {
    getOverdueGap.mockResolvedValue({ items: late });
    render(<OverdueGapModal isOpen onClose={noop} onDone={noop} onOpenTimeline={noop} />);

    expect(await screen.findByText("Work items past their due date")).toBeTruthy();
    expect(getOverdueGap).toHaveBeenCalledTimes(1);
    expect(getUndatedGap).not.toHaveBeenCalled();
    expect(screen.getByText("66 d late")).toBeTruthy();
    // Both rows carry two valid dates and neither is an answer yet.
    expect(screen.getByText("0 of 2 changed")).toBeTruthy();
    expect((screen.getByRole("button", { name: /^Save 0$/ }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("sends only the rows somebody changed", async () => {
    getOverdueGap.mockResolvedValue({ items: late });
    const onDone = vi.fn();
    const user = userEvent.setup();
    render(<OverdueGapModal isOpen onClose={noop} onDone={onDone} onOpenTimeline={noop} />);

    fireEvent.change(await screen.findByLabelText("Due date for Confirm data flow"), {
      target: { value: "2026-12-11" },
    });
    expect(screen.getByText("1 of 2 changed")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: /^Save 1$/ }));

    await waitFor(() => expect(setUndatedGap).toHaveBeenCalledTimes(1));
    expect(setUndatedGap).toHaveBeenCalledWith("arribada", "rewld", {
      i69: { start_date: "2026-09-14", target_date: "2026-12-11" },
    });
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1));
  });

  it("offers the timeline from inside the modal", async () => {
    getOverdueGap.mockResolvedValue({ items: late });
    const onOpenTimeline = vi.fn();
    const onClose = vi.fn();
    const user = userEvent.setup();
    render(<OverdueGapModal isOpen onClose={onClose} onDone={noop} onOpenTimeline={onOpenTimeline} />);

    await user.click(await screen.findByRole("button", { name: "See them on the timeline" }));

    expect(onOpenTimeline).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
