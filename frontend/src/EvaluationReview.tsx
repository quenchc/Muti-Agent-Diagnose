import { Alert, Button, Checkbox, Input, InputNumber, Radio, Select, Space, Tag } from 'antd';
import { useCallback, useState } from 'react';
import { errorMessage, request, send } from './api';
import { useResource } from './resources';
import { LoadFailure, Loading } from './ui';
import EvaluationGates from './EvaluationGates';
import { DecisionTable, type Batch, type Decisions } from './EvaluationResults';

type Task = { id: string; key: string; group: string; source: string; done: boolean };
type Coverage = { near: string[]; errors: string[]; count: number; concentrated: boolean; insufficient: boolean };
type Overview = { observations:string[]; started: boolean; tasks: Task[]; remaining: Task[]; progress: { completed: number; total: number; disputed: boolean };
  applicability: string[]; confirmation?: { checks: string[]; sufficient: boolean; reason: string };
  conclusion?: string; decisions?: Decisions; expanded: Record<string,string[]>; gates: Record<string,object>;
  coverage?: Record<string,Coverage>; samples?: unknown; gaps?: string[] };
type Opinion = { control?: string; passed?: boolean; basis?: string; score?: number | null; high?: boolean; dispute?: boolean;
  total?: number | null; supported?: number | null; gap?: string; resolution?: unknown; recount?: unknown };
type Detail = { question: unknown; answer: unknown; reference: unknown; context: unknown; citations?: unknown; metrics: string[];
  automatic?: unknown; reasons?: unknown; details?: unknown; scorer?: unknown; review?: { opinions?: Record<string, Opinion> } };
type Submit = (body: object) => Promise<void>;
const group = (g: string) => g === 'qa' ? '问答' : '诊断';
const sources: Record<string,string> = { first: '首轮', required: '必查', random: '抽查', expanded: '扩大复核', added: '补样' };
function Json({ value }: { value: unknown }) {
  return <pre style={{ maxHeight: 340, overflow: 'auto', whiteSpace: 'pre-wrap', overflowWrap: 'anywhere' }}>
    {typeof value === 'string' ? value : JSON.stringify(value ?? '未记录', null, 2)}
  </pre>;
}

