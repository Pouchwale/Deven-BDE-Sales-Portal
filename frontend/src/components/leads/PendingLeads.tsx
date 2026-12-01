"use client";

import { Inbox, UserPlus } from "lucide-react";
import { useState } from "react";

import { Badge } from "@/components/ui/Badge";
import { Button } from "@/components/ui/Button";
import { Card, CardDescription, CardHeader, CardTitle } from "@/components/ui/Card";
import { EmptyState, ErrorState, InlineError, TableSkeleton } from "@/components/ui/Feedback";
import { FilterBar } from "@/components/ui/FilterBar";
import { Field, Select } from "@/components/ui/Form";
import { Pagination } from "@/components/ui/Pagination";
import { TBody, TD, TH, THead, TR, Table, TableWrap } from "@/components/ui/Table";
import { api, errorMessage } from "@/lib/api";
import { formatDate, formatNumber } from "@/lib/format";
import { LEAD_STATUS_LABELS, LEAD_STATUS_TONE } from "@/lib/leads";
import { useToast } from "@/lib/toast";
import { useAsync, useDebounced } from "@/lib/useAsync";
import type { LeadStatus } from "@/types/api";

const PAGE_SIZE = 50;
const CHECKBOX = "size-4 cursor-pointer accent-[var(--action)]";

/**
 * Super Admin only: inactive people's leads, waiting to be handed out.
 *
 * Picking survives paging and searching, so leads from several pages can go
 * to one person together. The server moves them all or none, and takes each
 * lead's customer, invoices and references along with it.
 */
