import { Alert, Button, Checkbox, Empty, Input, Select, Tabs, Tag } from 'antd';
import { useCallback, useEffect, useRef, useState } from 'react';
import { api, ApiError, errorMessage, request, send } from './api';
import { ClauseMappingWorkbench } from './ClauseMappingWorkbench';
import { useResource } from './resources';
import { LoadFailure, Loading, PageHeading } from './ui';

const base = '/admin/knowledge';
const parseLabels = {
  queued: '排队中', processing: '解析中', ready: '可核对',
  failed: '解析故障', no_result: '无解析结果', rejected: '文件被拒绝',
};
const regionLabels = { needs_review: '待核对', verified: '已核实', published: '已发布', disabled: '已停用' };
const issueLabels: Record<string, string> = {
  low_ocr_confidence: '低置信度待校正', scan_without_text: '扫描页未识别到文字',
  cross_page: '跨页表格', nested_header: '嵌套表头', merged_cells: '大量合并单元格', nested_table: '嵌套表格',
};

type Version = {
  id: string; document_id: string; version_no: number; filename: string; current: boolean;
  parse_state: keyof typeof parseLabels; parse_message: string | null; revision: number;
  system_code: string | null;
};
type Reference = {
  id: string; quote: string; label: string; pages: number[]; location: string | null; target_id: string | null;
};
type Verification = { text: string | null; targets: Record<string, string | null>; manual_dependencies: string[]; source_origin?: string };
type SourcePart = { location: string | null; confidence: number | null; text?: string; pages: number[] };
type Region = {
  id: string; label: string | null; kind: 'text' | 'table'; state: keyof typeof regionLabels;
  text: string; pages: number[]; issues: string[]; rows?: string[][]; references: Reference[];
  parts: (SourcePart & { ocr_cells: SourcePart[] })[];
  parser_dependencies: string[]; verification: Verification | null;
};
type Detail = Version & { regions: Region[] };
type Draft = { text: string; targets: Record<string, string | null>; dependencies: string[]; source_origin: string };

function versionPath(id: string) { return `${base}/versions/${id}`; }
function regionName(region: Region) { return region.label ?? `${region.kind === 'table' ? '表格' : '正文'} · ${region.id}`; }
function location(pages: number[], fallback?: string | null) {
  return pages.length ? `第 ${pages.join('、')} 页` : fallback || '无页码';
}

export function KnowledgePage({ accountId }: { accountId: string }) {
  const projects = useResource(api.projects);
  const [selected, setSelected] = useState<string>();
  const project = projects.data?.find(({ code }) => code === selected) ?? projects.data?.[0];
  return <>
    <PageHeading title="知识资料" description="导入项目资料，对照原件核实条款和附表，再选择发布范围。" />
    {projects.error ? <LoadFailure error={projects.error} onRetry={projects.refresh} /> : !projects.data ? <Loading /> :
      <section className="surface grant-toolbar">
        <label htmlFor="knowledge-project">项目</label>
        <Select id="knowledge-project" value={project?.code} onChange={setSelected} placeholder="选择项目"
          options={projects.data.map(({ code, name }) => ({ value: code, label: name }))} />
      </section>}
    {project && <ProjectKnowledge key={project.code} project={project.code} accountId={accountId} writable={project.access === 'contribute'} />}
  </>;
}

