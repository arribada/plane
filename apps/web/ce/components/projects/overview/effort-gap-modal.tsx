/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * Record the effort on every dated work item that has none, in one pass.
 *
 * These are the rows the budget cannot cost: it knows when they may happen and
 * not how much work they are. It names them and, unless the project asked
 * otherwise, leaves them out. A gap the page states and nobody can close is
 * still a gap, and closing it one side panel at a time is forty panels.
 *
 * One number per row, and the row says what it means. A finished item is asked
 * what it took (written as its actual); an open one how big it is (written as
 * its estimate). The window in days sits beside the box, because that is the
 * figure the answer replaces and seeing "125 d window" next to "took 3" is the
 * whole argument for this modal.
 *
 * A row's title opens the work item's side panel (see gap-peek.tsx).
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { observer } from "mobx-react";
import { useParams } from "next/navigation";
import { TOAST_TYPE, setToast } from "@plane/propel/toast";
import { renderFormattedDate } from "@plane/utils";
import { apiErrorMessage } from "@/plane-web/services/api-error";
import { ArribadaService } from "@/plane-web/services/arribada.service";
import { GapModalShell } from "./gap-modal-shell";
import { GapRowTitle, useGapPeek } from "./gap-peek";

const service = new ArribadaService();

type TItem = {
  id: string;
  name: string;
  sequence_id: number;
  start_date: string;
  target_date: string;
  state: string | null;
  finished: boolean;
  role: string | null;
  window_days: number;
};

type Props = { isOpen: boolean; onClose: () => void; onDone: () => void };

/** A typed box as person-days, or null when it is not an answer the server takes. */
export const parseDays = (raw: string): number | null => {
  const text = raw.trim().replace(",", ".");
  if (text === "") return null;
  const value = Number(text);
  if (!Number.isFinite(value) || value <= 0 || value > 999) return null;
  return Math.round(value * 10) / 10;
};

export const EffortGapModal = observer(function EffortGapModal(props: Props) {
  const { isOpen, onClose, onDone } = props;
  const { workspaceSlug, projectId } = useParams();
  const [items, setItems] = useState<TItem[] | null>(null);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [saving, setSaving] = useState(false);
  // The side panel can delete an item or record its effort, so the page behind
  // is refetched on close even when nothing was saved from here.
  const touched = useRef(false);

  const load = useCallback(
    async (keep: boolean) => {
      if (!workspaceSlug || !projectId) return;
      const data = await service.getEffortGap(workspaceSlug.toString(), projectId.toString());
      setItems(data.items);
      // After the side panel: keep what was typed for rows still in the gap, and
      // drop the rest (estimated or deleted in the panel).
      setDrafts((current) =>
        keep ? Object.fromEntries(data.items.filter((i) => current[i.id]).map((i) => [i.id, current[i.id]])) : {}
      );
    },
    [workspaceSlug, projectId]
  );

  useEffect(() => {
    if (!isOpen) return;
    let live = true;
    setItems(null);
    touched.current = false;
    load(false).catch(() => {
      if (live) setItems([]);
    });
    return () => {
      live = false;
    };
  }, [isOpen, load]);

  const {
    peeking,
    open: openPeek,
    peek,
  } = useGapPeek(() => {
    touched.current = true;
    load(true).catch(() => undefined);
  });

  const close = () => {
    if (touched.current) onDone();
    onClose();
  };

  const answers = Object.entries(drafts)
    .map(([id, raw]) => [id, parseDays(raw)] as const)
    .filter((entry): entry is readonly [string, number] => entry[1] !== null);
  const unreadable = Object.values(drafts).filter((raw) => raw.trim() !== "" && parseDays(raw) === null).length;

  const save = async () => {
    if (!workspaceSlug || !projectId || answers.length === 0) return;
    setSaving(true);
    try {
      const result = await service.setEffortGap(
        workspaceSlug.toString(),
        projectId.toString(),
        Object.fromEntries(answers)
      );
      // Said in full when the server kept some back. "3 recorded" on a request
      // for five is a success message that hides two refusals.
      const kept = [
        result.refused > 0
          ? `${result.refused} estimate${result.refused === 1 ? "" : "s"} refused: only the lead plans this project`
          : "",
        result.rejected > 0 ? `${result.rejected} not a usable number` : "",
      ].filter(Boolean);
      setToast({
        type: kept.length > 0 ? TOAST_TYPE.WARNING : TOAST_TYPE.SUCCESS,
        title: `${result.written} recorded`,
        message: kept.length > 0 ? `${kept.join(", ")}.` : "The cost figures now read these instead of the dates.",
      });
      onDone();
      onClose();
    } catch (error) {
      setToast({
        type: TOAST_TYPE.ERROR,
        title: "Couldn't save",
        message: apiErrorMessage(error, "Nothing was changed."),
      });
    } finally {
      setSaving(false);
    }
  };

  return (
    <>
      {peek}
      <GapModalShell
        isOpen={isOpen && !peeking}
        onClose={close}
        title="Record the effort on these work items"
        blurb="Person-days, not calendar days. For a finished item, what it actually took; for an open one, how big it is. Click a title to open the work item. Rows left empty are not saved."
        count={items?.length ?? null}
        emptyMessage="Every dated work item has an effort recorded."
        filled={answers.length}
        saving={saving}
        onSave={() => void save()}
        saveLabel="Record"
        filledNoun="ready to save"
        footerExtra={
          unreadable > 0 ? (
            <span className="text-11 text-warning-primary">
              {unreadable} {unreadable === 1 ? "is" : "are"} not a number of days between 0.1 and 999
            </span>
          ) : undefined
        }
      >
        <ul className="space-y-1.5">
          {(items ?? []).map((item) => {
            const raw = drafts[item.id] ?? "";
            const bad = raw.trim() !== "" && parseDays(raw) === null;
            return (
              <li key={item.id} className="flex items-center gap-2">
                <GapRowTitle name={item.name} sequenceId={item.sequence_id} onOpen={() => openPeek(item.id)} />
                <span className="hidden w-44 flex-shrink-0 text-right text-11 text-tertiary sm:block">
                  {renderFormattedDate(item.start_date)} → {renderFormattedDate(item.target_date)} · {item.window_days}{" "}
                  d window
                </span>
                <span
                  className={
                    item.finished
                      ? "w-16 flex-shrink-0 text-right text-11 text-success-primary"
                      : "w-16 flex-shrink-0 text-right text-11 text-tertiary"
                  }
                >
                  {item.finished ? "took" : "estimate"}
                </span>
                <input
                  type="text"
                  inputMode="decimal"
                  value={raw}
                  onChange={(e) => setDrafts((current) => ({ ...current, [item.id]: e.target.value }))}
                  placeholder="days"
                  aria-label={item.finished ? `Days ${item.name} actually took` : `Estimated days for ${item.name}`}
                  className={
                    bad
                      ? "w-20 flex-shrink-0 rounded border border-danger-strong bg-layer-2 px-2 py-1 text-right text-12 text-danger-primary outline-none focus:ring-1 focus:ring-danger-strong"
                      : "w-20 flex-shrink-0 rounded border border-subtle bg-layer-2 px-2 py-1 text-right text-12 text-primary outline-none focus:border-accent-strong"
                  }
                />
              </li>
            );
          })}
        </ul>
      </GapModalShell>
    </>
  );
});
