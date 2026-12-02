import { Alert, Button, Input, Select, Tag } from 'antd';
import { useCallback, useState } from 'react';
import { api, errorMessage } from './api';
import type { Project } from './api';
import type { DraftData, FieldReplacement, Outcome, RuleConfig, RuleOptions, RuleTrial } from './quality-rule-types';
import { useResource } from './resources';
import { LoadFailure, Loading, PageHeading } from './ui';

const assets: Record<string, string> = { project: '企业项目', source_project_mapping: '源项目映射', milestone: '里程碑与交付', research_task: '研发任务', production_batch: '生产批次', quality_record: '质量状态', delivery_history: '交付变更历史' };
const kinds: Record<RuleConfig['kind'], string> = { required: '必填', unique: '唯一性', link: '关联', state: '来源状态' };
const outcomes: Record<string, string> = { normal: '通过', abnormal: '异常', not_applicable: '不适用', unverifiable: '无法核验', unknown_applicability: '适用性待核实', mapping_gap: '映射缺口' };
const optionsOf = (labels: Record<string, string>) => Object.entries(labels).map(([value, label]) => ({ value, label }));
const emptyDraft: DraftData = { config: { kind: 'required', field: '', condition_field: null, condition_values: [], placeholders: [] }, description: '', snapshots: [{ version: '', project_codes: [] }], samples: [] };

export function QualityRulesPage({ accountId }: { accountId: string }) {
  const index = useResource(api.qualityRules);
  const projects = useResource(api.projects);
  const [asset, setAsset] = useState('milestone');
  const [code, setCode] = useState('');
  const [selection, setSelection] = useState<{ asset: string; code: string }>();
  if (index.error) return <LoadFailure error={index.error} onRetry={index.refresh} />;
  if (projects.error) return <LoadFailure error={projects.error} onRetry={projects.refresh} />;
  if (!index.data || !projects.data) return <Loading />;
  return <>
    <PageHeading title="质量规则" description="在同一授权快照上核对草稿和现行版本，确认试运行结果后发布。" />
    <section className="surface quality-rule-panel" aria-label="选择规则">
      <div className="quality-rule-grid">
        <label>已有规则<Select placeholder="选择已登记规则" options={index.data.map((rule) => ({ value: `${rule.asset}/${rule.code}`, label: `${assets[rule.asset]} · ${rule.code}${rule.head ? ` · V${rule.head}` : ' · 草稿'}` }))}
          onChange={(value: string) => { const [nextAsset, nextCode] = value.split('/'); setAsset(nextAsset); setCode(nextCode); setSelection({ asset: nextAsset, code: nextCode }); }} /></label>
        <label>资产<Select value={asset} options={optionsOf(assets)} onChange={setAsset} /></label>
        <label>规则编号<Input value={code} placeholder="例如 delivery-date" onChange={(event) => setCode(event.target.value)} /></label>
        <Button disabled={!/^[A-Za-z0-9_-]{1,64}$/.test(code.trim())} onClick={() => setSelection({ asset, code: code.trim() })}>打开或起草</Button>
      </div>
    </section>
    {selection && <Editor key={`${selection.asset}/${selection.code}`} {...selection} accountId={accountId} projects={projects.data} refreshIndex={index.refresh} />}
  </>;
}

