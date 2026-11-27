//! CPU、内存、进程和 systemd 重启证据。
//!
//! 主机指标复用 brief 的 `/proc` 读取函数；进程 CPU 用两次 `/proc/stat` 与
//! `/proc/<pid>/stat` 快照计算，服务重启来自 journald 的 systemd 重启事件。
//! `/proc` 项目会因权限或进程退出而跳过，单个文件不可读不会让整次采集失败。

use serde_json::{Value, json};
use std::collections::{HashMap, HashSet};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use crate::brief;
use crate::timefmt;

/// 已解析的进程 stat 核心字段。
///
/// `pid` 是进程号，`comm` 是内核记录的命令名，`state` 是状态字母；
/// ticks 字段用于计算 CPU 和启动时刻，无法解析的 stat 行会被丢弃。
#[derive(Clone, Debug, PartialEq)]
struct ProcStat {
    pid: u32,
    comm: String,
    state: char,
    utime: u64,
    stime: u64,
    starttime: u64,
}

/// 当前进程快照的可展示信息。
///
/// 采样值已换算为百分比和十进制 GB；`unit` 只在 cgroup 能对应 systemd
/// 服务时存在，restart 计数同样没有数据时保持 None。
#[derive(Clone, Debug)]
struct ProcessInfo {
    pid: u32,
    comm: String,
    state: char,
    cpu_pct: f64,
    rss_gb: f64,
    unit: Option<String>,
    restarts_1h: Option<u64>,
}

/// 从 `/proc/<pid>/stat` 行解析进程身份、状态及 CPU tick。
///
/// `line` 是 procfs 原始文本；成功返回进程字段，分隔符、字段數量或数值
/// 不合法时返回 None。命令名允许空格和括号，因此以最后一个 `)` 收尾。
fn parse_proc_stat(line: &str) -> Option<ProcStat> {
    let open = line.find('(')?;
    let close = line.rfind(')')?;
    if close <= open {
        return None;
    }
    let pid = line[..open].trim().parse().ok()?;
    let comm = line[open + 1..close].to_string();
    let fields: Vec<&str> = line[close + 1..].split_whitespace().collect();
    Some(ProcStat {
        pid,
        comm,
        state: fields.first()?.chars().next()?,
        utime: fields.get(11)?.parse().ok()?,
        stime: fields.get(12)?.parse().ok()?,
        starttime: fields.get(19)?.parse().ok()?,
    })
}

/// 解析 `/proc/<pid>/status` 的状态字母和 VmRSS。
///
/// `raw` 是 status 文件全文；返回 `(state, rss_kb)`，缺少 VmRSS（常见于
/// 内核线程）按 0 kB 处理，缺少状态时用 `?` 状态而不 panic。
fn parse_status(raw: &str) -> (char, u64) {
    let mut state = '?';
    let mut rss_kb = 0;
    for line in raw.lines() {
        if let Some(value) = line.strip_prefix("State:") {
            state = value.trim().chars().next().unwrap_or('?');
        } else if let Some(value) = line.strip_prefix("VmRSS:") {
            rss_kb = value
                .split_whitespace()
                .next()
                .and_then(|n| n.parse().ok())
                .unwrap_or(0);
        }
    }
    (state, rss_kb)
}

/// 从 aggregate `cpu` 行求总 jiffies。
///
/// `raw` 是 `/proc/stat` 的文本；返回首行 `cpu` 后全部数字字段之和，
/// 格式错误或字段缺失时返回 None。
fn parse_total_jiffies(raw: &str) -> Option<u64> {
    let line = raw.lines().next()?;
    let mut fields = line.split_whitespace();
    if fields.next()? != "cpu" {
        return None;
    }
    let mut total = 0_u64;
    let mut found = false;
    for field in fields {
        total = total.checked_add(field.parse::<u64>().ok()?)?;
        found = true;
    }
    found.then_some(total)
}

/// 按主机总 tick 增量和逻辑核数计算单进程 CPU 百分比。
///
/// 四个 tick 参数分别是进程和主机的前后快照，`cpu_count` 与 brief 使用
/// 同一逻辑核数；下降时 saturating_sub 防止重置/竞态造成整数下溢。
fn cpu_pct(
    previous: u64,
    current: u64,
    total_before: u64,
    total_after: u64,
    cpu_count: u32,
) -> f64 {
    let total_delta = total_after.saturating_sub(total_before);
    if total_delta == 0 {
        return 0.0;
    }
    let process_delta = current.saturating_sub(previous);
    let one_core_capacity = total_delta as f64 / f64::from(cpu_count.max(1));
    round_to(process_delta as f64 / one_core_capacity * 100.0, 1)
}

