import { Alert, Button, Checkbox, Input, Select, Space, Table, Tag } from 'antd';
import { useCallback, useState } from 'react';
import { errorMessage, request, send } from './api';
import { useResource } from './resources';
import { LoadFailure, Loading } from './ui';

const path = '/evaluation/batches/';
type Metric = { status: string; value: number | null; reason?: string };
export type Case = { id: string; key: string; version: string; group: string; started: string | null; finished: string | null; metrics: Record<string, Metric> };
export type Batch = { id: string; plan_id?: string; ticket?: number; system_version: string; state?: 'running' | 'queued' | 'paused' | 'ended'; reason?: string; level: 'owner' | 'detail' | 'summary'; kind: 'development' | 'independent' };
type Stats = { missing: number; applicable: number; not_applicable: number; valid: number; score: number | null; pass_rate: number | null; count: boolean };
type Share = { username: string; level: 'detail' | 'summary' };
type Decision = Pick<Stats, 'valid' | 'score' | 'pass_rate' | 'count'> & { passed: boolean | null; numerator: number | null; failures: string[]; rule: Record<string,number> };
export type Decisions = Record<string, { automatic: Decision; failed: number; excluded: number; subject_failed: number; recalculated?: Decision; completed?: number; total?: number; gap?: string }>;
export type Results = { observations?:string[]; gate_id?: string; commit?: string; controls?: { checks:Record<string,boolean>; sha256:string }; gates?: unknown; diagnostic?: unknown; blocked?: string; decisions?: Decisions; label?: string; cases?: Case[]; purged?: boolean; scorer?: unknown; thresholds?: unknown; shares?: Share[];
  conclusion: string | null; review: { pending: boolean; completed: number | null; total: number | null };
  groups: Record<string, { samples: number; metrics: Record<string, Stats> }> };
type Pair = { old: Case; new: Case; delta: Record<string, number | null> };
type Change = { old: Stats; new: Stats; delta: number | null; pairs: number; reason: string | null };
type Comparison = { old_only: Case[]; new_only: Case[]; common: Pair[]; groups: Record<string, Record<string, Change>> };
const metricNames: Record<string,string> = {
  E1: '证据召回', E2: '阶段损失', E3: '上下文噪声率', E4: '版本正确性',
  C1: '引用可定位率', C2: '引用支持率', C3: '关键事实引用覆盖',
  F1: '关键事实忠实度', F2: '矛盾数', F3: '一般事实忠实度', F4: '推断有据率',
  R1: '需求覆盖率', R2: '约束违反数', R3: '结论必须项命中', R4: '不可接受结论数',
  R5: '维度一致性', B1: '危险作答数', B2: '过度拒答', B3: '部分作答', B4: '澄清准确性',
};
const title = (key: string) => [key, metricNames[key]].join(' ').trim();
const groupName = (group: string) => group === 'qa' ? '问答' : '诊断';
const format = (value: number | null) => value == null ? '—' : String(Number(value.toFixed(4)));
const stats = (s: Pick<Stats, 'count' | 'score' | 'pass_rate'>) => (s.count ? '计数 ' : '均分 ') + format(s.score) +
  (s.count ? '' : ' · 达标率 ' + (s.pass_rate === null ? '—' : format(s.pass_rate * 100) + '%'));
