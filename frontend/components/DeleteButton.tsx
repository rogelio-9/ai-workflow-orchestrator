"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import { useMutation } from "@apollo/client/react";
import { DELETE_WORKFLOW, WORKFLOWS } from "@/lib/queries";

/**
 * Two-step rather than a window.confirm: the dialog is easy to dismiss by
 * reflex, and this is the only destructive control in the product.
 */
export function DeleteButton({ workflowId, name }: { workflowId: string; name: string }) {
  const router = useRouter();
  const [armed, setArmed] = useState(false);

  const [remove, { loading, error }] = useMutation(DELETE_WORKFLOW, {
    variables: { id: workflowId },
    // The list is the page we land on, and it must not still show the row.
    refetchQueries: [{ query: WORKFLOWS }],
    onCompleted: () => router.push("/"),
  });

  if (!armed) {
    return (
      <button className="button button-quiet button-danger" onClick={() => setArmed(true)}>
        Delete
      </button>
    );
  }

  return (
    <span className="confirm">
      <span className="muted">Delete {name}?</span>
      <button className="button button-danger" onClick={() => remove()} disabled={loading}>
        {loading ? "Deleting…" : "Yes, delete"}
      </button>
      <button className="button button-quiet" onClick={() => setArmed(false)} disabled={loading}>
        Cancel
      </button>
      {error && <span className="warn">{error.message}</span>}
    </span>
  );
}
