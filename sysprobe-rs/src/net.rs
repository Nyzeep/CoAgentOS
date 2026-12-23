//! TCP 监听端口、连接状态和进程归属探针。
//!
//! 监听与连接流式读取 `/proc/net/tcp`、`tcp6`，在单次 O(N) 扫描中聚合监听端口、
//! 整机状态与每端口连接/CLOSE_WAIT 计数；socket inode 只针对 LISTEN 条目映射到
//! `/proc/<pid>/fd`，全部命中后立即提前退出。解析函数接收普通字符串，便于单元测试。

use serde_json::{Value, json};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::fmt::Write as _;
use std::fs::File;
use std::io::{BufRead, BufReader, Read as _};
use std::net::{Ipv4Addr, Ipv6Addr};
use std::os::unix::ffi::OsStrExt;

/// `/proc/net/tcp[6]` 中的一条 TCP socket。
///
/// `local_addr` 是本地地址，`local_port` 是本地端口，`state` 是标准状态名，
/// `inode` 用于将监听 socket 关联回持有它的进程。
#[derive(Clone, Debug, PartialEq, Eq)]
struct TcpSocket {
    local_addr: String,
    local_port: u16,
    state: &'static str,
    inode: u64,
}

/// 单次 O(N) 流式扫描得到的聚合结果，避免把全部 ESTABLISHED/TIME_WAIT 连接驻留内存。
#[derive(Default)]
struct TcpStats {
    listeners: BTreeMap<u16, TcpSocket>,
    states: BTreeMap<&'static str, usize>,
    port_conns: HashMap<u16, usize>,
    port_close_wait: HashMap<u16, usize>,
}

impl TcpStats {
    /// 归并一条解析后的 TCP 记录。
    fn record(&mut self, socket: TcpSocket) {
        if socket.state == "listen" {
            // 双栈同端口保留最先出现的地址（tcp 先于 tcp6 读取，通常为 IPv4）。
            self.listeners.entry(socket.local_port).or_insert(socket);
        } else {
            *self.states.entry(socket.state).or_insert(0) += 1;
            *self.port_conns.entry(socket.local_port).or_insert(0) += 1;
            if socket.state == "close_wait" {
                *self.port_close_wait.entry(socket.local_port).or_insert(0) += 1;
            }
        }
    }
}

/// 解析单行 proc TCP 记录；直接按空白迭代取列，避免每行分配 `Vec<&str>`。
fn parse_net_line(line: &str, ipv6: bool) -> Option<TcpSocket> {
    let mut fields = line.split_whitespace();
    let local_col = fields.nth(1)?;
    let (local_hex, port_hex) = local_col.split_once(':')?;
    let address = decode_address(local_hex, ipv6)?;
    let local_port = u16::from_str_radix(port_hex, 16).ok()?;
    let state = state_name(fields.nth(1)?)?;
    let inode = fields.nth(5)?.parse().ok()?;
    Some(TcpSocket {
        local_addr: address,
        local_port,
        state,
        inode,
    })
}

/// 解析一份 proc TCP 表文本（仅单元测试复用），跳过标题并忽略坏行。
#[cfg(test)]
fn parse_net_table(raw: &str, ipv6: bool) -> Vec<TcpSocket> {
    raw.lines()
        .skip(1)
        .filter_map(|line| parse_net_line(line, ipv6))
        .collect()
}

/// 将 procfs 十六进制地址解码为标准 IP 文本。
///
/// 内核 `/proc/net/tcp[6]` 使用主机字节序 `%08X` 输出 32 位词，因此用 `to_ne_bytes()`
/// 在小端和大端主机上都能正确还原地址；长度或字符非法时返回 None。
fn decode_address(hex: &str, ipv6: bool) -> Option<String> {
    if ipv6 {
        if hex.len() != 32 {
            return None;
        }
        let mut bytes = [0_u8; 16];
        for (index, word) in hex.as_bytes().as_chunks::<8>().0.iter().enumerate() {
            let word = std::str::from_utf8(word).ok()?;
            let value = u32::from_str_radix(word, 16).ok()?;
            bytes[index * 4..index * 4 + 4].copy_from_slice(&value.to_ne_bytes());
        }
        Some(Ipv6Addr::from(bytes).to_string())
    } else {
        if hex.len() != 8 {
            return None;
        }
        let value = u32::from_str_radix(hex, 16).ok()?;
        Some(Ipv4Addr::from(value.to_ne_bytes()).to_string())
    }
}

