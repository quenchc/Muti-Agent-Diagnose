import { request, send } from './api';
import type { EvidenceRef, ReviewRole } from './governance-api';

export type ReviewTaskStatus =
  | 'pending_assignment'
  | 'in_review'
  | 'returned'
  | 'approved'
  | 'rejected'
  | 'withdrawn'
  | 'closed'
  | 'paused';

export type ReviewItemStatus =
  | 'unassigned'
  | 'open'
  | 'approved'
  | 'returned'
  | 'rejected'
  | 'closed'
  | 'paused';

export type ReviewOpinionRecord = {
  id: string;
  entry_id?: string | null;
  asset_code?: string | null;
  author_id: string;
  author_username: string | null;
  action: 'approve' | 'return_for_info' | 'reject';
  comments: string;
  missing_materials: string[];
  required_conditions: string[];
  evidence_basis: string[];
  created_at: string;
};

export type ReviewItemEntryRecord = {
  id: string;
  asset_code: string;
  project_codes: string[];
  status: 'open' | 'approved' | 'returned' | 'rejected' | 'closed';
  reasons: string[];
  gaps: string[];
  evidence_refs: EvidenceRef[];
  opinions: ReviewOpinionRecord[];
};

export type ReviewItemRecord = {
  id: string;
  role: ReviewRole;
  role_label: string;
  assignee_id: string | null;
  assignee_username: string | null;
  project_codes: string[];
  status: ReviewItemStatus;
  unassigned_reason: string | null;
  reasons: string[];
  gaps: string[];
  evidence_refs: EvidenceRef[];
  merged: boolean;
  processed_count: number;
  total_count: number;
  entries: ReviewItemEntryRecord[];
  opinions: ReviewOpinionRecord[];
  assigned_at: string | null;
  sla_business_days: number;
  due_at: string | null;
  elapsed_work_seconds: number;
  remaining_work_seconds: number;
  overdue: boolean;
  closed_at: string | null;
  close_reason: string | null;
  can_act: boolean;
  can_reassign: boolean;
};

export type ReturnNotice = {
  opinion_id: string;
  review_item_id: string;
  role: ReviewRole;
  role_label: string;
  asset_code: string | null;
  author_username: string | null;
  comments: string;
  missing_materials: string[];
  created_at: string;
};

export type ReviewPauseReasonRecord = {
  id: string;
  source_kind: 'governance_rule' | 'clause_mapping';
  mapping_revision_no: number | null;
  reason: string;
  active: boolean;
  paused_at: string;
  resolved_at: string | null;
  resolved_by_mapping_revision_no: number | null;
  resolution_note: string | null;
};

export type ReviewTaskRecord = {
  id: string;
  report_id: string;
  report_version_id: string;
  report_version_no: number;
  requirement_id: string;
  requirement_version_id: string;
  requirement_version_no: number;
  diagnosis_status: string;
  goal: string;
  project_codes: string[];
  applicant_id: string;
  applicant_username: string | null;
  status: ReviewTaskStatus;
  withdraw_reason: string | null;
  closed_at: string | null;
  close_reason: string | null;
  superseded_by_version_id: string | null;
  created_at: string;
  can_withdraw: boolean;
  return_notices: ReturnNotice[];
  pause_reasons?: ReviewPauseReasonRecord[];
  items: ReviewItemRecord[];
};

export const reviewsApi = {
  list: (signal: AbortSignal) => request<ReviewTaskRecord[]>('/reviews', { signal }),
  submitOpinion: (
    accountId: string,
    taskId: string,
    itemId: string,
    body: {
      action: 'approve' | 'return_for_info' | 'reject';
      comments: string;
      asset_code?: string;
      entry_id?: string;
      missing_materials?: string[];
      required_conditions?: string[];
      evidence_basis?: string[];
    },
  ) =>
    send<ReviewTaskRecord>(
      `/reviews/${encodeURIComponent(taskId)}/items/${encodeURIComponent(itemId)}/opinion`,
      body,
      { accountId },
    ),
  reassign: (
    accountId: string,
    taskId: string,
    itemId: string,
    body: { assignee_id: string; reason: string },
  ) =>
    send<ReviewTaskRecord>(
      `/reviews/${encodeURIComponent(taskId)}/items/${encodeURIComponent(itemId)}/reassign`,
      body,
      { accountId },
    ),
  withdraw: (accountId: string, taskId: string, reason: string) =>
    send<ReviewTaskRecord>(`/reviews/${encodeURIComponent(taskId)}/withdraw`, { reason }, { accountId }),
};
