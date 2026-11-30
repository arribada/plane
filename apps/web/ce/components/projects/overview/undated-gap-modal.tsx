/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * Give work items dates without leaving the page. Two readings of one modal:
 *
 * - UNDATED: every open item missing a start or an end. "Open timeline" was the
 *   only offer, and it is a place to go rather than a fix: the items are undated
 *   precisely because they are not on the timeline, so it opens on a chart that
 *   does not show them. Spans arrive suggested from the recorded effort where
 *   there is one, so most rows are a confirmation.
 * - OVERDUE: every open item past its due date. The warning used to send people
 *   to the whole work-item list to go and find them. Here the rows arrive with
 *   the dates they have, and only the ones somebody changes are saved.
 *
 * One component, because they are the same rows, the same two boxes and the
 * same save call, and two copies would drift in the first week.
 *
 * A row's title opens the work item's side panel (see gap-peek.tsx): the full
 * description, every other field, and delete. The modal steps aside while it is
 * open and comes back with whatever was typed.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { observer } from "mobx-react";
import { useParams } from "next/navigation";
import { TOAST_TYPE, setToast } from "@plane/propel/toast";
import { ArribadaService } from "@/plane-web/services/arribada.service";
import { GapModalShell } from "./gap-modal-shell";
import { GapRowTitle, useGapPeek } from "./gap-peek";

const service = new ArribadaService();

type TItem = {
  id: string;
  name: string;
  sequence_id: number;
  start_date: string | null;
  target_date: string | null;
  suggested_start: string;
  suggested_target: string;
  effort_days: number | null;
  days_late?: number | null;
};

type TSpan = { start_date: string; target_date: string };

type TKind = "undated" | "overdue";

type Props = { isOpen: boolean; onClose: () => void; onDone: () => void; onOpenTimeline: () => void };

const COPY: Record<
  TKind,
  { title: string; blurb: string; empty: string; noun: string; saved: (n: number) => string; savedDetail: string }
> = {
  undated: {
    title: "Give these work items dates",
    blurb:
      "Spans are suggested from the recorded effort where there is one, counting working days. Click a title to open the work item. Nothing is saved until you press the button.",
    empty: "Every open work item already has a start and an end.",
    noun: "ready to save",
    saved: (n) => `${n} dated`,
    savedDetail: "They appear on the timeline and count towards the plan.",
  },
  overdue: {
    title: "Work items past their due date",
    blurb:
      "These are still open after the day they were due. Move the dates of the ones that slipped, or click a title to open the work item and close, reassign or delete it. Only the rows you change are saved.",
    empty: "No open work item is past its due date.",
    noun: "changed",
    saved: (n) => `${n} rescheduled`,
    savedDetail: "The timeline and the warnings now read the new dates.",
  },
};

const DATE_OK =
  "w-36 flex-shrink-0 rounded border border-subtle bg-layer-2 px-2 py-1 text-12 text-primary outline-none focus:border-accent-strong";
// A ring rather than the border colour the good variant uses: this border is
// already danger-coloured, so a focus style that only recolours it says nothing.
// Dropping the outline without putting anything back left the one field you are
// most likely to be fixing with no focus at all.
const DATE_BAD =
  "w-36 flex-shrink-0 rounded border border-danger-strong bg-layer-2 px-2 py-1 text-12 text-danger-primary outline-none focus:ring-1 focus:ring-danger-strong";