/// 把内核状态码转换成契约中的小写状态名称（零分配匹配大小写）。
///
/// `code` 是 proc 表两位十六进制状态码（含 `0C` = `TCP_NEW_SYN_RECV`）；
/// 未知状态返回 None，避免生成契约之外的 JSON 字段。
fn state_name(code: &str) -> Option<&'static str> {
    match code {
        "01" => Some("established"),
        "02" => Some("syn_sent"),
        "03" => Some("syn_recv"),
        "04" => Some("fin_wait1"),
        "05" => Some("fin_wait2"),
        "06" => Some("time_wait"),
        "07" => Some("close"),
        "08" => Some("close_wait"),
        "09" => Some("last_ack"),
        "0a" | "0A" => Some("listen"),
        "0b" | "0B" => Some("closing"),
        "0c" | "0C" => Some("new_syn_recv"),
        _ => None,
    }
}

/// 流式读取单个 proc TCP 表并复用行缓冲，避免为每行连接分配 String。
fn stream_net_table(path: &str, ipv6: bool, stats: &mut TcpStats, line_buf: &mut String) {
    let Ok(file) = File::open(path) else {
        return;
    };
    let mut reader = BufReader::new(file);
    line_buf.clear();
    // 跳过标题行。
    match reader.read_line(line_buf) {
        Ok(0) | Err(_) => return,
        Ok(_) => {}
    }
    loop {
        line_buf.clear();
        match reader.read_line(line_buf) {
            Ok(0) | Err(_) => break,
            Ok(_) => {
                if let Some(socket) = parse_net_line(line_buf, ipv6) {
                    stats.record(socket);
                }
            }
        }
    }
}

/// 流式采集 IPv4 与 IPv6 procfs TCP 表，在单次扫描内完成全部计数聚合。
fn collect_stats() -> TcpStats {
    let mut stats = TcpStats::default();
    let mut line_buf = String::with_capacity(256);
    stream_net_table("/proc/net/tcp", false, &mut stats, &mut line_buf);
    stream_net_table("/proc/net/tcp6", true, &mut stats, &mut line_buf);
    stats
}

/// 将监听 socket inode 映射到最小 PID 和 comm。
///
/// 先扫描 `/proc/<pid>/fd`，复用 `path_buf`/`comm_buf` 并直接基于 Unix 字节切片解析
/// `socket:[inode]`（避免 `to_string_lossy()` 堆分配）；仅命中未归属 LISTEN inode 时懒读 `comm`。
fn listener_owners(inodes: &HashSet<u64>) -> HashMap<u64, (u32, String)> {
    let mut result = HashMap::with_capacity(inodes.len());
    if inodes.is_empty() {
        return result;
    }
    let Ok(entries) = std::fs::read_dir("/proc") else {
        return result;
    };
    let mut pids: Vec<u32> = entries
        .flatten()
        .filter_map(|entry| entry.file_name().to_str()?.parse().ok())
        .collect();
    pids.sort_unstable();
    let mut path_buf = String::with_capacity(32);
    let mut comm_buf = String::with_capacity(64);
    for pid in pids {
        if result.len() == inodes.len() {
            break;
        }
        path_buf.clear();
        let _ = write!(path_buf, "/proc/{pid}/fd");
        let Ok(fds) = std::fs::read_dir(&path_buf) else {
            continue;
        };
        let mut comm_loaded = false;
        for fd in fds.flatten() {
            let Ok(link) = std::fs::read_link(fd.path()) else {
                continue;
            };
            let Some(inode) = parse_socket_link_bytes(link.as_os_str().as_bytes()) else {
                continue;
            };
            if inodes.contains(&inode) && !result.contains_key(&inode) {
                if !comm_loaded {
                    path_buf.clear();
                    let _ = write!(path_buf, "/proc/{pid}/comm");
                    comm_buf.clear();
                    let Ok(mut file) = File::open(&path_buf) else {
                        // 进程在扫描 fd 期间退出，跳过该 PID。
                        break;
                    };
                    if file.read_to_string(&mut comm_buf).is_err() {
                        break;
                    }
                    let trimmed_len = comm_buf.trim_end().len();
                    comm_buf.truncate(trimmed_len);
                    if comm_buf.starts_with(char::is_whitespace) {
                        let trimmed = comm_buf.trim().to_string();
                        comm_buf = trimmed;
                    }
                    comm_loaded = true;
                }
                result.insert(inode, (pid, comm_buf.clone()));
                if result.len() == inodes.len() {
                    break;
                }
            }
        }
    }
    result
}

