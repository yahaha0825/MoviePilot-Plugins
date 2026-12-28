# 下载残留清理 · MoviePilot V3

这是给单台 Linux 主机上的 MoviePilot、qBittorrent 和 DriveCat 编写的独立插件。无需安装体积调度、拆包下载或其他第三方插件。使用 MP 自带的设置页和详情页，默认不开定时任务，也不移动或删除文件。

## 打开后怎么看

1. 在插件设置里保持「仅扫描」，勾选「保存后立即执行一次」，保存。稍后打开插件详情。
2. 查看 qB 任务数和文件数。清单只列未关联的文件，包含相对路径、磁盘占用、保护原因和文件确认码。不会依据整个文件夹的名字删文件。
3. 如果显示「DriveCat 摘要缺失或过期」，只能查看。按照下文安装独立的只读摘要工具后，重新扫描。
4. 先以只读方式运行几天。需要人工处理时，核实网盘副本，复制目标行的确认码，在设置中选择「隔离」，填入确认码和文字「隔离」，勾选立即执行后保存。每次最多 20 个，使用逗号或空格分隔。
5. 需要找回时，用隔离后的新确认码选择「恢复」，填写「恢复」并立即执行。若原路径已经存在或已重新加入做种，程序会拒绝覆盖。恢复不要求 DriveCat 摘要。
6. 隔离至少 7 天后，再次扫描。只有详情标为可清除的隔离文件，才能用其确认码和「永久清除」操作释放空间。永久清除不可撤销。请先人工确认云端文件仍在。

隔离位置为 `/downloads/.qb-residue-quarantine/<标识>/<原相对路径>`，不在 Video、hlink 或 DriveCat 监控目录内。隔离不会释放磁盘空间。卸载插件不会清除隔离文件。紧急恢复时可从这个目录识别原路径，先确认文件未被使用，切勿覆盖现有文件。

## 保护规则

- 每次从 MP 获取全部已启用的 qBittorrent 下载器和任务，不限制标签，包含暂停、校验、下载、做种等任务。每个任务核对文件序号和总字节数，对比扫描前后的任务标识、名称、路径及大小。任务为空、路径不符、清单不完整或接口报错时停止，旧报告只作参考。
- 按具体路径、未完成后缀和设备号加 inode 排除 qB 正在使用的文件。忽略符号链接，不递归删除任何目录。非视频、稀疏文件、空文件、多硬链接或最近变动的文件仅报告。静置时间默认 48 小时，最少 24 小时。静置以文件系统时间为准，不代表离开 qB 的时间。
- 仅处理有唯一、成功的 MP 硬链接整理记录，且 hlink 目标已消失的视频。再按整理目标路径摘要、文件字节数、修改时间，核对 DriveCat 的 115 和 Google 两个最新成功任务。同路径存在未完成任务、单盘失败或摘要超过 180 秒时不能隔离或清除。
- **上传记录不等于网盘当前状态**。不登录网盘，不下载云端文件，不进行云端内容校验。上传后若云端已经手动删除或换版，记录无法反映。不要把上传历史当作唯一备份。
- 默认只读。定时扫描默认每天 01:20、13:20，依照 MP 时区。可选自动隔离需同时打开定时扫描，至少两次符合条件，首次与本次间隔至少一小时，每轮最多 5 个。定时任务不执行永久清除。操作会单独重查 qB、文件身份、上传记录；若中途环境改变，可能只完成前几项，需重新扫描。不能锁定其他进程，操作时应避免另一个工具同时改名、下载、重建或删除相同文件。
- 只有不再关联的文件可以处理。插件不删种、不停种、不改 qB 设置、不改 DriveCat 数据库、不自动删除字幕或零散附件。它无法阻止磁盘被正在下载的任务写满。

## DriveCat 为什么可以在上传后删除硬链接

MoviePilot 把 `/downloads/Video` 中的原文件硬链接到 `/downloads/hlink`。DriveCat 从自己的 `/watch/Video` 看到整理后的名字，双盘上传成功后只删除这个名字。只要原路径还在，qB 仍然可以继续做种。删除硬链接通常会刷新 Linux 的文件状态变动时间，插件的静置期会相应顺延。

只要 qB 还关联原文件，本插件就跳过它。qB 移除任务后，如果 hlink 仍在、硬链接数大于 1，或双盘记录不齐，原文件也不会被隔离。请勿把 DriveCat 的上传后删除规则指向 `/downloads/Video`。

## 路径约定

| 服务 | 本版需要的路径或配置 |
|---|---|
| qBittorrent | 所有任务均在 `/downloads/Video` 下。与 MP 完全同路径，无路径转换 |
| MoviePilot | 宿主机 `/downloads` 映射至容器 `/downloads`，Video 和 hlink 位于同一盘。隔离和恢复需要写权限 |
| MoviePilot 整理 | 成功模式为 `link`，目标从 `/downloads/hlink/` 开始 |
| DriveCat | 宿主机 `/downloads/hlink` 映射到 `/watch/Video`，监控 `/watch`，成功后删除链接，两个直接上传目标均为根目录 |
| 摘要工具 | 读取 `/appdata/drivecat/data/drivecat.db`，原子写入 `/appdata/moviepilot/config/qbresidueguard.snapshot.json` |
| 插件 | 读取 `/config/qbresidueguard.snapshot.json`。无需把 DriveCat 数据目录、Docker 接口或云盘凭据挂给 MP |

按 MoviePilot V3.3.10、qBittorrent 4.3.9 和上述 DriveCat 数据结构设计。配置不同时先保持只读。外部数据库结构发生变化要重新验证。

## 如何安装

### 1. 插件市场

在 MP 的插件市场仓库设置里追加 `https://github.com/yahaha0825/MoviePilot-Plugins`，刷新市场后搜索「下载残留清理」。也可以使用 MP V3 支持的本地插件源，指向容器内能访问的本仓库根目录。只安装插件就可扫描。核对双盘记录及隔离功能还需要下方的宿主机工具。

### 2. DriveCat 摘要（需要隔离或核对双盘时再启用）

以下为管理员在 Linux 宿主机执行的可选安装步骤。先核对以上路径、备份已有同名文件，在解压后的仓库根目录执行。只适合使用 root 读取配置的 MP 实例。摘要权限为 0600。

```sh
install -d -m 0755 /opt/qbresidueguard
install -m 0644 tools/drivecat_snapshot.py /opt/qbresidueguard/
install -m 0644 tools/qbresidueguard-snapshot.service tools/qbresidueguard-snapshot.timer /etc/systemd/system/
systemctl daemon-reload
systemctl start qbresidueguard-snapshot.service
systemctl enable --now qbresidueguard-snapshot.timer
systemctl list-timers qbresidueguard-snapshot.timer
```

摘要工具每分钟运行一次，只查询用于判定上传结果的表。输出目标路径的摘要、大小、时间及生成时间，不含登录密码、令牌或明文媒体路径。使用独立脚本是为了避免把可读取网盘授权的整个 DriveCat 目录挂载给 MP。无需重启下载器。停用前先关自动隔离，在宿主机运行 `systemctl disable --now qbresidueguard-snapshot.timer`，摘要在三分钟后失效。

## 测试

本地 Python 3.12 及以上，安装 `pytest`、`apscheduler==3.11.3` 和 `tzdata` 后，在仓库根目录运行 `python -m pytest -q tests`。测试使用临时文件、模拟 MP SDK、模拟 qB 和测试 SQLite 库，不会连接生产实例。测试通过不代表已验证 MP 市场安装、界面渲染和所有操作系统的行为。
