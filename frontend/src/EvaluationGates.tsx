import { Alert, Button, Checkbox, Input, InputNumber, Space, Table, Tag } from 'antd';
import { useCallback, useState } from 'react';
import { errorMessage, request, send } from './api';
import { useResource } from './resources';
import { LoadFailure, Loading } from './ui';

type Rule = Record<string,number | null>;
type Example = { key:string; score:number; passed:boolean; basis:string; second?:{model:string;basis:string;passed:boolean} };
type Item = { samples:number; proposal:Rule | null; common:number; agreement:number; proposed_agreement:number;
  changed:number; cross_checked:number; supplement:boolean; errors:Example[]; blind_spots:Example[] };
type Report = { current?: {id:string;rules:Record<string,Record<string,Rule>>;diagnostic:Record<string,string[]>;minimum_agreement:number}; digest:string; groups:Record<string,Record<string,Item>>; counts:Record<string,number> };
const labels: Record<string,string> = { case:'单条',mean:'均分',rate:'达标率',max:'次数上限' };
const percent = (v:number) => (v*100).toFixed(1)+'%';

export default function EvaluationGates({ id, accountId }: {id:string; accountId:string}) {
  const root='/evaluation/batches/'+id;
  const load=useCallback((signal:AbortSignal) => request<Report>(root+'/calibration',{signal}),[root]);
  const {data,error,refresh}=useResource(load,30000,true);
  if(error) return <LoadFailure error={error} onRetry={refresh} />;
  if(!data) return <Loading />;
  return <Approval key={data.digest + (data.current?.id ?? '')} report={data} root={root} accountId={accountId} />;
}

function Approval({report,root,accountId}:{report:Report;root:string;accountId:string}) {
  const rows=Object.entries(report.groups).flatMap(([group,items]) => Object.entries(items).map(([metric,item]) =>
    ({...item,group,metric,key:group+'/'+metric})));
  const [edits,setEdits]=useState<Record<string,Rule>>(() => Object.fromEntries(Object.entries(report.current?.rules ?? {}).flatMap(([g,rules]) => Object.entries(rules).map(([k,r]) => [g+'/'+k,r]))));
  const [diagnostic,mark]=useState<string[]>(() => Object.entries(report.current?.diagnostic ?? {}).flatMap(([g,keys]) => keys.map(k=>g+'/'+k)));
  const [minimum,limit]=useState<number|null>(report.current?.minimum_agreement ?? null);
  const [reason,explain]=useState('');
  const [confirmed,confirm]=useState(false);
  const [version,save]=useState('');
  const [busy,wait]=useState(false);
  const [failure,fail]=useState('');
  const incomplete=rows.some(r=>!diagnostic.includes(r.key) && (!r.proposal || r.cross_checked!==r.samples ||
    Object.values(edits[r.key] ?? r.proposal).some(v=>v===null)));
  async function freeze(){
    const rules:Record<string,Record<string,Rule>>={qa:{},diagnosis:{}};
    const excluded:Record<string,string[]>={qa:[],diagnosis:[]};
    for(const r of rows) {
      if(diagnostic.includes(r.key)) excluded[r.group].push(r.metric);
      else if(r.proposal) rules[r.group][r.metric]=edits[r.key] ?? r.proposal;
    }
    wait(true);
    fail('');
    try {
      const result=await send<{id:string}>(root+'/freeze',{confirmed,reason,minimum_agreement:minimum,rules,diagnostic:excluded,digest:report.digest},{accountId});
      save(result.id);
    } catch(e) { fail(errorMessage(e)); }
    finally { wait(false); }
  }
  return <Space orientation="vertical" style={{width:'100%'}}>
    <strong>开发集校准对照 · 问答 {report.counts.qa}/30 · 诊断 {report.counts.diagnosis}/5</strong>
    {report.current && <Tag>沿用本批已确认版本 {report.current.id}，修改后另存新版本</Tag>}
    <span>建议值仅来自当前样本。展开查看误判与交叉判定分歧。无依据或一致率不足的指标须补样或明确改为诊断项。</span>
    <Table size="small" pagination={false} dataSource={rows} scroll={{x:940}}
      expandable={{rowExpandable:r=>!!r.proposal,expandedRowRender:r=><>
        {([['候选值误判',r.errors],['第二模型与人工分歧',r.blind_spots]] as const).map(([name,list])=>
          <div key={name}><strong>{name} · {list.length}</strong>{list.map(x=><p key={x.key}>{x.key} · 自动 {x.score} · 人工{x.passed?'达标':'不达标'} · {x.basis}
            {x.second && <> · {x.second.model} {x.second.passed?'达标':'不达标'} · {x.second.basis}</>}</p>)}</div>)}
      </>}}
      columns={[
        {title:'指标',render:(_,r)=>(r.group==='qa'?'问答':'诊断')+' · '+r.metric},
        {title:'共用候选值',render:(_,r)=>r.common ?? '—'},
        {title:'人工一致率',render:(_,r)=>r.proposal ? percent(r.agreement)+' → '+percent(r.proposed_agreement) : '—'},
        {title:'交叉判定',render:(_,r)=>r.samples ? r.cross_checked+'/'+r.samples : '无配对'},
        {title:'建议及影响',render:(_,r)=>!r.proposal?'缺少依据':<>{r.changed?'调整 '+r.changed+' 例':'保留'} {r.supplement && <Tag color="orange">需补样</Tag>}</>},
        {title:'拟冻结值',render:(_,r)=>r.proposal && <Space wrap>{Object.keys(r.proposal).map(k=>
          <label key={k}>{labels[k]} <InputNumber style={{width:90}} min={0} max={k==='max'?undefined:1} step={k==='max'?1:0.01}
            disabled={busy || !!version || diagnostic.includes(r.key)} value={(edits[r.key] ?? r.proposal!)[k]}
            onChange={v=>{confirm(false);setEdits({...edits,[r.key]:{...(edits[r.key] ?? r.proposal),[k]:v}});}} /></label>)}</Space>},
        {title:'仅诊断',render:(_,r)=><Checkbox aria-label={r.key+' 仅诊断'} checked={diagnostic.includes(r.key)} disabled={busy || !!version}
          onChange={e=>{confirm(false);mark(e.target.checked?[...diagnostic,r.key]:diagnostic.filter(k=>k!==r.key));}} />},
      ]} />
    {version ? <Alert type="success" title={'已冻结版本 '+version} /> : <>
      {incomplete && <Alert type="warning" title="存在缺值、未交叉判定或未明确处理的指标" />}
      <Space wrap>
        <label>最低人工一致率 <InputNumber min={0} max={1} step={0.01} value={minimum} onChange={v=>{limit(v);confirm(false);}} /></label>
        <Input placeholder="确认及调整依据" value={reason} onChange={e=>{explain(e.target.value);confirm(false);}} />
        <Checkbox checked={confirmed} onChange={e=>confirm(e.target.checked)}>已核对两组门槛与仅诊断项</Checkbox>
        <Button type="primary" loading={busy} disabled={!confirmed || !reason.trim() || !minimum || incomplete || report.counts.qa<30 || report.counts.diagnosis<5}
          onClick={()=>void freeze()}>确认并冻结新版本</Button>
      </Space>
      {failure && <Alert type="error" title={failure} />}
    </>}
  </Space>;
}
