import { Alert, Button, Empty, Input, Modal, Select, Space, Tag } from 'antd';
import { useCallback, useRef, useState } from 'react';
import { api, errorMessage, request, send } from './api';
import { diagnosisRoot, loadOptions, startIntake } from './diagnosis-api';
import type { Material, Mode } from './diagnosis-api';
import { MaterialPicker } from './DiagnosisMaterials';
import { useResource } from './resources';
import { LoadFailure, Loading, PageHeading } from './ui';

const sessionsPath = '/qa/sessions';
const formats = [
  { value: 'default', label: '默认格式' },
  { value: 'three_points', label: '三条要点' },
  { value: 'concise', label: '简洁回答' },
  { value: 'detailed', label: '详细说明' },
  { value: 'conclusion_first', label: '结论在前' },
  { value: 'evidence_first', label: '依据在前' },
];
const statusLabels: Record<string, string> = {
  answered: '已回答',
  generation_failed: '回答未生成',
  model_unavailable: '回答未生成 · 模型服务暂不可用',
  provider_authentication_failed: '回答未生成 · 模型服务认证失败',
  provider_permission_denied: '回答未生成 · 模型服务拒绝访问',
  provider_configuration_error: '回答未生成 · 模型配置有误',
  provider_balance_insufficient: '回答未生成 · 模型服务余额不足',
  provider_invalid_request: '回答未生成 · 模型服务拒绝请求参数',
  provider_content_refused: '回答未生成 · 模型服务拒绝生成此内容',
  price_unavailable: '回答未生成 · 缺少有效的模型单价',
  budget_paused: '额度不足，生成已暂停',
  scope_changed: '资料或权限已变化，请重新检索',
  answer_access_changed: '回答所用的部分依据已无法读取',
  insufficient_evidence: '已发布资料不足以确认答案',
  no_result: '当前范围内没有找到已发布依据',
  needs_verification: '已检索到资料，出处仍待核实',
  needs_clarification: '请选择问题所指的系统',
  indexing: '资料正在建立索引',
  sources_unavailable: '检索服务暂不可用',
  rerank_unavailable: '资料排序暂不可用',
  budget_unavailable: '检索上下文暂不可用',
  budget_exhausted: '当前上下文容量不足',
  running: '正在处理，可刷新查看进度',
  interrupted: '本次处理已中断',
};
const retryable = new Set([
  'generation_failed', 'budget_paused', 'scope_changed', 'indexing', 'sources_unavailable',
  'rerank_unavailable', 'budget_unavailable', 'needs_clarification', 'running', 'interrupted',
]);

type Source = { number: number; filename: string; version_no: number; excerpt: string; read_url: string; status: string };
type Option = { project_code: string; system_code: string; system_name: string; meaning: string; term: string };
type Attempt = { number: number; created_at: string; state: string; retrieval: string | null; sources: Source[] };
type Question = { id: string; query: string; state: string; answer: string | null; attempt: number; sources: Source[]; options: Option[]; history: Attempt[] };
type Session = { id: string; project_codes: string[]; preference: string; created_at: string };
type Conversation = Session & { questions: Question[] };
type Clause = {
  citation: Source & { location: { kind: string; lines?: number[]; paragraphs?: number[]; sheet?: string; cells?: string; areas?: { page: number }[] } };
  text: string;
  references: { region_id: string; label: string; read_url: string }[];
};

