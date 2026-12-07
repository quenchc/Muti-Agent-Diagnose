import { Alert, Button, Modal, Space, Tag } from 'antd';
import { useCallback, useState } from 'react';
import { request } from './api';
import { useResource } from './resources';
import { LoadFailure, Loading } from './ui';

export type ClauseLocation = {
  kind: string;
  lines?: number[];
  paragraphs?: number[];
  sheet?: string;
  cells?: string;
  areas?: { page: number }[];
};

export type ClausePayload = {
  citation: {
    document_id?: string;
    version_id?: string;
    filename: string;
    version_no: number;
    region_id: string;
    label?: string | null;
    headings?: string[];
    excerpt: string;
    read_url: string;
    status: string;
    location: ClauseLocation;
  };
  text: string;
  pages?: number[];
  references: {
    region_id: string;
    label: string;
    kind?: string;
    read_url: string;
  }[];
};

function normalizeApiPath(url: string): string {
  return url.replace(/^\/api\/v1(?=\/)/, '');
}

export function ClauseReader({
  url,
  onClose,
  onRead,
}: {
  url: string;
  onClose: () => void;
  onRead: (nextUrl: string) => void;
}) {
  const [history, setHistory] = useState<string[]>([]);
  const load = useCallback(
    (signal: AbortSignal) => request<ClausePayload>(normalizeApiPath(url), { signal }),
    [url],
  );
  const clause = useResource(load, undefined, true);
  const data = clause.data;
  const citation = data?.citation;
  const location = citation?.location;
  const areaPages = location?.areas
    ? [...new Set(location.areas.map((area) => area.page))].sort((a, b) => a - b)
    : [];
  const pages = areaPages.length > 0 ? areaPages : (data?.pages ?? []);

  function openReference(nextUrl: string) {
    setHistory((prev) => [...prev, url]);
    onRead(nextUrl);
  }

  function goBack() {
    if (!history.length) return;
    const previous = history[history.length - 1];
    setHistory((prev) => prev.slice(0, -1));
    onRead(previous);
  }

  return (
    <Modal
      open
      width={720}
      title={
        citation
          ? `条款阅读 · ${citation.filename} · v${citation.version_no}`
          : '条款阅读视图'
      }
      onCancel={onClose}
      footer={
        <Space wrap>
          {history.length > 0 && <Button onClick={goBack}>返回上一条款</Button>}
          <Button onClick={clause.refresh}>重新校验权限并刷新</Button>
          <Button type="primary" onClick={onClose}>
            关闭
          </Button>
        </Space>
      }
    >
      {clause.error ? (
        <LoadFailure error={clause.error} onRetry={clause.refresh} />
      ) : !data || !citation ? (
        <Loading />
      ) : (
        <div className="clause-reader" aria-label="条款阅读内容">
          <Space wrap className="clause-meta">
            <Tag color="blue">文档：{citation.filename}</Tag>
            <Tag color="geekblue">版本：v{citation.version_no}</Tag>
            {citation.label && <Tag>条款：{citation.label}</Tag>}
            <Tag>编号：{citation.region_id}</Tag>
            {pages.length > 0 && <Tag>第 {pages.join('、')} 页</Tag>}
            {location?.lines && <Tag>第 {location.lines.join('–')} 行</Tag>}
            {location?.paragraphs && <Tag>第 {location.paragraphs.join('–')} 段</Tag>}
            {location?.cells && (
              <Tag>
                {location.sheet ?? '工作表'} · {location.cells}
              </Tag>
            )}
            {citation.status === 'needs_verification' && (
              <Tag color="orange">出处待核实</Tag>
            )}
          </Space>

          {citation.headings && citation.headings.length > 0 && (
            <div className="clause-headings muted">
              章节路径：{citation.headings.join(' / ')}
            </div>
          )}

          {citation.excerpt && (
            <section className="clause-excerpt" aria-label="引用定位摘录">
              <strong>引用定位摘录</strong>
              <blockquote>{citation.excerpt}</blockquote>
            </section>
          )}

          <section aria-label="已发布条款原文">
            <strong>已发布条款原文</strong>
            <div className="qa-clause">{data.text}</div>
          </section>

          <Alert
            type="info"
            showIcon
            title="当前视图仅展示已发布且具备读取权限的条款正文，同页未发布或待校正区域及整页原件不随条款返回。"
          />

          {data.references.length > 0 && (
            <section className="clause-references" aria-label="可读关联附表">
              <strong>可读关联附表 / 引用条款</strong>
              <Space wrap>
                {data.references.map((reference) => (
                  <Button
                    key={reference.region_id}
                    type="link"
                    onClick={() => openReference(reference.read_url)}
                  >
                    查看可读附表：{reference.label}（{reference.region_id}）
                  </Button>
                ))}
              </Space>
            </section>
          )}
        </div>
      )}
    </Modal>
  );
}
