import { useEffect, useState } from 'react';

export const termKinds = { class: '类', relation: '关系', attribute: '数据属性' };
export type TermKind = keyof typeof termKinds;
export type CompanyId = string;

export interface Company {
  id: CompanyId;
  name: string;
  role: string;
}

export interface Session {
  user: { username: string; displayName: string; role: 'company_admin' | 'platform_admin'; companyId: CompanyId | null };
  companies: Company[];
}

export const valueTypes = { text: '文本', date: '日期', decimal: '小数' };
export type ValueType = keyof typeof valueTypes;
export type TermStructure = { sourceClassId: string; targetClassId: string }
  | { ownerClassId: string; valueType: ValueType };

export interface Term {
  id: string;
  kind: TermKind;
  label: string;
  iri: string;
  definition: string;
  aliases?: string[];
  structure?: TermStructure;
}

export type TermDraft = Omit<Term, 'iri' | 'structure'> & { iri?: string; structure?: TermStructure | null };
export type TermSaveReceipt = { revision: number; refreshed: boolean };

export interface Source {
  id: string;
  documentId: string;
  file: string;
  page: number;
  excerpt: string;
}

export interface Fact extends Source {
  subject: string;
  predicate: string;
  object: string;
  status: 'pending' | 'approved';
  publicationStatus: 'unpublished' | 'published' | 'failed';
  tboxRevision: number;
}

export type CompanyType = 'buyer' | 'supplier';
export type TemplateStatus = 'pending' | 'approved' | 'rejected';

export interface TemplateFact {
  id: string;
  classLabel: string;
  subject: string;
  predicate: string;
  object: string;
}

export interface AppliedTemplate {
  version: number;
  facts: TemplateFact[];
}

export type TemplateCandidate = { id: string; status: TemplateStatus; company_count: number } & (
  { kind: 'tbox'; data: Term } | { kind: 'abox'; data: TemplateFact }
);

interface TemplateRelease {
  version: number;
  snapshot: { terms: Term[]; facts: TemplateFact[] };
}

export interface TemplateWorkspace {
  candidates: TemplateCandidate[];
  release: TemplateRelease | null;
}

interface Workspace {
  terms: Term[];
  tboxRevision: number;
  facts: Fact[];
  template: AppliedTemplate | null;
  documentJobsEnabled?: boolean;
}

export interface DocumentJob {
  id: string;
  filename: string;
  status: 'queued' | 'running' | 'succeeded' | 'failed';
  attempt: number;
  tboxRevision: number;
  documentId: string | null;
  createdAt: string;
  startedAt: string | null;
  finishedAt: string | null;
  error: string | null;
  result?: {
    page_count: number;
    pages: { id: string; page: number; chunks: { id: string; text: string }[]; tables: string[][][] }[];
    candidateCount: number;
    existingDocument: boolean;
    extractionStatus?: 'queued' | 'running' | 'succeeded' | 'failed' | 'empty';
    extractionError?: string | null;
  } | null;
}

type TBoxBatchStatus = 'draft' | 'queued' | 'running' | 'succeeded' | 'failed';
export type TBoxCandidateStatus = 'pending' | 'approved' | 'merged' | 'rejected';

export interface TBoxBatchSummary {
  id: string;
  status: TBoxBatchStatus;
  createdAt: string;
  fileCount: number;
  firstFilename: string | null;
  pendingCount: number;
}

export interface TBoxDocumentCandidate extends Term {
  status: TBoxCandidateStatus;
  version: number;
  evidence: { fileId: string; filename: string; page: number; excerpt: string }[];
  similar: (Term & { mergeable: boolean })[];
  mergedIri: string | null;
  mergedLabel: string | null;
}

export interface TBoxDocumentBatch {
  id: string;
  status: TBoxBatchStatus;
  tboxRevision: number | null;
  currentRevision: number;
  error: string | null;
  selectedJobs: string[];
  files: DocumentJob[];
  classNames: Record<string, string>;
  candidates: TBoxDocumentCandidate[];
}

export type TBoxReviewCommand = { action: 'save' | 'approve' | 'merge' | 'reject'; version: number;
  definition?: string; targetIri?: string; currentRevision?: number };

