import { Alert, Button, Input, InputNumber, Select, Space, Tag } from 'antd';
import { useState } from 'react';
import { api, errorMessage, request, send } from './api';
import { useResource } from './resources';
import { LoadFailure, Loading, PageHeading } from './ui';

const base = '/admin/knowledge/source-rules';
const authorities = {
  capability: '已审核的系统能力说明', catalog: '已发布的数据目录',
  policy: '有效制度或权限规则', other: '其他来源',
} as const;
const authorityOptions = Object.entries(authorities).map(([value, label]) => ({ value, label }));
const topics = { capability: '系统能力', field: '字段口径', access: '访问权限' } as const;
const states = { confirmed: '已确认', conflict: '证据冲突', needs_verification: '待核实', no_result: '无可用来源' } as const;
const projectTypeOptions = [
  { value: 'research', label: '研发项目' },
  { value: 'production', label: '生产项目' },
  { value: 'handoff', label: '交接项目' },
];
const regionOptions = [
  { value: 'CN', label: '中国区' },
  { value: 'overseas', label: '海外' },
];
const code = /^[a-z0-9][a-z0-9_.-]{0,79}$/;

type Authority = keyof typeof authorities;
type ProjectType = 'research' | 'production' | 'handoff';
type RegionCode = 'CN' | 'overseas';
type Fields = {
  topic: string;
  fact_keys: string[];
  project_codes: string[];
  project_types: ProjectType[];
  regions: RegionCode[];
  exclude_project_codes: string[];
  exclude_project_types: ProjectType[];
  exclude_regions: RegionCode[];
  priority: number;
  order: Authority[];
  reason: string;
  valid_from: string;
  valid_until: string | null;
  replaces: string | null;
};
type Sample = { project_code: string; fact_key: string; system_code: string; as_of: string };
type UnverifiedClaim = {
  status_label: string;
  presentation: string;
  document_version: number | null;
  filename: string | null;
  verification_basis: string;
  verifier_label: string;
  guardrails: string;
  location: { region_id?: string; read_url?: string };
};
type Decision = {
  state: keyof typeof states; reason: string; verification_target: string | null;
  unverified_claim?: UnverifiedClaim | null;
  adopted: { id: string }[];
  considered: {
    id: string; source_kind: Authority | 'historical_report'; value: string; project_code: string;
    system_code: string | null; valid_from: string; valid_until: string | null;
    citation: { read_url?: string; version_no?: number };
  }[];
};
type ConflictItem = {
  topic?: string;
  rule_id: string | null;
  rule_version: number | null;
  overlap_scope_label?: string;
  project_codes: string[];
  global: boolean;
  valid_from: string;
  valid_until: string | null;
  example: { project_code: string | null; as_of: string; region?: string | null; project_type?: string | null } | null;
};
type Trial = {
  samples: { sample: Sample; in_scope?: boolean; before: Decision; after: Decision }[];
  conflicts: ConflictItem[];
};
type Rule = Fields & {
  id: string;
  version_no: number;
  revision: number;
  published_by: string | null;
  published_by_username?: string | null;
  published_at: string | null;
  trial: Trial | null;
};

const getRules = (signal: AbortSignal) => request<Rule[]>(base, { signal });
const topicName = (topic: string) => topics[topic as keyof typeof topics] ?? topic;

function initialFields(rule?: Rule): Fields {
  if (!rule) {
    return {
      topic: 'access',
      fact_keys: [],
      project_codes: [],
      project_types: [],
      regions: [],
      exclude_project_codes: [],
      exclude_project_types: [],
      exclude_regions: [],
      priority: 10,
      order: ['policy'],
      reason: '',
      valid_from: '',
      valid_until: null,
      replaces: null,
    };
  }
  return {
    topic: rule.topic,
    fact_keys: rule.fact_keys ?? [],
    project_codes: rule.project_codes ?? [],
    project_types: rule.project_types ?? [],
    regions: rule.regions ?? [],
    exclude_project_codes: rule.exclude_project_codes ?? [],
    exclude_project_types: rule.exclude_project_types ?? [],
    exclude_regions: rule.exclude_regions ?? [],
    priority: rule.priority,
    order: rule.order,
    reason: rule.reason,
    valid_from: rule.valid_from,
    valid_until: rule.valid_until,
    replaces: rule.replaces,
  };
}