/// 判断内存可用比例是否低于 10%。
///
/// `available` 和 `total` 使用同一单位的未舍入值；total 为零时不作异常判断。
fn low_memory(available: f64, total: f64) -> bool {
    total > 0.0 && available / total < 0.10
}

/// 判断 load1 是否严格超过逻辑核数的两倍。
///
/// `load1` 与 `cpu_count` 来自 brief 同一口径，等于两倍时仍不触发异常。
fn high_load(load1: f64, cpu_count: u32) -> bool {
    load1 > 2.0 * f64::from(cpu_count)
}

/// 判断重启次数是否超过 5 次阈值。
///
/// `count` 是最近一小时 journald 重启事件数；恰好 5 次不属于异常。
fn restart_anomaly(count: u64) -> bool {
    count > 5
}

/// 判断进程是否命中 CPU、zombie 或服务重启异常。
///
/// `cpu_pct` 是单核基准百分比，`state` 是 proc 状态字母，`restarts` 是可选
/// 的最近一小时重启次数；阈值均按接口使用严格大于比较。
fn process_anomaly(cpu_pct: f64, state: char, restarts: Option<u64>) -> bool {
    cpu_pct > 80.0 || state == 'Z' || restarts.is_some_and(restart_anomaly)
}

/// 按指定小数位四舍五入浮点数。
///
/// `value` 是原始数值，`digits` 是保留位数；该小工具统一资源输出精度。
fn round_to(value: f64, digits: u32) -> f64 {
    let factor = 10_f64.powi(digits as i32);
    (value * factor).round() / factor
}

/// 从 systemd cgroup 文本提取最后一个 `.service` 单元名。
///
/// `raw` 可含 cgroup v2 `0::` 或 v1 `name=systemd` 行；返回服务名（去掉
/// `.service`）或 None。scope、根路径及其他类型的 cgroup 不会误当作服务。
fn parse_cgroup_unit(raw: &str) -> Option<String> {
    let path = raw.lines().find_map(|line| {
        let (controllers, path) = line.split_once(':')?;
        if controllers == "0" && path.starts_with(':') {
            Some(path.trim_start_matches(':'))
        } else {
            let (_, remainder) = line.split_once(':')?;
            let (controllers, path) = remainder.split_once(':')?;
            controllers
                .split(',')
                .any(|item| item == "name=systemd")
                .then_some(path)
        }
    })?;
    path.split('/').filter_map(unit_name).next_back()
}

/// 去掉 systemd 服务名的 `.service` 后缀。
///
/// `name` 是 cgroup 路径组件或 journald 的 UNIT 字段；只接受非空服务名，
/// scope、slice 和根目录返回 None，供 resource 与 log 共用实体口径。
pub(crate) fn unit_name(name: &str) -> Option<String> {
    let unit = name.rsplit('/').next()?;
    let short = unit.strip_suffix(".service")?;
    (!short.is_empty()).then(|| short.to_string())
}

/// 采集一次 CPU 总 tick 与可访问进程 tick。
///
/// `only_pid` 为细节模式时只读取指定进程，None 则扫描所有数字目录；
/// 返回值是 `(aggregate_total, pid_to_utime_plus_stime)`，不完整的 proc 条目跳过。
fn sample_ticks(only_pid: Option<u32>) -> (u64, HashMap<u32, u64>) {
    let total = parse_total_jiffies(&brief::read_proc("/proc/stat")).unwrap_or(0);
    let mut pids = HashMap::new();
    if let Some(pid) = only_pid {
        if let Some(stat) = read_pid_stat(pid) {
            pids.insert(pid, stat.utime.saturating_add(stat.stime));
        }
        return (total, pids);
    }
    let Ok(entries) = std::fs::read_dir("/proc") else {
        return (total, pids);
    };
    for entry in entries.flatten() {
        let Some(pid) = entry
            .file_name()
            .to_str()
            .and_then(|name| name.parse::<u32>().ok())
        else {
            continue;
        };
        if let Some(stat) = read_pid_stat(pid) {
            pids.insert(pid, stat.utime.saturating_add(stat.stime));
        }
    }
    (total, pids)
}