export class ApiError extends Error {
  constructor(message: string, readonly status: number, readonly code?: string) {
    super(message);
  }
}

async function checkedFetch(path: string, init?: RequestInit) {
  const response = await fetch(path, init);
  if (!response.ok) {
    const result = await response.json().catch(() => ({}));
    const detail = result.detail;
    throw new ApiError(typeof detail === 'string' ? detail : detail?.message ?? '后端请求失败，请稍后重试', response.status, detail?.code);
  }
  return response;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  return (await checkedFetch(path, init)).json();
}

const companyPath = (company: string) => '/api/companies/' + encodeURIComponent(company);
const json = (method: string, body: unknown) => ({
  method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
});

const jobsPath = (company: CompanyId, id?: string) =>
  companyPath(company) + '/document-jobs' + (id ? '/' + encodeURIComponent(id) : '');

export const listDocumentJobs = (company: CompanyId, offset: number, signal: AbortSignal) =>
  request<DocumentJob[]>(jobsPath(company) + '?offset=' + offset, { signal });

export const getDocumentJob = (company: CompanyId, id: string, signal: AbortSignal) =>
  request<DocumentJob>(jobsPath(company, id), { signal });

export function submitDocumentJob(company: CompanyId, file: File, signal: AbortSignal) {
  const form = new FormData();
  form.append('file', file);
  return request<DocumentJob>(jobsPath(company), { method: 'POST', body: form, signal });
}

export const retryDocumentJob = (company: CompanyId, id: string, signal: AbortSignal) =>
  request<DocumentJob>(jobsPath(company, id) + '/retry', { method: 'POST', signal });

export const retryDocumentExtraction = (company: CompanyId, id: string, signal: AbortSignal) =>
  request<DocumentJob>(jobsPath(company, id) + '/retry-extraction', { method: 'POST', signal });

export const previewDocumentJob = async (company: CompanyId, id: string, signal: AbortSignal) =>
  (await checkedFetch(jobsPath(company, id) + '/source', { signal })).blob();

const tboxBatchesPath = (company: CompanyId, id?: string) =>
  companyPath(company) + '/tbox-document-batches' + (id ? '/' + encodeURIComponent(id) : '');

export const listTBoxBatches = (company: CompanyId, offset: number, signal: AbortSignal) =>
  request<TBoxBatchSummary[]>(tboxBatchesPath(company) + '?offset=' + offset, { signal });

export const getTBoxBatch = (company: CompanyId, id: string, signal: AbortSignal) =>
  request<TBoxDocumentBatch>(tboxBatchesPath(company, id), { signal });

export const createTBoxBatch = (company: CompanyId, signal: AbortSignal) =>
  request<{ id: string }>(tboxBatchesPath(company), { method: 'POST', signal });

export function addTBoxBatchFile(company: CompanyId, id: string, file: File, signal: AbortSignal) {
  const form = new FormData();
  form.append('file', file);
  return request<DocumentJob>(tboxBatchesPath(company, id) + '/files', { method: 'POST', body: form, signal });
}

export const retryTBoxBatchFile = (company: CompanyId, id: string, jobId: string, signal: AbortSignal) =>
  request<DocumentJob>(tboxBatchesPath(company, id) + '/files/' + encodeURIComponent(jobId) + '/retry', { method: 'POST', signal });

export const extractTBoxBatch = (company: CompanyId, id: string, jobIds: string[], signal: AbortSignal) =>
  request<{ id: string; status: TBoxBatchStatus }>(tboxBatchesPath(company, id) + '/extract', {
    ...json('POST', { jobIds }), signal,
  });

export const reviewTBoxCandidate = (company: CompanyId, id: string, candidate: string, command: TBoxReviewCommand, signal: AbortSignal) =>
  request<TBoxDocumentBatch>(tboxBatchesPath(company, id) + '/candidates/' + encodeURIComponent(candidate), {
    ...json('PATCH', command), signal,
  });

export async function getSession(signal: AbortSignal) {
  try {
    return await request<Session>('/api/session', { signal });
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) return null;
    throw error;
  }
}

export const login = (credentials: { username: string; password: string }) =>
  request<Session>('/api/login', json('POST', { ...credentials, username: credentials.username.trim() }));

