/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * What has been spent, what is still to come, and what was never estimated.
 *
 * The budget block had one figure, "committed": every work item's cost, done or
 * not, added to every expense line, paid or not. It answers "what will this
 * cost" and was being read as "what has this cost", which made a project a third
 * of the way through its money look fully spent. Worse, an item nobody had
 * estimated was charged every working day of its date window, so the figure was
 * mostly windows.
 *
 * So the same total, cut three ways by how much is known:
 *
 *   spent        paid expense lines, and labour the project counts as spent
 *   unconfirmed  finished work nobody recorded an actual for (only its own
 *                line when the project spends on recorded actuals alone)
 *   to come      open work, and expense lines still only budgeted
 *
 * and the two switches that decide what goes into it, shown in the state the
 * figures were computed under. They are the project's, saved on the server, so
 * this screen and the funder report cannot quote two totals.
 */
import { AlertTriangle } from "lucide-react";
import { cn } from "@plane/utils";
import type { TCostBreakdown, TCostSpentBasis, TProjectBudget } from "@/plane-web/types/arribada";

type TPolicyPatch = { cost_count_unestimated?: boolean; cost_spent_basis?: TCostSpentBasis };

type Props = {
  breakdown: TCostBreakdown;
  /** The ceiling in the breakdown's currency, or null when none can be compared. */
  allocation: number | null;
  /** Formats an amount in the breakdown's currency, with "≈" when converted. */
  fig: (amount: number) => string;
  /** Formats a recorded amount in its own currency. */
  money: (amount: number, currency: string) => string;
  policy?: TProjectBudget["cost_policy"];
  labour?: TProjectBudget["labour"];
  /** The lead: the only caller the server lets change the policy. */
  canEdit: boolean;
  saving: boolean;
  onPolicyChange: (patch: TPolicyPatch) => void;
  onRecordEffort: () => void;
};

const days = (n: number) => `${Number.isInteger(n) ? n : n.toFixed(1)} d`;

function Figure(props: { label: string; value: string; detail?: string; tone?: string }) {
  return (
    <div className="min-w-0">
      <p className="text-11 font-medium tracking-wide text-tertiary uppercase">{props.label}</p>
      <p className={cn("mt-0.5 text-18 font-semibold tabular-nums", props.tone ?? "text-primary")}>{props.value}</p>
      {props.detail && <p className="text-11 text-tertiary">{props.detail}</p>}
    </div>
  );
}

function Choice<T extends string | boolean>(props: {
  label: string;
  value: T;
  options: { value: T; label: string; hint: string }[];
  disabled: boolean;
  onChange: (value: T) => void;
}) {
  const { label, value, options, disabled, onChange } = props;
  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
      <span className="text-11 text-tertiary">{label}</span>
      <span className="flex items-center overflow-hidden rounded border border-subtle" role="group" aria-label={label}>
        {options.map((option) => (
          <button
            key={String(option.value)}
            type="button"
            title={option.hint}
            aria-pressed={value === option.value}
            disabled={disabled || value === option.value}
            onClick={() => onChange(option.value)}
            className={cn(
              "px-2 py-0.5 text-11 outline-none focus-visible:ring-2 focus-visible:ring-accent-strong",
              value === option.value
                ? "bg-accent-primary text-white"
                : "text-secondary hover:bg-layer-1 disabled:cursor-not-allowed disabled:opacity-60"
            )}
          >
            {option.label}
          </button>
        ))}
      </span>
    </div>
  );
}

