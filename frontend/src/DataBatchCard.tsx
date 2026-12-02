import { Alert, Button, Empty, Input, Select, Space, Tag } from 'antd';
import { useCallback, useState } from 'react';
import { api, ApiError, errorMessage } from './api';
import { useResource } from './resources';
import { LoadFailure, Loading, PageHeading } from './ui';

type BatchChoice = { batch_id: string; title: string; kind: 'ordinary' | 'anomaly'; business_as_of: string };
export type RequirementSummary = { requirement_id: string; project_codes: string[]; goal?: string; confirmed: boolean };
export type BatchDraft = Omit<RequirementSummary, 'goal' | 'confirmed'> & {
  revision: number;
  base_version_no: number | null;
  fields: { goal?: string };
  data_batch: {
    current: BatchChoice | null;
    selected: BatchChoice | null;
    selection_unavailable: boolean;
    options: BatchChoice[];
    anomalies: BatchChoice[];
  };
};
export type ConfirmedRequirement = {
  version_no: number;
  data_batch: BatchChoice & { assets: Record<string, { version: string }> };
  available_batch_update: BatchChoice | null;
};

function label(batch: BatchChoice) {
  return `${batch.title} · ${batch.business_as_of}`;
}

export function BatchCards({ accountId }: { accountId: string }) {
  const projects = useResource(api.projects);
  const cards = useResource(api.batchCards);
  const [goal, setGoal] = useState('');
  const [scope, setScope] = useState<string[]>([]);
  const [selected, setSelected] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const writable = projects.data?.filter(({ access }) => access === 'contribute');

  async function create() {
    setBusy(true);
    setError('');
    try {
      const card = await api.createBatchCard(accountId, scope, goal.trim());
      setGoal('');
      setSelected(card.requirement_id);
      cards.refresh();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  }

  return <>
    <PageHeading title="需求卡" description="为需要预览或质量核查的需求确认数据批次和业务时点。" />
    <section className="surface batch-card" aria-label="新建需求卡">
      <h2>新建需求卡</h2>
      {projects.error && <LoadFailure error={projects.error} onRetry={projects.refresh} />}
      {error && <Alert type="error" showIcon title={error} />}
      <div className="batch-card-form">
        <label htmlFor="card-goal">需求目标<Input id="card-goal" value={goal} onChange={(event) => setGoal(event.target.value)} maxLength={200} /></label>
        <label htmlFor="card-projects">项目<Select id="card-projects" mode="multiple" value={scope} onChange={setScope}
          options={writable?.map(({ code, name }) => ({ value: code, label: name }))} placeholder="选择有提交权限的项目" /></label>
        <Button type="primary" loading={busy} disabled={!goal.trim() || !scope.length} onClick={() => void create()}>创建需求卡</Button>
      </div>
    </section>
    {cards.error && <LoadFailure error={cards.error} onRetry={cards.refresh} />}
    {cards.data && (cards.data.length > 0 || selected) && <section className="surface batch-card" aria-label="我的需求卡">
      <label htmlFor="select-card">我的需求卡<Select id="select-card" placeholder="打开已有需求卡" value={selected} onChange={setSelected}
        options={cards.data.map(({ requirement_id, goal, project_codes }) => ({ value: requirement_id, label: `${goal || '需求卡'} · ${project_codes.join('、')}` }))} /></label>
    </section>}
    {selected && <CardEditor key={selected} accountId={accountId} id={selected} />}
  </>;
}

function CardEditor({ accountId, id }: { accountId: string; id: string }) {
  const [showNamed, setShowNamed] = useState(false);
  const load = useCallback((signal: AbortSignal) => api.batchCard(id, showNamed, signal), [id, showNamed]);
  const { data, error, refresh } = useResource(load, 10000);
  const [pending, setPending] = useState(false);
  const [message, setMessage] = useState('');
  const [confirmation, setConfirmation] = useState<number>();

  async function submit(batch?: string) {
    if (!data || pending) return;
    setPending(true);
    setMessage('');
    try {
      if (batch) {
        await api.selectDataBatch(accountId, id, data.revision, batch);
      } else {
        const confirmed = await api.confirmBatchCard(accountId, id, data.revision);
        setConfirmation(confirmed.version_no);
      }
      refresh();
    } catch (failure) {
      setMessage(errorMessage(failure));
      if (failure instanceof ApiError && failure.status === 409) refresh();
    } finally {
      setPending(false);
    }
  }

  if (error) return <LoadFailure error={error} onRetry={refresh} />;
  if (!data) return <Loading />;
  const { current, selected, options, anomalies, selection_unavailable } = data.data_batch;
  const candidates = [...options, ...anomalies];
  if (selected && !candidates.some(({ batch_id }) => batch_id === selected.batch_id)) candidates.push(selected);
  return <section className="surface batch-card" aria-label="数据批次选择">
    <div className="batch-card-header"><h2>{data.fields.goal || '需求卡'}</h2><Tag>草稿修订 {data.revision}</Tag></div>
    <p className="muted">项目 {data.project_codes.join('、')}</p>
    {message && <Alert type="warning" showIcon title={message} />}
    {selection_unavailable && <Alert type="warning" showIcon title="卡面批次已不可用，请重新选择。" />}
    {current && selected?.batch_id !== current.batch_id && <Alert type="info" showIcon title={`当前普通批次已可选 · ${label(current)}`}
      action={<Button disabled={pending} onClick={() => void submit(current.batch_id)}>切换至当前批次</Button>} />}
    <label htmlFor="card-batch">卡面批次<Select id="card-batch" value={selected?.batch_id} placeholder="选择可读取的批次" disabled={pending || !candidates.length}
      onChange={(batch) => void submit(batch)} options={candidates.map((item) => ({ value: item.batch_id, label: `${label(item)}${item.kind === 'anomaly' ? ' · 命名异常' : ''}` }))} /></label>
    {!options.length && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="当前范围缺少可用普通批次。" />}
    <Space wrap>
      <Button onClick={() => setShowNamed(!showNamed)} disabled={pending}>{showNamed ? '收起命名异常批次' : '查找命名异常批次'}</Button>
      <Button onClick={refresh} disabled={pending}>刷新批次</Button>
      <Button type="primary" loading={pending} disabled={!selected} onClick={() => void submit()}>确认需求卡</Button>
      {!!data.base_version_no && <Button onClick={() => setConfirmation(data.base_version_no ?? undefined)}>查看已确认版本</Button>}
    </Space>
    {confirmation && <ConfirmedCard key={confirmation} id={id} version={confirmation} />}
  </section>;
}

function ConfirmedCard({ id, version }: { id: string; version: number }) {
  const load = useCallback((signal: AbortSignal) => api.confirmedBatchCard(id, version, signal), [id, version]);
  const { data, error, refresh } = useResource(load, 10000);
  if (error) return <LoadFailure error={error} onRetry={refresh} />;
  if (!data) return <Loading />;
  const { data_batch: batch, available_batch_update: newer } = data;
  return <div className="batch-card-binding">
    <h3>确认版本 V{data.version_no}</h3>
    <p>已绑定 {label(batch)}</p>
    {newer && <Alert type="info" showIcon title={`已有新批次 · ${label(newer)}。本版本继续使用原清单。`} />}
    <Button size="small" onClick={refresh}>刷新确认版本</Button>
  </div>;
}
