/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * The shortcut behind "This project has no planned start or end date".
 *
 * It opens on a suggestion (the span the work items already cover), and a
 * suggestion sitting in a box is one keypress from being saved as a decision. So
 * what is pinned is which value wins: a recorded date is never replaced by the
 * suggestion, and a backwards window is refused before it reaches the server.
 */
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ProjectDatesModal } from "./project-dates-modal";

const { updateSchedule, setToast } = vi.hoisted(() => ({ updateSchedule: vi.fn(), setToast: vi.fn() }));

vi.mock("@plane/propel/toast", () => ({ TOAST_TYPE: { ERROR: "error", SUCCESS: "success" }, setToast }));
vi.mock("next/navigation", () => ({ useParams: () => ({ workspaceSlug: "arribada", projectId: "stuc" }) }));
vi.mock("@/plane-web/services/arribada.service", () => ({
  ArribadaService: class {
    updateSchedule = updateSchedule;
  },
}));

const value = (label: string) => (screen.getByLabelText(label) as HTMLInputElement).value;

beforeEach(() => {
  updateSchedule.mockReset();
  setToast.mockReset();
  updateSchedule.mockResolvedValue({ start_date: "2026-09-01", target_date: "2026-12-17" });
});

describe("the project dates shortcut", () => {
  it("opens on the span the work items cover and saves what is in the boxes", async () => {
    const onDone = vi.fn();
    const onClose = vi.fn();
    const user = userEvent.setup();
    render(
      <ProjectDatesModal
        isOpen
        onClose={onClose}
        onDone={onDone}
        current={{ start_date: null, target_date: null }}
        suggested={{ start_date: "2026-09-03", target_date: "2026-12-17" }}
      />
    );

    expect(value("Planned start")).toBe("2026-09-03");
    expect(value("Planned end")).toBe("2026-12-17");
    // Said out loud: these are not what anybody agreed, only what the items span.
    expect(screen.getByText(/Pre-filled from the dates the work items already cover/)).toBeTruthy();

    fireEvent.change(screen.getByLabelText("Planned start"), { target: { value: "2026-09-01" } });
    await user.click(screen.getByRole("button", { name: "Save dates" }));

    await waitFor(() => expect(updateSchedule).toHaveBeenCalledTimes(1));
    expect(updateSchedule).toHaveBeenCalledWith("arribada", "stuc", {
      start_date: "2026-09-01",
      target_date: "2026-12-17",
    });
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("never replaces a recorded date with the suggestion", () => {
    render(
      <ProjectDatesModal
        isOpen
        onClose={() => {}}
        onDone={() => {}}
        current={{ start_date: "2026-08-03", target_date: null }}
        suggested={{ start_date: "2026-09-03", target_date: "2026-12-17" }}
      />
    );

    expect(value("Planned start")).toBe("2026-08-03");
    // Only the empty half takes the suggestion.
    expect(value("Planned end")).toBe("2026-12-17");
  });

  it("refuses an end before the start without calling the server", async () => {
    const user = userEvent.setup();
    render(
      <ProjectDatesModal
        isOpen
        onClose={() => {}}
        onDone={() => {}}
        current={{ start_date: "2026-12-01", target_date: "2026-11-01" }}
      />
    );

    expect(screen.getByText("The end is before the start.")).toBeTruthy();
    const save = screen.getByRole("button", { name: "Save dates" }) as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    await user.click(save);
    expect(updateSchedule).not.toHaveBeenCalled();
  });

  it("says why when the server refuses, and stays open", async () => {
    // The shape the service rejects with (see `rethrow` in api-error.ts).
    updateSchedule.mockRejectedValue({
      status: 403,
      offline: false,
      error: "Only the project lead can change the plan.",
    });
    const onClose = vi.fn();
    const onDone = vi.fn();
    const user = userEvent.setup();
    render(
      <ProjectDatesModal
        isOpen
        onClose={onClose}
        onDone={onDone}
        current={{ start_date: "2026-09-01", target_date: "2026-12-17" }}
      />
    );

    await user.click(screen.getByRole("button", { name: "Save dates" }));

    await waitFor(() => expect(setToast).toHaveBeenCalledTimes(1));
    expect(setToast.mock.calls[0][0]).toMatchObject({
      type: "error",
      message: "Only the project lead can change the plan.",
    });
    expect(onDone).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });
});
