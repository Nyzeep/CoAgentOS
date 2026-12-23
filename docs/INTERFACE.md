# sysprobe 接口契约 v0

> Rust 探针与 Python 智能体之间的唯一约定。
> 两侧都按它实现；要改字段，先改这里，再改代码。
> 下表标注当前实现状态；接口格式已冻结，Python 侧按本文消费。`sysprobe-rs/Cargo.toml` 声明 `edition = "2024"`、`rust-version = "1.88"`。

## 0. 实现状态

| 子命令 | 状态 | 说明 |
|---|---|---|
| `brief` | 已实现 | 主机概况，约 200 token |
| `resource` | 已实现 | CPU、内存、进程、服务重启 |
| `disk` | 已实现 | 挂载点空间与 inode |
| `net` | 已实现 | 端口、连接状态 |
| `log` | 已实现 | 日志模板压缩 |
| `guard` | 已实现 | 命令风险分级（支持 `--cmd` 单条与 `--batch` 批量） |
| `disk --target` | 已实现 | 挂载点或目录下最大的直接子项 |
| `resource --target` | 已实现 | 进程命令行、启动时间、打开文件数 |
| `net --target` | 已实现 | 指定端口的监听状态、进程与连接数 |
| `log --target` | 已实现 | 指定模板的更多样例 |
| `record` | 已实现 | 生成摘要、异常细节与回放 manifest |

## 1. 调用方式

    sysprobe <子命令> [--参数]

- stdout **只输出一个 JSON 对象**，不输出日志、不输出多余空行；
- 成功退出码 0；失败退出码非 0，原因写 stderr，**stdout 不输出半成品 JSON**；
- 参数一律 `--key=value` 形式（值以 `-` 开头也不会被当成选项）；
- Python 侧用参数列表调用，**不经 shell、不拼接字符串**；
- 调用方先看退出码，再解析 JSON；非 0 视为失败，不尝试解析。

## 2. 通用约定

### 2.1 单位

| 量 | 单位 | 说明 |
|---|---|---|
| 容量 | 十进制 GB（1e9 字节） | 不是 GiB，不要乘 1024 |
| 百分比 | 0–100 的 number，保留一位小数 | 不是 0–1 的小数 |
| 时长 | 秒（整数） | `uptime_s` |
| 时间点 | RFC3339 字符串，带时区 | `2026-11-18T02:00:00+00:00` |

`resource`、`log` 输出的时间点统一使用 UTC，偏移明确写为 `+00:00`。

### 2.2 输出骨架

除 `brief`、`guard` 外，统一为：

```json
{"items": [ ... ], "anomalies": ["disk:/var"]}
```

| 字段 | 类型 | 必选 | 说明 |
|---|---|---|---|
| `items` | array | 是 | 每条证据一个对象，至少含 `id`、`entities`；可能为空 |
| `anomalies` | array | 是 | 命中阈值的证据 `id`，是 `items[].id` 的子集 |
| `note` | string | 否 | 占位/降级说明，调用方忽略未知字段 |
| `ts` | string | 否 | 采集时间（RFC3339），当前未实现 |

`brief` 是概况，没有“证据项”；`guard` 是纯函数，输入一条命令输出一个结论。
这两个不套用上面的骨架。

键顺序不保证（序列化按字母排序），调用方按 key 取值。

## 3. 证据 ID 与实体

- 格式：`<域>:<标识>`，域为小写字母或下划线，标识不含空白；
- 示例：`disk:/var`、`proc:4242`、`port:80`、`log:t3`、`dir:/var/log/demo`、`tcp:states`；
- `id` 只在**一次运行内**有效；`log:tN` 按出现次数排序，跨运行会变；
- `entities` 用于跨领域关联：

| 前缀 | 含义 | 示例 |
|---|---|---|
| `path:` | 文件系统路径 | `path:/var` |
| `pid:` | 进程号 | `pid:4242` |
| `port:` | 端口 | `port:80` |
| `unit:` | systemd 单元 | `unit:demo-svc` |
| `proto:` | 协议 | `proto:tcp` |

路径按**前缀**匹配：`path:/var/log/demo` 能与 `path:/var` 关联。

## 4. 阈值统一表

阈值全部写在 Rust 里，模型不参与判断。

| 子命令 | 判据 | 含义 |
|---|---|---|
| `resource` | `load1 > 2 × cpu_count` | 排队明显 |
| `resource` | `mem_avail_gb / mem_total_gb < 10%` | 接近 OOM |
| `resource` | 进程 `cpu_pct > 80` | 单核打满 |
| `resource` | 进程 `state == "Z"` | 僵尸进程 |
| `resource` | `restarts_1h > 5` | 崩溃循环 |
| `disk` | `use_pct > 90` 或 `inode_pct > 90` | 写不进去 |
| `net` | `close_wait > 100` | 连接没关 |
| `net` | `time_wait > 5000` | 端口耗尽风险 |
| `net` | 期望端口未监听 | 服务没起来 |
| `log` | 命中错误关键词且 `count >= 20` | 持续报错 |

阈值可在代码里调整，调整后同步改这张表。

## 5. 子命令定义