export const logout = () => request('/api/logout', { method: 'POST' });

export const getTemplates = (group: CompanyType, signal?: AbortSignal) =>
  request<TemplateWorkspace>(`/api/templates/${group}`, { signal });

export const extractTemplates = (group: CompanyType) =>
  request<TemplateWorkspace>(`/api/templates/${group}/extract`, { method: 'POST' });

export const reviewTemplate = (group: CompanyType, id: string, decision: Exclude<TemplateStatus, 'pending'>) =>
  request(`/api/templates/${group}/candidates/${id}`, json('PATCH', { decision }));

export const publishTemplate = (group: CompanyType) =>
  request<TemplateRelease>(`/api/templates/${group}/publish`, { method: 'POST' });

export const onboardCompany = (group: CompanyType, company: { id: string; name: string; version: number }) =>
  request<Company>(`/api/templates/${group}/onboard`, json('POST', company));

export interface OnboardReport {
  ready: boolean;
  checks: { name: string; ok: boolean; detail: string }[];
}

export const checkOnboard = (group: CompanyType, company: { id: string; name: string; version: number }) =>
  request<OnboardReport>(`/api/templates/${group}/onboard/check`, json('POST', company));

export interface TBoxImport {
  id: string;
  filename: string;
  revision: number;
  warnings: string[];
  changes: {
    iri: string;
    operation: 'add' | 'update' | 'remove' | 'conflict' | 'unchanged';
    before: Term | null;
    after: Omit<Term, 'id'> | null;
  }[];
}

export function previewTBox(company: string, file: File) {
  const form = new FormData();
  form.append('file', file);
  return request<TBoxImport>(companyPath(company) + '/tbox-imports', { method: 'POST', body: form });
}

export const applyTBox = (company: string, id: string, iris: readonly string[]) =>
  request<{ revision: number; count: number }>(companyPath(company) + '/tbox-imports/' + encodeURIComponent(id) + '/apply',
    json('POST', { iris }));

export const listTBoxImports = (company: string) =>
  request<{ id: string; filename: string; status: 'draft' | 'applied'; applied_revision: number | null }[]>(
    companyPath(company) + '/tbox-imports',
  );

export const reverseTBox = (company: string, id: string) =>
  request<TBoxImport>(companyPath(company) + '/tbox-imports/' + encodeURIComponent(id) + '/reverse', { method: 'POST' });

export const sourceUrl = (company: string, source: Source) =>
  documentSourceUrl(company, source.documentId, source.page);

export const documentSourceUrl = (company: string, id: string, page = 1) =>
  companyPath(company) + '/documents/' + encodeURIComponent(id) + '#page=' + page;

export interface SearchableDocument {
  id: string;
  filename: string;
  status: 'private' | 'indexing' | 'searchable' | 'index_failed';
  error: string | null;
}

export interface DocumentSearchHit {
  chunkId: string;
  documentId: string;
  file: string;
  page: number;
  excerpt: string;
}

export const listSearchableDocuments = (company: string, offset: number, signal: AbortSignal) =>
  request<{ enabled: boolean; items: SearchableDocument[] }>(
    companyPath(company) + '/document-search/catalog?offset=' + offset, { signal },
  );

export const setDocumentSearchability = (company: string, id: string, enabled: boolean) =>
  request(companyPath(company) + '/documents/' + encodeURIComponent(id) + '/searchability', json('POST', { enabled }));

export const searchDocuments = (company: string, q: string, offset = 0) =>
  request<{ items: DocumentSearchHit[]; nextOffset: number | null }>(
    companyPath(company) + '/document-search?' + new URLSearchParams({ q, offset: String(offset) }),
  );

export interface GraphNode { id: string; kind: string; key: string; label: string }
export interface LocalGraph {
  version: string;
  nodes: GraphNode[];
  edges: { id: string; source: string; target: string; label: string; evidence: Source }[];
}

export interface GraphRun {
  id: string;
  status: 'building' | 'ready' | 'failed';
  active: boolean;
  error: string | null;
  node_count: number;
  edge_count: number;
}

