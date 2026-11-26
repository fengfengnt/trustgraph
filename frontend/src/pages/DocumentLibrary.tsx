import { FilePdfOutlined, UploadOutlined } from '@ant-design/icons';
import { Alert, App, Button, Card, Collapse, Descriptions, Modal, Space, Spin, Table, Tag, Upload } from 'antd';
import { useEffect, useRef, useState } from 'react';
import {
  type CompanyId, type DocumentJob, getDocumentJob, listDocumentJobs, previewDocumentJob,
  retryDocumentExtraction, retryDocumentJob, submitDocumentJob,
} from '../knowledge';

const states = {
  queued: { label: '已排队', color: 'default' },
  running: { label: '处理中', color: 'processing' },
  succeeded: { label: '处理成功', color: 'success' },
  failed: { label: '处理失败', color: 'error' },
};
const pageSize = 50;
const extractionLabels = { queued: '待抽取', running: '抽取中', succeeded: '已完成', failed: '抽取失败', empty: '无匹配事实' };
const inProgress = (job: DocumentJob) => job.status === 'queued' || job.status === 'running'
  || job.result?.extractionStatus === 'queued' || job.result?.extractionStatus === 'running';
const stateTag = (job: DocumentJob) => <Tag color={states[job.status].color}>{states[job.status].label}</Tag>;

