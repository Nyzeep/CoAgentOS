//! TCP 监听端口、连接状态和进程归属探针。
//!
//! 监听与连接来自 `/proc/net/tcp`、`tcp6`；socket inode 只针对 LISTEN
//! 条目映射到 `/proc/<pid>/fd`，权限不足或进程退出时保留端口但省略进程信息。
//! 解析函数接收普通字符串，便于用固定 procfs 行做单元测试。

use serde_json::{json, Value};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::net::{Ipv4Addr, Ipv6Addr};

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

/// 解析一份 proc TCP 表，跳过标题并忽略坏行。
///
/// `raw` 是 `/proc/net/tcp` 或 `tcp6` 全文，`ipv6` 决定地址按四个小端
/// u32 解码还是按单个小端 IPv4 u32 解码；非法地址、端口、状态或 inode 会跳过。
fn parse_net_table(raw: &str, ipv6: bool) -> Vec<TcpSocket> {
    raw.lines()
        .skip(1)
        .filter_map(|line| {
            let fields: Vec<_> = line.split_whitespace().collect();
            let (local_hex, port_hex) = fields.get(1)?.split_once(':')?;
            let address = decode_address(local_hex, ipv6)?;
            let local_port = u16::from_str_radix(port_hex, 16).ok()?;
            let state = state_name(fields.get(3)?)?;
            let inode = fields.get(9)?.parse().ok()?;
            Some(TcpSocket {
                local_addr: address,
                local_port,
                state,
                inode,
            })
        })
        .collect()
}

/// 将 procfs 十六进制地址解码为标准 IP 文本。
///
/// `hex` 是不含端口的 proc 表地址，`ipv6` 指明其 8 或 32 位十六进制表示；
/// 长度错误或有非十六进制字符时返回 None。
fn decode_address(hex: &str, ipv6: bool) -> Option<String> {
    if ipv6 {
        if hex.len() != 32 {
            return None;
        }
        let mut bytes = [0_u8; 16];
        for (index, word) in hex.as_bytes().as_chunks::<8>().0.iter().enumerate() {
            let word = std::str::from_utf8(word).ok()?;
            let value = u32::from_str_radix(word, 16).ok()?;
            bytes[index * 4..index * 4 + 4].copy_from_slice(&value.to_le_bytes());
        }
        Some(Ipv6Addr::from(bytes).to_string())
    } else {
        if hex.len() != 8 {
            return None;
        }
        let value = u32::from_str_radix(hex, 16).ok()?;
        Some(Ipv4Addr::from(value.to_le_bytes()).to_string())
    }
}

/// 把内核状态码转换成契约中的小写状态名称。
///
/// `code` 是 proc 表两位十六进制状态码；未知状态返回 None，避免生成契约
/// 之外的 JSON 字段。
fn state_name(code: &str) -> Option<&'static str> {
    match code.to_ascii_uppercase().as_str() {
        "01" => Some("established"),
        "02" => Some("syn_sent"),
        "03" => Some("syn_recv"),
        "04" => Some("fin_wait1"),
        "05" => Some("fin_wait2"),
        "06" => Some("time_wait"),
        "07" => Some("close"),
        "08" => Some("close_wait"),
        "09" => Some("last_ack"),
        "0A" => Some("listen"),
        "0B" => Some("closing"),
        _ => None,
    }
}

/// 选取每个端口最先出现的监听 socket。
///
/// `sockets` 按 tcp 在 tcp6 前的采集顺序传入；BTreeMap 使输出按端口升序，
/// `or_insert_with` 保证双栈监听合并时保留首次地址（通常是 IPv4）。
fn listener_map(sockets: &[TcpSocket]) -> BTreeMap<u16, TcpSocket> {
    let mut listeners = BTreeMap::new();
    for socket in sockets.iter().filter(|socket| socket.state == "listen") {
        listeners
            .entry(socket.local_port)
            .or_insert_with(|| socket.clone());
    }
    listeners
}

/// 汇总各 TCP 状态数量，不统计监听 socket。
///
/// `sockets` 同时包含 IPv4 和 IPv6 表；返回的有序映射仅保存非 LISTEN 状态，
/// 值是连接数，避免 JSON 中出现值为零的状态字段。
fn state_counts(sockets: &[TcpSocket]) -> BTreeMap<&'static str, usize> {
    let mut counts = BTreeMap::new();
    for socket in sockets.iter().filter(|socket| socket.state != "listen") {
        *counts.entry(socket.state).or_insert(0) += 1;
    }
    counts
}