function ProjectKnowledge({ project, accountId, writable }: { project: string; accountId: string; writable: boolean }) {
  const load = useCallback((signal: AbortSignal) => request<Version[]>(`${base}/versions?${new URLSearchParams({ project_code: project })}`, { signal }), [project]);
  const versions = useResource(load, 5000);
  const input = useRef<HTMLInputElement>(null);
  const [files, setFiles] = useState<File[]>([]);
  const [selected, setSelected] = useState<string>();
  const [replacement, setReplacement] = useState<string>();
  const [system, setSystem] = useState('');
  const [uploading, setUploading] = useState(false);
  const [error, setError] = useState('');
  const [mode, setMode] = useState<'review' | 'mapping'>('review');

  async function upload() {
    setError('');
    setUploading(true);
    try {
      const form = new FormData();
      files.forEach((file) => form.append('files', file));
      const query = new URLSearchParams({ project_code: project });
      if (replacement) query.set('document_id', replacement);
      if (system.trim()) query.set('system_code', system.trim());
      const result = await request<Version[]>(`${base}/batches?${query}`, {
        method: 'POST', body: form, headers: { 'X-CXO-Account': accountId },
      });
      setSelected(result[0].id);
      setFiles([]);
      if (input.current) input.current.value = '';
      versions.refresh();
    } catch (failure) { setError(errorMessage(failure)); }
    finally { setUploading(false); }
  }

  if (versions.error) return <LoadFailure error={versions.error} onRetry={versions.refresh} />;
  const documents = [...new Map(versions.data?.map((version) => [version.document_id, version]) ?? []).values()];
  return <>
    <Tabs
      activeKey={mode}
      onChange={(key) => setMode(key as 'review' | 'mapping')}
      items={[
        { key: 'review', label: '导入与条款发布' },
        { key: 'mapping', label: '换版对照工作台' },
      ]}
    />
    {mode === 'mapping' ? (
      <ClauseMappingWorkbench
        versions={versions.data ?? []}
        accountId={accountId}
        writable={writable}
      />
    ) : (
      <>
        {writable && <section className="surface knowledge-panel">
          <h2>导入资料</h2>
          <div className="knowledge-controls">
            <label htmlFor="knowledge-append">追加到已有资料（可选）
              <Select id="knowledge-append" allowClear value={replacement} onChange={setReplacement} disabled={uploading}
                placeholder="新建资料" options={documents.map((version) => ({ value: version.document_id, label: version.filename }))} />
            </label>
            <label htmlFor="knowledge-system">适用系统编号（可选）
              <Input id="knowledge-system" value={system} maxLength={80} onChange={(event) => setSystem(event.target.value)}
                placeholder="例如 project-system" disabled={uploading} />
            </label>
            <label htmlFor="knowledge-files">选择文件
              <input id="knowledge-files" ref={input} type="file" disabled={uploading} multiple={!replacement}
                accept=".pdf,.png,.jpg,.jpeg,.docx,.md,.txt,.xlsx,.csv" onChange={(event) => setFiles(Array.from(event.target.files ?? []))} />
            </label>
            <Button type="primary" loading={uploading} disabled={!files.length || !!replacement && files.length !== 1} onClick={() => void upload()}>导入并排队</Button>
          </div>
          <p className="muted">每批最多 50 件，单件最多 50 MiB，合计最多 500 MiB。PDF 单件最多 300 页。</p>
          {error && <Alert type="error" showIcon title={error} />}
        </section>}
        <section className="surface knowledge-panel">
          <label htmlFor="knowledge-version">资料版本
            <Select id="knowledge-version" showSearch value={selected} onChange={setSelected}
              placeholder="选择资料版本" loading={!versions.data} options={versions.data?.map((version) => ({
                value: version.id, label: `${version.filename} · v${version.version_no} · ${parseLabels[version.parse_state]}`,
              }))} />
          </label>
          {versions.data?.length === 0 && <Empty description="此项目暂无知识资料" image={Empty.PRESENTED_IMAGE_SIMPLE} />}
        </section>
        {selected && <ReviewVersion key={selected} id={selected} accountId={accountId} writable={writable} onChange={versions.refresh} />}
      </>
    )}
  </>;
}

