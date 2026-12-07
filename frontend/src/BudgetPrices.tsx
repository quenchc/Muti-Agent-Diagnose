import { Button, Form, Input, Table } from 'antd';
import { useState } from 'react';
import { AdminDialog } from './AdminDialog';
import { budgetApi } from './budget-api';
import type { BudgetPrice, BudgetPriceInput } from './budget-api';

const officialPrice = 'https://api-docs.deepseek.com/zh-cn/quick_start/pricing/';
const shanghaiTime = new Intl.DateTimeFormat('zh-CN', {
  dateStyle: 'short', timeStyle: 'medium', timeZone: 'Asia/Shanghai',
});
export const ledgerTime = (value: string) => shanghaiTime.format(new Date(value));

const rateNames = {
  cached: '输入缓存命中',
  uncached: '输入缓存未命中',
  output: '输出',
} as const;
type Rate = keyof typeof rateNames;
type PricePeriod = 'peak' | 'off_peak';
const rateKinds: Rate[] = ['cached', 'uncached', 'output'];
const rateRules = [
  { required: true, message: '请输入单价。' },
  { pattern: /^\d{1,12}(?:\.\d{1,6})?$/, message: '请输入非负金额，整数最多 12 位，小数最多 6 位。' },
];

function shanghaiTimestamp(value: string) {
  return `${value.length === 16 ? `${value}:00` : value}+08:00`;
}

function rateColumns(period: PricePeriod) {
  return rateKinds.map((kind) => ({ title: rateNames[kind], dataIndex: `${period}_${kind}`, width: 120 }));
}

export function BudgetPrices({ accountId, prices, onSave }: { accountId: string; prices: BudgetPrice[]; onSave: () => void }) {
  const [editing, setEditing] = useState(false);
  return <section className="surface budget-panel" aria-labelledby="budget-prices-heading">
    <div className="budget-heading">
      <h2 id="budget-prices-heading">模型单价</h2>
      <Button onClick={() => setEditing(true)}>录入单价</Button>
    </div>
    <p className="muted">单价单位为元/百万 Token，时间使用上海时区。<a href={officialPrice} target="_blank" rel="noreferrer">查阅 DeepSeek 官方价格</a></p>
    <Table<BudgetPrice> size="small" dataSource={prices} rowKey="id" scroll={{ x: 1250 }} pagination={{ pageSize: 6, hideOnSinglePage: true, showSizeChanger: false }}
      locale={{ emptyText: '暂无已录入单价' }}
      columns={[
        { title: '模型', dataIndex: 'model', width: 140 },
        { title: '生效时间', dataIndex: 'effective_from', width: 150, render: ledgerTime },
        { title: '失效时间', dataIndex: 'effective_until', width: 150, render: (value: string | null) => value ? ledgerTime(value) : '未设置' },
        { title: '高峰', children: rateColumns('peak') },
        { title: '空闲', children: rateColumns('off_peak') },
        { title: '来源', dataIndex: 'source_url', render: (url: string) => <a href={url} target="_blank" rel="noreferrer" title={url}>查看来源</a> },
      ]} />
    {editing && <AdminDialog<BudgetPriceInput> title="录入模型单价" confirm="保存单价"
      initialValues={{ source_url: officialPrice }}
      onSubmit={(values) => budgetApi.savePrice(accountId, {
        ...values, source_url: values.source_url.trim(),
        effective_from: shanghaiTimestamp(values.effective_from),
        effective_until: values.effective_until ? shanghaiTimestamp(values.effective_until) : null,
      })}
      onClose={() => setEditing(false)} onSave={onSave}>
      <p className="dialog-description">请核对官方报价。单价单位为元/百万 Token，时间使用上海时区。</p>
      <Form.Item name="source_url" label="官方价格来源" rules={[
        { required: true, whitespace: true, message: '请填写官方价格链接。' },
        { pattern: /^https:\/\/api-docs\.deepseek\.com\/\S*$/, transform: (value?: string) => value?.trim(), message: '请填写 DeepSeek 官方文档的 HTTPS 链接。' },
      ]}>
        <Input type="url" maxLength={500} />
      </Form.Item>
      <div className="budget-price-dates">
        <Form.Item name="effective_from" label="生效时间" rules={[{ required: true, message: '请选择生效时间。' }]}>
          <Input type="datetime-local" step={1} />
        </Form.Item>
        <Form.Item name="effective_until" label="失效时间（可选）" dependencies={['effective_from']} rules={[
          ({ getFieldValue }) => ({
            validator: (_, value: string | undefined) => {
              const start: string | undefined = getFieldValue('effective_from');
              return !value || !start || shanghaiTimestamp(value) > shanghaiTimestamp(start)
                ? Promise.resolve() : Promise.reject(new Error('失效时间须晚于生效时间。'));
            },
          }),
        ]}>
          <Input type="datetime-local" step={1} />
        </Form.Item>
      </div>
      <RateFields period="peak" label="高峰单价" />
      <RateFields period="off_peak" label="空闲单价" />
    </AdminDialog>}
  </section>;
}

function RateFields({ period, label }: { period: PricePeriod; label: string }) {
  return <fieldset className="budget-rate-fields">
    <legend>{label}</legend>
    <div>
      {rateKinds.map((kind) => <Form.Item key={kind} name={`${period}_${kind}`} label={rateNames[kind]} rules={rateRules}>
        <Input inputMode="decimal" />
      </Form.Item>)}
    </div>
  </fieldset>;
}
