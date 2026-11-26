import { Alert, App, Button, Card, Collapse, Form, Input, Popconfirm, Segmented, Space, Table, Tag } from 'antd';
import { useEffect, useState } from 'react';
import {
  type Company, type CompanyType, type OnboardReport, type TemplateCandidate, type TemplateStatus, type TemplateWorkspace,
  checkOnboard, extractTemplates, getTemplates, onboardCompany, publishTemplate, reviewTemplate, termKinds,
} from '../knowledge';

const groups = [{ label: '采购商模板', value: 'buyer' }, { label: '供应商模板', value: 'supplier' }] as const;
const statuses = { pending: '待审核', approved: '已采纳', rejected: '已拒绝' } as const;

export default function TemplateAdmin({ onCreated }: { onCreated: (company: Company) => void }) {
  const { message } = App.useApp();
  const [group, setGroup] = useState<CompanyType>('buyer');
  const [status, setStatus] = useState<TemplateStatus>('pending');
  const [loaded, setLoaded] = useState<{ group: CompanyType; data: TemplateWorkspace }>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [retry, setRetry] = useState(0);
  const [onboardReport, setOnboardReport] = useState<OnboardReport>();
  const [form] = Form.useForm<{ id: string; name: string }>();
  const data = loaded?.group === group ? loaded.data : undefined;
  const release = data?.release;
  const rows = data?.candidates.filter(row => row.status === status) ?? [];

  useEffect(() => {
    const controller = new AbortController();
    setError('');
    getTemplates(group, controller.signal).then(result => {
      if (!controller.signal.aborted) setLoaded({ group, data: result });
    }).catch((reason: Error) => {
      if (!controller.signal.aborted) setError(reason.message);
    });
    return () => controller.abort();
  }, [group, retry]);

  useEffect(() => setOnboardReport(undefined), [group, release?.version]);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    try {
      await action();
    } catch (reason) {
      message.error((reason as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function review(row: TemplateCandidate, decision: 'approved' | 'rejected') {
    await reviewTemplate(group, row.id, decision);
    setLoaded({ group, data: await getTemplates(group) });
    message.success(statuses[decision]);
  }

  return (
    <section>
      <div className="page-heading">
        <div>
          <h1>通用模板</h1>
          <p>从同类型企业提取共性。发布后可用所选版本初始化企业工作区。</p>
        </div>
        <Space wrap>
          <Button disabled={busy || !data} onClick={() => void run(async () => {
            setLoaded({ group, data: await extractTemplates(group) });
            setStatus('pending');
            message.success('已完成共性提取');
          })}>提取共性</Button>
          <Popconfirm title="发布当前已采纳的内容？"
            disabled={busy || !data?.candidates.some(row => row.status === 'approved')}
            onConfirm={() => run(async () => {
              const published = await publishTemplate(group);
              setLoaded({ group, data: await getTemplates(group) });
              message.success(`模板 v${published.version} 已发布`);
            })}>
            <Button type="primary" disabled={busy || !data?.candidates.some(row => row.status === 'approved')}>发布模板</Button>
          </Popconfirm>
        </Space>
      </div>
      <Space orientation="vertical" size={16} style={{ display: 'flex' }}>
        <Segmented<CompanyType> aria-label="模板类型" options={[...groups]} value={group} disabled={busy}
          onChange={next => { setGroup(next); setStatus('pending'); form.resetFields(); }} />
        {error && <Alert type="error" title={error} action={<Button onClick={() => setRetry(value => value + 1)}>重试</Button>} />}
        <Card title={<Segmented<TemplateStatus> aria-label="审核状态" value={status} onChange={setStatus}
          options={(Object.keys(statuses) as TemplateStatus[]).map(value => ({
            label: `${statuses[value]} ${data?.candidates.filter(row => row.status === value).length ?? 0}`, value,
          }))} />}>
          <Table<TemplateCandidate> rowKey="id" loading={busy || (!data && !error)} dataSource={rows}
            pagination={{ pageSize: 8, showSizeChanger: false }} scroll={{ x: 630 }}
            locale={{ emptyText: `没有${statuses[status]}项` }}
            columns={[
              { title: '类型', width: 115, render: (_, row) => <Tag>{row.kind === 'tbox' ? `TBox · ${termKinds[row.data.kind]}` : 'ABox'}</Tag> },
              { title: '候选内容', render: (_, row) => row.kind === 'tbox'
                ? <><strong>{row.data.label}</strong><div className="secondary-text">{row.data.definition || '暂无共用定义'}</div></>
                : <><strong>{row.data.subject} · {row.data.predicate} · {row.data.object}</strong><div className="secondary-text">{row.data.classLabel}</div></> },
              { title: '支持企业数', width: 120, dataIndex: 'company_count' },
              { title: '操作', width: 150, render: (_, row) => row.status === 'pending' ? (
                <Space>
                  <Button size="small" disabled={busy} onClick={() => void run(() => review(row, 'approved'))}>采纳</Button>
                  <Popconfirm title="拒绝后该候选会从后续提取中排除" onConfirm={() => run(() => review(row, 'rejected'))}>
                    <Button size="small" danger disabled={busy}>拒绝</Button>
                  </Popconfirm>
                </Space>
              ) : statuses[row.status] },
            ]} />
        </Card>
        <Card title={release ? `已发布模板 v${release.version}` : '已发布模板'}>
          {release ? (
            <Space orientation="vertical" size={16} style={{ display: 'flex' }}>
              <Collapse items={[
                { key: 'terms', label: `TBox（${release.snapshot.terms.length}）`, children: (
                  <ul>{release.snapshot.terms.map(term => <li key={term.id}>{termKinds[term.kind]} · {term.label}{term.definition && ` · ${term.definition}`}</li>)}</ul>
                ) },
                { key: 'facts', label: `ABox（${release.snapshot.facts.length}）`, children: (
                  <ul>{release.snapshot.facts.map(fact => <li key={fact.id}>{fact.subject} · {fact.predicate} · {fact.object}</li>)}</ul>
                ) },
              ]} />
              <Form form={form} layout="inline" disabled={busy} onValuesChange={() => setOnboardReport(undefined)}
                onFinish={values => void run(async () => {
                  setOnboardReport(await checkOnboard(group, { ...values, version: release.version }));
                })}>
                <Form.Item name="id" label="公司标识" rules={[{ required: true, pattern: /^[a-z][a-z0-9-]{0,38}[a-z0-9]$/, message: '请输入已配置的公司标识' }]}>
                  <Input maxLength={40} />
                </Form.Item>
                <Form.Item name="name" label="公司名称" rules={[{ required: true, whitespace: true }]}>
                  <Input maxLength={80} />
                </Form.Item>
                <Space>
                  <Button htmlType="submit" loading={busy}>检查开户依赖</Button>
                  <Button type="primary" disabled={!onboardReport?.ready || busy} onClick={() => void run(async () => {
                    const values = await form.validateFields();
                    const company = await onboardCompany(group, { ...values, version: release.version });
                    setOnboardReport(undefined);
                    form.resetFields();
                    message.success(`已用 v${release.version} 初始化 ${company.name}`);
                    onCreated(company);
                  })}>确认初始化公司</Button>
                </Space>
              </Form>
              {onboardReport && <Alert type={onboardReport.ready ? 'success' : 'warning'}
                title={onboardReport.ready ? '依赖检查通过' : '依赖检查有未通过的项目'}
                description={<ul>{onboardReport.checks.map(check => (
                  <li key={check.name}>{check.name} · {check.detail}</li>
                ))}</ul>} />}
              <div className="secondary-text">公司标识应对应服务端已配置的独立 TrustGraph 工作空间。</div>
            </Space>
          ) : <div className="secondary-text">暂无发布版本。采纳候选项后可发布。</div>}
        </Card>
      </Space>
    </section>
  );
}
