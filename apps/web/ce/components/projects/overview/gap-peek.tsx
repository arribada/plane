/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * Open a work item's side panel from inside a quick-fix modal, and come back.
 *
 * A quick-fix row is a title and the one field being fixed. That is enough to
 * confirm an answer and not enough to give one: "Year 2" with two date boxes
 * does not say whether it is a task, a phase or a mistake. The side panel is
 * where the description, the sub-items and the delete button already are, so a
 * row hands off to it instead of growing a second copy of them.
 *
 * THE MODAL STEPS ASIDE WHILE THE PANEL IS OPEN, AND IS NOT CLOSED. The panel
 * lives in the page's own portal, under the modal's backdrop, and closes itself
 * on any click outside it. Two overlays each trapping focus is a keyboard dead
 * end, so the modal renders nothing while the panel is up, keeps every answer
 * typed so far (it stays mounted), and returns when the panel closes. The caller
 * is told then, because the panel can change or delete the very row it was
 * opened from.
 */
import { Suspense, lazy, useCallback, useEffect, useRef, useState } from "react";
import { useParams } from "next/navigation";
import { useIssueDetail } from "@/hooks/store/use-issue-detail";

// Loaded on the first click, not with the page. The panel is the whole work-item
// editor, and the Overview and Finance pages would otherwise carry it for the
// sake of a button most visits never press.
const IssuePeekOverview = lazy(() =>
  import("@/components/issues/peek-overview").then((module) => ({ default: module.IssuePeekOverview }))
);

/**
 * `onReturn` runs once each time the panel this hook opened is closed.
 *
 * Render `peek` somewhere in the caller: the page these modals live on does not
 * mount the panel itself, and mounting it only while THIS hook has it open means
 * two quick-fix hosts on one page can never draw two panels for one item.
 */
export function useGapPeek(onReturn: () => void) {
  const { workspaceSlug, projectId } = useParams();
  const { peekIssue, setPeekIssue } = useIssueDetail();
  const [peeking, setPeeking] = useState<string | null>(null);
  // Read through a ref so a caller passing a fresh closure every render does not
  // re-arm the effect below and fire it twice for one close.
  const onReturnRef = useRef(onReturn);
  onReturnRef.current = onReturn;

  const open = useCallback(
    (issueId: string) => {
      if (!workspaceSlug || !projectId) return;
      // The store first, the flag second: by the render the flag causes, the
      // store already holds the item, so the effect below cannot read "we are
      // peeking and nothing is open" and bounce straight back.
      setPeekIssue({ workspaceSlug: workspaceSlug.toString(), projectId: projectId.toString(), issueId });
      setPeeking(issueId);
    },
    [workspaceSlug, projectId, setPeekIssue]
  );

  const stillOpen = !!peekIssue?.issueId;
  useEffect(() => {
    if (peeking && !stillOpen) {
      setPeeking(null);
      onReturnRef.current();
    }
  }, [peeking, stillOpen]);

  return {
    /** True while the panel this hook opened is up: the modal renders nothing. */
    peeking: peeking !== null,
    open,
    peek:
      peeking !== null ? (
        <Suspense fallback={null}>
          <IssuePeekOverview />
        </Suspense>
      ) : null,
  };
}

/** The clickable title every quick-fix row shares. */
export function GapRowTitle(props: { name: string; sequenceId?: number; onOpen: () => void; hint?: string }) {
  const { name, sequenceId, onOpen, hint } = props;
  return (
    <button
      type="button"
      onClick={onOpen}
      title={hint ?? `${name} (open the work item)`}
      className="min-w-0 flex-1 truncate rounded text-left text-13 text-primary outline-none hover:text-accent-primary hover:underline focus-visible:ring-1 focus-visible:ring-accent-strong"
    >
      {sequenceId != null && <span className="mr-1.5 text-11 text-tertiary tabular-nums">#{sequenceId}</span>}
      {name}
    </button>
  );
}