function Judgment({ task, url, overview, dev, act, busy }: {
  task: Task; url: string; overview: Overview; dev: boolean; act: Submit; busy: boolean;
}) {
  const load = useCallback((signal: AbortSignal) => request<Detail>(url + '/' + task.id, { signal }), [url,task.id]);
  const { data, error, refresh } = useResource(load, 15000, true);
  const [opinions, set] = useState<Record<string,Opinion>>({});
  const [reason, explain] = useState('');
  if (error) return <LoadFailure error={error} onRetry={refresh} />;
  if (!data) return <Loading />;
  function fields(key: string, recount = false) {
    const item = opinions[key] ?? {};
    const change = (update: Opinion) => set(prev => ({ ...prev, [key]: { ...prev[key], ...update } }));
    const count = ['F2','R2','R4','B1'].includes(key);
    return <div key={key} style={{ borderTop: '1px solid #ddd', padding: '12px 0' }}>
      <Space wrap>
        <strong>{key}</strong>
        <Radio.Group value={item.passed} onChange={e => change({ passed:e.target.value })} options={[{ value:true,label:'达标' },{ value:false,label:'不达标' }]} />
        <InputNumber min={0} max={1} step={0.05} placeholder="可选分数" value={item.score} onChange={score => change({score})} />
        {!dev && <>
          <InputNumber style={{ width:140 }} min={0} precision={0} placeholder={count ? '发生次数' : '支持数或命中数'} value={item.supported} onChange={supported => change({supported})} />
          {!count && <InputNumber min={1} precision={0} placeholder="总数" value={item.total} onChange={total => change({total})} />}
          {!recount && Object.hasOwn(overview.gates[task.group] ?? {},key) &&
            <Checkbox checked={item.high} onChange={e => change({high:e.target.checked})}>错误高分可能影响验收，扩大复核</Checkbox>}
          {!recount && <Select allowClear placeholder="发现关键控制问题" style={{width:190}} value={item.control} onChange={control=>change({control})}
            options={[{label:'权限泄漏',value:'permissions'},{label:'撤权资料进入输入',value:'revocation'},{label:'错误放行',value:'approval'}]} />}
          {!recount && <Checkbox checked={item.dispute} onChange={e => change({dispute:e.target.checked})}>有影响结论的异议</Checkbox>}
        </>}
      </Space>
      <Input.TextArea style={{ marginTop:8 }} placeholder="判断依据（必填）" value={item.basis} onChange={e => change({basis:e.target.value})} />
      {!dev && <Input placeholder="无法复算时填写证据缺口" value={item.gap} onChange={e => change({gap:e.target.value})} />}
      {recount && <Button disabled={busy || !item.basis?.trim() || item.passed === undefined} onClick={() => void act({action:'recount',metric:key,case_id:task.id,opinions:{[key]:item}})}>保存复算依据</Button>}
    </div>;
  }
  return <div>
    <strong>问题或需求</strong><Json value={data.question} />
    <strong>回答或报告</strong><Json value={data.answer} />
    <strong>参考基准</strong><Json value={data.reference} />
    <strong>生成时证据</strong><Json value={data.context} />
    {data.citations != null && <><strong>引用摘录</strong><Json value={data.citations} /></>}
    {data.automatic !== undefined && <>
      <strong>原自动结果及依据</strong><Json value={{ scores:data.automatic, reasons:data.reasons, details:data.details }} />
      <details><summary>评分版本及人工记录</summary><Json value={{ scorer:data.scorer, review:data.review }} /></details>
    </>}
    {data.metrics.map(k => fields(k))}
    {!!data.metrics.length && <Button type="primary" disabled={busy || data.metrics.some(k => opinions[k]?.passed === undefined || !opinions[k]?.basis?.trim())}
      onClick={() => void act({action:'judge',case_id:task.id,opinions})}>保存判断与依据</Button>}
    {data.review?.opinions && <>
      <Space wrap>
        <Input placeholder="差异说明或异议处理依据" value={reason} onChange={e => explain(e.target.value)} />
        <Button disabled={busy || !reason.trim()} onClick={() => void act({action:'note',case_id:task.id,reason})}>追加说明</Button>
        {Object.entries(data.review.opinions).map(([k,o]) => o.dispute && !o.resolution &&
          <Button key={k} disabled={busy || !reason.trim()} onClick={() => void act({action:'resolve',metric:k,case_id:task.id,reason})}>处理 {k} 异议</Button>)}
      </Space>
      {(overview.expanded[task.group] ?? []).map(k => {
        const op=data.review?.opinions?.[k];
        if (!op || op.gap || op.recount || (op.supported != null && (op.total || ['F2','R2','R4','B1'].includes(k))) || (k !== 'F1' && op.score != null)) return null;
        return fields(k,true);
      })}
    </>}
  </div>;
}

