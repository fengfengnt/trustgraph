import { Alert, App, Button, Card, Empty, Form, Input, Segmented, Select, Space, Tag } from 'antd';
import { useEffect, useState } from 'react';
import {
  type GraphNode, type LocalGraph, activateGraph, askGraph, getGraphStatus, graphNeighborhood,
  queueGraph, runReadOnlyAgent, searchGraphEntities, sourceUrl,
} from '../knowledge';

type Tab = 'local' | 'ask' | 'agent';
type Task = 'trace-relations' | 'formal-facts';
const kindNames: Record<string, string> = {
  supplier: '供应商', category: '品类', contract: '合同', batch: '批次', order: '订单', acceptance: '验收记录',
};

export default function GraphTools({ company, active }: { company: string; active: boolean }) {
  const { message } = App.useApp();
  const [tab, setTab] = useState<Tab>('local');
  const [status, setStatus] = useState<Awaited<ReturnType<typeof getGraphStatus>>>();
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);
  const [busy, setBusy] = useState(false);
  const [entities, setEntities] = useState<GraphNode[]>([]);
  const [graph, setGraph] = useState<LocalGraph>();
  const [answer, setAnswer] = useState<Awaited<ReturnType<typeof askGraph>>>();
  const [evidence, setEvidence] = useState<LocalGraph['edges'][number]>();
  const current = status?.runs.find(run => run.active);
  const label = (id: string) => graph?.nodes.find(node => node.id === id)?.label ?? id;

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function load() {
      try {
        const value = await getGraphStatus(company, controller.signal);
        if (controller.signal.aborted) return;
        setStatus(value);
        setError('');
        if (value.queued) timer = setTimeout(load, 2500);
      } catch (reason) {
        if (!controller.signal.aborted) setError((reason as Error).message);
      }
    }
    void load();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [active, company, revision]);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    try { await action(); }
    catch (reason) { message.error((reason as Error).message); }
    finally { setBusy(false); }
  }

  function choose(id: string) {
    return run(async () => {
      setGraph(await graphNeighborhood(company, id));
      setEvidence(undefined);
    });
  }

  async function submit(values: { question: string; task?: Task }) {
    setAnswer(undefined);
    setGraph(undefined);
    setEvidence(undefined);
    await run(async () => {
      const result = tab === 'agent'
        ? await runReadOnlyAgent(company, values.question, values.task ?? 'trace-relations')
        : await askGraph(company, values.question);
      setAnswer(result);
      if (result.graph) setGraph(result.graph);
    });
  }

  return <section>
    <div className="page-heading"><div><h1>企业关系图谱</h1><p>在隔离验收数据中查看已发布关系及原文。</p></div></div>
    <Space orientation="vertical" size={16} style={{ display: 'flex' }}>
      {error && <Alert type="error" title={error} action={<Button onClick={() => setRevision(v => v + 1)}>重试</Button>} />}
      {status?.enabled === false && <Alert type="info" title="本企业未启用图谱验收" />}
      {status?.enabled && <>
        <Card title="图索引状态" extra={<Button disabled={busy || status.queued} onClick={() => void run(async () => {
          await queueGraph(company); setRevision(v => v + 1);
        })}>构建索引</Button>}>
          {status.queued && <Tag color="processing">索引准备中</Tag>}
          {current && <Tag color="green">活动版本 {current.id.slice(0, 8)} · {current.edge_count} 条关系</Tag>}
          {status.runs[0]?.error && <Alert type="warning" title={status.runs[0].error} />}
          <Space wrap>{status.runs.filter(item => !item.active && item.status === 'ready').map(item => (
            <Button key={item.id} disabled={busy || status.queued} onClick={() => void run(async () => {
              await activateGraph(company, item.id); setGraph(undefined); setAnswer(undefined);
              setEvidence(undefined); setRevision(v => v + 1);
            })}>切换到 {item.id.slice(0, 8)}</Button>
          ))}</Space>
        </Card>
        <Segmented<Tab> value={tab} onChange={next => {
          setTab(next); setGraph(undefined); setAnswer(undefined); setEvidence(undefined);
        }} options={[
          { value: 'local', label: '局部关系' }, { value: 'ask', label: '图谱问答' }, { value: 'agent', label: '只读 Agent' },
        ]} />
        {tab === 'local' ? <Card title="选择起点">
          <Input.Search aria-label="实体名称或编号" placeholder="按实体名称或编号查找" enterButton="查找实体"
            disabled={!current || busy} onSearch={q => void run(async () => {
              setEntities((await searchGraphEntities(company, q)).items);
            })} />
          <Space wrap style={{ marginTop: 12 }}>{entities.map(entity => (
            <Button disabled={busy} key={entity.id} onClick={() => void choose(entity.id)}>
              {kindNames[entity.kind]} · {entity.label}（{entity.key}）
            </Button>
          ))}</Space>
        </Card> : <Card>
          <Form<{ question: string; task?: Task }> key={tab} layout="vertical"
            initialValues={{ task: 'trace-relations' }} onFinish={submit}>
            {tab === 'agent' && <Form.Item name="task" label="只读任务"><Select options={[
              { label: '追溯两跳关系', value: 'trace-relations' }, { label: '检索正式知识', value: 'formal-facts' },
            ]} /></Form.Item>}
            <Form.Item name="question" label="问题" rules={[{ required: true, whitespace: true }]}>
              <Input.TextArea maxLength={500} />
            </Form.Item>
            <Button type="primary" htmlType="submit" loading={busy} disabled={tab === 'ask' && !current}>提问</Button>
          </Form>
          {answer && <Space orientation="vertical" className="evidence answer">
            <p>{answer.answer}</p>
            {answer.tools?.map(tool => <Tag key={tool}>{tool}</Tag>)}
            {answer.sources.map(source => <div key={source.id}>
              <a href={sourceUrl(company, source)} target="_blank" rel="noreferrer">{source.file} · 第 {source.page} 页</a>
              <blockquote>{source.excerpt}</blockquote>
            </div>)}
          </Space>}
        </Card>}
        {graph && <Card title={`局部关系 · v${graph.version.slice(0, 8)}`}>
          {!graph.edges.length && <Empty description="暂无带可核对证据的关系" />}
          <Space orientation="vertical" aria-label="有证据的局部关系列表">
            {graph.edges.map(edge => <Space wrap key={edge.id} role="group" aria-label={edge.label}>
              <Button type="dashed" disabled={busy} onClick={() => void choose(edge.source)}>{label(edge.source)}</Button>
              <Button type="link" onClick={() => setEvidence(edge)}>→ {edge.label} · 查看证据 →</Button>
              <Button type="dashed" disabled={busy} onClick={() => void choose(edge.target)}>{label(edge.target)}</Button>
            </Space>)}
          </Space>
          {evidence && <div className="evidence">
            <a href={sourceUrl(company, evidence.evidence)} target="_blank" rel="noreferrer">
              {evidence.evidence.file} · 第 {evidence.evidence.page} 页
            </a>
            <blockquote>{evidence.evidence.excerpt}</blockquote>
          </div>}
        </Card>}
      </>}
    </Space>
  </section>;
}