/// 读取单个进程 stat 文件并进行纯解析。
///
/// `pid` 是 procfs 进程号；文件消失、无权读取或内容无效时返回 None。
fn read_pid_stat(pid: u32) -> Option<ProcStat> {
    let raw = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    parse_proc_stat(&raw)
}

/// 取两份 tick 快照之间的进程 CPU 百分比。
///
/// `only_pid` 限制细节模式的扫描范围；固定 500ms 间隔符合接口阈值口径，
/// 新出现进程以前一份 0 tick 计算，第一份读不到的进程直接忽略。
fn sample_cpu(only_pid: Option<u32>) -> HashMap<u32, f64> {
    let (total_before, before) = sample_ticks(only_pid);
    std::thread::sleep(Duration::from_millis(500));
    let (total_after, after) = sample_ticks(only_pid);
    let count = brief::cpu_count();
    after
        .into_iter()
        .map(|(pid, current)| {
            let previous = before.get(&pid).copied().unwrap_or(0);
            (
                pid,
                cpu_pct(previous, current, total_before, total_after, count),
            )
        })
        .collect()
}

/// 读取进程当前快照中不依赖采样的字段。
///
/// `pid` 是进程号；进程在读取间隙退出或 proc 文件不可读时返回 None，
/// RSS 使用 VmRSS 换算成十进制 GB 并保留两位。
fn process_info(pid: u32, cpu: f64) -> Option<ProcessInfo> {
    let stat = read_pid_stat(pid)?;
    let status = std::fs::read_to_string(format!("/proc/{pid}/status")).ok()?;
    let (state, rss_kb) = parse_status(&status);
    let cgroup = std::fs::read_to_string(format!("/proc/{pid}/cgroup")).unwrap_or_default();
    Some(ProcessInfo {
        pid,
        comm: stat.comm,
        state,
        cpu_pct: cpu,
        rss_gb: round_to(rss_kb as f64 * 1024.0 / 1e9, 2),
        unit: parse_cgroup_unit(&cgroup),
        restarts_1h: None,
    })
}

/// 根据 CPU、RSS 各前五名并补充最多五个 zombie 形成候选集。
///
/// `processes` 是已采集到的进程；结果按 CPU 降序、RSS 降序、PID 升序排列，
/// HashSet 用于合并榜单而不重复输出同一 PID。
fn select_processes(processes: Vec<ProcessInfo>) -> Vec<ProcessInfo> {
    let mut cpu_rank = processes.clone();
    cpu_rank.sort_by(process_order);
    let mut selected: HashSet<u32> = cpu_rank.iter().take(5).map(|p| p.pid).collect();
    let mut rss_rank = processes.clone();
    rss_rank.sort_by(|a, b| {
        b.rss_gb
            .partial_cmp(&a.rss_gb)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| {
                a.cpu_pct
                    .partial_cmp(&b.cpu_pct)
                    .unwrap_or(std::cmp::Ordering::Equal)
                    .reverse()
            })
            .then_with(|| a.pid.cmp(&b.pid))
    });
    selected.extend(rss_rank.iter().take(5).map(|p| p.pid));
    let mut zombies: Vec<_> = processes.iter().filter(|p| p.state == 'Z').collect();
    zombies.sort_by_key(|p| p.pid);
    selected.extend(zombies.into_iter().take(5).map(|p| p.pid));
    let mut result: Vec<_> = processes
        .into_iter()
        .filter(|p| selected.contains(&p.pid))
        .collect();
    result.sort_by(process_order);
    result
}

/// 按 CPU 降序、RSS 降序、PID 升序比较进程。
///
/// `a` 和 `b` 是进程记录；返回顺序直接供 sort_by 使用，NaN 按相等处理，
/// 但 proc 采集计算不会产生 NaN。
fn process_order(a: &ProcessInfo, b: &ProcessInfo) -> std::cmp::Ordering {
    b.cpu_pct
        .partial_cmp(&a.cpu_pct)
        .unwrap_or(std::cmp::Ordering::Equal)
        .then_with(|| {
            b.rss_gb
                .partial_cmp(&a.rss_gb)
                .unwrap_or(std::cmp::Ordering::Equal)
        })
        .then_with(|| a.pid.cmp(&b.pid))
}

