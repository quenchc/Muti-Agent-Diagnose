import { request, send } from './api';

export type GovernanceAccess = {
  publish_risk_rules: boolean;
  publish_review_rules: boolean;
};

export type RuleType = 'risk' | 'review';
export type RuleStatus = 'draft' | 'trial_passed' | 'published' | 'superseded';
export type RiskLevel = 'high' | 'medium' | 'low';
export type ReviewRole = 'architecture_reviewer' | 'data_owner' | 'security_reviewer';

export type RuleScope = {
  project_codes: string[];
  customer_codes: string[];
  valid_from: string;
  valid_until: string | null;
};

export type AuthorityRef = {
  document_name: string;
  issuing_authority?: string;
  official_source?: string;
  version: string;
  effective_info?: string;
  checked_on?: string | null;
  clause_ref?: string;
  applicability_conditions?: string[];
  pending_facts?: string[];
};

export type GovernanceRuleRecord = {
  id: string;
  rule_type: RuleType;
  rule_code: string;
  version_no: number;
  revision: number;
  status: RuleStatus;
  name: string;
  scope: RuleScope;
  config: Record<string, unknown>;
  replaces: string | null;
  superseded_by: string | null;
  trial_run_id: string | null;
  edited_by: string;
  published_by: string | null;
  published_at: string | null;
  latest_trial?: GovernanceRuleTrial;
};

export type GovernanceRuleTrial = {
  id: string;
  rule_id: string;
  rule_type: RuleType;
  revision: number;
  passed: boolean;
  created_at: string;
  results: {
    name: string;
    applies: boolean;
    passed: boolean;
    mismatches: string[];
    before: { risk: RiskAssessment; review: ReviewTriggerAssessment };
    after: { risk: RiskAssessment; review: ReviewTriggerAssessment };
  }[];
};

export type EvidenceRef = {
  evidence_no: string;
  label: string;
  version_id?: string | null;
  region_id?: string;
  clause_ref?: string;
  excerpt?: string;
  source_kind?: string;
};

export type RiskEvaluationItem = {
  rule_id: string | null;
  rule_code: string | null;
  rule_version: number | null;
  rule_name: string;
  status: 'hit' | 'no_risk' | 'pending' | 'incomplete';
  level: RiskLevel | null;
  pending_reason: string | null;
  trigger_condition: string;
  authorized_scope?: string | null;
  proposed_exposure?: string | null;
  exposure_disclaimer?: string | null;
  evidence_refs: EvidenceRef[];
  missing_evidence: string[];
  pending_conditions: string[];
  authority_ref?: AuthorityRef | null;
  mitigation: string;
  explanation: string;
};

export type RiskAssessment = {
  overall_status: 'no_risk_found' | 'assessed' | 'incomplete' | 'pending' | 'no_applicable_rules';
  overall_level: RiskLevel | null;
  assessment_complete: boolean;
  applicable_rule_count: number;
  checked_rule_count: number;
  zero_hit_summary: string | null;
  pending_count: number;
  incomplete_count: number;
  items: RiskEvaluationItem[];
};

export type DqAnomalyImpact = {
  asset: string;
  asset_version: string;
  rule_id: string;
  fields: string[];
  anomaly_count: number;
  anomaly_rate: number | null;
  project_codes: string[];
  impact: 'affects_required' | 'impact_unknown' | 'does_not_affect_required';
  matched_required_items: string[];
  unmapped_items: string[];
  triggers_data_owner: boolean;
  risk_level: null;
  explanation: string;
};

export type TriggeredReviewRole = {
  role: ReviewRole;
  role_label: string;
  asset_code: string | null;
  project_codes: string[];
  reasons: string[];
  evidence_refs: EvidenceRef[];
  gaps: string[];
  rule_refs: { rule_id: string; rule_code: string; version_no: number; name: string }[];
  assignment_status: 'suggested' | 'unassigned';
  suggested_assignee: {
    account_id: string;
    username: string;
    open_todo_count: number;
    source: 'asset_catalog_owner' | 'workload_balanced';
  } | null;
  unassigned_reason: string | null;
  candidates_checked: number;
};

export type ReviewTriggerAssessment = {
  review_required: boolean;
  review_status: 'not_triggered' | 'pending_assignment' | 'pending_review';
  permissions_unchanged_note: string;
  dq_impacts: DqAnomalyImpact[];
  evaluations: {
    rule_id: string;
    rule_code: string;
    rule_version: number;
    rule_name: string;
    target_role: ReviewRole | null;
    triggered: boolean;
    reason: string;
    gaps: string[];
  }[];
  triggered_roles: TriggeredReviewRole[];
  manual_triage_items: {
    reason: string;
    title: string;
    detail: string;
    rule_code: string | null;
    rule_version: number | null;
    missing_evidence: string[];
  }[];
};

export type GovernanceEvaluation = {
  risk: RiskAssessment;
  review: ReviewTriggerAssessment;
  evaluated_at: string;
  rule_versions_used: {
    rule_id: string;
    rule_type: RuleType;
    rule_code: string;
    version_no: number;
    name: string;
  }[];
};

const base = '/rules';

export const governanceApi = {
  access: (signal: AbortSignal) => request<GovernanceAccess>(`${base}/access`, { signal }),
  list: (ruleType: RuleType, signal: AbortSignal) =>
    request<GovernanceRuleRecord[]>(`${base}/${ruleType}`, { signal }),
  create: (accountId: string, ruleType: RuleType, body: object) =>
    send<GovernanceRuleRecord>(`${base}/${ruleType}`, body, { accountId }),
  edit: (accountId: string, ruleType: RuleType, id: string, body: object) =>
    send<GovernanceRuleRecord>(`${base}/${ruleType}/${encodeURIComponent(id)}`, body, {
      accountId,
      method: 'PATCH',
    }),
  trialRun: (accountId: string, ruleType: RuleType, id: string, body: object) =>
    send<GovernanceRuleRecord>(`${base}/${ruleType}/${encodeURIComponent(id)}/trial-run`, body, {
      accountId,
    }),
  publish: (accountId: string, ruleType: RuleType, id: string, body: { revision: number; trial_run_id: string }) =>
    send<GovernanceRuleRecord>(`${base}/${ruleType}/${encodeURIComponent(id)}/publish`, body, {
      accountId,
    }),
};
