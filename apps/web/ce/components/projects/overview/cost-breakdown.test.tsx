/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * Spent, to come, and the work nobody estimated.
 *
 * The figures are the server's; what this component owns is what it SAYS about
 * them, and three of those sentences change meaning with the project's policy:
 * whether unconfirmed work has its own line, whether un-estimated items are in
 * the total or out of it, and who may flip the switches. Each is rendered both
 * ways here, because a caption that reads the same under both settings is a
 * caption that is lying under one of them.
 */
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { CostBreakdown } from "./cost-breakdown";
import type { TCostBreakdown, TProjectBudget } from "@/plane-web/types/arribada";

const gbp = (amount: number) => `£${amount.toLocaleString("en-GB")}`;
const money = (amount: number, currency: string) => (currency === "GBP" ? gbp(amount) : `${amount} ${currency}`);

const CUT: TCostBreakdown = {
  currency: "GBP",
  spent_basis: "finished",
  labour_recorded: 700,
  labour_finished: 2100,
  labour_open: 2800,
  expenses_actual: 500,
  expenses_planned: 300,
  labour_spent: 2800,
  spent: 3300,
  unconfirmed: 0,
  to_come: 3100,
  total: 6400,
};

const LABOUR = {
  by_role: [],
  totals: [{ currency: "GBP", amount: 5600 }],
  unrated_roles: [],
  buckets: {
    recorded: { items: 1, days: 1, totals: [{ currency: "GBP", amount: 700 }] },
    finished: { items: 1, days: 3, totals: [{ currency: "GBP", amount: 2100 }] },
    open: { items: 1, days: 4, totals: [{ currency: "GBP", amount: 2800 }] },
  },
  unestimated: { items: 0, finished: 0, open: 0, days: 0, totals: [], counted: false },
} satisfies TProjectBudget["labour"];

const draw = (over: Partial<Parameters<typeof CostBreakdown>[0]> = {}) => {
  const onPolicyChange = vi.fn();
  const onRecordEffort = vi.fn();
  render(
    <CostBreakdown
      breakdown={CUT}
      allocation={10000}
      fig={gbp}
      money={money}
      policy={{ count_unestimated: false, spent_basis: "finished" }}
      labour={LABOUR}
      canEdit
      saving={false}
      onPolicyChange={onPolicyChange}
      onRecordEffort={onRecordEffort}
      {...over}
    />
  );
  return { onPolicyChange, onRecordEffort };
};

describe("the three figures", () => {
  it("states spent, to come and the total against the budget", () => {
    draw();

    expect(screen.getByText("Spent so far").nextElementSibling?.textContent).toBe("£3,300");
    expect(screen.getByText("Still to come").nextElementSibling?.textContent).toBe("£3,100");
    expect(screen.getByText("Estimated total").nextElementSibling?.textContent).toBe("£6,400");
    expect(screen.getByText("£3,600 of the budget left")).toBeTruthy();
    // No unconfirmed line under the "finished" basis: that work is in "spent",
    // and the sentence under the figures says how much of it is an estimate.
    expect(screen.queryByText("Finished, not confirmed")).toBeNull();
    expect(screen.getByText(/£2,100 of the spent figure/)).toBeTruthy();
  });

  it("gives unconfirmed work its own line under the recorded basis", () => {
    draw({
      breakdown: { ...CUT, spent_basis: "recorded", labour_spent: 700, spent: 1200, unconfirmed: 2100 },
      policy: { count_unestimated: false, spent_basis: "recorded" },
    });

    expect(screen.getByText("Spent so far").nextElementSibling?.textContent).toBe("£1,200");
    expect(screen.getByText("Finished, not confirmed").nextElementSibling?.textContent).toBe("£2,100");
    // The total did not move.
    expect(screen.getByText("Estimated total").nextElementSibling?.textContent).toBe("£6,400");
    expect(screen.queryByText(/of the spent figure/)).toBeNull();
  });

  it("says by how much the plan is over the budget", () => {
    draw({ allocation: 5000 });

    expect(screen.getByText("£1,400 over the budget")).toBeTruthy();
    expect(screen.queryByText(/of the budget left/)).toBeNull();
  });

  it("says there is no budget rather than inventing a remainder", () => {
    draw({ allocation: null });

    expect(screen.getByText("no budget to read it against")).toBeTruthy();
    expect(screen.queryByText(/over the budget|of the budget left/)).toBeNull();
  });
});

