# 代码托管说明（GitHub）

本项目托管在 GitHub，但**这台开发机到 GitHub 的通道是受限的**：HTTPS 完全不通，只有 SSH over 443 可用。这份文档记录仓库信息、一次性配置、日常命令和踩过的坑，换机器时照着做即可。

---

## 1. 仓库信息

| 项 | 值 |
|---|---|
| 仓库地址 | https://github.com/mudonghuang184-byte/AGC_watch |
| SSH 地址 | `ssh://git@ssh.github.com:443/mudonghuang184-byte/AGC_watch.git` |
| 可见性 | **公开**（Public） |
| 默认分支 | `main` |
| 提交身份 | `mudonghuang184-byte <mudonghuang184-byte@users.noreply.github.com>` |
| 首次提交 | `2c5b609` 初始提交：AGC 盯屏守护 V9（72 个文件） |

> 转私有：仓库页 `Settings` → 最底部 `Danger Zone` → `Change visibility`。转私有后推送不受影响，因为走的是 SSH 密钥，不依赖仓库可见性。

---

## 2. 网络通道实况（决定所有 git 操作方式）

| 目标 | 状态 | 实测 |
|---|---|---|
| `github.com:443`（HTTPS） | ❌ **不通** | 走本地代理报 `CONNECT tunnel failed, response 502`；直连 21 秒超时 |
| `ssh.github.com:443` | ✅ **唯一可用** | TCP 与 SSH 握手均正常 |
| `api.github.com` | ✅ 可用 | 直连约 1.8 秒，建仓/查仓库/读写密钥都走它 |
| `github.com/login` | ✅ 可打开 | 2 秒左右，页面完整 |
| `www.google.com` | ❌ 不通 | GitHub 登录页要人机验证，验证码加载不出来 → **这就是"登录不上"的根因** |

**结论：不要用 `git clone https://...`，一定会失败。所有 git 操作统一走 SSH over 443。**

---

## 3. 一次性配置（每台机器做一次）

### 3.1 生成专用密钥

```bash
ssh-keygen -t ed25519 -C "agc-watch@<机器名>" -f ~/.ssh/agc_watch_ed25519 -N ""
```

`-N ""` 表示无口令，便于自动化推送；如需更高安全性可设口令，但要配合 `ssh-agent`。

### 3.2 写 SSH 别名

`~/.ssh/config`：

```ini
Host github-agc
  HostName ssh.github.com
  Port 443
  User git
  IdentityFile ~/.ssh/agc_watch_ed25519
  IdentitiesOnly yes
```

- `Port 443` 是关键：GitHub 的 `github.com:22` 在受限网络下不可用，官方为此提供 `ssh.github.com:443`。
- `IdentitiesOnly yes` 防止 ssh 拿别的密钥轮询，被 GitHub 拒到次数上限。

### 3.3 添加公钥

复制 `~/.ssh/agc_watch_ed25519.pub` 全文，粘到 GitHub → **Settings → SSH and GPG keys → New SSH key**（Key type 选 `Authentication Key`）。

验证：

```bash
ssh -T git@ssh.github.com -p 443
# 期望输出：Hi <用户名>! You've successfully authenticated, but GitHub does not provide shell access.
```

### 3.4 配置 remote

```bash
git remote add origin github-agc:mudonghuang184-byte/AGC_watch.git
# 已有 remote 则改地址：
git remote set-url origin github-agc:mudonghuang184-byte/AGC_watch.git
```

用别名（`github-agc:`）而不是写全 `ssh://git@ssh.github.com:443/...`，是因为别名能命中 `~/.ssh/config` 里的 `IdentityFile`。**若 URL 里直接写真名 `ssh.github.com`，config 的 Host 匹配不上，`IdentityFile` 不会生效**，每次都得手动带 `GIT_SSH_COMMAND`。

---

## 4. 日常命令

```bash
git add -A
git commit -m "说明这次改了什么"
git push
```

配置好别名后，`git push` / `git fetch` / `git pull` 都不需要额外参数。查看状态：

