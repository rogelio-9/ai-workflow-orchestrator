"use client";

import { useEffect } from "react";
import Link from "next/link";
import { useQuery } from "@apollo/client/react";
import { WORKFLOW, type WorkflowDetail as Detail } from "@/lib/queries";
import { NO_POLLING, intervalForRuns } from "@/lib/polling";
import { DeleteButton } from "./DeleteButton";
import { LiveIndicator } from "./LiveIndicator";
import { RunButton } from "./RunButton";
import { RunHistory } from "./RunHistory";
import { WorkflowCanvas } from "./WorkflowCanvas";

export function WorkflowDetail({ id }: { id: string }) {
  const { data, loading, error, startPolling, stopPolling } = useQuery<{
    workflow: Detail | null;
  }>(WORKFLOW, { variables: { id } });

  // Driven by an effect rather than the hook's pollInterval option, which
  // would have to read `data` inside its own destructuring -- a temporal dead
  // zone, not merely awkward. The interval is recomputed each render, so
  // polling stops on its own once the last run reaches a terminal state.
  const interval = intervalForRuns(data?.workflow?.runs ?? []);
  useEffect(() => {
    if (interval === NO_POLLING) {
      stopPolling();
      return;
    }
    startPolling(interval);
    return () => stopPolling();
  }, [interval, startPolling, stopPolling]);

  // Only before the first result. A poll flips `loading` back to true, and
  // returning the placeholder then would blank the page once a second.
  if (loading && !data) return <p className="state">Loading workflow…</p>;

  if (error) {
    return (
      <div className="state" data-kind="error">
        <strong>Could not load this workflow.</strong>
        <p className="muted">{error.message}</p>
      </div>
    );
  }

  const workflow = data?.workflow;

  if (!workflow) {
    // The gateway returns null for a workflow you do not own as well as for
    // one that does not exist -- saying "forbidden" here would confirm it is
    // real, which is the disclosure the null was chosen to avoid.
    return (
      <div className="state">
        <strong>Not found.</strong>
        <p className="muted">
          No workflow with that id is available to you. <Link href="/">Back to the list</Link>
        </p>
      </div>
    );
  }

  const stale = workflow.runs.filter((run) => run.workflowVersion !== workflow.version);

  return (
    <>
      <p className="muted">
        <Link href="/">← Workflows</Link>
      </p>
      <div className="detail-heading">
        <h1>{workflow.name}</h1>
        <div className="run-control">
          <LiveIndicator intervalMs={interval} />
          <RunButton workflowId={workflow.id} />
          <DeleteButton workflowId={workflow.id} name={workflow.name} />
        </div>
      </div>
      <p className="muted">
        v{workflow.version} · {workflow.runs.length} run
        {workflow.runs.length === 1 ? "" : "s"}
        {stale.length > 0 && ` · ${stale.length} ran an earlier version`}
      </p>

      <WorkflowCanvas dag={workflow.dagJson} />

      <RunHistory
        runs={workflow.runs}
        workflowId={workflow.id}
        currentVersion={workflow.version}
      />
    </>
  );
}
