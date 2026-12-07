import { request } from './api';
import type { Audience } from './diagnosis-api';
import type { GovernanceEvaluation } from './governance-api';
import type { FitScope, SolutionFit } from './solution-fit';

export type ChapterKey =
  | 'diagnosis_summary'
  | 'confirmed_requirement'
  | 'solution_reuse'
  | 'data_assets'
  | 'risks_and_actions'
  | 'open_items_and_limitations'
  | 'next_steps_and_review'
  | 'evidence_and_versions';

export type ChapterStatus = 'populated' | 'no_result' | 'not_applicable' | 'incomplete';
export type BlockOrigin = 'ai_analysis' | 'gap' | 'human_review' | 'system_record';

export type ClauseRefEntry = {
  region_id: string;
  label: string;
  kind: string;
  read_url: string;
};

export type EvidenceEntry = {
  code: string;
  kind: 'knowledge_clause' | 'document' | 'asset' | 'quality_check' | 'data_batch';
  title: string;
  version_label: string;
  location_label: string;
  excerpt: string;
  status: 'verified' | 'needs_verification';
  document_id: string | null;
  version_id: string | null;
  version_no: number | null;
  region_id: string | null;
  start: number | null;
  end: number | null;
  headings: string[];
  pages: number[];
  read_url: string | null;
  references: ClauseRefEntry[];
  referenced_by: ChapterKey[];
  relation?: string | null;
  parent_evidence_code?: string | null;
};

export type ExportEligibility = {
  allowed: boolean;
  code: string | null;
  message: string | null;
  blocked_evidence_count: number;
  can_start_new_diagnosis: boolean;
  follow_up_intake_id: string | null;
};

export type ReportBlock = {
  origin: BlockOrigin;
  origin_label: string;
  title: string;
  summary: string;
  details: string[];
  evidence_codes: string[];
  metadata: Record<string, unknown>;
};

export type ReportSupplement = {
  key: 'quality_data_usage' | 'source_conflicts' | 'conceptual_design' | 'partial_statistics';
  title: string;
  chapter_key: ChapterKey;
  trigger_reason: string;
  blocks: ReportBlock[];
};

export type ReportChapter = {
  key: ChapterKey;
  order: number;
  title: string;
  status: ChapterStatus;
  status_label: string;
  empty_reason: string | null;
  blocks: ReportBlock[];
  supplements: ReportSupplement[];
};

export type HumanOpinionView = {
  id: string;
  role: string;
  role_label: string;
  asset_code: string | null;
  author_id: string;
  author_name: string;
  action: string;
  action_label: string;
  comments: string;
  missing_materials: string[];
  required_conditions: string[];
  evidence_basis: string[];
  created_at: string;
};

export type HumanReviewItemView = {
  id: string;
  role: string;
  role_label: string;
  assignee_id: string | null;
  assignee_name: string | null;
  project_codes: string[];
  status: string;
  unassigned_reason: string | null;
  reasons: string[];
  due_at: string | null;
  closed_at: string | null;
};

export type HumanReviewSummary = {
  task_id: string | null;
  status: string;
  status_label: string;
  closed_at: string | null;
  withdraw_reason: string | null;
  close_reason: string | null;
  items: HumanReviewItemView[];
  opinions: HumanOpinionView[];
  pause_reasons: {
    id: string;
    source_kind: string;
    reason_summary: string;
    active: boolean;
    resumed_at: string | null;
  }[];
};

export type BasisImpactEntry = {
  id: string;
  source_kind: 'governance_rule' | 'clause_mapping';
  rule_code: string | null;
  rule_version: number | null;
  mapping_revision_no: number | null;
  verdict: 'hit' | 'needs_verification' | 'excluded' | 'needs_rediagnosis' | 'needs_check' | 'preserved';
  summary: string;
  created_at: string;
};

export type BasisImpacts = {
  needs_rediagnosis: boolean;
  needs_check: boolean;
  original_review_status: string | null;
  original_review_closed_at: string | null;
  current: BasisImpactEntry[];
  history: BasisImpactEntry[];
};

