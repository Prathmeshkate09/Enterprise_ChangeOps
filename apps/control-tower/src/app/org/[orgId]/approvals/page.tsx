import Link from "next/link";
import { notFound } from "next/navigation";
import { PageHeading } from "@/app/ui/workspace-shell";
import {
  accessRequest,
  organizationApprovalsEnabled,
  requireWorkspace,
  type OrganizationApproval,
} from "@/lib/enterprise-access";

export default async function ApprovalsPage({
  params,
}: {
  params: Promise<{ orgId: string }>;
}) {
  if (!organizationApprovalsEnabled()) notFound();
  const { orgId } = await params;
  await requireWorkspace(orgId);
  const scope = encodeURIComponent(orgId);
  const { items } = await accessRequest<{ items: OrganizationApproval[] }>(
    `/organizations/${scope}/approvals`,
  );
  return (
    <>
      <PageHeading eyebrow="Changes" title="Workflow approvals" description="Review the exact steps proposed for this organization." />
      {items.length === 0 && <p>No workflow plans are available for review.</p>}
      <ul>
        {items.map((approval) => (
          <li key={approval.approval_id}>
            <Link href={`/org/${scope}/approvals/${encodeURIComponent(approval.approval_id)}`}>
              {approval.approval_id}
            </Link>{" "}
            · Plan {approval.plan_version} · {approval.status.toLowerCase().replaceAll("_", " ")}
          </li>
        ))}
      </ul>
    </>
  );
}