/// 从 fd 符号链接原始字节提取 `socket:[inode]` 中的 inode（零 UTF-8/堆分配开销）。
fn parse_socket_link_bytes(target: &[u8]) -> Option<u64> {
    let digits = target.strip_prefix(b"socket:[")?.strip_suffix(b"]")?;
    if digits.is_empty() || !digits.iter().all(u8::is_ascii_digit) {
        return None;
    }
    let mut value: u64 = 0;
    for &b in digits {
        value = value.checked_mul(10)?.checked_add(u64::from(b - b'0'))?;
    }
    Some(value)
}

/// 从 fd 符号链接文本提取 `socket:[inode]` 中的 inode。
#[cfg(test)]
fn parse_socket_link(target: &str) -> Option<u64> {
    parse_socket_link_bytes(target.as_bytes())
}

/// 按监听情况构造某一端口的接口证据。
///
/// `port` 是查询端口，`listener` 为 None 表示未监听，`conns` 是非 LISTEN
/// socket 数，`close_wait` 是该端口的 CLOSE_WAIT 数，`owner` 是可选进程身份；
/// 未知进程的 pid、comm 字段会一起省略。
fn port_item(
    port: u16,
    listener: Option<&TcpSocket>,
    conns: usize,
    close_wait: usize,
    owner: Option<&(u32, String)>,
) -> Value {
    let id = format!("port:{port}");
    let mut entities = vec![id.clone()];
    if let Some((pid, _)) = owner {
        entities.push(format!("pid:{pid}"));
    }
    let mut item = json!({
        "id": id,
        "entities": entities,
        "proto": "tcp",
        "listening": listener.is_some(),
        "conns": conns,
        "close_wait": close_wait,
    });
    if let Some(socket) = listener {
        item["addr"] = json!(socket.local_addr);
    }
    if let Some((pid, comm)) = owner {
        item["pid"] = json!(pid);
        item["comm"] = json!(comm);
    }
    item
}

/// CLOSE_WAIT 的单端口异常阈值；与整机阈值保持一致，边界值不触发。
fn port_close_wait_anomaly(close_wait: usize) -> bool {
    close_wait > 100
}

/// 判定 TCP 连接状态是否越过告警阈值。
///
/// `counts` 是非监听状态统计；CLOSE_WAIT 必须大于 100 或 TIME_WAIT 大于
/// 5000 才异常，边界值本身不触发。
fn state_anomaly(counts: &BTreeMap<&str, usize>) -> bool {
    counts.get("close_wait").copied().unwrap_or(0) > 100
        || counts.get("time_wait").copied().unwrap_or(0) > 5_000
}

/// 解析并校验 `port:<p>` 细节目标。
///
/// `target` 必须是 1 到 65535 的十进制端口；格式或范围错误返回 Err，
/// 供 CLI 输出 stderr 并以非零退出。
fn parse_target_port(target: &str) -> Result<u16, String> {
    let digits = target.strip_prefix("port:").unwrap_or("");
    if digits.is_empty() || !digits.bytes().all(|byte| byte.is_ascii_digit()) {
        return Err("target 格式应为 port:<1-65535>".to_string());
    }
    let port = digits
        .parse::<u32>()
        .map_err(|_| "target 格式应为 port:<1-65535>".to_string())?;
    if !(1..=u16::MAX as u32).contains(&port) {
        return Err("target 格式应为 port:<1-65535>".to_string());
    }
    Ok(port as u16)
}

