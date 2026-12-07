import { request, send } from './api';

export type MappingRelation = 'unchanged' | 'substantive_change' | 'needs_review';

export type ClauseMappingEntryInput = {
  old_region_id: string;
  new_region_ids: string[];
  relation: MappingRelation;
  dependency_changed: boolean;
  change_summary: string;
};

export type ClauseMappingEntryView = ClauseMappingEntryInput & {
  old_excerpt?: string;
  old_dependencies?: string[];
  new_excerpts?: { region_id: string; excerpt: string }[];
};

export type MappingImpactSummary = {
  impact_id: string;
  report_version_id: string | null;
  review_task_id: string | null;
  verdict: 'needs_rediagnosis' | 'preserved' | 'needs_check' | string;
  changed_regions: string[];
  uncertain_regions: string[];
  summary: string;
  auto_resumed?: boolean;
  created_at?: string;
};

export type ClauseMappingRevisionRecord = {
  id: string;
  old_version_id: string;
  new_version_id: string;
  revision_no: number;
  status: 'draft' | 'confirmed';
  entries: ClauseMappingEntryView[];
  reason: string;
  previous_revision_id: string | null;
  created_by: string;
  confirmed_by: string | null;
  confirmed_at: string | null;
  created_at: string;
  impacts?: MappingImpactSummary[];
};

const base = '/admin/knowledge/clause-mappings';

export const clauseMappingApi = {
  list: (oldVersionId: string, newVersionId: string, signal: AbortSignal) =>
    request<ClauseMappingRevisionRecord[]>(
      `${base}?${new URLSearchParams({ old_version_id: oldVersionId, new_version_id: newVersionId })}`,
      { signal },
    ),
  propose: (accountId: string, oldVersionId: string, newVersionId: string) =>
    send<ClauseMappingRevisionRecord>(
      `${base}/propose`,
      { old_version_id: oldVersionId, new_version_id: newVersionId },
      { accountId },
    ),
  confirm: (
    accountId: string,
    mappingId: string,
    entries: ClauseMappingEntryInput[],
    reason: string,
  ) =>
    send<ClauseMappingRevisionRecord>(
      `${base}/${encodeURIComponent(mappingId)}/confirm`,
      { entries, reason },
      { accountId },
    ),
  revise: (
    accountId: string,
    oldVersionId: string,
    newVersionId: string,
    entries: ClauseMappingEntryInput[],
    reason: string,
  ) =>
    send<ClauseMappingRevisionRecord>(
      `${base}/revise`,
      { old_version_id: oldVersionId, new_version_id: newVersionId, entries, reason },
      { accountId },
    ),
};