const loadSessions = (signal: AbortSignal) => request<Session[]>(sessionsPath, { signal });
const timestamp = new Intl.DateTimeFormat('zh-CN', { month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit' });

export function QuestionAnswering({ accountId, initialSessionId, onDiagnose }: {
  accountId: string; initialSessionId?: string; onDiagnose: (intakeId: string, sessionId: string) => void;
}) {
  const sessions = useResource(loadSessions);
  const projects = useResource(api.projects);
  const [active, setActive] = useState(initialSessionId);
  const [scope, setScope] = useState<string[]>([]);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState<string>();
  const selected = active ?? sessions.data?.[0]?.id;
  const projectNames = new Map(projects.data?.map((project) => [project.code, project.name]));

  async function startSession() {
    setCreating(true);
    setError(undefined);
    try {
      const created = await send<Session>(sessionsPath, { project_codes: scope }, { accountId });
      setActive(created.id);
      sessions.refresh();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setCreating(false);
    }
  }

  return <>
    <PageHeading title="通用问答" description="在当前授权范围内查询已发布资料。" />
    <section className="surface qa-toolbar" aria-label="问答会话">
      <Select aria-label="打开历史会话" placeholder="选择会话" className="qa-session-select"
        value={selected} onChange={setActive} loading={!sessions.data && !sessions.error}
        options={sessions.data?.map((entry) => ({
          value: entry.id,
          label: `${timestamp.format(new Date(entry.created_at))} · ${entry.project_codes.map((code) => projectNames.get(code) ?? code).join('、') || '全部已授权项目'}`,
        }))} />
      <Select aria-label="新会话项目范围" mode="multiple" placeholder="新会话范围 · 全部已授权项目"
        className="qa-project-select" maxCount={50} maxTagCount="responsive"
        value={scope} onChange={setScope} allowClear loading={!projects.data && !projects.error}
        options={projects.data?.map((project) => ({ label: project.name, value: project.code }))} />
      <Button type="primary" onClick={startSession} loading={creating}>新建会话</Button>
      {sessions.error && <LoadFailure error={sessions.error} onRetry={sessions.refresh} />}
      {projects.error && <LoadFailure error={projects.error} onRetry={projects.refresh} />}
      {error && <Alert type="error" message={error} showIcon />}
    </section>
    {selected ? <ConversationPanel key={selected} id={selected} accountId={accountId}
      projectNames={projectNames} onDiagnose={(intakeId) => onDiagnose(intakeId, selected)} /> :
      sessions.data && <div className="surface"><Empty description="新建会话后开始提问" /></div>}
  </>;
}

function ConversationPanel({ id, accountId, projectNames, onDiagnose }: {
  id: string; accountId: string; projectNames: Map<string, string>; onDiagnose: (intakeId: string) => void;
}) {
  const path = `${sessionsPath}/${id}`;
  const load = useCallback((signal: AbortSignal) => request<Conversation>(path, { signal }), [path]);
  const conversation = useResource(load, 10_000, true);
  const [query, setQuery] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>();
  const [reading, setReading] = useState<string>();
  const [suggested, setSuggested] = useState<Mode>();
  const [showMaterials, setShowMaterials] = useState(false);
  const pending = useRef<{ id: string; query: string }>(null);

  async function act(suffix: string, data: object, method?: string) {
    setBusy(true);
    setError(undefined);
    try {
      await send(path + suffix, data, { accountId, method });
      conversation.refresh();
      return true;
    } catch (failure) {
      setError(errorMessage(failure));
      return false;
    } finally {
      setBusy(false);
    }
  }

  async function ask() {
    const text = query.trim();
    if (!text) return;
    if (pending.current?.query !== text) pending.current = { id: crypto.randomUUID(), query: text };
    if (await act('/questions', pending.current)) {
      pending.current = null;
      setQuery('');
    }
  }

  async function route() {
    const text = query.trim();
    if (!text) return;
    setBusy(true);
    setError(undefined);
    try {
      const { mode } = await send<{ mode: Mode }>(`${diagnosisRoot}/recommend`, { text }, { accountId });
      if (mode === 'qa') await ask();
      else setSuggested(mode);
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  }

  async function diagnose() {
    setBusy(true);
    setError(undefined);
    try {
      const intake = await startIntake(accountId, query.trim(), id);
      onDiagnose(intake.id);
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      setBusy(false);
    }
  }

  if (conversation.error) return <LoadFailure error={conversation.error} onRetry={conversation.refresh} />;
  if (!conversation.data) return <Loading />;
  const { preference, questions, project_codes } = conversation.data;
  return <section className="surface qa-conversation" aria-label="当前会话">
    <div className="qa-toolbar">
      <span>当前范围 · {project_codes.map((code) => projectNames.get(code) ?? code).join('、') || '全部已授权项目'}</span>
      <Select aria-label="本会话回答格式" value={preference} disabled={busy}
        options={formats} onChange={(value) => void act('/preference', { preference: value }, 'PUT')} />
      <Button onClick={() => setShowMaterials(!showMaterials)}>{showMaterials ? '收起会话附件' : '会话附件'}</Button>
      <Button disabled={busy} onClick={() => void diagnose()}>转入正式诊断</Button>
      <Button onClick={conversation.refresh}>刷新会话</Button>
    </div>
    {showMaterials && <SessionMaterials sessionId={id} accountId={accountId} />}
    <div className="qa-thread" aria-live="polite">
      {questions.map((item) => <QuestionCard key={item.id} item={item} busy={busy} path={path}
        onRead={setReading} onRetry={(option) => void act(`/questions/${item.id}/retry`, {
          after: item.attempt, ...(option ? { option: { project_code: option.project_code, system_code: option.system_code } } : {}),
        })} />)}
    </div>
    <form className="qa-composer" onSubmit={(event) => { event.preventDefault(); void route(); }}>
      {error && <Alert type="error" message={error} showIcon />}
      {suggested && <Alert type="info" showIcon title={suggested === 'diagnosis' ? '建议先起草正式诊断需求卡' : '这条消息用于通用问答，还是正式诊断？'}
        action={<Space wrap>
          <Button disabled={busy} onClick={() => { setSuggested(undefined); void ask(); }}>继续通用问答</Button>
          <Button disabled={busy} type="primary" onClick={() => void diagnose()}>起草需求卡</Button>
        </Space>} />}
      <Input.TextArea aria-label="通用问答问题" autoSize={{ minRows: 2, maxRows: 6 }} maxLength={2000}
        placeholder="例如：谁维护本项目的里程碑字段？" value={query}
        disabled={busy} onChange={(event) => { setQuery(event.target.value); setSuggested(undefined); }} />
      <Button type="primary" htmlType="submit" loading={busy} disabled={!query.trim()}>发送问题</Button>
    </form>
    {reading && <ClauseReader key={reading} url={reading} onClose={() => setReading(undefined)} onRead={setReading} />}
  </section>;
}

function SessionMaterials({ sessionId, accountId }: { sessionId: string; accountId: string }) {
  const path = `${diagnosisRoot}/qa-sessions/${sessionId}/attachments`;
  const load = useCallback((signal: AbortSignal) => request<Material[]>(path, { signal }), [path]);
  const options = useResource(loadOptions);
  const materials = useResource(load, 10_000, true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function change(ids: string[]) {
    if (!materials.data || busy) return false;
    const previous = materials.data.map(({ id }) => id);
    setBusy(true);
    setError('');
    try {
      for (const id of previous.filter((id) => !ids.includes(id))) {
        await request(`${path}/${id}`, { method: 'DELETE', headers: { 'X-CXO-Account': accountId } });
      }
      for (const id of ids.filter((id) => !previous.includes(id))) {
        await send(path, { version_id: id }, { accountId });
      }
      return true;
    } catch (failure) {
      setError(errorMessage(failure));
      return false;
    } finally {
      materials.refresh();
      setBusy(false);
    }
  }
  return <section className="qa-toolbar" aria-label="问答会话附件">
    {error && <Alert type="error" showIcon title={error} />}
    {options.error && <LoadFailure error={options.error} onRetry={options.refresh} />}
    {materials.error && <LoadFailure error={materials.error} onRetry={materials.refresh} />}
    {options.data && materials.data && <MaterialPicker accountId={accountId} available={options.data.attachments}
      attached={materials.data} projects={options.data.projects} disabled={busy} onChange={change} />}
  </section>;
}
function QuestionCard({ item, busy, path, onRead, onRetry }: {
  item: Question; busy: boolean; path: string; onRead: (url: string) => void; onRetry: (option?: Option) => void;
}) {
  const [historyOpen, setHistoryOpen] = useState(false);
  return <article className="qa-question">
    <h2>{item.query}</h2>
    {item.answer ? <div className="qa-answer">{item.answer}</div> :
      <Alert showIcon type={item.state === 'running' ? 'info' : 'warning'} message={statusLabels[item.state] ?? '暂无法生成回答'} />}
    <Sources sources={item.sources} title={item.state === 'answered' ? '回答依据' : '检索结果'} onRead={onRead} />
    {item.options.length > 0 && <Space wrap>
      {item.options.map((option) => <Button key={`${option.project_code}/${option.system_code}/${option.term}/${option.meaning}`}
        disabled={busy} onClick={() => onRetry(option)}>{option.system_name} · {option.meaning}（{option.project_code}）</Button>)}
    </Space>}
    {retryable.has(item.state) && !item.options.length &&
      <Button disabled={busy} onClick={() => onRetry()}>{item.state === 'running' ? '检查并重试' : '重试'}</Button>}
    {item.history.length > 0 && <details className="qa-history" onToggle={(event) => setHistoryOpen(event.currentTarget.open)}>
      <summary>重试历史（{item.history.length} 次尝试）</summary>
      {historyOpen && <AttemptHistory key={item.attempt} path={path} questionId={item.id} onRead={onRead} />}
    </details>}
  </article>;
}

function AttemptHistory({ path, questionId, onRead }: { path: string; questionId: string; onRead: (url: string) => void }) {
  const load = useCallback(async (signal: AbortSignal) => {
    const conversation = await request<Conversation>(path, { signal });
    return conversation.questions.find((item) => item.id === questionId)?.history ?? [];
  }, [path, questionId]);
  const history = useResource(load, 10_000, true);
  if (history.error) return <LoadFailure error={history.error} onRetry={history.refresh} />;
  if (!history.data) return <Loading />;
  return <ol>
    {history.data.map((attempt) => <li key={attempt.number}>
      <strong>{statusLabels[attempt.state] ?? '暂无法生成回答'}</strong>
      <span className="muted"> · {timestamp.format(new Date(attempt.created_at))}</span>
      {attempt.retrieval && <Tag>{attempt.retrieval === 'reused' ? '复用检索' : '重新检索'}</Tag>}
      <Sources sources={attempt.sources} title="本次检索结果" onRead={onRead} />
    </li>)}
  </ol>;
}

function Sources({ sources, title, onRead }: { sources: Source[]; title: string; onRead: (url: string) => void }) {
  if (!sources.length) return null;
  return <section className="qa-sources" aria-label={title}>
    <h3>{title}</h3>
    <ul>
      {sources.map((source) => <li key={source.number}>
        <div><strong>[{source.number}] {source.filename}</strong><Tag>v{source.version_no}</Tag>
          {source.status === 'needs_verification' && <Tag color="orange">出处待核实</Tag>}
          <Button type="link" size="small" onClick={() => onRead(source.read_url)}>查看原文</Button>
        </div>
        <p>{source.excerpt}</p>
      </li>)}
    </ul>
  </section>;
}

function ClauseReader({ url, onClose, onRead }: { url: string; onClose: () => void; onRead: (url: string) => void }) {
  const load = useCallback((signal: AbortSignal) => request<Clause>(url.replace(/^\/api\/v1(?=\/)/, ''), { signal }), [url]);
  const clause = useResource(load, 10_000, true);
  const data = clause.data;
  const location = data?.citation.location;
  const pages = location?.areas && [...new Set(location.areas.map((area) => area.page))].join('、');
  return <Modal open title={data ? `${data.citation.filename} · v${data.citation.version_no}` : '条款原文'}
    onCancel={onClose} footer={<Button onClick={onClose}>关闭</Button>}>
    {clause.error ? <LoadFailure error={clause.error} onRetry={clause.refresh} /> : !data ? <Loading /> : <>
      <Space wrap>
        {location?.lines && <Tag>行 {location.lines.join('–')}</Tag>}
        {location?.paragraphs && <Tag>段 {location.paragraphs.join('–')}</Tag>}
        {location?.cells && <Tag>{location.sheet} · {location.cells}</Tag>}
        {pages && <Tag>页 {pages}</Tag>}
      </Space>
      <blockquote>{data.citation.excerpt}</blockquote>
      <div className="qa-clause">{data.text}</div>
      {data.references.map((reference) => <Button key={reference.region_id} type="link"
        onClick={() => onRead(reference.read_url)}>{reference.label}</Button>)}
    </>}
  </Modal>;
}
