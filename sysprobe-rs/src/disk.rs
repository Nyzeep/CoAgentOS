//! 磁盘探针。
//!
//! 数据来源分两步：
//! 1. 读 /proc/mounts 拿到"有哪些挂载点"；
//! 2. 对每个挂载点调 statvfs，拿到"用了多少、还剩多少"。
//!
//! 输出是统一的证据结构：{"items": [...], "anomalies": [...]}。
//! 阈值判断（超过 90% 才算异常）在 Rust 里做完，模型只负责解释，
//! 不让模型自己看数字判断"这算不算满"。

use nix::sys::statvfs::statvfs;
use serde_json::{json, Value};

/// 不参与统计的虚拟文件系统。
///
/// 它们的大小没有现实意义（proc 是 0 字节、tmpfs 随内存变化），
/// 留在输出里既浪费 token，又容易误导模型。
/// 注意：故意不跳过 overlay —— 容器里的根文件系统就是 overlay。
const SKIP_FS: &[&str] = &["proc", "sysfs", "devtmpfs", "tmpfs", "cgroup2", "devpts", "mqueue"];

/// 采集磁盘信息。
///
/// - `target = None`：全量模式，列出所有真实挂载点；
/// - `target = Some("disk:/var")`：细节模式，针对某一条证据继续深挖。
pub fn probe(target: Option<&str>) -> Value {
    if let Some(t) = target {
        // 细节模式先占位，待实现"列出该挂载点下最大的目录"。
        // 它只在 Diagnoser 追问时才会用到，先把主线打通。
        // 注意 id 带 "disk:" 前缀，这里要去掉才能当路径用。
        let mount = t.trim_start_matches("disk:");
        return json!({"items": [], "anomalies": [], "note": format!("细节模式未实现：{mount}")});
    }

    // 读不到就返回空串，后面自然得到空列表，不会 panic。
    let mounts = std::fs::read_to_string("/proc/mounts").unwrap_or_default();
    let mut items: Vec<Value> = vec![];
    let mut anomalies: Vec<String> = vec![];

    // /proc/mounts 每行六列：设备 挂载点 文件系统类型 挂载选项 dump pass
    // 我们只关心前三列，所以按空白切开就够。
    for line in mounts.lines() {
        let f: Vec<&str> = line.split_whitespace().collect();
        if f.len() < 3 || SKIP_FS.contains(&f[2]) {
            continue;
        }

        // 真正的挂载点一定是目录。Docker 会把宿主机的单个文件挂进来
        // （如 /etc/hosts、/etc/hostname），它们不是文件系统，数字会误导模型。
        let is_dir = std::fs::metadata(f[1])
            .map(|m| m.is_dir())
            .unwrap_or(false);
        if !is_dir {
            continue;
        }

        // statvfs 可能失败：权限不足，或者挂载点在两次调用之间消失了。
        // 拿不到就跳过这一项，绝不让整个探针崩掉。
        let Ok(st) = statvfs(f[1]) else { continue };

        // blocks_available 而不是 blocks_free：
        // ext4 默认给 root 保留 5% 空间，blocks_free 含这部分，
        // 用它会得出"还剩很多"的假象，而普通进程其实已经写不进去了。
        let (total, free) = (st.blocks() as f64, st.blocks_available() as f64);
        if total == 0.0 {
            // 总块数为 0 的伪文件系统，没法算比例，也避免除零。
            continue;
        }

        let use_pct = (1.0 - free / total) * 100.0;

        // inode 也算一份：空间没满但 inode 用完（大量小文件），
        // 表现同样是"写不进去"，对应场景 S5。
        let inode_pct = if st.files() > 0 {
            (1.0 - st.files_available() as f64 / st.files() as f64) * 100.0
        } else {
            0.0
        };

        // 证据 ID：格式为 <域>:<标识>，模型引用证据时只能用它。
        let id = format!("disk:{}", f[1]);
        if use_pct > 90.0 || inode_pct > 90.0 {
            anomalies.push(id.clone());
        }

        items.push(json!({
            "id": id,
            // entities 供 Diagnoser 做跨领域关联（同一个路径出现在磁盘和日志里）。
            "entities": [format!("path:{}", f[1])],
            "mount": f[1],
            "fs": f[2],
            // 保留一位小数：模型不需要更高精度，少几个字符就少几个 token。
            "use_pct": (use_pct * 10.0).round() / 10.0,
            "inode_pct": (inode_pct * 10.0).round() / 10.0,
            // 换算成 GB 用 fragment_size（f_frsize），不是 512 字节的扇区大小。
            "avail_gb": free * st.fragment_size() as f64 / 1e9
        }));
    }

    json!({"items": items, "anomalies": anomalies})
}
