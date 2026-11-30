/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * What this project is missing, with the fix one click away — a warning the
 * reader can't act on is just noise.
 */
import { observer } from "mobx-react";
import { useParams } from "next/navigation";
import { AlertCircle, AlertTriangle, Info } from "lucide-react";
import { cn } from "@plane/utils";
import { useAppRouter } from "@/hooks/use-app-router";
import type { TProjectOverview } from "@/plane-web/types/arribada";

type Warning = TProjectOverview["warnings"][number];

type Props = {
  warnings: Warning[];
  onConfigureLinks: () => void;
  /** Opens the bulk editor. A warning that names a number should hand back the
   *  rows behind it, not a route to go looking for them. */
  onFixDisciplines: () => void;
  onFixAssignees: () => void;
  onFixDates: () => void;
  /** Opens the overdue rows with their dates in reach. */
  onFixOverdue: () => void;
  /** Opens the two boxes for the project's own planned window. */
  onFixProjectDates: () => void;
};

const MISSING_LINK_CODES = new Set(["no_github", "no_wiki", "no_chat"]);

const SEVERITY_STYLE: Record<Warning["severity"], string> = {
  error: "border-danger-strong/30 bg-danger-subtle text-danger-primary",
  warning: "border-warning-strong/30 bg-warning-subtle text-warning-primary",
  info: "border-subtle bg-layer-2 text-secondary",
};

const SeverityIcon = ({ severity }: { severity: Warning["severity"] }) => {
  if (severity === "error") return <AlertCircle className="mt-0.5 size-4 flex-shrink-0" />;
  if (severity === "warning") return <AlertTriangle className="mt-0.5 size-4 flex-shrink-0" />;
  return <Info className="mt-0.5 size-4 flex-shrink-0" />;
};

export const OverviewWarnings = observer(function OverviewWarnings({
  warnings,
  onConfigureLinks,
  onFixDisciplines,
  onFixAssignees,
  onFixDates,
  onFixOverdue,
  onFixProjectDates,
}: Props) {
  const { workspaceSlug, projectId } = useParams();
  const router = useAppRouter();

  if (!warnings || warnings.length === 0) return null;

  type Action = { label: string; onClick: () => void };

  // A list, not one button: a warning can have a fix AND a place to go look, and
  // collapsing the two into whichever came first is how "overdue" ended up with
  // only a link to the whole work-item list.
  const actionsFor = (w: Warning): Action[] => {
    const timeline = () => router.push(`/${workspaceSlug}/projects/${projectId}/timeline/`);
    if (MISSING_LINK_CODES.has(w.code)) return [{ label: "Configure links", onClick: onConfigureLinks }];
    // The project's own window. The boxes are at the top of the Overview, which
    // is not where somebody reading this line is looking, and the Finance page
    // has none at all.
    if (w.code === "no_project_dates") return [{ label: "Set dates", onClick: onFixProjectDates }];
    if (w.code === "past_target") return [{ label: "Change dates", onClick: onFixProjectDates }];
    // Dates first, timeline second, and the timeline is offered from inside the
    // modal. Sending somebody to a chart to fix the items that are missing from
    // that chart is the wrong way round.
    if (w.code === "undated_items") return [{ label: "Set dates", onClick: onFixDates }];
    // The rows behind the number, with their dates in reach, and the chart for
    // whoever would rather see where they sit. These items ARE on the timeline,
    // so unlike the undated ones it is a fair first stop too.
    if (w.code === "overdue_items")
      return [
        { label: "Review", onClick: onFixOverdue },
        { label: "Timeline", onClick: timeline },
      ];
    // Opens the bulk editor rather than the work item list: seven missing
    // disciplines used to mean opening seven panels, which is a navigation
    // dressed as a correction.
    if (w.code === "no_discipline") return [{ label: "Set discipline", onClick: onFixDisciplines }];
    if (w.code === "unassigned_items") return [{ label: "Assign", onClick: onFixAssignees }];
    // A discipline nobody covers is fixed on the roster, not on the work items:
    // the answer is a person, and that is where the people are.
    if (w.code === "unheld_disciplines" || w.code === "roles_pending")
      return [
        {
          label: "Open the team",
          onClick: () => router.push(`/${workspaceSlug}/projects/${projectId}/settings/team/`),
        },
      ];
    return [];
  };

  return (
    <div className="flex flex-col gap-2">
      {warnings.map((w) => {
        const actions = actionsFor(w);
        return (
          <div
            key={`${w.code}-${w.message}`}
            className={cn("flex items-start gap-2.5 rounded-lg border px-3 py-2.5 text-13", SEVERITY_STYLE[w.severity])}
          >
            <SeverityIcon severity={w.severity} />
            <span className="flex-grow">{w.message}</span>
            {actions.length > 0 && (
              <span className="flex flex-shrink-0 items-center gap-1.5">
                {actions.map((action) => (
                  <button
                    key={action.label}
                    type="button"
                    onClick={action.onClick}
                    className="flex-shrink-0 rounded border border-current px-2 py-0.5 text-12 font-medium hover:bg-layer-transparent-hover"
                  >
                    {action.label}
                  </button>
                ))}
              </span>
            )}
          </div>
        );
      })}
    </div>
  );
});