export const getGraphStatus = (company: string, signal: AbortSignal) =>
  request<{ enabled: boolean; queued: boolean; runs: GraphRun[] }>(companyPath(company) + '/graph/index', { signal });

export const queueGraph = (company: string) =>
  request(companyPath(company) + '/graph/index', { method: 'POST' });

export const activateGraph = (company: string, version: string) =>
  request(companyPath(company) + '/graph/index/' + encodeURIComponent(version) + '/activate', { method: 'POST' });

export const searchGraphEntities = (company: string, q: string) =>
  request<{ version: string | null; items: GraphNode[] }>(
    companyPath(company) + '/graph/entities?' + new URLSearchParams({ q }),
  );

export const graphNeighborhood = (company: string, entityId: string, depth = 2) =>
  request<LocalGraph>(companyPath(company) + '/graph/neighborhood?' + new URLSearchParams({ entityId, depth: String(depth) }));

interface GraphAnswer {
  answer: string;
  sources: Source[];
  version: string | null;
  graph?: LocalGraph | null;
  tools?: string[];
  refused?: boolean;
}

export const askGraph = (company: string, question: string) =>
  request<GraphAnswer>(companyPath(company) + '/graph-questions', json('POST', { question }));

export const runReadOnlyAgent = (company: string, question: string, task: 'trace-relations' | 'formal-facts') =>
  request<GraphAnswer>(companyPath(company) + '/agent/runs', json('POST', { question, task }));

export interface FactFilter {
  identifierType?: 'contract' | 'order';
  identifier?: string;
}

export interface FormalResult extends Source {
  subject: string;
  predicate: string;
  object: string;
}

export function searchFormalFacts(company: string, filter: FactFilter & { q?: string }, cursor?: string) {
  const query = new URLSearchParams();
  if (filter.q) query.set('q', filter.q);
  if (filter.identifierType) query.set('identifierType', filter.identifierType);
  if (filter.identifier) query.set('identifier', filter.identifier);
  if (cursor) query.set('cursor', cursor);
  return request<{ items: FormalResult[]; nextCursor: string | null }>(companyPath(company) + '/facts/search?' + query);
}

export function askKnowledge(company: string, question: string, filter?: FactFilter) {
  return request<{ answer: string; sources: Source[] }>(companyPath(company) + '/questions', json('POST', { question, ...filter }));
}

export function useKnowledge(company: CompanyId) {
  const [loaded, setLoaded] = useState<Record<CompanyId, Workspace>>({});
  const [error, setError] = useState('');
  const [revision, setRevision] = useState(0);

  function remember(data: Workspace) {
    setLoaded(current => (current[company]?.tboxRevision > data.tboxRevision ? current : { ...current, [company]: data }));
  }

  useEffect(() => {
    const controller = new AbortController();
    setError('');
    request<Workspace>(companyPath(company), { signal: controller.signal }).then(data => {
      if (!controller.signal.aborted) remember(data);
    }).catch((reason: Error) => {
      if (!controller.signal.aborted) setError(reason.message);
    });
    return () => controller.abort();
  }, [company, revision]);

  async function refresh() {
    const data = await request<Workspace>(companyPath(company));
    remember(data);
    return data;
  }

  async function saveTerm(term: TermDraft, baseRevision: number): Promise<TermSaveReceipt> {
    const { tbox_revision: revision } = await request<{ tbox_revision: number }>(
      companyPath(company) + '/terms/' + term.id, json('PUT', { ...term, baseRevision }),
    );
    const refreshed = await refresh().then(() => true, () => false);
    return { revision, refreshed };
  }

  async function uploadPdf(file: File) {
    const form = new FormData();
    form.append('file', file);
    const result = await request<{ count?: number; existing?: boolean }>(
      companyPath(company) + '/documents', { method: 'POST', body: form },
    );
    await refresh();
    return result;
  }

  async function approveFacts(ids: readonly string[]) {
    const result = await request<{ published: number; failed: number; message?: string }>(
      companyPath(company) + '/approvals', json('POST', { ids }),
    );
    await refresh();
    return result;
  }

  return {
    workspace: loaded[company],
    error, retry: () => setRevision(value => value + 1),
    saveTerm, refresh, uploadPdf, approveFacts,
  };
}
