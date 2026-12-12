# NTU-Learn Downloader

[English](README.md) | 中文

把你在 NTULearn（Blackboard Ultra）上的课程完整保存到本地：所有课件、Kaltura 课程录像、Media
Gallery 录像、课程里链接的 Zoom 云录制，以及直接写在课程页面上的文字。可以随时重复运行，每次只下载新增的内容。

它既可以作为 Claude Code、Codex 等 agent 的 [Agent Skill](https://docs.claude.com/en/docs/claude-code/skills)
使用（agent 按 `SKILL.md` 执行），也可以当普通命令行工具用。支持 **Windows、macOS 和 Linux**，普通用户权限即可运行。

## 下载哪些内容

| NTULearn 上的来源 | 保存位置 |
|---|---|
| 各类文件（PDF、PPTX、notebook、数据、压缩包等任意类型），包括嵌在页面里的文件 | `learn/<课程>/<与课程相同的目录结构>/` |
| Kaltura 课程视频 | `learn/<课程>/videos/*.mp4` |
| Media Gallery 录像（自动识别，不管入口叫什么名字） | `learn/<课程>/media_gallery/*.mp4` |
| 课程里链接的 Zoom 云录制（passcode 从链接说明里读取） | `learn/<课程>/zoom_recordings/*.mp4` |
| 直接写在课程页面上的文字（课程大纲、考核方式、课表） | `learn/<课程>/course_pages.md` |

所有内容都记录在 `learn/<课程>/course_manifest.json` 里，再次运行时会跳过已有的文件。如果你有意删掉某个视频、
不希望它被重新下载，把它在 manifest 里的 `status` 改成以 `deleted` 开头的值即可（例如 `"deleted_by_me"`）。

## 快速开始

需要 **Python 3.10+**，工具本身约占 400 MB 磁盘（主要是它自带的 Chromium）。

```bash
git clone https://github.com/xiaoxiangtao/ntu-learn-downloader.git
cd ntu-learn-downloader

python scripts/setup.py          # 询问课程保存位置和登录方式，安装依赖并自检
python scripts/ntu.py login      # 弹出浏览器窗口，登录一次 NTULearn（需要 Zoom 录制时加 --zoom）
python scripts/ntu.py courses    # 列出你的课程
python scripts/ntu.py courses --add CA6115 CA6123
python scripts/ntu.py update     # 下载所有新内容，之后随时可以再跑
```

Windows 上如果 Python 是用 `py` 启动的，把 `python` 换成 `py`。不需要管理员权限，不会往你自己的 Python
里 `pip install`，也不需要手动激活虚拟环境：`setup.py` 会在本目录下创建 `.venv/`，`ntu.py` 会自动使用它。

`python scripts/ntu.py update --course CA6115 --only files,videos` 可以只跑部分课程和步骤，
步骤有 `files, videos, gallery, zoom, pages`。

运行结束的汇总里，还会按课程列出没有被任何步骤下载的条目：测验和作业提交入口（正常现象）、指向其他网站的链接
（比如 Kaggle notebook、放在 OneDrive 上的视频），以及工具还不认识的内容类型。每一条都连同 content id
写在日志里，由你或你的 agent 判断要不要处理。

如果某个 Zoom 录制因为 passcode 的写法特殊而下载失败，可以手动传入：
`python scripts/ntu.py update --course CA6115 --only zoom --zoom-passcode '_1234567_1=CODE'`
（每个链接重复一次这个参数，content id 在日志里）。passcode 只在这次运行中使用，不会保存。

## 登录

**默认使用工具自己的浏览器 profile。** `ntu.py login` 会打开一个属于本工具的独立 Chromium 窗口（数据存在
`<workspace>/.auth/`）。你在里面完成一次 NTU SSO 和 MFA，之后的运行会在后台复用这个登录。NTULearn
自己的会话在浏览器关闭时就失效了，但背后微软 SSO 的登录能保持数周，所以 `update` 会自动重新登录。等这个也过期了，
`update` 会提示你重新运行 `login`。

它从不读取你日常使用的浏览器，所以在复制 cookie 行不通的环境里也能用：

| 从日常浏览器复制 cookie（`--auth cookies`） | 问题 |
|---|---|
| macOS | 读取 cookie 的进程需要 **完全磁盘访问权限**（系统设置 > 隐私与安全性），要授予你的终端、IDE 或 agent 应用 |
| Windows，Chrome/Edge | 浏览器运行时 cookie 文件被锁住；而且从 Chrome 127 起使用应用绑定加密，其他程序没有管理员权限就无法解密。Firefox 通常可以 |
| 所有平台 | 浏览器里的 NTULearn 登录必须是新鲜的 |

如果你的机器适合，仍然可以使用 cookie 模式（`python scripts/setup.py --auth cookies --browser firefox`）。
无论哪种模式，会话 cookie 和 Zoom passcode 都只保存在内存里，不会被打印、写进日志或 manifest。`.auth/`
文件夹和普通浏览器 profile 一样保存着你的登录状态，请妥善保管，不要同步或分享。

## 检查环境

```bash
python scripts/ntu.py doctor          # 表格形式，每个问题都附修复方法
python scripts/ntu.py doctor --json   # 同样内容，给 agent 读
```

它会检查 Python 和依赖包、保存目录能否写入、NTULearn / Kaltura / Zoom 能否访问（agent 的沙箱可能拦截网络）、
自带浏览器能否启动、是否已登录，在 Windows 上还会检查较深的课程目录会不会超过 260 字符的路径限制。过长的文件名会被自动缩短；
选一个短的保存目录（例如 `C:\NTU`）可以保留完整文件名。

**仅 Linux**：Chromium 需要一些系统库，运行一次
`sudo .venv/bin/python -m playwright install-deps chromium` 安装即可。

## 通过 agent 使用

让 Claude Code、Codex 或其他 agent 打开这个文件夹（或把它安装成 skill），然后请它下载或更新你的课程。
[SKILL.md](SKILL.md) 会让 agent 先问你文件放在哪里、用哪种方式登录，把唯一需要人操作的一步（登录）留给你，并说明每种失败该怎么处理。
遇到工具不认识的写法（passcode、指向其他网站的链接、新的内容类型）时，SKILL.md 会让 agent 先查看这个条目、
尝试现有选项，再告诉你发现了什么；需要改代码时会先征求你的同意。agent 需要的权限：

- **网络**：`ntulearn.ntu.edu.sg`、`ntulearnv1.ntu.edu.sg`、`*.zoom.us`、Kaltura 的 CDN、NTU 登录用的
  `login.microsoftonline.com` 和 `sts.ntu.edu.sg`，安装时还需要 PyPI 和 Playwright 的下载地址。
- **写入权限**：本文件夹（用于 `.venv/`）、配置文件（见下文）、保存目录（`learn/`、`log/`、`.auth/`，或
  `NTU_PROFILE_DIR` 指向的位置），以及 Playwright 的浏览器缓存。
- **启动浏览器**（下载时无界面，`login` 时有界面）。cookie 模式下还要读取你选择的浏览器的 profile，在 macOS
  上需要完全磁盘访问权限。

登录和下载要在同一台机器、同一个用户账号下进行：登录状态保存在这台机器的保存目录里。

## 配置

设置保存在 `~/.config/ntu-learn-downloader/config.json`（Windows：
`%APPDATA%\ntu-learn-downloader\config.json`），由 `setup.py` 和 `ntu.py courses` 写入。
环境变量可以临时覆盖某次运行的设置：`NTU_WORKSPACE`、`NTU_AUTH_MODE`、`NTU_BROWSER`、`NTU_PROFILE_DIR`，
以及指定配置文件位置的 `NTU_CONFIG`。

## 目录结构

```text
SKILL.md              给 agent 的说明
scripts/setup.py      一次性安装（只用标准库）
scripts/ntu.py        doctor | login | courses | update
scripts/ntu_dl/       auth, blackboard, files, videos, zoom, pages, manifest, doctor
references/workflow.md  API 与下载细节、故障排查
tests/                离线单元测试（python -m unittest discover tests）
```

## 适用范围与合理使用

这是个人存档工具：它用你自己的登录，只下载 **你已选修、本来就能打开** 的课程资料，不绕过任何访问控制。
课程录像和课件的版权属于作者，请仅用于个人学习，不要传播。`.gitignore` 排除了 `learn/` 和 `.auth/`，
避免课程内容和登录状态被误提交。

本项目与 NTU、Blackboard、Kaltura、Zoom 均无关联，也未获得它们的认可或支持。

## 历史

0.1 版还能在 Apple Silicon 上转写录像并生成双语字幕。为了让工具保持轻量、跨平台，这部分已经移除，保留在 tag
[`v0.1-with-subtitles`](https://github.com/xiaoxiangtao/ntu-learn-downloader/tree/v0.1-with-subtitles)。

## 许可证

[MIT](LICENSE)
