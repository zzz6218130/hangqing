# A股“国家队”每日资金流向与强度看板（GitHub Actions 零成本自动更新版）

本仓库提供一套 **完全免费、无需服务器、无需域名、全设备自动同步** 的部署方案：
- **GitHub Pages**（[官方文档](https://pages.github.com/)）：托管前端看板 `index.html`，自动分配 HTTPS 网址，手机和电脑随时打开。
- **GitHub Actions**（[官方文档](https://docs.github.com/actions)）：每个交易日收盘后自动运行 `scripts/fetch_daily_etf.py`（基于 [AKShare](https://akshare.akfamily.xyz/)），将最新宽基 ETF 资金流向与上证指数写入 `data/daily_flows.json` 并自动提交，全设备刷新即看最新数据。

## 5 步快速上线（约 3 分钟）

1. **新建 GitHub 公开仓库**
   登录 GitHub，新建一个 **Public** 仓库（例如命名为 `a-share-national-team-flow`）。
2. **上传本压缩包解压后的全部文件**
   确保仓库根目录包含：`index.html`、`requirements.txt`、`data/daily_flows.json`、`scripts/fetch_daily_etf.py` 以及 `.github/workflows/update-daily-flow.yml`。
3. **开启 GitHub Actions 写入权限**
   进入仓库 `Settings` → `Actions` → `General` → 底部 **Workflow permissions**，选择 **Read and write permissions** 并点击 Save。
4. **开启 GitHub Pages 网页托管**
   进入仓库 `Settings` → `Pages` → `Build and deployment` 中 Source 选择 **Deploy from a branch**，分支选 `main`、目录选 `/ (root)`，点击 Save。约 1 分钟后即可获得你的专属网址：`https://<你的用户名>.github.io/<仓库名>/`。
5. **测试自动抓取**
   进入仓库顶部的 `Actions` 标签页，选中「每日收盘后自动更新国家队ETF资金流向」，点击右侧 **Run workflow** 即可立即手动触发测试；此后每个交易日晚 19:37 与次早 08:17 会自动运行。

## 注意事项
- **免备案与免费额度**：使用 GitHub 公开仓库 + GitHub Pages + GitHub Actions 完全免费，且默认域名无需 ICP 备案。
- **接口维护**：若公开数据源接口结构变动，可更新 `requirements.txt` 中的 `akshare` 版本或按 [AKShare 文档](https://akshare.akfamily.xyz/) 调整 `scripts/fetch_daily_etf.py`。
