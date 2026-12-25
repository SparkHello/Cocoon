# Cocoon

破茧 · 把推荐算法的主动权拿回来。Take back your feed.

Cocoon 是一个单用户、本地优先的 B 站推荐实验台：在官方候选顺序之上记录有效曝光、点击和观看结果，使用可解释的统计重排与结构化偏好形成个人反馈闭环。

> 项目默认使用 fixture 与手动导入。非官方 B 站读取适配器默认关闭，属于无稳定契约的实验能力；项目不实现验证码处理、TLS 指纹伪装或风控绕过，也不会自动向 B 站写回“不感兴趣”。

## 功能

- 移动优先的独立推荐页，点击后打开官方视频页。
- 以 `impression_id` 记录曝光、点击、观看和可撤销的互动事实。
- 可确认已在 B 站发生的点赞、投币、收藏、评论、关注、三连和投票；来源、目标、确认方式与正反状态均可审计，重复确认和三连分项不会重复计权。
- 同时考虑绝对观看时长和完成度的满意度奖励；点击跳走后按离开时长自动估记观看（降权计入），回来可在卡片上一键修正（看完了/看了一半/没怎么看），不开实验适配器也能积累可归因观看。
- 带稀疏特征收缩的 Thompson Sampling、低权重互动质量先验、时段上下文、MMR 多样性与 Team-Draft Interleaving。
- 特征后验指数时间衰减（默认半衰期 45 天，`COCOON_POSTERIOR_HALF_LIFE_DAYS` 可调，置 0 关闭）；隐式证据按展示位置做倾向加权——深位观看升权、深位未点降权，显式动作与已验证互动不修正。
- `cocoon-v2-explicit-homepage` 将用户明确规则作为所有阶段共享的首页层：
  shadow 立即执行长期/下一轮偏好，学习排序实验仍保持独立可比较。
- 自然语言“仅下一轮”意图和长期偏好。
- `weight` 与独立 Beta `confidence`，行为支持/反证会持续校准。
- Append-only `preference_events`、历史审计与任意时刻回档。
- DeepSeek 负责结构化语义判断，Kimi 负责面向用户的中文问句；两者均有无密钥降级路径。
- SQLite WAL、夜间 `VACUUM INTO` 异盘备份和恢复检查。

## 本地运行

Windows 环境可运行：

```powershell
Set-ExecutionPolicy -Scope Process Bypass
./scripts/setup.ps1
Copy-Item .env.example .env
./scripts/run.ps1
```

上面的执行策略只对当前 PowerShell 窗口生效，不修改系统级策略。

项目固定使用 Python 3.12、Node.js 22.12+ 与 pnpm 10.13.1；Python 依赖由 `requirements.lock` 精确锁定，前端依赖由 `pnpm-lock.yaml` 锁定。`setup.ps1` 会校验运行时并按锁文件安装。

然后访问 `http://127.0.0.1:8000`。手机访问应通过 Tailscale Serve 暴露给自己的 tailnet；不要使用 Funnel 或公网端口映射。

首次运行不需要任何 API Key。应用会使用内置候选数据；可在设置页手动导入 BVID 或视频 URL。实验性 B 站读取能力需在 `.env` 中显式启用并通过一次人工契约探测。Kimi、DeepSeek 的密钥写入凭据管理器后，可在设置页分别开启或关闭；开关只把布尔状态写入 SQLite。

长期使用时，请让命令行安全提示输入凭据，不要把值写进 `.env`：

```powershell
./.venv/Scripts/python.exe -m keyring set Cocoon bili_cookie
./.venv/Scripts/python.exe -m keyring set Cocoon deepseek_api_key
./.venv/Scripts/python.exe -m keyring set Cocoon kimi_api_key
```

凭据保存在 Windows Credential Manager。`.env` 中对应的密钥字段只保留为空；它们仅用于临时本机开发回退。

## 数据与密钥

- SQLite 默认位置：`./data/cocoon.sqlite3`
- 备份目录：由 `COCOON_BACKUP_DIR` 指定；示例为 `./data/backups`，Windows 未配置时默认 `D:\CocoonBackups`，其他平台为 `data/backups`
- Cookie/API Key 不写入数据库、前端事件或日志。
- 正常使用应把 Cookie/API Key 放入 Windows Credential Manager；`.env` 主要保存开关、模型名和路径，空白密钥字段仅作为本机开发回退，不能提交真实值。
- 云模型仅接收按任务切片的公开候选元数据、用户指令和必要行为摘要。

## 验证阶段

1. Fixture/手动候选跑通事件、偏好、回档和备份。
2. 原序影子模式累计至少 5 个活跃日、300 次有效曝光和 30 次可归因观看。
3. 在同一候选快照上启用 interleaving。
4. 满足样本量和可信度门槛后，才把自有排序设为默认。
5. 最后开启异常提问与语义条件匹配。

## 开发检查

```powershell
./scripts/test.ps1
```

应用进程会在上海时间 03:30 负责日/月备份调度。下面两个脚本只用于人工备份和只读恢复演练，不会注册第二套定时任务：

```powershell
./scripts/backup.ps1
./scripts/restore-check.ps1
```

更详细的接口、数据表和运行状态可在应用的“设置/健康”页查看。

## 许可

本项目以 [GNU Affero General Public License v3.0](LICENSE) 发布。