const DatesGapModal = observer(function DatesGapModal(props: Props & { kind: TKind }) {
  const { isOpen, onClose, onDone, onOpenTimeline, kind } = props;
  const { workspaceSlug, projectId } = useParams();
  const [items, setItems] = useState<TItem[] | null>(null);
  const [spans, setSpans] = useState<Record<string, TSpan>>({});
  const [saving, setSaving] = useState(false);
  // What each row said when it was loaded, so "changed" is a comparison and not
  // a guess. Only the overdue reading uses it: there a row that still shows its
  // own dates is not an answer.
  const loadedSpans = useRef<Record<string, TSpan>>({});
  // Set when the side panel was opened from here. The panel can re-date or
  // delete an item, so the page behind is refetched when this modal closes even
  // if nothing was saved from it.
  const touched = useRef(false);
  const copy = COPY[kind];

  // `keep`: the reload after the side panel closes. Rows the reader already
  // edited keep their edit; rows that left the list (dated or deleted in the
  // panel) are dropped; the rest take the fresh suggestion.
  const load = useCallback(
    async (keep: boolean) => {
      if (!workspaceSlug || !projectId) return;
      const data =
        kind === "overdue"
          ? await service.getOverdueGap(workspaceSlug.toString(), projectId.toString())
          : await service.getUndatedGap(workspaceSlug.toString(), projectId.toString());
      const fresh: Record<string, TSpan> = Object.fromEntries(
        data.items.map((i) => [i.id, { start_date: i.suggested_start, target_date: i.suggested_target }])
      );
      const before = loadedSpans.current;
      loadedSpans.current = fresh;
      setItems(data.items);
      setSpans((current) => {
        if (!keep) return fresh;
        const next: Record<string, TSpan> = {};
        for (const [id, suggestion] of Object.entries(fresh)) {
          const mine = current[id];
          const was = before[id];
          const edited =
            !!mine && !!was && (mine.start_date !== was.start_date || mine.target_date !== was.target_date);
          next[id] = edited ? mine : suggestion;
        }
        return next;
      });
    },
    [workspaceSlug, projectId, kind]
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
    // A failed refresh leaves the list as it was, which is still the truth of a
    // moment ago; blanking it would throw away what was typed.
    load(true).catch(() => undefined);
  });

  const close = () => {
    if (touched.current) onDone();
    onClose();
  };

  const isChanged = (id: string, s: TSpan) => {
    const was = loadedSpans.current[id];
    return !was || was.start_date !== s.start_date || was.target_date !== s.target_date;
  };
  const complete = Object.entries(spans).filter(([, s]) => s.start_date && s.target_date);
  // A span that ends before it starts is refused by the server, so it must not
  // be counted here either, otherwise the button promises more than it does.
  const sendable = complete.filter(
    ([id, s]) => s.target_date >= s.start_date && (kind !== "overdue" || isChanged(id, s))
  );
  const backwards = complete.filter(([, s]) => s.target_date < s.start_date).length;

  const save = async () => {
    if (!workspaceSlug || !projectId || sendable.length === 0) return;
    setSaving(true);
    try {
      const result = await service.setUndatedGap(
        workspaceSlug.toString(),
        projectId.toString(),
        Object.fromEntries(sendable)
      );
      setToast({ type: TOAST_TYPE.SUCCESS, title: copy.saved(result.written), message: copy.savedDetail });
      onDone();
      onClose();
    } catch (error) {
      setToast({
        type: TOAST_TYPE.ERROR,
        title: "Couldn't save",
        message: (error as { error?: string })?.error ?? "Nothing was changed.",
      });
    } finally {
      setSaving(false);
    }
  };

  const setDate = (id: string, key: keyof TSpan, value: string) =>
    setSpans((current) => ({
      ...current,
      [id]: { ...(current[id] ?? { start_date: "", target_date: "" }), [key]: value },
    }));

  return (
    <>
      {peek}
      <GapModalShell
        isOpen={isOpen && !peeking}
        onClose={close}
        title={copy.title}
        blurb={copy.blurb}
        count={items?.length ?? null}
        emptyMessage={copy.empty}
        filled={sendable.length}
        saving={saving}
        onSave={() => void save()}
        saveLabel={kind === "overdue" ? "Save" : "Date"}
        filledNoun={copy.noun}
        footerExtra={
          <>
            <button
              type="button"
              onClick={() => {
                close();
                onOpenTimeline();
              }}
              className="rounded border border-subtle px-3 py-1.5 text-12 text-secondary hover:text-primary"
            >
              {kind === "overdue" ? "See them on the timeline" : "Open timeline instead"}
            </button>
            {backwards > 0 && (
              <span className="text-11 text-warning-primary">
                {backwards} end before they start and will be skipped
              </span>
            )}
          </>
        }
      >
        <ul className="space-y-1.5">
          {(items ?? []).map((item) => {
            const span = spans[item.id];
            const bad = !!span?.start_date && !!span?.target_date && span.target_date < span.start_date;
            return (
              <li key={item.id} className="flex items-center gap-2">
                <GapRowTitle name={item.name} sequenceId={item.sequence_id} onOpen={() => openPeek(item.id)} />
                {kind === "overdue" ? (
                  <span className="w-20 flex-shrink-0 text-right text-11 text-danger-primary">
                    {item.days_late ? `${item.days_late} d late` : "late"}
                  </span>
                ) : (
                  <span className="w-20 flex-shrink-0 text-right text-11 text-tertiary">
                    {item.effort_days ? `${item.effort_days} d effort` : "no effort"}
                  </span>
                )}
                <input
                  type="date"
                  value={span?.start_date ?? ""}
                  onChange={(e) => setDate(item.id, "start_date", e.target.value)}
                  aria-label={`Start date for ${item.name}`}
                  className={DATE_OK}
                />
                <input
                  type="date"
                  value={span?.target_date ?? ""}
                  onChange={(e) => setDate(item.id, "target_date", e.target.value)}
                  aria-label={`Due date for ${item.name}`}
                  className={bad ? DATE_BAD : DATE_OK}
                />
              </li>
            );
          })}
        </ul>
      </GapModalShell>
    </>
  );
});

export const UndatedGapModal = (props: Props) => <DatesGapModal {...props} kind="undated" />;

/** The open work items past their due date, with their dates in reach. */
export const OverdueGapModal = (props: Props) => <DatesGapModal {...props} kind="overdue" />;
