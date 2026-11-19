//! 磁盘探针。
//!
//! 数据来源分两步：
//! 1. 读 /proc/mounts 拿到"有哪些挂载点"；
//! 2. 对每个挂载点调 statvfs，拿到"用了多少、还剩多少"。
//!
//! 输出是统一的证据结构：{"items": [...], "anomalies": [...]}。
//! 阈值判断（超过 90% 才算异常）在 Rust 里做完，模型只负责解释，
//! 不让模型自己看数字判断"这算不算满"。
//!
//! 采集逻辑抽成 pub 的 collect_mounts() 供两个调用方共用：
//! - 本模块的 probe()：输出全量证据；
//! - brief 模块：取最满的 3 个挂载点做主机概况。
//! 共用一份实现，保证 brief 的 top_mounts 的 id、use_pct
//! 与 disk 子命令的输出完全一致。

use nix::sys::statvfs::statvfs;
use serde_json::{json, Value};

/// 不参与统计的虚拟文件系统。
///
/// 它们的大小没有现实意义（proc 是 0 字节、tmpfs 随内存变化），
/// 留在输出里既浪费 token，又容易误导模型。
/// 注意：故意不跳过 overlay —— 容器里的根文件系统就是 overlay。
const SKIP_FS: &[&str] = &["proc", "sysfs", "devtmpfs", "tmpfs", "cgroup2", "devpts", "mqueue"];

/// 一条挂载点的采集结果，disk 与 brief 共用。
///
/// 放成结构体而不是直接产 JSON，是因为两个调用方要的字段不同：
/// disk 全要，brief 只要 id/mount/use_pct。先采齐，各自挑着输出。
pub struct MountInfo {
    /// 证据 ID，格式 disk:<挂载点>，如 "disk:/var"
    pub id: String,
    /// 挂载点路径
    pub mount: String,
    /// 文件系统类型：overlay、xfs、ext4…
    pub fs: String,
    /// 空间使用率（0–100）
    pub use_pct: f64,
    /// inode 使用率（0–100）
    pub inode_pct: f64,
    /// 可用空间（十进制 GB）
    pub avail_gb: f64,
}

/// 采集所有真实挂载点。
///
/// 只负责"采"，不做阈值判断、不产 JSON，异常判定留给调用方。
/// 单项失败（statvfs 出错、伪文件系统）直接跳过，绝不 panic。
pub fn collect_mounts() -> Vec<MountInfo> {
    // 读不到 /proc/mounts 就返回空串，后面自然得到空列表，不会 panic。
    let mounts = std::fs::read_to_string("/proc/mounts").unwrap_or_default();
    let mut out: Vec<MountInfo> = vec![];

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

        out.push(MountInfo {
            // 证据 ID：格式为 <域>:<标识>，模型引用证据时只能用它。
            id: format!("disk:{}", f[1]),
            mount: f[1].to_string(),
            fs: f[2].to_string(),
            use_pct,
            inode_pct,
            // 换算成 GB 用 fragment_size（f_frsize），不是 512 字节的扇区大小。
            avail_gb: free * st.fragment_size() as f64 / 1e9,
        });
    }

    out
}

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

    let mut items: Vec<Value> = vec![];
    let mut anomalies: Vec<String> = vec![];

    for m in collect_mounts() {
        // 证据 ID：格式为 <域>:<标识>，模型引用证据时只能用它。
        if m.use_pct > 90.0 || m.inode_pct > 90.0 {
            anomalies.push(m.id.clone());
        }

        // 保留一位小数：模型不需要更高精度，少几个字符就少几个 token。
        items.push(json!({
            "id": m.id,
            // entities 供 Diagnoser 做跨领域关联（同一个路径出现在磁盘和日志里）。
            "entities": [format!("path:{}", m.mount)],
            "mount": m.mount,
            "fs": m.fs,
            "use_pct": (m.use_pct * 10.0).round() / 10.0,
            "inode_pct": (m.inode_pct * 10.0).round() / 10.0,
            "avail_gb": m.avail_gb
        }));
    }

    json!({"items": items, "anomalies": anomalies})
}
