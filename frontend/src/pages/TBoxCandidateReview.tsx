import { Button, Input, Select, Space, Table, Tag, Typography } from 'antd';
import { useState } from 'react';
import { termKinds, valueTypes, type TBoxCandidateStatus, type TBoxDocumentBatch,
  type TBoxDocumentCandidate, type TBoxReviewCommand, type Term, type TermKind } from '../knowledge';

const statuses = { pending: '待审核', approved: '已写入', merged: '已合并', rejected: '已驳回' };

function structureText(term: Term, names: Record<string, string>) {
  const structure = term.structure;
  if (structure && 'sourceClassId' in structure) {
    return [structure.sourceClassId, structure.targetClassId].map(id => names[id] ?? '类已移除').join(' → ');
  }
  if (structure && 'ownerClassId' in structure) {
    return (names[structure.ownerClassId] ?? '类已移除') + ' · ' + valueTypes[structure.valueType];
  }
  return '';
}

export default function TBoxCandidateReview({ batch, busy, onReview }: {
  batch: TBoxDocumentBatch; busy: boolean;
  onReview: (row: TBoxDocumentCandidate, command: TBoxReviewCommand) => Promise<void>;
}) {
  const [kind, setKind] = useState<TermKind | 'all'>('all');
  const [status, setStatus] = useState<TBoxCandidateStatus | 'all'>('pending');
  const [expanded, setExpanded] = useState<Record<string, 'source' | 'similar'>>({});
  const [drafts, setDrafts] = useState<Record<string, { definition: string; version: number }>>({});
  const [errors, setErrors] = useState<Record<string, string>>({});
  const rows = batch.candidates.filter(row => (kind === 'all' || row.kind === kind) && (status === 'all' || row.status === status));

  function toggle(id: string, pane: 'source' | 'similar') {
    setExpanded(current => {
      const updated = { ...current };
      if (updated[id] === pane) delete updated[id];
      else updated[id] = pane;
      return updated;
    });
  }

  function clearDraft(id: string) {
    setDrafts(current => {
      const updated = { ...current };
      delete updated[id];
      return updated;
    });
  }

  async function decide(row: TBoxDocumentCandidate, action: TBoxReviewCommand['action'], targetIri?: string) {
    const draft = drafts[row.id];
    setErrors(current => ({ ...current, [row.id]: '' }));
    try {
      await onReview(row, { action, version: draft?.version ?? row.version, definition: draft?.definition,
        targetIri, currentRevision: batch.currentRevision });
      clearDraft(row.id);
    } catch (reason) {
      setErrors(current => ({ ...current, [row.id]: (reason as Error).message }));
    }
  }

  function termPanel(term: Term, definition = term.definition) {
    return <Space orientation="vertical" size={4}>
      <strong>{term.label}</strong>
      <Typography.Text type="secondary">{structureText(term, batch.classNames)}</Typography.Text>
      <span>{definition}</span><code className="tbox-review-iri">{term.iri}</code>
      {Boolean(term.aliases?.length) && <Typography.Text type="secondary">相似名称 · {term.aliases?.join('、')}</Typography.Text>}
    </Space>;
  }

  return <>
    <Space wrap className="tbox-review-filters">
      <label>类型 <Select aria-label="类型" value={kind} onChange={setKind} options={[
        { value: 'all', label: '全部类型' }, ...Object.entries(termKinds).map(([value, label]) => ({ value, label })),
      ]} /></label>
      <label>状态 <Select aria-label="状态" value={status} onChange={setStatus} options={[
        { value: 'all', label: '全部' }, { value: 'approved', label: '已写入' }, { value: 'pending', label: '待审核' },
      ]} /></label>
      <Typography.Text type="secondary" aria-live="polite">显示 {rows.length} 项</Typography.Text>
    </Space>
    <Table<TBoxDocumentCandidate> rowKey="id" dataSource={rows} scroll={{ x: 1050 }} size="small"
      pagination={rows.length > 20 ? { pageSize: 20, showSizeChanger: false } : false}
      locale={{ emptyText: status === 'pending' && kind === 'all' ? '本批候选已审核完毕' : '没有符合筛选条件的候选' }}
      expandable={{
        showExpandColumn: false, expandedRowKeys: rows.filter(row => expanded[row.id]).map(row => row.id),
        expandedRowRender: row => expanded[row.id] === 'source' ? (
          <div className="tbox-evidence">{row.evidence.map(item =>
            <div key={JSON.stringify(item)}>
              <Typography.Text strong>{item.filename} · 第 {item.page} 页</Typography.Text>
              <blockquote><mark>{item.excerpt}</mark></blockquote>
            </div>)}</div>
        ) : (
          <div className="tbox-comparison">
            <section><Typography.Text type="secondary">本批候选</Typography.Text>{termPanel(row, drafts[row.id]?.definition)}</section>
            <section><Typography.Text type="secondary">企业 TBox 中的相似词条</Typography.Text>
              {row.similar.length === 0 && <p>相似词条已变更，请核对当前 TBox。</p>}
              {row.similar.map(term => <div className="tbox-match" key={term.id}>
                {termPanel(term)}
                {row.status === 'pending' && (term.mergeable
                  ? <Button type="primary" size="small" disabled={busy} onClick={() => void decide(row, 'merge', term.iri)}>合并到此词条</Button>
                  : <Typography.Text type="secondary">合并要求两项结构一致。请先核对关联类和值类型。</Typography.Text>)}
              </div>)}
            </section>
          </div>
        ),
      }}
      columns={[
        { title: '类型', width: 86, render: (_, row) => (
          <span>{row.similar.length > 0 && <span className="tbox-similar-dot" role="img" aria-label="疑似重复" />}<Tag>{termKinds[row.kind]}</Tag></span>
        ) },
        { title: '名称与结构', width: 150, render: (_, row) => <>
          <strong>{row.label}</strong><small className="tbox-review-structure">
            {row.mergedIri ? '合并至 ' + (row.mergedLabel ?? row.mergedIri) : structureText(row, batch.classNames)}
          </small>
        </> },
        { title: 'IRI（自动生成）', width: 190, render: (_, row) => <code className="tbox-review-iri">{row.mergedIri ?? row.iri}</code> },
        { title: '业务定义', render: (_, row) => {
          const draft = drafts[row.id];
          if (row.status !== 'pending') return row.definition;
          if (!draft) return <button type="button" className="tbox-definition-button" aria-label={'编辑' + row.label + '的业务定义'}
            onClick={() => setDrafts(current => ({ ...current, [row.id]: { definition: row.definition, version: row.version } }))}>{row.definition}</button>;
          return <Space orientation="vertical" size={4} className="tbox-definition-editor">
            <Input.TextArea aria-label={row.label + '的业务定义'} value={draft.definition} maxLength={1000} autoFocus
              autoSize={{ minRows: 2, maxRows: 8 }}
              onChange={event => setDrafts(current => ({ ...current, [row.id]: { ...draft, definition: event.target.value } }))}
              onKeyDown={event => { if (event.key === 'Escape') clearDraft(row.id); }} />
            {draft.version !== row.version && <Typography.Text type="warning">候选已更新，请取消后重新编辑。</Typography.Text>}
            <Space>
              <Button size="small" onClick={() => clearDraft(row.id)}>取消</Button>
              <Button size="small" disabled={busy || draft.version !== row.version || !draft.definition.trim()}
                onClick={() => void decide(row, 'save')}>保存</Button>
            </Space>
          </Space>;
        } },
        { title: '原文依据', width: 96, render: (_, row) => (
          <Button type="link" size="small" aria-expanded={expanded[row.id] === 'source'} onClick={() => toggle(row.id, 'source')}>
            {expanded[row.id] === 'source' ? '收起' : '展开'}（{row.evidence.length}）
          </Button>
        ) },
        { title: '状态', width: 86, render: (_, row) => (
          <Tag color={row.status === 'pending' ? 'gold' : row.status === 'rejected' ? 'default' : 'success'}>{statuses[row.status]}</Tag>
        ) },
        { title: '操作', fixed: 'right', width: 185, render: (_, row) => (<>
          {row.status === 'pending' && <Space wrap size={4}>
            {row.similar.length > 0 && <Button type="link" danger size="small" aria-expanded={expanded[row.id] === 'similar'}
              onClick={() => toggle(row.id, 'similar')}>查看相似</Button>}
            <Button size="small" disabled={busy} onClick={() => void decide(row, 'reject')}>驳回</Button>
            <Button type="primary" size="small" disabled={busy} onClick={() => void decide(row, 'approve')}>确认并写入 TBox</Button>
          </Space>}
          {errors[row.id] && <div role="alert"><Typography.Text type="danger">{errors[row.id]}</Typography.Text></div>}
        </>) },
      ]}
    />
  </>;
}