/// 通过 journald 统计最近一小时 systemd 计划重启次数。
///
/// `now` 是当前 Unix 秒数；单次 journalctl 调用最多等待 5 秒，失败或没有
/// 可解析 UNIT 时返回空表，资源探针仍可成功且省略 `restarts_1h` 字段。
fn restart_counts(now: i64) -> HashMap<String, u64> {
    let since = format!("--since=@{}", now.saturating_sub(3_600));
    let mut counts = HashMap::new();
    let result = crate::command::run_lines(
        "journalctl",
        &[
            &since,
            "-o",
            "json",
            "--no-pager",
            "--output-fields=UNIT",
            "MESSAGE_ID=5eb03494b6584870a536b337290809b3",
        ],
        Duration::from_secs(5),
        |line| {
            if let Ok(value) = serde_json::from_str::<Value>(line)
                && let Some(unit) = value
                    .get("UNIT")
                    .and_then(Value::as_str)
                    .and_then(unit_name)
            {
                *counts.entry(unit).or_insert(0) += 1;
            }
        },
    );
    if result.is_err() {
        HashMap::new()
    } else {
        counts
    }
}

/// 生成进程证据对象及其实体列表。
///
/// `process` 含采样结果；返回 `proc:<pid>` 项，关联 unit、pid 和可用的重启
/// 数。状态 Z、CPU 大于 80 或重启次数大于 5 时由调用方登记 anomaly。
fn process_item(process: &ProcessInfo) -> Value {
    let mut entities = vec![format!("pid:{}", process.pid)];
    if let Some(unit) = &process.unit {
        entities.push(format!("unit:{unit}"));
    }
    let mut item = json!({
        "id": format!("proc:{}", process.pid),
        "entities": entities,
        "pid": process.pid,
        "comm": process.comm,
        "state": process.state.to_string(),
        "cpu_pct": process.cpu_pct,
        "rss_gb": process.rss_gb,
    });
    if let Some(unit) = &process.unit {
        item["unit"] = json!(unit);
    }
    if let Some(restarts) = process.restarts_1h {
        item["restarts_1h"] = json!(restarts);
    }
    item
}

/// 生成 mem/load 两项，并应用接口冻结的资源阈值。
///
/// `items` 与 `anomalies` 是采集结果的可变输出；内存异常使用未舍入比例，
/// load 异常严格比较 `load1 > 2 * cpu_count`。
fn host_items(items: &mut Vec<Value>, anomalies: &mut Vec<String>) {
    let total_kb = brief::meminfo_kb("MemTotal");
    let avail_kb = brief::meminfo_kb("MemAvailable");
    let total_gb = total_kb * 1024.0 / 1e9;
    let avail_gb = avail_kb * 1024.0 / 1e9;
    let use_pct = if total_kb > 0.0 {
        (total_kb - avail_kb) / total_kb * 100.0
    } else {
        0.0
    };
    if low_memory(avail_kb, total_kb) {
        anomalies.push("mem".to_string());
    }
    items.push(json!({
        "id": "mem",
        "entities": [],
        "total_gb": round_to(total_gb, 1),
        "avail_gb": round_to(avail_gb, 1),
        "use_pct": round_to(use_pct, 1),
    }));

    let load1 = brief::load1();
    let cpu_count = brief::cpu_count();
    let per_core = round_to(load1 / f64::from(cpu_count), 2);
    if high_load(load1, cpu_count) {
        anomalies.push("load".to_string());
    }
    items.push(json!({
        "id": "load",
        "entities": [],
        "load1": load1,
        "cpu_count": cpu_count,
        "per_core": per_core,
    }));
}

/// 返回当前 Unix epoch 秒数。
///
/// 系统时钟早于 epoch 或读取失败时退回 0，避免时钟异常让采集 panic。
fn now_epoch() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs() as i64)
        .unwrap_or(0)
}

