import { FileTextOutlined, UploadOutlined } from '@ant-design/icons';
import { Alert, App, Button, Card, Collapse, Descriptions, Empty, Segmented, Space, Table, Tag, Upload } from 'antd';
import type { TableProps } from 'antd';
import { type Key, useState } from 'react';
import { type AppliedTemplate, type Fact, sourceUrl } from '../knowledge';

type Status = Fact['status'];
const pageSize = 4;

export default function ABoxReview({ company, facts: workspaceFacts, template, document, onClearDocument, onApprove, onUpload }: {
  company: string;
  facts: Fact[];
  template: AppliedTemplate | null;
  document?: { id: string; name: string };
  onClearDocument: () => void;
  onApprove: (ids: readonly string[]) => Promise<{ published: number; failed: number; message?: string }>;
  onUpload: (file: File) => Promise<{ count?: number; existing?: boolean }>;
}) {
  const { modal, message } = App.useApp();
  const [status, setStatus] = useState<Status>('pending');
  const [keys, setKeys] = useState<Key[]>([]);
  const [focusedId, setFocusedId] = useState<string>();
  const [page, setPage] = useState(1);
  const [approving, setApproving] = useState(false);
  const [uploading, setUploading] = useState(false);
  const facts = document ? workspaceFacts.filter(fact => fact.documentId === document.id) : workspaceFacts;
  const pending = facts.filter(fact => fact.status === 'pending');
  const rows = status === 'pending' ? pending : facts.filter(fact => fact.status === 'approved');
  const currentPage = Math.min(page, Math.max(1, Math.ceil(rows.length / pageSize)));
  const visibleRows = rows.slice((currentPage - 1) * pageSize, currentPage * pageSize);
  const focused = visibleRows.find(fact => fact.id === focusedId) ?? visibleRows[0];
  const selectedIds = pending.filter(fact => keys.includes(fact.id)).map(fact => fact.id);

  async function approve(ids: string[]) {
    setApproving(true);
    try {
      let published = 0;
      let failed = 0;
      let error = '';
      for (let offset = 0; offset < ids.length; offset += 300) {
        const batch = ids.slice(offset, offset + 300);
        const result = await onApprove(batch);
        setKeys(current => current.filter(key => !batch.includes(String(key))));
        published += result.published;
        failed += result.failed;
        error = result.message ?? error;
      }
      if (failed) message.warning(`审核已保存，${failed} 条发布失败，可在正式 ABox 重试。 ${error}`);
      else message.success(`${published} 条事实已发布到 TrustGraph`);
    } catch (error) {
      message.error((error as Error).message);
    } finally {
      setApproving(false);
    }
  }

  async function upload(file: File) {
    if (file.size > 8 * 1024 * 1024) {
      message.error('PDF 文件大小上限为 8 MB');
      return;
    }
    setUploading(true);
    try {
      const result = await onUpload(file);
      setStatus('pending');
      setPage(1);
      message.success(result.existing ? '该 PDF 在当前 TBox 版本下已抽取' : `抽取完成，${result.count} 条事实待审核`);
    } catch (error) {
      message.error((error as Error).message);
    } finally {
      setUploading(false);
    }
  }

  function approveAll() {
    const ids = pending.map(fact => fact.id);
    modal.confirm({
      title: `确认通过全部 ${ids.length} 条待审核事实？`,
      content: document ? '本次只通过当前文件的待审事实，保留每条事实的原文证据。'
        : '将纳入所有页的待审核事实，并保留每条事实的原文证据。',
      okText: '确认通过',
      cancelText: '取消',
      onOk: () => approve(ids),
    });
  }

  const columns: TableProps<Fact>['columns'] = [
    { title: '事实', key: 'fact', render: (_, fact) => (
      <div><strong>{fact.object}</strong><div className="secondary-text">{fact.subject} · {fact.predicate}</div></div>
    ) },
    { title: '来源', key: 'source', render: (_, fact) => (
      <div className="source-cell">{fact.file}<div className="secondary-text">第 {fact.page} 页</div></div>
    ) },
    { title: '操作', key: 'actions', render: (_, fact) => (
      <Space vertical size={0}>
        <Button type="link" className="table-link" onClick={() => setFocusedId(fact.id)}>查看证据</Button>
        {fact.status === 'approved' && fact.publicationStatus !== 'published' &&
          <Button type="link" className="table-link" loading={approving} onClick={() => void approve([fact.id])}>重试发布</Button>}
      </Space>
    ) },
  ];

  return (
    <section>
      <div className="page-heading">
        <div>
          <h1>ABox 审核</h1>
          <p>核对企业文档抽取的事实及证据，将确认后的事实纳入正式知识。</p>
        </div>
        <Upload accept=".pdf,application/pdf" showUploadList={false} disabled={uploading}
          beforeUpload={file => { void upload(file); return Upload.LIST_IGNORE; }}>
          <Button icon={<UploadOutlined />} loading={uploading}>上传 PDF 并抽取</Button>
        </Upload>
      </div>
      {document && <Alert title={`当前资料：${document.name}`} type="info" style={{ marginBottom: 16 }}
        action={<Button onClick={onClearDocument}>清除资料筛选</Button>} />}
      {template && !document && <Collapse style={{ marginBottom: 16 }} items={[{
        key: 'template',
        label: `模板参考 ABox · v${template.version}（${template.facts.length}）`,
        children: <>
          <p className="secondary-text">用于初始化参考。企业问答仅引用通过审核并发布的本企业材料。</p>
          <ul>{template.facts.map(fact => <li key={fact.id}>{fact.subject} · {fact.predicate} · {fact.object}</li>)}</ul>
        </>,
      }]} />}
      <div className="abox-grid">
        <Card
          title={<Segmented<Status>
            aria-label="事实状态"
            value={status}
            options={[
              { label: `待审核 ${pending.length}`, value: 'pending' },
              { label: `正式 ABox ${facts.length - pending.length}`, value: 'approved' },
            ]}
            onChange={next => {
              setStatus(next);
              setPage(1);
              setFocusedId(undefined);
              setKeys([]);
            }}
          />}
          extra={status === 'pending' && <Space wrap>
            <Button disabled={selectedIds.length === 0 || approving} onClick={() => void approve(selectedIds)}>通过所选</Button>
            <Button type="primary" disabled={pending.length === 0 || approving} onClick={approveAll}>全部通过</Button>
          </Space>}
        >
          <Table
            rowKey="id"
            columns={columns}
            dataSource={rows}
            rowClassName={fact => fact.id === focused?.id ? 'focused-fact' : ''}
            rowSelection={status === 'pending' ? {
              preserveSelectedRowKeys: true,
              selectedRowKeys: keys,
              onChange: setKeys,
            } : undefined}
            pagination={{
              current: currentPage,
              pageSize,
              showSizeChanger: false,
              onChange: setPage,
              showTotal: total => `共 ${total} 条`,
            }}
            scroll={{ x: 470 }}
            locale={{ emptyText: status === 'pending' ? '没有待审核事实' : '没有正式事实' }}
          />
        </Card>
        <Card title="原文证据" extra={<FileTextOutlined aria-hidden="true" />}>
          {focused ? (
            <Space vertical size={14} className="evidence">
              <div><h2>{focused.object}</h2><Tag color={focused.publicationStatus === 'published' ? 'green' : 'gold'}>
                {status === 'pending' ? '待审核' : ({ published: '已发布', failed: '发布失败', unpublished: '待发布' })[focused.publicationStatus]}
              </Tag></div>
              <Descriptions column={1} size="small" items={[
                { key: 'model', label: '本体映射', children: `${focused.subject} · ${focused.predicate}` },
                { key: 'file', label: '来源文件', children: <a href={sourceUrl(company, focused)} target="_blank" rel="noreferrer">{focused.file}</a> },
                { key: 'page', label: '原文位置', children: `第 ${focused.page} 页` },
                { key: 'version', label: '抽取版本', children: `TBox v${focused.tboxRevision}` },
              ]} />
              <blockquote>{focused.excerpt}</blockquote>
              {status === 'pending' && <Button type="primary" loading={approving} onClick={() => void approve([focused.id])}>通过此条</Button>}
            </Space>
          ) : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无可查看的原文证据" />}
        </Card>
      </div>
    </section>
  );
}
