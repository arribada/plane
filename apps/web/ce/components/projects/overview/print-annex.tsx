/**
 * Copyright (c) 2026-present Arribada Initiative and contributors
 * SPDX-License-Identifier: AGPL-3.0-only
 * See the LICENSE file for details.
 *
 * The part of the printed report the screen does not need.
 *
 * The Overview shows COUNTS — twelve done, five in progress — which is the right
 * density for somebody who can click through to the list. On paper there is
 * nothing to click, so a count is a dead end: a funder reading "five in progress"
 * cannot ask which five. This is that list, plus a condensed timeline, and it
 * exists only in the printout.
 *
 * Fetched when somebody asks to print, NOT on mount.
 *
 * `window.print()` is synchronous, so anything not already in the DOM when it
 * fires does not make it onto the page — which is why this used to load on
 * mount. The cost of that was two requests on every single Overview view, by far
 * the heaviest pair on the page: up to five hundred work items (of which this
 * reads four fields) and a second full budget computation the block above had
 * already made, all to fill a `hidden` div that most readers never print.
 *
 * So the parent arms it instead, and waits: the Print button loads this first and
 * calls `window.print()` once it is in the DOM. `beforeprint` arms it too, which
 * covers Ctrl-P from the second press onwards — the browser will not hold a print
 * dialog open for a network call, and the button is the discoverable path anyway.
 */
import { useEffect, useState } from "react";
import { observer } from "mobx-react";
import { useParams } from "next/navigation";
import { cn, renderFormattedDate } from "@plane/utils";
import { useProjectState } from "@/hooks/store/use-project-state";
import { ArribadaService } from "@/plane-web/services/arribada.service";
import type { TPortfolioItem, TProjectBudget, TProjectOverview } from "@/plane-web/types/arribada";

const service = new ArribadaService();

/** Done first: a report is read for what was achieved before what is pending. */
const GROUPS: { key: string; title: string; match: (state: string) => boolean }[] = [
  { key: "completed", title: "Completed", match: (s) => s === "completed" },
  { key: "started", title: "In progress", match: (s) => s === "started" },
  { key: "unstarted", title: "Not started", match: (s) => s === "unstarted" || s === "backlog" },
];

type Props = {
  overview: TProjectOverview | null;
  /** Somebody wants to print. Until this is true nothing here is fetched. */
  armed: boolean;
  /** Called once the annex is in the DOM — or once it is known there is nothing
   *  to put there — so the parent can stop waiting and print. Failure counts:
   *  a report missing its annex is better than a Print button that never fires. */
  onSettled: () => void;
};

