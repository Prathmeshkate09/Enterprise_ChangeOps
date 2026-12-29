import Link from "next/link";
import { notFound } from "next/navigation";
import { submitWorkflowApproval } from "@/app/access-actions";
import { AccessForm } from "@/app/ui/access-form";
import { PageHeading } from "@/app/ui/workspace-shell";
import {
  AccessError,
  accessRequest,
  organizationApprovalsEnabled,
  requireWorkspace,
  type OrganizationApprovalReview,
} from "@/lib/enterprise-access";

export default async function ApprovalPage({
  params,
}: {
  params: Promise<{ orgId: string; approvalId: string }>;
}) {
  if (!organizationApprovalsEnabled()) notFound();
  const { orgId, approvalId } = await params;
  const { membership } = await requireWorkspace(orgId);
  const scope = encodeURIComponent(orgId);
  const { approval, plan, current } = await accessRequest<OrganizationApprovalReview>(
    `/organizations/${scope}/approvals/${encodeURIComponent(approvalId)}`,
  ).catch((error: unknown) => {
    if (error instanceof AccessError && error.status === 404) notFound();
    throw error;
  });
  const pending = current;
  const canRequest = pending && membership.role === "requester" && approval.review_requested_by === null;
  const canDecide = pending && membership.role === "approver" &&
    approval.review_requested_by !== null && approval.review_requested_by !== membership.subject;

  return (
    <section className="approval-details">
      <Link href={`/org/${scope}/approvals`}>Back to workflow approvals</Link>
      <PageHeading eyebrow="Workflow approval" title={`Review plan ${approval.plan_version}`} description={plan.summary} />
      <p>{approval.environment} · {approval.status.toLowerCase().replaceAll("_", " ")}</p>
      <p>Expires <time dateTime={approval.expires_at}>{approval.expires_at}</time></p>
      <p>Plan hash <code>{approval.plan_hash}</code></p>
      <ol>
        {plan.steps.toSorted((a, b) => a.order - b.order).map((step) => (
          <li key={step.step_id}>
            <strong>{step.tool_name}</strong> · {step.resource}
            <pre className="access-code">{JSON.stringify(step.arguments, null, 2)}</pre>
          </li>
        ))}
      </ol>
      {(canRequest || canDecide) && (
        <AccessForm action={submitWorkflowApproval} submit={canRequest ? "Request review" : "Record decision"}>
          <input type="hidden" name="organizationId" value={orgId} />
          <input type="hidden" name="approvalId" value={approval.approval_id} />
          <input type="hidden" name="version" value={approval.version} />
          <input type="hidden" name="planHash" value={approval.plan_hash} />
          <input type="hidden" name="operation" value={canRequest ? "review" : "decision"} />
          {canDecide && (
            <>
              <p>Use a session authenticated with MFA to record a decision.</p>
              <label>
                Decision
                <select name="decision" required defaultValue="">
                  <option value="" disabled>Select a decision</option>
                  <option value="APPROVED">Approve this plan</option>
                  <option value="REJECTED">Reject</option>
                  <option value="CHANGES_REQUESTED">Request changes</option>
                </select>
              </label>
              <label>
                Comment
                <textarea name="comment" required maxLength={512} />
              </label>
            </>
          )}
        </AccessForm>
      )}
    </section>
  );
}
