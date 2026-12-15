# PaperLoom 命令行与自动化

日常网页操作见 [README 的功能 Quickstart](../README.md#web-workflow)，详细规则见 [功能与配置说明](USAGE.md)。本文用于安装参数、脚本运行及系统调度。命令从项目目录运行，个人配置保存在 `config.yaml` / `.env`。

<a id="installation"></a>
## 安装与启动参数

Windows 使用项目 `.venv`，无需手动激活。PowerShell 示例：

```powershell
# 默认安装，创建缺失的配置模板；已有配置不覆盖
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\setup_environment.ps1

# 指定基础 Python；Docling 是可选全文解析器
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\setup_environment.ps1 -Python "D:\Python313\python.exe" -WithDocling

# 改端口；-NoBrowser 只启动服务，不自动打开浏览器
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\start_gui.ps1 -Port 8001 -NoBrowser

# 通用命令入口
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run.ps1 doctor
```

双击入口 `Setup-PaperLoom.cmd`、`Start-PaperLoom.cmd` 调用相同的 PowerShell 脚本。安装可加 `-Dev` 安装测试依赖，或用 `-Constraints` 指定依赖约束文件；Python 3.13 默认采用仓库中的 Windows 约束。

### Windows 登录后无终端启动

个人电脑上持续开发时，可让网页以当前普通用户身份在登录后启动。以下命令从项目目录运行：

```powershell
# 注册当前用户的登录任务；不需要保存密码，不使用最高权限
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_gui_logon_task.ps1

# 当前会话立即启动，以及后续停止、重启和查看状态
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\manage_gui.ps1 -Action start
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\manage_gui.ps1 -Action stop
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\manage_gui.ps1 -Action restart
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\manage_gui.ps1 -Action status
```

计划任务名称为 `PaperLoom GUI (User)`，使用基础解释器的 `pythonw.exe` 无控制台启动器，再以隐藏窗口标志启动项目 `.venv\Scripts\pythonw.exe`，避免部分 Python 版本的虚拟环境启动器闪出黑框。实际网页始终使用项目虚拟环境，登录时不打开终端或浏览器。任务在电池供电时也可运行，没有默认的运行时长限制；异常退出最多重试三次。它在用户退出登录后停止，适合登录后使用网页的个人环境。

日志保存在配置目录下的 `run\.desktop-gui\gui-8000.log`（自定义端口时文件名随端口变化），启动器错误保存在项目 `run\.desktop-gui\launcher-error.log`。重复启动不会创建第二个实例；其他程序占用端口时报告启动失败。停止和重启通过实例标识请求正常退出，不根据端口强杀进程。关闭时先结束阅读通知连接，并请求后台任务在安全检查点停止；未完成任务保留记录，重启后可手动恢复。正在等待外部请求或当前计算步骤时，状态显示 `stopping: true`，实例锁保留至工作线程退出；等待超时不代表已停止，也不会启动另一个实例。若希望论文任务完整完成，请等任务结束后再重启。

如果此前把本项目注册为名为 `paperloom` 的 NSSM 系统服务，需要一次管理员操作来停用旧服务：在**管理员 PowerShell** 中进入项目目录，然后运行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\switch_gui_to_logon.ps1
```

该脚本先注册普通用户登录任务，再停用并停止本目录对应的旧 NSSM 服务，最后启动新任务。它保留 NSSM 注册以及原启动方式记录，不删除服务。若管理员终端使用另一个账户，应传入 `-UserId "计算机名\日常用户名"`，确保新任务归属于日常使用账户。旧服务未停用前不要同时启动新任务，以免争用同一端口。需要回退时先停止并禁用新任务，再以管理员权限恢复 `paperloom` 服务原启动方式并启动服务。

Linux / macOS 创建并激活虚拟环境后使用标准入口：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[gui]'
[ -f config.yaml ] || cp config.example.yaml config.yaml
[ -f .env ] || cp .env.example .env
paperloom --config config.yaml doctor
paperloom --config config.yaml gui
```

源码获取方式见 [README 的安装说明](../README.md#quick-start)。安装时使用源码中的 [配置模板](../config.example.yaml) 与 [环境变量模板](../.env.example)，保存为 `config.yaml` / `.env` 后启动。

下面的 `paperloom` 命令需在已激活环境中执行，也可使用 `python -m paperloom`。Windows 还可使用 `scripts/run.ps1 <命令>`。Python 包、发行包与命令统一命名为 `paperloom`，不再提供旧名称入口。

<a id="linux-server"></a>
## Linux 服务器部署

以下示例使用普通用户，项目目录为 `~/PaperLoom`。安装脚本只为项目安装 Python 依赖。Ubuntu 22.04 的系统 Python 3.10 用来引导 uv，项目的 Python 3.12 保存在 `.python/`。已有 3.11 或更新版本时可指定 `PYTHON=python3.12 bash setup.sh`。安装需要访问 Python 包源，下载独立解释器还需要访问 GitHub。PyMuPDF 版本由 `requirements/linux-constraints.txt` 锁定，旧报告修订时出处定位依赖它读出的页文本，升级前请先确认。

```bash
sudo apt-get update
sudo apt-get install -y python3-venv ca-certificates curl
cd ~/PaperLoom
chmod 700 .
bash setup.sh
bash start.sh --low-memory
```

前台测试默认监听服务器的 `127.0.0.1:8000`。如需改端口，可用 `PAPERLOOM_PORT=8010 bash start.sh`。结束前台测试后再启动常驻服务，同一输出目录只允许一个队列。Linux 环境使用 `.venv-linux/bin/python`，以下命令均从项目根目录执行。

### 从 Windows 迁移

1. 等待任务结束，暂停调度和写入。保留原件，通过 SSH 复制 `.env`、`config.yaml`、`profiles/` 和完整输出目录（默认 `run/`），包含隐藏子目录。跳过 Windows 的 `.venv/`、`run/.desktop-gui/`、临时下载和锁文件。可执行 `chmod 600 .env config.yaml` 限制凭据文件的访问。
2. 检查 `output_dir`。使用相对路径 `run` 最方便。请把 Windows 绝对路径改为服务器上的路径。检查 `.env` 的代理地址、模型地址和证书路径。服务器能直连时，移除指向旧电脑的 `HTTP_PROXY`、`HTTPS_PROXY`，设 `ARXIV_PDF_BACKEND=httpx`；需要代理时可在设置页“网络代理”中填写服务器上的代理地址。若 `config.yaml` 已启用网络代理，同样改为服务器可用的地址或取消勾选。
3. 执行 `bash setup.sh`。若 `config.yaml` 使用默认输出目录 `run` 且该目录已存在，脚本会自动修正可定位的版本差异报告和队列项目根目录中的 Windows 路径，原 JSON 保存到 `backups/windows-paths-*/`；若配置了自定义输出目录（包括项目外路径），脚本只执行只读预览并提示手动应用命令。迁移会跳过损坏的旧记录且不中断安装，拒绝符号链接，并保留找不到的目标、历史报告内容和桌面应用的验证状态检查。自定义目录、旧输出目录已改名、存在多个历史来源路径或安装后才复制数据时，停服运行 `.venv-linux/bin/python scripts/linux/migrate.py` 只读预览（必要时追加 `--source-project`、`--source-output` 指定原 Windows 路径前缀），确认后追加 `--apply` 应用。重复运行不会重复改写已经迁移的路径。
4. 核对方向、报告、PDF 和阅读会话，再决定在哪台设备启用调度。迁移是一次性复制，两个资料库后续独立写入。

### systemd 常驻与 SSH 访问

```bash
mkdir -p ~/.config/systemd/user/paperloom.service.d
install -m 600 scripts/linux/paperloom.service ~/.config/systemd/user/
# 小内存机器建议启用以下配置，普通机器可以跳过这一行
install -m 600 scripts/linux/low-memory.conf ~/.config/systemd/user/paperloom.service.d/
systemd-analyze --user verify scripts/linux/paperloom.service
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now paperloom
systemctl --user status paperloom --no-pager
curl --unix-socket "$PWD/.socket/gui.sock" -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1/
```

服务以当前用户身份运行，启用 linger 后退出 SSH 会话仍会运行，系统启动时也会启动该用户的服务管理器。换目录时同步修改用户单元中的 `WorkingDirectory` 和 `EnvironmentFile`。默认使用项目下的私有 Unix 套接字，禁止其他账号通过共享的回环端口访问。无需开放入站网页端口。在电脑上运行以下命令，将 `alice` 和 `server` 替换为实际用户名与 SSH 主机或别名。

```bash
ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -L 127.0.0.1:18000:/home/alice/PaperLoom/.socket/gui.sock alice@server
```

保持连接并访问 [本机转发页面](http://127.0.0.1:18000/)。若 OpenSSH 禁止套接字转发，可在仅受信任的单用户主机上写入 `.server.env`，设置 `PAPERLOOM_PRIVATE_SOCKET=0`，重启后改用 `-L 127.0.0.1:18000:127.0.0.1:8000`。

低内存模式可以在设置页「常规设置」中开关，保存后对新任务立即生效，无需重启；也可以用 `bash start.sh --low-memory` 或下方的 `low-memory.conf` 由服务器强制开启，这时设置页的开关锁定为开启。开启后最多同时执行 4 个后台任务，阅读问答不占名额；同一时间只读取一份 PDF，只用 PyMuPDF 解析，关闭 Docling。模型请求的并发数仍按设置执行；模型服务限制每个用户的同时请求数时（例如 10 个），让同时任务数乘以「报告分析并发数」不超过该上限，例如 4 个任务配并发数 2，超出的请求会被服务排队或拒绝。PDF 全部关闭后，程序会清空 MuPDF 的缓存并把空闲内存还给系统，长时间运行的服务不会随读过的论文增多而变大。低内存服务配置另设 `MemoryHigh=300M`、`MemoryMax=480M`、`MemorySwapMax=512M`，需要系统支持内存控制器。大图、扫描件或批量任务仍可能触发内存限制。遇到服务反复重启请检查日志并增加可用内存。服务的内存上限只由 `low-memory.conf` 设定，所以在设置页里关不掉它强制开启的模式；需要关闭时移走用户服务目录下的 `low-memory.conf`，重新加载单元再重启。`start.sh` 每次启动都把 glibc 的 malloc arena 限制为 2 个（`MALLOC_ARENA_MAX`，已设置时沿用），减少多线程服务的内存碎片。

```bash
systemctl --user show paperloom -p MemoryCurrent -p NRestarts
journalctl --user -u paperloom -n 80 --no-pager
systemctl --user restart paperloom
# 升级前先等任务结束
systemctl --user stop paperloom
# 更新源码后
bash setup.sh
systemctl --user daemon-reload
systemctl --user start paperloom
```

### 可选的 HTTPS 域名与登录认证

仅用于个人服务。所有登录者共享同一套凭据和操作权限。默认建议使用上述 SSH 模式。域名模式要求本机 Nginx 对整个站点做认证。请先配置域名解析和 TLS 证书。

1. 安装 `nginx` 和 `apache2-utils`。用 `sudo htpasswd -B /etc/nginx/paperloom.htpasswd reader` 设置独立密码，首次创建文件才添加 `-c`。将文件属组设为 Nginx 工作进程的组（Ubuntu 通常为 `www-data`），权限设为 `640`。
2. 生成一段代理密钥，例如 `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`，写入项目根目录的 `.env`：`PAPERLOOM_PROXY_SECRET=<密钥>`。再把同一密钥写入只有 root 可读的 `/etc/nginx/paperloom-proxy-secret.conf`（`sudo chmod 600`），内容为一行 `proxy_set_header X-PaperLoom-Proxy-Secret "<密钥>";`。应用只接受带这个请求头的请求，同一台机器上的其他程序即使能连到回环端口，也无法绕过 Nginx 认证。未设置时应用照常工作，但启动日志会提示这一风险，且需要信任服务器上的所有本地用户和进程。云端导入不会覆盖本机的这项设置。
3. 复制 [Nginx 配置示例](../scripts/linux/nginx.conf.example) 为独立站点，替换所有示例域名及证书路径。请保留所有路径的认证、真实 Host、HTTPS 标记、覆盖用户头和代理密钥的设置。不要单独映射静态文件、报告目录或项目根目录。检查 `sudo nginx -t` 后再重载。
4. 在项目根目录的 `.server.env` 中写入以下两行。该文件供 systemd 使用，不放入任何密码。

```dotenv
PAPERLOOM_PRIVATE_SOCKET=0
PAPERLOOM_PUBLIC_HOST=papers.example.org
```

5. `systemctl --user restart paperloom` 后访问独立域名根路径。未登录请求应返回 401，登录后检查报告和设置。应用校验精确域名、HTTPS、代理用户头、代理密钥及修改请求的同源 Origin。域名不含端口，仅支持标准 HTTPS 端口。停用时先关闭该代理站点，再撤下两个变量并重启服务。

### 从旧环境升级

建议新建虚拟环境，再按上面的步骤安装当前源码；现有 `config.yaml`、`.env`、`profiles/` 和 `run/` 可继续使用。安装新发行包不会自动卸载旧发行包或清除旧命令；复用环境时应先确认并卸载旧发行包，再重新安装当前项目。

Zotero、Obsidian 联动与手机报告库发布已移除。旧 `config.yaml` 中的相关设置会被忽略，下次在设置页保存时自动清理；方向档案里的旧同步选项同样被忽略。`paperloom obsidian-sync` 和 `sync --zotero/--obsidian` 不再可用。已经导出到 Zotero 或 Obsidian 的资料、`run/` 下的收录记录及服务器上已发布的手机报告库都原样保留，应用不再读写它们。

Windows 已有任务不会随源码改名；重新注册前应在任务计划程序中核对并停用旧任务，再注册下面的 `PaperLoom` 任务，避免重复执行。

共享限速目录的可选环境变量为 `PAPERLOOM_RATE_LIMIT_DIR`；默认仍使用当前用户的 `PaperLoom/rate-limits` 目录。

## 常用命令

| 目的 | 命令 |
| --- | --- |
| 查看版本与帮助 | `paperloom --version`、`paperloom --help` |
| 检查本地配置与依赖 | `paperloom --config config.yaml doctor` |
| 启动网页 | `paperloom gui` 或 `paperloom gui --port 8001 --no-browser` |
| 生成每日推荐，不发邮件 | `paperloom run --no-email` |
| 按配置生成推荐并投递 | `paperloom run` |
| 忽略已处理历史重新筛选 | `paperloom run --force --no-email` |
| 生成单篇报告 | `paperloom report 2506.15903v1` |
| 生成研究活动周报 | `paperloom weekly` |
| 周报附入个人笔记 | `paperloom weekly --include-notes` |
| 比较指定版本的本地论文 | `paperloom compare 2407.05600v1 2407.05601v2 --question "实验条件与复现成本"` |
| 检查已追踪论文的新版本 | `paperloom versions` |
| 生成相关工作地图 | `paperloom citation 2506.15903v1` |
| 列出和切换方向 | `paperloom profiles`、`paperloom activate your-profile-id` |
| 离线生成演示日报 | `paperloom demo` |
| 测试邮件投递 | `paperloom test-email` |

全局 `--config` 参数放在子命令之前。命令加载配置文件同目录下的 `.env`；已有进程环境变量优先。`doctor` 不联网，通过检查不代表外部 API 或邮件已连通。`test-email` 会实际发邮件，请先确认收件配置。

`report` 不带版本号时读取当前版本，带 `vN` 时固定指定修订版；`compare` 需要 2–5 篇已存在本地资料、带版本号的不同论文。每日 `run` 不会为每篇推荐自动生成全文报告。

全文报告的原文表格放在对应正文讨论中，每个编号呈现一次；较长的补充矩阵可以就地展开。生成目录同时保留冻结的表格数据 `tables.json`、正文合成草稿 `report-draft.md` 和内容保全结果 `table-preservation.json`。自动原文定位的限制见 `evidence.json`，不会因核对能力不足删除已有实验数据或把正常完成的任务显示为组件异常。

## 版本同步

```bash
paperloom sync 2407.05600
paperloom sync 2407.05600 --report
paperloom sync 2407.05600 --target-version 3 --retry
```

默认先查询最新版本并固定本次目标。`--target-version` 显式指定目标，`--retry` 继续该版本上次选择但未完成的步骤。旧版材料保留；`--report` 会调用配置的模型生成新版报告。

## 备份与独立目录恢复

```bash
paperloom backup create --reports --pdfs
paperloom backup create --reading-sessions --pdfs
paperloom backup preview "backups/your-backup.zip" --name research-copy --mode keep
paperloom backup restore "backups/your-backup.zip" --name research-copy --mode keep --token "预览返回的token"
paperloom backup reconcile
```

`--reading-sessions` 包含阅读问答、每轮引用和报告正文快照。配合 `--pdfs` 可带上阅读原文缓存，配合 `--reports` 可在恢复后继续围绕原报告提问。

备份默认不含 `.env`，仅在明确需要时使用 `--secrets`，此时归档包含明文凭据。恢复写入 `restored/<name>/`，不覆盖当前应用目录；目标或归档变化后，原预览 token 失效，需要重新预览。恢复副本的自动调度始终暂停。

<a id="automation"></a>
## 多方向调度

先在 **方向 → 多方向调度** 保存各方向的时间、时区、星期与邮件选项，再启用总开关。GUI 运行时会检查计划，也可独立执行：

```bash
paperloom schedule --status
paperloom schedule --once
paperloom schedule
```

`--status` 只读，`--once` 检查一次并等待提交的任务结束；无参数常驻检查，`Ctrl+C` 停止后续提交。GUI 与独立入口共用队列占用锁，已有进程占用时第二个入口跳过。失败、中断或取消不会自动重试。

暂停计划仅停止后续提交，已排队任务需在任务页取消。不要同时启用旧版每日 `run` 系统任务与新多方向调度，以免重复运行。详细时段规则见 [网页调度说明](USAGE.md#automation)。

### Windows 计划任务

以下命令会为当前用户创建或更新任务 `PaperLoom`；任务需要电脑运行且该用户已登录。注册前会用项目 Python 做本地检查。

```powershell
# 推荐：每 5 分钟检查网页中保存的多方向计划
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_windows_task.ps1 -ProjectDir $PWD -MultiProfile

# 单方向兼容入口：每天按当前活动方向执行 run
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install_windows_task.ps1 -ProjectDir $PWD -At "08:00"
```

`-MultiProfile` 不会自行开启方向计划。系统任务、GUI 与 CMD 都使用项目 `.venv`，需具有一致的 `.env`、网络与代理配置。

### GitHub Actions

仓库提供 [手动日报工作流](../.github/workflows/daily.yml)，默认不定时运行。需要时在自己的仓库通过 **Actions → PaperLoom research digest → Run workflow** 执行。

在 **Settings → Secrets and variables → Actions** 设置 `PAPERLOOM_CONFIG_YAML`，内容为完整个人配置 YAML，保留 `output_dir: run`。按功能添加 `LLM_API_KEY`、`LLM_BASE_URL`、`ALPHAXIV_API_KEY`、`OPENALEX_API_KEY`、`SEMANTIC_SCHOLAR_API_KEY`、`QQ_EMAIL` 和 `SMTP_PASSWORD`。云端不会读取本机研究方向。

工作流缓存去重状态、推荐和元数据；公开仓库缓存不能视为私有存储，个人研究数据建议在本地或私有仓库运行。报告 artifact 默认不上传，只有手动勾选上传选项时才保存，访问权限由仓库规则决定。

## 网络与 PDF 排错

浏览器访问成功不证明 Python 的网络路径可用。先运行 `doctor`，核对实际 Python、代理、证书和环境变量；`Proxy` 一行显示设置中的代理、环境变量代理或直连。更改 `.env` 后重启服务；不要用关闭证书校验排错。设置页“网络代理”保存后对新任务立即生效，无需重启；命令行和定时任务读取同一设置，见 [通过代理访问外部服务](USAGE.md#通过代理访问外部服务)。

Windows 可用 `scripts/start_gui_pdf_direct.cmd` 启动 PDF 专用直连模式，或设置 `ARXIV_PDF_BACKEND=curl-direct` 后重启。它使用系统 `curl.exe` 分段下载 PDF；API 和模型保留原代理配置。默认 `httpx`，改回该值可恢复。它不能绕过代理软件的 TUN 接管，也不保证远端始终可用。

arXiv 及其他服务仍可能限流。客户端保留请求间隔、退避和冷却处理，不应通过并发重试绕过限制。
