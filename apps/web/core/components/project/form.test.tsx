/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * Renaming a project from its settings: a refusal is said in words.
 *
 * ARRIBADA FIX test for an upstream file. On 2026-12-08 renaming STUG answered "Something went
 * wrong" four times: the server refuses some characters in a name, and this form knew only the
 * two "already taken" codes. Now the field refuses those characters itself, naming them, and
 * any other refusal the server explains in words reaches the toast as it was written.
 *
 * Everything around the fields (cover image, emoji, timezone and network pickers) is stubbed;
 * under test is what is sent and what is said back.
 */
import { forwardRef } from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { IProject } from "@plane/types";
import { ProjectDetailsForm } from "./form";

const { updateProject, setToast } = vi.hoisted(() => ({ updateProject: vi.fn(), setToast: vi.fn() }));

vi.mock("@plane/i18n", () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock("@plane/propel/toast", () => ({ TOAST_TYPE: { ERROR: "error", SUCCESS: "success" }, setToast }));
vi.mock("@plane/propel/button", () => ({
  Button: ({ children, type, disabled }: { children: React.ReactNode; type?: "submit"; disabled?: boolean }) => (
    <button type={type} disabled={disabled}>
      {children}
    </button>
  ),
}));
vi.mock("@plane/propel/emoji-icon-picker", () => ({
  EmojiPicker: () => null,
  Logo: () => null,
  EmojiIconPickerTypes: { EMOJI: "emoji", ICON: "icon" },
}));
vi.mock("@plane/propel/icons", () => ({ LockIcon: () => null }));
vi.mock("@plane/propel/tooltip", () => ({ Tooltip: ({ children }: { children: React.ReactNode }) => children }));
vi.mock("@plane/ui", () => ({
  Input: forwardRef<HTMLInputElement, React.InputHTMLAttributes<HTMLInputElement> & { hasError?: boolean }>(
    function Input({ hasError: _hasError, ...rest }, ref) {
      return <input ref={ref} {...rest} />;
    }
  ),
  TextArea: forwardRef<HTMLTextAreaElement, React.TextareaHTMLAttributes<HTMLTextAreaElement> & { hasError?: boolean }>(
    function TextArea({ hasError: _hasError, ...rest }, ref) {
      return <textarea ref={ref} {...rest} />;
    }
  ),
  CustomSelect: Object.assign(() => null, { Option: () => null }),
}));
vi.mock("@/components/common/cover-image", () => ({ CoverImage: () => null }));
vi.mock("@/components/core/image-picker-popover", () => ({ ImagePickerPopover: () => null }));
vi.mock("@/components/global", () => ({ TimezoneSelect: () => null }));
vi.mock("@/helpers/cover-image.helper", () => ({ handleCoverImageChange: async () => null }));
vi.mock("@/hooks/store/use-project", () => ({ useProject: () => ({ updateProject }) }));
vi.mock("@/hooks/use-platform-os", () => ({ usePlatformOS: () => ({ isMobile: false }) }));
vi.mock("@/services/project", () => ({
  ProjectService: class {
    checkProjectIdentifierAvailability = vi.fn(async () => ({ exists: false }));
  },
}));
vi.mock("./project-network-icon", () => ({ ProjectNetworkIcon: () => null }));

const STUG = {
  id: "6855d1ca",
  name: "Sea Turtle Tag GPS",
  identifier: "STUG",
  description: "Sea turtle satellite tag with on-board GPS.",
  network: 2,
  logo_props: { in_use: "emoji", emoji: { value: "1f422" } },
  cover_image_url: null,
  timezone: "UTC",
  workspace: { id: "w-1" },
  created_at: "2026-07-15T21:29:04Z",
} as unknown as IProject;

const draw = () => render(<ProjectDetailsForm project={STUG} workspaceSlug="arribada" projectId={STUG.id} isAdmin />);

const rename = (name: string) => {
  fireEvent.change(screen.getByPlaceholderText("common.project_name"), { target: { value: name } });
  fireEvent.click(screen.getByRole("button", { name: "common.update_project" }));
};

const errorToasts = () =>
  setToast.mock.calls
    .map((call) => call[0])
    .filter((toast) => toast.type === "error")
    .map((toast) => toast.message);

beforeEach(() => {
  updateProject.mockReset();
  setToast.mockReset();
  updateProject.mockResolvedValue({});
});

describe("renaming a project from its settings", () => {
  it("refuses a name the server would refuse, under the field, before sending it", async () => {
    draw();
    rename("Sea Turtle Tag - GPS");

    expect(await screen.findByText("project_name_forbidden_characters")).toBeTruthy();
    expect(updateProject).not.toHaveBeenCalled();
    expect(errorToasts()).not.toContain("something_went_wrong");
  });

  it("sends a name the server accepts", async () => {
    draw();
    rename("Sea Turtle Tag GPS / Argos");

    await waitFor(() => expect(updateProject).toHaveBeenCalled());
    expect(updateProject.mock.calls[0][2]).toMatchObject({ name: "Sea Turtle Tag GPS / Argos", identifier: "STUG" });
  });

  it("says why the server refused, under the field, instead of 'Something went wrong'", async () => {
    // What the project service throws for a 400: the response body itself.
    updateProject.mockRejectedValueOnce({ name: ["PROJECT_NAME_CANNOT_CONTAIN_SPECIAL_CHARACTERS"] });
    draw();
    rename("Sea Turtle Tag GPS Argos");

    await waitFor(() => expect(errorToasts()).toEqual(["project_name_forbidden_characters"]));
    expect(screen.getByText("project_name_forbidden_characters")).toBeTruthy();
  });

  it("passes on a refusal the server wrote in words", async () => {
    updateProject.mockRejectedValueOnce({ error: "Archived projects cannot be updated" });
    draw();
    rename("Sea Turtle Tag GPS Argos");

    await waitFor(() => expect(errorToasts()).toEqual(["Archived projects cannot be updated"]));
  });

  it("keeps the name-taken message it already had", async () => {
    updateProject.mockRejectedValueOnce({ name: ["PROJECT_NAME_ALREADY_EXIST"] });
    draw();
    rename("Doppler");

    await waitFor(() => expect(errorToasts()).toEqual(["project_name_already_taken"]));
  });
});