export function CostBreakdown(props: Props) {
  const {
    breakdown: cut,
    allocation,
    fig,
    money,
    policy,
    labour,
    canEdit,
    saving,
    onPolicyChange,
    onRecordEffort,
  } = props;

  const gap = labour?.unestimated;
  const buckets = labour?.buckets;
  // The track is the allocation when there is one and the plan fits inside it,
  // otherwise the total: an overrun fills the bar rather than escaping it.
  const scale = Math.max(allocation ?? 0, cut.total, 1);
  const share = (amount: number) => `${Math.max(0, Math.min(100, (amount / scale) * 100))}%`;
  const over = allocation != null && cut.total > allocation;
  const byRecorded = cut.spent_basis === "recorded";
  const gapWorth = (gap?.totals ?? []).map((t) => money(t.amount, t.currency)).join(" · ");

  return (
    <div className="mt-3 flex flex-col gap-3">
      <div className="h-2 overflow-hidden rounded-full bg-layer-1" aria-hidden>
        <div className="flex h-full">
          <span className="h-full bg-accent-primary" style={{ width: share(cut.spent) }} />
          <span className="h-full bg-warning-primary" style={{ width: share(cut.unconfirmed) }} />
          <span
            className={cn("h-full", over ? "bg-danger-primary/50" : "bg-accent-primary/35")}
            style={{ width: share(cut.to_come) }}
          />
        </div>
      </div>

      <div className={cn("grid gap-3", cut.unconfirmed > 0 ? "sm:grid-cols-4" : "sm:grid-cols-3")}>
        <Figure
          label="Spent so far"
          value={fig(cut.spent)}
          detail={`people ${fig(cut.labour_spent)} · bought ${fig(cut.expenses_actual)}`}
        />
        {cut.unconfirmed > 0 && (
          <Figure
            label="Finished, not confirmed"
            value={fig(cut.unconfirmed)}
            detail="done, at its estimate: nobody said what it took"
            tone="text-warning-primary"
          />
        )}
        <Figure
          label="Still to come"
          value={fig(cut.to_come)}
          detail={`open work ${fig(cut.labour_open)} · budgeted ${fig(cut.expenses_planned)}`}
        />
        <Figure
          label="Estimated total"
          value={fig(cut.total)}
          tone={over ? "text-danger-primary" : undefined}
          detail={
            allocation == null
              ? "no budget to read it against"
              : over
                ? `${fig(cut.total - allocation)} over the budget`
                : `${fig(allocation - cut.total)} of the budget left`
          }
        />
      </div>

      {/* Where the spent labour comes from. Under the "finished" basis part of it
          is an estimate nobody confirmed, and a figure labelled "spent" has to
          say so itself rather than leave it to a setting two lines down. */}
      {buckets && (buckets.recorded.items > 0 || buckets.finished.items > 0) && (
        <p className="text-11 text-tertiary">
          {buckets.recorded.items > 0 && (
            <>
              {buckets.recorded.items} work item{buckets.recorded.items === 1 ? "" : "s"} with a recorded actual (
              {days(buckets.recorded.days)}).{" "}
            </>
          )}
          {buckets.finished.items > 0 && (
            <>
              {buckets.finished.items} finished at {buckets.finished.items === 1 ? "its" : "their"} estimate (
              {days(buckets.finished.days)}), no actual recorded
              {byRecorded ? "." : `: ${fig(cut.labour_finished)} of the spent figure.`}
            </>
          )}
        </p>
      )}

      {/* The stated gap. Either these items are out of every figure above, or
          they are in it as a guess from their dates; both are worth a line and
          the button that removes the guess. */}
      {gap && gap.items > 0 && (
        <div className="flex flex-wrap items-start gap-2.5 rounded-lg border border-warning-strong/30 bg-warning-subtle px-3 py-2 text-12 text-warning-primary">
          <AlertTriangle className="mt-0.5 size-4 flex-shrink-0" />
          <span className="min-w-0 flex-1">
            {gap.items} dated work item{gap.items === 1 ? " has" : "s have"} no effort recorded
            {gap.finished > 0 && gap.open > 0 ? ` (${gap.finished} finished, ${gap.open} open)` : ""}.{" "}
            {gap.counted
              ? `They are costed from their date windows: ${days(gap.days)}${gapWorth ? `, ${gapWorth}` : ""} of the figures above is a guess from the calendar.`
              : `They are not in the figures above. Their date windows alone come to ${days(gap.days)}${gapWorth ? `, ${gapWorth}` : ""}, which is when the work may happen, not how much of it there is.`}
          </span>
          <button
            type="button"
            onClick={onRecordEffort}
            className="flex-shrink-0 rounded border border-current px-2 py-0.5 text-12 font-medium hover:bg-layer-transparent-hover"
          >
            Record effort
          </button>
        </div>
      )}

      {((labour?.cancelled_items ?? 0) > 0 || (labour?.undated_with_effort ?? 0) > 0) && (
        <p className="text-11 text-tertiary">
          {(labour?.cancelled_items ?? 0) > 0 && (
            <>
              {labour?.cancelled_items} cancelled work item{labour?.cancelled_items === 1 ? "" : "s"} with nothing
              recorded against {labour?.cancelled_items === 1 ? "it is" : "them are"} not costed.{" "}
            </>
          )}
          {(labour?.undated_with_effort ?? 0) > 0 && (
            <>
              {labour?.undated_with_effort} work item{labour?.undated_with_effort === 1 ? " has" : "s have"} an effort
              but no date to place {labour?.undated_with_effort === 1 ? "it" : "them"} on, and{" "}
              {labour?.undated_with_effort === 1 ? "is" : "are"} left out until dated.
            </>
          )}
        </p>
      )}

      {policy && (
        <div className="flex flex-wrap items-center gap-x-5 gap-y-2 border-t border-subtle pt-2.5">
          <Choice<TCostSpentBasis>
            label="Spent on people means"
            value={policy.spent_basis}
            disabled={!canEdit || saving}
            onChange={(value) => onPolicyChange({ cost_spent_basis: value })}
            options={[
              {
                value: "finished",
                label: "Finished work",
                hint: "Every completed work item: its recorded actual when there is one, its estimate otherwise",
              },
              {
                value: "recorded",
                label: "Recorded actuals only",
                hint: "Only days somebody recorded as actually spent. Finished work with no actual gets its own line",
              },
            ]}
          />
          <Choice<boolean>
            label="Work items with no effort"
            value={policy.count_unestimated}
            disabled={!canEdit || saving}
            onChange={(value) => onPolicyChange({ cost_count_unestimated: value })}
            options={[
              {
                value: false,
                label: "Left out",
                hint: "Not costed until somebody records an effort. They are counted and named above",
              },
              {
                value: true,
                label: "Costed from their dates",
                hint: "Charged every working day between their start and due date",
              },
            ]}
          />
          {!canEdit && <span className="text-11 text-tertiary">The project lead chooses these.</span>}
        </div>
      )}
    </div>
  );
}
