import { Alert, Button, Input, Select, Space, Tabs, Tag } from 'antd';
import { useCallback, useState } from 'react';
import { api, errorMessage } from './api';
import { governanceApi } from './governance-api';
import type {
  GovernanceAccess,
  GovernanceRuleRecord,
  RiskLevel,
  RuleType,
} from './governance-api';
import { useResource } from './resources';
import { LoadFailure, Loading, PageHeading } from './ui';

const statusLabels: Record<GovernanceRuleRecord['status'], string> = {
  draft: '草稿',
  trial_passed: '试运行通过',
  published: '已发布',
  superseded: '已替代',
};
const statusColors: Record<GovernanceRuleRecord['status'], string> = {
  draft: 'default',
  trial_passed: 'processing',
  published: 'success',
  superseded: 'warning',
};

const riskKindOptions = [
  { value: 'cross_boundary_identifiability', label: '跨边界可识别性分级（中/高/待判定）' },
  { value: 'fact_match', label: '结构化事实匹配定级' },
  { value: 'quality_operation_risk', label: '质量数据操作合规风险' },
];
const reviewKindOptions = [
  { value: 'architecture_change_or_gap', label: 'IT 架构审核（改造/组合/新建/关键能力证据不足）' },
  { value: 'security_scope_check', label: '安全合规审核（跨项目/跨客户超范围或依据不足）' },
  { value: 'dq_required_impact', label: '数据负责人审核（质量异常影响必需项或影响未知）' },
  { value: 'asset_usage_condition', label: '数据负责人审核（资产使用条件确认）' },
  { value: 'uncovered_or_insufficient_manual', label: '人工分诊（证据不足或规则未覆盖）' },
];
const severityOptions: { value: RiskLevel; label: string }[] = [
  { value: 'high', label: '高风险' },
  { value: 'medium', label: '中风险' },
  { value: 'low', label: '低风险' },
];
const boundaryOptions = [
  { value: 'any', label: '跨客户与同客户跨项目' },
  { value: 'cross_customer', label: '仅跨客户' },
  { value: 'cross_project', label: '仅同客户跨项目' },
];
const qualityOpOptions = [
  { value: 'read_summary', label: '读取摘要' },
  { value: 'copy_detail', label: '复制明细' },
  { value: 'write_back', label: '写回原记录' },
  { value: 'replace', label: '替代原记录' },
  { value: 'other', label: '其他' },
];

const codePattern = /^[a-z0-9][a-z0-9_.-]{0,79}$/;

function defaultConfig(ruleType: RuleType, kind: string): Record<string, unknown> {
  if (ruleType === 'risk') {
    if (kind === 'cross_boundary_identifiability') {
      return {
        kind,
        boundary: 'any',
        mitigation: '收窄查看范围或补齐筛选、下钻及可结合信息核验依据，并由安全合规审核人复核。',
        reason: '',
      };
    }
    if (kind === 'quality_operation_risk') {
      return {
        kind,
        severity: 'high',
        quality_operations: ['write_back', 'replace'],
        mitigation: '质量数据写回或替代原记录须先确认权威记录系统与合规边界。',
        reason: '',
      };
    }
    return {
      kind: 'fact_match',
      severity: 'medium',
      fact_key: '',
      trigger_values: ['yes'],
      required_evidence_keys: [],
      mitigation: '核实触发条件并落实合规控制措施。',
      reason: '',
    };
  }
  if (kind === 'security_scope_check') {
    return {
      kind,
      target_role: 'security_reviewer',
      trigger_on_authorization_exceeded: true,
      trigger_on_authorization_missing: true,
      reason: '',
    };
  }
  if (kind === 'dq_required_impact') {
    return {
      kind,
      target_role: 'data_owner',
      trigger_on_dq_required: true,
      trigger_on_dq_unknown: true,
      reason: '',
    };
  }
  if (kind === 'asset_usage_condition') {
    return {
      kind,
      target_role: 'data_owner',
      usage_operations: ['copy_detail', 'write_back', 'replace'],
      reason: '',
    };
  }
  if (kind === 'uncovered_or_insufficient_manual') {
    return { kind, target_role: 'security_reviewer', reason: '' };
  }
  return {
    kind: 'architecture_change_or_gap',
    target_role: 'architecture_reviewer',
    trigger_modes: ['adapt', 'combine', 'build'],
    trigger_on_missing_capability_evidence: true,
    reason: '',
  };
}