/// 对外的 resource 全量或细节模式入口。
///
/// `target` 为 None 时列出主机指标和 top 进程；传入 `proc:<pid>` 时只输出
/// 指定进程的细节。格式错误返回 Err，由 main 将原因写 stderr 并以非零退出。
pub fn probe(target: Option<&str>) -> Result<Value, String> {
    let target_pid = match target {
        None => None,
        Some(value) => Some(parse_target_pid(value)?),
    };
    let cpus = sample_cpu(target_pid);
    if let Some(pid) = target_pid {
        return Ok(detail_probe(pid, cpus.get(&pid).copied().unwrap_or(0.0)));
    }

    let now = now_epoch();
    let counts = restart_counts(now);
    let mut unit_counts: Vec<_> = counts.into_iter().collect();
    unit_counts.sort_by(|(unit_a, count_a), (unit_b, count_b)| {
        count_b.cmp(count_a).then_with(|| unit_a.cmp(unit_b))
    });
    let mut items = Vec::new();
    let mut anomalies = Vec::new();
    host_items(&mut items, &mut anomalies);

    let mut processes: Vec<_> = cpus
        .into_iter()
        .filter_map(|(pid, cpu)| process_info(pid, cpu))
        .collect();
    for process in &mut processes {
        process.restarts_1h = process.unit.as_ref().and_then(|unit| {
            unit_counts
                .iter()
                .find(|(candidate, _)| candidate == unit)
                .map(|(_, count)| *count)
        });
    }
    for (unit, count) in unit_counts.iter().take(10) {
        let id = format!("unit:{unit}");
        if restart_anomaly(*count) {
            anomalies.push(id.clone());
        }
        items.push(json!({
            "id": id,
            "entities": [id],
            "unit": unit,
            "restarts_1h": count,
        }));
    }
    for process in select_processes(processes) {
        let id = format!("proc:{}", process.pid);
        if process_anomaly(process.cpu_pct, process.state, process.restarts_1h) {
            anomalies.push(id);
        }
        items.push(process_item(&process));
    }
    Ok(json!({"items": items, "anomalies": anomalies}))
}

/// 验证并解析 `proc:<pid>` 细节目标。
///
/// `target` 必须包含非空十进制 PID；非法格式统一返回接口规定的中文错误，
/// 超出 u32 范围也视为格式错误。
fn parse_target_pid(target: &str) -> Result<u32, String> {
    let digits = target.strip_prefix("proc:").unwrap_or("");
    if digits.is_empty() || !digits.bytes().all(|byte| byte.is_ascii_digit()) {
        return Err("target 格式应为 proc:<pid>".to_string());
    }
    digits
        .parse()
        .map_err(|_| "target 格式应为 proc:<pid>".to_string())
}

/// 输出某进程的命令行、启动时间和可读 fd 数。
///
/// `pid` 是目标进程号，`cpu` 是 500ms 采样值；进程已退出时返回带 note 的
/// 空项结果，fd 权限不足时只省略 `open_fds`，不将权限问题视作失败。
fn detail_probe(pid: u32, cpu: f64) -> Value {
    let Some(mut process) = process_info(pid, cpu) else {
        return json!({"items": [], "anomalies": [], "note": format!("进程 {pid} 已退出")});
    };
    let now = now_epoch();
    process.restarts_1h = process
        .unit
        .as_ref()
        .and_then(|unit| restart_counts(now).get(unit).copied());
    let mut item = process_item(&process);
    let cmdline = std::fs::read(format!("/proc/{pid}/cmdline"))
        .ok()
        .map(|bytes| {
            String::from_utf8_lossy(&bytes)
                .replace('\0', " ")
                .trim()
                .to_string()
        })
        .unwrap_or_default();
    item["cmdline"] = json!(cmdline.chars().take(256).collect::<String>());

    if let (Some(stat), Some(btime), Ok(Some(clock_ticks))) = (
        read_pid_stat(pid),
        boot_time(),
        nix::unistd::sysconf(nix::unistd::SysconfVar::CLK_TCK),
    ) && clock_ticks > 0
    {
        let epoch = btime.saturating_add((stat.starttime / clock_ticks as u64) as i64);
        item["start_time"] = json!(timefmt::rfc3339_utc(epoch));
    }
    if let Ok(entries) = std::fs::read_dir(format!("/proc/{pid}/fd")) {
        item["open_fds"] = json!(entries.flatten().count());
    }
    let mut anomalies = Vec::new();
    if process_anomaly(process.cpu_pct, process.state, process.restarts_1h) {
        anomalies.push(format!("proc:{pid}"));
    }
    json!({"items": [item], "anomalies": anomalies})
}

/// 从 `/proc/stat` 读取开机 epoch 秒数。
///
/// `/proc/stat` 的 `btime` 行保存 Unix 秒数；读取或解析失败时返回 None，
/// 细节模式将省略无法可靠计算的 `start_time`。
fn boot_time() -> Option<i64> {
    brief::read_proc("/proc/stat")
        .lines()
        .find_map(|line| line.strip_prefix("btime ")?.trim().parse().ok())
}

#[cfg(test)]
mod tests {
    use super::{
        ProcessInfo, cpu_pct, high_load, low_memory, parse_cgroup_unit, parse_proc_stat,
        parse_status, parse_target_pid, parse_total_jiffies, process_anomaly, restart_anomaly,
        select_processes, unit_name,
    };

