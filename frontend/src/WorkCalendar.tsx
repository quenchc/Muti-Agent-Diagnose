import { Alert, Button, Input, InputNumber, Select, Space, Tag } from 'antd';
import { useState } from 'react';
import { errorMessage } from './api';
import { calendarApi } from './calendar-api';
import { useResource } from './resources';
import { LoadFailure, Loading, PageHeading } from './ui';

export function WorkCalendarPage({ accountId }: { accountId: string }) {
  const calendar = useResource(calendarApi.get);
  const [slaDays, setSlaDays] = useState<number>();
  const [slaReason, setSlaReason] = useState('');
  const [day, setDay] = useState('');
  const [kind, setKind] = useState<'holiday' | 'workday'>('holiday');
  const [note, setNote] = useState('');
  const [reason, setReason] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function saveSla() {
    const days = slaDays ?? calendar.data?.review_sla_days ?? 3;
    setBusy(true);
    setError('');
    try {
      await calendarApi.updateSettings(accountId, days, slaReason);
      setSlaReason('');
      calendar.refresh();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  async function saveException() {
    setBusy(true);
    setError('');
    try {
      await calendarApi.upsertException(accountId, day, kind, note, reason);
      setDay('');
      setNote('');
      setReason('');
      calendar.refresh();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  async function removeException(targetDay: string) {
    setBusy(true);
    setError('');
    try {
      await calendarApi.deleteException(accountId, targetDay, '恢复该日默认星期规则');
      calendar.refresh();
    } catch (cause) {
      setError(errorMessage(cause));
    } finally {
      setBusy(false);
    }
  }

  return <>
    <PageHeading
      title="工作日历"
      description="默认周一至周五工作、周六日休息；登记的额外放假日或调休上班日优先于星期规则，并用于计算新审核待办的截止时间。"
    />
    {calendar.error ? (
      <LoadFailure error={calendar.error} onRetry={calendar.refresh} />
    ) : !calendar.data ? (
      <Loading />
    ) : (
      <>
        {error && <Alert type="error" showIcon title={error} />}
        <section className="surface knowledge-panel" aria-label="审核时限配置">
          <h2>默认审核时限</h2>
          <div className="source-rule-fields">
            <label>审核时限（工作日）
              <InputNumber
                min={1}
                max={60}
                precision={0}
                value={slaDays ?? calendar.data.review_sla_days}
                onChange={(val) => { if (val !== null) setSlaDays(val); }}
              />
            </label>
            <label>调整原因
              <Input value={slaReason} onChange={(e) => setSlaReason(e.target.value)} placeholder="必填" />
            </label>
          </div>
          <Button type="primary" disabled={busy || !slaReason.trim()} loading={busy} onClick={() => void saveSla()}>
            保存审核时限
          </Button>
        </section>

        <section className="surface knowledge-panel" aria-label="登记例外日期">
          <h2>登记例外日期</h2>
          <div className="source-rule-fields">
            <label>日期
              <Input type="date" value={day} onChange={(e) => setDay(e.target.value)} />
            </label>
            <label>类型
              <Select
                value={kind}
                options={[
                  { value: 'holiday', label: '额外放假日（不计工作日）' },
                  { value: 'workday', label: '调休上班日（计为工作日）' },
                ]}
                onChange={(val) => setKind(val as 'holiday' | 'workday')}
              />
            </label>
            <label>说明
              <Input value={note} onChange={(e) => setNote(e.target.value)} placeholder="如：节假日或调休上班" />
            </label>
            <label>维护理由
              <Input value={reason} onChange={(e) => setReason(e.target.value)} placeholder="必填" />
            </label>
          </div>
          <Button type="primary" disabled={busy || !day || !reason.trim()} loading={busy} onClick={() => void saveException()}>
            保存例外日期
          </Button>
        </section>

        <section className="surface knowledge-panel" aria-label="已登记例外日期">
          <h2>已登记例外日期（共 {calendar.data.exceptions.length} 条）</h2>
          {calendar.data.exceptions.length === 0 ? (
            <p className="muted">当前无例外日期，全部日期按周一至周五工作、周六日休息计算。</p>
          ) : (
            <ul className="fit-citations">
              {calendar.data.exceptions.map((item) => (
                <li key={item.day}>
                  <Space>
                    <strong>{item.day}</strong>
                    <Tag color={item.kind === 'holiday' ? 'warning' : 'blue'}>
                      {item.kind === 'holiday' ? '额外放假日' : '调休上班日'}
                    </Tag>
                    {item.note && <span>{item.note}</span>}
                    <Button size="small" disabled={busy} onClick={() => void removeException(item.day)}>
                      移除例外
                    </Button>
                  </Space>
                </li>
              ))}
            </ul>
          )}
        </section>
      </>
    )}
  </>;
}
