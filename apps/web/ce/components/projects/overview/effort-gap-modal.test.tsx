/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * Recording the effort on the items the budget cannot cost.
 *
 * Every number typed here becomes money one multiplication later, so the two
 * things pinned are what is allowed to leave the box (a figure the server would
 * refuse must not be counted as "ready"), and what the reader is told when the
 * server kept some back: "3 recorded" on a request for five is a success message
 * hiding two refusals.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { EffortGapModal, parseDays } from "./effort-gap-modal";

const { getEffortGap, setEffortGap, setToast } = vi.hoisted(() => ({
  getEffortGap: vi.fn(),
  setEffortGap: vi.fn(),
  setToast: vi.fn(),
}));

vi.mock("@plane/propel/toast", () => ({
  TOAST_TYPE: { ERROR: "error", SUCCESS: "success", WARNING: "warning" },
  setToast,
}));
vi.mock("next/navigation", () => ({ useParams: () => ({ workspaceSlug: "arribada", projectId: "rewld" }) }));
vi.mock("@/hooks/store/use-issue-detail", () => ({
  useIssueDetail: () => ({ peekIssue: undefined, setPeekIssue: vi.fn() }),
}));
vi.mock("@/components/issues/peek-overview", () => ({ IssuePeekOverview: () => null }));
vi.mock("@/plane-web/services/arribada.service", () => ({
  ArribadaService: class {
    getEffortGap = getEffortGap;
    setEffortGap = setEffortGap;
  },
}));

const ITEMS = [
  {
    id: "i62",
    name: "Validate the private server",
    sequence_id: 62,
    start_date: "2026-01-05",
    target_date: "2026-06-30",
    state: "Done",
    finished: true,
    role: "software",
    window_days: 125,
  },
  {
    id: "i43",
    name: "Prepare for year 2",
    sequence_id: 43,
    start_date: "2026-10-12",
    target_date: "2027-01-11",
    state: "Todo",
    finished: false,
    role: "project manager",
    window_days: 64,
  },
  {
    id: "i66",
    name: "Consolidate documentation",
    sequence_id: 66,
    start_date: "2026-09-07",
    target_date: "2026-09-25",
    state: "Todo",
    finished: false,
    role: "project manager",
    window_days: 15,
  },
];

beforeEach(() => {
  getEffortGap.mockReset();
  setEffortGap.mockReset();
  setToast.mockReset();
  getEffortGap.mockResolvedValue({ items: ITEMS });
  setEffortGap.mockResolvedValue({ written: 2, rejected: 0, refused: 0 });
});

describe("parseDays", () => {
  it("reads what a person types for a number of days", () => {
    expect(parseDays("3")).toBe(3);
    expect(parseDays(" 0.5 ")).toBe(0.5);
    // A decimal comma is how half of this team types one.
    expect(parseDays("1,5")).toBe(1.5);
    // One decimal, like the column it lands in.
    expect(parseDays("2.26")).toBe(2.3);
  });

  it("refuses what the server would refuse", () => {
    for (const raw of ["", "  ", "0", "-1", "1000", "a week", "NaN", "Infinity"]) {
      expect(parseDays(raw), raw).toBeNull();
    }
  });
});

describe("the effort gap modal", () => {
  it("asks a finished item what it took and an open one how big it is", async () => {
    render(<EffortGapModal isOpen onClose={() => {}} onDone={() => {}} />);

    expect(await screen.findByLabelText("Days Validate the private server actually took")).toBeTruthy();
    expect(screen.getByLabelText("Estimated days for Prepare for year 2")).toBeTruthy();
    // The figure the answer replaces sits beside the box.
    expect(screen.getByText(/125 d\s+window/)).toBeTruthy();
  });

  it("sends only the rows that hold a usable number, as numbers", async () => {
    const onDone = vi.fn();
    const user = userEvent.setup();
    render(<EffortGapModal isOpen onClose={() => {}} onDone={onDone} />);

    fireEvent.change(await screen.findByLabelText("Days Validate the private server actually took"), {
      target: { value: "3" },
    });
    fireEvent.change(screen.getByLabelText("Estimated days for Prepare for year 2"), { target: { value: "1,5" } });
    fireEvent.change(screen.getByLabelText("Estimated days for Consolidate documentation"), {
      target: { value: "a week" },
    });

    // Two answers, and the third box is named as not being one.
    expect(screen.getByText("2 of 3 ready to save")).toBeTruthy();
    expect(screen.getByText(/1 is not a number of days/)).toBeTruthy();

    await user.click(screen.getByRole("button", { name: /^Record 2$/ }));

    await waitFor(() => expect(setEffortGap).toHaveBeenCalledTimes(1));
    expect(setEffortGap).toHaveBeenCalledWith("arribada", "rewld", { i62: 3, i43: 1.5 });
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1));
    expect(setToast.mock.calls[0][0]).toMatchObject({ type: "success", title: "2 recorded" });
  });

  it("says so when the server kept some back", async () => {
    setEffortGap.mockResolvedValue({ written: 1, rejected: 0, refused: 1 });
    const user = userEvent.setup();
    render(<EffortGapModal isOpen onClose={() => {}} onDone={() => {}} />);

    fireEvent.change(await screen.findByLabelText("Days Validate the private server actually took"), {
      target: { value: "3" },
    });
    fireEvent.change(screen.getByLabelText("Estimated days for Prepare for year 2"), { target: { value: "2" } });
    await user.click(screen.getByRole("button", { name: /^Record 2$/ }));

    await waitFor(() => expect(setToast).toHaveBeenCalledTimes(1));
    const toast = setToast.mock.calls[0][0];
    expect(toast.type).toBe("warning");
    expect(toast.title).toBe("1 recorded");
    expect(toast.message).toMatch(/1 estimate refused: only the lead plans this project/);
  });

  it("cannot save an empty pass", async () => {
    const user = userEvent.setup();
    render(<EffortGapModal isOpen onClose={() => {}} onDone={() => {}} />);

    const save = (await screen.findByRole("button", { name: /^Record 0$/ })) as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    await user.click(save);
    expect(setEffortGap).not.toHaveBeenCalled();
  });
});
