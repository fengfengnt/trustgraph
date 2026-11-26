import {
  ApartmentOutlined,
  AuditOutlined,
  BankOutlined,
  SearchOutlined,
  CopyOutlined,
  FileTextOutlined,
  MessageOutlined,
  PartitionOutlined,
  UserOutlined,
} from '@ant-design/icons';
import { Alert, App, Avatar, Button, Card, ConfigProvider, Form, Input, Layout, Menu, Select, Spin, Tabs } from 'antd';
import zhCN from 'antd/locale/zh_CN';
import { useEffect, useState } from 'react';
import { type Company, type CompanyId, type Session, getSession, login, logout, useKnowledge } from '../knowledge';
import ABoxReview from './ABoxReview';
import DocumentLibrary from './DocumentLibrary';
import DocumentSearch from './DocumentSearch';
import GraphTools from './GraphTools';
import KnowledgeAsk from './KnowledgeAsk';
import TBoxEditor from './TBoxEditor';
import TBoxDocuments from './TBoxDocuments';
import TemplateAdmin from './TemplateAdmin';
import './workbench.css';

type View = 'tbox' | 'tbox-documents' | 'abox' | 'ask' | 'templates' | 'documents' | 'document-search' | 'graph';
type WorkspaceTabs = { active: View; open: View[]; document?: { id: string; name: string; visit: number } };

const pages = {
  tbox: { label: '企业本体 TBox', icon: <PartitionOutlined /> },
  'tbox-documents': { label: '从资料构建 TBox', icon: <FileTextOutlined /> },
  abox: { label: 'ABox 审核', icon: <AuditOutlined /> },
  ask: { label: '企业知识问答', icon: <MessageOutlined /> },
  documents: { label: '企业资料库', icon: <FileTextOutlined /> },
  'document-search': { label: '资料原文', icon: <SearchOutlined /> },
  graph: { label: '企业关系图谱', icon: <ApartmentOutlined /> },
  templates: { label: '通用模板', icon: <CopyOutlined /> },
};
const initialTabs: WorkspaceTabs = { active: 'abox', open: ['tbox', 'abox'] };

function WorkbenchShell({ session: { user, companies: initialCompanies }, onLogout, signingOut }: {
  session: Session; onLogout: () => void; signingOut: boolean;
}) {
  const [companies, setCompanies] = useState(initialCompanies);
  const [company, setCompany] = useState<CompanyId>(user.companyId ?? initialCompanies[0].id);
  const { workspace: knowledge, error, retry, refresh, saveTerm, approveFacts, uploadPdf } = useKnowledge(company);
  const currentCompany = companies.find(item => item.id === company);
  const platformAdmin = user.role === 'platform_admin';
  const [tabs, setTabs] = useState<Record<CompanyId, WorkspaceTabs>>({});
  const workspace = tabs[company] ?? initialTabs;
  const pending = knowledge?.facts.filter(fact => fact.status === 'pending').length ?? 0;
  const templateActive = workspace.active === 'templates';

  function openCreated(created: Company) {
    setCompanies(current => [...current, created]);
    setTabs(current => ({ ...current, [created.id]: { ...initialTabs, active: 'tbox' } }));
    setCompany(created.id);
  }

  function openPage(key: View) {
    setTabs(current => {
      const previous = current[company] ?? initialTabs;
      const { open } = previous;
      return {
        ...current,
        [company]: { ...previous, active: key, open: open.includes(key) ? open : [...open, key] },
      };
    });
  }

  function reviewDocument(document: { id: string; name: string }) {
    setTabs(current => {
      const previous = current[company] ?? initialTabs;
      const open = previous.open.includes('abox') ? previous.open : [...previous.open, 'abox' as const];
      return { ...current, [company]: {
        ...previous, active: 'abox', open, document: { ...document, visit: (previous.document?.visit ?? 0) + 1 },
      } };
    });
    retry();
  }

  function clearDocument() {
    setTabs(current => ({ ...current, [company]: { ...workspace, document: undefined } }));
  }

  function closePage(key: View) {
    setTabs(current => {
      const previous = current[company] ?? initialTabs;
      const { open, active } = previous;
      if (open.length === 1) return current;
      const index = open.indexOf(key);
      const remaining = open.filter(item => item !== key);
      return {
        ...current,
        [company]: {
          ...previous,
          document: key === 'abox' ? undefined : previous.document,
          open: remaining,
          active: active === key ? remaining[Math.max(0, index - 1)] : active,
        },
      };
    });
  }

  return (
    <Layout className="workbench">
      <Layout.Header className="topbar">
        <div className="brand">
          <span className="brand-mark"><ApartmentOutlined aria-hidden="true" /></span>
          <div><strong>云鹤智元</strong><span>企业本体工作台</span></div>
        </div>
        <div className="header-actions">
          {platformAdmin ? <label className="company-switch">
            <BankOutlined aria-hidden="true" />
            <span>切换公司</span>
            <Select<CompanyId>
              aria-label="切换公司"
              value={company}
              onChange={setCompany}
              options={companies.map(item => ({
                value: item.id,
                label: `${item.name} · ${item.role}`,
              }))}
            />
          </label> : <div className="company-switch">
            <BankOutlined aria-hidden="true" />
            <strong>{currentCompany?.name} · {currentCompany?.role}</strong>
          </div>}
          <div className="account">
            <Avatar icon={<UserOutlined />} />
            <div><strong>{user.displayName}</strong><span>{platformAdmin ? '超级管理员' : '公司管理员'}</span></div>
          </div>
          <Button onClick={onLogout} loading={signingOut}>退出登录</Button>
        </div>
      </Layout.Header>
      <Layout hasSider className="workbench-body">
        <Layout.Sider className="sidebar" width={204} theme="dark" breakpoint="md" collapsedWidth={56}>
          <div className="menu-title">企业知识空间</div>
          <Menu
            mode="inline"
            theme="dark"
            aria-label="企业知识菜单"
            selectedKeys={[workspace.active]}
            onClick={({ key }) => openPage(key as View)}
            items={[
              { key: 'tbox', ...pages.tbox },
              { key: 'tbox-documents', ...pages['tbox-documents'] },
              { key: 'documents', ...pages.documents },
              { key: 'document-search', ...pages['document-search'] },
              { key: 'abox', icon: pages.abox.icon, label: (
                <span className="menu-label">{pages.abox.label}<span className="menu-count">{pending}</span></span>
              ) },
              { key: 'ask', ...pages.ask },
              { key: 'graph', ...pages.graph },
              ...(platformAdmin ? [{ key: 'templates', ...pages.templates }] : []),
            ]}
          />
        </Layout.Sider>
        <Layout.Content className="business-area">
          {!templateActive && error && <Alert type="error" showIcon title={error} action={<Button onClick={retry}>重试</Button>} />}
          {!templateActive && !error && !knowledge && <div className="workspace-loading"><Spin size="large" /></div>}
          {(templateActive || knowledge) && <Tabs
            key={company}
            className="workspace-tabs"
            aria-label="业务页签"
            type="editable-card"
            hideAdd
            destroyOnHidden={false}
            activeKey={workspace.active}
            onChange={key => openPage(key as View)}
            onEdit={(target, action) => {
              if (action === 'remove' && typeof target === 'string') closePage(target as View);
            }}
            items={workspace.open.map(key => ({
              key,
              label: pages[key].label,
              closable: workspace.open.length > 1,
              children: key === 'templates' ? <TemplateAdmin onCreated={openCreated} />
                : knowledge && (key === 'tbox'
                  ? <TBoxEditor company={company} terms={knowledge.terms} revision={knowledge.tboxRevision}
                      onSave={saveTerm} onRefresh={refresh} onImport={retry} />
                  : key === 'tbox-documents'
                    ? <TBoxDocuments company={company} active={workspace.active === 'tbox-documents'}
                        enabled={knowledge.documentJobsEnabled === true} onWritten={refresh} />
                  : key === 'abox'
                    ? <ABoxReview key={workspace.document?.visit ?? 'all'} company={company}
                        facts={knowledge.facts} template={knowledge.template} document={workspace.document}
                        onClearDocument={clearDocument} onApprove={approveFacts} onUpload={uploadPdf} />
                    : key === 'documents'
                      ? <DocumentLibrary company={company} active={workspace.active === 'documents'}
                          enabled={knowledge.documentJobsEnabled === true} onReview={reviewDocument} />
                      : key === 'document-search'
                        ? <DocumentSearch company={company} active={workspace.active === 'document-search'} />
                        : key === 'graph'
                          ? <GraphTools company={company} active={workspace.active === 'graph'} />
                          : <KnowledgeAsk company={company} />),
            }))}
          />}
        </Layout.Content>
      </Layout>
    </Layout>
  );
}