function Editor({ asset, code, accountId, projects, refreshIndex }: { asset: string; code: string; accountId: string; projects: Project[]; refreshIndex: () => void }) {
  const load = useCallback((signal: AbortSignal) => api.qualityRule(asset, code, signal), [asset, code]);
  const { data, error, refresh } = useResource(load);
  const [buffer, setBuffer] = useState<DraftData>();
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const [history, setHistory] = useState<number>();
  const [archive, setArchive] = useState<number>();
  const form = buffer ?? data?.draft?.data ?? emptyDraft;
  const revision = data?.draft?.revision ?? 0;
  const target = form.config.kind === 'link' ? form.config.target_asset || undefined : undefined;
  const loadOptions = useCallback(async (signal: AbortSignal): Promise<RuleOptions[]> => Promise.all(form.snapshots.flatMap((item) => item.version ? item.project_codes.map((project) => api.qualityRuleOptions(asset, item.version, project, target, signal)) : [])), [asset, form.snapshots, target]);
  const available = useResource(loadOptions);
  const first = available.data?.[0];
  const sourceFields = first?.fields.filter(({ code }) => available.data?.every((option) => option.fields.some((field) => field.code === code))) ?? [];
  const targetFields = first?.target_fields.filter(({ code }) => available.data?.every((option) => option.target_fields.some((field) => field.code === code))) ?? [];
  const requiredField = form.config.kind === 'required' ? form.config.field : '';
  const placeholders = (first?.missing_values[requiredField] ?? []).filter((value) =>
    available.data?.every((option) => option.missing_values[requiredField]?.includes(value)));

  async function act(action: string, body: object) {
    setBusy(true); setMessage('');
    try {
      await api.qualityRuleAction(accountId, asset, code, action, { revision, ...body });
      setBuffer(undefined);
      refresh();
      if (action === 'draft' || action === 'publish') refreshIndex();
    } catch (failure) { setMessage(errorMessage(failure)); }
    finally { setBusy(false); }
  }
  if (error) return <LoadFailure error={error} onRetry={refresh} />;
  if (!data) return <Loading />;
  return <section className="surface quality-rule-panel" aria-label="规则草稿">
    <div className="quality-rule-heading"><h2>{assets[asset]} · {code}</h2><Tag>{revision ? `草稿修订 ${revision}` : '新草稿'}</Tag>
      {!!data.draft?.head && <Tag color="blue">现行 V{data.draft.head}</Tag>}
      {!!data.draft?.copied_from && <Tag>复制自 V{data.draft.copied_from}</Tag>}</div>
    {message && <Alert type="error" showIcon title={message} />}
    <h3>测试快照</h3>
    {form.snapshots.map((item, index) => <div key={index} className="quality-rule-grid">
      <label>资产版本<Input value={item.version} onChange={(event) => setBuffer({ ...form, snapshots: form.snapshots.map((entry, position) => position === index ? { ...entry, version: event.target.value } : entry) })} /></label>
      <label>项目范围<Select mode="multiple" value={item.project_codes} options={projects.map((project) => ({ value: project.code, label: project.name }))}
        onChange={(project_codes) => setBuffer({ ...form, snapshots: form.snapshots.map((entry, position) => position === index ? { ...entry, project_codes } : entry) })} /></label>
      <Button disabled={form.snapshots.length < 2} onClick={() => setBuffer({ ...form, snapshots: form.snapshots.filter((_, position) => position !== index) })}>移除快照</Button>
    </div>)}
    <Button onClick={() => setBuffer({ ...form, snapshots: [...form.snapshots, { version: '', project_codes: [] }] })}>添加快照</Button>
    {available.error && <Alert type="warning" title={available.error} />}
    <h3>检查配置</h3>
    <ConfigFields config={form.config} source={sourceFields} targets={targetFields} options={first} placeholders={placeholders}
      onChange={(config) => setBuffer({ ...form, config })} />
    <label className="quality-rule-field">展示说明<Input.TextArea value={form.description} maxLength={1000} onChange={(event) => setBuffer({ ...form, description: event.target.value })} /></label>
    <h3>样本预期</h3>
    {form.samples.map((item, index) => {
      const update = (change: Partial<typeof item>) => setBuffer({ ...form, samples: form.samples.map((entry, position) => position === index ? { ...entry, ...change } : entry) });
      return <div className="quality-rule-grid" key={index}>
        <label>版本<Select value={item.version || undefined} options={form.snapshots.filter(({ version }) => version).map(({ version }) => ({ value: version, label: version }))} onChange={(version) => update({ version })} /></label>
        <label>记录标识<Input value={item.row_ref} onChange={(event) => update({ row_ref: event.target.value.trim() })} /></label>
        <label>预期<Select value={item.expected} options={optionsOf({ normal: outcomes.normal, abnormal: outcomes.abnormal, not_applicable: outcomes.not_applicable })}
          onChange={(expected: Outcome) => update({ expected })} /></label>
        <Button onClick={() => setBuffer({ ...form, samples: form.samples.filter((_, position) => position !== index) })}>移除样本</Button>
      </div>;
    })}
    <Button onClick={() => setBuffer({ ...form, samples: [...form.samples, { version: form.snapshots[0].version, row_ref: '', expected: 'normal' }] })}>添加样本</Button>
    <div className="quality-rule-actions">
      <Button type="primary" disabled={busy || (!buffer && !!revision)} onClick={() => void act('draft', { data: form })}>保存草稿</Button>
      <Button disabled={!revision || !!buffer || busy || !!data.validation.length} onClick={() => void act('trial', {})}>校验并试运行</Button>
      <Button disabled={!data.trial?.approved || !!buffer || busy} onClick={() => void act('publish', { trial_id: data.trial?.id })}>发布</Button>
    </div>
    {!buffer && data.validation.map((issue) => <Alert key={issue} type="warning" showIcon title={issue} />)}
    {!buffer && data.replacements.map((item) => <Replacement key={`${revision}-${item.side}-${item.old}`} item={item} busy={busy} apply={(body) => void act('replace', body)} />)}
    {!!data.history.length && <div className="quality-rule-actions"><Select placeholder="选择历史版本" value={history} onChange={setHistory}
      options={data.history.map(({ version }) => ({ value: version, label: `V${version}` }))} /><Button disabled={!history || !!buffer || busy} onClick={() => void act('copy', { historical_version: history })}>从历史版本起草</Button>
      <Button disabled={!history} onClick={() => setArchive(history)}>查看发布记录</Button></div>}
    {archive && <ReleaseView key={archive} asset={asset} code={code} version={archive} />}
    {!buffer && Object.keys(data.differences).length > 0 && <><h3>与现行版本的配置差异</h3><ul>{Object.entries(data.differences).map(([key, diff]) => <li key={key}>{key} · {JSON.stringify(diff.before)} → {JSON.stringify(diff.after)}</li>)}</ul></>}
    {!buffer && data.trial && <TrialView trial={data.trial} />}
  </section>;
}