export const OverviewPrintAnnex = observer(function OverviewPrintAnnex({ overview, armed, onSettled }: Props) {
  const { workspaceSlug, projectId } = useParams();
  // The items payload carries a state ID, not a group — the group lives in the
  // project's own state list, which is the only place that mapping exists.
  const { getStateById } = useProjectState();
  const [items, setItems] = useState<TPortfolioItem[] | null>(null);
  const [budget, setBudget] = useState<TProjectBudget | null>(null);

  useEffect(() => {
    const slug = workspaceSlug?.toString();
    const pid = projectId?.toString();
    // `items !== null` — already loaded, so a second print does not refetch.
    if (!armed || !slug || !pid || items !== null) return;
    let live = true;
    const load = async () => {
      try {
        const [rows, money] = await Promise.all([
          service.getProjectItems(slug, pid),
          service.getBudget(slug, pid).catch(() => null),
        ]);
        if (!live) return;
        setItems(rows);
        setBudget(money);
      } catch {
        // The annex is an extra. Failing to load it must not cost the report —
        // and must not leave the Print button waiting for it forever, so the
        // empty array both marks this as answered and releases the parent.
        if (live) setItems([]);
      }
    };
    void load();
    return () => {
      live = false;
    };
  }, [armed, workspaceSlug, projectId, items]);

  // Fired from an effect rather than from `load`, so it happens AFTER the rows
  // are painted. Calling it beside `setItems` would let the parent print against
  // a DOM that has not been re-rendered yet.
  useEffect(() => {
    if (armed && items !== null) onSettled();
  }, [armed, items, onSettled]);

  if (!items?.length) return null;

  const dated = items.filter((item) => item.start_date && item.target_date);
  const min = dated.length ? dated.reduce((a, b) => (a.start_date! < b.start_date! ? a : b)).start_date! : null;
  const max = dated.length ? dated.reduce((a, b) => (a.target_date! > b.target_date! ? a : b)).target_date! : null;
  const span = min && max ? Math.max(Date.parse(max) - Date.parse(min), 1) : 1;

  const labourRows = budget?.labour?.by_role ?? [];
  // Every category row is in ONE currency, the allocation's (see the type), so
  // it is named once; `by_category_converted` says whether any line had to be
  // converted to get there, which is what the "≈" marks.
  const categoryRows = budget?.expenses?.by_category ?? [];
  const categoryCcy = categoryRows[0]?.currency ?? "";
  const categoryMark = budget?.expenses?.by_category_converted ? "≈ " : "";

  return (
    // Hidden on screen, printed on paper. The Overview is already dense enough
    // for a monitor; this would be noise there and is the point on a page.
    <div className="print-annex hidden">
      {dated.length > 0 && min && max && (
        <section className="mt-6">
          <h2 className="mb-1 text-13 font-semibold">Timeline</h2>
          <p className="mb-2 text-11 text-tertiary">
            {renderFormattedDate(min)} → {renderFormattedDate(max)}
          </p>
          <ul className="space-y-0.5">
            {[...dated]
              // oxlint-disable-next-line unicorn/no-array-sort -- a fresh array from filter()
              .sort((a, b) => (a.start_date! < b.start_date! ? -1 : 1))
              .map((item) => {
                const left = ((Date.parse(item.start_date!) - Date.parse(min)) / span) * 100;
                const width = Math.max(
                  ((Date.parse(item.target_date!) - Date.parse(item.start_date!)) / span) * 100,
                  0.8
                );
                return (
                  <li key={item.id} className="flex items-center gap-2 text-10">
                    <span className="w-1/3 truncate">{item.name}</span>
                    <span className="relative h-2 flex-1 rounded bg-layer-2">
                      <span
                        className="absolute h-2 rounded bg-accent-primary"
                        style={{ left: `${left}%`, width: `${width}%` }}
                      />
                    </span>
                  </li>
                );
              })}
          </ul>
        </section>
      )}

      {GROUPS.map((group) => {
        const rows = items.filter((item) => group.match(getStateById(item.state_id ?? "")?.group ?? ""));
        if (!rows.length) return null;
        return (
          <section key={group.key} className="mt-5">
            <h2 className="mb-1 text-13 font-semibold">
              {group.title} <span className="font-normal text-tertiary">({rows.length})</span>
            </h2>
            <ul className="space-y-0.5">
              {rows.map((item) => (
                <li key={item.id} className="flex items-baseline gap-2 text-10">
                  <span className="flex-1 truncate">{item.name}</span>
                  <span className="flex-shrink-0 text-tertiary">
                    {item.start_date ? renderFormattedDate(item.start_date) : "—"} →{" "}
                    {item.target_date ? renderFormattedDate(item.target_date) : "—"}
                  </span>
                </li>
              ))}
            </ul>
          </section>
        );
      })}

      {(overview?.team?.length ?? 0) > 0 && (
        <section className="mt-5">
          <h2 className="mb-1 text-13 font-semibold">Who works on this</h2>
          <ul className="space-y-0.5">
            {overview!.team.map((member) => (
              <li key={member.name} className="flex items-baseline gap-2 text-10">
                <span className="flex-1 truncate">
                  {member.name}
                  {member.is_lead ? " · lead" : ""}
                </span>
                {/* The discipline, not the permission level. A report that said
                    "member" would answer a question nobody asked. */}
                <span className="flex-shrink-0 text-tertiary">
                  {member.roles?.length ? member.roles.join(", ") : "no discipline recorded"}
                </span>
              </li>
            ))}
          </ul>
        </section>
      )}

      {(labourRows.length > 0 || categoryRows.length > 0) && (
        <section className="mt-5">
          <h2 className="mb-1 text-13 font-semibold">What it costs</h2>
          {labourRows.length > 0 && (
            <>
              {/* The currency, said once for the section rather than implied by
                  each row. These rows are NOT converted — each discipline is in
                  the currency its rate was recorded in — and they do not add up
                  across currencies. The funder report converts; this does not,
                  and the two used to disagree without either saying why. */}
              <p className="mb-1 text-10 text-tertiary">
                Human time, from recorded effort: what a finished task took where somebody said, its estimate otherwise.
                Each discipline is stated in the currency its rate is recorded in; nothing here is converted.
              </p>
              <ul className="space-y-0.5">
                {labourRows.map((row) => (
                  <li key={row.role} className="flex items-baseline gap-2 text-10">
                    <span className="flex-1 truncate">{row.role}</span>
                    <span className="flex-shrink-0 text-tertiary tabular-nums">
                      {row.days} d
                      {/* An unrated discipline still shows its days. Printing a blank
                          would hide work the project is doing. */}
                      {row.rated
                        ? ` · ${Math.round(row.cost).toLocaleString()} ${row.currency ?? ""}`
                        : " · not costed"}
                    </span>
                  </li>
                ))}
              </ul>
            </>
          )}
          {categoryRows.length > 0 && (
            <>
              {/* Both halves with their flag, as the funder report prints them.
                  This used to print the converted `actual` alone, drop `planned`,
                  and mark nothing as approximate — so the annex and the report
                  gave two different answers to "what has this cost". */}
              <p
                className={cn(
                  "mb-1 text-10 text-tertiary",
                  labourRows.length > 0 && "mt-2 border-t border-subtle pt-1"
                )}
              >
                Everything else, by category, in {categoryCcy}.{" "}
                {categoryMark
                  ? "≈ marks a figure that includes lines converted at the recorded rate."
                  : "Nothing here is converted."}
              </p>
              <ul className="space-y-0.5">
                {categoryRows.map((row) => (
                  <li key={row.category} className="flex items-baseline gap-2 text-10">
                    <span className="flex-1 truncate">{row.category}</span>
                    <span className="flex-shrink-0 text-tertiary tabular-nums">
                      {categoryMark}
                      {Math.round(row.planned).toLocaleString()} budgeted · {categoryMark}
                      {Math.round(row.actual).toLocaleString()} spent
                    </span>
                  </li>
                ))}
              </ul>
            </>
          )}
        </section>
      )}

      {((overview?.cycles?.length ?? 0) > 0 || (overview?.modules?.length ?? 0) > 0) && (
        <section className="mt-5">
          <h2 className="mb-1 text-13 font-semibold">Sprints and modules</h2>
          <ul className="space-y-0.5">
            {(overview?.cycles ?? []).map((cycle) => (
              <li key={cycle.id} className="flex items-baseline gap-2 text-10">
                <span className="flex-1 truncate">
                  {cycle.name}
                  {cycle.is_active ? " · running" : cycle.is_upcoming ? " · upcoming" : ""}
                </span>
                <span className="flex-shrink-0 text-tertiary tabular-nums">
                  {cycle.completed}/{cycle.total}
                </span>
              </li>
            ))}
            {(overview?.modules ?? []).map((mod) => (
              <li key={mod.id} className="flex items-baseline gap-2 text-10">
                <span className="flex-1 truncate">
                  {mod.name} · {mod.status}
                </span>
                <span className="flex-shrink-0 text-tertiary tabular-nums">
                  {mod.completed}/{mod.total}
                </span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
});
