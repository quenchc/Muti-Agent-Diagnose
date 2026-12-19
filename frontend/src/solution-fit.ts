export const fitDimensions = ['跨项目汇总', '研发任务', '生产批次', '质量记录', '权限隔离', '系统集成'] as const;
export type FitDimension = typeof fitDimensions[number];

export type FitStatus = 'supported' | 'partial' | 'unsupported' | 'unknown';
export type FitScope = { project_code: string; customer_code: string | null };
export type FitMetric = { amount: number; unit: 'seconds' | 'months' };
type Strength = { number: string; label: string; evidence: string[]; measures: Assessment[] };
type Assessment = { scope: FitScope; status: FitStatus; evidence: string[]; metric: FitMetric | null;
  source_count?: number; fact_status?: FitStatus | null; conflict?: boolean };
type Condition = { key: string; label: string; status: FitStatus; scopes: Assessment[] };
type Evidence = {
  document_id: string; version_no: number; filename: string; region_id: string; start: number; end: number;
};

export type SolutionFit = {
  dimensions: Record<string, { scope: 'included' | 'excluded' | 'unknown'; question: string | null;
    requirements: string[]; references: { number: string; dimension: string; reason: string }[] }>;
  rows: { number: string; text: string; priority: 'required' | 'negotiable'; dimension: string; min_sources?: 1 | 2;
    cells: Record<string, { status: FitStatus; conditions: Condition[] }> }[];
  candidates: Record<string, { direct_reuse: boolean; sources: string[]; strengths: Strength[] }>;
  evidence: Record<string, Evidence>;
  recommendations: { candidate: string; reason: string; required: string[]; advantages: Strength[]; technical_only?: boolean }[];
  pending_checks?: string[];
  gaps: { key: string; label: string; status: FitStatus; scopes: FitScope[];
    numbers: string[]; candidates: string[]; evidence: string[] }[];
  concepts: { kind: 'combine' | 'adapt' | 'build'; label: string; assumptions: string[];
    verifications: string[]; reviews: string[]; requirements: string[] }[];
  limitations: string[];
};
