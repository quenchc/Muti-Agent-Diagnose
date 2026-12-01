import { Button, Empty, Form, Select, Table, Tag } from 'antd';
import { useCallback, useState } from 'react';
import { AdminDialog } from './AdminDialog';
import { permissionNames, roleNames, toOptions } from './admin-options';
import type { Access, Account, AdminProject, Grant, GrantKind } from './api';
import { api } from './api';
import { useResource } from './resources';
import { accessNames, LoadFailure, Loading, PageHeading } from './ui';

const kinds = { role: '角色', permission: '管理子权限', project: '项目权限', field: '受限字段' } satisfies Record<GrantKind, string>;
type GrantForm = { kind: GrantKind; value: string; access?: Access; reason: string };

export function GrantsPage({ account, selectedAccount, onSelectAccount }: {
  account: Account;
  selectedAccount?: string;
  onSelectAccount: (id: string | undefined) => void;
}) {
  const accounts = useResource(api.accounts);
  const projects = useResource(api.adminProjects);
  const target = accounts.data?.find((row) => row.id === selectedAccount);

  return <>
    <PageHeading title="授权管理" description="按账号查看角色、管理子权限、项目访问和受限字段授权。" />
    {accounts.error ? <LoadFailure error={accounts.error} onRetry={accounts.refresh} /> :
      projects.error ? <LoadFailure error={projects.error} onRetry={projects.refresh} /> :
      !accounts.data || !projects.data ? <Loading /> : <>
        <div className="surface grant-toolbar">
          <label htmlFor="grant-account">授权账号</label>
          <Select id="grant-account" value={target?.id} onChange={onSelectAccount} placeholder="选择账号" allowClear
            showSearch={{ optionFilterProp: 'label' }} options={accounts.data.map(({ username, id }) => ({ value: id, label: username }))} />
        </div>
        {target ? <AccountGrants key={target.id} target={target} projects={projects.data} accountId={account.id} /> :
          <div className="surface"><Empty description="请选择要查看授权的账号" /></div>}
      </>}
  </>;
}

function AccountGrants({ target, projects, accountId }: { target: Account; projects: AdminProject[]; accountId: string }) {
  const ownAccount = target.id === accountId;
  const load = useCallback((signal: AbortSignal) => api.grants(target.id, signal), [target.id]);
  const { data, error, refresh } = useResource(load);
  const [change, setChange] = useState<{ type: 'add' } | { type: 'edit' | 'revoke'; grant: Grant }>();
  const labels = {
    role: roleNames,
    permission: permissionNames,
    project: Object.fromEntries(projects.map((project) => [project.code, project.name])),
    field: Object.fromEntries(projects.flatMap((project) => project.fields
      .filter((field) => field.sensitivity === 'restricted')
      .map((field) => [field.id, `${project.name} · ${field.label}`]))),
  };

  function grantName(grant: Grant) {
    return labels[grant.kind][grant.value] ?? grant.value;
  }

  return <section className="surface grant-panel" aria-labelledby="grant-title">
    <div className="catalog-heading">
      <div><h2 id="grant-title">{target.username} 的授权</h2>
        {ownAccount && <p className="muted">当前账号的授权由其他管理员管理。</p>}</div>
      {!ownAccount && <Button type="primary" onClick={() => setChange({ type: 'add' })} disabled={!data}>新增授权</Button>}
    </div>
    {error ? <div className="panel-inset"><LoadFailure error={error} onRetry={refresh} /></div> : !data ? <Loading /> :
      <Table<Grant> rowKey={(grant) => `${grant.kind}:${grant.value}`} dataSource={data} scroll={{ x: 560 }}
        pagination={data.length > 10 ? { pageSize: 10 } : false} locale={{ emptyText: '该账号暂无授权' }}
        columns={[
          { title: '类别', dataIndex: 'kind', render: (kind: GrantKind) => kinds[kind] },
          { title: '授权项', key: 'value', render: (_, grant) => <span className="break-text">{grantName(grant)}</span> },
          { title: '访问级别', dataIndex: 'access', render: (access: Access | null) => access ? <Tag>{accessNames[access]}</Tag> : '—' },
          { title: '操作', key: 'actions', render: (_, grant) => ownAccount || (grant.kind === 'role' && grant.value === 'admin') ? '—' :
            <div className="table-actions">
              {grant.kind === 'project' && <Button type="link" onClick={() => setChange({ type: 'edit', grant })}>调整级别</Button>}
              <Button type="link" danger onClick={() => setChange({ type: 'revoke', grant })}>撤销</Button>
            </div> },
        ]} />}

    {change?.type === 'add' && <AdminDialog<GrantForm> title={`新增授权 · ${target.username}`} confirm="保存授权"
      onClose={() => setChange(undefined)} onSave={refresh}
      onSubmit={(values) => api.changeGrant(accountId, { ...values, account_id: target.id, enabled: true })}>
      <GrantFields labels={labels} existing={data ?? []} administrator={target.roles.includes('admin')} />
    </AdminDialog>}

    {change?.type === 'edit' && <AdminDialog<{ access: Access; reason: string }> title={`调整项目权限 · ${target.username}`}
      confirm="保存授权" initialValues={{ access: change.grant.access ?? undefined }} onClose={() => setChange(undefined)} onSave={refresh}
      onSubmit={(values) => api.changeGrant(accountId, { ...values, account_id: target.id, kind: 'project', value: change.grant.value, enabled: true })}>
      <p className="dialog-description">项目 <strong>{grantName(change.grant)}</strong></p>
      <ProjectAccess />
    </AdminDialog>}

    {change?.type === 'revoke' && <AdminDialog title={`撤销授权 · ${target.username}`} confirm="确认撤销" danger
      onClose={() => setChange(undefined)} onSave={refresh}
      onSubmit={({ reason }) => api.changeGrant(accountId, { account_id: target.id, kind: change.grant.kind, value: change.grant.value, enabled: false, reason })}>
      <p className="dialog-description">将撤销 <strong>{grantName(change.grant)}</strong> 的{kinds[change.grant.kind]}授权。</p>
    </AdminDialog>}
  </section>;
}

function GrantFields({ labels, existing, administrator }: {
  labels: Record<GrantKind, Record<string, string>>;
  existing: Grant[];
  administrator: boolean;
}) {
  const form = Form.useFormInstance<GrantForm>();
  const kind: GrantKind | undefined = Form.useWatch('kind', form);
  const options = kind ? toOptions(labels[kind]).filter(({ value }) => {
    if (kind === 'role' && value === 'admin') return false;
    if (kind === 'permission' && !administrator && value !== 'start_evaluation') return false;
    return !existing.some((grant) => grant.kind === kind && grant.value === value);
  }) : [];

  return <>
    <Form.Item name="kind" label="授权类别" rules={[{ required: true, message: '请选择授权类别。' }]}>
      <Select options={toOptions(kinds)} onChange={() => form.setFieldValue('value', undefined)} />
    </Form.Item>
    <Form.Item name="value" label="授权项" rules={[{ required: true, message: '请选择授权项。' }]}
      extra={kind === 'field' ? '读取受限字段同时需要对应的项目授权。' : undefined}>
      <Select disabled={!kind} showSearch={{ optionFilterProp: 'label' }} options={options}
        notFoundContent="暂无可选授权项" />
    </Form.Item>
    {kind === 'project' && <ProjectAccess />}
  </>;
}

function ProjectAccess() {
  return <Form.Item name="access" label="项目访问级别" preserve={false}
    rules={[{ required: true, message: '请选择项目访问级别。' }]}>
    <Select options={toOptions(accessNames)} />
  </Form.Item>;
}