function ConfigFields({ config, source, targets, options, placeholders, onChange }: { config: RuleConfig; source: RuleOptions['fields']; targets: RuleOptions['fields']; options?: RuleOptions; placeholders: string[]; onChange: (rule: RuleConfig) => void }) {
  const fields = (values: RuleOptions['fields']) => values.map(({ code, label }) => ({ value: code, label }));
  function changeKind(kind: RuleConfig['kind']) {
    const defaults: Record<RuleConfig['kind'], RuleConfig> = {
      required: emptyDraft.config, unique: { kind: 'unique', keys: [], scope: [] },
      link: { kind: 'link', keys: [], target_asset: '', target_keys: [] },
      state: { kind: 'state', field: options?.state_field ?? '', dictionary_version: 'sim-source-status-v1' },
    };
    onChange(defaults[kind]);
  }
  return <div className="quality-rule-grid">
    <label>检查类型<Select value={config.kind} options={optionsOf(kinds)} onChange={changeKind} /></label>
    {config.kind === 'required' && <>
      <label>检查字段<Select value={config.field || undefined} options={fields(source)} onChange={(field) => onChange({ ...config, field })} /></label>
      <label>适用状态<Select mode="multiple" maxCount={20} value={config.condition_values} placeholder="全部状态" options={(options?.states ?? []).map((value) => ({ value, label: value }))}
        onChange={(condition_values) => onChange({ ...config, condition_values, condition_field: condition_values.length ? options?.state_field ?? null : null })} /></label>
      <label>缺失占位词<Select mode="multiple" value={config.placeholders} options={placeholders.map((value) => ({ value, label: value }))}
        onChange={(placeholders) => onChange({ ...config, placeholders })} /></label>
    </>}
    {config.kind === 'unique' && <>
      <label>业务键<Select mode="multiple" maxCount={4} value={config.keys} options={fields(source)} onChange={(keys) => onChange({ ...config, keys })} /></label>
      <label>范围字段<Select mode="multiple" maxCount={2} value={config.scope} options={fields(source)} onChange={(scope) => onChange({ ...config, scope })} /></label>
    </>}
    {config.kind === 'link' && <>
      <label>关联键<Select mode="multiple" maxCount={3} value={config.keys} options={fields(source)} onChange={(keys) => onChange({ ...config, keys })} /></label>
      <label>目标资产<Select value={config.target_asset || undefined} options={(options?.targets ?? []).map((value) => ({ value, label: assets[value] }))}
        onChange={(target_asset) => onChange({ ...config, target_asset, target_keys: [] })} /></label>
      <label>目标键<Select mode="multiple" maxCount={3} value={config.target_keys} options={fields(targets)} onChange={(target_keys) => onChange({ ...config, target_keys })} /></label>
    </>}
    {config.kind === 'state' && <>
      <label>状态字段<Select value={config.field || undefined} options={fields(source.filter(({ code }) => code === options?.state_field))} onChange={(field) => onChange({ ...config, field })} /></label>
      <label>字典版本<Input value={config.dictionary_version} readOnly /></label>
    </>}
  </div>;
}