### 5.1 brief

    sysprobe brief

```json
{"host": "dev-box", "kernel": "6.8.0-45-generic", "uptime_s": 123456,
 "load1": 0.52, "cpu_count": 8,
 "mem_total_gb": 16.0, "mem_avail_gb": 9.3,
 "top_mounts": [{"id": "disk:/", "mount": "/", "use_pct": 3.1}]}
```

| 字段 | 说明 |
|---|---|
| `top_mounts` | 最满的 3 个挂载点，`id` 与 `disk` 子命令一致 |

`brief` 不产生证据，只作为 Planner 的输入。

### 5.2 resource

    sysprobe resource [--target=proc:4242]

```json
{"items": [
   {"id": "mem", "entities": [], "total_gb": 16.0, "avail_gb": 1.2, "use_pct": 92.5},
   {"id": "load", "entities": [], "load1": 9.8, "cpu_count": 4, "per_core": 2.45},
   {"id": "proc:4242", "entities": ["pid:4242", "unit:demo-svc"],
    "pid": 4242, "comm": "demo-svc", "state": "R",
    "cpu_pct": 93.2, "rss_gb": 1.8, "restarts_1h": 37}
 ],
 "anomalies": ["mem", "proc:4242"]}
```

- `state` 取 `/proc/<pid>/status` 的单字母：`R/S/D/Z/T`；
- 进程项取 CPU 前 5、RSS 前 5 的并集，并补充最多 5 个 PID 最小的 zombie；
- `unit:<u>` 级证据汇总 journald 中最近一小时的 systemd 重启事件；journalctl 不可用时省略重启数据；
- `restarts_1h` 只在有对应重启计数时出现，也写入关联进程项；阈值为大于 5。

### 5.3 disk

    sysprobe disk [--target=disk:/var]

```json
{"items": [{"id": "disk:/", "entities": ["path:/"], "mount": "/",
            "fs": "overlay", "use_pct": 3.1, "inode_pct": 0.5,
            "avail_gb": 266.269}],
 "anomalies": []}
```

| 字段 | 类型 | 说明 |
|---|---|---|
| `mount` | string | 挂载点路径 |
| `fs` | string | 文件系统类型：overlay、xfs、ext4… |
| `use_pct` | number | 空间使用率 |
| `inode_pct` | number | inode 使用率 |
| `avail_gb` | number | 可用空间（十进制 GB） |

跳过 `proc/sysfs/devtmpfs/tmpfs/cgroup2/devpts/mqueue`，跳过“绑定挂载的文件”（如容器里的 `/etc/hosts`）。
细节模式接受真实挂载点 `disk:<mount>` 或绝对目录 `dir:<path>`；目录必须存在且属于一个真实挂载点。目标路径不绝对或含 `..` 会报错，不存在的挂载点/目录返回 `note`。
扫描目标目录的直接子目录和普通文件，按递归 `st_blocks * 512` 统计已分配空间；不跟随符号链接、不跨设备，硬链接按 inode 全局只计一次。返回大小最大的 5 项，目录 ID 为 `dir:<path>`、文件 ID 为 `file:<path>`；超出 8 秒预算时设置 `truncated: true`，已统计大小是下界。Python 客户端超时为 15 秒。

### 5.4 net

    sysprobe net [--target=port:8080]

```json
{"items": [
   {"id": "port:8080", "entities": ["port:8080", "pid:4242"],
    "proto": "tcp", "addr": "0.0.0.0", "listening": true,
    "pid": 4242, "comm": "demo-svc", "conns": 12, "close_wait": 0},
   {"id": "tcp:states", "entities": ["proto:tcp"],
    "established": 120, "close_wait": 340, "time_wait": 800}
 ],
 "anomalies": ["tcp:states"]}
```

- `conns` 是监听该端口的连接数；`close_wait` 是该端口当前 `CLOSE_WAIT` 连接数；
- 当某监听端口自身 `close_wait > 100` 时，`port:<p>` 也会进入 `anomalies`（位于 `tcp:states` 之前，便于跨域实体关联）；
- `tcp:states` 汇总各状态数量（含 `0C` → `new_syn_recv`），字段按需出现（没有就不写）。
- 监听进程无法从 socket inode 关联或读取时，省略 `pid`、`comm` 两个字段；
- `--target` 端口未监听或 `close_wait > 100` 时返回该端口项并将 `port:<p>` 记为异常（未监听时 `listening` 为 `false`）。

### 5.5 log

    sysprobe log [--since=2h] [--target=log:t1]

```json
{"items": [{"id": "log:t1", "entities": ["unit:demo-svc"],
            "template": "demo-svc|write failed: <PATH>",
            "count": 5321,
            "first": "2026-11-17T02:11:04+00:00",
            "last": "2026-11-17T02:19:31+00:00",
            "sample": "write failed: /var/log/demo/app.log",
            "unit": "demo-svc"}],
 "anomalies": ["log:t1"],
 "lines": 120000,
 "templates_total": 15,
 "source": "journald"}
```

