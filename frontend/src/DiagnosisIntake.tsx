import { Alert, Button, ConfigProvider, Input, Modal, Select, Space, Switch, Tag } from 'antd';
import { useCallback, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { ApiError, errorMessage, request, send } from './api';
import {
  changeDiagnosisState, clarifyRuleApplicability, diagnosisRoot, loadIntakes, loadOptions, startIntake,
} from './diagnosis-api';
import type { Audience, Card, Conflict, Intake, Item, Options, Period, Resolution, Task } from './diagnosis-api';
import { canChangeDiagnosisState, diagnosisStateDetail, taskReasons, taskStates } from './diagnosis-lifecycle';
import type { LifecycleAction } from './diagnosis-lifecycle';
import { MaterialPicker } from './DiagnosisMaterials';
import { DiagnosisConversation, DiagnosisProgressPanel, DiagnosisWorkspace } from './DiagnosisProgressPanel';
import { useDiagnosisProgress } from './diagnosis-progress';
import { ReportVersionPanel } from './ReportRedrafting';
import { useResource } from './resources';
import { fitDimensions } from './solution-fit';
import { LoadFailure, Loading, PageHeading } from './ui';

const choices = (entries: Record<string, string>) => Object.entries(entries).map(([value, label]) => ({ value, label }));
const categories = choices({ milestone: '里程碑与交付', research: '研发任务', production: '生产批次', quality: '质量状态', catalog: '资产目录', other: '其他' });
const outputs = choices({ reuse: '复用方案', assets: '数据资产', risks: '风险与审核', preview: '样例预览', design: '建设建议' });
const uses = choices({ read_summary: '读取摘要', copy_detail: '复制明细', write_back: '拟写回原记录', replace: '拟替代原记录', other: '其他' });
const grains = choices({ summary: '汇总', project_detail: '项目明细', record_detail: '记录明细' });
const priorities = choices({ required: '必须满足', negotiable: '可协商' });
const labels: Partial<Record<keyof Card, string>> = {
  goal: '问题与目标', audience_context: '使用者与业务场景', project_codes: '项目范围', scope_text: '范围原话',
  across_projects: '是否跨项目', data_categories: '数据类别', expected_outputs: '预期诊断输出',
  audiences: '查看人群行', items: '需求项及优先级', quality: '质量数据用途与权威记录系统',
  customer_codes: '客户范围', period: '统计期间', batch_id: '数据批次', multiple_customers: '涉及多个客户',
  needs_quality_check: '需要质量检查', needs_delivery_rate: '需要计算准时交付率',
  fit_exclusions: '方案比较排除项',
};

export function DiagnosisIntake({ accountId, selected, onSelect, onQuestion }: {
  accountId: string; selected?: string; onSelect: (id: string) => void; onQuestion: (qaSessionId?: string) => void;
}) {
  const drafts = useResource(loadIntakes);
  const options = useResource(loadOptions);
  const [text, setText] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const id = selected ?? drafts.data?.[0]?.id;
  async function create() {
    setBusy(true);
    setError('');
    try {
      const draft = await startIntake(accountId, text.trim());
      onSelect(draft.id);
      setText('');
      drafts.refresh();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  }
  return <>
    <PageHeading title="正式诊断" description="核对授权项目、用途和附件后，确认整张需求卡并提交诊断。" />
    <section className="surface batch-card" aria-label="新建或打开需求卡">
      {drafts.error && <LoadFailure error={drafts.error} onRetry={drafts.refresh} />}
      {error && <Alert type="error" showIcon title={error} />}
      <div className="intake-actions">
        <Select aria-label="打开诊断需求卡" placeholder="打开诊断需求卡" value={id} onChange={onSelect}
          options={drafts.data?.map(({ id, goal, submitted }) => ({ value: id, label: `${goal || '待补充的需求卡'} · ${submitted ? '已提交' : '草稿'}` }))} />
        <Input aria-label="初始需求描述" placeholder="描述拟诊断的问题" maxLength={2000} value={text} onChange={(event) => setText(event.target.value)} />
        <Button type="primary" loading={busy} onClick={() => void create()}>新建诊断需求卡</Button>
      </div>
    </section>
    {options.error && <LoadFailure error={options.error} onRetry={options.refresh} />}
    {id && options.data && <IntakeEditor key={id} id={id} accountId={accountId}
      options={options.data} onQuestion={onQuestion} onSubmitted={drafts.refresh}
      onFollowUp={(draftId) => { onSelect(draftId); drafts.refresh(); }} />}
  </>;
}

function IntakeEditor({ id, accountId, options, onQuestion, onSubmitted, onFollowUp }: {
  id: string; accountId: string; options: Options; onQuestion: (id?: string) => void;
  onSubmitted: () => void; onFollowUp: (id: string) => void;
}) {
  const path = `${diagnosisRoot}/intakes/${id}`;
  const [showAnomaly, setShowAnomaly] = useState(false);
  const load = useCallback((signal: AbortSignal) => request<Intake>(`${path}?include_anomalies=${showAnomaly}`, { signal }), [path, showAnomaly]);
  const resource = useResource(load, 10_000, true);
  const [saved, setSaved] = useState<Intake>();
  const [changes, setChanges] = useState<Partial<Card>>({});
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const fresh = resource.data;
  const draft = fresh && (!saved || (fresh.revision >= saved.revision && (!saved.task || fresh.submitted))) ? fresh : saved;
  const card = draft && { ...draft.card, ...changes };
  const dirty = Object.keys(changes).length > 0;

  function change<K extends keyof Card>(field: K, value: Card[K]) {
    setChanges((old) => ({ ...old, [field]: value }));
  }

  async function operate(action: string, body: object = {}, attachmentIds?: string[]) {
    if (!draft || busy) return false;
    setBusy(true);
    setError('');
    try {
      let current = draft;
      if (dirty || attachmentIds !== undefined || action === 'save') {
        current = await send<Intake>(path, {
          revision: current.revision, changes, attachment_ids: attachmentIds,
        }, { accountId, method: 'PATCH' });
        setSaved(current);
        setChanges({});
      }
      if (action !== 'save') {
        current = await send<Intake>(`${path}/${action}`, { revision: current.revision, ...body }, { accountId });
        setSaved(current);
      }
      resource.refresh();
      if (current.task) onSubmitted();
      return true;
    } catch (failure) {
      setError(errorMessage(failure));
      return false;
    } finally {
      setBusy(false);
    }
  }

  if (resource.error) return <LoadFailure error={resource.error} onRetry={resource.refresh} />;
  if (!draft || !card) return <Loading />;
  if (draft.task) return <TaskPanel task={draft.task} accountId={accountId} intake={draft}
    onQuestion={onQuestion} onFollowUp={onFollowUp} />;
  if (draft.submitted) return draft.removed_progress
    ? <RemovedProgress gaps={[draft.removed_progress]} />
    : <Alert type="info" showIcon title="已提交，历史诊断当前不可查看" />;
  const projectOptions = options.projects.map(({ code, name }) => ({ value: code, label: name }));
  const scopeIncludes = (code: string) => !card.project_codes.length || card.project_codes.includes(code);
  const customerOptions = [...new Set(options.projects.map(({ customer_code }) => customer_code).filter((code): code is string => !!code))]
    .map((value) => ({ label: value, value }));
  const batchRows = new Map([draft.batches?.current, draft.batches?.selected, ...draft.batches?.options ?? [], ...draft.batches?.anomalies ?? []]
    .filter((row) => row !== null && row !== undefined).map((row) => [row.batch_id, row]));

  function field(key: keyof Card, control: ReactNode) {
    const provenance = draft?.provenance[key];
    const conflict = draft?.conflicts.find((entry) => entry.field === key);
    return <div className="intake-field" data-field={key} key={key}>
      <span className="intake-label">{labels[key]} {draft?.missing.includes(key) && <Tag color="orange">待确认</Tag>}</span>
      {control}
      {provenance?.quote && changes[key] === undefined && <details className="intake-source">
        <summary>{provenance.kind === 'attachment' ? '附件原文' : '提取来源'}</summary>
        <blockquote>{provenance.quote}</blockquote>
      </details>}
      {conflict && <ConflictPanel conflict={conflict} busy={busy}
        decide={(choice) => void operate('resolve', { field: key, choice })} />}
    </div>;
  }

  const conversation = <DiagnosisConversation messages={draft.messages}>
    <Input.TextArea aria-label="补充需求消息" placeholder="补充本需求的信息" value={message}
      maxLength={2000} autoSize={{ minRows: 2, maxRows: 5 }} onChange={(event) => setMessage(event.target.value)} />
    <Button disabled={busy || !message.trim()} onClick={async () => {
      if (await operate('messages', { text: message.trim() })) setMessage('');
    }}>补充需求</Button>
  </DiagnosisConversation>;
  return <ConfigProvider componentDisabled={busy}><DiagnosisWorkspace conversation={conversation}>
    <section className="surface batch-card intake-card" aria-label="诊断需求草稿">
    <div className="intake-actions"><h2>诊断需求草稿</h2><Tag>修订 {draft.revision}</Tag>
      {draft.base_version_no !== null && <Tag color="blue">基于需求 V{draft.base_version_no}</Tag>}
      {draft.qa_session_id && <Button onClick={() => onQuestion(draft.qa_session_id ?? undefined)}>回到来源问答</Button>}
      <Button disabled={busy} onClick={() => { setSaved(undefined); resource.refresh(); }}>刷新草稿</Button>
    </div>
    {error && <Alert title={error} type="error" showIcon />}
    {draft.attachments_changed && <Alert title="部分附件已不可读，保存草稿后请复核受影响的字段。" type="warning" showIcon />}
    {draft.attachments_outside_scope && <Alert title="部分附件属于所选范围之外的项目，请移除相关附件或调整项目范围。" type="warning" showIcon />}
    <div className="intake-grid">
      {field('goal', <Input.TextArea aria-label="问题与目标" value={card.goal} onChange={(event) => change('goal', event.target.value)} maxLength={2000} />)}
      {field('audience_context', <Input.TextArea aria-label="使用者与业务场景" value={card.audience_context} onChange={(event) => change('audience_context', event.target.value)} maxLength={2000} />)}
      {field('project_codes', <Select aria-label="项目范围" mode="multiple" value={card.project_codes} onChange={(codes) => {
        setChanges((old) => ({ ...old, project_codes: codes, across_projects: codes.length > 1, batch_id: null }));
      }} options={projectOptions} />)}
      {field('across_projects', <Select aria-label="是否跨项目" value={card.across_projects ?? undefined}
        options={[{ value: false, label: '单项目' }, { value: true, label: '跨项目' }]} onChange={(value) => change('across_projects', value)} />)}
      {field('scope_text', <Input aria-label="范围原话" value={card.scope_text} onChange={(event) => change('scope_text', event.target.value)} maxLength={2000} />)}
      {field('data_categories', <Select aria-label="数据类别" mode="multiple" value={card.data_categories} options={categories} onChange={(value) => change('data_categories', value)} />)}
      {field('expected_outputs', <Select aria-label="预期诊断输出" mode="multiple" value={card.expected_outputs} options={outputs} onChange={(value) => change('expected_outputs', value)} />)}
      {field('fit_exclusions', <Select aria-label="方案比较排除项" mode="multiple" value={card.fit_exclusions}
        placeholder="选出明确不涉及的维度" options={fitDimensions.map((name) => ({ value: name, label: name }))}
        onChange={(value) => change('fit_exclusions', value)} />)}
    </div>
    {field('audiences', <AudienceRows rows={card.audiences} projects={projectOptions} customers={customerOptions} update={(rows) => change('audiences', rows)} />)}
    {field('items', <ItemRows rows={card.items} update={(rows) => change('items', rows)} />)}
    {card.data_categories.includes('quality') && field('quality', <div className="intake-grid">
      <label>质量操作<Select aria-label="质量操作" mode="multiple" options={uses} value={card.quality.operations}
        onChange={(operations) => change('quality', { ...card.quality, operations })} /></label>
      <label>权威记录系统<Input aria-label="权威记录系统" value={card.quality.authoritative_system} maxLength={160}
        onChange={(event) => change('quality', { ...card.quality, authoritative_system: event.target.value })} /></label>
      {card.quality.operations.includes('other') && <label>其他操作<Input aria-label="其他操作" value={card.quality.other}
        onChange={(event) => change('quality', { ...card.quality, other: event.target.value })} /></label>}
      <label>未知事项<Input aria-label="质量用途未知事项" value={card.quality.unknowns}
        onChange={(event) => change('quality', { ...card.quality, unknowns: event.target.value })} /></label>
    </div>)}
    <div className="intake-grid">
      {field('multiple_customers', <Switch aria-label="涉及多个客户" checked={card.multiple_customers} onChange={(value) => change('multiple_customers', value)} />)}
      {field('needs_quality_check', <Switch aria-label="需要质量检查" checked={card.needs_quality_check} onChange={(value) => change('needs_quality_check', value)} />)}
      {field('needs_delivery_rate', <Switch aria-label="需要计算准时交付率" checked={card.needs_delivery_rate} onChange={(value) => change('needs_delivery_rate', value)} />)}
    </div>
    {card.multiple_customers && field('customer_codes', <Select aria-label="客户范围" mode="tags" value={card.customer_codes} options={customerOptions} onChange={(value) => change('customer_codes', value)} />)}
    {card.needs_delivery_rate && field('period', <PeriodEditor period={card.period} update={(value) => change('period', value)} />)}
    {(card.expected_outputs.includes('preview') || card.needs_quality_check || card.needs_delivery_rate ||
      (draft.base_version_no !== null && card.batch_id)) && field('batch_id', <>
      <Select aria-label="数据批次" allowClear value={card.batch_id ?? undefined} onChange={(value) => change('batch_id', value ?? null)}
        placeholder="选择可读取的数据批次"
        options={[...batchRows.values()].map(({ batch_id, title, business_as_of, kind }) => ({ value: batch_id, label: `${title} · ${business_as_of}${kind === 'anomaly' ? ' · 命名异常' : ''}` }))} />
      {draft.batches?.current && draft.batches.current.batch_id !== card.batch_id && <Button
        onClick={() => change('batch_id', draft.batches?.current?.batch_id ?? null)}>
        选择当前普通批次 · {draft.batches.current.title}
      </Button>}
      <Button onClick={() => { setSaved(undefined); setShowAnomaly(!showAnomaly); }}>{showAnomaly ? '收起命名异常批次' : '查看命名异常批次'}</Button>
    </>)}
    <div className="intake-field"><span className="intake-label">需求附件</span>
      <MaterialPicker accountId={accountId} available={options.attachments.filter(({ project_code }) => scopeIncludes(project_code))} attached={draft.attachments}
        projects={options.projects.filter(({ code }) => scopeIncludes(code))} disabled={busy} onChange={(ids) => operate('save', {}, ids)} />
    </div>
    <Space wrap>
      <Button disabled={busy || (!dirty && !draft.attachments_changed)} onClick={() => void operate('save')}>保存草稿</Button>
      <Button type="primary" disabled={busy} onClick={() => setConfirming(true)}>确认整卡并提交诊断</Button>
    </Space>
    <Modal open={confirming} title="确认需求卡" okText="确认并提交" cancelText="继续编辑" confirmLoading={busy}
      onCancel={() => setConfirming(false)} onOk={async () => {
        await operate('confirm');
        setConfirming(false);
      }}>
      <p>将把当前确认范围、需求行、批次和附件绑定到本次诊断任务。</p>
    </Modal>
  </section></DiagnosisWorkspace></ConfigProvider>;
}

function ConflictPanel({ conflict, busy, decide }: { conflict: Conflict; busy: boolean; decide: (choice: Resolution) => void }) {
  return <div className="intake-conflict" role="group" aria-label="就地澄清">
    <strong>请确认要变更的内容</strong>
    <blockquote>{conflict.quote}</blockquote>
    <Space wrap>
      {conflict.kind === 'production_scope' ? <>
        <Button disabled={busy} onClick={() => decide('audience_only')}>仅增加生产部门查看人员</Button>
        <Button disabled={busy} onClick={() => decide('include_projects')}>纳入生产项目</Button>
      </> : <Button disabled={busy} onClick={() => decide('replace')}>采用补充内容</Button>}
      <Button disabled={busy} onClick={() => decide('keep')}>保留当前值</Button>
    </Space>
  </div>;
}

type Option = { value: string; label: string };
function AudienceRows({ rows, projects, customers, update }: { rows: Audience[]; projects: Option[]; customers: Option[]; update: (value: Audience[]) => void }) {
  function patch(id: string, value: Partial<Audience>) {
    update(rows.map((row) => row.id === id ? { ...row, ...value } : row));
  }
  return <>
    {rows.map((row, index) => <fieldset className="intake-row" key={row.id}>
      <legend>查看人群 {index + 1}</legend>
      <Input aria-label={`查看人群 ${index + 1}`} placeholder="查看人群" value={row.audience} onChange={(event) => patch(row.id, { audience: event.target.value })} />
      <Input aria-label={`拟议范围 ${index + 1}`} placeholder="拟议范围说明" value={row.scope} onChange={(event) => patch(row.id, { scope: event.target.value })} />
      <Select aria-label={`人群项目范围 ${index + 1}`} placeholder="项目范围" mode="multiple" value={row.project_codes} options={projects} onChange={(project_codes) => patch(row.id, { project_codes })} />
      <Select aria-label={`人群客户范围 ${index + 1}`} placeholder="客户范围" mode="tags" value={row.customer_codes} options={customers} onChange={(customer_codes) => patch(row.id, { customer_codes })} />
      <Select aria-label={`数据粒度 ${index + 1}`} placeholder="数据粒度" value={row.grain ?? undefined} options={grains} onChange={(grain) => patch(row.id, { grain })} />
      <Select aria-label={`人群优先级 ${index + 1}`} placeholder={`建议 · ${row.suggested_priority === 'required' ? '必须满足' : '可协商'}`}
        value={row.priority ?? undefined} options={priorities} onChange={(priority) => patch(row.id, { priority })} />
      <Button aria-label={`移除查看人群 ${index + 1}`} onClick={() => update(rows.filter(({ id }) => id !== row.id))}>移除</Button>
    </fieldset>)}
    <Button disabled={rows.length >= 50} onClick={() => update([...rows, {
      id: crypto.randomUUID(), audience: '', project_codes: [], customer_codes: [], scope: '', grain: null, priority: null, suggested_priority: 'negotiable',
    }])}>添加查看人群行</Button>
  </>;
}

function ItemRows({ rows, update }: { rows: Item[]; update: (value: Item[]) => void }) {
  function patch(id: string, value: Partial<Item>) {
    update(rows.map((row) => row.id === id ? { ...row, ...value } : row));
  }
  return <>
    {rows.map((row, index) => <fieldset className="intake-row" key={row.id}>
      <legend>需求项 {index + 1}</legend>
      <Input aria-label={`需求项描述 ${index + 1}`} placeholder="需求项描述" value={row.text} onChange={(event) => patch(row.id, { text: event.target.value })} />
      <Select aria-label={`所需资产或字段 ${index + 1}`} placeholder="所需资产或字段" mode="tags" value={row.assets} onChange={(assets) => patch(row.id, { assets })} />
      <Select aria-label={`需求项优先级 ${index + 1}`} placeholder={`建议 · ${row.suggested_priority === 'required' ? '必须满足' : '可协商'}`}
        value={row.priority ?? undefined} options={priorities} onChange={(priority) => patch(row.id, { priority })} />
      <Input aria-label={`需求项主维度 ${index + 1}`} placeholder="指定主维度（选填）" value={row.fit_dimension ?? ''}
        maxLength={160} onChange={(event) => patch(row.id, { fit_dimension: event.target.value })} />
      <Select aria-label={`需求项证据数量 ${index + 1}`} value={row.min_sources ?? 1}
        options={[{ value: 1, label: '需一份核实来源' }, { value: 2, label: '需两份独立核实来源' }]}
        onChange={(min_sources: 1 | 2) => patch(row.id, { min_sources })} />
      <Button aria-label={`移除需求项 ${index + 1}`} onClick={() => update(rows.filter(({ id }) => id !== row.id))}>移除</Button>
    </fieldset>)}
    <Button disabled={rows.length >= 50} onClick={() => update([...rows, {
      id: crypto.randomUUID(), text: '', assets: [], priority: null, suggested_priority: 'negotiable',
    }])}>添加需求项</Button>
  </>;
}

function PeriodEditor({ period, update }: { period: Period | null; update: (value: Period) => void }) {
  return <div className="intake-actions">
    <Select aria-label="统计期间类型" value={period?.kind} placeholder="选择统计期间" options={choices({ month: '自然月', quarter: '自然季度', custom: '自定义起止' })}
      onChange={(kind: Period['kind']) => update({ kind, value: '' })} />
    {period?.kind === 'custom' ? <>
      <Input aria-label="统计开始日期" type="date" value={period.start ?? ''} onChange={(event) => update({ ...period, start: event.target.value || undefined })} />
      <Input aria-label="统计结束日期" type="date" value={period.end ?? ''} onChange={(event) => update({ ...period, end: event.target.value || undefined })} />
    </> : period && <Input aria-label="统计期间值" placeholder={period.kind === 'month' ? '2026-12' : '2026-Q4'} value={period.value} onChange={(event) => update({ ...period, value: event.target.value })} />}
  </div>;
}

type TaskOperation = LifecycleAction | 'reply' | 'ruleClarify' | 'followUp';

function RemovedProgress({ gaps }: { gaps: { from: number; to: number }[] }) {
  return <Alert type="info" showIcon title="历史诊断进度已清理"
    description={gaps.map(({ from, to }) => from === to ? String(from) : `${from}–${to}`).join('、')} />;
}

function TaskPanel({ task, intake, accountId, onQuestion, onFollowUp }: {
  task: Task; intake: Intake; accountId: string; onQuestion: (id?: string) => void; onFollowUp: (id: string) => void;
}) {
  const path = `/diagnoses/${task.id}`;
  const stream = useDiagnosisProgress(accountId, task.id);
  const [reply, setReply] = useState('');
  const [ruleReply, setRuleReply] = useState('');
  const [operation, setOperation] = useState<TaskOperation>();
  const activeOperation = useRef(false);
  const [error, setError] = useState('');
  const [versionChanged, setVersionChanged] = useState(false);
  const [wide, setWide] = useState(false);
  const current = stream.taskUpdate ?? stream.snapshot ?? task;
  const progressReason = current.reason ?? (stream.taskUpdate ? undefined : stream.snapshot?.progress.reason);
  const reason = versionChanged ? 'version_changed' : progressReason;
  const reasonLabel = taskReasons[reason ?? ''];
  const detail = diagnosisStateDetail(current.state, reason);
  const report = stream.snapshot?.progress.report?.report;
  const busy = operation !== undefined;

  async function runOperation(action: TaskOperation, execute: () => Promise<void>) {
    if (activeOperation.current) return;
    activeOperation.current = true;
    setOperation(action);
    setError('');
    try {
      await execute();
    } catch (failure) {
      setError(errorMessage(failure));
      if (failure instanceof ApiError && failure.status === 409) {
        if (action === 'resume' && failure.code === 'requirement_version_changed') setVersionChanged(true);
        stream.reconnect();
      }
    } finally {
      activeOperation.current = false;
      setOperation(undefined);
    }
  }

  function respond() {
    const clarification = current.clarification;
    const text = reply.trim();
    if (!clarification || !text) return;
    return runOperation('reply', async () => {
      const updated = await send<Task>(`${path}/reply`, { id: clarification.id, text }, { accountId });
      setReply('');
      stream.applyTaskUpdate(updated);
    });
  }

  function respondRuleClarification() {
    const text = ruleReply.trim();
    if (!text) return;
    return runOperation('ruleClarify', async () => {
      const updated = await clarifyRuleApplicability(accountId, current.id, text);
      setRuleReply('');
      stream.applyTaskUpdate(updated);
    });
  }

  function followUp() {
    return runOperation('followUp', async () => {
      const draft = await send<Intake>(`${diagnosisRoot}/intakes/${intake.id}/follow-up`, {}, { accountId });
      onFollowUp(draft.id);
    });
  }

  function updateState(action: LifecycleAction) {
    return runOperation(action, async () => {
      const updated = await changeDiagnosisState(accountId, current.id, action);
      stream.applyTaskUpdate(updated);
    });
  }
  if (stream.connection === 'denied') {
    return <LoadFailure error="当前账号已无法读取任务进度" onRetry={stream.reconnect} />;
  }
  if (stream.connection === 'removed') return <RemovedProgress gaps={stream.gaps} />;
  const conversation = <DiagnosisConversation messages={intake.messages} clarifications={current.clarifications}>
    {current.state === 'awaiting_clarification' && current.clarification?.reply === null &&
      <div className="diagnosis-reply" aria-label="诊断澄清">
        <Input.TextArea aria-label="回复本诊断的澄清问题" value={reply} maxLength={2000}
          autoSize={{ minRows: 2, maxRows: 5 }} onChange={(event) => setReply(event.target.value)} />
        <Button type="primary" loading={operation === 'reply'} disabled={busy || !reply.trim()}
          onClick={() => void respond()}>回复本诊断的澄清问题</Button>
      </div>}
  </DiagnosisConversation>;
  return <DiagnosisWorkspace conversation={conversation} wide={!!report && wide}>
    <section className="surface batch-card" aria-label="诊断任务进度">
      <div className="intake-actions"><h2>诊断任务</h2><Tag color="blue">{taskStates[current.state] ?? current.state}</Tag></div>
      <p>任务编号 <code>{current.id}</code></p>
      <p>已确认需求版本 V{current.version_no}{current.data_batch_id ? ` · 数据批次 ${current.data_batch_id}` : ''}</p>
      <p>{intake.card.goal} · {intake.card.project_codes.join('、')}</p>
      {(reasonLabel || detail) && <p className="muted" role="status">{[reasonLabel, detail].filter(Boolean).join(' · ')}</p>}
      {current.basis_pause && (
        <Alert
          type={current.basis_pause.kind === 'rule_hit' ? 'error' : 'warning'}
          showIcon
          title={current.basis_pause.title}
          description={
            <div>
              {current.basis_pause.summary && <p>{current.basis_pause.summary}</p>}
              {current.basis_pause.question && <p><strong>待核实问题：</strong>{current.basis_pause.question}</p>}
              {current.basis_pause.last_unresolved_reply && (
                <p className="muted">上一条回复“{current.basis_pause.last_unresolved_reply}”仍未明确操作方式，已保持暂停且未派发新步骤。</p>
              )}
              {current.basis_pause.in_flight_results && current.basis_pause.in_flight_results.length > 0 && (
                <p className="muted">已记录 {current.basis_pause.in_flight_results.length} 条在途回执（未生成可供审核的报告）。</p>
              )}
              {current.basis_pause.kind === 'applicability_pending' && (
                <Space.Compact style={{ width: '100%', marginTop: 8 }}>
                  <Input
                    aria-label="回复新规则适用性澄清"
                    placeholder="请明确回复：只读汇总 或 复制明细"
                    value={ruleReply}
                    onChange={(event) => setRuleReply(event.target.value)}
                  />
                  <Button
                    type="primary"
                    loading={operation === 'ruleClarify'}
                    disabled={busy || !ruleReply.trim()}
                    onClick={() => void respondRuleClarification()}
                  >
                    提交适用性澄清
                  </Button>
                </Space.Compact>
              )}
            </div>
          }
        />
      )}
      <Space wrap>
        {canChangeDiagnosisState(current.state, 'resume', reason) &&
          <Button type="primary" loading={operation === 'resume'} disabled={busy}
            onClick={() => void updateState('resume')}>{current.state === 'manual_confirmation' ? '确认并继续' : '继续诊断'}</Button>}
        {canChangeDiagnosisState(current.state, 'cancel', reason) &&
          <Button danger loading={operation === 'cancel'} disabled={busy}
            onClick={() => void updateState('cancel')}>取消诊断</Button>}
        <Button onClick={() => onQuestion(intake.qa_session_id ?? undefined)}>去通用问答</Button>
        <Button loading={operation === 'followUp'} disabled={busy} onClick={() => void followUp()}>基于已确认需求起草新版</Button>
        <Button onClick={stream.reconnect}>刷新任务进度</Button>
        {report && <Button aria-expanded={!wide} aria-controls="diagnosis-dialogue"
          onClick={() => setWide(!wide)}>{wide ? '恢复并排阅读' : '收起对话 · 全宽阅读'}</Button>}
      </Space>
      {error && <Alert title={error} type="error" showIcon />}
    </section>
    {stream.snapshot?.progress.timeline && <DiagnosisProgressPanel stream={stream} />}
    {report && <ReportVersionPanel key={`${report.report_id}/${report.version_no}`}
      path={`/reports/${report.report_id}/versions/${report.version_no}`} accountId={accountId} onDraft={onFollowUp} />}
    {!stream.snapshot?.progress.timeline && <DiagnosisProgressPanel stream={stream} />}
  </DiagnosisWorkspace>;
}