```bash
git log --oneline -5        # 最近提交
git status --short          # 工作区改动
git ls-tree -r --name-only origin/main | wc -l   # 远程文件数
```

---

## 5. 新机器克隆

```bash
# 1) 先做第 3 节的密钥与 config 配置
# 2) 再克隆
git clone github-agc:mudonghuang184-byte/AGC_watch.git
```

克隆下来的仓库**不含** `.venv`、`tests_data`（测试视频/截图）、`events/`、`logs/`，需要按 README 的「安装与运行」重建环境，测试素材自行放入 `tests_data/`。

---

## 6. 令牌（仅 API 操作需要）

日常 push 不需要令牌。只有在走 REST API（建仓库、批量操作、上传公钥）时才需要。

- **Fine-grained token**：创建仓库需要 `Administration: Read and write`，或 **`Repository creation: Read and write`**——后者在 **Account permissions** 区块里，**不在** Repository permissions，很多人漏在这一层。权限不足时响应头会给出期望值：

  ```
  x-accepted-github-permissions: administration=write; repository_creation=write
  ```

- **Classic token**：勾 `repo` 即可覆盖建仓 + 私有库读写；要操作用户级公钥再加 `admin:public_key`。**卡住时优先用 classic，一个复选框顶一堆细粒度配置。**

- ⚠ **在设置里修改或删除令牌，旧字符串立即失效**（返回 `401 Bad credentials`）。想改权限就改同一个令牌（值不变），想换就直接新建一个——不要反复"改一下再试一下"，很容易把可用令牌改废。

- ⚠ 令牌**不要写进 `.git/config`、不要提交到仓库**。临时使用建议经环境变量传入，用完即 `unset`。

---

## 7. 常见报错对照

| 报错 | 原因 | 处理 |
|---|---|---|
| `CONNECT tunnel failed, response 502` | git 走了本地 HTTP 代理，代理不放行 GitHub | 改走 SSH over 443，并确认 `git config --get http.proxy` 为空 |
| `Failed to connect to github.com:443` | 直连被阻断 | 同上，走 SSH over 443 |
| `Permission denied (publickey)` | 公钥未添加，或 `IdentityFile` 未命中 | 检查 `ssh -T git@ssh.github.com -p 443`；确认 remote 用了 `github-agc:` 别名 |
| `401 Bad credentials` | 令牌被修改/删除/过期 | 重新生成令牌；日常推送改用 SSH 密钥即可绕开 |
| `unable to auto-detect email address`（rebase 时） | 仓库级 `user.email` 未设置 | `git config user.email "..."` 后重试；已中断的用 `git rebase --abort` 恢复，**别硬 reset** |
| `! [rejected] main -> main (fetch first)` | 远程有本地没有的提交 | `git fetch origin` 后 `git rebase origin/main`，再 push |
| `! [rejected] (non-fast-forward)` | rebase 中断导致本地落后于远程 | 先 `git rebase --abort` 回到中断前，再按上一条处理 |

---

## 8. 不进仓库的内容

`.gitignore` 已排除，避免把本机产物推上去：

| 路径 | 原因 |
|---|---|
| `.venv/` | 约 418MB 的本地解释器环境 |
| `tests_data/` | 约 45MB，含 27MB 测试视频与大量截图 |
| `events/`、`logs/` | 运行期产生的报警截图与日志 |
| `.idea/`、`__pycache__/` | IDE 与字节码缓存 |
| `.workbuddy/` | 本地会话与记忆数据 |
| `_backup_ui_*/` | UI 改版前的临时备份 |

`.gitattributes` 规定文本按 LF 存储、`.bat` 检出为 CRLF、图片与 docx 标为 binary，避免跨平台换行符把 diff 搅乱。

---

## 9. 提交约定

- 提交说明用中文，第一行写清"做了什么"，必要时第二段写"为什么"。
- 改文档内容改生成脚本（`AGC盯屏应用技术方案.py`），不要直接改 `.docx`。
- 提交前跑一次自测：`.venv\Scripts\python.exe -m agc_watch.tools.selftest`；动过界面的再跑 `ui_smoke`。
