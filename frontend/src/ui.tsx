import { Alert, Button, Spin } from 'antd';
import type { ReactNode } from 'react';

export const accessNames = { read: '只读', contribute: '可提交' } as const;

export function PageHeading({ title, description, action }: { title: string; description: string; action?: ReactNode }) {
  return <div className="page-heading">
    <div><h1>{title}</h1><p className="section-intro">{description}</p></div>
    {action}
  </div>;
}

export function LoadFailure({ error, onRetry }: { error: string; onRetry: () => void }) {
  return <Alert type="error" title={error} showIcon action={<Button size="small" onClick={onRetry}>重试</Button>} />;
}

export function Loading({ label = '正在加载' }: { label?: string }) {
  return <div className="page-loading" role="status"><Spin size="small" /> {label}</div>;
}
