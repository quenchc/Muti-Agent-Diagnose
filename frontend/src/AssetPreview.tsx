import { Empty, Select, Table, Typography } from 'antd';
import { useCallback, useState } from 'react';
import { api } from './api';
import type { AssetPreviewRow, AssetVersions } from './api';
import { useResource } from './resources';
import { LoadFailure, Loading, PageHeading } from './ui';

export function AssetPreviewPage({ showRowReferences }: { showRowReferences: boolean }) {
  const projects = useResource(api.projects);
  const [selection, setSelection] = useState<string>();
  if (projects.error) return <LoadFailure error={projects.error} onRetry={projects.refresh} />;
  if (!projects.data) return <Loading />;
  const project = selection ?? (projects.data.length === 1 ? projects.data[0].code : undefined);

  return <>
    <PageHeading title="资产预览" description="每次最多显示 10 行，字段随当前授权裁剪。" />
    <section className="surface asset-preview" aria-label="资产样例">
      {projects.data.length === 0 ? <Empty description="当前账号暂无项目授权" /> : <>
        <div className="asset-preview-filters">
          <label htmlFor="preview-project">项目
            <Select id="preview-project" placeholder="选择项目" value={project} onChange={setSelection}
              options={projects.data.map(({ code, name }) => ({ value: code, label: name }))} />
          </label>
          {project && <AssetSelection key={project} project={project} showRowReferences={showRowReferences} />}
        </div>
      </>}
    </section>
  </>;
}

function AssetSelection({ project, showRowReferences }: { project: string; showRowReferences: boolean }) {
  const load = useCallback((signal: AbortSignal) => api.assets(project, signal), [project]);
  const { data, error, refresh } = useResource(load);
  const [selection, setSelection] = useState<string>();
  if (error) return <LoadFailure error={error} onRetry={refresh} />;
  if (!data) return <Loading />;
  if (!data.length) return <Empty description="该项目暂无已登记资产" />;
  const asset = selection ? data.find(({ asset_code }) => asset_code === selection) : data.length === 1 ? data[0] : undefined;

  return <>
    <label htmlFor="preview-asset">资产
      <Select id="preview-asset" placeholder="选择资产" value={asset?.asset_code} onChange={setSelection}
        options={data.map(({ asset_code, label }) => ({ value: asset_code, label }))} />
    </label>
    {asset && <VersionSelection key={asset.asset_code} project={project} asset={asset} showRowReferences={showRowReferences} />}
  </>;
}

function VersionSelection({ project, asset, showRowReferences }: { project: string; asset: AssetVersions; showRowReferences: boolean }) {
  const [selection, setSelection] = useState<string>();
  const version = selection ?? (asset.versions.length === 1 ? asset.versions[0] : undefined);
  return <>
    <label htmlFor="preview-version">版本
      <Select id="preview-version" placeholder="选择版本" value={version} onChange={setSelection}
        options={asset.versions.map((value) => ({ value, label: value }))} />
    </label>
    {version && <PreviewTable key={version} project={project} asset={asset.asset_code} version={version} showRowReferences={showRowReferences} />}
  </>;
}

function PreviewTable({ project, asset, version, showRowReferences }: { project: string; asset: string; version: string; showRowReferences: boolean }) {
  const load = useCallback((signal: AbortSignal) => api.assetPreview(asset, project, version, signal), [asset, project, version]);
  const { data, error, refresh } = useResource(load);
  return <div className="asset-preview-results">
    {error ? <LoadFailure error={error} onRetry={refresh} /> : !data ? <Loading /> : <>
      <p className="muted asset-preview-summary" role="status">
        {data.sampling === 'round_robin' ? '按状态轮流取样' : '按稳定编号取样'} · {data.rows.length} 行
      </p>
      {!data.columns.length ? <Empty description="当前账号暂无可读预览字段" /> :
        <Table<AssetPreviewRow> rowKey="row_ref" size="small" pagination={false} scroll={{ x: 'max-content' }}
          locale={{ emptyText: '当前范围没有可预览记录' }} dataSource={data.rows}
          columns={[...data.columns.map(({ code, label }) => ({
            title: label, key: code, render: (_: unknown, row: AssetPreviewRow) => row.values[code] ?? '—',
          })), ...(showRowReferences ? [{
            title: '样本标识', key: 'row_ref', render: (_: unknown, row: AssetPreviewRow) =>
              <Typography.Text copyable={{ text: row.row_ref, tooltips: ['复制样本标识', '已复制'] }}>复制</Typography.Text>,
          }] : [])]} />}
    </>}
  </div>;
}