/// 采集端口和 TCP 状态的全量或 target 细节结果。
///
/// `target` 为 None 时列出所有监听端口及状态汇总；指定 `port:<p>` 时只输出
/// 该端口。proc 表本身不可用仍返回合法空结果，目标未监听作为 anomaly 返回。
pub fn probe(target: Option<&str>) -> Result<Value, String> {
    let target_port = target.map(parse_target_port).transpose()?;
    let stats = collect_stats();
    let wanted: HashSet<_> = stats
        .listeners
        .iter()
        .filter(|(port, _)| target_port.is_none_or(|target| target == **port))
        .map(|(_, socket)| socket.inode)
        .collect();
    let owners = listener_owners(&wanted);

    if let Some(port) = target_port {
        let listener = stats.listeners.get(&port);
        let owner = listener.and_then(|socket| owners.get(&socket.inode));
        let conns = stats.port_conns.get(&port).copied().unwrap_or(0);
        let close_wait = stats.port_close_wait.get(&port).copied().unwrap_or(0);
        let item = port_item(port, listener, conns, close_wait, owner);
        let anomalies = if listener.is_none() || port_close_wait_anomaly(close_wait) {
            vec![format!("port:{port}")]
        } else {
            Vec::new()
        };
        return Ok(json!({"items": [item], "anomalies": anomalies}));
    }

    let mut items: Vec<_> = stats
        .listeners
        .iter()
        .map(|(port, socket)| {
            let conns = stats.port_conns.get(port).copied().unwrap_or(0);
            let close_wait = stats.port_close_wait.get(port).copied().unwrap_or(0);
            port_item(*port, Some(socket), conns, close_wait, owners.get(&socket.inode))
        })
        .collect();
    let state_id = "tcp:states";
    let mut state_item = json!({"id": state_id, "entities": ["proto:tcp"]});
    for (name, count) in &stats.states {
        state_item[*name] = json!(count);
    }
    items.push(state_item);
    // 先列端口级异常，再放整机聚合：前者带 port/pid 实体，后者解释为什么网络整体异常。
    let mut anomalies: Vec<String> = stats
        .listeners
        .keys()
        .filter(|port| {
            let close_wait = stats.port_close_wait.get(port).copied().unwrap_or(0);
            port_close_wait_anomaly(close_wait)
        })
        .map(|port| format!("port:{port}"))
        .collect();
    if state_anomaly(&stats.states) {
        anomalies.push(state_id.to_string());
    }
    Ok(json!({"items": items, "anomalies": anomalies}))
}

#[cfg(test)]
mod tests {
    use super::{
        TcpSocket, TcpStats, decode_address, parse_net_table, parse_socket_link,
        parse_target_port, port_close_wait_anomaly, state_anomaly, state_name,
    };
    use std::collections::BTreeMap;

    /// Kernel IPv4/IPv6 addresses are native-endian 32-bit words; port is parsed separately.
    #[test]
    fn decodes_ipv4_and_ipv6_addresses() {
        #[cfg(target_endian = "little")]
        {
            assert_eq!(
                decode_address("0100007F", false),
                Some("127.0.0.1".to_string())
            );
            assert_eq!(
                decode_address("00000000000000000000000001000000", true),
                Some("::1".to_string())
            );
        }
        assert_eq!(
            decode_address("00000000000000000000000000000000", true),
            Some("::".to_string())
        );
        assert_eq!(decode_address("1234", false), None);
    }