function ReviewVersion({ id, accountId, writable, onChange }: { id: string; accountId: string; writable: boolean; onChange: () => void }) {
  const load = useCallback((signal: AbortSignal) => request<Detail>(versionPath(id), { signal }), [id]);
  const detail = useResource(load);
  const { data: loaded, refresh } = detail;
  const [selected, setSelected] = useState<string>();
  const [marked, setMarked] = useState<string[]>([]);
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  useEffect(() => {
    if (loaded?.parse_state !== 'queued' && loaded?.parse_state !== 'processing') return;
    const timer = window.setTimeout(refresh, 2500);
    return () => window.clearTimeout(timer);
  }, [loaded, refresh]);

  async function mutate(path: string, body: object, method?: string, message?: string) {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const result = await send<Version & { changed_region_ids?: string[] }>(`${versionPath(id)}/${path}`, body, { accountId, method });
      if (result.changed_region_ids) {
        setMarked([]);
        setNotice(`${message} ${result.changed_region_ids.length} 个区域`);
      }
      if (path.startsWith('regions/')) {
        setDrafts((previous) => {
          const next = { ...previous };
          delete next[path.slice('regions/'.length)];
          return next;
        });
      }
      detail.refresh();
      onChange();
    } catch (failure) {
      setError(errorMessage(failure));
      if (failure instanceof ApiError && failure.status === 409 && failure.message.includes('刷新')) detail.refresh();
    } finally { setBusy(false); }
  }

  if (detail.error) return <LoadFailure error={detail.error} onRetry={detail.refresh} />;
  if (!detail.data) return <Loading label="正在读取资料" />;
  const data = detail.data;
  const region = data.regions.find(({ id }) => id === selected) ?? data.regions[0];
  const chosen = data.regions.filter(({ id }) => marked.includes(id));
  const canPublish = chosen.length > 0 && chosen.every(({ state }) => state === 'verified' || state === 'disabled');
  const canDisable = chosen.length > 0 && chosen.every(({ state }) => state === 'published');
  return <section className="surface knowledge-panel" aria-label="条款校正与发布">
    <div className="batch-card-header">
      <h2>{data.filename} · v{data.version_no}</h2>
      {data.system_code && <Tag>{data.system_code}</Tag>}
      <Tag color={data.parse_state === 'ready' ? 'blue' : undefined}>{parseLabels[data.parse_state]}</Tag>
      {data.current && <Tag color="green">当前发布版本</Tag>}
      <Button href={`/api/v1${versionPath(id)}/original`}>下载原件</Button>
      {writable && ['failed', 'no_result'].includes(data.parse_state) &&
        <Button loading={busy} onClick={() => void mutate('retry', { revision: data.revision })}>重试解析</Button>}
    </div>
    {data.parse_message && <Alert type={data.parse_state === 'no_result' ? 'info' : 'warning'} title={data.parse_message} showIcon />}
    {error && <Alert type="error" title={error} showIcon />}
    {notice && <Alert type="success" title={notice} showIcon />}
    {region && <div className="knowledge-review">
      <section aria-label="条款范围">
        <div className="knowledge-list">
          {data.regions.map((item) => <div className="knowledge-list-row" key={item.id}>
            {writable && <Checkbox aria-label={`选中${regionName(item)}`} checked={marked.includes(item.id)} onChange={(event) =>
              setMarked(event.target.checked ? [...marked, item.id] : marked.filter((id) => id !== item.id))} />}
            <button type="button" aria-current={region.id === item.id ? 'true' : undefined} onClick={() => setSelected(item.id)}>
              <span>{regionName(item)}</span><small>{location(item.pages, item.parts[0]?.location)}</small>
            </button>
            <Tag color={item.state === 'published' ? 'green' : item.issues.length && item.state === 'needs_review' ? 'orange' : undefined}>{regionLabels[item.state]}</Tag>
          </div>)}
        </div>
        {writable && <div className="batch-card-header">
          <Button type="primary" disabled={!canPublish || busy} onClick={() => void mutate('publish', { revision: data.revision, region_ids: marked }, undefined, '已发布')}>发布所选</Button>
          <Button danger disabled={!canDisable || busy} onClick={() => void mutate('disable', { revision: data.revision, region_ids: marked }, undefined, '已停用')}>停用所选</Button>
        </div>}
      </section>
      <RegionEditor key={region.id} region={region} regions={data.regions} busy={busy} writable={writable}
        draft={drafts[region.id] ?? {
          text: region.verification?.text ?? '', targets: region.verification?.targets ?? {},
          dependencies: region.verification?.manual_dependencies ?? [],
          source_origin: region.verification?.source_origin ?? '',
        }}
        onEdit={(draft) => setDrafts((previous) => ({ ...previous, [region.id]: draft }))}
        onJump={setSelected}
        onVerify={(body) => void mutate(`regions/${region.id}`, { ...body, revision: data.revision }, 'PATCH')} />
    </div>}
  </section>;
}