    /// comm 内嵌空格和括号时必须以最后一个右括号切分字段。
    #[test]
    fn parses_stat_with_nested_parentheses_in_comm() {
        let mut fields = vec!["S"; 20];
        fields[11] = "123";
        fields[12] = "45";
        fields[19] = "789";
        let line = format!("42 (a (b) c) {}", fields.join(" "));
        let parsed = parse_proc_stat(&line).expect("stat 行有效");
        assert_eq!(parsed.pid, 42);
        assert_eq!(parsed.comm, "a (b) c");
        assert_eq!(parsed.state, 'S');
        assert_eq!(
            (parsed.utime, parsed.stime, parsed.starttime),
            (123, 45, 789)
        );
    }

    /// status 缺 VmRSS 时按 0 处理，避免内核线程因缺字段消失。
    #[test]
    fn parses_status_with_missing_rss() {
        assert_eq!(
            parse_status("Name:\tkworker\nState:\tD (disk sleep)\n"),
            ('D', 0)
        );
        assert_eq!(
            parse_status("State:\tR (running)\nVmRSS:\t2048 kB\n"),
            ('R', 2048)
        );
    }

    /// 除零时返回零；常规公式以一核 100% 为基准并保留一位小数。
    #[test]
    fn calculates_cpu_pct_safely() {
        assert_eq!(cpu_pct(10, 20, 100, 100, 4), 0.0);
        assert_eq!(cpu_pct(10, 60, 100, 200, 2), 100.0);
        assert_eq!(cpu_pct(60, 10, 200, 100, 2), 0.0);
        assert_eq!(parse_total_jiffies("cpu 1 2 3 4 5 6 7 8\n"), Some(36));
    }

    /// cgroup v2、v1 的 service 会去掉后缀，scope 和根路径不形成 unit。
    #[test]
    fn normalizes_service_cgroups() {
        assert_eq!(unit_name("demo-svc.service"), Some("demo-svc".to_string()));
        assert_eq!(unit_name("session-1.scope"), None);
        assert_eq!(
            parse_cgroup_unit("0::/system.slice/demo-svc.service\n"),
            Some("demo-svc".to_string())
        );
        assert_eq!(
            parse_cgroup_unit("1:name=systemd:/system.slice/demo-svc.service\n"),
            Some("demo-svc".to_string())
        );
        assert_eq!(parse_cgroup_unit("0::/\n"), None);
        assert_eq!(parse_cgroup_unit("0::/user.slice/session.scope\n"), None);
    }

    /// CPU 榜和 RSS 榜合并去重，并额外保留 PID 最小的五个 zombie。
    #[test]
    fn selection_deduplicates_and_keeps_zombies() {
        let processes: Vec<_> = (1..=12)
            .map(|pid| ProcessInfo {
                pid,
                comm: format!("p{pid}"),
                state: if pid >= 10 { 'Z' } else { 'S' },
                cpu_pct: if pid <= 5 { 100.0 - pid as f64 } else { 0.0 },
                rss_gb: if (6..=10).contains(&pid) {
                    10.0 - pid as f64
                } else {
                    0.0
                },
                unit: None,
                restarts_1h: None,
            })
            .collect();
        let selected = select_processes(processes);
        let pids: Vec<_> = selected.iter().map(|p| p.pid).collect();
        assert_eq!(pids, [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]);
        assert_eq!(pids.iter().filter(|pid| **pid == 10).count(), 1);
    }

    /// 阈值均为严格比较：恰在 10%、2 倍、80%、5 次时不异常。
    #[test]
    fn thresholds_are_strict_at_boundaries() {
        assert!(!low_memory(10.0, 100.0));
        assert!(low_memory(9.99, 100.0));
        assert!(!high_load(8.0, 4));
        assert!(high_load(8.01, 4));
        assert!(!process_anomaly(80.0, 'S', None));
        assert!(process_anomaly(80.1, 'S', None));
        assert!(!restart_anomaly(5));
        assert!(restart_anomaly(6));
    }

    /// `--target` 只接受非空数字 PID。
    #[test]
    fn validates_target_pid() {
        assert_eq!(parse_target_pid("proc:123"), Ok(123));
        for target in ["proc:", "proc:x", "pid:123", "proc:1/2"] {
            assert_eq!(
                parse_target_pid(target),
                Err("target 格式应为 proc:<pid>".to_string())
            );
        }
    }
}
