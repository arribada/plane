/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * Set the project's own planned window from the warning that says it has none.
 *
 * "This project has no planned start or end date" was a warning with no button:
 * the two boxes that fix it are at the top of the Overview, which is not where
 * the reader is looking when they read the warning, and not on the Finance page
 * at all. A warning the reader cannot act on is noise, so this is the action.
 *
 * It opens pre-filled with the span the work items already cover, when there is
 * one. That is a suggestion sitting in the boxes, not a write: the planned
 * window is a human's statement, and the gap between it and what the items
 * actually span is exactly what the portfolio exists to show.
 */
import { useEffect, useState } from "react";
import { useParams } from "next/navigation";
import { Loader2, X } from "lucide-react";
import { TOAST_TYPE, setToast } from "@plane/propel/toast";
import { cn } from "@plane/utils";
import { useModalShell } from "@/plane-web/components/common/use-modal-shell";
import { apiErrorMessage } from "@/plane-web/services/api-error";
import { ArribadaService } from "@/plane-web/services/arribada.service";

const service = new ArribadaService();

export type TProjectWindow = { start_date: string | null; target_date: string | null };

type Props = {
  isOpen: boolean;
  onClose: () => void;
  onDone: () => void;
  /** What is recorded today. Either half may be missing. */
  current?: TProjectWindow | null;
  /** The span the dated work items cover, offered for whichever half is empty. */
  suggested?: TProjectWindow | null;
};

const INPUT =
  "w-full rounded border border-subtle bg-layer-2 px-2 py-1.5 text-13 text-primary outline-none focus:border-accent-strong";

export function ProjectDatesModal(props: Props) {
  const { isOpen, onClose, onDone, current, suggested } = props;
  const { workspaceSlug, projectId } = useParams();
  const [start, setStart] = useState("");
  const [target, setTarget] = useState("");
  const [saving, setSaving] = useState(false);

  // Seeded on OPEN only. Seeding on every prop change would overwrite what the
  // reader is typing the moment the page behind refetches.
  useEffect(() => {
    if (!isOpen) return;
    setStart(current?.start_date ?? suggested?.start_date ?? "");
    setTarget(current?.target_date ?? suggested?.target_date ?? "");
    // oxlint-disable-next-line react-hooks/exhaustive-deps -- seeded on open only, see above
  }, [isOpen]);

  const title = "Set the project's planned dates";
  const { panelProps, backdropProps } = useModalShell({ open: isOpen, onClose, busy: saving, label: title });
  if (!isOpen) return null;

  const backwards = !!start && !!target && target < start;
  const empty = !start && !target;
  const offered =
    (!current?.start_date && !!suggested?.start_date && start === suggested.start_date) ||
    (!current?.target_date && !!suggested?.target_date && target === suggested.target_date);

  const save = async () => {
    if (!workspaceSlug || !projectId || backwards || empty) return;
    setSaving(true);
    try {
      await service.updateSchedule(workspaceSlug.toString(), projectId.toString(), {
        start_date: start || null,
        target_date: target || null,
      });
      setToast({
        type: TOAST_TYPE.SUCCESS,
        title: "Project dates saved",
        message: "The portfolio and the spend curve now read this window.",
      });
      onDone();
      onClose();
    } catch (error) {
      setToast({
        type: TOAST_TYPE.ERROR,
        title: "Couldn't save the project dates",
        message: apiErrorMessage(error, "Nothing was changed."),
      });
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4">
      <div {...backdropProps} className="absolute inset-0 bg-black/40" />
      <div
        {...panelProps}
        className="shadow-lg relative z-10 flex w-full max-w-md flex-col rounded-lg border border-subtle bg-layer-1"
      >
        <header className="flex items-center gap-2 border-b border-subtle px-4 py-3">
          <h2 className="flex-1 text-14 font-medium text-primary">{title}</h2>
          <button type="button" onClick={onClose} aria-label="Close" className="text-tertiary hover:text-primary">
            <X className="size-4" />
          </button>
        </header>

        <div className="flex flex-col gap-3 px-4 py-3">
          <p className="text-12 text-tertiary">
            The window the project is planned inside. The portfolio draws it, and the budget reads the end date to say
            whether the money lasts.
          </p>
          <div className="grid grid-cols-2 gap-3">
            <label className="flex flex-col gap-1 text-11 text-tertiary">
              Planned start
              <input
                type="date"
                value={start}
                onChange={(e) => setStart(e.target.value)}
                data-modal-initial-focus
                className={INPUT}
              />
            </label>
            <label className="flex flex-col gap-1 text-11 text-tertiary">
              Planned end
              <input
                type="date"
                value={target}
                onChange={(e) => setTarget(e.target.value)}
                className={cn(INPUT, backwards && "border-danger-strong text-danger-primary")}
              />
            </label>
          </div>
          {backwards && <p className="text-11 text-danger-primary">The end is before the start.</p>}
          {offered && !backwards && (
            <p className="text-11 text-tertiary">
              Pre-filled from the dates the work items already cover. Change them to what was actually agreed.
            </p>
          )}
        </div>

        <footer className="flex items-center justify-end gap-2 border-t border-subtle px-4 py-3">
          <button type="button" onClick={onClose} className="rounded border border-subtle px-3 py-1.5 text-12">
            Cancel
          </button>
          <button
            type="button"
            onClick={() => void save()}
            disabled={saving || backwards || empty}
            className={cn(
              "flex items-center gap-1.5 rounded bg-accent-primary px-3 py-1.5 text-12 text-on-color",
              saving || backwards || empty ? "opacity-50" : "hover:opacity-90"
            )}
          >
            {saving && <Loader2 className="size-3.5 animate-spin" />}
            Save dates
          </button>
        </footer>
      </div>
    </div>
  );
}