describe("the work nobody estimated", () => {
  const gap = { items: 14, finished: 12, open: 2, days: 1094, totals: [{ currency: "GBP", amount: 765800 }] };

  it("says they are OUT of the figures when the project leaves them out", async () => {
    const { onRecordEffort } = draw({ labour: { ...LABOUR, unestimated: { ...gap, counted: false } } });

    expect(screen.getByText(/14 dated work items have no effort recorded \(12 finished, 2 open\)/)).toBeTruthy();
    expect(screen.getByText(/They are not in the figures above/)).toBeTruthy();
    expect(screen.getByText(/1094 d, £765,800/)).toBeTruthy();
    expect(screen.queryByText(/is a guess from the calendar/)).toBeNull();

    await userEvent.setup().click(screen.getByRole("button", { name: "Record effort" }));
    expect(onRecordEffort).toHaveBeenCalledTimes(1);
  });

  it("says they are IN the figures, as a guess, when the project counts them", () => {
    draw({
      labour: { ...LABOUR, unestimated: { ...gap, counted: true } },
      policy: { count_unestimated: true, spent_basis: "finished" },
    });

    expect(screen.getByText(/They are costed from their date windows/)).toBeTruthy();
    expect(screen.getByText(/is a guess from the calendar/)).toBeTruthy();
    expect(screen.queryByText(/They are not in the figures above/)).toBeNull();
  });

  it("says nothing when every dated item has an effort", () => {
    draw();

    expect(screen.queryByText(/no effort recorded/)).toBeNull();
    expect(screen.queryByRole("button", { name: "Record effort" })).toBeNull();
  });
});

describe("the two switches", () => {
  it("send the lead's choice, one field at a time", async () => {
    const { onPolicyChange } = draw();
    const user = userEvent.setup();

    await user.click(screen.getByRole("button", { name: "Recorded actuals only" }));
    expect(onPolicyChange).toHaveBeenLastCalledWith({ cost_spent_basis: "recorded" });

    await user.click(screen.getByRole("button", { name: "Costed from their dates" }));
    expect(onPolicyChange).toHaveBeenLastCalledWith({ cost_count_unestimated: true });
    expect(onPolicyChange).toHaveBeenCalledTimes(2);
  });

  it("show the state the figures were computed under", () => {
    draw({ policy: { count_unestimated: true, spent_basis: "recorded" } });

    const pressed = (name: string) => screen.getByRole("button", { name }).getAttribute("aria-pressed");
    expect(pressed("Recorded actuals only")).toBe("true");
    expect(pressed("Finished work")).toBe("false");
    expect(pressed("Costed from their dates")).toBe("true");
    expect(pressed("Left out")).toBe("false");
  });

  it("cannot be pressed by anyone the server would refuse, and say whose they are", async () => {
    const { onPolicyChange } = draw({ canEdit: false });

    const other = screen.getByRole("button", { name: "Recorded actuals only" }) as HTMLButtonElement;
    expect(other.disabled).toBe(true);
    await userEvent.setup().click(other);
    expect(onPolicyChange).not.toHaveBeenCalled();
    expect(screen.getByText("The project lead chooses these.")).toBeTruthy();
  });

  it("are not drawn for a server that sent no policy", () => {
    draw({ policy: undefined });

    expect(screen.queryByRole("button", { name: "Finished work" })).toBeNull();
    // The figures still are.
    expect(screen.getByText("Spent so far")).toBeTruthy();
  });
});
