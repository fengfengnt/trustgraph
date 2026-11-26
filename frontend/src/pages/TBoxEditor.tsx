import { PlusOutlined } from '@ant-design/icons';
import { ProCard } from '@ant-design/pro-components';
import { Alert, App, Button, Empty, Modal, Select, Space, Table, Tabs, Tag, Tree, Upload } from 'antd';
import { useState } from 'react';
import { applyTBox, listTBoxImports, previewTBox, reverseTBox, termKinds, valueTypes,
  type TBoxImport, type Term, type TermDraft, type TermKind, type TermSaveReceipt } from '../knowledge';
import TBoxGraph from './TBoxGraph';
import TBoxTermForm, { type TermPreset } from './TBoxTermForm';

const kinds = Object.keys(termKinds) as TermKind[];
const newTerm = (kind: TermKind): TermDraft => ({ id: crypto.randomUUID(), kind, label: '', definition: '' });
type GraphEdit = { term: TermDraft; preset?: TermPreset; pick?: 'relation' | 'attribute'; existing?: Term };

export default function TBoxEditor({ company, terms, revision, onSave, onRefresh, onImport }: {
  company: string;
  terms: Term[];
  revision: number;
  onSave: (term: TermDraft, baseRevision: number) => Promise<TermSaveReceipt>;
  onRefresh: () => Promise<{ terms: Term[]; tboxRevision: number }>;
  onImport: () => void;
}) {
  const [tab, setTab] = useState('directory');
  const [selection, setSelection] = useState<TermDraft | { id: string } | undefined>(() => terms[0]);
  const [classId, setClassId] = useState<string>();
  const [graphEdit, setGraphEdit] = useState<GraphEdit>();
  const [graphBusy, setGraphBusy] = useState(false);
  const { message } = App.useApp();
  const [draft, setDraft] = useState<TBoxImport>();
  const [iris, setIris] = useState<string[]>([]);
  const [importing, setImporting] = useState(false);
  const [history, setHistory] = useState<Awaited<ReturnType<typeof listTBoxImports>>>();
  const currentSelection = terms.find(term => term.id === selection?.id);
  const selected = currentSelection ?? (selection && 'kind' in selection ? selection : undefined);
  const selectedClass = terms.find(term => term.kind === 'class' && term.id === classId);
  const attributes = terms.filter(term => term.structure && 'ownerClassId' in term.structure
    && term.structure.ownerClassId === selectedClass?.id);
  const graphTerm = graphEdit && (graphEdit.existing ?? graphEdit.term);
  const choiceLabel = graphEdit?.pick === 'relation' ? '关系' : '属性';
  const formProps = { terms, revision, onSave, onRefresh };
  const treeData = kinds.map(kind => ({
    key: kind,
    title: termKinds[kind],
    selectable: false,
    children: terms.filter(term => term.kind === kind).map(term => ({
      key: term.id,
      title: term.label,
      isLeaf: true,
    })),
  }));

  function editOnGraph(id: string) {
    const term = terms.find(item => item.id === id);
    if (term) setGraphEdit({ term });
  }

  function startOnGraph(kind: TermKind, preset?: TermPreset) {
    setGraphEdit({ term: newTerm(kind), preset, pick: kind === 'class' ? undefined : kind });
  }

  function graphSaved(id: string) {
    if (graphTerm?.kind === 'class') setClassId(id);
    setSelection({ id });
    setGraphEdit(current => current === graphEdit ? undefined : current);
    message.success('已保存本体定义');
  }

  function switchTab(key: string) {
    if (currentSelection) setSelection(currentSelection);
    else if (selected?.iri) setSelection(undefined);
    setTab(key);
  }

  async function previewImport(file: File) {
    setImporting(true);
    try {
      setDraft(await previewTBox(company, file));
      setIris([]);
    } catch (reason) {
      message.error((reason as Error).message);
    } finally {
      setImporting(false);
    }
  }

  async function confirmImport() {
    if (!draft || !iris.length) return;
    setImporting(true);
    try {
      const result = await applyTBox(company, draft.id, iris);
      message.success(`已采纳 ${result.count} 项，当前 TBox v${result.revision}`);
      setDraft(undefined);
      onImport();
    } catch (reason) {
      message.error((reason as Error).message);
    } finally {
      setImporting(false);
    }
  }

  return (
    <section>
      <div className="page-heading">
        <div>
          <h1>企业本体 TBox</h1>
          <p>管理当前公司的类、关系与数据属性。</p>
        </div>
        <Space>
          <Button disabled={importing} onClick={() => void listTBoxImports(company).then(setHistory)
            .catch(error => message.error((error as Error).message))}>导入记录</Button>
          <Upload accept=".ttl,.owl" showUploadList={false} disabled={importing}
            beforeUpload={file => { void previewImport(file); return Upload.LIST_IGNORE; }}>
            <Button loading={importing}>导入 OWL / Turtle</Button>
          </Upload>
          {tab === 'directory' && <Button icon={<PlusOutlined />} type="primary" onClick={() => setSelection(newTerm('class'))}>新建定义</Button>}
        </Space>
      </div>
      {history && <Modal open title="最近的 TBox 导入记录" footer={null} onCancel={() => setHistory(undefined)}>
        <Table rowKey="id" dataSource={history} size="small" pagination={{ pageSize: 8 }} columns={[
          { title: '文件', dataIndex: 'filename' },
          { title: '状态', render: (_, row) => row.status === 'applied' ? `已采纳 · v${row.applied_revision}` : '草稿' },
          { title: '操作', render: (_, row) => row.status === 'applied' && <Button type="link" onClick={() => void reverseTBox(company, row.id)
            .then(result => { setHistory(undefined); setDraft(result); setIris([]); })
            .catch(error => message.error((error as Error).message))}>预览撤回差异</Button> },
        ]} />
      </Modal>}
      {draft && <Modal open width="min(1000px, 92vw)" title={`${draft.filename} · 基于 TBox v${draft.revision}`}
        okText="采纳所选差异" confirmLoading={importing} okButtonProps={{ disabled: !iris.length }}
        onCancel={() => setDraft(undefined)} onOk={() => void confirmImport()}>
        {!!draft.warnings.length && <Alert type="warning" title="以下结构不纳入导入"
          description={<ul>{draft.warnings.map(warning => <li key={warning}>{warning}</li>)}</ul>} />}
        <Table rowKey="iri" dataSource={draft.changes} size="small" pagination={{ pageSize: 10 }}
          scroll={{ x: 570 }} rowSelection={{
            selectedRowKeys: iris, onChange: keys => setIris(keys.map(String)),
            getCheckboxProps: row => ({ disabled: row.operation === 'conflict' || row.operation === 'unchanged' }),
          }}
          columns={[
            { title: '差异', render: (_, row) => ({ add: '新增', update: '修改', remove: '删除', conflict: '类型冲突', unchanged: '无变化' })[row.operation] },
            { title: 'IRI', dataIndex: 'iri' },
            { title: '当前', render: (_, row) => row.before && <>{row.before.label}<div>{row.before.definition}</div></> },
            { title: '应用后', render: (_, row) => row.after ? <>{row.after.label}<div>{row.after.definition}</div></> : '删除定义' },
          ]} />
      </Modal>}
      <Tabs activeKey={tab} onChange={switchTab} items={[
        { key: 'directory', label: '目录', children: <div className="tbox-grid">
          <ProCard title="本体目录" variant="outlined">
            <Tree aria-label="本体目录" blockNode defaultExpandedKeys={kinds} selectedKeys={selected ? [selected.id] : []}
              treeData={treeData} onSelect={keys => {
                const term = terms.find(item => item.id === keys[0]);
                if (term) setSelection(term);
              }} />
          </ProCard>
          <ProCard title={selected?.label || (selected ? '新建定义' : '定义详情')}
            extra={selected && <Tag color="blue">{termKinds[selected.kind]}</Tag>} variant="outlined">
            {selected && tab === 'directory'
              ? <TBoxTermForm key={selected.id} term={selected} syncPristine {...formProps}
                  onSaved={id => {
                    setSelection(current => current?.id === id ? { id } : current);
                    message.success('已保存本体定义');
                  }} onCancel={() => setSelection(undefined)} />
              : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="选择一项定义查看详情" />}
          </ProCard>
        </div> },
        { key: 'graph', label: '关系图', children: <div className="tbox-graph-layout">
          <div className="tbox-graph-main">
            <Space wrap className="tbox-graph-actions">
              <Button icon={<PlusOutlined />} type="primary" onClick={() => startOnGraph('class')}>新建类</Button>
              <Button disabled={!terms.some(term => term.kind === 'class')}
                onClick={() => startOnGraph('relation', { sourceClassId: selectedClass?.id })}>新建关系</Button>
            </Space>
            <TBoxGraph terms={terms} selectedClassId={classId} onSelectClass={setClassId}
              onSelectRelation={editOnGraph} onConnect={edge => startOnGraph('relation', edge)} />
          </div>
          <ProCard variant="outlined" title={selectedClass?.label ?? '类详情'}>
            {selectedClass ? <>
              {selectedClass.definition && <p className="tbox-class-definition">{selectedClass.definition}</p>}
              {Boolean(selectedClass.aliases?.length) && <p className="tbox-class-definition">相似名称 · {selectedClass.aliases?.join('、')}</p>}
              <Space wrap>
                <Button onClick={() => editOnGraph(selectedClass.id)}>编辑类</Button>
                <Button onClick={() => startOnGraph('attribute', { ownerClassId: selectedClass.id })}>添加属性</Button>
              </Space>
              {attributes.length > 0 && <ul className="tbox-attribute-list" aria-label="类属性">{attributes.map(term => <li key={term.id}>
                <Button type="link" onClick={() => editOnGraph(term.id)}>{term.label}</Button>
                {term.structure && 'valueType' in term.structure && <Tag>{valueTypes[term.structure.valueType]}</Tag>}
              </li>)}</ul>}
            </> : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="选择类查看详情与属性" />}
          </ProCard>
        </div> },
      ]} />
      {graphEdit && graphTerm && <Modal open title={graphTerm.iri ? `编辑${termKinds[graphTerm.kind]}` : `新建${termKinds[graphTerm.kind]}`}
        width="min(620px, 92vw)" footer={null} mask={{ closable: false }} closable={!graphBusy} keyboard={!graphBusy}
        onCancel={() => { if (!graphBusy) setGraphEdit(undefined); }}>
        {graphEdit.pick && <label className="tbox-term-choice">
          <span>{choiceLabel}定义</span>
          <Select aria-label={`${choiceLabel}定义`} disabled={graphBusy} showSearch virtual={false} optionFilterProp="label"
            value={graphEdit.existing?.id ?? 'new'} options={[
              { label: `新建${choiceLabel}`, value: 'new' },
              ...terms.filter(term => term.kind === graphEdit.pick && (!term.structure || term.id === graphEdit.existing?.id))
                .map(term => ({ label: term.label, value: term.id })),
            ]} onChange={id => setGraphEdit({ ...graphEdit, existing: terms.find(term => term.id === id) })} />
        </label>}
        <TBoxTermForm key={graphTerm.id} term={graphTerm} preset={graphEdit.preset} fixedKind {...formProps}
          onBusyChange={setGraphBusy} onSaved={graphSaved} onCancel={() => setGraphEdit(undefined)} />
      </Modal>}
    </section>
  );
}