function defaultTrialSample(ruleType: RuleType, kind: string, factKey: string, validFrom: string): string {
  const asOf = validFrom || '2026-12-07';
  if (ruleType === 'risk') {
    if (kind === 'cross_boundary_identifiability') {
      return JSON.stringify([
        {
          name: '越权且可识别单个客户',
          facts: {
            project_codes: ['rd1'],
            as_of: asOf,
            boundary_exposures: [{
              scope_kind: 'cross_customer',
              audience: '客户甲项目经理',
              authorized_scope: '仅限项目甲',
              proposed_exposure: '跨客户整体准时交付率看板（筛选后剩单一客户项目）',
              authorization_status: 'exceeds_authorization',
              summary_only_label: true,
              can_identify_individual: true,
            }],
          },
          expected_overall_level: 'high',
        },
      ], null, 2);
    }
    return JSON.stringify([
      {
        name: '事实未命中对照',
        facts: {
          project_codes: ['rd1'],
          as_of: asOf,
          risk_facts: [{ fact_key: factKey || 'sample_fact', value: 'no', checked: true, evidence_sufficient: true }],
        },
        expected_triggered: false,
      },
    ], null, 2);
  }
  if (kind === 'architecture_change_or_gap') {
    return JSON.stringify([
      {
        name: '新增接口触发架构审核',
        facts: {
          project_codes: ['rd1'],
          as_of: asOf,
          solution_change: { delivery_mode: 'adapt', required_conditions: [] },
        },
        expected_triggered: true,
      },
    ], null, 2);
  }
  return JSON.stringify([
    {
      name: '审核触发对照样本',
      facts: {
        project_codes: ['rd1'],
        as_of: asOf,
      },
    },
  ], null, 2);
}

export function RiskReviewRulesPage({
  accountId,
  access,
}: {
  accountId: string;
  access: GovernanceAccess;
}) {
  const availableTypes: RuleType[] = [
    ...(access.publish_risk_rules ? (['risk'] as const) : []),
    ...(access.publish_review_rules ? (['review'] as const) : []),
  ];
  const [activeType, setActiveType] = useState<RuleType>(availableTypes[0] ?? 'risk');

  return <>
    <PageHeading
      title="风险与审核规则"
      description="风险定级规则与审核触发规则分开管理。规则经校验与试运行通过后方可发布，所有诊断绑定所用规则版本。"
    />
    <Tabs
      activeKey={activeType}
      onChange={(key) => setActiveType(key as RuleType)}
      items={availableTypes.map((ruleType) => ({
        key: ruleType,
        label: ruleType === 'risk' ? '风险定级规则' : '审核触发规则',
        children: <RuleTypePanel key={ruleType} accountId={accountId} ruleType={ruleType} />,
      }))}
    />
  </>;
}

function RuleTypePanel({ accountId, ruleType }: { accountId: string; ruleType: RuleType }) {
  const loadRules = useCallback(
    (signal: AbortSignal) => governanceApi.list(ruleType, signal),
    [ruleType],
  );
  const rules = useResource(loadRules);
  const projects = useResource(api.projects);
  const [selectedId, setSelectedId] = useState<string>();
  const selected = rules.data?.find((item) => item.id === selectedId);
  const loadError = rules.error ?? projects.error;

  return <>
    {loadError && (
      <LoadFailure error={loadError} onRetry={() => { rules.refresh(); projects.refresh(); }} />
    )}
    {!loadError && (!rules.data || !projects.data) && <Loading />}
    {rules.data && projects.data && <>
      <section className="surface knowledge-panel">
        <label>规则版本
          <Select
            allowClear
            placeholder="新建规则草稿"
            value={selected?.id}
            options={rules.data.map((rule) => ({
              value: rule.id,
              label: `${rule.rule_code} · ${rule.name} · v${rule.version_no} · ${statusLabels[rule.status]}`,
            }))}
            onChange={(id) => setSelectedId(id)}
          />
        </label>
      </section>
      <RuleEditor
        key={`${ruleType}:${selected?.id ?? 'new'}:${selected?.revision ?? 0}`}
        accountId={accountId}
        ruleType={ruleType}
        initialRule={selected}
        projectOptions={projects.data.map((p) => ({ value: p.code, label: p.name }))}
        onSaved={(saved) => {
          setSelectedId(saved.id);
          rules.refresh();
        }}
      />
    </>}
  </>;
}