export default function DocumentLibrary({ company, active, enabled, onReview }: {
  company: CompanyId; active: boolean; enabled: boolean;
  onReview: (document: { id: string; name: string }) => void;
}) {
  const { message } = App.useApp();
  const [offset, setOffset] = useState(0);
  const [rows, setRows] = useState<DocumentJob[]>([]);
  const [selectedId, setSelectedId] = useState<string>();
  const [detail, setDetail] = useState<DocumentJob>();
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState('');
  const [detailError, setDetailError] = useState('');
  const [busy, setBusy] = useState(false);
  const [preview, setPreview] = useState<DocumentJob>();
  const [previewUrl, setPreviewUrl] = useState('');
  const [previewError, setPreviewError] = useState('');
  const mutation = useRef<AbortController | null>(null);
  const selected = detail?.id === selectedId ? detail : rows.find(row => row.id === selectedId);

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    let next: ReturnType<typeof setTimeout> | undefined;
    async function refresh() {
      try {
        const items = await listDocumentJobs(company, offset, controller.signal);
        if (controller.signal.aborted) return;
        setRows(items);
        setError('');
        if (items.some(inProgress)) next = setTimeout(refresh, 2000);
      } catch (reason) {
        if (!controller.signal.aborted) setError((reason as Error).message);
      }
    }
    void refresh();
    return () => { controller.abort(); clearTimeout(next); };
  }, [active, company, offset, revision]);

  useEffect(() => {
    if (!active || !selectedId) return;
    const controller = new AbortController();
    let next: ReturnType<typeof setTimeout> | undefined;
    setDetailError('');
    async function refresh(id: string) {
      try {
        const job = await getDocumentJob(company, id, controller.signal);
        if (controller.signal.aborted) return;
        setDetail(job);
        if (inProgress(job)) next = setTimeout(() => void refresh(id), 2000);
      } catch (reason) {
        if (!controller.signal.aborted) setDetailError((reason as Error).message);
      }
    }
    void refresh(selectedId);
    return () => { controller.abort(); clearTimeout(next); };
  }, [active, company, selectedId, revision]);

  useEffect(() => {
    if (!active) return;
    return () => {
      mutation.current?.abort();
      mutation.current = null;
      setBusy(false);
      setPreview(undefined);
    };
  }, [active, company]);

  useEffect(() => {
    setPreviewUrl('');
    setPreviewError('');
    if (!active || !preview) return;
    const controller = new AbortController();
    let url: string | undefined;
    previewDocumentJob(company, preview.id, controller.signal).then(blob => {
      if (controller.signal.aborted) return;
      url = URL.createObjectURL(blob);
      setPreviewUrl(url);
    }).catch((reason: Error) => {
      if (!controller.signal.aborted) setPreviewError(reason.message);
    });
    return () => { controller.abort(); if (url) URL.revokeObjectURL(url); };
  }, [active, company, preview]);

  async function run(action: (signal: AbortSignal) => Promise<DocumentJob>, firstPage: boolean) {
    if (mutation.current) return;
    const controller = new AbortController();
    mutation.current = controller;
    setBusy(true);
    try {
      const job = await action(controller.signal);
      if (controller.signal.aborted) return;
      if (firstPage) setOffset(0);
      setSelectedId(job.id);
      setDetail(job);
      setRevision(value => value + 1);
      message.info(states[job.status].label);
    } catch (reason) {
      if (!controller.signal.aborted) message.error((reason as Error).message);
    } finally {
      if (mutation.current === controller) {
        mutation.current = null;
        setBusy(false);
      }
    }
  }

  return (
    <section>
      <div className="page-heading">
        <div><h1>企业资料库</h1><p>上传带文字层的 PDF，单份最多 8 MB、8 页。</p></div>
        <Upload accept=".pdf,application/pdf" showUploadList={false} disabled={!enabled || busy}
          beforeUpload={file => {
            if (file.size > 8 * 1024 * 1024) message.error('PDF 文件大小上限为 8 MB');
            else void run(signal => submitDocumentJob(company, file, signal), true);
            return Upload.LIST_IGNORE;
          }}>
          <Button icon={<UploadOutlined />} loading={busy} disabled={!enabled}>上传 PDF</Button>
        </Upload>
      </div>
      {!enabled && <Alert type="info" title="当前企业暂停提交和重试，已有任务和原件仍可查看。" />}
      {error && <Alert type="error" title={error} action={<Button onClick={() => setRevision(value => value + 1)}>刷新任务</Button>} />}
      <Space orientation="vertical" size={16} style={{ display: 'flex', marginTop: 12 }}>
        <Card title="处理任务">
          <Table rowKey="id" dataSource={rows} pagination={false} scroll={{ x: 620 }} columns={[
            { title: '文件名', dataIndex: 'filename' },
            { title: '处理状态', render: (_, job) => stateTag(job) },
            { title: '尝试', dataIndex: 'attempt' },
            { title: '提交时间', render: (_, job) => new Date(job.createdAt).toLocaleString() },
            { title: 'TBox', render: (_, job) => `v${job.tboxRevision}` },
            { title: '操作', render: (_, job) => <Button type="link" onClick={() => {
              setSelectedId(job.id);
              setRevision(value => value + 1);
            }}>查看详情</Button> },
          ]} />
          <Space style={{ marginTop: 12 }}>
            <Button disabled={!offset} onClick={() => { setRows([]); setOffset(offset - pageSize); }}>上一页</Button>
            <Button disabled={rows.length < pageSize} onClick={() => { setRows([]); setOffset(offset + pageSize); }}>下一页</Button>
          </Space>
        </Card>
        {selected && <Card title={selected.filename} extra={stateTag(selected)}>
          {detailError && <Alert type="error" title={detailError} />}
          {selected.error && <Alert type="warning" title={selected.error} />}
          {selected.result?.extractionError && <Alert type="warning" title={selected.result.extractionError} />}
          <Descriptions size="small" items={[
            { key: 'attempt', label: '尝试次数', children: selected.attempt },
            { key: 'version', label: '抽取版本', children: `TBox v${selected.tboxRevision}` },
            ...(selected.result ? [
              { key: 'pages', label: '原文页数', children: selected.result.page_count },
              ...(selected.result.extractionStatus ? [{
                key: 'extraction', label: 'ABox 抽取', children: extractionLabels[selected.result.extractionStatus],
              }] : []),
              { key: 'facts', label: '本次新增待审', children: selected.result.candidateCount },
            ] : []),
          ]} />
          <Space wrap>
            <Button icon={<FilePdfOutlined />} onClick={() => setPreview(selected)}>预览原 PDF</Button>
            {selected.status === 'failed' && <Button disabled={!enabled || busy}
              onClick={() => void run(signal => retryDocumentJob(company, selected.id, signal), false)}>重试处理</Button>}
            {(selected.result?.extractionStatus === 'failed' || selected.result?.extractionStatus === 'empty') &&
              <Button disabled={!enabled || busy}
                onClick={() => void run(signal => retryDocumentExtraction(company, selected.id, signal), false)}>重试 ABox 抽取</Button>}
            {selected.documentId && (!selected.result?.extractionStatus || selected.result.extractionStatus === 'succeeded') &&
              <Button type="primary" onClick={() => {
              if (selected.documentId) onReview({ id: selected.documentId, name: selected.filename });
            }}>去 ABox 审核</Button>}
          </Space>
          {selected.result?.pages && <Collapse style={{ marginTop: 16 }} items={selected.result.pages.map(page => ({
            key: page.id, label: `第 ${page.page} 页 · ${page.chunks.length} 个文本块 · ${page.tables.length} 个表格`,
            children: <>
              {page.chunks.map(chunk => <p key={chunk.id}>{chunk.text}</p>)}
              {page.tables.map((table, i) => <table key={i} className="document-result-table" aria-label={`第 ${i + 1} 个表格`}>
                <tbody>{table.map((row, j) => <tr key={j}>{row.map((cell, k) => <td key={k}>{cell}</td>)}</tr>)}</tbody>
              </table>)}
            </>,
          }))} />}
        </Card>}
      </Space>
      <Modal open={active && !!preview} title={preview?.filename} width="min(960px, 92vw)" footer={null}
        onCancel={() => setPreview(undefined)}>
        {previewError ? <Alert type="warning" title={previewError} /> : previewUrl
          ? <iframe src={previewUrl} title="原 PDF 预览" style={{ width: '100%', height: '65vh', border: 0 }} />
          : <Spin />}
      </Modal>
    </section>
  );
}