/// 读取真实 procfs 中存在的 IPv4、IPv6 socket 行。
///
/// 文件缺失、容器限制或个别文件不可读时按空表处理，两个协议族分别读取，
/// 确保缺少 tcp6 不影响 tcp 结果。
fn collect_sockets() -> Vec<TcpSocket> {
    let mut sockets = parse_net_table(
        &std::fs::read_to_string("/proc/net/tcp").unwrap_or_default(),
        false,
    );
    sockets.extend(parse_net_table(
        &std::fs::read_to_string("/proc/net/tcp6").unwrap_or_default(),
        true,
    ));
    sockets
}

/// 将监听 socket inode 映射到最小 PID 和 comm。
///
/// `inodes` 只应包含 LISTEN socket 的 inode；读取 `/proc/<pid>/fd` 权限不足、
/// pid 消失或 readlink 失败时跳过。排序 PID 后第一次命中使共享 socket 的归属稳定。
fn listener_owners(inodes: &HashSet<u64>) -> HashMap<u64, (u32, String)> {
    let mut result = HashMap::new();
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
    for pid in pids {
        let comm = match std::fs::read_to_string(format!("/proc/{pid}/comm")) {
            Ok(value) => value.trim().to_string(),
            Err(_) => continue,
        };
        let Ok(fds) = std::fs::read_dir(format!("/proc/{pid}/fd")) else {
            continue;
        };
        for fd in fds.flatten() {
            let Ok(link) = std::fs::read_link(fd.path()) else {
                continue;
            };
            let Some(inode) = parse_socket_link(&link.to_string_lossy()) else {
                continue;
            };
            if inodes.contains(&inode) {
                result.entry(inode).or_insert_with(|| (pid, comm.clone()));
            }
        }
    }
    result
}

/// 从 fd 符号链接文本提取 `socket:[inode]` 中的 inode。
///
/// `target` 是 readlink 返回的链接目标；普通文件、匿名 inode 或格式错误
/// 返回 None。
fn parse_socket_link(target: &str) -> Option<u64> {
    target
        .strip_prefix("socket:[")?
        .strip_suffix(']')?
        .parse()
        .ok()
}

/// 计算指定端口的非监听 socket 数量。
///
/// `sockets` 是合并后的 TCP 表，`port` 是监听 socket 的本地端口；
/// 返回所有本地端口匹配且状态非 LISTEN 的行数。
fn connection_count(sockets: &[TcpSocket], port: u16) -> usize {
    sockets
        .iter()
        .filter(|socket| socket.local_port == port && socket.state != "listen")
        .count()
}

/// 计算指定端口某一种 TCP 状态的 socket 数量。
///
/// 聚合 `tcp:states` 只能证明“整机有 CLOSE_WAIT 积压”，不能证明积压属于哪个服务；
/// 按端口拆分后，port -> pid 的实体链才能把网络证据和资源/日志证据对齐。
fn port_state_count(sockets: &[TcpSocket], port: u16, state: &str) -> usize {
    sockets
        .iter()
        .filter(|socket| socket.local_port == port && socket.state == state)
        .count()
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
    let sockets = collect_sockets();
    let listeners = listener_map(&sockets);
    let counts = state_counts(&sockets);
    let wanted: HashSet<_> = listeners
        .iter()
        .filter(|(port, _)| target_port.is_none_or(|target| target == **port))
        .map(|(_, socket)| socket.inode)
        .collect();
    let owners = listener_owners(&wanted);

    if let Some(port) = target_port {
        let listener = listeners.get(&port);
        let owner = listener.and_then(|socket| owners.get(&socket.inode));
        let close_wait = port_state_count(&sockets, port, "close_wait");
        let item = port_item(
            port,
            listener,
            connection_count(&sockets, port),
            close_wait,
            owner,
        );
        let anomalies = if listener.is_none() || port_close_wait_anomaly(close_wait) {
            vec![format!("port:{port}")]
        } else {
            Vec::new()
        };
        return Ok(json!({"items": [item], "anomalies": anomalies}));
    }

    let mut items: Vec<_> = listeners
        .iter()
        .map(|(port, socket)| {
            port_item(
                *port,
                Some(socket),
                connection_count(&sockets, *port),
                port_state_count(&sockets, *port, "close_wait"),
                owners.get(&socket.inode),
            )
        })
        .collect();
    let state_id = "tcp:states";
    let mut state_item = json!({"id": state_id, "entities": ["proto:tcp"]});
    for (name, count) in &counts {
        state_item[*name] = json!(count);
    }
    items.push(state_item);
    // 先列端口级异常，再放整机聚合：前者带 port/pid 实体，后者解释为什么网络整体异常。
    // 只报 tcp:states 会让 Diagnoser 知道“有 CLOSE_WAIT”，却无法确定它属于哪个服务。
    let mut anomalies: Vec<String> = listeners
        .keys()
        .filter(|port| port_close_wait_anomaly(port_state_count(&sockets, **port, "close_wait")))
        .map(|port| format!("port:{port}"))
        .collect();
    if state_anomaly(&counts) {
        anomalies.push(state_id.to_string());
    }
    Ok(json!({"items": items, "anomalies": anomalies}))
}

