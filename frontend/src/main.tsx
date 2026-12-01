import { Alert, Typography } from 'antd';
import { StrictMode, useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';

const statusMessages = {
  checking: { type: 'info', title: '正在检查 API 状态' },
  ready: { type: 'success', title: 'API 已就绪' },
  unavailable: { type: 'error', title: 'API 暂不可用' },
} as const;

function App() {
  const [status, setStatus] = useState<keyof typeof statusMessages>('checking');

  useEffect(() => {
    const controller = new AbortController();
    fetch('/health/ready', { signal: controller.signal })
      .then(async (response) => response.ok && (await response.json()).status === 'ok')
      .then((ready) => {
        if (!controller.signal.aborted) setStatus(ready ? 'ready' : 'unavailable');
      })
      .catch(() => {
        if (!controller.signal.aborted) setStatus('unavailable');
      });
    return () => controller.abort();
  }, []);

  return (
    <main style={{ maxWidth: 720, margin: '64px auto', padding: '0 24px' }}>
      <Typography.Title>CXO 企业 AI 诊断智能体</Typography.Title>
      <Alert {...statusMessages[status]} showIcon />
    </main>
  );
}

createRoot(document.getElementById('root')!).render(
  <StrictMode><App /></StrictMode>,
);
