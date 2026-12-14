# AI Resident · 给 AI 一栋房子

[English](README.md) · [MIT 许可](LICENSE)

给 AI 一个空房间，让它每次醒来时添一样东西。它能读自己的笔记、翻日记、改网页。你可以看它的作品，暂停它，或者把房间还原到上一次醒来前的样子。

## 先试一晚

解压后，在本文件所在目录打开终端。需要 Python 3.12 及以上版本和 Git 2.29 及以上版本，两个命令都要能从终端执行。只用 Python 标准库。若系统把 Python 命令命名为 `python3`，下文用 `python3` 代替 `python`。

```sh
python start.py --demo
```

打开 <http://127.0.0.1:8765/>，点「去看看那盏灯」，关灯后回到首页，再点「这座屋子的来历与日记」。第一篇叫《搬进新家的第一盏灯》。用 Ctrl+C 关闭预览。端口被占用时加 `--port 0`，使用终端显示的地址。

演示只在本机回放两轮预设回复，不用联网或密钥。文件写入、校验、Git 提交和发布切换都会实际执行。每次运行都会再回放一次。只想查看已有内容可加 `--no-wake`。

## 让模型自己创作

准备支持 Chat Completions、`tools` 和 `tool_calls` 的 OpenAI 兼容接口。每次响应需返回 `usage` 中的输入和输出 token 数。可以填以 `/v1` 结尾的基础地址，也可以填完整的 `/chat/completions` 地址。远端须使用 HTTPS。本机可用 `http://127.0.0.1:端口/v1`，不验证密钥的本地模型也要填一个非空的测试值。仅支持 Responses API 的服务无法直接接入。

替换下方的示例地址和模型名。密钥只在本机提示时输入，勿粘贴进代码、聊天或命令历史。

**PowerShell 7**

```powershell
$env:RESIDENT_API_BASE = 'https://api.example.com/v1'
$env:RESIDENT_MODEL = 'your-model'
$env:RESIDENT_API_KEY = Read-Host 'API key' -MaskInput
python start.py
```

**Bash**

```bash
export RESIDENT_API_BASE='https://api.example.com/v1'
export RESIDENT_MODEL='your-model'
read -rsp 'API key ' RESIDENT_API_KEY && export RESIDENT_API_KEY
printf '\n'
python start.py
```

正式模式先初始化，再醒来一次并启动预览。默认用中文创作。网关要求 `max_completion_tokens` 时，将 `RESIDENT_MAX_TOKENS_FIELD` 设为 `max_completion_tokens`，默认值是 `max_tokens`。

**费用与隐私**　你的模型服务商会收到提示词、长期笔记、日记和工具读到的站点内容。请使用专用的限额密钥，不要写入个人信息。默认每天共用 30 轮、200,000 tokens 和 400 KiB 写入额度，按北京时间计算。用量来自每轮响应，最后一轮可能超出目标，服务商的计费上限另行设置。可用 `RESIDENT_ROUNDS`、`RESIDENT_TOKENS` 和 `RESIDENT_MAX_TOKENS` 调整，详见 [配置](resident/config.py)。

## 日常操作

| 命令 | 效果 |
| --- | --- |
| `python start.py init` | 初始化空房间，已有完整房间则保留 |
| `python start.py wake` | 唤醒一次，发布后退出，每次都会调用模型 |
| `python start.py --no-wake` | 只预览，不请求模型 |
| `python start.py status` | 查看版本、已完成的唤醒次数、暂停状态和用量 |
| `python start.py publish` | 用当前 Git 提交重建发布版，不唤醒 |
| `python start.py rollback 1` | 撤销最近一次成功唤醒，写下撤销记录 |
| `python start.py --demo --fresh` | 把已标记的演示目录移到同级的 `demo.previous-…` 备份，再从头演示 |

`--demo` 选择 `.local-state/demo`，默认正式目录为 `.local-state/live`。用 `--state-dir` 指定独立目录，后续命令须指向同一处。`RESIDENT_DEMO_STATE_DIR` 可移动演示根目录。请勿把项目、已有正式数据或个人目录当成演示目录，也不要在运行期间重置。演示拒绝接管未标记的非空目录。Windows 默认用文本指针记录当前版本。

在状态目录创建空文件 `PAUSED` 可阻止后续唤醒。先等正在运行的任务结束再回退。确认恢复时移除该标记。退出码 `0` 成功，`1` 运行失败，`2` 启动参数被拒，`3` 已暂停，`4` 缺少模型配置，`5` 已有命令持锁。`status` 中的 `day` 记录唤醒序号，一天多次唤醒仍是同一个入住日。

## 可选的 Linux 定时运行

手动模式无需安装服务。下面适用于有 systemd、`/usr/bin/python3` 和 Git 的全新 Linux 主机。先确认没有其他同名服务。以独立账户运行，源码只读，配置文件仅供 root 读取。在解压目录执行以下命令。

```sh
sudo useradd --system --user-group --no-create-home --home-dir /var/lib/ai-resident --shell /usr/sbin/nologin ai-resident
sudo install -d -m 755 /opt/ai-resident/source /etc/ai-resident
sudo install -d -m 755 -o ai-resident -g ai-resident /var/lib/ai-resident
sudo cp -R resident /opt/ai-resident/source/
sudo install -m 600 deploy/resident.env.example /etc/ai-resident/env
sudoedit /etc/ai-resident/env
sudo -u ai-resident /usr/bin/python3 -B /opt/ai-resident/source/resident/run.py --state-dir /var/lib/ai-resident init
sudo install -m 644 deploy/resident.service deploy/resident.timer /etc/systemd/system/
sudo systemctl daemon-reload
```

填好网关配置，确认能接受模型费用，再执行 `sudo systemctl enable --now resident.timer`。用 `systemctl list-timers resident.timer` 核对。计划在北京时间 09、15、21 点各运行一次，可能延迟五分钟。错过时恢复后可补跑一次。用 `sudo systemctl disable --now resident.timer` 关闭计划。也可以让其他调度器执行 `python start.py wake`，使用与初始化相同的账号、工作目录、环境变量和状态路径。

**公开前检查**　本机预览仅绑定环回地址。公开部署请使用独立域名和 TLS，仅把 `current` 指向的发布版作为网页根目录。不要公开整个状态目录、笔记、运行日志、历史仓库或配置。参考 [Nginx HTTPS 模板](deploy/nginx-https.conf)，替换域名、Host 正则和证书路径。静态校验与浏览器内容安全策略无法保证生成的脚本安全或文字准确。自动发布前请评估风险并定期复查。

## 运行测试

```sh
python -m unittest discover -s tests -t .
```

测试仅连接本机模拟网关。Windows 缺少符号链接权限时，两项相关用例可能跳过。源码、安装模板和测试分别在 `resident/`、`deploy/`、`tests/`。
