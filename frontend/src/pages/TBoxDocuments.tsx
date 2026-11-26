import { Alert, App, Button, Card, Checkbox, Select, Space, Spin, Table, Tabs, Tag, Typography } from 'antd';
import { useEffect, useRef, useState } from 'react';
import {
  addTBoxBatchFile, createTBoxBatch, extractTBoxBatch, getTBoxBatch, listTBoxBatches, retryTBoxBatchFile, reviewTBoxCandidate,
  type CompanyId, type DocumentJob, type TBoxBatchSummary, type TBoxDocumentBatch,
} from '../knowledge';
import TBoxCandidateReview from './TBoxCandidateReview';

const batchStates = { draft: '待提取', queued: '已排队', running: '提取中', succeeded: '已提取', failed: '提取失败' };
const parseStates = { queued: '待解析', running: '解析中', succeeded: '已解析', failed: '解析失败' };
const pageSize = 50;

export default function TBoxDocuments({ company, active, enabled, onWritten }: {
  company: CompanyId; active: boolean; enabled: boolean; onWritten: () => Promise<unknown>;
}) {
  const { message } = App.useApp();
  const [summaries, setSummaries] = useState<TBoxBatchSummary[]>([]);
  const [selectedId, setSelectedId] = useState<string>();
  const [detail, setDetail] = useState<TBoxDocumentBatch>();
  const [pane, setPane] = useState('files');
  const [offset, setOffset] = useState(0);
  const [revision, setRevision] = useState(0);
  const [excluded, setExcluded] = useState<string[]>([]);
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const mutation = useRef<AbortController | null>(null);
  const batch = detail?.id === selectedId ? detail : undefined;
  const eligible = batch?.files.filter(file => file.status === 'succeeded' && !excluded.includes(file.id)) ?? [];
  const pending = batch?.candidates.filter(row => row.status === 'pending').length ?? 0;
  const refresh = () => setRevision(value => value + 1);

  useEffect(() => {
    if (!active) return;
    const controller = new AbortController();
    listTBoxBatches(company, offset, controller.signal).then(rows => {
      if (controller.signal.aborted) return;
      setSummaries(rows);
      setSelectedId(previous => previous ?? rows[0]?.id);
    }).catch((reason: Error) => { if (!controller.signal.aborted) setError(reason.message); });
    return () => controller.abort();
  }, [active, company, offset, revision]);

  useEffect(() => {
    if (!active || !selectedId) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load(id: string) {
      try {
        const result = await getTBoxBatch(company, id, controller.signal);
        if (controller.signal.aborted) return;
        setDetail(result);
        setSummaries(previous => previous.map(row => row.id !== result.id ? row : {
          ...row, status: result.status, fileCount: result.files.length,
          firstFilename: result.files[0]?.filename ?? null,
          pendingCount: result.candidates.filter(candidate => candidate.status === 'pending').length,
        }));
        if (result.status === 'queued' || result.status === 'running'
          || (result.status === 'draft' && result.files.some(file => file.status === 'queued' || file.status === 'running'))) {
          timer = setTimeout(() => void load(id), 2000);
        }
      } catch (reason) {
        if (!controller.signal.aborted) setError((reason as Error).message);
      }
    }
    void load(selectedId);
    return () => { controller.abort(); clearTimeout(timer); };
  }, [active, company, selectedId, revision]);

  useEffect(() => () => { mutation.current?.abort(); mutation.current = null; }, [company]);

  async function mutate(action: (signal: AbortSignal) => Promise<void>, showError = true) {
    if (mutation.current) return;
    const controller = new AbortController();
    mutation.current = controller;
    setBusy(true);
    if (showError) setError('');
    try {
      await action(controller.signal);
      if (!controller.signal.aborted) refresh();
    } catch (reason) {
      if (!controller.signal.aborted && !showError) throw reason;
      if (!controller.signal.aborted) setError((reason as Error).message);
    } finally {
      if (mutation.current === controller) {
        mutation.current = null;
        setBusy(false);
      }
    }
  }

  function selectBatch(id: string) {
    setSelectedId(id);
    setExcluded([]);
    setError('');
  }

  async function newBatch(signal: AbortSignal) {
    const result = await createTBoxBatch(company, signal);
    if (!signal.aborted) {
      setOffset(0);
      selectBatch(result.id);
      setPane('files');
    }
    return result.id;
  }

  function addFiles(files: File[]) {
    if (!files.length) return;
    return mutate(async signal => {
      const id = batch?.id ?? await newBatch(signal);
      const failed = [];
      for (const file of files) {
        if (signal.aborted) return;
        try {
          await addTBoxBatchFile(company, id, file, signal);
        } catch (reason) {
          failed.push(file.name + '：' + (reason as Error).message);
        }
      }
      if (!signal.aborted && failed.length) setError(failed.join('；'));
    });
  }

  const batchOptions = summaries.map(item => ({
    value: item.id, label: (item.firstFilename ?? '未添加资料') + ' · ' + new Date(item.createdAt).toLocaleString('zh-CN')
      + ' · ' + batchStates[item.status] + (item.fileCount ? ' · ' + item.fileCount + ' 份' : '')
      + (item.pendingCount ? ' · ' + item.pendingCount + ' 项待审核' : ''),
  }));

  return <section className="tbox-documents-page" aria-labelledby="tbox-documents-heading">
    <div className="page-heading">
      <div><h1 id="tbox-documents-heading">从资料构建 TBox</h1><p>以当前企业 TBox 为底稿。每批最多 8 份 PDF，单份最多 8 MB、8 页。</p></div>
      <Button loading={busy} disabled={!enabled} onClick={() => void mutate(async signal => { await newBatch(signal); })}>新建批次</Button>
    </div>
    {error && <Alert type="error" showIcon title={error} />}
    {!enabled && <Alert type="info" showIcon title="当前企业暂停提交和重试处理任务" />}
    <Card>
      <Space wrap>
        <label>提取批次 <Select aria-label="提取批次" className="tbox-batch-select" options={batchOptions}
          value={selectedId} disabled={busy} onChange={selectBatch} placeholder="选择历史批次" /></label>
        {offset > 0 && <Button disabled={busy} onClick={() => setOffset(offset - pageSize)}>较新批次</Button>}
        {summaries.length === pageSize && <Button disabled={busy} onClick={() => setOffset(offset + pageSize)}>较早批次</Button>}
        <Button disabled={busy} onClick={() => { setError(''); refresh(); }}>刷新</Button>
      </Space>
      <Tabs activeKey={pane} onChange={setPane} items={[
        { key: 'files', label: '资料导入与提取', children: <>
          <Space wrap className="tbox-review-filters">
            <input ref={input} type="file" accept=".pdf,application/pdf" multiple hidden onChange={event => {
              const files = Array.from(event.target.files ?? []);
              event.target.value = '';
              void addFiles(files);
            }} />
            <Button disabled={!enabled || busy || Boolean(selectedId && !batch) || Boolean(batch && batch.status !== 'draft')}
              onClick={() => input.current?.click()}>添加资料</Button>
            {batch && <Tag color={batch.status === 'failed' ? 'error' : undefined}>{batchStates[batch.status]}</Tag>}
            {batch?.tboxRevision != null && <Typography.Text type="secondary">提取使用 TBox 修订 {batch.tboxRevision}</Typography.Text>}
          </Space>
          {selectedId && !batch ? <Spin /> : <Table<DocumentJob> rowKey="id" dataSource={batch?.files ?? []} size="small" pagination={false}
            locale={{ emptyText: '请添加客户的手册、规范、需求单或合同。' }}
            columns={[
              { title: '文件名称', dataIndex: 'filename' },
              { title: '解析状态', render: (_, file) => <><Tag color={file.status === 'failed' ? 'error' : file.status === 'succeeded' ? 'success' : undefined}>
                {parseStates[file.status]}</Tag>{file.error}</> },
              { title: '纳入提取', width: 110, render: (_, file) => batch?.status === 'draft'
                ? <Checkbox aria-label={'纳入提取：' + file.filename} disabled={busy || file.status !== 'succeeded'}
                    checked={file.status === 'succeeded' && !excluded.includes(file.id)}
                    onChange={event => setExcluded(items => event.target.checked ? items.filter(id => id !== file.id) : [...items, file.id])} />
                : batch?.selectedJobs.includes(file.id) ? '已选' : '—' },
              { title: '操作', width: 90, render: (_, file) => file.status === 'failed' && batch && <Button size="small" disabled={!enabled || busy}
                onClick={() => void mutate(async signal => { await retryTBoxBatchFile(company, batch.id, file.id, signal); })}>重试解析</Button> },
            ]} />}
          {batch?.error && <Alert type="error" showIcon title={batch.error} />}
          {batch && <Space wrap className="tbox-review-filters">
            {batch.status === 'draft' && <Button type="primary" disabled={!enabled || busy || !eligible.length} onClick={() =>
              void mutate(async signal => { await extractTBoxBatch(company, batch.id, eligible.map(file => file.id), signal); })}>
              {'开始提取（' + eligible.length + ' 份）'}
            </Button>}
            {batch.status === 'failed' && <Button disabled={!enabled || busy} onClick={() => void mutate(async signal => {
              await extractTBoxBatch(company, batch.id, batch.selectedJobs, signal);
            })}>重试提取</Button>}
            {batch.status === 'succeeded' && <Button type="primary" onClick={() => setPane('review')}>进入候选审核</Button>}
          </Space>}
        </> },
        { key: 'review', label: '候选审核（' + pending + '）', children: batch?.status === 'succeeded'
          ? <TBoxCandidateReview key={batch.id} batch={batch} busy={busy} onReview={(row, command) => mutate(async signal => {
            const updated = await reviewTBoxCandidate(company, batch.id, row.id, command, signal);
            if (signal.aborted) return;
            setDetail(updated);
            if (command.action === 'approve' || command.action === 'merge') {
              await onWritten().catch(() => { void message.warning('工作台暂未刷新，请重试加载。'); });
            }
          }, false)} />
          : <Typography.Text type="secondary">提取完成后可逐项审核候选。</Typography.Text> },
      ]} />
    </Card>
  </section>;
}