export function SourceRulesPage({ accountId }: { accountId: string }) {
  const rules = useResource(getRules);
  const projects = useResource(api.projects);
  const [selected, select] = useState<Rule>();
  const loadError = rules.error ?? projects.error;
  return <>
    <PageHeading title="来源规则" description="按业务事项、项目维度与生效期间设定来源优先顺序。试运行核对范围内外差异且无重叠冲突后方可发布。" />
    {loadError && <LoadFailure error={loadError} onRetry={() => { rules.refresh(); projects.refresh(); }} />}
    {!loadError && (!rules.data || !projects.data) && <Loading />}
    {rules.data && projects.data && <>
      <section className="surface knowledge-panel">
        <label>规则版本
          <Select allowClear placeholder="新建规则" value={selected?.id}
            options={rules.data.map((rule) => ({ value: rule.id, label: `${topicName(rule.topic)} · v${rule.version_no} · ${rule.published_at ? '已发布' : '草稿'}` }))}
            onChange={(id) => select(rules.data?.find((rule) => rule.id === id))} />
        </label>
      </section>
      <RuleEditor key={`${selected?.id ?? 'new'}:${selected?.revision ?? 0}`} initialRule={selected} accountId={accountId}
        published={rules.data.filter((rule) => rule.published_at)} projectOptions={projects.data.map((project) => ({ value: project.code, label: project.name }))}
        onUpdate={(rule) => { select(rule); rules.refresh(); }} />
    </>}
  </>;
}