function RegionEditor({ region, regions, writable, busy, draft, onEdit, onJump, onVerify }: {
  region: Region; regions: Region[]; writable: boolean; busy: boolean; onJump: (target: string) => void;
  draft: Draft; onEdit: (draft: Draft) => void;
  onVerify: (data: Omit<Draft, 'text' | 'source_origin'> & { text: string | null; source_origin: string | null }) => void;
}) {
  const { text: corrected, targets, dependencies, source_origin } = draft;
  const origin = source_origin.trim();
  const validOrigin = !origin || /^[a-z0-9][a-z0-9_.-]{0,79}$/i.test(origin);
  const options = regions.filter(({ id }) => id !== region.id).map((item) => ({ value: item.id, label: `${regionName(item)} · ${regionLabels[item.state]}` }));
  const locked = !writable || ['published', 'disabled'].includes(region.state);
  const requiresText = region.issues.length > 0 || !region.text.trim();
  return <section className="knowledge-editor" aria-label="核实条款">
    <h3>{regionName(region)}</h3>
    {region.issues.length > 0 && <Alert type="warning" showIcon title={region.issues.map((issue) => issueLabels[issue] ?? issue).join('、')} />}
    <details open>
      <summary>解析原文 · {location(region.pages, region.parts[0]?.location)}</summary>
      {region.rows ? <div className="quality-rule-table"><table><tbody>{region.rows.slice(0, 20).map((row, index) =>
        <tr key={index}>{row.map((cell, column) => <td key={column}>{cell}</td>)}</tr>)}</tbody></table>
        {region.rows.length > 20 && <p className="muted">显示前 20 行，共 {region.rows.length} 行。完整内容请查阅原件。</p>}</div>
        : <pre className="knowledge-text">{region.text || '未提取到文字'}</pre>}
      {region.parts.flatMap((part) => [part, ...part.ocr_cells]).filter(({ confidence }) => confidence !== null && confidence < 0.8).slice(0, 20).map((part, index) =>
        <p key={index} className="muted">{location(part.pages, part.location)} · {Math.round((part.confidence ?? 0) * 100)}% · {part.text}</p>)}
    </details>
    {region.parser_dependencies.length > 0 && <section aria-label="关联区域">
      <h4>关联的附表或续表</h4>
      {regions.filter(({ id }) => region.parser_dependencies.includes(id)).map((item) =>
        <Button key={item.id} type="link" onClick={() => onJump(item.id)}>{regionName(item)} · {regionLabels[item.state]}</Button>)}
    </section>}
    {region.references.length > 0 && <section aria-label="引用提示">
      <h4>引用提示</h4>
      {region.references.map((reference) => {
        const target = Object.hasOwn(targets, reference.id) ? targets[reference.id] : reference.target_id || undefined;
        const found = regions.find(({ id }) => id === target);
        return <div key={reference.id} className="knowledge-reference">
          <blockquote>{reference.quote}</blockquote>
          <span className="muted">{location(reference.pages, reference.location)} · {found ? regionLabels[found.state] : target === null ? '已确认无需依赖' : '待定位'}</span>
          {found && <Button type="link" onClick={() => onJump(found.id)}>跳转到{regionName(found)}</Button>}
          {!locked && <Select aria-label={`定位${reference.label}`} value={target === null ? 'none' : target} allowClear placeholder="选择引用目标"
            options={[{ value: 'none', label: '核实后确认无需依赖' }, ...options]} onChange={(value?: string) => {
              const updated = { ...targets };
              if (value === undefined) delete updated[reference.id];
              else updated[reference.id] = value === 'none' ? null : value;
              onEdit({ ...draft, targets: updated });
            }} />}
        </div>;
      })}
    </section>}
    {locked ? <>
      {region.verification?.text && <pre className="knowledge-text">{region.verification.text}</pre>}
      {region.verification?.source_origin && <p>原始来源标识 {region.verification.source_origin}</p>}
    </> : <>
      <label>补充必要依赖<Select mode="multiple" aria-label="补充必要依赖" value={dependencies} onChange={(values) => onEdit({ ...draft, dependencies: values })} options={options} /></label>
      <label>核实后的正文{requiresText ? '（必填）' : '（有校正时填写）'}
        <Input.TextArea rows={4} value={corrected} onChange={(event) => onEdit({ ...draft, text: event.target.value })} />
      </label>
      <label>原始来源标识（选填）
        <Input value={source_origin} maxLength={80} status={validOrigin ? undefined : 'error'}
          placeholder="同一来源的版本、转载或转录使用同一标识"
          onChange={(event) => onEdit({ ...draft, source_origin: event.target.value })} />
      </label>
      {!validOrigin && <p role="alert">请以英文字母或数字开头，其后可使用英文字母、数字、点、连字符或下划线。</p>}
      <Button type="primary" loading={busy} disabled={!validOrigin || (requiresText && !corrected.trim())}
        onClick={() => onVerify({ text: corrected.trim() ? corrected : null, targets, dependencies, source_origin: origin || null })}>核实并保存</Button>
    </>}
  </section>;
}
