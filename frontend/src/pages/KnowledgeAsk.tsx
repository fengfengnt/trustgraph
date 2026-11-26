import { App, Button, Card, Empty, Form, Input, Segmented, Select, Space } from 'antd';
import { useState } from 'react';
import { askKnowledge, searchFormalFacts, sourceUrl, type FactFilter, type FormalResult, type Source } from '../knowledge';

const identifierOptions = [{ value: 'contract', label: '合同号' }, { value: 'order', label: '订单号' }];

function IdentifierFields() {
  return <>
    <Form.Item name="identifierType" label="编号类型"><Select allowClear options={identifierOptions} /></Form.Item>
    <Form.Item name="identifier" label="精确编号"><Input maxLength={96} /></Form.Item>
  </>;
}

function FormalSearch({ company }: { company: string }) {
  const { message } = App.useApp();
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<{ items: FormalResult[]; nextCursor: string | null }>();
  const [activeFilter, setActiveFilter] = useState<FactFilter & { q?: string }>({});

  async function search(filter: FactFilter & { q?: string }, cursor?: string) {
    setLoading(true);
    try {
      const next = await searchFormalFacts(company, filter, cursor);
      setActiveFilter(filter);
      setResult(previous => cursor ? { ...next, items: [...(previous?.items ?? []), ...next.items] } : next);
    } catch (reason) {
      message.error((reason as Error).message);
    } finally {
      setLoading(false);
    }
  }

  return <Card>
    <Form<FactFilter & { q?: string }> layout="vertical" onFinish={filter => search(filter)}>
      <IdentifierFields />
      <Form.Item name="q" label="关键词"><Input maxLength={240} /></Form.Item>
      <Button type="primary" htmlType="submit" loading={loading}>搜索正式知识</Button>
    </Form>
    {result?.items.length === 0 && <Empty description="没有匹配的已发布事实" />}
    {result && <Space orientation="vertical" size={14} className="evidence answer">
      {result.items.map(fact => <article key={fact.id}>
        <strong>{fact.subject} · {fact.predicate} · {fact.object}</strong>
        <div><a href={sourceUrl(company, fact)} target="_blank" rel="noreferrer">{fact.file} · 第 {fact.page} 页</a></div>
        <blockquote>{fact.excerpt}</blockquote>
      </article>)}
      {result.nextCursor && <Button loading={loading} onClick={() => void search(activeFilter, result.nextCursor ?? undefined)}>加载更多</Button>}
    </Space>}
  </Card>;
}

export default function KnowledgeAsk({ company }: { company: string }) {
  const { message } = App.useApp();
  const [loading, setLoading] = useState(false);
  const [view, setView] = useState<'ask' | 'search'>('ask');
  const [result, setResult] = useState<{ answer: string; sources: Source[] }>();

  async function ask({ question, ...filter }: { question: string } & FactFilter) {
    setLoading(true);
    setResult(undefined);
    try {
      setResult(await askKnowledge(company, question.trim(), filter));
    } catch (error) {
      message.error((error as Error).message);
    } finally {
      setLoading(false);
    }
  }

  return (
    <section>
      <div className="page-heading"><div><h1>企业知识问答</h1><p>从当前公司已发布的知识中查找答案和原文依据。</p></div></div>
      <Segmented<'ask' | 'search'> value={view} onChange={setView} style={{ marginBottom: 12 }}
        options={[{ value: 'ask', label: '知识问答' }, { value: 'search', label: '正式知识搜索' }]} />
      {view === 'search' ? <FormalSearch company={company} /> : <Card>
        <Form<{ question: string } & FactFilter> layout="vertical" onFinish={ask}>
          <IdentifierFields />
          <Form.Item name="question" label="问题" rules={[{ required: true, whitespace: true, message: '请输入问题' }]}>
            <Input.TextArea rows={2} maxLength={500} />
          </Form.Item>
          <Button type="primary" htmlType="submit" loading={loading}>提问</Button>
        </Form>
        {result && <Space vertical size={14} className="evidence answer" role="status">
          <div><h2>回答</h2><p>{result.answer}</p></div>
          {result.sources.map(source => <div key={source.id}>
            <a href={sourceUrl(company, source)} target="_blank" rel="noreferrer">{source.file} · 第 {source.page} 页</a>
            <blockquote>{source.excerpt}</blockquote>
          </div>)}
        </Space>}
      </Card>}
    </section>
  );
}
