# 文献员 · Paper Librarian

[下载 Windows 版源码包](https://github.com/RenZQ-xx/paper-librarian/releases/latest/download/paper-librarian.zip) · [发行记录](https://github.com/RenZQ-xx/paper-librarian/releases) · [MIT 许可证](LICENSE)

把 DOI、论文链接或参考文献清单交给 Codex，文献员会识别入口、整理任务、集中等待机构认证，再下载和校验 PDF。桌面权限中心可以独立使用，显示 14 个科大共享平台的状态和逐篇下载结果。

**运行环境**　Windows x64、[Python 3.11](https://www.python.org/downloads/windows/)（含 `py` 启动器）、互联网连接和用户自己的 [CloakBrowser 许可](https://github.com/CloakHQ/CloakBrowser)。使用 Skill 还需要本机 Codex。学校订阅、CloakBrowser 许可和 Codex 账号分别管理。

## 安装和运行

### 方式一 · 解压后双击安装

1. 下载上方 ZIP，完整解压，在解压目录双击 `install.cmd`。也可以先用 `git clone https://github.com/RenZQ-xx/paper-librarian.git` 取得源码。
2. 程序将 Skill 安装到 `%CODEX_HOME%\skills\paper-librarian`，未设置时使用 `%USERPROFILE%\.codex\skills\paper-librarian`。安装程序创建独立的 Python 环境，安装依赖、Playwright Chromium 和 CloakBrowser。首次下载需要一些时间。
3. 如果没有 CloakBrowser 许可配置，请在本机终端按官方提示登录。不要将密钥、学校密码或 Cookie 发到对话里。
4. 安装成功后在 Codex 新对话中输入下面的请求。如果没有发现 Skill，请重新打开 Codex。

> 用 $paper-librarian 规划这两篇论文，先不下载。10.1103/PhysRevA.91.062302 和 10.1088/1367-2630/aa9fcf

> 用 $paper-librarian 打开期刊权限中心。

> 用 $paper-librarian 下载附带清单中的论文，告诉我哪些需要本人操作，最后汇报逐篇结果。

双击安装采用独立副本。要直接打开桌面版，请使用**安装后 Skill 目录**里的 `期刊权限中心.cmd`。重复运行同一版本会检查环境。若目标已有不同版本或本地修改，安装程序会保留原目录并停止。

### 方式二 · 让 Codex 从 GitHub 安装

直接把以下文字发给 Windows 上的 Codex。两种安装方式选一种即可。

> 请用 $skill-installer 从 GitHub 仓库 RenZQ-xx/paper-librarian 安装 v0.1.0，Skill 在仓库根目录，参数为 `--repo RenZQ-xx/paper-librarian --ref v0.1.0 --path . --name paper-librarian`。进入安装后的目录，运行 `py -3.11 -X utf8 scripts/setup.py install`，再运行 `py -3.11 -X utf8 scripts/setup.py doctor`。如果缺少 CloakBrowser 许可，让我在本机登录。

### 独立运行和排错

在要使用的程序目录打开 PowerShell。下列命令可分别用于安装或修复、检查环境、启动测试和打开桌面应用。独立运行不需要注册 Skill。

```powershell
py -3.11 -X utf8 scripts/setup.py install
py -3.11 -X utf8 scripts/setup.py doctor
py -3.11 -X utf8 scripts/setup.py doctor --smoke
.\.venv\Scripts\python.exe -X utf8 download_paper.py --permissions
```

| 检查结果 | 处理方式 |
| --- | --- |
| 退出码 0 | 本地检查通过。加 `--smoke` 可用临时配置启动并关闭浏览器，可能短暂占用一个许可席位，不访问出版社。 |
| 退出码 1 | 检查 Python 版本、网络和目录权限。修复后重新运行 `install`。 |
| 退出码 2 | 需要本人在程序目录运行 `.\.venv\Scripts\python.exe -m cloakbrowser login`，随后重新执行 `install`。此时若依赖齐全，可以先规划清单。 |

`doctor` 检查本地许可配置是否存在。实际有效性、可用席位和订阅范围分别由浏览器及站点确认。

## 首次使用

1. 权限中心初始列出 14 个科大共享平台，全部为“未检测”。选一个有权限的平台进行认证，在学校页面本人完成登录或验证。需要处理一批论文时，也可以直接导入清单，按需认证。
2. 科大单点登录会话有效时，其他共享平台可复用同一学校会话。每个出版社仍独立判断订阅范围，可能要求确认、重新认证或人机验证。科大信息授权和 CARSI 条款自动接受均默认关闭，由各用户自行选择。
3. 内置[平台目录](nature_downloader/catalog.json)为 29 个入口提供代表页，其中 14 个支持在权限中心独立重新认证。这 14 个平台中有 12 个提供订阅复核候选，Nature、ACM 的代表页仅作为检查入口。样本可读不能保证订阅覆盖全部文章。文献员会根据本机的实际结果更新判断。
4. arXiv、Quantum、Rinton Press、Trusted PDF、MDPI、LMU edoc 和 De Gruyter Brill 在跨平台任务中默认共用浏览器，不会因此发起学校登录。Royal Society 优先检查公开正式版和原文权限，需要登录时从文章页进入机构认证，沿用科大授权开关。返回后仍须确认原文 PDF。它没有独立的统一重新认证入口。

## 跨平台集中认证

共享平台预检先打开代表文章。遇网站验证时，请本人完成验证。若页面或所属弹窗转到可识别的机构登录或科大授权页，文献员会把它交给统一登录队列，优先展示正在阻塞队列的科大登录或授权页。已启用的自动授权仍须通过原有检查。密码和人机验证由本人完成。

登录返回后会重新打开原入口并核对文章和权限。若再次跳转到登录，则留待处理。清单外固定样本要求登录时，先检查本批文章。明确拒绝或限流时停止该平台。并行预检报告中的 `probe_handoff` 记录交接类型，不记录登录链接。

从任务看板导入文献清单，核对识别和搁置结果，启动集中认证。按提示处理登录和验证，看到“可离开”后进入无人值守下载。后续如需补充验证，查看任务看板和任务目录的 `multi-results.json`。请遵守出版社的访问及下载限制。

### 下载并行度

跨平台任务最多同时处理 14 篇，各平台优先分得一个工作页。待启动平台全部分派后，每次有空位就按剩余篇数、已成功文章的平均耗时及当前工作页数估算剩余工作时间。优先给预计耗时较长的队列加页。APS 和 IEEE 从单页起步。APS 每取得一份新文件就允许增加一个工作页。IEEE 在实际工作页用满后逐步加页，同时观察阅读器启动密度、近期耗时与交付速度。两者和其他平台共用全局上限。仅含 APS 或 IEEE 的共享清单也会自适应加页。其余平台各用一页，交互补办、独立配置、指定篇间隔或使用 `--no-tail-parallel` 时不加页。

在任务面板选择「自适应并行」可分别设置 APS 和 IEEE 上限。命令行使用 `--aps-pages` 和 `--ieee-tail-pages`，取值 1 到 14，默认跟随全局上限。若希望复现旧版两页和一页的配置，可用 `--aps-pages 2 --ieee-tail-pages 1`。平台上限是可分配的最大页数，实际并行度还取决于成功交付、剩余工作量和可用名额。

出现网络超时、阅读器未交付等异常时，平台目标降至当时在办数的一半，至少保留一路。连续两次降至单页，第三次暂停新分派。降速前在办的页面可以完成交付，其成功结果不会立即触发加页。降速后新分派的任务首次成功用于确认恢复，再次成功后才逐步加页。明确拒绝、限流或人工验证立即暂停新分派。平台报告 `batch-results.json` 的 `worker_cap`、`peak_article_workers` 和 `worker_changes` 分别记录配置上限、实际峰值和调整依据。

仪表盘显示当前路数、空闲名额、活跃平台与等待浏览器席位的平台。等待席位表示独立浏览器实例暂时无法启动，系统会在并行阶段结束后接续。下载名额空闲不代表还有浏览器席位。Trusted PDF、MDPI、LMU edoc 和 De Gruyter Brill 切换配置时仍遵守已记录的服务器限流截止时间。任务结束后可以查看并行度时间曲线，悬停查看各并行度持续时间和排队耗时。

`multi-results.json` 和 `task.json` 的 `concurrency` 记录本次下载阶段的统计，包括串行接续及切换时间。每一路从开始处理文章到返回结果计时，包含导航、响应等待与校验。平均路数按持续时间加权，利用率等于平均路数除以本次上限。结束时 `timeline` 按顺序记录「距下载开始的秒数、在办篇数」。该指标不表示网络带宽利用率。

### 如何判断暂停原因

点击权限中心的平台卡片，查看机构身份、网络连接、网站验证和最近一次单篇权益判断的时间。超过 30 分钟的观察记录标记待复核。任务看板将「未尝试」从失败和待补办中单列，并可按状态筛选。为兼容旧调用方，`multi-results.json` 与命令行仍保留原有 `failed`、`deferred` 列表，统计实际失败前应扣除 `unattempted` 中的序号。

- **Optica** 在包含该平台的共享任务中检查验证服务。遇到代理连接中断且直连检查成功时，仅验证域使用直连。网站拒绝、限流或需要人工验证时停止该平台。无人值守阶段遇到验证连接故障，尚未发起 PDF 交付时，等待 5 秒后最多复查一次。
- **Springer** 单篇提示登录时，程序尝试重新核对另一篇非开放样本。样本可读则本篇标为「权益待核实」，继续处理其他条目。样本不可用时暂停。
- **IEEE** 同一批次的工作页按先后顺序启动 PDF 阅读器，两次至少间隔 4 秒。近 10 秒达到 3 次或近 30 秒达到 7 次时暂缓加页。排队超过一个间隔、近期交付变慢或阅读器耗时明显上升且吞吐未改善时减页。这些是本地调度参数，不能据此推断网站限额。连续两次缺少权限信号或阅读器未交付时，本批余下任务锁定单页，第三次连续异常暂停新增请求。
  - 明确拒绝或限流后停止新分派，尚在排队的阅读器也不再启动。已发出的请求收尾。面板显示实际触发原编号、响应阶段和状态码。HTTP 420 记为拒绝访问，HTTP 429 记为限流。遵守有效的 `Retry-After`，不自动探测解限。
  - 平台报告 `batch-results.json` 的 `ieee_pacing` 统计阅读器启动峰值，逐篇 `metrics.ieee_reader` 记录相对秒数、等待、近期启动次数和调度判断。`ieee_denial` 记录拒绝时刻和近期启动次数。一次阅读器操作可能涉及多个 HTTP 请求。诊断只保存结构化信号，不存响应正文、原始响应头或带凭据的链接。

### 导入时的去重与冲突

文献员按已识别的论文入口分组。对于同一入口，忽略题名大小写、空白和常见连字符差异后，若有两个或更多不同的非空题名，整组标为「入口冲突」并计入搁置。任务看板及导出的任务清单会指出需要对照的清单序号。请核对 DOI、论文链接或具体 arXiv 版本，更正后导入新任务。续跑保留原计划。

如果一组只有一个有效题名或均未提供题名，仍按入口去重。不同入口不会仅因题名相同而合并。导入器不会自动读取清单里的本地 PDF 或推断哪一行的标识符正确。支持在 CSV 中使用「刊物或来源」列填写期刊。

### Agent 调用

在程序目录运行。下面的示例把清单和任务输出放在当前用户目录。已有清单可直接替换 `$list`。每个新任务使用独立目录。续跑时沿用首次生成的 `$job`，仅执行最后一行。

```powershell
$python = ".\.venv\Scripts\python.exe"
$base = if ($env:PAPER_LIBRARIAN_HOME) { $env:PAPER_LIBRARIAN_HOME } else { Join-Path $env:LOCALAPPDATA "PaperLibrarian" }
$job = Join-Path $base ("downloads\tasks\" + [guid]::NewGuid())
New-Item -ItemType Directory -Path $job -Force | Out-Null
$list = Join-Path $job "example.txt"
"10.1103/PhysRevA.91.062302", "10.1088/1367-2630/aa9fcf" | Set-Content -Encoding utf8 $list
& $python -X utf8 download_paper.py --multi --plan-only --input-file $list --output-dir $job
& $python -X utf8 download_paper.py --multi --wait-for-auth --resume --input-file (Join-Path $job "task-plan.json") --output-dir $job
```

只做规划时执行到 `--plan-only` 一行即可。单篇也可放入一行清单，以复用权限中心的浏览器。直接传入单篇 URL 和显式指定 `--individual-profiles` 的批量任务沿用独立配置。查看更多参数请运行 `download_paper.py --help`。

### 从 PDF 提取参考文献

在「新建下载任务」选择一篇带文本层的 PDF，或将 PDF 路径作为 `--multi --plan-only --input-file` 的输入。程序在本地读取文末引文及其内嵌 DOI，不上传 PDF。这个入口需要系统已安装 Poppler 的 `pdftotext` 并能在 PATH 中找到它。可用 `Get-Command pdftotext` 检查。普通清单和「本地 PDF」字段不依赖此工具。

多篇一起导入时，在这些 PDF 的共同上级目录保存 UTF-8 JSON 清单，例如

```json
{"reference_pdfs": ["review-a.pdf", "papers/review-b.pdf"]}
```

只接受清单目录内的相对路径。按列表顺序和原文编号定位，例如 `2-7` 表示第二篇的第七条。原文未编号时，按悬挂缩进和作者年份格式划分条目，按出现顺序编号。任务清单记录引文起始页。请在下载前核对条数及异常项。

程序按行、栏及页码对应 DOI 链接，多个 DOI 同属一条时搁置复核。扫描件、复杂版面、旋转页面、非标准编号和非 DOI 跳转链接可能需要另行整理。不能可靠分段时可改用结构化清单。

### 自动补全文献标识符

新建任务时，文献员会为缺少入口的条目核对题名。CSV、Excel 和 JSON 可提供 `题名`、`本地 PDF`、`年份`、`作者`、`期刊` 等字段。清单中指定的 PDF 须位于清单所在目录或其子目录内，支持相对路径。程序只检查相关 PDF 的首页和题名元数据，识别带版本的 arXiv 编号或 DOI。若缺少 PDF 证据，再从默认下载目录内成功的任务记录查找同名入口。

**公开题名缺少 DOI 或可用入口时，新建跨平台任务默认联网匹配。** 如果清单含未公开内容或需要离线规划，请在「新建下载任务」取消勾选「联网匹配公开题名」，或在命令行加 `--no-lookup-titles`。原有 `--lookup-titles` 仍可使用。Semantic Scholar 论文 ID 查询仍由 `--lookup-index` 单独控制。

纯文本可每行写一个题名，或用 `(年份) 题名 — 第一作者 · 期刊`。程序也能拆分部分带卷页的期刊引文。批量导入建议将题名、第一作者、年份和期刊分列。

无题名、无入口时，支持形如 `A. Example, J. Test Phys. 42, 123 (2020).` 的简写引文，或分列提供 `第一作者`、`期刊`、`年份`、`卷号`、`起始页`（也可用文章号）。默认向 Crossref 发送上述五项书目信息，按第一作者姓氏、刊名、年份、卷号及起始页或文章号核对。只有唯一匹配时才自动补 DOI。字段不全、卷号有出入或多解时留待核对。`--no-lookup-titles` 同时关闭题名和卷页查询。

明确标为 arXiv 的条目仅向 arXiv 查询，其他条目向 Crossref 查询期刊和会议论文。程序以题名发起查询，在本地比对前 10 条结果的题名和已提供的年份、首位作者姓氏及刊名。仅唯一匹配的入口继续接受平台检查。

在任务面板双击文献，或查看 `任务清单.csv` 的「补全来源」「候选入口」「补全前入口」。题名不符或多解的候选会搁置，核实后可在原表副本中填写 DOI、arXiv ID 或论文链接，再新建计划。已有 DOI 冲突仍需核对。支持的标识符与平台能否下载分别判断。续跑使用已保存的计划，不重复查题名。

### De Gruyter Brill 期刊（试用）

支持常见的 `10.1515/期刊缩写-年份-编号`、部分点分旧刊 DOI 和 `10.2478/BF` 加八位数字的旧刊 DOI。也接受 degruyter.com 和 degruyterbrill.com 对应的文章页及 PDF 链接。图书、独立的 brill.com 站点和其他出版社使用的 `10.2478` 条目不在此范围内。

文献员在跨平台任务中默认共用浏览器，先查 PubMed Central 是否收录有开放许可的正式出版版。找到时核对 DOI、版本、许可、校验值及 PDF 正文，并在报告中标明来源。未找到时检查出版商的文章页和正式下载按钮。开放标志只适用于当前文章。集中认证时如需真人验证，请在窗口中完成。订阅文章可通过 Manage Access 手动登录，尚未验证科大共享认证。

文章页可读仍可能遇到 PDF 请求被拒绝。收到 HTTP 403 或 429 时停止向该平台分派新任务。已实测 PMC 正式版下载，出版社直下仍在试用。

### MDPI 期刊

MDPI 走公开平台流程，跨平台任务中默认共用浏览器，无需科大机构认证。在跨平台清单中可使用期刊 DOI（如 `10.3390/e18060216`）、期刊文章页或同一文章的 `/pdf`、`/htm` 地址。程序按当前文章页获取正式 PDF，链接中的版本参数不会锁定旧版。期刊目录、图书和补充材料不属于这一入口。

下载时核对论文页、下载控件、文件结构、首页题名和 DOI。遇到 HTTP 428 时，若能独立确认同一 DOI 的 PubMed Central 开放正式版，则校验该存档并标明来源。不能确认时保留失败原因。出现明确拒绝、限流或人机验证时停止该平台的新请求。

### 可信 PDF 直链

文献员将 `Trusted PDF` 视为公开来源，跳过学校认证。在清单的「论文链接」列或单篇命令中使用稳定的公开链接。已登记的 DOI 和直链通常会归并到同一个入口。MDPI 期刊 DOI 走出版商入口，显式提供 PMC 存档地址则保留档案来源。带签名参数的临时下载地址、未知站点和任意后缀为 `.pdf` 的网址不会因此获得放行。

- **指定档案**。在 `nature_downloader/trusted_pdf.py` 的 `DOCUMENTS` 中按篇登记公开来源的固定文件及别名。核对 SHA-256、页数、首页题名和可用的 DOI。文件变动后需要重新核验。
- **MIT DSpace 学位论文**。目前按篇支持 [1721.1/38960](https://hdl.handle.net/1721.1/38960)，可从题名、年份和 DSpace@MIT 来源补全。首次获取可能需要在学校的下载页完成人工验证。已有同版文件时可放到文献员用户目录的 `data/trusted-pdf/mit-1721.1-38960.pdf`，通过 SHA-256、题名和页数校验后复用，结果会标明本地来源。
- **PubMed Central 开放档案**。支持格式为 `https://pmc-oa-opendata.s3.amazonaws.com/PMC编号.版本/PMC编号.版本.pdf` 的官方直链。执行时检查同版本的开放许可、正式版状态、撤稿标记、文件路径及校验值，并核对 PDF 首页题名与 DOI。只有 DOI 时，仍需已登记的对应关系或原有出版平台入口。
- **任务结果**。在 `任务结果.csv` 查看来源和保存位置。规划成功表示已识别入口，实际交付还取决于网站响应和文件校验。

## 数据与升级

Windows 默认用户目录为 `%LOCALAPPDATA%\PaperLibrarian`。可在启动前设置环境变量 `PAPER_LIBRARIAN_HOME`，值必须是程序目录之外的绝对路径。权限中心和命令行应使用相同的设置。

| 位置 | 内容 |
| --- | --- |
| 程序目录 | 源码、内置目录、窗口资源、本机虚拟环境 |
| 用户目录下的 `profiles/ustc_profile/` | 共享浏览器的站点会话和设置，按域名管理 |
| 用户目录下的 `profiles/` 其他子目录 | 独立浏览器配置 |
| 用户目录下的 `data/permissions/` | 权限记录、复核数据和授权偏好 |
| 用户目录下的 `downloads/` | 默认下载位置，批量任务保存在 `tasks/` 子目录，显式输出目录优先 |

更新前关闭本应用和它的浏览器，保留用户目录。换程序目录时重新安装虚拟环境即可。同一用户、同一数据路径可以继续复用尚未过期的会话。请勿让两个实例同时占用同一个浏览器配置。切换用户目录后会看到独立的状态，切回原路径可找回原来的记录。旧个人版数据不会自动迁入。

浏览器配置含登录信息。不要共享用户目录、上传运行记录或把不同使用者指向同一目录。清除权限记录不会使网站上的登录自动注销，需退出账号时请在相应网站操作。

## 开发与验收

接手已有项目时，先读[开发交接文档](https://github.com/RenZQ-xx/paper-librarian/blob/main/HANDOFF.md)，了解模块分工、认证策略和最近一次跨平台实验的结果。

请参考[开发与发布流程](https://github.com/RenZQ-xx/paper-librarian/blob/main/CONTRIBUTING.md)。在完整源码目录中执行测试，双击安装的精简副本不含测试文件。

```powershell
.\.venv\Scripts\python.exe -X utf8 -m unittest discover -s tests -v
```

参见[平台接入与标签页规则](publisher-onboarding.md)。发布源码时使用版本控制中已审查的文件，排除本地环境及用户数据。

## 许可与隐私

- 文献员源码采用 [MIT 许可证](LICENSE)。第三方 Python 包、浏览器、论文和数据库内容保留各自的许可和使用条件。本仓库不分发 CloakBrowser 二进制文件或用户许可，详见 [CloakBrowser 浏览器许可](https://github.com/CloakHQ/CloakBrowser/blob/main/BINARY-LICENSE.md)。
- 用户需确认机构和出版社许可允许所请求的访问及自动下载。请勿共享账号、绕过验证或忽略站点限流。人机验证由本人完成。
- 安装时连接软件包和浏览器下载服务。运行时按需向 DOI 解析、出版社、机构和公开档案服务发送请求。开启索引查询会向 Semantic Scholar 提交待查询标识符。授权偏好、会话和任务记录保存在本机。反馈问题前请去掉用户路径、带参数的登录链接和其他个人信息。
- 升级前关闭文献员。双击安装的用户可将旧 Skill 目录备份到技能目录外，再运行新版安装程序。用户数据目录保留即可。卸载时移除 Skill 目录，按需另行处理本机用户数据。