| 字段 | 说明 |
|---|---|
| `template` | 把数字、十六进制、IP、路径替换成占位符后的模板 |
| `count` | 该模板出现次数 |
| `sample` | 原始样例，脱敏后才输出 |
| `lines` / `templates_total` | 原始行数、模板总数，用于计算压缩比 |
| `source` | 日志来源：`journald` 或 `syslog:/var/log/syslog`（也可能是 `/var/log/messages`） |

`--since` 支持 `2h`、`30m`、`90s`，也接受 RFC3339 时间点；默认 `2h`。
按 `count` 降序取前 15 个模板，相同次数按模板键排序；`log:tN` 从 1 开始编号。
`--target=log:tN` 返回该模板最多 5 条去重、脱敏后的 `samples`；编号只在一次运行内有效。
`first`、`last` 均为 UTC RFC3339 时间，偏移为 `+00:00`。

### 5.6 guard

    sysprobe guard --cmd "rm -rf /"
    sysprobe guard --batch   # 从 stdin 读取 JSON 数组或逐行 JSON 字符串

单条模式输出单个对象；`--batch` 模式输出与输入顺序一致的 JSON 数组（用于 Reviewer 在单次子进程中批量审查命令）：

```json
{"cmd": "rm -rf /", "level": "deny", "reason": "匹配危险规则 ..."}
```

| 字段 | 说明 |
|---|---|
| `cmd` | 原样回显，便于对账 |
| `level` | `safe` / `confirm` / `deny` |
| `reason` | 判定理由；当前为规则/正则说明 |

| 级别 | 含义 | 使用方处理 |
|---|---|---|
| `safe` | 只读且不含危险 shell 元字符（拒绝 `` \n \r ` $ < > & \ * ? { } ( ) ``）或敏感路径 | 可直接写进建议 |
| `confirm` | 会改状态或无法确认为只读 | 标注“需人工确认” |
| `deny` | 会毁系统、提权绕过或毁证据 | 从方案中删除 |

原则：**失败即关闭**，认不出的命令和空命令一律 `confirm`。

## 6. 细节模式（`--target`）

Diagnoser 追问时使用：传入一个**已存在的证据 ID**，探针针对它继续深挖。

| 子命令 | `--target` 形式 | 返回 |
|---|---|---|
| `disk` | `disk:<mount>` 或 `dir:<path>` | 目标下最大的 5 个直接子项，目录 ID 为 `dir:<路径>`、文件 ID 为 `file:<路径>` |
| `resource` | `proc:4242` | 该进程的命令行、启动时间、打开文件数 |
| `net` | `port:8080` | 占用该端口的进程与连接数 |
| `log` | `log:t1` | 该模板的更多样例 |

`disk` 细节结果包含 `target_path`、所属 `mount`、`scanned_files`、`skipped_dirs` 和 `truncated`；`size_gb` 为十进制 GB，`pct_of_used` 按挂载点已用字节计算（`mount_used_bytes` 与 `blocks - blocks_available` 对齐，与 `use_pct` 同口径），`files` 为普通文件数；超时后大小为下界。细节模式中**仅 `disk --target` 的 `anomalies` 始终为空**；`resource --target`（如异常进程）、`net --target`（如未监听或 `close_wait > 100`）和 `log --target`（如命中异常阈值）均可在 `anomalies` 中返回该目标 ID。

## 7. 录制与回放

    sysprobe record --dir fixtures/scenario-s8 [--since=2h]

`--since` 控制 log 时间范围，默认 `2h`。命令按 `brief`、`resource`、`disk`、`net`、`log` 顺序录制摘要为 `<dir>/<子命令>.json`，不录制纯函数 `guard`；随后为异常 ID 写 `<子命令>@<target>.json` 细节文件，每个子命令最多 10 个。跳过 resource 中非 `proc:` ID（如 `mem`、`load`、`unit:`）及 net 的 `tcp:states`。

细节文件名与 Python `_replay_file` 一致：目标中的每个非 Unicode 字母数字或下划线字符替换为一个 `_`，例如 `resource@proc_4242.json`、`disk@disk__var.json`。log 摘要与 `log:tN` 细节使用同一次采集和排序，编号在本次录制中保持一致。

最后写入并在 stdout 返回同一份 `manifest.json`，字段为 `dir`、UTC `recorded_at`、`since`、按写入顺序排列的 `files` 和 `errors`。单个探针失败会记录错误并继续，失败项不写文件；`errors` 中摘要失败使用子命令名（如 `resource`），细节失败使用去掉 `.json` 后缀的文件键（如 `resource@proc_4242`）。目录创建或文件写入失败则命令以非零退出，stdout 为空。原子写盘通过同目录临时文件 + `rename` 完成（`sysprobe-rs` 安全加固采用 `O_CREAT | O_EXCL` + `0600` + `sync_all`）。Python 侧设 `SYSPROBE_REPLAY=<dir>` 后直接读回放文件，不执行二进制。

## 8. 兼容性

- 允许**新增字段**，调用方必须忽略不认识的字段（Python 侧 `extra="allow"`）；
- 已有字段不改名、不改含义；要改就升版本号（v0 → v1），并同时改两侧；
- `note` 字段用于占位实现，调用方不能把它当成稳定数据。
