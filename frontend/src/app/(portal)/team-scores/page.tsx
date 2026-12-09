"use client";

import { Building2, CheckCircle2, ListChecks, Trophy, Users } from "lucide-react";

import { StatTile, StatTileSkeleton } from "@/components/dashboard/StatTile";
import { PageHeader } from "@/components/layout/PageHeader";
import { Avatar } from "@/components/ui/Avatar";
import { Card, CardDescription, CardHeader, CardTitle } from "@/components/ui/Card";
import { EmptyState, ErrorState, TableSkeleton } from "@/components/ui/Feedback";
import { TBody, TD, TH, THead, TR, Table, TableWrap } from "@/components/ui/Table";
import { api } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { cn } from "@/lib/cn";
import { formatNumber } from "@/lib/format";
import { isAdmin } from "@/lib/roles";
import { useAsync } from "@/lib/useAsync";
import type { TeamScore } from "@/types/api";

/** The same colours as the person score on the dashboard. */
function scoreTone(eligible: number, score: number): string {
  if (eligible === 0) return "text-subtle";
  if (score === 0) return "text-success";
  if (score <= -50) return "text-warning";
  return "text-content";
}

function ScoreText({ eligible, score, className }: { eligible: number; score: number; className?: string }) {
  return (
    <span className={cn("font-bold tabular-nums", scoreTone(eligible, score), className)}>
      {eligible === 0 ? "—" : `${score}%`}
    </span>
  );
}

/** How much of the team's book has been asked and answered. */
function AnsweredBar({ answered, eligible }: { answered: number; eligible: number }) {
  const share = eligible === 0 ? 0 : Math.round((answered / eligible) * 100);
  return (
    <div>
      <div
        className="h-2.5 w-full overflow-hidden rounded-full border-2 border-ink bg-surface-2"
        role="progressbar"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={share}
        aria-label="Accounts asked and answered"
      >
        <div className="h-full bg-brand-600" style={{ width: `${share}%` }} />
      </div>
      <p className="mt-1.5 text-[12.5px] text-muted">
        {formatNumber(answered)} of {formatNumber(eligible)} eligible accounts answered
      </p>
    </div>
  );
}

function TeamCard({ team }: { team: TeamScore }) {
  return (
    <Card className="overflow-hidden">
      <CardHeader className="flex items-start justify-between gap-4">
        <div className="min-w-0">
          <CardTitle className="truncate">{team.name}</CardTitle>
          <CardDescription>
            {formatNumber(team.members)} {team.members === 1 ? "person" : "people"}
          </CardDescription>
        </div>
        <ScoreText
          eligible={team.eligible_accounts}
          score={team.reference_score}
          className="shrink-0 text-[28px] leading-none"
        />
      </CardHeader>
      <div className="border-b border-line px-5 py-3.5">
        <AnsweredBar answered={team.references_on_eligible} eligible={team.eligible_accounts} />
      </div>
      {team.people.length === 0 ? (
        <EmptyState icon={Users} title="Nobody in this team yet" description="" />
      ) : (
        <TableWrap>
          <Table>
            <THead>
              <tr>
                <TH>Person</TH>
                <TH align="right">Assigned</TH>
                <TH align="right">Taken</TH>
                <TH align="right">Score</TH>
              </tr>
            </THead>
            <TBody>
              {team.people.map((person) => (
                <TR key={person.user_id}>
                  <TD>
                    <span className="flex items-center gap-2.5">
                      <Avatar name={person.name} size="xs" />
                      <span className="truncate font-medium text-content">{person.name}</span>
                    </span>
                  </TD>
                  <TD data-label="Assigned" align="right" className="tabular-nums">
                    {formatNumber(person.eligible_accounts)}
                  </TD>
                  <TD data-label="Taken" align="right" className="tabular-nums">
                    {formatNumber(person.references_on_eligible)}
                  </TD>
                  <TD data-label="Score" align="right">
                    <ScoreText eligible={person.eligible_accounts} score={person.reference_score} />
                  </TD>
                </TR>
              ))}
            </TBody>
          </Table>
        </TableWrap>
      )}
    </Card>
  );
}

/**
 * Each team's whole reference score. A team is a manager and everybody below
 * them; an administrator sees every team and the whole company, a manager
 * their own team. The score is the same rule as a person's: of the accounts
 * that may be asked, how many have been asked and answered.
 */
export default function TeamScoresPage() {
  const { user } = useAuth();
  const scores = useAsync((signal) => api.teamScores(signal), []);
  const overall = scores.data?.overall;

  return (
    <>
      <PageHeader
        title="Team scores"
        description={
          isAdmin(user?.role)
            ? "Every team's whole reference score, and the company's. A team is a manager and everyone who reports to them."
            : "Your team's whole reference score: you and everyone who reports to you."
        }
      />

      {isAdmin(user?.role) ? (
        <div className="mb-5 grid grid-cols-1 gap-2.5 sm:grid-cols-3 sm:gap-3.5">
          {scores.loading && !scores.data ? (
            Array.from({ length: 3 }).map((_, index) => <StatTileSkeleton key={index} index={index} />)
          ) : overall ? (
            <>
              <StatTile
                index={0}
                label="Whole company score"
                value={overall.eligible_accounts === 0 ? "—" : `${overall.reference_score}%`}
                hint="Accounts still owing a reference, as a share"
                icon={Building2}
                accent={overall.reference_score <= -50 ? "warning" : "success"}
              />
              <StatTile
                index={1}
                label="Eligible accounts"
                value={overall.eligible_accounts}
                hint={`Across ${formatNumber(overall.members)} people`}
                icon={ListChecks}
              />
              <StatTile
                index={2}
                label="Asked and answered"
                value={overall.references_on_eligible}
                hint="Gave a reference, or said they had none"
                icon={CheckCircle2}
                accent="success"
              />
            </>
          ) : null}
        </div>
      ) : null}

      {scores.error ? (
        <ErrorState error={scores.error} onRetry={scores.reload} />
      ) : scores.loading && !scores.data ? (
        <Card className="overflow-hidden">
          <TableSkeleton rows={6} columns={4} />
        </Card>
      ) : scores.data && scores.data.teams.length === 0 ? (
        <EmptyState
          icon={Trophy}
          title="No teams yet"
          description="A team appears here once somebody reports to a manager."
        />
      ) : (
        <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
          {scores.data?.teams.map((team) => (
            <TeamCard key={team.manager_id ?? team.name} team={team} />
          ))}
        </div>
      )}
    </>
  );
}
