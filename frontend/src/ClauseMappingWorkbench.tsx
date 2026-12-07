import { Alert, Button, Checkbox, Empty, Input, Select, Space, Tag } from 'antd';
import { useCallback, useMemo, useState } from 'react';
import { errorMessage, request } from './api';
import { clauseMappingApi } from './clause-mapping-api';
import type {
  ClauseMappingEntryInput,
  ClauseMappingRevisionRecord,
  MappingRelation,
} from './clause-mapping-api';
import { useResource } from './resources';
import { LoadFailure, Loading } from './ui';

export type KnowledgeVersionSummary = {
  id: string;
  document_id: string;
  version_no: number;
  filename: string;
  current: boolean;
  parse_state: string;
};

type KnowledgeRegionDetail = {
  id: string;
  label: string | null;
  kind: 'text' | 'table' | string;
  state: string;
  text: string;
  pages: number[];
  parts?: { location: string | null; pages: number[] }[];
  parser_dependencies?: string[];
  verification?: {
    text: string | null;
    dependencies?: string[];
    manual_dependencies?: string[];
  } | null;
};

type KnowledgeVersionDetail = KnowledgeVersionSummary & {
  regions: KnowledgeRegionDetail[];
};

const relationOptions: { value: MappingRelation; label: string }[] = [
  { value: 'unchanged', label: '无实质变化（仅排版/页码/编号移动）' },
  { value: 'substantive_change', label: '实质变化（影响适用范围/限制，需重新诊断）' },
  { value: 'needs_review', label: '无法可靠对应（标为待核查）' },
];

const verdictLabels: Record<string, { label: string; color: string }> = {
  needs_rediagnosis: { label: '需重新诊断', color: 'error' },
  preserved: { label: '保留原结论', color: 'success' },
  needs_check: { label: '待核查', color: 'warning' },
};

function regionTitle(region: KnowledgeRegionDetail): string {
  return region.label || `${region.kind === 'table' ? '附表/表格' : '条款'} · ${region.id}`;
}

function regionLocation(region: KnowledgeRegionDetail): string {
  if (region.pages && region.pages.length > 0) return `第 ${region.pages.join('、')} 页`;
  const loc = region.parts?.[0]?.location;
  return loc || '位置未标注';
}

function regionText(region: KnowledgeRegionDetail): string {
  return (region.verification?.text || region.text || '').trim() || '（无正文）';
}

function regionDeps(region: KnowledgeRegionDetail): string[] {
  const deps =
    region.verification?.dependencies ??
    region.verification?.manual_dependencies ??
    region.parser_dependencies ??
    [];
  return Array.from(new Set(deps.filter(Boolean)));
}

export function ClauseMappingWorkbench({
  versions,
  accountId,
  writable,
}: {
  versions: KnowledgeVersionSummary[];
  accountId: string;
  writable: boolean;
}) {
  const grouped = useMemo(() => {
    const map = new Map<string, KnowledgeVersionSummary[]>();
    for (const ver of versions) {
      const list = map.get(ver.document_id) ?? [];
      list.push(ver);
      map.set(ver.document_id, list);
    }
    for (const list of map.values()) {
      list.sort((a, b) => a.version_no - b.version_no);
    }
    return Array.from(map.entries())
      .filter(([, list]) => list.length >= 2)
      .map(([documentId, list]) => ({
        documentId,
        filename: list[list.length - 1].filename,
        versions: list,
      }));
  }, [versions]);

  const [selectedDocId, setSelectedDocId] = useState<string>();
  const currentDoc = grouped.find((item) => item.documentId === selectedDocId) ?? grouped[0];
  const [oldId, setOldId] = useState<string>();
  const [newId, setNewId] = useState<string>();

  if (!currentDoc) {
    return (
      <section className="surface knowledge-panel" aria-label="换版条款对照工作台">
        <Empty description="当前项目尚无包含两个及以上版本的知识文档。请先为同一资料追加新版本，再进入换版对照。" />
      </section>
    );
  }

  const resolvedOldId =
    currentDoc.versions.some((v) => v.id === oldId) ? oldId! : currentDoc.versions[0].id;
  const fallbackNew =
    currentDoc.versions.find((v) => v.id !== resolvedOldId && v.version_no > (currentDoc.versions.find((x) => x.id === resolvedOldId)?.version_no ?? 0)) ??
    currentDoc.versions[currentDoc.versions.length - 1];
  const resolvedNewId =
    currentDoc.versions.some((v) => v.id === newId) && newId !== resolvedOldId
      ? newId!
      : fallbackNew.id;

  return (
    <>
      <section className="surface knowledge-panel" aria-label="选择换版文档版本">
        <h2>换版条款对照工作台</h2>
        <p className="muted">
          并列定位同一知识文档新旧版本的原文、页码与必要附表；支持纠正系统候选、补齐一对多拆分关系、标记待核查，以及对已确认对照新建独立修订。
        </p>
        <div className="source-rule-fields">
          <label>
            知识文档
            <Select
              aria-label="选择换版知识文档"
              value={currentDoc.documentId}
              onChange={(val) => {
                setSelectedDocId(val);
                setOldId(undefined);
                setNewId(undefined);
              }}
              options={grouped.map((doc) => ({
                value: doc.documentId,
                label: `${doc.filename}（共 ${doc.versions.length} 个版本）`,
              }))}
            />
          </label>
          <div className="source-rule-fields">
            <label>
              旧版本
              <Select
                aria-label="选择旧版本"
                value={resolvedOldId}
                onChange={setOldId}
                options={currentDoc.versions.map((v) => ({
                  value: v.id,
                  label: `v${v.version_no} · ${v.filename}`,
                }))}
              />
            </label>
            <label>
              新版本
              <Select
                aria-label="选择新版本"
                value={resolvedNewId}
                onChange={setNewId}
                options={currentDoc.versions
                  .filter((v) => v.id !== resolvedOldId)
                  .map((v) => ({
                    value: v.id,
                    label: `v${v.version_no} · ${v.filename}${v.current ? '（当前发布）' : ''}`,
                  }))}
              />
            </label>
          </div>
        </div>
      </section>
      <VersionPairComparator
        key={`${resolvedOldId}:${resolvedNewId}`}
        oldVersionId={resolvedOldId}
        newVersionId={resolvedNewId}
        accountId={accountId}
        writable={writable}
      />
    </>
  );
}