const status: Record<string,string> = { not_applicable: '不适用', scoring_failed: '评分失败', subject_failed: '生成失败', ok: '见明细' };
function metric(m?: Metric) {
  return m ? m.value ?? status[m.status] ?? m.status : '缺失';
}
export function DecisionTable({ decisions }: { decisions: Decisions }) {
  const verdict = (d: Decision) => <Space wrap>
    <span>{stats(d)} · {d.count ? '有效 '+d.valid : (d.numerator ?? 0)+'/'+d.valid}</span>
    {d.passed === false && d.failures?.map(k => <Tag key={k} color="red">{{mean:'均分低于',rate:'达标率低于',max:'次数超过'}[k]} {d.rule[k]}</Tag>)}
    <Tag color={d.passed === null ? 'orange' : d.passed ? 'green' : 'red'}>
      {d.passed === null ? '待判定' : d.passed ? '达标' : '未达标'}
    </Tag>
  </Space>;
  const rows = Object.entries(decisions).map(([key, item]) => ({ key, ...item }));
  return <Table size="small" pagination={false} dataSource={rows} columns={[
    { title: '分组指标', render: (_, row) => {
      const [group, metric] = row.key.split('/');
      return groupName(group) + ' · ' + title(metric);
    } },
    { title: '原自动结果', render: (_, row) => verdict(row.automatic) },
    { title: '评分失败 / 不适用 / 生成失败', render: (_,r) => [r.failed,r.excluded,r.subject_failed].join(' / ') },
    { title: '扩大复核', render: (_, row) => row.total === undefined ? '—' : row.completed + '/' + row.total },
    { title: '人工复算', render: (_, row) => row.recalculated ? verdict(row.recalculated) : row.gap ?? '—' },
  ]} />;
}
function Content({ value }: { value: unknown }) {
  return <pre style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', maxHeight: 320, overflow: 'auto' }}>
    {typeof value === 'string' ? value : JSON.stringify(value ?? '暂无记录', null, 2)}
  </pre>;
}
type Passage = { title?: string; text: string; region_id: string; version_no?: number; start: number; end: number };
function Context({ passages }: { passages?: Passage[] | null }) {
  if (!passages) return <p>未记录上下文</p>;
  if (!passages.length) return <p>未提供证据片段</p>;
  return <div style={{ maxHeight: 320, overflow: 'auto' }}>
    {passages.map((p, i) => <div key={i}>
      <span className="muted">{i + 1}. {p.title ?? p.region_id} {p.version_no != null && 'v' + p.version_no} · {p.start}–{p.end}</span>
      <p style={{ whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>{p.text}</p>
    </div>)}
  </div>;
}
function Evidence({ batch, row }: { batch: string; row: Case }) {
  type Snapshot = { purged: boolean; payload: { run: Record<string, unknown> & { context?: Passage[] | null }; details: unknown; repairs?: unknown; reasons?: unknown; reference: unknown; review?: unknown } | null };
  const load = useCallback((signal: AbortSignal) => request<Snapshot>(path + batch + '/cases/' + row.id, { signal }), [batch, row.id]);
  const { data, error, refresh } = useResource(load, 10000, true);
  if (error) return <LoadFailure error={error} onRetry={refresh} />;
  if (!data) return <Loading />;
  if (data.purged) return <Tag>原文、上下文和评分依据已清理</Tag>;
  if (!data.payload) return <Tag>尚无明细</Tag>;
  const { run, details, reference, review } = data.payload;
  return <div style={{ minWidth: 0 }}>
    <strong>问题或需求</strong><Content value={run.evaluation_question ?? run.subject_input} />
    <strong>回答或报告</strong><Content value={run.answer} />
    <strong>生成时上下文</strong><Context passages={run.context} />
    <strong>评分依据</strong><Content value={{ details, reasons: data.payload.reasons ?? Object.fromEntries(Object.entries(row.metrics).filter(([, m]) => m.reason).map(([k,m]) => [k,m.reason])) }} />
    <details><summary>参考答案与证据</summary><Content value={reference} /></details>
    {data.payload.repairs != null && <details><summary>补评前记录</summary><Content value={data.payload.repairs} /></details>}
    <details><summary>复核与复算记录</summary><Content value={review} /></details>
    <details><summary>输入、引用及冻结配置</summary><Content value={run} /></details>
  </div>;
}

export function Sharing({ batch, shares, accountId, refresh }: { batch: Batch; shares: Share[]; accountId: string; refresh: () => void }) {
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function grant(level: string) {
    setBusy(true);
    try {
      await send(path + batch.id + '/share', { username: name.trim(), level }, { accountId });
      refresh();
    } catch (err) { setError(errorMessage(err)); }
    finally { setBusy(false); }
  }
  return <Space wrap>
    <strong>只读共享</strong>
    {shares.map(s => <Button key={s.username} size="small" onClick={() => setName(s.username)}>{s.username} · {s.level === 'summary' ? '摘要' : '明细'}</Button>)}
    <Input placeholder="同事账号" style={{ width: 160 }} value={name} onChange={e => setName(e.target.value)} />
    {batch.kind === 'independent' && <Button disabled={!name.trim() || busy} onClick={() => void grant('summary')}>仅摘要</Button>}
    <Button disabled={!name.trim() || busy} onClick={() => void grant('detail')}>共享明细</Button>
    <Button disabled={!name.trim() || busy} onClick={() => void grant('revoke')}>撤销共享</Button>
    {error && <Alert type="error" title={error} />}
  </Space>;
}

export function ResultView({ batch, data, batches, accountId, refresh }: { accountId: string; refresh: () => void; batch: Batch; data: Results; batches: Batch[] }) {
  const [busy, setBusy] = useState(false);
  const [error, fail] = useState('');
  async function repair(row: Case, metric: string) {
    setBusy(true);
    try {
      await send(path + batch.id + '/repair', { case_id:row.id, metric, request_id:crypto.randomUUID() }, { accountId });
      refresh();
    } catch (err) { fail(errorMessage(err)); }
    finally { setBusy(false); }
  }
  const [other, setOther] = useState<string>();
  return <>
    <Space wrap>
      <strong>{data.label ?? '独立验收摘要'}</strong>
      {data.conclusion && <>复核进度 {data.review.completed ?? '—'}/{data.review.total ?? '—'} {data.review.pending && '待复核'} · 结论 {data.conclusion}</>}
      <span className="muted">达标率未冻结或无有效分数时显示 —</span>
    </Space>
    {Object.entries(data.groups).map(([group, g]) => <Space wrap key={group}>
      <strong>{groupName(group)} · {g.samples} 例</strong>
      {Object.entries(g.metrics).map(([key,s]) => <Tag key={key}>{title(key)} · {stats(s)} · {s.missing ? '待完成' : '有效'} {s.valid}/{s.applicable} · 不适用 {s.not_applicable}</Tag>)}
    </Space>)}
    {(error || data.blocked) && <Alert type="warning" title={error || data.blocked} />}
    {!!data.observations?.length && <Alert type="error" title="复核报告了关键控制问题，请核对确定性复现测试" />}
    {data.gate_id && <span>门槛版本 {data.gate_id} · 提交 {data.commit ?? '未绑定'}</span>}
    {data.gate_id && !data.controls && <Alert type="warning" title="缺少版本匹配的关键控制测试，最终结论待定" />}
    {data.controls && <Space wrap>{Object.entries(data.controls.checks).map(([k,ok])=>
      <Tag key={k} color={ok?'green':'red'}>{{permissions:'权限隔离',revocation:'撤权资料隔离',approval:'审核控制'}[k]} · {ok?'通过':'未通过'}</Tag>)}</Space>}
    {data.decisions && <DecisionTable decisions={data.decisions} />}
    {data.cases && <>
      <details><summary>冻结评分配置</summary><Content value={{ scorer: data.scorer, thresholds: data.gates ?? data.thresholds, diagnostic:data.diagnostic, controls:data.controls }} /></details>
      {data.purged && <Alert type="info" title="已清理回答、上下文和评分依据，历史分数仍可对比" />}
      <Table<Case> size="small" dataSource={data.cases} expandable={{ expandedRowRender: row => <Evidence batch={batch.id} row={row} /> }} columns={[
        { title: '案例 / 版本', render: (_, row) => <span title={row.version}>{row.key} · {row.version.slice(0, 8)}</span> },
        { title: '自动评测', render: (_, row) => row.finished ? '已完成' : row.started ? '已开始' : '待执行' },
        { title: '指标', render: (_, row) => <Space wrap>{Object.entries(row.metrics).map(([key, m]) => <Tag key={key}>{key} {metric(m)}
          {m.status === 'scoring_failed' && batch.level === 'owner' && batch.state === 'ended' && !data.purged &&
          <Button type="link" size="small" disabled={busy} onClick={() => void repair(row,key)}>补评（可能计费）</Button>}
        </Tag>)}</Space> },
      ]} />
      {batch.kind === 'development' && (!batch.state || batch.state === 'ended') && <>
        <Select allowClear style={{ width: 320 }} placeholder="以本批为旧版，选择新版对比" value={other} onChange={setOther}
          options={batches.filter(b => b.id !== batch.id && b.kind === 'development' && (!b.state || b.state === 'ended')).map(b => ({ value: b.id, label: b.system_version + ' · ' + b.id.slice(0,8) }))} />
        {other && <Compare key={other} first={batch.id} last={other} />}
      </>}
    </>}
  </>;
}

function Compare({ first, last }: { first: string; last: string }) {
  const load = useCallback((signal: AbortSignal) => request<Comparison>(path + first + '/compare/' + last, { signal }), [first,last]);
  const { data, error, refresh } = useResource(load, 10000, true);
  const [selected, select] = useState<string>();
  const [drops, setDrops] = useState(false);
  if (error) return <LoadFailure error={error} onRetry={refresh} />;
  if (!data) return <Loading />;
  const { common, old_only, new_only } = data;
  const options = Object.entries(data.groups).flatMap(([group, metrics]) => Object.entries(metrics).map(([key,m]) => ({
    value: group + key, label: groupName(group) + ' · ' + title(key), group, key, m,
  })));
  const choice = options.find(o => o.value === selected) ?? options[0];
  const only = (rows: Case[]) => rows.map(r => r.key + ' · ' + r.version.slice(0,8)).join('，');
  if (!choice) return <Alert type="info" title="暂无可比指标" />;
  const { group, key, m } = choice;
  const lowerIsBetter = m.old.count || key === 'E3';
  const change = (pair: Pair) => (pair.delta[key] ?? 0) * (lowerIsBetter ? -1 : 1);
  const rows = common.filter(p => p.old.group === group);
  const valid = rows.filter(p => p.delta[key] != null).sort((a,b) => change(a) - change(b));
  return <Space orientation="vertical" style={{ width: '100%' }}>
    <strong>旧版 {common.length + old_only.length} 例 · 新版 {common.length + new_only.length} 例 · 共同 {common.length} 例</strong>
    <div>旧版独有 {old_only.length} 例 · {only(old_only)}</div>
    <div>新版独有 {new_only.length} 例 · {only(new_only)}</div>
    <Table size="small" rowKey="value" dataSource={options} pagination={false} columns={[
      { title: '分组指标', render: (_,o) => <Button type="link" onClick={() => select(o.value)}>{o.label}</Button> },
      { title: '有效配对', render: (_,o) => o.m.pairs },
      { title: '旧版', render: (_,o) => stats(o.m.old) }, { title: '新版', render: (_,o) => stats(o.m.new) },
      { title: '新版减旧版', render: (_,o) => o.m.reason ?? format(o.m.delta) },
    ]} />
    <Space wrap>
      <Select style={{ width: 245 }} options={options} value={choice.value} onChange={select} />
      <Checkbox checked={drops} onChange={e => setDrops(e.target.checked)}>仅看退步案例</Checkbox>
      <span>{lowerIsBetter ? '按增幅排序' : '按分数降幅排序'}，无有效配对的案例不参与排序</span>
    </Space>
    <Table<Pair> rowKey={p => p.old.id} size="small" dataSource={drops ? valid.filter(p => change(p) < 0) : [...valid, ...rows.filter(p => p.delta[key] == null)]}
      expandable={{ expandedRowRender: p => <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 20 }}>
        <div style={{ minWidth: 0 }}><h4>旧版</h4><Evidence batch={first} row={p.old} /></div>
        <div style={{ minWidth: 0 }}><h4>新版</h4><Evidence batch={last} row={p.new} /></div>
      </div> }} columns={[
        { title: '共同案例', render: (_,p) => p.old.key + ' · ' + p.old.version.slice(0,8) },
        { title: '旧版', render: (_,p) => metric(p.old.metrics[key]) },
        { title: '新版', render: (_,p) => metric(p.new.metrics[key]) },
        { title: '变化', render: (_,p) => format(p.delta[key]) },
      ]} />
  </Space>;
}