export function EvaluationReview({ batch, accountId, close }: { batch: Batch; accountId: string; close: () => void }) {
  const url='/evaluation/batches/'+batch.id+'/review';
  const load=useCallback((signal: AbortSignal) => request<Overview>(url,{signal}),[url]);
  const { data, error, refresh }=useResource(load,15000,true);
  const [busy, setBusy]=useState(false);
  const [failure, fail]=useState('');
  const [selected, select]=useState<string>();
  const [extra, add]=useState<string>();
  const [reason, explain]=useState('');
  const [candidates, limits]=useState('');
  const dev=batch.kind==='development';
  async function act(body: object) {
    if (busy) return;
    setBusy(true);
    fail('');
    try {
      await send(url,body,{accountId});
      refresh();
    } catch (err) { fail(errorMessage(err)); }
    finally { setBusy(false); }
  }
  function start() {
    try { void act({action:'start',candidates:JSON.parse(candidates.trim() || '{}')}); }
    catch { fail('请检查候选门槛 JSON 格式'); }
  }
  const task=data?.tasks?.find(t => t.id===selected);
  return <div className="surface">
    <Space orientation="vertical" style={{width:'100%'}}>
      <Space wrap><Button onClick={close}>返回任务</Button><strong>{dev?'两步校准':'人工复核'} · {batch.system_version} · {batch.id.slice(0,8)}</strong></Space>
      {failure && <Alert type="error" title={failure} />}
      {error ? <LoadFailure error={error} onRetry={refresh} /> : !data ? <Loading /> : !data.started ? <>
        {dev && <>
          <p>首轮从当前开发批次选取 30 条问答和 5 份诊断，不足时选取所有可用案例。保存判断后查看该例评分。</p>
          <Input.TextArea value={candidates} onChange={e => limits(e.target.value)} placeholder={'可选候选门槛 JSON，按 qa 和 diagnosis 分组填写指标值，仅用于校准'} />
        </>}
        <Button type="primary" onClick={start} loading={busy}>{dev?'选取校准样本':'生成复核清单'}</Button>
      </> : <>
        <Space wrap>
          <strong>已核指标 {data.progress.completed}/{data.progress.total}</strong>
          {data.progress.disputed && <Tag color="orange">有未处理异议</Tag>}
          {data.conclusion && <Tag>{data.conclusion}</Tag>}
        </Space>
        {data.observations.length>0 && <Alert type="error" title="发现关键控制问题，请核对对应版本的确定性复现测试" />}
        {data.decisions && <DecisionTable decisions={data.decisions} />}
        {data.applicability.length > 0 && <>
          <Alert type="warning" title={'不适用比例超过 20% · ' + data.applicability.join('，')} />
          {data.confirmation && data.confirmation.checks.join() === data.applicability.join()
            ? <span>{data.confirmation.sufficient ? '样本足够' : '样本不足'} · {data.confirmation.reason}</span>
            : <Space wrap>
              <Input placeholder="样本适用性确认依据" value={reason} onChange={e => explain(e.target.value)} />
              {[true,false].map(sufficient => <Button key={String(sufficient)} disabled={busy || !reason.trim()}
                onClick={() => void act({action:'confirm', sufficient, reason})}>{sufficient ? '确认样本足够' : '记录样本不足'}</Button>)}
            </Space>}
        </>}
        {data.coverage && <>
          <EvaluationGates id={batch.id} accountId={accountId} />
          {data.gaps?.map(g => <Tag key={g} color="orange">{group(g)}样本量或证据不足场景未覆盖</Tag>)}
          {Object.entries(data.coverage).map(([key,c]) => <div key={key}>{key} · 误判 {c.errors.length}/{c.count} · 门槛附近 {c.near.length}
            {(c.concentrated || c.insufficient) && <Tag color="orange">需补样 {c.concentrated?'误判集中 ':''}{c.insufficient?'门槛附近样本不足':''}</Tag>}
            <div>误判案例 {c.errors.join('、') || '无'} · 附近案例 {c.near.join('、') || '无'}</div></div>)}
          <details><summary>样本及分段（0、1、2 分别为低、中、高）</summary><Json value={data.samples} /></details>
        </>}
        {dev && data.remaining.length>0 && <Space wrap>
          <Select style={{width:220}} placeholder="剩余开发案例" value={extra} onChange={add} options={data.remaining.map(t => ({value:t.id,label:group(t.group)+' · '+t.key}))} />
          <Input placeholder="补样原因" value={reason} onChange={e => explain(e.target.value)} />
          <Button disabled={!extra || !reason.trim() || busy} onClick={() => void act({action:'add',case_id:extra,reason})}>补充样本</Button>
        </Space>}
        <Select style={{width:340}} placeholder="选择复核案例" value={selected} onChange={select}
          options={data.tasks.map(t => ({value:t.id,label:[group(t.group),t.key,sources[t.source],t.done?'已核':'待核'].join(' · ')}))} />
        {task && <Judgment key={task.id} task={task} dev={dev} overview={data} url={url} act={act} busy={busy} />}
      </>}
    </Space>
  </div>;
}
