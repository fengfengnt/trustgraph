import { Alert, App, Button, Card, Empty, Input, Space, Table, Tag } from 'antd';
import { useEffect, useState } from 'react';
import {
  type DocumentSearchHit, type SearchableDocument, documentSourceUrl, listSearchableDocuments,
  searchDocuments, setDocumentSearchability,
} from '../knowledge';

const labels = { private: '私有', indexing: '索引处理中', searchable: '可检索', index_failed: '索引失败' };

export default function DocumentSearch({ company, active }: { company: string; active: boolean }) {
  const { message } = App.useApp();
  const [catalog, setCatalog] = useState<{ enabled: boolean; items: SearchableDocument[] }>();
  const [error, setError] = useState('');
  const [offset, setOffset] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [working, setWorking] = useState(false);
  const [query, setQuery] = useState('');
  const [result, setResult] = useState<{ items: DocumentSearchHit[]; nextOffset: number | null }>();

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout> | undefined;
    async function load() {
      try {
        const data = await listSearchableDocuments(company, offset, controller.signal);
        if (controller.signal.aborted) return;
        setCatalog(data);
        setError('');
        if (data.items.some(row => row.status === 'indexing')) timer = setTimeout(load, 2500);
      } catch (reason) {
        if (!controller.signal.aborted) setError((reason as Error).message);
      }
    }
    void load();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [active, company, offset, refresh]);

  async function search(text: string, more?: number) {
    if (!text.trim()) return;
    setWorking(true);
    try {
      const data = await searchDocuments(company, text.trim(), more);
      setQuery(text.trim());
      setResult(previous => more ? { ...data, items: [...(previous?.items ?? []), ...data.items] } : data);
    } catch (reason) {
      message.error((reason as Error).message);
    } finally {
      setWorking(false);
    }
  }

  async function change(id: string, enabled: boolean) {
    setWorking(true);
    try {
      await setDocumentSearchability(company, id, enabled);
      setResult(undefined);
      setRefresh(value => value + 1);
      message.success(enabled ? '已提交原文索引' : '已撤回原文检索');
    } catch (reason) {
      message.error((reason as Error).message);
    } finally {
      setWorking(false);
    }
  }

  return <section>
    <div className="page-heading"><div><h1>资料原文</h1><p>检索本企业已授权的原文片段。正式知识问答使用已发布的事实。</p></div></div>
    <Space orientation="vertical" size={16} style={{ display: 'flex' }}>
      {error && <Alert type="error" title={error} action={<Button onClick={() => setRefresh(value => value + 1)}>刷新</Button>} />}
      {catalog?.enabled === false && <Alert type="info" title="本企业未启用原文检索" />}
      <Card title="搜索资料原文">
        <Input.Search aria-label="原文检索词" maxLength={300} enterButton="搜索原文" loading={working}
          disabled={!catalog?.enabled} onSearch={value => void search(value)} />
        {result?.items.length === 0 && <Empty description="未找到已授权的原文片段" />}
        {result?.items.map(hit => <article key={hit.chunkId} className="evidence">
          <a href={documentSourceUrl(company, hit.documentId, hit.page)} target="_blank" rel="noreferrer">
            {hit.file} · 第 {hit.page} 页
          </a>
          <blockquote>{hit.excerpt}</blockquote>
        </article>)}
        {result?.nextOffset != null && <Button onClick={() => void search(query, result.nextOffset ?? undefined)}>加载更多</Button>}
      </Card>
      <Card title="企业文件的检索权限">
        <Table rowKey="id" pagination={false} dataSource={catalog?.items ?? []} columns={[
          { title: '文件', render: (_, row) => <a href={documentSourceUrl(company, row.id)} target="_blank" rel="noreferrer">{row.filename}</a> },
          { title: '状态', render: (_, row) => <><Tag color={row.status === 'searchable' ? 'success' : 'default'}>{labels[row.status]}</Tag>
            {row.error && <span>{row.error}</span>}</> },
          { title: '操作', render: (_, row) => (row.status === 'indexing' || row.status === 'searchable')
            ? <Button disabled={working} onClick={() => void change(row.id, false)}>撤回检索</Button>
            : <Button disabled={working || !catalog?.enabled} onClick={() => void change(row.id, true)}>
              {row.status === 'index_failed' ? '重试索引' : '允许本企业检索原文'}
            </Button> },
        ]} />
        <Space style={{ marginTop: 12 }}>
          <Button disabled={!offset} onClick={() => setOffset(offset - 50)}>上一页</Button>
          <Button disabled={catalog?.items.length !== 50} onClick={() => setOffset(offset + 50)}>下一页</Button>
        </Space>
      </Card>
    </Space>
  </section>;
}
