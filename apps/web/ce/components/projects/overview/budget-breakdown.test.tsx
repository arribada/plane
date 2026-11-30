/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * The cost policy, wired through the real budget block.
 *
 * `cost-breakdown.test.tsx` pins what the breakdown says. This pins that the
 * block feeds it the right block of figures and that a switch is a WRITE to the
 * project followed by a fresh read: a switch that only repainted the tab would
 * show one total here and send another to the funder.
 */
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { OverviewBudgetBlock } from "./budget-block";

const { getBudget, getProcurement, updateSchedule, setToast } = vi.hoisted(() => ({
  getBudget: vi.fn(),
  getProcurement: vi.fn(),
  updateSchedule: vi.fn(),
  setToast: vi.fn(),
}));

vi.mock("@plane/propel/toast", () => ({
  TOAST_TYPE: { ERROR: "error", SUCCESS: "success", WARNING: "warning", INFO: "info" },
  setToast,
}));
vi.mock("next/navigation", () => ({ useParams: () => ({ workspaceSlug: "arribada", projectId: "rewld" }) }));
vi.mock("@/hooks/store/use-project", () => ({
  useProject: () => ({ getProjectById: () => ({ id: "rewld", name: "Rewild Cyprus", identifier: "REWLD" }) }),
}));
vi.mock("@/hooks/store/user", () => ({ useUserPermissions: () => ({ allowPermissions: () => true }) }));
vi.mock("./spend-analysis", () => ({ SpendAnalysis: () => null }));
vi.mock("./spend-curve", () => ({ SpendCurve: () => null }));
vi.mock("@/plane-web/components/workspace/expense-modal", () => ({ ExpenseModal: () => null }));
vi.mock("@/plane-web/services/arribada.service", () => ({
  ArribadaService: class {
    getBudget = getBudget;
    getExpenses = vi.fn(async () => ({ expenses: [] }));
    getRoleRates = vi.fn(async () => ({ rates: [], known_roles: [], presets: [] }));
    getCalendar = vi.fn(async () => ({ days: [] }));
    getProcurement = getProcurement;
    getCurrencySettings = vi.fn(async () => null);
    updateSchedule = updateSchedule;
  },
}));

const gbp = (amount: number) =>
  new Intl.NumberFormat(undefined, { style: "currency", currency: "GBP", maximumFractionDigits: 0 }).format(amount);

const budget = (countUnestimated: boolean) => {
  // 700 recorded + 2100 finished + 2800 open, and (when counted) 3500 of windows.
  const guessed = countUnestimated ? 3500 : 0;
  const total = 5600 + guessed;
  return {
    display: null,
    span: { start_date: null, target_date: null },
    schedule_from_deliveries: false,
    cost_policy: { count_unestimated: countUnestimated, spent_basis: "finished" },
    allocation: {
      amount: 10000,
      currency: "GBP",
      committed: total,
      committed_currency: "GBP",
      remaining: 10000 - total,
      percent: total / 100,
      excluded_currencies: [],
      breakdown: {
        currency: "GBP",
        spent_basis: "finished",
        labour_recorded: 700,
        labour_finished: 2100,
        labour_open: 2800 + guessed,
        expenses_actual: 0,
        expenses_planned: 0,
        labour_spent: 2800,
        spent: 2800,
        unconfirmed: 0,
        to_come: 2800 + guessed,
        total,
      },
    },
    labour: {
      by_role: [],
      totals: [{ currency: "GBP", amount: total }],
      unrated_roles: [],
      unestimated: {
        items: 1,
        finished: 0,
        open: 1,
        days: 5,
        totals: [{ currency: "GBP", amount: 3500 }],
        counted: countUnestimated,
      },
    },
    expenses: { by_category: [], planned: [], actual: [], count: 0 },
  };
};

beforeEach(() => {
  getBudget.mockReset();
  getProcurement.mockReset();
  updateSchedule.mockReset();
  setToast.mockReset();
  getProcurement.mockResolvedValue({ requests: [], can_approve: true });
  updateSchedule.mockResolvedValue({});
});

describe("the cost breakdown in the budget block", () => {
  it("draws the server's cut, and the gap it left out", async () => {
    getBudget.mockResolvedValue(budget(false));
    render(<OverviewBudgetBlock />);

    expect((await screen.findByText("Spent so far")).nextElementSibling?.textContent).toBe(gbp(2800));
    expect(screen.getByText("Estimated total").nextElementSibling?.textContent).toBe(gbp(5600));
    expect(screen.getByText(/They are not in the figures above/)).toBeTruthy();
  });

  it("saves a switch on the project and reads the budget again", async () => {
    getBudget.mockResolvedValueOnce(budget(false)).mockResolvedValue(budget(true));
    const user = userEvent.setup();
    render(<OverviewBudgetBlock />);

    await user.click(await screen.findByRole("button", { name: "Costed from their dates" }));

    await waitFor(() => expect(updateSchedule).toHaveBeenCalledTimes(1));
    expect(updateSchedule).toHaveBeenCalledWith("arribada", "rewld", { cost_count_unestimated: true });
    // The figures on screen are the SERVER's second answer, not a local repaint.
    await waitFor(() => expect(getBudget).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.getByText("Estimated total").nextElementSibling?.textContent).toBe(gbp(9100)));
    expect(screen.getByText(/They are costed from their date windows/)).toBeTruthy();
  });

  it("says why when the server refuses the switch, and changes nothing on screen", async () => {
    getBudget.mockResolvedValue(budget(false));
    // The shape the service rejects with (see `rethrow` in api-error.ts).
    updateSchedule.mockRejectedValue({
      status: 403,
      offline: false,
      error: "Only the project lead can change this.",
    });
    const user = userEvent.setup();
    render(<OverviewBudgetBlock />);

    await user.click(await screen.findByRole("button", { name: "Costed from their dates" }));

    await waitFor(() => expect(setToast).toHaveBeenCalledTimes(1));
    expect(setToast.mock.calls[0][0]).toMatchObject({
      type: "error",
      message: "Only the project lead can change this.",
    });
    expect(getBudget).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Estimated total").nextElementSibling?.textContent).toBe(gbp(5600));
  });

  it("is not offered to a member the server would refuse", async () => {
    getBudget.mockResolvedValue(budget(false));
    getProcurement.mockResolvedValue({ requests: [], can_approve: false });
    render(<OverviewBudgetBlock />);

    const other = (await screen.findByRole("button", { name: "Costed from their dates" })) as HTMLButtonElement;
    expect(other.disabled).toBe(true);
    expect(screen.getByText("The project lead chooses these.")).toBeTruthy();
  });
});
