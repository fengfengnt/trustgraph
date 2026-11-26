import {
  Background, BaseEdge, Controls, EdgeLabelRenderer, Handle, MarkerType, Position, ReactFlow, getBezierPath,
  type Edge, type EdgeProps, type Node, type NodeProps, type OnNodesChange, type XYPosition,
} from '@xyflow/react';
import '@xyflow/react/dist/style.css';
import { Button, Empty } from 'antd';
import { useState } from 'react';
import { valueTypes, type Term } from '../knowledge';

type Relation = { sourceClassId: string; targetClassId: string };
type ClassNode = Node<{ term: Term; attributes: Term[] }, 'class'>;
type RelationEdge = Edge<{ label: string; offset: number; loopOffset: number; open: () => void }, 'relation'>;

function ClassCard({ data: { term, attributes }, selected }: NodeProps<ClassNode>) {
  const [expanded, setExpanded] = useState(false);
  return <div className={`tbox-class-node${selected ? ' tbox-class-node-selected' : ''}`} data-tbox-node={term.id}>
    <Handle type="target" position={Position.Left} data-tbox-handle="target" />
    <button className="tbox-node-title" type="button" title={term.label}>{term.label}</button>
    {!!attributes.length && <>
      <Button className="nodrag" type="text" size="small" aria-label={expanded ? '折叠属性' : '展开属性'}
        aria-expanded={expanded} onClick={event => { event.stopPropagation(); setExpanded(value => !value); }}>
        {attributes.length} 项属性 {expanded ? '▴' : '▾'}
      </Button>
      {expanded && <ul className="nowheel nodrag">{attributes.map(attribute => <li key={attribute.id}>
        <span>{attribute.label}</span>
        {attribute.structure && 'valueType' in attribute.structure && <span>{valueTypes[attribute.structure.valueType]}</span>}
      </li>)}</ul>}
    </>}
    <Handle type="source" position={Position.Right} data-tbox-handle="source" />
  </div>;
}

function RelationLine(props: EdgeProps<RelationEdge>) {
  const { id, sourceX, sourceY, targetX, targetY, markerEnd, data } = props;
  if (!data) return null;
  let [path, labelX, labelY] = getBezierPath(props);
  if (props.source === props.target || data.offset) {
    const curve = props.source === props.target ? -86 - data.loopOffset * 30 : data.offset;
    const reach = Math.max(42, Math.abs(targetX - sourceX) / 2);
    path = `M ${sourceX},${sourceY} C ${sourceX + reach},${sourceY + curve} ${targetX - reach},${targetY + curve} ${targetX},${targetY}`;
    labelX = (sourceX + targetX) / 2;
    labelY = (sourceY + targetY) / 2 + curve * .75;
  }
  return <>
    <BaseEdge id={id} path={path} markerEnd={markerEnd} />
    <EdgeLabelRenderer>
      <button type="button" className="tbox-edge-label nodrag nopan" data-tbox-edge={id} title={data.label}
        style={{ transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)` }} onClick={data.open}>{data.label}</button>
    </EdgeLabelRenderer>
  </>;
}

const nodeTypes = { class: ClassCard };
const edgeTypes = { relation: RelationLine };
const fitOptions = { padding: .24, maxZoom: 1.15 };

export default function TBoxGraph({ terms, selectedClassId, onSelectClass, onSelectRelation, onConnect }: {
  terms: Term[];
  selectedClassId?: string;
  onSelectClass: (id: string) => void;
  onSelectRelation: (id: string) => void;
  onConnect: (relation: Relation) => void;
}) {
  const [positions, setPositions] = useState<Record<string, XYPosition>>({});
  const byClass = new Map<string, Term[]>();
  const groups = new Map<string, RelationEdge[]>();
  for (const term of terms) {
    const { structure } = term;
    if (!structure) continue;
    if ('ownerClassId' in structure) {
      const attributes = byClass.get(structure.ownerClassId) ?? [];
      attributes.push(term);
      byClass.set(structure.ownerClassId, attributes);
    } else {
      const { sourceClassId: source, targetClassId: target } = structure;
      const key = [source, target].sort().join(':');
      const edges = groups.get(key) ?? [];
      edges.push({ id: term.id, source, target, type: 'relation', ariaLabel: term.label,
        markerEnd: { type: MarkerType.ArrowClosed, color: '#566e91' },
        data: { label: term.label, offset: 0, loopOffset: 0, open: () => onSelectRelation(term.id) } });
      groups.set(key, edges);
    }
  }
  const edges = Array.from(groups.values()).flatMap(group => group.map((edge, index) => ({
    ...edge, data: { ...edge.data!, loopOffset: index, offset: (index - (group.length - 1) / 2) * 48 },
  })));
  const nodes: ClassNode[] = terms.filter(term => term.kind === 'class').map((term, index) => ({
    id: term.id, type: 'class', ariaLabel: term.label, selected: term.id === selectedClassId,
    position: positions[term.id] ?? { x: (index % 3) * 310, y: Math.floor(index / 3) * 235 },
    data: { term, attributes: byClass.get(term.id) ?? [] },
  }));

  const moveNodes: OnNodesChange<ClassNode> = changes => {
    const moved: Record<string, XYPosition> = {};
    for (const change of changes) {
      if (change.type === 'position' && change.position) moved[change.id] = change.position;
    }
    if (Object.keys(moved).length) setPositions(current => ({ ...current, ...moved }));
  };

  return <div className="tbox-canvas" role="region" aria-label="企业本体关系图">
    {nodes.length ? <ReactFlow<ClassNode, RelationEdge> nodes={nodes} edges={edges} nodeTypes={nodeTypes} edgeTypes={edgeTypes}
      onNodesChange={moveNodes} onNodeClick={(_, node) => onSelectClass(node.id)} onEdgeClick={(_, edge) => onSelectRelation(edge.id)}
      onConnect={({ source, target }) => onConnect({ sourceClassId: source, targetClassId: target })}
      deleteKeyCode={null} edgesReconnectable={false} fitView fitViewOptions={fitOptions} minZoom={.12}
      ariaLabelConfig={{ 'controls.fitView.ariaLabel': '适应视图', 'controls.zoomIn.ariaLabel': '放大', 'controls.zoomOut.ariaLabel': '缩小' }}>
      <Background gap={20} color="#c8d4e6" />
      <Controls showInteractive={false} fitViewOptions={fitOptions} />
    </ReactFlow> : <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="新建类后即可在图中建立关系" />}
  </div>;
}