function VersionPairComparator({
  oldVersionId,
  newVersionId,
  accountId,
  writable,
}: {
  oldVersionId: string;
  newVersionId: string;
  accountId: string;
  writable: boolean;
}) {
  const loadPair = useCallback(
    async (signal: AbortSignal) => {
      const [oldDoc, newDoc, revisions] = await Promise.all([
        request<KnowledgeVersionDetail>(`/admin/knowledge/versions/${oldVersionId}`, { signal }),
        request<KnowledgeVersionDetail>(`/admin/knowledge/versions/${newVersionId}`, { signal }),
        clauseMappingApi.list(oldVersionId, newVersionId, signal),
      ]);
      return { oldDoc, newDoc, revisions };
    },
    [oldVersionId, newVersionId],
  );
  const resource = useResource(loadPair);
  const [selectedRevId, setSelectedRevId] = useState<string>();
  const [editing, setEditing] = useState(false);
  const [draftEntries, setDraftEntries] = useState<Record<string, ClauseMappingEntryInput>>({});
  const [reason, setReason] = useState('');
  const [focusedOldId, setFocusedOldId] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  if (resource.error) return <LoadFailure error={resource.error} onRetry={resource.refresh} />;
  if (!resource.data) return <Loading label="正在加载两版原文与条款对照" />;

  const { oldDoc, newDoc, revisions } = resource.data;
  const activeRevision: ClauseMappingRevisionRecord | undefined =
    revisions.find((r) => r.id === selectedRevId) ?? revisions[0];

  const newById = new Map(newDoc.regions.map((r) => [r.id, r]));
  const oldById = new Map(oldDoc.regions.map((r) => [r.id, r]));
  const newRegionOptions = newDoc.regions.map((r) => ({
    value: r.id,
    label: `${regionTitle(r)}（${regionLocation(r)}）`,
  }));

  const isDraft = activeRevision?.status === 'draft';
  const isEditable = writable && (isDraft || editing);

  function buildEntriesFromRevision(rev?: ClauseMappingRevisionRecord): Record<string, ClauseMappingEntryInput> {
    const byOld = new Map((rev?.entries ?? []).map((e) => [e.old_region_id, e]));
    const result: Record<string, ClauseMappingEntryInput> = {};
    for (const region of oldDoc.regions) {
      const existing = byOld.get(region.id);
      result[region.id] = existing
        ? {
            old_region_id: region.id,
            new_region_ids: [...existing.new_region_ids],
            relation: existing.relation,
            dependency_changed: Boolean(existing.dependency_changed),
            change_summary: existing.change_summary || '',
          }
        : {
            old_region_id: region.id,
            new_region_ids: [],
            relation: 'needs_review',
            dependency_changed: false,
            change_summary: '',
          };
    }
    return result;
  }

  const currentEntries =
    Object.keys(draftEntries).length > 0 ? draftEntries : buildEntriesFromRevision(activeRevision);

  function updateEntry(oldRegionId: string, patch: Partial<ClauseMappingEntryInput>) {
    const baseMap =
      Object.keys(draftEntries).length > 0 ? draftEntries : buildEntriesFromRevision(activeRevision);
    setDraftEntries({
      ...baseMap,
      [oldRegionId]: { ...baseMap[oldRegionId], ...patch },
    });
  }

  async function handlePropose() {
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const created = await clauseMappingApi.propose(accountId, oldVersionId, newVersionId);
      setSelectedRevId(created.id);
      setEditing(true);
      setDraftEntries({});
      setReason('');
      setNotice(`已生成候选对照草稿 v${created.revision_no}（确认前不会用于认定旧报告依据未变）。`);
      resource.refresh();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  async function handleConfirmOrRevise() {
    if (!reason.trim()) {
      setError('请填写本次确认或修订理由');
      return;
    }
    setBusy(true);
    setError('');
    setNotice('');
    try {
      const entriesList = oldDoc.regions.map((region) => currentEntries[region.id]);
      let saved: ClauseMappingRevisionRecord;
      if (isDraft && activeRevision) {
        saved = await clauseMappingApi.confirm(accountId, activeRevision.id, entriesList, reason.trim());
        setNotice(`已确认对照修订 v${saved.revision_no}，并完成旧报告影响筛查（涉及 ${saved.impacts?.length ?? 0} 份报告）。`);
      } else {
        saved = await clauseMappingApi.revise(accountId, oldVersionId, newVersionId, entriesList, reason.trim());
        setNotice(`已新建并确认对照修订 v${saved.revision_no}（未重发知识文档），重新筛查 ${saved.impacts?.length ?? 0} 份报告。`);
      }
      setSelectedRevId(saved.id);
      setEditing(false);
      setDraftEntries({});
      setReason('');
      resource.refresh();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="surface knowledge-panel" aria-label="两版条款与附表对照">
      <div className="batch-card-header">
        <h3>
          v{oldDoc.version_no} → v{newDoc.version_no} 对照修订
        </h3>
        {revisions.length > 0 && (
          <Select
            aria-label="历史对照修订版本"
            value={activeRevision?.id}
            onChange={(val) => {
              setSelectedRevId(val);
              setEditing(false);
              setDraftEntries({});
              setReason('');
            }}
            options={revisions.map((r) => ({
              value: r.id,
              label: `修订 v${r.revision_no} · ${r.status === 'confirmed' ? '已确认' : '候选草稿'}${r.previous_revision_id ? '（更正修订）' : ''}`,
            }))}
          />
        )}
        {writable && (
          <Space wrap>
            <Button onClick={() => void handlePropose()} loading={busy} disabled={busy}>
              生成系统候选对照
            </Button>
            {activeRevision?.status === 'confirmed' && !editing && (
              <Button
                type="primary"
                onClick={() => {
                  setDraftEntries(buildEntriesFromRevision(activeRevision));
                  setEditing(true);
                  setReason('');
                }}
              >
                基于此修订新建对照更正（无需重发文档）
              </Button>
            )}
          </Space>
        )}
      </div>

      {error && <Alert type="error" showIcon title={error} />}
      {notice && <Alert type="success" showIcon title={notice} />}

      {activeRevision?.status === 'draft' && (
        <Alert
          type="warning"
          showIcon
          title={`当前为候选对照草稿 v${activeRevision.revision_no}：确认前绝不用于认定旧报告依据未变`}
          description="请逐条核对新旧原文、适用范围与必要附表，可纠正错误匹配、选择多条新版条款补齐一对多拆分，或将无法确定的条款标为待核查。"
        />
      )}

      {activeRevision?.status === 'confirmed' && !editing && (
        <Alert
          type="info"
          showIcon
          title={`已确认对照修订 v${activeRevision.revision_no}`}
          description={
            <>
              <div>确认／修订理由：{activeRevision.reason}</div>
              {activeRevision.impacts && activeRevision.impacts.length > 0 && (
                <ul className="fit-citations">
                  {activeRevision.impacts.map((imp) => {
                    const meta = verdictLabels[imp.verdict] ?? { label: imp.verdict, color: 'default' };
                    return (
                      <li key={imp.impact_id}>
                        <Tag color={meta.color}>{meta.label}</Tag>
                        {imp.auto_resumed && <Tag color="blue">原审核待办已自动恢复</Tag>}
                        <span>{imp.summary}</span>
                      </li>
                    );
                  })}
                </ul>
              )}
            </>
          }
        />
      )}

      {!activeRevision && !editing ? (
        <Empty description="尚未建立该版本对的条款对照记录，请点击“生成系统候选对照”开始核对。" />
      ) : (
        <>
          {oldDoc.regions.map((oldRegion) => {
            const entry = currentEntries[oldRegion.id];
            const deps = regionDeps(oldRegion);
            const isHighlighted = focusedOldId === oldRegion.id;
            return (
              <div
                key={oldRegion.id}
                id={`mapping-old-${oldRegion.id}`}
                className="knowledge-panel"
                style={{
                  border: isHighlighted ? '2px solid #1677ff' : '1px solid var(--line)',
                  borderRadius: 8,
                  padding: 14,
                }}
              >
                <div className="source-rule-diff">
                  <div className="knowledge-editor">
                    <Space wrap>
                      <strong>旧版（v{oldDoc.version_no}）：{regionTitle(oldRegion)}</strong>
                      <Tag>{oldRegion.kind === 'table' ? '附表/表格' : '条款正文'}</Tag>
                      <Tag>{regionLocation(oldRegion)}</Tag>
                    </Space>
                    <pre className="knowledge-text">{regionText(oldRegion)}</pre>
                    {deps.length > 0 && (
                      <div>
                        <span className="muted">依赖附表／条款：</span>
                        {deps.map((depId) => {
                          const depRegion = oldById.get(depId);
                          return (
                            <Button
                              key={depId}
                              size="small"
                              type="link"
                              onClick={() => {
                                setFocusedOldId(depId);
                                document
                                  .getElementById(`mapping-old-${depId}`)
                                  ?.scrollIntoView({ behavior: 'smooth', block: 'center' });
                              }}
                            >
                              定位 {depRegion ? regionTitle(depRegion) : depId}
                            </Button>
                          );
                        })}
                      </div>
                    )}
                  </div>

                  <div className="knowledge-editor">
                    <label>
                      对应新版（v{newDoc.version_no}）条款／附表（支持多选以表示一对多拆分）
                      <Select
                        aria-label={`选择 ${oldRegion.id} 对应的新版条款`}
                        mode="multiple"
                        allowClear
                        disabled={!isEditable || busy}
                        value={entry.new_region_ids}
                        options={newRegionOptions}
                        placeholder="选择 0 条、1 条或多条新版条款"
                        onChange={(vals) => updateEntry(oldRegion.id, { new_region_ids: vals })}
                      />
                    </label>
                    {entry.new_region_ids.length === 0 ? (
                      <p className="muted">未关联新版条款（若无法可靠对应请保持“待核查”）。</p>
                    ) : (
                      entry.new_region_ids.map((nid) => {
                        const target = newById.get(nid);
                        if (!target) return null;
                        const newDeps = regionDeps(target);
                        return (
                          <div key={nid}>
                            <Space wrap>
                              <strong>{regionTitle(target)}</strong>
                              <Tag color="blue">{regionLocation(target)}</Tag>
                              {newDeps.length > 0 && (
                                <Tag>依赖：{newDeps.map((d) => newById.get(d)?.label || d).join('、')}</Tag>
                              )}
                            </Space>
                            <pre className="knowledge-text">{regionText(target)}</pre>
                          </div>
                        );
                      })
                    )}
                    <label>
                      变化判定
                      <Select
                        aria-label={`${oldRegion.id} 变化判定`}
                        disabled={!isEditable || busy}
                        value={entry.relation}
                        options={relationOptions}
                        onChange={(val) => updateEntry(oldRegion.id, { relation: val })}
                      />
                    </label>
                    <Checkbox
                      disabled={!isEditable || busy}
                      checked={entry.dependency_changed}
                      onChange={(e) =>
                        updateEntry(oldRegion.id, { dependency_changed: e.target.checked })
                      }
                    >
                      所依赖附表或关联条款发生实质变化（即使正文未改也触发重诊）
                    </Checkbox>
                    <label>
                      核对说明
                      <Input
                        disabled={!isEditable || busy}
                        value={entry.change_summary}
                        placeholder="说明编号复用、适用范围收窄、一对多拆分或附表变化等情况"
                        onChange={(e) =>
                          updateEntry(oldRegion.id, { change_summary: e.target.value })
                        }
                      />
                    </label>
                  </div>
                </div>
              </div>
            );
          })}

          {isEditable && (
            <div className="knowledge-panel" style={{ borderTop: '1px solid var(--line)', paddingTop: 14 }}>
              <label>
                {isDraft ? '确认理由（必填，将记入审计与影响追溯）' : '新建对照修订理由（必填，将保留历史修订）'}
                <Input
                  aria-label="对照确认或修订理由"
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                  placeholder="例如：逐条核对 v1→v2 条款及附表权限缩窄，或更正第4条误连"
                />
              </label>
              <Space wrap>
                <Button
                  type="primary"
                  loading={busy}
                  disabled={busy || !reason.trim()}
                  onClick={() => void handleConfirmOrRevise()}
                >
                  {isDraft ? '确认本次对照并筛查旧报告' : '提交新对照修订并重新筛查旧报告'}
                </Button>
                {!isDraft && (
                  <Button
                    disabled={busy}
                    onClick={() => {
                      setEditing(false);
                      setDraftEntries({});
                      setReason('');
                    }}
                  >
                    取消编辑
                  </Button>
                )}
              </Space>
            </div>
          )}
        </>
      )}
    </section>
  );
}
