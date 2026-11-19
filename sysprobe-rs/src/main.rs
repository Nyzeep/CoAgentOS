//! sysprobe 的命令行入口。
//!
//! 只做三件事：解析参数、分派到具体探针、把结果打印成一行 JSON。
//! 采集和判断都在子模块里，这里不写业务逻辑。
//!
//! Python 侧依赖两条约定：
//! - stdout 只输出一个 JSON 对象，不夹杂日志；
//! - 参数不合法时由 clap 报错并以非 0 退出。

use clap::{Parser, Subcommand};

mod brief;
mod disk;
mod guard;

// 顶层参数结构。
//
// #[derive(Parser)] 在编译期生成整套解析代码：读 std::env::args、
// 生成 --help/--version、参数写错时报错。我们只声明"有哪些参数"。
#[derive(Parser)]
#[command(name = "sysprobe", version, about = "只读探针")]
struct Cli {
    // 程序只有一个子命令，具体是哪个由 Cmd 决定
    #[command(subcommand)]
    cmd: Cmd,
}

// 支持的子命令。枚举在这里表示"二选一"：
// 一次调用只能是 disk 或 guard，不可能同时。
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
    /// 给一条 shell 命令做风险分级
    Guard {
        /// 要检查的命令
        #[arg(long)]
        cmd: String,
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
        Cmd::Disk { target } => disk::probe(target.as_deref()),
        // &cmd 是 &String，check 需要 &str，Rust 会自动做 deref 转换。
        Cmd::Guard { cmd } => guard::check(&cmd),
    };

    // 约定：stdout 只输出一个 JSON，Python 侧直接 json.loads。
    // out 是 serde_json::Value，序列化不会失败，所以 unwrap 是安全的。
    println!("{}", serde_json::to_string(&out).unwrap());
}
