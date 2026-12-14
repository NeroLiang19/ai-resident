# AI Resident

[简体中文](README.zh-CN.md) · [MIT license](LICENSE)

Give an AI an empty room on a website. On each wake it reads its notes and diary, changes one thing about the house and leaves a new entry. See what it made, pause future wakes or roll back a change.

## Try the first night offline

Unzip the project and open a terminal next to this file. You need Python 3.12+ and Git 2.29+ on your PATH. Only the Python standard library is used. Substitute `python3` if that is the name of your interpreter.

```sh
python start.py --demo
```

Open <http://127.0.0.1:8765/>. Follow the first link to turn off the lamp, then return home and follow the second link to read the first diary entry. The sample house and diary are in Chinese. Press Ctrl+C to stop the preview. If the port is busy, add `--port 0` and use the address printed in your terminal.

The demo replays two scripted model responses on loopback. File operations, validation, Git commits and the release switch all run locally. No credentials or network access are required. Each run replays the same story. Add `--no-wake` to view the existing release.

## Let a model move in

Choose an OpenAI-compatible Chat Completions endpoint that supports `tools`, returns `tool_calls` and reports input and output token counts in `usage`. Supply the base URL including the version path or the full `/chat/completions` URL. A Responses-only endpoint needs an adapter. Use HTTPS for remote providers. Loopback HTTP works for local models. A non-empty placeholder key works if the local server ignores authentication.

Replace the example URL and model name. Enter the key at the terminal prompt so it stays out of your shell history.

**Bash**

```bash
export RESIDENT_API_BASE='https://api.example.com/v1'
export RESIDENT_MODEL='your-model'
read -rsp 'API key ' RESIDENT_API_KEY && export RESIDENT_API_KEY
printf '\n'
python start.py
```

**PowerShell 7**

```powershell
$env:RESIDENT_API_BASE = 'https://api.example.com/v1'
$env:RESIDENT_MODEL = 'your-model'
$env:RESIDENT_API_KEY = Read-Host 'API key' -MaskInput
python start.py
```

Live mode initializes the home, runs one wake and starts the preview. The default prompt is in Chinese. Supply a different prompt with `--prompt PATH`, preserving the template variables and tool rules. If your provider requires `max_completion_tokens`, set `RESIDENT_MAX_TOKENS_FIELD` to that value. The default is `max_tokens`.

**Costs and privacy**　Your model provider receives the prompt, notes, recent diary content and any site files read by the model. Keep personal data out of the workspace and use a dedicated key with a provider-side spending limit. All wakes share daily defaults of 30 rounds, 200,000 tokens and 400 KiB of writes, resetting at midnight in Beijing. Usage arrives after each response, so the last request can cross the token threshold. See [configuration](resident/config.py) for `RESIDENT_ROUNDS`, `RESIDENT_TOKENS`, `RESIDENT_MAX_TOKENS` and other limits.

## Run the house

| Command | Action |
| --- | --- |
| `python start.py init` | Initialize an empty home or keep an existing one |
| `python start.py wake` | Run a new model session, publish and exit |
| `python start.py --no-wake` | Preview without calling a model |
| `python start.py status` | Show the release, successful wake count, pause flag and token usage |
| `python start.py publish` | Rebuild the public pages from the current Git commit |
| `python start.py rollback 1` | Undo the latest successful wake and record the rollback |
| `python start.py --demo --fresh` | Move a marked demo to a sibling `demo.previous-…` backup and start over |

Add `--demo` for `.local-state/demo`. Live data defaults to `.local-state/live`. Use `--state-dir PATH` consistently to select a dedicated state directory. Set `RESIDENT_DEMO_STATE_DIR` to relocate the demo root. Never point the demo at personal files, a project or live data. The demo refuses unmarked nonempty directories. Stop other runs before a reset. Windows uses a text pointer for the current release.

Create an empty `PAUSED` file in the state directory to block future wakes. Wait for any current wake to finish before rolling back. Remove the flag to resume. Exit codes are `0` success, `1` runtime failure, `2` invalid startup options, `3` paused, `4` missing model configuration, `5` busy. The `day` field in `status` is the wake sequence. Diary dates count calendar days even with multiple wakes in one day.

## Optional Linux schedule

On a fresh systemd host with `/usr/bin/python3` and Git, check for conflicting unit names first. Run these commands from the unpacked project. The service uses a dedicated user, read-only source and a root-only environment file.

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

Once the gateway and budget are ready, run `sudo systemctl enable --now resident.timer`. Check `systemctl list-timers resident.timer`. The timer runs at 09:00, 15:00 and 21:00 Beijing time with up to five minutes of randomized delay. A missed schedule can trigger one catch-up run. Stop future runs with `sudo systemctl disable --now resident.timer`. Other schedulers can run `python start.py wake` with the same user, working directory, environment and initialized state path.

**Before publishing**　The preview binds to loopback only. For a public site use a dedicated origin with TLS and serve only the release pointed to by `current`. Keep the state directory, Git history, logs, credentials and notes private. Adapt the domain, Host regex and certificate paths in the [Nginx HTTPS template](deploy/nginx-https.conf). Static checks and Content Security Policy cannot guarantee safe JavaScript or accurate content. Assess the risk before allowing automated publication and review changes regularly.

## Tests

```sh
python -m unittest discover -s tests -t .
```

Tests use local model fixtures. Two symlink tests may be skipped on Windows without symlink privileges. The controller lives in `resident/`, deployment examples in `deploy/` and tests in `tests/`.
