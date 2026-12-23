//! sysprobe 的命令行入口。
//!
//! 只负责解析参数、分派 brief/disk/guard/resource/net/log/record 探针，并打印一行 JSON。
//! 采集和阈值判断都在子模块里；探针失败时只把原因写到 stderr。
//!
//! Python 侧依赖两条约定：
//! - stdout 只输出一个 JSON 对象，不夹杂日志；
//! - 参数不合法时由 clap 报错并以非 0 退出。

use clap::{Parser, Subcommand};

mod brief;
mod command;
mod disk;
mod guard;
mod log;
mod net;
mod resource;
mod record;
mod timefmt;

// 顶层参数结构。
//
// #[derive(Parser)] 在编译期生成整套解析代码：读 std::env::args
// 生成 --help/--version、参数写错时报错。我们只声明"有哪些参数"。
#[derive(Parser)]
#[command(name = "sysprobe", version, about = "只读探针")]
struct Cli {
    // 程序只有一个子命令，具体是哪个由 Cmd 决定
    #[command(subcommand)]
    cmd: Cmd,
}

// 支持的子命令。枚举表示一次调用选择其中一个分支，不会同时执行多个探针。
#[derive(Subcommand)]
enum Cmd {
    /// 主机概况（Planner 的输入，约 200 token）
    Brief,
    /// 挂载点的空间与 inode 使用率
    Disk {
        /// 细节模式的目标，如 disk:/var
        #[arg(long)]
        target: Option<String>,
    },
    /// CPU、内存、进程与服务重启
    Resource {
        /// 细节模式的目标，如 proc:4242
        #[arg(long)]
        target: Option<String>,
    },
    /// TCP 监听端口与连接状态
    Net {
        /// 细节模式的目标，如 port:8080
        #[arg(long)]
        target: Option<String>,
    },
    /// 按错误模板聚合日志
    Log {
        /// 日志时间范围，如 2h、30m 或 RFC3339 时间
        #[arg(long, default_value = "2h")]
        since: String,
        /// 细节模式的目标，如 log:t1
        #[arg(long)]
        target: Option<String>,
    },
    /// 采集探针结果并生成可回放 fixture
    Record {
        /// fixture 输出目录
        #[arg(long)]
        dir: String,
        /// 日志采集时间范围
        #[arg(long, default_value = "2h")]
        since: String,
    },
    /// 给一条或多条 shell 命令做风险分级
    Guard {
        /// 要检查的单条命令（与 --batch 互斥）
        #[arg(long, conflicts_with = "batch")]
        cmd: Option<String>,
        /// 从 stdin 批量读取命令（JSON 数组或每行一个 JSON 字符串），输出 JSON 数组
        #[arg(long, conflicts_with = "cmd")]
        batch: bool,
    },
}

fn main() {
    // parse() 读命令行：遇到 --help 直接打印并正常退出，
    // 参数不合法时报错并退出，只有一切正常才返回填好的 Cli。
    let cli = Cli::parse();

    // match 必须覆盖所有分支，漏一个编译器就报错。
    // 以后加子命令时，编译器会强制在这里补上处理逻辑。
    let out = match cli.cmd {
        // brief 没有参数：概况是固定的几样，不需要 --target 之类的选项。
        Cmd::Brief => brief::probe(),
        // as_deref() 把 Option<String> 借成 Option<&str>：
        // probe 只读参数，不需要拿走 String 的所有权。
        Cmd::Disk { target } => match disk::probe(target.as_deref()) {
            Ok(value) => value,
            Err(reason) => report_probe_error(reason),
        },
        // --batch 与 --cmd 互斥；手动检查缺失参数，避免 clap 4 SetTrue 默认值掩盖 required_unless_present。
        Cmd::Guard { cmd, batch } => {
            if batch {
                match guard::check_batch_stdin() {
                    Ok(value) => value,
                    Err(reason) => report_probe_error(reason),
                }
            } else if let Some(cmd) = cmd {
                guard::check(&cmd)
            } else {
                report_probe_error("guard 需要指定 --cmd <命令> 或 --batch".to_string())
            }
        }
        Cmd::Resource { target } => match resource::probe(target.as_deref()) {
            Ok(value) => value,
            Err(reason) => report_probe_error(reason),
        },
        Cmd::Net { target } => match net::probe(target.as_deref()) {
            Ok(value) => value,
            Err(reason) => report_probe_error(reason),
        },
        Cmd::Log { since, target } => match log::probe(&since, target.as_deref()) {
            Ok(value) => value,
            Err(reason) => report_probe_error(reason),
        },
        Cmd::Record { dir, since } => match record::probe(&dir, &since) {
            Ok(value) => value,
            Err(reason) => report_probe_error(reason),
        },
    };

    // 约定：stdout 只输出一个 JSON，Python 侧直接 json.loads。
    // out 是 serde_json::Value，序列化不会失败，所以 unwrap 是安全的。
    println!("{}", serde_json::to_string(&out).unwrap());
}

/// 将探针失败原因写到 stderr 后以非零退出。
///
/// `reason` 是探针返回的可读错误文本；该函数不返回 JSON，保证失败时 stdout
/// 完全为空，供 Python 客户端依据退出码判定失败。
fn report_probe_error(reason: String) -> ! {
    eprintln!("{reason}");
    std::process::exit(1);
}
