# 企业本体工作台

基于 [Ant Design Pro v6.0.3](https://github.com/ant-design/ant-design-pro/releases/tag/v6.0.3) 的 React 19、TypeScript、Umi Max 和 Ant Design 6 前端。

## 构建与运行

使用 Node.js 22 或更新版本。

```sh
npm ci
npm run typecheck
npm run build
```

由 [试点后端](../backend/README.md) 在 `127.0.0.1:8000` 提供构建产物和同源 API。需要热更新时，在后端启动后另开终端执行 `npm run dev`，使用控制台显示的开发端口。

- 登录后，公司管理员仅进入本公司的工作区。超级管理员通过顶部「切换公司」在采购商「澄远科技」和供应商「北辰办公设备」之间切换。公司列表及 TBox、ABox 来自 PostgreSQL。
- 超级管理员在左侧「通用模板」分别管理采购商和供应商的候选项、审核和发布。在已发布版本下可初始化新公司。新公司可在「ABox 审核」查看所采用版本的模板参考 ABox。
- 在「ABox 审核」上传有文字层的 PDF，随后可按条、所选或全部审核。审核提交后等待 TrustGraph 发布，失败可在「正式 ABox」重试。
- 「企业知识问答」从已发布的事实回答，并提供原文片段、文件名、页码和 PDF 跳转。