#[cfg(test)]
mod tests {
    use super::{
        connection_count, decode_address, listener_map, parse_net_table, parse_socket_link,
        parse_target_port, port_close_wait_anomaly, port_state_count, state_anomaly, state_counts,
        TcpSocket,
    };
    use std::collections::BTreeMap;

    /// Kernel IPv4 addresses are little endian; the port is parsed separately as big endian.
    #[test]
    fn decodes_ipv4_and_ipv6_addresses() {
        assert_eq!(
            decode_address("0100007F", false),
            Some("127.0.0.1".to_string())
        );
        assert_eq!(
            decode_address("00000000000000000000000001000000", true),
            Some("::1".to_string())
        );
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
        let mut sockets = parse_net_table(v4, false);
        sockets.extend(parse_net_table(v6, true));
        let listeners = listener_map(&sockets);
        assert_eq!(listeners.len(), 1);
        assert_eq!(listeners.get(&8080).unwrap().local_addr, "0.0.0.0");
        assert_eq!(listeners.get(&8080).unwrap().inode, 11);
    }

    /// 状态映射和连接计数都来自纯文本表解析。
    #[test]
    fn parses_states_and_counts_connections() {
        let table = "header\n0: 0100007F:0050 00000000:0000 0A 0 0 0 0 0 101\n1: 0100007F:0050 0200007F:C001 01 0 0 0 0 0 102\n2: 0100007F:0050 0200007F:C002 08 0 0 0 0 0 103\n";
        let sockets = parse_net_table(table, false);
        assert_eq!(sockets.len(), 3);
        assert_eq!(sockets[0].state, "listen");
        assert_eq!(sockets[0].local_port, 80);
        assert_eq!(connection_count(&sockets, 80), 2);
        let counts = state_counts(&sockets);
        assert_eq!(counts["established"], 1);
        assert_eq!(counts["close_wait"], 1);
        assert!(!counts.contains_key("listen"));
    }

    /// 单端口 CLOSE_WAIT 也使用严格大于 100 的阈值。
    #[test]
    fn port_close_wait_threshold_is_strict() {
        assert!(!port_close_wait_anomaly(100));
        assert!(port_close_wait_anomaly(101));
    }

    /// 端口级状态计数只统计指定端口和指定状态，不把 LISTEN 或聚合状态混入。
    #[test]
    fn counts_close_wait_by_port() {
        let table = "header\n0: 0100007F:0050 00000000:0000 0A 0 0 0 0 0 101\n1: 0100007F:0050 0200007F:C001 08 0 0 0 0 0 102\n2: 0100007F:0051 0200007F:C002 08 0 0 0 0 0 103\n";
        let sockets = parse_net_table(table, false);
        assert_eq!(port_state_count(&sockets, 80, "close_wait"), 1);
        assert_eq!(port_state_count(&sockets, 81, "close_wait"), 1);
        assert_eq!(port_state_count(&sockets, 80, "time_wait"), 0);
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

    /// 端口 item 只要共享同一 inode 就能由调用方查到唯一 pid 归属。
    #[test]
    fn socket_struct_keeps_listener_identity() {
        let socket = TcpSocket {
            local_addr: "127.0.0.1".to_string(),
            local_port: 1234,
            state: "listen",
            inode: 7,
        };
        assert_eq!(
            listener_map(std::slice::from_ref(&socket)).get(&1234),
            Some(&socket)
        );
    }
}