function RuleEditor({ initialRule, accountId, published, projectOptions, onUpdate }: {
  initialRule?: Rule; accountId: string; published: Rule[];
  projectOptions: { value: string; label: string }[]; onUpdate: (rule: Rule) => void;
}) {
  const [rule, setRule] = useState(initialRule);
  const [fields, setFields] = useState(initialFields(initialRule));
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [samples, setSamples] = useState<Sample[]>([]);
  const [samplesChanged, setSamplesChanged] = useState(false);
  const locked = Boolean(rule?.published_at);
  const emptySample = () => ({ project_code: projectOptions[0]?.value ?? '', fact_key: fields.fact_keys[0] ?? '', system_code: '', as_of: fields.valid_from });

  function update(partial: Partial<Fields>) {
    setFields({ ...fields, ...partial });
    setDirty(true);
  }

  function updateSamples(next: Sample[]) {
    setSamples(next);
    setSamplesChanged(true);
  }

  async function perform(action: 'save' | 'trial' | 'publish') {
    setBusy(true);
    setError('');
    try {
      if (action === 'save') {
        const saved = await send<Rule>(rule ? `${base}/${rule.id}` : base, {
          ...fields, ...(rule ? { revision: rule.revision } : {}),
        }, { accountId, method: rule ? 'PATCH' : 'POST' });
        onUpdate(saved);
      } else if (rule) {
        const result = await send<Rule>(`${base}/${rule.id}/${action}`, {
          revision: rule.revision,
          ...(action === 'trial' ? { samples: samples.map((sample) => ({ ...sample, system_code: sample.system_code || null, topic: fields.topic })) } : {}),
        }, { accountId });
        setRule(result);
        if (action === 'trial') setSamplesChanged(false);
        if (action === 'publish') onUpdate(result);
      }
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  const valid = code.test(fields.topic) && Boolean(fields.reason.trim() && fields.valid_from && fields.order.length)
    && (!fields.valid_until || fields.valid_until >= fields.valid_from);
  const canTrial = samples.length > 0 && samples.every((sample) =>
    projectOptions.some(({ value }) => value === sample.project_code) && code.test(sample.fact_key) && Boolean(sample.as_of));

  return <section className="surface knowledge-panel">
    <div className="intake-actions">
      <h2>{rule ? `${topicName(rule.topic)} · v${rule.version_no}` : '新建规则'}</h2>
      {rule?.published_at && <Tag color="success">已发布</Tag>}
    </div>
    {rule?.published_at && (
      <div className="muted">
        发布人：{rule.published_by_username ?? rule.published_by} · 发布时间：{rule.published_at} · 变更理由：{rule.reason}
      </div>
    )}
    {error && <Alert type="error" showIcon title={error} />}
    <div className="source-rule-fields">
      <label>事项编号
        <Input disabled={busy || Boolean(rule)} value={fields.topic} maxLength={80}
          placeholder="capability、field、access 或自定义事项" onChange={(event) => update({ topic: event.target.value, replaces: null })} />
      </label>
      <label>限定事实键（可选，逗号分隔）
        <Input disabled={busy || locked} value={fields.fact_keys.join(',')}
          placeholder="留空适用于该事项全部事实" onChange={(event) => update({ fact_keys: event.target.value.split(',').map((s) => s.trim()).filter(Boolean) })} />
      </label>
      <label>适用项目
        <Select mode="multiple" disabled={busy || locked} placeholder="留空适用于所有项目" options={projectOptions}
          value={fields.project_codes} onChange={(project_codes) => update({ project_codes })} />
      </label>
      <label>适用项目类型
        <Select mode="multiple" disabled={busy || locked} placeholder="留空适用于全部类型" options={projectTypeOptions}
          value={fields.project_types} onChange={(project_types) => update({ project_types })} />
      </label>
      <label>适用区域
        <Select mode="multiple" disabled={busy || locked} placeholder="留空适用于全部区域" options={regionOptions}
          value={fields.regions} onChange={(regions) => update({ regions })} />
      </label>
      <label>排除项目类型（用于划清交集）
        <Select mode="multiple" disabled={busy || locked} placeholder="不排除" options={projectTypeOptions}
          value={fields.exclude_project_types} onChange={(exclude_project_types) => update({ exclude_project_types })} />
      </label>
      <label>排除区域（用于划清交集）
        <Select mode="multiple" disabled={busy || locked} placeholder="不排除" options={regionOptions}
          value={fields.exclude_regions} onChange={(exclude_regions) => update({ exclude_regions })} />
      </label>
      <label>优先级（1 最高）
        <InputNumber disabled={busy || locked} min={1} max={100} precision={0} value={fields.priority}
          onChange={(priority) => { if (priority !== null) update({ priority }); }} />
      </label>
      <label>生效日期
        <Input type="date" disabled={busy || locked} value={fields.valid_from} onChange={(event) => update({ valid_from: event.target.value })} />
      </label>
      <label>截止日期（可选）
        <Input type="date" disabled={busy || locked} value={fields.valid_until ?? ''} onChange={(event) => update({ valid_until: event.target.value || null })} />
      </label>
      <label>替代的已发布规则（可选）
        <Select allowClear disabled={busy || locked} value={fields.replaces ?? undefined}
          options={published.filter((item) => item.topic === fields.topic).map((item) => ({ value: item.id, label: `v${item.version_no} · ${item.project_codes.join('、') || '全部项目'}` }))}
          onChange={(replaces) => update({ replaces: replaces ?? null })} />
      </label>
    </div>
    <label>来源优先顺序（按选择先后）
      <Select mode="multiple" disabled={busy || locked} value={fields.order} options={authorityOptions}
        onChange={(order: Authority[]) => update({ order })} />
    </label>
    <label>变更原因
      <Input.TextArea disabled={busy || locked} value={fields.reason} maxLength={500} onChange={(event) => update({ reason: event.target.value })} />
    </label>
    {!locked && <Space wrap>
      <Button type={rule ? 'default' : 'primary'} disabled={busy || !valid || Boolean(rule && !dirty)}
        onClick={() => void perform('save')}>保存草稿</Button>
      {rule && !dirty && <Button disabled={busy || samples.length >= 20 || !projectOptions.length}
        onClick={() => updateSamples([...samples, emptySample()])}>添加试运行样例</Button>}
    </Space>}
    {rule && !dirty && !locked && samples.map((sample, index) => {
      function change(partial: Partial<Sample>) {
        updateSamples(samples.map((item, position) => position === index ? { ...item, ...partial } : item));
      }
      return <fieldset className="source-rule-fields" key={index} disabled={busy}>
        <legend>样例 {index + 1}（可含范围外或排除交集对照）</legend>
        <label>项目<Select disabled={busy} options={projectOptions} value={sample.project_code} onChange={(project_code) => change({ project_code })} /></label>
        <label>事实编号<Input value={sample.fact_key} maxLength={80} onChange={(event) => change({ fact_key: event.target.value })} /></label>
        <label>系统编号（可选）<Input value={sample.system_code} maxLength={80} onChange={(event) => change({ system_code: event.target.value })} /></label>
        <label>核对日期<Input type="date" value={sample.as_of} onChange={(event) => change({ as_of: event.target.value })} /></label>
        <Button disabled={busy} onClick={() => updateSamples(samples.filter((_, position) => position !== index))}>移除样例</Button>
      </fieldset>;
    })}
    {rule && !dirty && !locked && <Space wrap>
      <Button disabled={busy || !canTrial} onClick={() => void perform('trial')}>试运行</Button>
      <Button type="primary" disabled={busy || samplesChanged || !rule.trial || Boolean(rule.trial.conflicts.length)}
        onClick={() => void perform('publish')}>确认差异并发布</Button>
    </Space>}
    {!dirty && !samplesChanged && rule?.trial && <TrialResult trial={rule.trial} />}
  </section>;
}

function TrialResult({ trial }: { trial: Trial }) {
  return <div className="source-trial">
    <h3>试运行结果</h3>
    {trial.conflicts.length > 0 && <Alert type="error" showIcon title="存在未解决的重叠冲突，暂不能发布"
      description={<ul>{trial.conflicts.map((item, index) => <li key={item.rule_id ?? index}>
        {item.rule_version === null ? '受限规则' : `已发布规则 v${item.rule_version}`}
        {item.topic && `（事项：${topicName(item.topic)}）`}
        {' · '}冲突范围：{item.overlap_scope_label ?? (item.global ? '全部项目' : item.project_codes.join('、') || '受限项目')}
        {' · '}重叠期间：{item.valid_from} 至 {item.valid_until ?? '长期'}
        {item.example && <> · 触发样例：{item.example.project_code ?? '按属性匹配'} / {item.example.as_of}</>}
      </li>)}</ul>} />}
    {trial.samples.map(({ sample, in_scope, before, after }, index) => <details key={index} open>
      <summary>
        {sample.project_code} / {sample.fact_key} / {sample.as_of} · {states[before.state]} → {states[after.state]}
        {' '}
        {in_scope === false ? <Tag>范围外对照</Tag> : <Tag color="blue">范围内</Tag>}
      </summary>
      <div className="source-rule-diff">
        <DecisionView title="当前规则" decision={before} />
        <DecisionView title="草稿规则" decision={after} />
      </div>
    </details>)}
  </div>;
}

function DecisionView({ title, decision }: { title: string; decision: Decision }) {
  return <div>
    <h4>{title} <Tag>{states[decision.state]}</Tag></h4>
    <p>{decision.reason}</p>
    {decision.unverified_claim && (
      <Alert type="warning" showIcon title={`${decision.unverified_claim.status_label} · ${decision.unverified_claim.presentation}`}
        description={`${decision.unverified_claim.verification_basis}（${decision.unverified_claim.verifier_label}）。${decision.unverified_claim.guardrails}`} />
    )}
    {decision.verification_target && <p>核实途径：{decision.verification_target}</p>}
    {decision.considered.length > 0 && <ul>{decision.considered.map((item) => <li key={item.id}>
      {decision.adopted.some(({ id }) => id === item.id) ? '采用' : '供核实'} · {item.source_kind === 'historical_report' ? '历史报告' : authorities[item.source_kind]} · {item.project_code}
      {item.system_code && ` / ${item.system_code}`} · {item.valid_from} 至 {item.valid_until ?? '长期'}
      <blockquote>{item.value}</blockquote>
      {item.citation.read_url && <a href={item.citation.read_url}>查看原文{item.citation.version_no && ` v${item.citation.version_no}`}</a>}
    </li>)}</ul>}
  </div>;
}
