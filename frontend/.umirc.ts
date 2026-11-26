import { defineConfig } from '@umijs/max';

export default defineConfig({
  title: '云鹤智元 · 企业本体工作台',
  routes: [{ path: '/', component: '@/pages/Workbench' }],
  proxy: { '/api': { target: 'http://127.0.0.1:8000' } },
  npmClient: 'npm',
});
