import { Alert, App, Button, Form, Input, Modal } from 'antd';
import { useState } from 'react';
import type { ReactNode } from 'react';
import { errorMessage } from './api';

export function AdminDialog<T extends { reason: string }>({
  title, confirm, danger, initialValues, children, onSubmit, onClose, onSave, reasonLabel = '操作理由',
}: {
  title: string;
  confirm: string;
  danger?: boolean;
  reasonLabel?: string;
  initialValues?: Partial<T>;
  children?: ReactNode;
  onSubmit: (values: T) => Promise<unknown>;
  onClose: () => void;
  onSave: () => void;
}) {
  const { message } = App.useApp();
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');

  async function submit(values: T) {
    setSubmitting(true);
    setError('');
    try {
      await onSubmit({ ...values, reason: values.reason.trim() });
      void message.success('已保存变更');
      onSave();
      onClose();
    } catch (error) {
      setError(errorMessage(error));
    } finally {
      setSubmitting(false);
    }
  }

  return <Modal open title={title} onCancel={onClose} footer={null} closable={!submitting}
    keyboard={!submitting} mask={{ closable: false }}>
    {error && <Alert type="error" title={error} showIcon className="form-alert" />}
    <Form<T> layout="vertical" initialValues={initialValues} onFinish={submit} disabled={submitting}>
      {children}
      <Form.Item name="reason" label={reasonLabel} rules={[
        { required: true, whitespace: true, message: `请填写${reasonLabel}。` },
        { max: 500, transform: (value?: string) => value?.trim(), message: `${reasonLabel}最多 500 个字符。` },
      ]}>
        <Input.TextArea rows={3} />
      </Form.Item>
      <div className="dialog-actions">
        <Button onClick={onClose}>取消</Button>
        <Button type="primary" danger={danger} htmlType="submit" loading={submitting}>{confirm}</Button>
      </div>
    </Form>
  </Modal>;
}