function Replacement({ item, busy, apply }: { item: FieldReplacement; busy: boolean; apply: (request: object) => void }) {
  const [selected, setSelected] = useState<string>();
  const [reason, setReason] = useState('');
  const [document, setDocument] = useState('');
  const request = { old: item.old, side: item.side };
  return <div className="quality-rule-field">
    <strong>停用字段 {item.old}</strong>
    {item.suggested ? <>
      <ul>{item.evidence.map((proof) => <li key={`${proof.project_code}-${proof.target_version}`}>{proof.source_ref} · {proof.project_code} · {proof.source_version} → {proof.target_version}</li>)}</ul>
      <Button disabled={busy} onClick={() => apply({ ...request, new: item.suggested, suggested: true })}>确认替换为 {item.suggested}</Button>
    </> : <p>{item.message}</p>}
    <div className="quality-rule-grid">
      <label>手动选择字段<Select value={selected} options={item.candidates.map((value) => ({ value, label: value }))} onChange={setSelected} /></label>
      <label>业务理由<Input value={reason} onChange={(event) => setReason(event.target.value)} /></label>
      <label>资料版本编号（选填）<Input value={document} onChange={(event) => setDocument(event.target.value)} /></label>
      <Button disabled={busy || !selected || !reason.trim()} onClick={() => apply({ ...request, new: selected, reason, document_version_id: document.trim() || null })}>确认手动替换</Button>
    </div>
  </div>;
}

function ReleaseView({ asset, code, version }: { asset: string; code: string; version: number }) {
  const load = useCallback((signal: AbortSignal) => api.qualityRuleRelease(asset, code, version, signal), [asset, code, version]);
  const { data, error, refresh } = useResource(load);
  if (error) return <LoadFailure error={error} onRetry={refresh} />;
  if (!data) return <Loading />;
  return <div className="quality-rule-field"><h3>发布记录 V{version}</h3>
    <p>{data.data.description}</p><p>{JSON.stringify(data.data.config)}</p>
    {!!data.changes.length && <ul>{data.changes.map((item, index) => <li key={index}>{item.old} → {item.new}{item.reason && ` · ${item.reason}`}{item.document_version_id && ` · ${item.document_version_id}`}</li>)}</ul>}
    {data.trial && <TrialView trial={data.trial} />}
  </div>;
}

function TrialView({ trial }: { trial: RuleTrial }) {
  return <>
    <h3>试运行结果</h3>
    <p><Tag color={trial.approved ? 'green' : 'orange'}>{trial.approved ? '通过' : '待补充'}</Tag>原试运行修订 {trial.revision} · {trial.id}</p>
    {trial.description_diff && <p>展示说明 · {trial.description_diff.before} → {trial.description_diff.after}</p>}
    {!!trial.missing_samples.length && <Alert type="warning" title={`需要匹配的样本：${trial.missing_samples.map((item) => outcomes[item]).join('、')}`} />}
    {trial.matches.filter(({ match }) => !match).map((item) => <p key={`${item.version}-${item.row_ref}`}>{item.version} · {item.row_ref} · 预期 {outcomes[item.expected]} · 实际 {item.actual ? outcomes[item.actual] : '记录不可用'}</p>)}
    <div className="quality-rule-table"><table><thead><tr><th>快照</th><th>规则</th><th>适用</th><th>可核验</th><th>异常</th><th>异常率</th></tr></thead><tbody>
      {trial.snapshots.flatMap((item) => [{ name: '现行', summary: item.current }, { name: '草稿', summary: item.proposed }].map(({ name, summary }) => summary &&
        <tr key={`${item.version}-${name}`}><th>{item.version}</th><td>{name}</td><td>{summary.applicable}</td><td>{summary.verifiable}</td><td>{summary.abnormal}</td><td>{summary.rate_percent === null ? '—' : `${summary.rate_percent}%`}</td></tr>))}
    </tbody></table></div>
    {!!trial.differences.length && <ul>{trial.differences.map((item) => <li key={`${item.version}-${item.row_ref}`}>{item.version} · {item.row_ref} · {outcomes[item.before]} → {outcomes[item.after]}</li>)}</ul>}
  </>;
}
