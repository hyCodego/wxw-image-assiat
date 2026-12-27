# PhotoHub · 轻量级 AI 智能云相册

- **网页与检索服务**：运行在你的腾讯云韩国服务器（Docker 一键部署，SQLite 持久化，内存占用 < 50MB）
- **图片存储、缩略图预览、原图下载**：全部直连阿里云 OSS，不消耗服务器带宽
- **自动分类与关键词搜图**：接入阿里云百炼视觉模型（`qwen-vl-flash`），上传后自动归类并提取 8~12 个中文关键词

---

## 核心体验亮点
- **拖拽 / 粘贴上传**：网页任意位置拖入图片或 `Ctrl+V` 粘贴即可上传，自动 SHA-256 去重
- **极速搜图**：按 `/` 快捷键直接搜索，支持多关键词（空格分隔）、分类筛选与热门标签一键点击
- **沉浸式灯箱**：支持 `←` / `→` 切图、`Esc` 关闭、在线编辑标签/分类、一键重新 AI 识别、直连阿里云下载原图
- **批量管理 & 主题切换**：支持多选批量删除、三种网格密度切换、深浅色主题自适应

---

## 快速上线三步走

### 第一步：准备阿里云 OSS 与百炼 API Key
1. 在阿里云 OSS 创建一个 **私有读写** 的 Bucket。
2. **必须配置 CORS 跨域规则**（否则浏览器无法直传）：
   - 进入 Bucket → **数据安全 → 跨域设置 → 创建规则**
   - 来源：`*`（或填你的访问域名/IP）
   - 允许 Methods：勾选 `GET`, `PUT`, `POST`, `HEAD`
   - 允许 Headers：`*`
3. 在阿里云百炼平台获取 `DASHSCOPE_API_KEY`。

### 第二步：推送到 GitHub 自动构建 Docker 镜像
```bash
git init
git add .
git commit -m "init photo-hub"
git branch -M main
git remote add origin https://github.com/你的用户名/photo-hub.git
git push -u origin main
```
推送后在 GitHub 仓库的 **Actions** 页面等待 1~2 分钟构建完成即可在 **Packages** 中看到 `photo-hub` 镜像（建议将该 Package 设为 Public，方便服务器免密拉取）。

### 第三步：在腾讯云韩国服务器启动
```bash
mkdir -p ~/photo-hub && cd ~/photo-hub
cp .env.example .env
nano .env                 # 填写真实的阿里云 OSS、百炼 Key 和相册密码
nano docker-compose.yml   # 把 YOUR_GITHUB_USER 改为你的 GitHub 小写用户名
docker compose pull && docker compose up -d
```
在腾讯云控制台放行 `8000` 端口后，浏览器访问 `http://你的韩国服务器IP:8000` 即可使用。

---

## 存量 1000 张照片一键批量导入
部署完成后，可在自己电脑上直接运行自带的批量导入脚本（支持断点续传、自动去重）：
```bash
pip install requests
python scripts/batch_import.py --dir "你的本地照片文件夹" --server "http://你的韩国服务器IP:8000" --password "你的密码" --workers 3
```