    /// 双栈同端口只生成一个 listener，并保留 tcp 表先出现的 IPv4 地址。
    #[test]
    fn merges_v4_and_v6_listeners_by_port() {
        let v4 = "sl local_address rem_address st tx_queue:rx_queue tr:tm->when retrnsmt uid timeout inode\n0: 00000000:1F90 00000000:0000 0A 00000000:00000000 00:00000000 00000000 1000 0 11\n";
        let v6 = "sl local_address rem_address st tx_queue:rx_queue tr:tm->when retrnsmt uid timeout inode\n0: 00000000000000000000000000000000:1F90 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000 1000 0 12\n";
        let mut stats = TcpStats::default();
        for socket in parse_net_table(v4, false) {
            stats.record(socket);
        }
        for socket in parse_net_table(v6, true) {
            stats.record(socket);
        }
        assert_eq!(stats.listeners.len(), 1);
        assert_eq!(stats.listeners.get(&8080).unwrap().local_addr, "0.0.0.0");
        assert_eq!(stats.listeners.get(&8080).unwrap().inode, 11);
    }

    /// 状态映射、0C (TCP_NEW_SYN_RECV) 与单次 O(N) 每端口聚合均正确。
    #[test]
    fn parses_states_and_aggregates_in_one_pass() {
        assert_eq!(state_name("0C"), Some("new_syn_recv"));
        assert_eq!(state_name("0c"), Some("new_syn_recv"));
        assert_eq!(state_name("0a"), Some("listen"));
        let table = "header\n0: 0100007F:0050 00000000:0000 0A 0 0 0 0 0 101\n1: 0100007F:0050 0200007F:C001 01 0 0 0 0 0 102\n2: 0100007F:0050 0200007F:C002 08 0 0 0 0 0 103\n3: 0100007F:0051 0200007F:C003 0C 0 0 0 0 0 104\n";
        let mut stats = TcpStats::default();
        for socket in parse_net_table(table, false) {
            stats.record(socket);
        }
        assert_eq!(stats.listeners.get(&80).unwrap().inode, 101);
        assert_eq!(stats.port_conns.get(&80), Some(&2));
        assert_eq!(stats.port_close_wait.get(&80), Some(&1));
        assert_eq!(stats.port_conns.get(&81), Some(&1));
        assert_eq!(stats.port_close_wait.get(&81), None);
        assert_eq!(stats.states["established"], 1);
        assert_eq!(stats.states["close_wait"], 1);
        assert_eq!(stats.states["new_syn_recv"], 1);
        assert!(!stats.states.contains_key("listen"));
    }

    /// 单端口 CLOSE_WAIT 也使用严格大于 100 的阈值。
    #[test]
    fn port_close_wait_threshold_is_strict() {
        assert!(!port_close_wait_anomaly(100));
        assert!(port_close_wait_anomaly(101));
    }

    /// 两个连接状态阈值为严格大于，100 和 5000 本身不触发异常。
    #[test]
    fn state_thresholds_are_strict() {
        for (name, boundary) in [("close_wait", 100), ("time_wait", 5_000)] {
            assert!(!state_anomaly(&BTreeMap::from([(name, boundary)])));
            assert!(state_anomaly(&BTreeMap::from([(name, boundary + 1)])));
        }
    }

    /// 目标端口拒绝缺前缀、非数字、零和超过 65535 的值。
    #[test]
    fn validates_target_port() {
        assert_eq!(parse_target_port("port:8080"), Ok(8080));
        for target in ["port:", "port:abc", "port:0", "port:65536", "8080"] {
            assert!(parse_target_port(target).is_err(), "{target}");
        }
    }

    /// 只把严格的 socket fd 链接解析成 inode。
    #[test]
    fn parses_socket_fd_links() {
        assert_eq!(parse_socket_link("socket:[12345]"), Some(12345));
        assert_eq!(parse_socket_link("anon_inode:[eventpoll]"), None);
    }

    /// TcpStats 保持同一端口唯一 listener 归属。
    #[test]
    fn socket_struct_keeps_listener_identity() {
        let socket = TcpSocket {
            local_addr: "127.0.0.1".to_string(),
            local_port: 1234,
            state: "listen",
            inode: 7,
        };
        let mut stats = TcpStats::default();
        stats.record(socket.clone());
        assert_eq!(stats.listeners.get(&1234), Some(&socket));
    }
}