function AuthGate() {
  const [session, setSession] = useState<Session | null>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const { message } = App.useApp();

  useEffect(() => {
    const controller = new AbortController();
    getSession(controller.signal).then(setSession).catch((reason: Error) => {
      if (!controller.signal.aborted) setError(reason.message);
    });
    return () => controller.abort();
  }, [attempt]);

  async function signIn(values: { username: string; password: string }) {
    setError('');
    setBusy(true);
    try {
      setSession(await login(values));
    } catch (reason) {
      setError((reason as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function signOut() {
    setBusy(true);
    try {
      await logout();
      setSession(null);
      setError('');
    } catch (reason) {
      message.error((reason as Error).message);
    } finally {
      setBusy(false);
    }
  }

  if (session?.companies.length) {
    return <WorkbenchShell key={session.user.username} session={session} onLogout={signOut} signingOut={busy} />;
  }
  return (
    <main className="login-page">
      <Card className="login-card">
        <div className="brand">
          <span className="brand-mark"><ApartmentOutlined aria-hidden="true" /></span>
          <div><strong>云鹤智元</strong><span>企业本体工作台</span></div>
        </div>
        {session === undefined ? (
          error ? <Alert type="error" showIcon title={error} action={<Button onClick={() => {
            setError('');
            setAttempt(value => value + 1);
          }}>重试</Button>} /> : <Spin />
        ) : session ? (
          <Alert type="warning" title="当前没有可用的企业工作区" action={<Button onClick={signOut} loading={busy}>退出登录</Button>} />
        ) : (
          <Form layout="vertical" name="login" onFinish={signIn} disabled={busy} requiredMark={false}>
            {error && <Alert type="error" showIcon title={error} />}
            <Form.Item name="username" label="用户名" rules={[{ required: true, whitespace: true }]}>
              <Input autoComplete="username" maxLength={64} />
            </Form.Item>
            <Form.Item name="password" label="密码" rules={[{ required: true }]}>
              <Input.Password autoComplete="current-password" maxLength={128} />
            </Form.Item>
            <Button type="primary" htmlType="submit" block loading={busy}>登录</Button>
          </Form>
        )}
      </Card>
    </main>
  );
}

export default function Workbench() {
  return (
    <ConfigProvider locale={zhCN} theme={{
      token: { colorPrimary: '#245bdc', borderRadius: 8 },
      components: { Layout: { siderBg: '#111e35' }, Menu: { darkItemBg: '#111e35', darkItemSelectedBg: '#224884' } },
    }}>
      <App><AuthGate /></App>
    </ConfigProvider>
  );
}
