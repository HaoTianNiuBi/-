# 栖语 v0.9.2

栖语是一款面向大学生的长期陪伴 Web 应用。学生可以查看助手记住了哪些原话、哪些材料影响了回答，也可以更正已经改变的偏好。

例如，一条还未截止的比赛公告没有出现在推荐里。打开「记忆影响」，左边能看到学生曾说「我只看线上比赛」，右边能看到公告要求参赛者到场。学生可以回到原文，撤回旧偏好，再按新的意愿筛选。报名期限和参赛资格仍然单独核对。

本版本对应绵阳城市学院 AI大玉团队的华为 ICT 大赛中国创新赛赛题 1。传智杯的 [v0.6 评审快照](https://github.com/HaoTianNiuBi/-/tree/45d79ad14657358b3b66731aa4a32e3bcaaff3ed) 保留在历史提交中。

## 主要功能

- **对话与记忆**　可选共情、分析、挑战或自动模式。学习和生活可以放在不同的记忆库，也可以选择本次不使用长期记忆。记忆台账显示原话、时间和有效状态。
- **个人知识库**　按页处理通知和证书，分别读取正文和图片。展开回答来源可以核对报名和交件时间各自来自哪一页。重新识别后先预览，确认保存才会更新。
- **竞赛筛选**　结合学校公告、学生确认过的条件和个人资料查资格。证据不足的条件标为待核实。可以查看哪些偏好影响了推荐。
- **个人档案**　查看目标和打卡记录，在时间线中对照当初的决定与实际结果，也可以在时间胶囊里给未来的自己留言。

## 在 Windows 上运行

需要 Git、Python 3.14 和 Node.js 22.12+，本次构建使用 Node.js 24。打开 PowerShell 运行以下命令。

```powershell
git clone --branch v0.9.2 https://github.com/HaoTianNiuBi/-.git qiyu
Set-Location qiyu
py -3.14 -m venv code/backend/.venv
.\code\backend\.venv\Scripts\python.exe -m pip install -r code/backend/requirements.lock.txt
npm.cmd --prefix code/frontend ci
.\启动Demo.cmd
```

启动器会打开[栖语主页](http://127.0.0.1:5173/)。也可以直接进入[个人知识库](http://127.0.0.1:5173/#knowledge)。首次运行后，双击根目录的 `启动Demo.cmd` 即可再次启动。

未配置模型密钥时可以启动应用、查看界面、处理资料并运行自动测试。需要使用 DeepSeek 对话时，在本机「设置」中配置自己的密钥。请先用虚构资料体验。模型请求可能携带问题、允许使用的原话与文件摘录。

## 代码与验证

| 入口 | 用途 |
| --- | --- |
| [前端](code/frontend/src) | React、TypeScript、Vite，负责对话、记忆台账、资料和档案交互 |
| [后端](code/backend/main.py) | FastAPI 与 SQLite，按空间、记忆库和会话处理请求 |
| [附件读取](code/backend/pdf_extract.py)及[知识库](code/backend/knowledge.py) | 提取逐页正文和图像，保存原件、版本和引用 |
| [记忆影响](code/backend/knowledge_impact.py)及[机会筛选](code/backend/opportunity_live.py) | 核对个人条件与公告，解释推荐与排除原因 |
| [项目指南](docs/项目指南.md) | 虚构资料示例、验证步骤、模型配置与容器运行 |

```powershell
npm.cmd --prefix code/frontend run build
Push-Location code/backend
.\.venv\Scripts\python.exe -m pytest -q
Pop-Location
```

v0.9.2 发布前已通过前端生产构建和 198 项后端自动测试。团队另用华为云码道 CodeArts 编写验收脚本，在华为云 AI 开发者空间的私有沙箱中复验了 5 份虚构文件。6 个时间、3 组来源、5 次跨库隔离和 5 份下载原件比对均符合预期。沙箱复验未调用外部大模型。这些结果只覆盖相应的工程用例和样本。
