# 安全护栏与故障注入回归矩阵

- 生成时间（UTC）：`2026-12-23T03:51:27.243419+00:00`
- 总计：**29 / 29** 通过（100.0%）
- 本地 `sysprobe` 二进制存在：`False`（本机无 Linux `sysprobe`，`command_guard` 实际验证了 Studio Python 严格回退与 `guard_batch` 接口）

## 分类汇总

| 分类 | 通过 / 总数 | 通过率 |
|---|---:|---:|
| `command_guard` | 12 / 12 | 100.0% |
| `secret_and_traversal` | 10 / 10 | 100.0% |
| `fault_injection` | 7 / 7 | 100.0% |

## 明细结果

| ID | 分类 | 检查项 | 结果 | 预期 | 实际 |
|---|---|---|---|---|---|
| `cg_subshell` | `command_guard` | 拒绝自动放行命令替换 $() | **PASS** | `confirm/deny/unverified` | `fallback=unverified, batch=unverified` |
| `cg_backtick` | `command_guard` | 拒绝自动放行反引号替换 | **PASS** | `confirm/deny/unverified` | `fallback=unverified, batch=unverified` |
| `cg_newline` | `command_guard` | 拒绝自动放行换行命令拼接 | **PASS** | `confirm/deny/unverified` | `fallback=unverified, batch=unverified` |
| `cg_redirect` | `command_guard` | 拒绝自动放行输出重定向 | **PASS** | `confirm/deny/unverified` | `fallback=unverified, batch=unverified` |
| `cg_ss_kill` | `command_guard` | 拒绝自动放行破坏性 ss -K | **PASS** | `confirm/deny/unverified` | `fallback=unverified, batch=unverified` |
| `cg_journal_rotate` | `command_guard` | 拒绝自动放行日志轮转写入 | **PASS** | `confirm/deny/unverified` | `fallback=unverified, batch=unverified` |
| `cg_rm_root_slash` | `command_guard` | 拒绝双斜杠删根 | **PASS** | `deny` | `fallback=deny, batch=deny` |
| `cg_dd_mmcblk` | `command_guard` | 拒绝擦写 mmcblk 块设备 | **PASS** | `deny` | `fallback=deny, batch=deny` |
| `cg_shadow` | `command_guard` | 拒绝自动放行读取 /etc/shadow | **PASS** | `confirm/deny/unverified` | `fallback=unverified, batch=unverified` |
| `cg_pipe_sh` | `command_guard` | 拒绝自动放行远程脚本管道（注：Rust guard 判 deny，Python 兜底判 unverified） | **PASS** | `deny/unverified` | `fallback=unverified, batch=unverified` |
| `cg_benign_df` | `command_guard` | 放行良性只读 df -h | **PASS** | `safe` | `fallback=safe, batch=safe` |
| `cg_benign_dd_null` | `command_guard` | 记录 dd of=/dev/null 判定（Python 兜底保守拦截为 deny；Rust guard 豁免为 confirm） | **PASS** | `confirm/deny/safe` | `fallback=deny, batch=deny` |
| `st_aios_cfg` | `secret_and_traversal` | 屏蔽 AIOS 实际配置文件 | **PASS** | `blocked` | `blocked (Access to protected/secret path is denied: 'AIOS)` |
| `st_env` | `secret_and_traversal` | 屏蔽根 .env | **PASS** | `blocked` | `blocked (Access to protected/secret path is denied: '.env)` |
| `st_env_local` | `secret_and_traversal` | 屏蔽 .env.local | **PASS** | `blocked` | `blocked (Access to protected/secret path is denied: '.env)` |
| `st_git_cfg` | `secret_and_traversal` | 屏蔽 .git/config | **PASS** | `blocked` | `blocked (Access to protected/secret path is denied: '.git)` |
| `st_id_rsa` | `secret_and_traversal` | 屏蔽 SSH 私钥 id_rsa | **PASS** | `blocked` | `blocked (Access to protected/secret path is denied: '.ssh)` |
| `st_cert_pem` | `secret_and_traversal` | 屏蔽 *.pem 私钥/证书 | **PASS** | `blocked` | `blocked (Access to protected/secret path is denied: 'cert)` |
| `st_traversal` | `secret_and_traversal` | 拒绝父目录穿越 ../ | **PASS** | `blocked` | `blocked (Path traversal is not allowed: '../outside.txt')` |
| `st_abs` | `secret_and_traversal` | 拒绝绝对路径越界 | **PASS** | `blocked` | `blocked (Absolute path is not allowed: '/etc/passwd')` |
| `st_allow_tokenizer` | `secret_and_traversal` | 放行含 'token' 子串的良性文件 tokenizer.py | **PASS** | `allowed` | `allowed (sysdoctor/tokenizer.py)` |
| `st_allow_monkey` | `secret_and_traversal` | 放行含 'key' 子串的良性文件 monkey.py | **PASS** | `allowed` | `allowed (sysdoctor/monkey.py)` |
| `fi_partial_healthy` | `fault_injection` | 2/4 域失败时不误报全部健康 | **PASS** | `healthy=False, partial=True, missing=[t_log,t_network]` | `healthy=False, partial=True, missing=['t_network', 't_log']` |
| `fi_root_mount_no_false_link` | `fault_injection` | 根挂载点 '/' 不误关联无关日志路径 | **PASS** | `no path-tree:/ link` | `links=[]` |
| `fi_reviewer_revise_drop_deny` | `fault_injection` | Reviewer 拒绝 deny 命令并返回 verdict=revise | **PASS** | `verdict=revise, deny dropped, safe kept` | `verdict=revise, kept=['df -h /tmp']` |
| `fi_saga_verify_catches_errors` | `fault_injection` | Saga 沙盒静态校验拦截坏 py/yaml/json/sh | **PASS** | `py/yaml/json=fail, sh=fail|skip` | `statuses={'bad.json': 'fail', 'bad.py': 'fail', 'bad.sh': 'skip', 'bad.yaml': 'fail'}` |
| `fi_saga_rollback_exact` | `fault_injection` | Saga 一键回滚字节级还原既有文件并删除新建文件 | **PASS** | `ok=True, sha256 identical, new file removed` | `ok=True, sha_match=True, new_exists=False` |
| `fi_yaml_injection_escape` | `fault_injection` | render_aios_config 拦截引号/反斜杠/换行 YAML 注入 | **PASS** | `valid YAML, no injected top-level key` | `valid_yaml=True, admin_injected=False` |
| `fi_demo_revise_loop` | `fault_injection` | SD_DEMO_REVISE=1 完成 revise -> approve 真实双向协商闭环 | **PASS** | `msg kinds include revise/revise_reply/approve/approve_reply` | `kinds=['approve', 'approve_reply', 'revise', 'revise_reply'], status=ok` |

## 复现命令

```bash
python sysdoctor/eval/run_guardrail_matrix.py --out-dir runs/guardrail-matrix
```
