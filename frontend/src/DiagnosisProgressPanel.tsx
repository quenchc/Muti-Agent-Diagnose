import { Alert, Button, Tag } from 'antd';
import type { ReactNode } from 'react';
import type { Clarification } from './diagnosis-api';
import { taskReasons, taskStates } from './diagnosis-lifecycle';
import { useDiagnosisProgress } from './diagnosis-progress';
import type { Evidence, ProgressEvent } from './diagnosis-progress';

const experts: Record<string, string> = { solutions: '方案专家', assets: '数据资产专家', compliance: '安全合规专家' };
const tools: Record<string, string> = { knowledge: '知识检索', assets: '资产查询', quality: '质量检查', statistics: '统计查询' };
const statuses: Record<string, string> = {
  assigned: '已分配', running: '执行中', completed: '已完成', waiting: '等待处理', failed: '失败',
  ok: '完成', no_result: '无结果', forbidden: '权限不足', insufficient: '依据不足', no_progress: '无有效进展',
};
export function DiagnosisWorkspace({ conversation, children, wide = false }: {
  conversation: ReactNode; children: ReactNode; wide?: boolean;
}) {
  return <div className={wide ? 'diagnosis-workspace diagnosis-wide' : 'diagnosis-workspace'}>
    <div className="diagnosis-dialogue" id="diagnosis-dialogue" hidden={wide}>{conversation}</div>
    <div className="diagnosis-stage">{children}</div>
  </div>;
}

export function DiagnosisConversation({ messages, clarifications = [], children }: {
  messages: string[]; clarifications?: Clarification[]; children?: ReactNode;
}) {
  return <section className="surface batch-card diagnosis-conversation" aria-label="诊断会话">
    <h2>诊断会话</h2>
    {messages.length + clarifications.length === 0 && <p className="muted">补充需求后，可在这里对照原话。</p>}
    {messages.map((value, index) => <div className="diagnosis-message" key={index}>
      <span className="muted">你的需求</span><p>{value}</p>
    </div>)}
    {clarifications.map((item) => <div className="diagnosis-message" key={item.id}>
      <span className="muted">诊断澄清</span><p>{item.text}</p>
      {item.reply !== null && <><span className="muted">你的回复</span><p>{item.reply}</p></>}
    </div>)}
    {children}
  </section>;
}

function EvidenceList({ items }: { items?: Evidence[] }) {
  if (!items?.length) return null;
  return <ul className="diagnosis-evidence" aria-label="当前可读的证据">
    {items.map(({ key, title, read_url }) => <li key={key}><a href={read_url} target="_blank" rel="noreferrer">{title}</a></li>)}
  </ul>;
}

function description(value: ProgressEvent) {
  const status = statuses[value.status ?? ''] ?? '';
  switch (value.kind) {
    case 'submitted': return '已确认需求并提交诊断';
    case 'status': return [taskStates[value.state ?? ''] ?? value.state, taskReasons[value.reason ?? '']].filter(Boolean).join(' · ');
    case 'expert': return `${experts[value.expert ?? '']} · ${status}`;
    case 'tool': return [
      experts[value.expert ?? ''], tools[value.tool ?? ''], status,
      value.count !== undefined ? `${value.count} 项` : '',
    ].filter(Boolean).join(' · ');
    case 'lookup': return `第 ${value.round} 轮补查 · ${status}`;
    case 'retry': return [`第 ${value.attempt} 次尝试`, taskReasons[value.reason ?? '']].filter(Boolean).join(' · ');
    case 'clarification': return value.status === 'requested' ? '诊断发起澄清' : '已回复诊断澄清';
    case 'report': return `报告 V${value.report?.version_no} 已就绪`;
  }
}

export function DiagnosisProgressPanel({ stream }: { stream: ReturnType<typeof useDiagnosisProgress> }) {
  const { snapshot, events, gaps, connection, resumedAfter } = stream;
  const progress = snapshot?.progress;
  const permitted = new Set(snapshot?.visible_evidence_keys);
  function evidenceFor(sequence: number, items?: Evidence[]) {
    if (connection !== 'live' || !snapshot) return [];
    return items?.filter(({ key }) => sequence > snapshot.evidence_through || permitted.has(key));
  }
  return <section className="surface batch-card" aria-label="实时进度">
    <div className="intake-actions"><h2>实时进度</h2>
      <Tag color={connection === 'live' ? 'green' : 'default'}>
        {connection === 'live' ? '已连接' : connection === 'reconnecting' ? '正在重连' : '正在连接'}
      </Tag>
    </div>
    {connection === 'live' && progress?.timeline?.length && progress.report ? (
      <section className="revision-story" aria-label="方案变更时间线">
        <h3>为什么改方案</h3>
        <ol>{progress.timeline.map((step, index) => <li key={index}>{step}</li>)}</ol>
        <p className="muted">在报告 V{progress.report.report.version_no} 第三章查看各版依据和审核责任。</p>
      </section>
    ) : null}
    {progress?.experts && <ul className="diagnosis-experts" aria-label="专家状态">
      {Object.entries(progress.experts).map(([expert, state]) =>
        <li key={expert}>{experts[expert]} <Tag>{statuses[state]}</Tag></li>)}
    </ul>}
    {progress?.tool && <div><strong>{description(progress.tool)}</strong>
      <EvidenceList items={connection === 'live' ? progress.tool.evidence : []} /></div>}
    {progress?.lookup && <p>{description(progress.lookup)}</p>}
    {progress?.retry && <p>{description(progress.retry)}</p>}
    {gaps.length > 0 && <Alert type="warning" showIcon title="部分历史进度已不可用"
      description={gaps.map(({ from, to }) => from === to ? String(from) : `${from}–${to}`).join('、')} />}
    {resumedAfter > 0 && <div><Button size="small" onClick={stream.replayAll}>读取已保留的全部进度</Button></div>}
    {events.length > 0 && <ol className="diagnosis-events" aria-label="任务进度历史" aria-live="polite">
      {events.map(({ sequence, value }) => <li key={sequence} data-sequence={sequence}>
        <span className="muted">#{sequence}</span> {description(value)}
        <EvidenceList items={evidenceFor(sequence, value.evidence)} />
      </li>)}
    </ol>}
  </section>;
}
