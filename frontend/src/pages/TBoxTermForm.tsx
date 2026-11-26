import { Alert, Button, Form, Input, Select, Space, Tag, Typography } from 'antd';
import { useEffect, useRef, useState } from 'react';
import { ApiError, termKinds, valueTypes, type Term, type TermDraft, type TermKind, type TermSaveReceipt, type ValueType } from '../knowledge';

export type TermPreset = { sourceClassId?: string; targetClassId?: string; ownerClassId?: string };
type Fields = TermPreset & { kind: TermKind; label: string; definition?: string; valueType?: ValueType };
type Snapshot = { terms: Term[]; tboxRevision: number };

export default function TBoxTermForm({ term, terms, revision, preset, fixedKind, syncPristine, onSave, onRefresh, onSaved, onCancel, onBusyChange }: {
  term: TermDraft;
  terms: Term[];
  revision: number;
  preset?: TermPreset;
  fixedKind?: boolean;
  syncPristine?: boolean;
  onSave: (term: TermDraft, baseRevision: number) => Promise<TermSaveReceipt>;
  onRefresh: () => Promise<Snapshot>;
  onSaved: (id: string) => void;
  onCancel: () => void;
  onBusyChange?: (busy: boolean) => void;
}) {
  const [form] = Form.useForm<Fields>();
  const [baseRevision, setBaseRevision] = useState(revision);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [conflict, setConflict] = useState<{ snapshot?: Snapshot }>();
  const [needsReadback, setNeedsReadback] = useState(false);
  const dirty = useRef(false);
  const kind = Form.useWatch('kind', form) ?? term.kind;
  const source = Form.useWatch('sourceClassId', form);
  const target = Form.useWatch('targetClassId', form);
  const owner = Form.useWatch('ownerClassId', form);
  const valueType = Form.useWatch('valueType', form);
  const classes = terms.filter(item => item.kind === 'class').map(item => ({ label: item.label, value: item.id }));
  const latest = conflict?.snapshot?.terms.find(item => item.id === term.id);
  const removed = Boolean(term.iri && !terms.some(item => item.id === term.id));
  const classLabel = (id: string) => terms.find(item => item.id === id)?.label ?? id;

  useEffect(() => {
    if (!syncPristine || dirty.current || busy || conflict || needsReadback || removed || !term.iri) return;
    form.setFieldsValue({ kind: term.kind, label: term.label, definition: term.definition,
      sourceClassId: undefined, targetClassId: undefined, ownerClassId: undefined, valueType: undefined, ...term.structure });
    setBaseRevision(revision);
  }, [syncPristine, term, revision, form, busy, conflict, needsReadback, removed]);

  function markBusy(value: boolean) {
    setBusy(value);
    onBusyChange?.(value);
  }

  async function readLatest() {
    try {
      const snapshot = await onRefresh();
      setError('');
      setConflict({ snapshot });
    } catch (reason) {
      setConflict({});
      setError((reason as Error).message);
    }
  }

  async function finish(fields: Fields) {
    if (busy || conflict || needsReadback || removed) return;
    const { sourceClassId, targetClassId, ownerClassId, valueType } = fields;
    let structure: TermDraft['structure'] = null;
    if (fields.kind === 'relation') {
      if (Boolean(sourceClassId) !== Boolean(targetClassId)) {
        setError('请同时选择起点类和终点类');
        return;
      }
      if (sourceClassId && targetClassId) structure = { sourceClassId, targetClassId };
    } else if (fields.kind === 'attribute') {
      if (Boolean(ownerClassId) !== Boolean(valueType)) {
        setError('请同时选择所属类和值类型');
        return;
      }
      if (ownerClassId && valueType) structure = { ownerClassId, valueType };
    }

    markBusy(true);
    setError('');
    try {
      const saved = await onSave({ id: term.id, kind: fields.kind, label: fields.label.trim(),
        definition: (fields.definition ?? '').trim(), iri: term.iri, structure }, baseRevision);
      setBaseRevision(saved.revision);
      if (saved.refreshed) {
        dirty.current = false;
        onSaved(term.id);
      }
      else setNeedsReadback(true);
    } catch (reason) {
      if (reason instanceof ApiError && reason.code === 'tbox_revision_conflict') await readLatest();
      else setError((reason as Error).message);
    } finally {
      markBusy(false);
    }
  }

  async function readSaved() {
    markBusy(true);
    setError('');
    try {
      await onRefresh();
      dirty.current = false;
      setNeedsReadback(false);
      onSaved(term.id);
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      markBusy(false);
    }
  }

  return (
    <Form<Fields> form={form} layout="vertical" initialValues={{ ...term, ...term.structure, ...preset }}
      onFinish={finish} onValuesChange={() => { dirty.current = true; }} disabled={busy || needsReadback}>
      {error && <Alert className="tbox-form-notice" type="error" title={error} />}
      {removed && !conflict && <Alert className="tbox-form-notice" type="warning" title="此定义已移除，请重新选择。" />}
      {conflict && <Alert className="tbox-form-notice" type="warning" title="TBox 已变更，请核对最新定义"
        description={latest ? <>
          <div>当前名称 · {latest.label}</div>
          {latest.definition && <div>当前定义 · {latest.definition}</div>}
          {latest.structure && ('sourceClassId' in latest.structure
            ? <div>{classLabel(latest.structure.sourceClassId)} → {classLabel(latest.structure.targetClassId)}</div>
            : <div>{classLabel(latest.structure.ownerClassId)} · {valueTypes[latest.structure.valueType]}</div>)}
        </> : removed ? '此定义已移除，请关闭表单后重新选择。' : '草稿已保留。'}
        action={!removed && (conflict.snapshot
          ? <Button disabled={busy} onClick={() => { setBaseRevision(conflict.snapshot!.tboxRevision); setConflict(undefined); }}>核对后继续编辑</Button>
          : <Button disabled={busy} onClick={() => void readLatest()}>加载最新定义</Button>)} />}
      {needsReadback && <Alert className="tbox-form-notice" type="info" title="已保存，暂时无法读取最新定义"
        action={<Button disabled={busy} onClick={() => void readSaved()}>重新读取</Button>} />}
      <div className="form-columns">
        <Form.Item label="名称" name="label" rules={[{ required: true, whitespace: true, message: '请输入名称' }]}>
          <Input aria-label="名称" maxLength={80} />
        </Form.Item>
        <Form.Item label="类型" name="kind" rules={[{ required: true }]}>
          <Select disabled={busy || needsReadback || fixedKind || Boolean(term.iri)}
            options={Object.entries(termKinds).map(([value, label]) => ({ value, label }))} />
        </Form.Item>
      </div>
      {term.iri && <Form.Item label="IRI"><Typography.Text code copyable>{term.iri}</Typography.Text></Form.Item>}
      {term.iri && kind === 'class' && <Form.Item label="相似名称">
        {term.aliases?.length ? <Space wrap>{term.aliases.map(name => <Tag key={name}>{name}</Tag>)}</Space>
          : <Typography.Text type="secondary">暂无已确认的相似名称</Typography.Text>}
      </Form.Item>}
      {kind === 'relation' && <>
        <div className="form-columns">
          <Form.Item label="起点类" name="sourceClassId">
            <Select aria-label="起点类" allowClear showSearch virtual={false} optionFilterProp="label" options={classes} />
          </Form.Item>
          <Form.Item label="终点类" name="targetClassId">
            <Select aria-label="终点类" allowClear showSearch virtual={false} optionFilterProp="label" options={classes} />
          </Form.Item>
        </div>
        {(source || target) && <Button type="link" onClick={() => {
          dirty.current = true;
          form.setFieldsValue({ sourceClassId: undefined, targetClassId: undefined });
        }}>移除连线</Button>}
      </>}
      {kind === 'attribute' && <>
        <div className="form-columns">
          <Form.Item label="所属类" name="ownerClassId">
            <Select aria-label="所属类" allowClear showSearch virtual={false} optionFilterProp="label" options={classes} />
          </Form.Item>
          <Form.Item label="值类型" name="valueType">
            <Select aria-label="值类型" allowClear virtual={false}
              options={Object.entries(valueTypes).map(([value, label]) => ({ value, label }))} />
          </Form.Item>
        </div>
        {(owner || valueType) && <Button type="link" onClick={() => {
          dirty.current = true;
          form.setFieldsValue({ ownerClassId: undefined, valueType: undefined });
        }}>解除属性挂接</Button>}
      </>}
      <Form.Item label="定义" name="definition">
        <Input.TextArea rows={3} maxLength={1000} />
      </Form.Item>
      <Space>
        <Button disabled={busy || Boolean(conflict) || needsReadback || removed} type="primary" htmlType="submit" loading={busy}>保存定义</Button>
        <Button disabled={busy} onClick={() => { form.resetFields(); onCancel(); }}>取消</Button>
      </Space>
    </Form>
  );
}
