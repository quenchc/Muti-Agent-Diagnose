export type RuleConfig =
  | { kind: 'required'; field: string; condition_field: string | null; condition_values: string[]; placeholders: string[] }
  | { kind: 'unique'; keys: string[]; scope: string[] }
  | { kind: 'link'; keys: string[]; target_asset: string; target_keys: string[] }
  | { kind: 'state'; field: string; dictionary_version: 'sim-source-status-v1' };
export type RuleSnapshot = { version: string; project_codes: string[] };
export type Outcome = 'normal' | 'abnormal' | 'not_applicable';
export type RuleSample = { version: string; row_ref: string; expected: Outcome };
export type DraftData = { config: RuleConfig; description: string; snapshots: RuleSnapshot[]; samples: RuleSample[] };
export type RulesIndex = { asset: string; code: string; head: number };
type Summary = { applicable: number; verifiable: number; abnormal: number; rate_percent: number | null };
export type RuleTrial = {
  id: string;
  revision: number;
  approved: boolean;
  description_diff: { before: string; after: string } | null;
  snapshots: { version: string; current: Summary | null; proposed: Summary; changed_records: number }[];
  differences: { version: string; row_ref: string; before: string; after: string }[];
  missing_samples: Outcome[];
  matches: (RuleSample & { actual: string | null; match: boolean })[];
};
export type FieldReplacement = {
  side: 'source' | 'target'; old: string; suggested: string | null; candidates: string[];
  evidence: { source_ref: string; project_code: string; source_version: string; target_version: string }[];
  message: string | null;
};
export type RuleDetail = {
  draft: { revision: number; head: number; copied_from: number | null; data: DraftData } | null;
  history: { version: number; trial_id: string; released_at: string }[];
  differences: Record<string, { before: unknown; after: unknown }>;
  trial: RuleTrial | null;
  validation: string[];
  replacements: FieldReplacement[];
};
type Field = { code: string; label: string };
export type RuleOptions = { fields: Field[]; states: string[]; state_field: string | null; target_fields: Field[]; targets: string[]; missing_values: Record<string, string[]> };
export type RuleRelease = { version: number; data: DraftData; changes: { old: string; new: string; reason: string | null; document_version_id: string | null }[]; trial: RuleTrial | null };