export type SourceResolution = {
  topic: string;
  fact_key: string;
  project_code: string;
  state: 'confirmed' | 'conflict' | 'needs_verification' | 'no_result';
  reason: string;
  verification_target: string | null;
  unverified_claim?: {
    status_label: string;
    statement: string;
    presentation: string;
    document_version: number | null;
    filename: string | null;
    location: { region_id?: string; start?: number; end?: number; excerpt?: string; read_url?: string };
    applicable_scope: { project_code: string; system_code?: string | null; valid_from: string; valid_until?: string | null };
    verification_basis: string;
    verifier: string | null;
    verifier_label: string;
    guardrails: string;
  } | null;
  rule_versions: (string | { id: string; topic: string; version_no: number; reason: string; published_at?: string | null })[];
  adopted: { id: string; source_kind: string; value: string; citation: { filename?: string; version_no?: number; region_id?: string; read_url?: string } }[];
};

export type LookupGap = {
  label: string;
  number: string | null;
  scope: FitScope | null;
  candidate: string | null;
  expert: 'solutions' | 'compliance' | 'assets';
};

export type ClauseRef = { kind: 'clause'; version_id: string; region_id: string };

export type LookupFinding = {
  status: 'unknown' | 'partial' | 'conflict' | 'verified' | 'unsupported';
  value: string | null;
  source_count: number;
  evidence: (ClauseRef | { kind: 'asset' | 'quality_check' })[];
};

export type LookupSources = Record<string, { label: string; url: string }>;

export type TargetedLookup = {
  stop_reason: 'sufficient' | 'no_progress' | 'budget' | 'round_limit';
  history: {
    round: number;
    target: LookupGap;
    before: LookupFinding;
    after: LookupFinding;
    inspected?: ClauseRef[];
    change: 'fact_verified' | 'conflict_resolved' | 'candidate_excluded' | 'scope_narrowed' | 'independent_source' | null;
  }[];
  unresolved: LookupGap[];
  verified_policies?: { target: LookupGap; finding: LookupFinding }[];
  clarification: string | null;
};

export type WebReport = {
  id: string;
  report_id: string;
  report_code: string;
  version_no: number;
  latest_version_no: number;
  is_latest_version: boolean;
  requirement_id: string;
  requirement_version_id: string;
  requirement_version_no: number;
  project_codes: string[];
  data_batch_id: string | null;
  created_at: string;
  diagnosis_status: string;
  diagnosis_status_label: string;
  review_status: string;
  review_status_label: string;
  ai_completed_not_approved: boolean;
  status_separation_notice: string;
  human_review: HumanReviewSummary;
  basis_impacts: BasisImpacts;
  chapters: ReportChapter[];
  supplements: ReportSupplement[];
  evidence: EvidenceEntry[];
  content_fingerprint: string;
  export_eligibility?: ExportEligibility;
  pdf_url: string;
  summary: string | null;
  rows: { row: Audience; finding: string | null; can_redraft: boolean }[];
  solution_fit?: SolutionFit;
  targeted_lookup?: TargetedLookup;
  lookup_sources?: LookupSources;
  governance?: GovernanceEvaluation;
  source_resolutions?: SourceResolution[];
};

export function loadWebReport(path: string, signal?: AbortSignal) {
  return request<WebReport>(`${path}/web`, { signal });
}

export async function downloadReportPdf(
  pdfUrl: string,
  fallbackName: string,
): Promise<{
  exportedAt: string | null;
  fingerprint: string | null;
  cacheState: string | null;
}> {
  const response = await fetch(pdfUrl, { credentials: 'same-origin' });
  if (!response.ok) {
    let message = '导出 PDF 失败，请核对权限或稍后重试';
    try {
      const payload = (await response.json()) as { message?: string };
      if (payload?.message) message = payload.message;
    } catch {
      // ignore non-json error bodies
    }
    throw new Error(message);
  }
  const blob = await response.blob();
  const objectUrl = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = objectUrl;
  anchor.download = fallbackName;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(objectUrl);
  return {
    exportedAt: response.headers.get('X-Exported-At'),
    fingerprint: response.headers.get('X-Report-Fingerprint'),
    cacheState: response.headers.get('X-PDF-Cache'),
  };
}