function RuleEditor({
  accountId,
  ruleType,
  initialRule,
  projectOptions,
  onSaved,
}: {
  accountId: string;
  ruleType: RuleType;
  initialRule?: GovernanceRuleRecord;
  projectOptions: { value: string; label: string }[];
  onSaved: (rule: GovernanceRuleRecord) => void;
}) {
  const [rule, setRule] = useState(initialRule);
  const [ruleCode, setRuleCode] = useState(initialRule?.rule_code ?? '');
  const [name, setName] = useState(initialRule?.name ?? '');
  const [validFrom, setValidFrom] = useState(initialRule?.scope.valid_from ?? '2026-01-01');
  const [validUntil, setValidUntil] = useState(initialRule?.scope.valid_until ?? '');
  const [projectCodes, setProjectCodes] = useState<string[]>(initialRule?.scope.project_codes ?? []);
  const initialKind = String(
    initialRule?.config.kind ?? (ruleType === 'risk' ? 'fact_match' : 'architecture_change_or_gap'),
  );
  const [config, setConfig] = useState<Record<string, unknown>>(
    initialRule?.config ?? defaultConfig(ruleType, initialKind),
  );
  const [samplesJson, setSamplesJson] = useState(() =>
    defaultTrialSample(ruleType, initialKind, String(config.fact_key ?? ''), validFrom),
  );
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const locked = Boolean(rule && (rule.status === 'published' || rule.status === 'superseded'));
  const kind = String(config.kind ?? initialKind);

  function updateConfig(patch: Record<string, unknown>) {
    setConfig((prev) => ({ ...prev, ...patch }));
  }

  async function saveDraft() {
    setBusy(true);
    setError('');
    try {
      const scope = {
        project_codes: projectCodes,
        customer_codes: [],
        valid_from: validFrom,
        valid_until: validUntil || null,
      };
      const saved = rule
        ? await governanceApi.edit(accountId, ruleType, rule.id, {
            revision: rule.revision,
            name,
            scope,
            config,
            replaces: rule.replaces,
          })
        : await governanceApi.create(accountId, ruleType, {
            rule_code: ruleCode,
            name,
            scope,
            config,
          });
      setRule(saved);
      onSaved(saved);
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  async function runTrial() {
    if (!rule) return;
    setBusy(true);
    setError('');
    try {
      const samples = JSON.parse(samplesJson) as unknown[];
      const updated = await governanceApi.trialRun(accountId, ruleType, rule.id, {
        revision: rule.revision,
        samples,
      });
      setRule(updated);
      onSaved(updated);
    } catch (cause) {
      setError(cause instanceof SyntaxError ? '试运行样本 JSON 格式不正确' : errorMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  async function publish() {
    if (!rule || !rule.trial_run_id) return;
    setBusy(true);
    setError('');
    try {
      const published = await governanceApi.publish(accountId, ruleType, rule.id, {
        revision: rule.revision,
        trial_run_id: rule.trial_run_id,
      });
      setRule(published);
      onSaved(published);
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  const canSave = codePattern.test(ruleCode) && Boolean(name.trim() && validFrom && String(config.reason ?? '').trim());
  const canPublish = Boolean(rule && rule.status === 'trial_passed' && rule.trial_run_id);

  return <section className="surface knowledge-panel">
    <div className="intake-actions">
      <h2>{rule ? `${rule.rule_code} · v${rule.version_no}` : '新建规则草稿'}</h2>
      {rule && <Tag color={statusColors[rule.status]}>{statusLabels[rule.status]}</Tag>}
    </div>
    {error && <Alert type="error" showIcon title={error} />}
    <div className="source-rule-fields">
      <label>规则编号
        <Input
          disabled={busy || Boolean(rule)}
          value={ruleCode}
          maxLength={80}
          placeholder="例如 cross-boundary-risk"
          onChange={(e) => setRuleCode(e.target.value)}
        />
      </label>
      <label>规则名称
        <Input
          disabled={busy || locked}
          value={name}
          maxLength={200}
          onChange={(e) => setName(e.target.value)}
        />
      </label>
      <label>规则模板类型
        <Select
          disabled={busy || locked}
          value={kind}
          options={ruleType === 'risk' ? riskKindOptions : reviewKindOptions}
          onChange={(nextKind) => {
            const next = defaultConfig(ruleType, nextKind);
            setConfig(next);
            setSamplesJson(defaultTrialSample(ruleType, nextKind, '', validFrom));
          }}
        />
      </label>
      <label>适用项目
        <Select
          mode="multiple"
          disabled={busy || locked}
          placeholder="留空适用于所有项目"
          options={projectOptions}
          value={projectCodes}
          onChange={setProjectCodes}
        />
      </label>
      <label>生效日期
        <Input type="date" disabled={busy || locked} value={validFrom} onChange={(e) => setValidFrom(e.target.value)} />
      </label>
      <label>截止日期（可选）
        <Input type="date" disabled={busy || locked} value={validUntil} onChange={(e) => setValidUntil(e.target.value)} />
      </label>

      {ruleType === 'risk' && kind === 'cross_boundary_identifiability' && (
        <label>边界范围
          <Select
            disabled={busy || locked}
            value={String(config.boundary ?? 'any')}
            options={boundaryOptions}
            onChange={(boundary) => updateConfig({ boundary })}
          />
        </label>
      )}
      {ruleType === 'risk' && kind === 'fact_match' && <>
        <label>事实键（fact_key）
          <Input
            disabled={busy || locked}
            value={String(config.fact_key ?? '')}
            placeholder="例如 data_export_unapproved"
            onChange={(e) => updateConfig({ fact_key: e.target.value })}
          />
        </label>
        <label>触发值（逗号分隔）
          <Input
            disabled={busy || locked}
            value={Array.isArray(config.trigger_values) ? config.trigger_values.join(',') : ''}
            onChange={(e) =>
              updateConfig({
                trigger_values: e.target.value.split(',').map((s) => s.trim()).filter(Boolean),
              })
            }
          />
        </label>
        <label>风险等级
          <Select
            disabled={busy || locked}
            value={String(config.severity ?? 'medium')}
            options={severityOptions}
            onChange={(severity) => updateConfig({ severity })}
          />
        </label>
      </>}
      {ruleType === 'risk' && kind === 'quality_operation_risk' && <>
        <label>受控质量操作
          <Select
            mode="multiple"
            disabled={busy || locked}
            value={Array.isArray(config.quality_operations) ? (config.quality_operations as string[]) : []}
            options={qualityOpOptions}
            onChange={(quality_operations) => updateConfig({ quality_operations })}
          />
        </label>
        <label>风险等级
          <Select
            disabled={busy || locked}
            value={String(config.severity ?? 'high')}
            options={severityOptions}
            onChange={(severity) => updateConfig({ severity })}
          />
        </label>
      </>}
      {ruleType === 'risk' && (
        <label>处理建议
          <Input.TextArea
            rows={2}
            disabled={busy || locked}
            value={String(config.mitigation ?? '')}
            onChange={(e) => updateConfig({ mitigation: e.target.value })}
          />
        </label>
      )}
      <label>变更与发布理由
        <Input.TextArea
          rows={2}
          disabled={busy || locked}
          value={String(config.reason ?? '')}
          onChange={(e) => updateConfig({ reason: e.target.value })}
        />
      </label>
    </div>

    {!locked && (
      <Space>
        <Button type="primary" disabled={!canSave || busy} loading={busy} onClick={() => void saveDraft()}>
          保存草稿
        </Button>
      </Space>
    )}

    {rule && !locked && (
      <div className="knowledge-panel">
        <h3>试运行与发布</h3>
        <label>试运行样本（结构化 JSON 数组）
          <Input.TextArea
            rows={8}
            disabled={busy}
            value={samplesJson}
            onChange={(e) => setSamplesJson(e.target.value)}
          />
        </label>
        <Space>
          <Button disabled={busy} loading={busy} onClick={() => void runTrial()}>
            运行试运行
          </Button>
          <Button type="primary" disabled={!canPublish || busy} loading={busy} onClick={() => void publish()}>
            发布正式版本
          </Button>
        </Space>
      </div>
    )}

    {rule?.latest_trial && (
      <div className="knowledge-panel">
        <h3>最近试运行结果</h3>
        <Tag color={rule.latest_trial.passed ? 'success' : 'error'}>
          {rule.latest_trial.passed ? '试运行全部通过' : '试运行存在不符项'}
        </Tag>
        <ul className="fit-citations">
          {rule.latest_trial.results.map((item, idx) => (
            <li key={`${item.name}-${idx}`}>
              <strong>{item.name}</strong>
              <Tag color={item.passed ? 'success' : 'error'}>{item.passed ? '通过' : '未通过'}</Tag>
              <div>
                变更前：{item.before.risk.overall_status}（{item.before.risk.overall_level ?? '无等级'}）
                → 变更后：{item.after.risk.overall_status}（{item.after.risk.overall_level ?? '无等级'}）
              </div>
              {item.mismatches.length > 0 && (
                <div className="muted">差异：{item.mismatches.join('；')}</div>
              )}
            </li>
          ))}
        </ul>
      </div>
    )}
  </section>;
}
