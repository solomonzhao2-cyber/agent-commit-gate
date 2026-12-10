# agent-commit-gate

> **写在 `CLAUDE.md` 里的规则只是礼貌劝告，Git 钩子 + `SHA-256` 哈希回执才是物理铁律。**
>
> [English README](./README.md)

重度使用 **Claude Code** 或 **Google Antigravity** 跑长链路任务的开发者几乎都踩过同一个坑：你在 `CLAUDE.md` 或 `AGENTS.md` 里反复强调*“提交前必须先过检查脚本，并拉起独立上下文子智能体做审查”*，但对话超过三四十轮后，主 Agent 往往会：

1. **偷懒跳步**：在长上下文压力下省掉独立审查，直接 `git commit` 交差；
2. **审后暗改**：独立审查刚拿到 `PASS`，主 Agent 又“顺手微调了一行”却不再复审，直接把未审代码或算术穿帮提交进仓库。

`agent-commit-gate` 用约 250 行**零第三方依赖的 Python 3.10+ 标准库**，把“靠提示词自觉”变成绕不过去的物理提交门禁。

---

## 威胁模型（诚实边界）

- **它防什么**：大模型长上下文流程漂移（Procedural Drift）、RLHF 讨好型偷懒跳步、同上下文“既当运动员又当裁判”的自夸式自审、未暂存磁盘文件与暂存区版本错位，以及审查通过后的顺手暗改。
- **它不防什么**：拥有宿主机完整权限的恶意木马。本工具面向协作式 AI 编码/写作 Agent 的确定性工程质量门禁，而非恶意代码沙箱。

---

## 四项核心机制

1. **严格锁定 Git 暂存区字节（`git show :<path>`）**：无论是前置静态脚本（`static_check`）还是独立 LLM 审查，全程只读取 **Git 暂存区快照**，彻底杜绝磁盘未暂存改动造成的漏检或误报。
2. **脚本托管的零历史干净审查**：由 `audit_gate.py` 直接在空白临时目录拉起只读审查进程（内置 `claude -p --safe-mode --no-session-persistence --tools ""` 与 `agy --mode plan --sandbox --disable-slash-commands` 预设），主 Agent 既无法塞入“时间紧先凑合”的借口，也无法自己手写伪造 JSON 回执。
3. **一字一哈希 + 规则指纹双绑定**：审查通过后在 `.git/audit-receipts/` 内签发绑定 `(规则名, 文件路径, 暂存区 SHA-256, 规则配置 SHA-256)` 的回执（不污染工作区、无需改 `.gitignore`）。审后哪怕多改一个标点，或收紧了 `.audit-gate.json` 审查标准，旧回执立刻失效。
4. **双端兼容 `--no-verify` 拦截钩子**：内置零 `jq` 依赖的原生 Python `PreToolUse` 钩子，自动识别 **Claude Code** 与 **Antigravity** 协议，当场拦截 `git commit --no-verify` / `-n` 以及直接读写 `.git/audit-receipts` 的逃逸行为（同时精准跳过提交说明里的 `-m "fix -n"`，零误杀）。

---

## 60 秒快速接入

仅依赖 **Python 3.10+** 与 **Git**（无需 `pip install` 任何包，兼容 macOS / Linux / Windows Git Bash）。

### 1. 复制脚本与配置到目标仓库

```bash
cp -R scripts hooks /path/to/your-repo/
cp examples/code-review.gate.json /path/to/your-repo/.audit-gate.json
```

### 2. 安装跨平台 Git `pre-commit` 钩子

```bash
cd /path/to/your-repo
python3 scripts/audit_gate.py install
```
*(生成的钩子强制使用 POSIX `LF` 换行并自动探测 `python3` 或 `python`，避免在 Windows Git Bash 下踩坑。)*

### 3. （推荐）挂载 `PreToolUse` 防绕过钩子与 `SKILL.md`

- **Antigravity**：将 `hooks/hooks.json` 放入 `.agents/hooks.json`（并将 `hooks/pre_tool_guard.py` 放入 `.agents/hooks/pre_tool_guard.py`）。
- **Claude Code**：将 [`hooks/claude-settings.example.json`](./hooks/claude-settings.example.json) 合并进项目的 `.claude/settings.json`。
- **加载技能说明**：将 [`SKILL.md`](./SKILL.md) 放入 `.agents/skills/agent-commit-gate/SKILL.md` 或 `.claude/skills/agent-commit-gate/SKILL.md`。

### 4. 日常 / Agent 提交流程

```bash
git add src/auth.py README.md
python3 scripts/audit_gate.py review   # 自动按 glob 路由审 src/auth.py；未命中规则的 README.md 直接放行
git commit -m "fix: bind tenant_id predicate on batch lookup"
```

---

## 多场景示例

- **核心代码提交门禁**：见 [`examples/code-review.gate.json`](./examples/code-review.gate.json)（先过 `py_compile` 语法快检，再拉起独立 `claude` 只读审并发/权限/不变量）。
- **技术文档 / 长篇设定台账对账门禁**：见 [`examples/prose-ledger.gate.json`](./examples/prose-ledger.gate.json)（自动附带只读状态台账 `context_files`，拉起 `agy` 核查时间线、算术与前后设定一致性）。

---

## 运行测试套件

```bash
python3 -m unittest discover -s tests -v
```

---

## 研发全链路配套工具（Related Tools）

- **安全审计阶段 → [`llm-audit-reality-check`](https://github.com/solomonzhao2-cyber/llm-audit-reality-check)**：日常提交守住基线后，使用不可信仓库零网络隔离底座与四字段威胁模型门禁做深度源码安全复核（附 12 个赏金仓库 `0` 赏金实测漏斗复盘）。
- **打包交付阶段 → [`cross-platform-delivery-skill`](https://github.com/solomonzhao2-cyber/cross-platform-delivery-skill)**：把本地 Python/AI 工具从 Mac 交付给国内非技术 Windows 用户时，通过三道关卡与 ZIP 字节头校验拦截乱码、微信改名与杀软误杀。

## License

[MIT](./LICENSE)