export function PendingLeads({
  reloadKey,
  onOpen,
  onAssigned,
}: {
  reloadKey: number;
  onOpen: (leadId: string) => void;
  onAssigned: () => void;
}) {
  const toast = useToast();
  const [search, setSearch] = useState("");
  const [page, setPage] = useState(1);
  const [picked, setPicked] = useState<ReadonlySet<string>>(new Set());
  const [to, setTo] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const debounced = useDebounced(search, 300);
  const pending = useAsync(
    (signal) =>
      api.leads.pending(
        { search: debounced || undefined, page, page_size: PAGE_SIZE },
        signal,
      ),
    [debounced, page, reloadKey],
  );
  const people = useAsync((signal) => api.users.actionable(signal), []);

  const rows = pending.data?.items ?? [];
  // Every row here has the same holder: the Pending Leads account itself,
  // which is not somebody the work can be handed to.
  const holderId = rows[0]?.assigned_to_user_id;
  const choices = (people.data ?? []).filter(
    (person) => person.is_active && person.id !== holderId,
  );
  const allPicked = rows.length > 0 && rows.every((lead) => picked.has(lead.id));

  function pick(ids: string[], on: boolean) {
    setError(null);
    setPicked((current) => {
      const next = new Set(current);
      for (const id of ids) {
        if (on) next.add(id);
        else next.delete(id);
      }
      return next;
    });
  }

  async function assign() {
    setBusy(true);
    setError(null);
    try {
      const { message } = await api.leads.assignPending([...picked], to);
      toast.success("Leads assigned", `${message} They were notified.`);
      setPicked(new Set());
      setTo("");
      setPage(1);
      onAssigned();
    } catch (cause) {
      setError(errorMessage(cause));
      // Somebody else may have assigned some of these: start from what is
      // really still pending rather than from a stale selection.
      setPicked(new Set());
      onAssigned();
    } finally {
      setBusy(false);
    }
  }

  return (
    <Card className="overflow-hidden">
      <CardHeader className="block">
        <CardTitle>Pending leads</CardTitle>
        <CardDescription>
          Leads from people who are no longer active. Choose some, then choose who gets
          them. Each lead&rsquo;s customer, invoices and references move with it, and so
          does its place in the reference score.
        </CardDescription>
      </CardHeader>

      <div className="flex flex-wrap items-end gap-3 border-b border-line bg-surface-2 p-3.5">
        <Field
          label="Assign to"
          htmlFor="pending-assign-to"
          className="w-full sm:w-72"
          error={people.error ? "Could not load the list of people." : null}
        >
          <Select
            id="pending-assign-to"
            value={to}
            disabled={busy}
            onChange={(event) => setTo(event.target.value)}
          >
            <option value="" disabled>
              Choose a person…
            </option>
            {choices.map((person) => (
              <option key={person.id} value={person.id}>
                {person.name}
              </option>
            ))}
          </Select>
        </Field>
        <Button
          loading={busy}
          disabled={picked.size === 0 || !to}
          onClick={() => void assign()}
        >
          <UserPlus className="size-4" aria-hidden />
          Assign {picked.size > 0 ? formatNumber(picked.size) : ""}{" "}
          {picked.size === 1 ? "lead" : "leads"}
        </Button>
        {picked.size > 0 ? (
          <Button
            variant="secondary"
            disabled={busy}
            onClick={() => setPicked(new Set())}
          >
            Clear
          </Button>
        ) : null}
        {error ? (
          <div className="w-full">
            <InlineError>{error}</InlineError>
          </div>
        ) : null}
      </div>

      <FilterBar
        search={search}
        onSearchChange={(value) => {
          setSearch(value);
          setPage(1);
        }}
        searchPlaceholder="Search name, company, mobile or email…"
        searchLabel="Search pending leads"
        resultCount={pending.data?.total}
        resultNoun="leads"
      />

      {pending.error ? (
        <ErrorState error={pending.error} onRetry={pending.reload} />
      ) : pending.loading && !pending.data ? (
        <TableSkeleton rows={6} columns={4} />
      ) : rows.length === 0 ? (
        <EmptyState
          icon={Inbox}
          title={debounced ? "No matching leads" : "Nothing is waiting"}
          description={
            debounced
              ? "Try a different search."
              : "Every pending lead has been assigned."
          }
        />
      ) : pending.data ? (
        <>
          <label className="flex cursor-pointer items-center gap-2.5 border-b border-line px-4 py-2.5 text-[13px] font-semibold text-content">
            <input
              type="checkbox"
              className={CHECKBOX}
              checked={allPicked}
              disabled={busy}
              onChange={(event) =>
                pick(
                  rows.map((lead) => lead.id),
                  event.target.checked,
                )
              }
            />
            Select all {formatNumber(rows.length)} on this page
          </label>
          <TableWrap>
            <Table>
              <THead>
                <tr>
                  <TH>Lead</TH>
                  <TH>Stage</TH>
                  <TH>Mobile</TH>
                  <TH align="right">Pending since</TH>
                </tr>
              </THead>
              <TBody>
                {rows.map((lead) => (
                  <TR key={lead.id}>
                    <TD>
                      <span className="flex items-center gap-3">
                        <input
                          type="checkbox"
                          className={CHECKBOX}
                          aria-label={`Select ${lead.name}`}
                          checked={picked.has(lead.id)}
                          disabled={busy}
                          onChange={(event) => pick([lead.id], event.target.checked)}
                        />
                        <button
                          type="button"
                          onClick={() => onOpen(lead.id)}
                          className="text-left font-medium text-content hover:underline"
                        >
                          {lead.name}
                        </button>
                      </span>
                    </TD>
                    <TD data-label="Stage">
                      <Badge className={LEAD_STATUS_TONE[lead.status as LeadStatus]}>
                        {LEAD_STATUS_LABELS[lead.status as LeadStatus]}
                      </Badge>
                    </TD>
                    <TD data-label="Mobile" className="whitespace-nowrap text-muted">
                      {lead.mobile ?? "—"}
                    </TD>
                    <TD
                      align="right"
                      data-label="Pending since"
                      className="whitespace-nowrap text-muted"
                    >
                      {formatDate(lead.assigned_at)}
                    </TD>
                  </TR>
                ))}
              </TBody>
            </Table>
          </TableWrap>
          <Pagination
            page={pending.data.page}
            pageSize={pending.data.page_size}
            total={pending.data.total}
            onPageChange={setPage}
            noun="leads"
          />
        </>
      ) : null}
    </Card>
  );
}
