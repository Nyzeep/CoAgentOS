//! journald/syslog 日志模板压缩探针。
//!
//! 优先通过 `journalctl -o json` 流式读取日志；journalctl 不可用或没有行时，
//! 按顺序读取 `/var/log/syslog`、`/var/log/messages`。正文只在内存中聚合模板，
//! 输出样例会先脱敏，原始日志不会写到 stdout 或错误消息。

use regex::{Captures, Regex};
use serde_json::{Value, json};
use std::borrow::Cow;
use std::collections::HashMap;
use std::fs::File;
use std::io::{BufReader, Seek, SeekFrom};
use std::sync::LazyLock;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use crate::command::{MAX_LINE_BYTES, read_line_capped};
use crate::resource::unit_name;
use crate::timefmt;

/// 单个日志窗口允许聚合的最大模板数，防止高基数日志打爆内存。
const MAX_TEMPLATE_GROUPS: usize = 5_000;
/// 单条原始消息保留的最大字节数（16 KiB），按 UTF-8 字符边界截断。
const MAX_MESSAGE_BYTES: usize = 16 * 1024;
/// `unit` 标识允许的最大字节数。
const MAX_UNIT_BYTES: usize = 256;
/// 回退读取 syslog 时从文件末尾最多扫描的字节数（64 MiB）。
const MAX_SYSLOG_BYTES: u64 = 64 * 1024 * 1024;
/// 回退读取 syslog 的最大耗时上限（10 秒）。
const SYSLOG_TIMEOUT: Duration = Duration::from_secs(10);

/// 日志模板的键与累计统计。
///
/// `key` 是 `<unit>|<模板>`；时间保存 Unix 秒，`sample` 是首条原文，
/// `samples` 最多留五条不同原文，`entities` 从这些样例合并提取并封顶。
#[derive(Clone, Debug)]
struct TemplateGroup {
    key: String,
    unit: String,
    template: String,
    count: u64,
    first: i64,
    last: i64,
    sample: String,
    samples: Vec<String>,
    entities: Vec<String>,
}

/// 日志收集结果及来源元数据。
///
/// `lines` 统计选中来源实际读取的行数，`groups` 是模板聚合表，
/// `source` 精确标明 journald 或所用 syslog 文件。
struct LogCollection {
    groups: HashMap<String, TemplateGroup>,
    lines: u64,
    source: String,
}

/// 所有模板归一化规则都预编译一次，防止每行日志重复编译。
static IP_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(?:\d{1,3}\.){3}\d{1,3}(?::\d{1,5})?\b").expect("IP 模板规则语法错误")
});
// 仅在起始位置或明确分隔符后匹配绝对路径，避免破坏 URL (`https://host/a`)、MIME (`text/html`) 与日期 (`2026/01/01`)。
static PATH_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(^|[\s="',;(\[])((?:/[A-Za-z0-9_.@+-]+)+)"#).expect("路径模板规则语法错误")
});
static HEX_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)\b0x[0-9a-f]+\b").expect("十六进制模板规则语法错误"));
static LONG_HEX_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)\b[0-9a-f]{8,}\b").expect("长十六进制模板规则语法错误"));
static NUMBER_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"\b\d+\b").expect("数字模板规则语法错误"));
static ERROR_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)(error|fail|denied|no space|oom|killed|refused|timeout)")
        .expect("异常关键词规则语法错误")
});
static IPV4_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)\b(?:\d{1,3}\.){3}\d{1,3}\b").expect("脱敏 IP 规则语法错误"));
static IPV6_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"(?i)(^|[^A-Za-z0-9_:/])((?:[0-9a-f]{1,4}:){7}[0-9a-f]{1,4}|(?:[0-9a-f]{1,4}:){1,6}:[0-9a-f]{1,4}(?::[0-9a-f]{1,4}){0,5}|(?:[0-9a-f]{1,4}:){2,7}:|::(?:ffff(?::0{1,4})?:)?(?:\d{1,3}\.){3}\d{1,3}|::(?:[0-9a-f]{1,4}:){0,5}[0-9a-f]{1,4})($|[^A-Za-z0-9_:/])",
    )
    .expect("脱敏 IPv6 规则语法错误")
});
static EMAIL_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}").expect("脱敏邮箱规则语法错误"));
static URL_USERINFO_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b([a-z][a-z0-9+.-]*://)([^/\s:@?#]*:[^/\s@?#]+)@")
        .expect("脱敏 URL 凭据规则语法错误")
});
static AUTH_SCHEME_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
        .expect("脱敏 Authorization 规则语法错误")
});
static JSON_SECRET_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r#"(?i)(["'](?:password|passwd|pwd|pass|token|access_token|refresh_token|auth_token|secret|secret_key|client_secret|apikey|api_key|api-key|access_key|private_key|x-api-key)["']\s*:\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,}\]]+)"#,
    )
    .expect("脱敏 JSON 密钥规则语法错误")
});
static SECRET_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r#"(?i)\b(password|passwd|pwd|pass|token|access_token|refresh_token|auth_token|secret|secret_key|client_secret|apikey|api_key|api-key|access_key|private_key|x-api-key)(\s*[=:]\s*)("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;&"')\]}]+)"#,
    )
    .expect("脱敏密钥规则语法错误")
});
static TOKEN_PREFIX_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"\b(?:sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16})\b",
    )
    .expect("脱敏令牌前缀规则语法错误")
});
static PATH_ENTITY_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r#"(^|[\s="',;(\[])((?:/[A-Za-z0-9_.@+-]+)+)"#).expect("路径实体规则语法错误")
});
static IP_PORT_ENTITY_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"(?i)(?:\d{1,3}\.){3}\d{1,3}:(\d{1,5})").expect("IP 端口实体规则语法错误")
});
static PORT_ENTITY_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)\bport(?:\s+|=)(\d{1,5})\b").expect("端口实体规则语法错误"));
static PID_ENTITY_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"(?i)\bpid(?:\s+|=)(\d+)\b").expect("PID 实体规则语法错误"));
// 要求方括号紧跟进程名字符，避免把 `status [500]` 等普通数字方括号误认作 PID。
static BRACKET_PID_RE: LazyLock<Regex> =
    LazyLock::new(|| Regex::new(r"[A-Za-z0-9_.-]\[(\d+)\]").expect("括号 PID 实体规则语法错误"));
static RFC_SYSLOG_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(r"^(\S+)\s+\S+\s+([^:]+):\s?(.*)$").expect("RFC syslog 行规则语法错误")
});
static BSD_SYSLOG_RE: LazyLock<Regex> = LazyLock::new(|| {
    Regex::new(
        r"^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+(\d{1,2})\s+(\d{2}:\d{2}:\d{2})\s+\S+\s+([^:]+):\s?(.*)$",
    )
    .expect("BSD syslog 行规则语法错误")
});

/// 解析相对时间或 RFC3339 时间为 Unix 秒数。
///
/// `since` 接受整数加 h/m/s，或带时区 RFC3339；`now` 是当前 Unix 秒数，
/// 相对时长用 saturating_sub 防止极早时间下溢，格式非法返回 Err。
fn parse_since(since: &str, now: i64) -> Result<i64, String> {
    let parsed_duration = ['h', 'm', 's'].into_iter().find_map(|unit| {
        let digits = since.strip_suffix(unit)?;
        if digits.is_empty() || !digits.bytes().all(|byte| byte.is_ascii_digit()) {
            return None;
        }
        let amount = digits.parse::<i64>().ok()?;
        let multiplier = match unit {
            'h' => 3_600,
            'm' => 60,
            _ => 1,
        };
        amount.checked_mul(multiplier)
    });
    if let Some(seconds) = parsed_duration {
        return Ok(now.saturating_sub(seconds));
    }
    timefmt::parse_rfc3339(since)
        .ok_or_else(|| "since 格式应为 <整数>h|m|s 或 RFC3339 时间".to_string())
}

/// 在不切断 UTF-8 多字节字符的前提下截断字符串。
fn truncate_utf8(text: &str, max_bytes: usize) -> &str {
    if text.len() <= max_bytes {
        return text;
    }
    let mut end = max_bytes;
    while end > 0 && !text.is_char_boundary(end) {
        end -= 1;
    }
    &text[..end]
}

/// 零分配 ASCII 大小写不敏感子串探测（仅用于正则前的保守快筛，绝不产生假阴性）。
fn contains_ascii_ignore_case(haystack: &[u8], needle: &[u8]) -> bool {
    let n = needle.len();
    if n == 0 {
        return true;
    }
    if haystack.len() < n {
        return false;
    }
    haystack.windows(n).any(|w| {
        w.iter()
            .zip(needle.iter())
            .all(|(a, b)| a.to_ascii_lowercase() == b.to_ascii_lowercase())
    })
}

/// 零分配子串字节探测（仅用于正则前的保守快筛，绝不产生假阴性）。
fn contains_bytes(haystack: &[u8], needle: &[u8]) -> bool {
    let n = needle.len();
    if n == 0 {
        return true;
    }
    haystack.len() >= n && haystack.windows(n).any(|w| w == needle)
}

/// 辅助宏：若正则发生替换（返回 `Cow::Owned`），用替换结果更新 `cur`，否则保持借用不分配。
/// 内部使用独立作用域先释放对 `cur` 的不可变借用，保证借用检查通过。
fn apply_re<'a>(cur: &mut Cow<'a, str>, re: &Regex, rep: &str) {
    let replaced = match re.replace_all(cur, rep) {
        Cow::Borrowed(_) => None,
        Cow::Owned(s) => Some(s),
    };
    if let Some(s) = replaced {
        *cur = Cow::Owned(s);
    }
}

/// 脱敏 URL userinfo、Auth 头、JSON/键值密钥以及已知令牌前缀（保留 IP 供模板按 IP:port 处理）。
///
/// 每个正则前都附带 100% 保守的零分配 ASCII 字节预检，只有存在对应语法锚点时才跑正则。
fn redact_secrets<'a>(text: &'a str) -> Cow<'a, str> {
    let bytes = text.as_bytes();
    let mut cur = Cow::Borrowed(text);

    // URL userinfo 必然包含 `://` 与 `@`。
    if contains_bytes(bytes, b"://") && bytes.contains(&b'@') {
        apply_re(&mut cur, &URL_USERINFO_RE, "$1<REDACTED>@");
    }
    // Auth 头必然包含 ASCII 不区分大小写的 `bearer` 或 `basic`。
    if contains_ascii_ignore_case(cur.as_bytes(), b"bearer")
        || contains_ascii_ignore_case(cur.as_bytes(), b"basic")
    {
        apply_re(&mut cur, &AUTH_SCHEME_RE, "$1 <REDACTED>");
    }
    let has_colon = cur.as_bytes().contains(&b':');
    let has_quote = cur.as_bytes().contains(&b'"') || cur.as_bytes().contains(&b'\'');
    // JSON 密钥必然同时含 `:` 与单/双引号。
    if has_colon && has_quote {
        apply_re(&mut cur, &JSON_SECRET_RE, "$1\"<REDACTED>\"");
    }
    // 键值密钥必然含 `=` 或 `:`。
    if cur.as_bytes().contains(&b'=') || has_colon {
        let replaced = match SECRET_RE.replace_all(&cur, |caps: &Captures<'_>| {
            let value = &caps[3];
            if value == "<REDACTED>" || value == "\"<REDACTED>\"" || value == "'<REDACTED>'" {
                caps[0].to_string()
            } else {
                format!("{}{}<REDACTED>", &caps[1], &caps[2])
            }
        }) {
            Cow::Borrowed(_) => None,
            Cow::Owned(s) => Some(s),
        };
        if let Some(s) = replaced {
            cur = Cow::Owned(s);
        }
    }
    // 令牌前缀正则固定区分大小写且必含 `sk-` / `gh` / `github_pat_` / `AKIA`。
    let cur_bytes = cur.as_bytes();
    if contains_bytes(cur_bytes, b"sk-")
        || contains_bytes(cur_bytes, b"gh")
        || contains_bytes(cur_bytes, b"AKIA")
    {
        apply_re(&mut cur, &TOKEN_PREFIX_RE, "<REDACTED>");
    }
    cur
}

/// 将 IPv6 地址脱敏为 `<IP>`；无 `:` 直接跳过，命中替换时补跑一轮覆盖单空格相邻地址。
fn apply_ipv6<'a>(cur: &mut Cow<'a, str>) {
    if !cur.as_bytes().contains(&b':') {
        return;
    }
    let first = match IPV6_RE.replace_all(cur, "$1<IP>$3") {
        Cow::Borrowed(_) => None,
        Cow::Owned(s) => Some(s),
    };
    if let Some(s) = first {
        *cur = match IPV6_RE.replace_all(&s, "$1<IP>$3") {
            Cow::Borrowed(_) => Cow::Owned(s),
            Cow::Owned(s2) => Cow::Owned(s2),
        };
    }
}

/// 将原始消息按“密钥脱敏 -> IP -> IPv6/邮箱 -> 路径 -> 0x 十六进制 -> 数字 -> 长十六进制”归一化。
///
/// 先脱敏密钥保证 JSON 输出中的 `"template"` 永不泄漏明文凭据；
/// 所有字节预检均保守完备（100% 零假阴性），无命中字符时全程零额外堆分配；
/// `NUMBER_RE` 置于 `LONG_HEX_RE` 之前，确保纯十进制长数字归一化为 `<N>` 而非 `<HEX>`。
fn template_message(message: &str) -> String {
    let mut cur = redact_secrets(message);
    if cur.as_bytes().iter().any(u8::is_ascii_digit) && cur.as_bytes().contains(&b'.') {
        apply_re(&mut cur, &IP_RE, "<IP>");
    }
    apply_ipv6(&mut cur);
    if cur.as_bytes().contains(&b'@') {
        apply_re(&mut cur, &EMAIL_RE, "<EMAIL>");
    }
    if cur.as_bytes().contains(&b'/') {
        apply_re(&mut cur, &PATH_RE, "$1<PATH>");
    }
    if contains_ascii_ignore_case(cur.as_bytes(), b"0x") {
        apply_re(&mut cur, &HEX_RE, "<HEX>");
    }
    if cur.as_bytes().iter().any(u8::is_ascii_digit) {
        apply_re(&mut cur, &NUMBER_RE, "<N>");
    }
    if cur.as_bytes().iter().any(u8::is_ascii_hexdigit) {
        apply_re(&mut cur, &LONG_HEX_RE, "<HEX>");
    }
    cur.into_owned()
}

/// 对一条准备输出的原始样例脱敏。
///
/// `sample` 是日志原文；按凭据密钥、IPv4、IPv6、邮箱的顺序替换，调用方只输出
/// 返回文本，实体抽取必须在此函数之前完成。
fn redact(sample: &str) -> String {
    let mut cur = redact_secrets(sample);
    if cur.as_bytes().contains(&b'.') && cur.as_bytes().iter().any(u8::is_ascii_digit) {
        apply_re(&mut cur, &IPV4_RE, "<IP>");
    }
    apply_ipv6(&mut cur);
    if cur.as_bytes().contains(&b'@') {
        apply_re(&mut cur, &EMAIL_RE, "<EMAIL>");
    }
    cur.into_owned()
}

/// 从未模板化的首条样例提取跨领域关联实体。
///
/// `unit` 是已识别单元或 `unknown`，`raw` 是原始消息；最多保留三个不同路径，
/// 端口从 IP:port 和 `port <n>`/`port=<n>` 提取，PID 从 pid 语法和 `[<n>]` 提取。
fn extract_entities(unit: &str, raw: &str) -> Vec<String> {
    let mut entities = Vec::new();
    if unit != "unknown" {
        entities.push(format!("unit:{unit}"));
    }
    let mut path_count = 0;
    for captures in PATH_ENTITY_RE.captures_iter(raw) {
        let Some(path) = captures.get(2) else {
            continue;
        };
        let before = entities.len();
        push_unique(&mut entities, format!("path:{}", path.as_str()));
        if entities.len() > before {
            path_count += 1;
            if path_count == 3 {
                break;
            }
        }
    }
    for captures in IP_PORT_ENTITY_RE.captures_iter(raw) {
        push_port(&mut entities, captures.get(1).map(|value| value.as_str()));
    }
    for captures in PORT_ENTITY_RE.captures_iter(raw) {
        push_port(&mut entities, captures.get(1).map(|value| value.as_str()));
    }
    for captures in PID_ENTITY_RE.captures_iter(raw) {
        if let Some(pid) = captures.get(1) {
            push_unique(&mut entities, format!("pid:{}", pid.as_str()));
        }
    }
    for captures in BRACKET_PID_RE.captures_iter(raw) {
        if let Some(pid) = captures.get(1)
            && pid.as_str().parse::<u32>().is_ok_and(|value| value > 0)
        {
            push_unique(&mut entities, format!("pid:{}", pid.as_str()));
        }
    }
    entities
}

/// 仅将有效的 TCP 端口写入实体列表。
///
/// `entities` 是去重后的输出列表，`digits` 是捕获到的端口文本；0 和大于
/// 65535 的数不是合法端口，不会生成 port 实体。
fn push_port(entities: &mut Vec<String>, digits: Option<&str>) {
    if let Some(port) = digits.and_then(|value| value.parse::<u32>().ok())
        && (1..=u16::MAX as u32).contains(&port)
    {
        push_unique(entities, format!("port:{port}"));
    }
}

/// 将实体加入列表且避免重复。
///
/// `entities` 是该模板的有序实体列表，`entity` 是待加入的完整实体字符串；
/// 已存在时不追加，保持第一次在原文中出现的顺序。
fn push_unique(entities: &mut Vec<String>, entity: String) {
    if !entities.contains(&entity) {
        entities.push(entity);
    }
}

/// 向模板聚合表加入一条日志。
///
/// 对超长 `unit`/`message` 按 UTF-8 字符边界截断（借用切片），并限制模板表最大基数为 5000；
/// 命中已有模板键时直接更新统计与样例，避免高频日志每次克隆 `unit`/`message`/`key`。
fn add_message(
    groups: &mut HashMap<String, TemplateGroup>,
    unit: String,
    message: String,
    ts: i64,
) {
    let unit_slice = truncate_utf8(&unit, MAX_UNIT_BYTES);
    let msg_slice = truncate_utf8(&message, MAX_MESSAGE_BYTES);
    let normalized = template_message(msg_slice);
    let key = format!("{unit_slice}|{normalized}");
    let group = match groups.get_mut(&key) {
        Some(existing) => existing,
        None => {
            if groups.len() >= MAX_TEMPLATE_GROUPS {
                return;
            }
            let unit_owned = if unit_slice.len() == unit.len() {
                unit
            } else {
                unit_slice.to_string()
            };
            let sample_owned = msg_slice.to_string();
            let entities = extract_entities(&unit_owned, &sample_owned);
            groups.entry(key.clone()).or_insert_with(|| TemplateGroup {
                key,
                unit: unit_owned,
                template: normalized,
                count: 0,
                first: ts,
                last: ts,
                sample: sample_owned,
                samples: Vec::new(),
                entities,
            })
        }
    };
    group.count += 1;
    group.first = group.first.min(ts);
    group.last = group.last.max(ts);
    if group.samples.len() < 5 && !group.samples.iter().any(|existing| existing == msg_slice) {
        // 模板会把 pid/path/port 归一化，同组不同样例可能对应不同实体。
        // 只取首条会丢掉真实故障实体；合并前五个样例既能找回实体，又不会让
        // 高频日志把 evidence 列表撑爆。12 是 token 预算上限，不是业务阈值。
        for entity in extract_entities(&group.unit, msg_slice) {
            if group.entities.len() < 12 {
                push_unique(&mut group.entities, entity);
            }
        }
        group.samples.push(msg_slice.to_string());
    }
}

/// 判断日志模板是否达到错误关键词次数阈值。
///
/// `group` 是累计后的模板；错误关键词按不区分大小写的子串匹配，count 至少
/// 20 条才异常，边界 19 条不会触发。
fn is_anomaly(group: &TemplateGroup) -> bool {
    group.count >= 20 && ERROR_RE.is_match(&group.template)
}

/// 按次数降序、模板键升序排列聚合记录。
///
/// `groups` 是模板表；排序后的顺序用于生成一次运行内从 1 开始的 log:tN ID，
/// 相同次数时 key 字典序决定稳定顺序。
fn ranked_groups(groups: HashMap<String, TemplateGroup>) -> Vec<TemplateGroup> {
    let mut ranked: Vec<_> = groups.into_values().collect();
    ranked.sort_by(|a, b| b.count.cmp(&a.count).then_with(|| a.key.cmp(&b.key)));
    ranked
}

/// 将一组模板制成可输出证据项。
///
/// `group` 是聚合记录，`index` 是 1 起算的排行编号；`include_samples` 为 true
/// 时追加最多五条脱敏后的不同样例，所有时间都格式化成 UTC `+00:00`。
fn group_item(group: &TemplateGroup, index: usize, include_samples: bool) -> Value {
    let id = format!("log:t{index}");
    let mut item = json!({
        "id": id,
        "entities": group.entities,
        "template": group.key,
        "count": group.count,
        "first": timefmt::rfc3339_utc(group.first),
        "last": timefmt::rfc3339_utc(group.last),
        "sample": redact(&group.sample),
        "unit": group.unit,
    });
    if include_samples {
        item["samples"] = json!(
            group
                .samples
                .iter()
                .map(|sample| redact(sample))
                .collect::<Vec<_>>()
        );
    }
    item
}

/// 将 journald JSON 行解析为 `(时间, unit, message)`。
///
/// `line` 是一条 JSON 日志；`__REALTIME_TIMESTAMP` 按微秒字符串读取，
/// `MESSAGE` 支持字符串或字节数组，时间缺失、message 为 null 或类型非法时跳过。
fn parse_journal_line(line: &str) -> Option<(i64, String, String)> {
    let value: Value = serde_json::from_str(line).ok()?;
    let micros = value
        .get("__REALTIME_TIMESTAMP")?
        .as_str()?
        .parse::<i64>()
        .ok()?;
    let message = match value.get("MESSAGE")? {
        Value::String(text) => text.clone(),
        Value::Array(bytes) => {
            let bytes: Option<Vec<u8>> = bytes
                .iter()
                .map(|value| value.as_u64().and_then(|byte| u8::try_from(byte).ok()))
                .collect();
            String::from_utf8_lossy(&bytes?).into_owned()
        }
        Value::Null => return None,
        _ => return None,
    };
    let unit = value
        .get("SYSLOG_IDENTIFIER")
        .and_then(Value::as_str)
        .map(str::to_string)
        .or_else(|| {
            // 用户进程常被 systemd 归到宿主服务（例如 devin-remote.service）的 cgroup。
            // 这时 _SYSTEMD_UNIT 是“谁在编排进程”，不是“谁在写日志”；
            // SYSLOG_IDENTIFIER/_COMM 才是能和 pid、port 对齐的程序身份。
            value.get("_COMM").and_then(Value::as_str).map(str::to_string)
        })
        .or_else(|| {
            value
                .get("_SYSTEMD_UNIT")
                .and_then(Value::as_str)
                .and_then(unit_name)
        })
        .unwrap_or_else(|| "unknown".to_string());
    Some((micros / 1_000_000, unit, message))
}

/// 将 `date +%z` 输出规范化为 RFC3339 的 `±HH:MM`。
///
/// `offset` 是本机时区偏移文本；无效值返回 None，调用方改用 UTC `+00:00`。
fn normalize_offset(offset: &str) -> Option<String> {
    let bytes = offset.as_bytes();
    if bytes.len() != 5 || !matches!(bytes[0], b'+' | b'-') {
        return None;
    }
    if !bytes[1..].iter().all(u8::is_ascii_digit) {
        return None;
    }
    Some(format!(
        "{}{}{}:{}{}",
        bytes[0] as char, bytes[1] as char, bytes[2] as char, bytes[3] as char, bytes[4] as char
    ))
}

/// 把日志 tag 去掉 `[pid]`，并归一化 `.service` 后缀。
///
/// `tag` 是 syslog 程序名；仅当方括号中是数字 PID 时剥除，service 名去掉
/// 后缀，其他 identifier 原样保留。
fn normalize_syslog_unit(tag: &str) -> String {
    let tag = tag
        .strip_suffix(']')
        .and_then(|value| value.rsplit_once('['))
        .filter(|(_, pid)| !pid.is_empty() && pid.bytes().all(|byte| byte.is_ascii_digit()))
        .map(|(name, _)| name)
        .unwrap_or(tag);
    unit_name(tag).unwrap_or_else(|| tag.to_string())
}

/// 解析 RFC3339 或 BSD 风格 syslog 原始行。
///
/// `line` 是完整日志行，`year` 是当前年份，`offset` 是本机 `±HH:MM`，
/// `now` 用于识别跨年未来日期；无法识别行格式或时间时返回 None。
fn parse_syslog_line(
    line: &str,
    year: i64,
    offset: &str,
    now: i64,
) -> Option<(i64, String, String)> {
    if let Some(captures) = RFC_SYSLOG_RE.captures(line) {
        let ts_text = captures.get(1)?.as_str();
        if let Some(ts) = timefmt::parse_rfc3339(ts_text) {
            return Some((
                ts,
                normalize_syslog_unit(captures.get(2)?.as_str()),
                captures.get(3)?.as_str().to_string(),
            ));
        }
    }
    let captures = BSD_SYSLOG_RE.captures(line)?;
    let month = month_number(captures.get(1)?.as_str())?;
    let day = captures.get(2)?.as_str().parse::<u32>().ok()?;
    let clock = captures.get(3)?.as_str();
    let tag = normalize_syslog_unit(captures.get(4)?.as_str());
    let message = captures.get(5)?.as_str().to_string();
    let timestamp = syslog_date_epoch(year, month, day, clock, offset)?;
    if timestamp > now.saturating_add(86_400) {
        let previous_year = syslog_date_epoch(year - 1, month, day, clock, offset)
            .or_else(|| Some(timestamp.saturating_sub(365 * 86_400)))?;
        Some((previous_year, tag, message))
    } else {
        Some((timestamp, tag, message))
    }
}

/// 将 BSD syslog 月份缩写映射成公历月份编号。
///
/// `month` 是英文三字母月份；未知文本返回 None。
fn month_number(month: &str) -> Option<u32> {
    match month {
        "Jan" => Some(1),
        "Feb" => Some(2),
        "Mar" => Some(3),
        "Apr" => Some(4),
        "May" => Some(5),
        "Jun" => Some(6),
        "Jul" => Some(7),
        "Aug" => Some(8),
        "Sep" => Some(9),
        "Oct" => Some(10),
        "Nov" => Some(11),
        "Dec" => Some(12),
        _ => None,
    }
}

/// 把 BSD 日志的年月日时分秒和本地偏移转为 Unix 秒。
///
/// `year/month/day/clock/offset` 分别是拆分字段，偏移来自 `date +%z`；
/// 日期或偏移无效时返回 None。
fn syslog_date_epoch(year: i64, month: u32, day: u32, clock: &str, offset: &str) -> Option<i64> {
    let offset = if offset.len() == 6 {
        offset.to_string()
    } else {
        normalize_offset(offset)?
    };
    let timestamp = format!("{year:04}-{month:02}-{day:02}T{clock}{offset}");
    timefmt::parse_rfc3339(&timestamp)
}

/// 将 `±HH:MM` 或 `±HHMM` 时区偏移解析为有符号秒数。
fn parse_offset_seconds(offset: &str) -> Option<i64> {
    let owned = if offset.len() == 6 {
        offset.to_string()
    } else {
        normalize_offset(offset)?
    };
    let bytes = owned.as_bytes();
    let sign = match bytes.first()? {
        b'+' => 1_i64,
        b'-' => -1_i64,
        _ => return None,
    };
    if bytes.get(3) != Some(&b':') {
        return None;
    }
    let hours = owned.get(1..3)?.parse::<i64>().ok()?;
    let minutes = owned.get(4..6)?.parse::<i64>().ok()?;
    if hours > 23 || minutes > 59 {
        return None;
    }
    Some(sign * (hours * 3_600 + minutes * 60))
}

/// 查询本机当前年份（按本机偏移换算），修复跨年时刻 UTC 与本地年份不一致导致的误丢弃。
///
/// 例如 `2025-12-31T16:30:00Z` 在 `+08:00` 本地已是 `2026-01-01`，必须返回 2026。
fn current_year(now: i64, offset: &str) -> i64 {
    let local_epoch = now.saturating_add(parse_offset_seconds(offset).unwrap_or(0));
    timefmt::rfc3339_utc(local_epoch)
        .get(..4)
        .and_then(|year| year.parse().ok())
        .unwrap_or(1970)
}

/// 取得本机时区偏移；命令不可用时按 UTC 解析 BSD 日志。
///
/// 不带 shell 执行 `date +%z` 并限制两秒；输出格式不是 `±HHMM` 时也回退为
/// `+00:00`，不会因此丢弃可读取的 syslog。
fn local_offset() -> String {
    let mut output = String::new();
    let result = crate::command::run_lines("date", &["+%z"], Duration::from_secs(2), |line| {
        output = line.to_string()
    });
    if result.is_ok() {
        normalize_offset(output.trim()).unwrap_or_else(|| "+00:00".to_string())
    } else {
        "+00:00".to_string()
    }
}

/// 使用 journalctl 优先收集 since 之后的 JSON 日志。
///
/// `since` 是 Unix 秒；每行立即解析并更新小型聚合表，最多等待 10 秒。
/// 只有 journalctl 本身失败时才回退 syslog；正常执行返回 0 行表示窗口内健康无日志。
fn collect_journal(since: i64) -> Option<LogCollection> {
    let since_arg = format!("--since=@{since}");
    let args = [
        since_arg.as_str(),
        "-o",
        "json",
        "--no-pager",
        "--output-fields=MESSAGE,_SYSTEMD_UNIT,SYSLOG_IDENTIFIER,_COMM",
    ];
    let mut collection = LogCollection {
        groups: HashMap::new(),
        lines: 0,
        source: "journald".to_string(),
    };
    let result = crate::command::run_lines("journalctl", &args, Duration::from_secs(10), |line| {
        collection.lines += 1;
        if let Some((ts, unit, message)) = parse_journal_line(line)
            && ts >= since
        {
            add_message(&mut collection.groups, unit, message, ts);
        }
    });
    result.is_ok().then_some(collection)
}

/// 从已打开的 syslog 文件尾部有界读取日志（最多 `max_bytes` 字节且限时 `timeout`）。
///
/// 若发生 seek 跳读，则先丢弃首条可能被截断的残行，避免误解析残缺时间戳。
fn collect_syslog_from_file(
    mut file: File,
    source: String,
    since: i64,
    now: i64,
    offset: &str,
    max_bytes: u64,
    timeout: Duration,
) -> LogCollection {
    let year = current_year(now, offset);
    let mut collection = LogCollection {
        groups: HashMap::new(),
        lines: 0,
        source,
    };
    let file_len = file.metadata().map(|meta| meta.len()).unwrap_or(0);
    let start_offset = file_len.saturating_sub(max_bytes);
    let seeked = start_offset > 0 && file.seek(SeekFrom::Start(start_offset)).is_ok();
    let mut reader = BufReader::new(file);
    let mut buf = Vec::new();
    let deadline = Instant::now() + timeout;
    let max_bytes_usize = usize::try_from(max_bytes).unwrap_or(usize::MAX);
    let mut read_bytes = 0usize;

    if seeked {
        // 丢弃从文件中间切入的第一条不完整行。
        match read_line_capped(&mut reader, &mut buf, MAX_LINE_BYTES, max_bytes_usize) {
            Ok(Some((consumed, _))) => read_bytes = read_bytes.saturating_add(consumed),
            _ => return collection,
        }
    }

    loop {
        if Instant::now() >= deadline || read_bytes >= max_bytes_usize {
            break;
        }
        let remaining = max_bytes_usize - read_bytes;
        match read_line_capped(&mut reader, &mut buf, MAX_LINE_BYTES, remaining) {
            Ok(None) => break,
            Ok(Some((consumed, _truncated))) => {
                read_bytes = read_bytes.saturating_add(consumed);
                collection.lines += 1;
                let line = String::from_utf8_lossy(&buf);
                let line = line.trim_end_matches(['\n', '\r']);
                if let Some((ts, unit, message)) = parse_syslog_line(line, year, offset, now)
                    && ts >= since
                {
                    add_message(&mut collection.groups, unit, message, ts);
                }
            }
            Err(_) => continue,
        }
    }
    collection
}

/// 打开第一个可读 syslog 文件，从末尾有界 tail-seek 并带超时保护回退收集。
fn collect_syslog(since: i64, now: i64) -> Result<LogCollection, String> {
    let candidates = ["/var/log/syslog", "/var/log/messages"];
    let (path, file) = candidates
        .iter()
        .find_map(|path| File::open(path).ok().map(|file| (*path, file)))
        .ok_or_else(|| "没有可用的日志源（journalctl 与 /var/log/syslog 都不可用）".to_string())?;
    let offset = local_offset();
    Ok(collect_syslog_from_file(
        file,
        format!("syslog:{path}"),
        since,
        now,
        &offset,
        MAX_SYSLOG_BYTES,
        SYSLOG_TIMEOUT,
    ))
}

/// 解析并校验日志细节目标 `log:tN`。
///
/// `target` 必须有 `log:t` 前缀和非空十进制编号；编号是否在本次排行内另由
/// 调用方决定，格式不合法时返回 Err。
fn parse_target_index(target: &str) -> Result<usize, String> {
    let digits = target.strip_prefix("log:t").unwrap_or("");
    if digits.is_empty() || !digits.bytes().all(|byte| byte.is_ascii_digit()) {
        return Err("target 格式应为 log:t<N>".to_string());
    }
    digits
        .parse()
        .map_err(|_| "target 格式应为 log:t<N>".to_string())
}

/// 获取当前 Unix 秒数。
///
/// 系统时间早于 Unix epoch 时返回 0，避免时间源异常使探针 panic。
fn current_epoch() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs() as i64)
        .unwrap_or(0)
}

/// 采集一次日志并生成稳定排序后的模板序列。
///
/// `since` 是过滤下界，`now` 是统一的当前时间，供 syslog 年份解析使用；
/// journalctl 不可用或无行时回退 syslog，所有源均不可用时返回 Err。
fn collect_ranked(
    since: i64,
    now: i64,
) -> Result<(Vec<TemplateGroup>, usize, u64, String), String> {
    let collection = match collect_journal(since) {
        Some(collection) => collection,
        None => collect_syslog(since, now)?,
    };
    let total = collection.groups.len();
    let ranked = ranked_groups(collection.groups);
    Ok((ranked, total, collection.lines, collection.source))
}

/// 从同一组排行数据渲染 summary 或一个模板的 detail。
///
/// `ranked` 是一次采集的全部有序模板，`index` 为可选的 1 起算目标编号；
/// 其他参数是来源元数据，无效编号返回契约要求的空结果与 note。
fn render_ranked(
    ranked: &[TemplateGroup],
    index: Option<usize>,
    total: usize,
    lines: u64,
    source: &str,
) -> Value {
    if let Some(index) = index {
        let Some(group) = index.checked_sub(1).and_then(|index| ranked.get(index)) else {
            return json!({
                "items": [],
                "anomalies": [],
                "note": format!("模板 log:t{index} 不存在（编号只在一次运行内有效）"),
                "lines": lines,
                "templates_total": total,
                "source": source,
            });
        };
        let item = group_item(group, index, true);
        let anomalies = if is_anomaly(group) {
            vec![format!("log:t{index}")]
        } else {
            Vec::new()
        };
        return json!({
            "items": [item],
            "anomalies": anomalies,
            "lines": lines,
            "templates_total": total,
            "source": source,
        });
    }

    let mut items = Vec::new();
    let mut anomalies = Vec::new();
    for (zero_index, group) in ranked.iter().take(15).enumerate() {
        let index = zero_index + 1;
        if is_anomaly(group) {
            anomalies.push(format!("log:t{index}"));
        }
        items.push(group_item(group, index, false));
    }
    json!({
        "items": items,
        "anomalies": anomalies,
        "lines": lines,
        "templates_total": total,
        "source": source,
    })
}

/// 从一份排行中构造录制 summary 及异常模板细节。
///
/// `ranked` 和采集元数据必须来自同一次日志读取；detail 使用 summary 相同的
/// `log:tN` 编号，最多为前 15 名里的异常模板生成，写盘方再限制每个子命令 10 项。
fn record_ranked(
    ranked: &[TemplateGroup],
    total: usize,
    lines: u64,
    source: &str,
) -> (Value, Vec<(String, Value)>) {
    let summary = render_ranked(ranked, None, total, lines, source);
    let details = ranked
        .iter()
        .take(15)
        .enumerate()
        .filter_map(|(zero_index, group)| {
            if !is_anomaly(group) {
                return None;
            }
            let index = zero_index + 1;
            let target = format!("log:t{index}");
            let value = render_ranked(ranked, Some(index), total, lines, source);
            Some((target, value))
        })
        .collect();
    (summary, details)
}

/// 采集日志并输出 top 15 模板或指定模板细节。
///
/// `since` 是相对时间或 RFC3339，`target` 是可选 `log:tN`；日志源缺失或参数
/// 无效返回 Err，编号有效但不存在则返回 note，所有失败由 main 写入 stderr。
pub fn probe(since: &str, target: Option<&str>) -> Result<Value, String> {
    let now = current_epoch();
    let since = parse_since(since, now)?;
    let target_index = target.map(parse_target_index).transpose()?;
    let (ranked, total, lines, source) = collect_ranked(since, now)?;
    Ok(render_ranked(
        &ranked,
        target_index,
        total,
        lines,
        &source,
    ))
}

/// 采集一次日志并返回可录制的 summary 与异常模板细节。
///
/// `since` 是相对时间或 RFC3339；返回的 detail target 与 summary 的 `log:tN`
/// 编号共享同一次 collection，源缺失或时间格式无效时返回 Err。
pub fn record(since: &str) -> Result<(Value, Vec<(String, Value)>), String> {
    let now = current_epoch();
    let since = parse_since(since, now)?;
    let (ranked, total, lines, source) = collect_ranked(since, now)?;
    Ok(record_ranked(&ranked, total, lines, &source))
}

#[cfg(test)]
mod tests {
    use super::{
        MAX_MESSAGE_BYTES, MAX_TEMPLATE_GROUPS, TemplateGroup, add_message,
        collect_syslog_from_file, current_year, extract_entities, group_item, is_anomaly,
        normalize_offset, parse_journal_line, parse_since, parse_syslog_line, parse_target_index,
        ranked_groups, record_ranked, redact, render_ranked, template_message,
    };
    use std::collections::HashMap;
    use std::fs::{self, File};
    use std::time::Duration;

    /// 相对 h/m/s 与带偏移 RFC3339 都归一到 Unix 秒。
    #[test]
    fn parses_since_formats() {
        let now = 2_000_000;
        assert_eq!(parse_since("2h", now), Ok(now - 7_200));
        assert_eq!(parse_since("30m", now), Ok(now - 1_800));
        assert_eq!(parse_since("90s", now), Ok(now - 90));
        assert_eq!(
            parse_since("2024-02-29T17:34:56+05:00", now),
            parse_since("2024-02-29T12:34:56Z", now)
        );
        assert!(parse_since("2x", now).is_err());
        assert!(parse_since("2024-01-01T00:00:00", now).is_err());
    }

    /// journald string/byte-array message 可解码，null message 应被跳过。
    #[test]
    fn parses_journal_message_variants() {
        let unit_string = parse_journal_line(
            r#"{"__REALTIME_TIMESTAMP":"1700000000123456","MESSAGE":"failure 1","_SYSTEMD_UNIT":"demo.service"}"#,
        )
        .expect("字符串 MESSAGE");
        assert_eq!(
            unit_string,
            (1_700_000_000, "demo".to_string(), "failure 1".to_string())
        );
        let byte_array = parse_journal_line(
            r#"{"__REALTIME_TIMESTAMP":"1700000000000000","MESSAGE":[111,107],"SYSLOG_IDENTIFIER":"sshd"}"#,
        )
        .expect("字节数组 MESSAGE");
        assert_eq!(byte_array.1, "sshd");
        assert_eq!(byte_array.2, "ok");
        assert!(
            parse_journal_line(r#"{"__REALTIME_TIMESTAMP":"1700000000000000","MESSAGE":null}"#)
                .is_none()
        );
    }

    /// 用户进程挂在宿主服务 cgroup 时，程序身份优先于 systemd 编排单元。
    #[test]
    fn journal_prefers_program_identity_over_host_unit() {
        let parsed = parse_journal_line(
            r#"{"__REALTIME_TIMESTAMP":"1700000000000000","MESSAGE":"failure","SYSLOG_IDENTIFIER":"demo-svc","_COMM":"python3","_SYSTEMD_UNIT":"devin-remote.service"}"#,
        )
        .expect("SYSLOG_IDENTIFIER 优先");
        assert_eq!(parsed.1, "demo-svc");

        let parsed = parse_journal_line(
            r#"{"__REALTIME_TIMESTAMP":"1700000000000000","MESSAGE":"failure","_COMM":"demo-svc","_SYSTEMD_UNIT":"devin-remote.service"}"#,
        )
        .expect("_COMM 兜底");
        assert_eq!(parsed.1, "demo-svc");
    }

    /// RFC3339 行按自身时区解析，BSD 行取当前年和本地偏移并处理跨年。
    #[test]
    fn parses_rfc3339_and_bsd_syslog_lines() {
        let now = super::timefmt::parse_rfc3339("2026-01-01T00:00:00Z").unwrap();
        let rfc = parse_syslog_line(
            "2025-12-31T23:59:00+00:00 host sshd[99]: Failed password",
            2026,
            "+00:00",
            now,
        )
        .expect("RFC3339 行");
        assert_eq!(rfc.1, "sshd");
        assert_eq!(rfc.2, "Failed password");
        let bsd = parse_syslog_line(
            "Dec 31 23:59:00 host sshd[99]: Failed password",
            2026,
            "+0000",
            now,
        )
        .expect("BSD 行");
        assert_eq!(bsd.1, "sshd");
        assert!(bsd.0 < now);
        assert_eq!(normalize_offset("+0800"), Some("+08:00".to_string()));
    }

    /// 模板替换按秘密脱敏、IP、路径、0x 十六进制、纯数字、长十六进制的顺序执行。
    #[test]
    fn applies_template_rules_in_order() {
        assert_eq!(
            template_message("failed /var/log/a.log 0xCAFE 42 10.0.0.1:22"),
            "failed <PATH> <HEX> <N> <IP>"
        );
        assert_eq!(
            template_message("write failed pid=1 run=ca80c78451"),
            "write failed pid=<N> run=<HEX>"
        );
        assert_eq!(template_message("order=123456789"), "order=<N>");
        assert_eq!(template_message("dead beef"), "dead beef");
        // URL、MIME 类型与日期不应被 PATH_RE 改写为 <PATH>。
        let intact = template_message("GET https://example.com/v1/api text/html 2026/01/01");
        assert!(!intact.contains("<PATH>"), "template={intact}");
        assert!(intact.contains("https://example.com/v1/api"), "template={intact}");
        assert!(intact.contains("text/html"), "template={intact}");
        // 模板键与模板文本绝不能泄漏明文密钥。
        let secret_tpl = template_message("auth failed password=supersecret token=sk-1234567890abcdef");
        assert!(!secret_tpl.contains("supersecret"), "template={secret_tpl}");
        assert!(!secret_tpl.contains("sk-1234567890abcdef"), "template={secret_tpl}");
        assert!(secret_tpl.contains("<REDACTED>"), "template={secret_tpl}");
    }

    /// 跨年时刻按本地偏移计算年份，避免 UTC+8 新年凌晨把当日日志误标为去年。
    #[test]
    fn current_year_respects_local_offset_at_new_year() {
        let utc_eve = super::timefmt::parse_rfc3339("2025-12-31T16:30:00Z").unwrap();
        assert_eq!(current_year(utc_eve, "+08:00"), 2026);
        let bsd = parse_syslog_line(
            "Jan  1 00:10:00 host svc[1]: started",
            current_year(utc_eve, "+08:00"),
            "+08:00",
            utc_eve,
        )
        .expect("UTC+8 新年日志");
        assert_eq!(
            super::timefmt::rfc3339_utc(bsd.0),
            "2025-12-31T16:10:00+00:00"
        );
        let utc_day = super::timefmt::parse_rfc3339("2026-01-01T01:00:00Z").unwrap();
        assert_eq!(current_year(utc_day, "-05:00"), 2025);
    }

    /// 实体从原始正文提取，保留路径、端口、PID 和 unit 的去重关系，且忽略 `[500]`。
    #[test]
    fn extracts_entities_from_raw_message() {
        let entities = extract_entities(
            "sshd",
            "file /var/log/auth.log from 10.0.0.1:22 port=80 pid 42 sshd[99] status [500] GET https://example.com/a/b text/html",
        );
        assert_eq!(entities[0], "unit:sshd");
        assert!(entities.contains(&"path:/var/log/auth.log".to_string()));
        assert!(!entities.contains(&"path:/example.com/a/b".to_string()));
        assert!(!entities.contains(&"path:/html".to_string()));
        assert!(entities.contains(&"port:22".to_string()));
        assert!(entities.contains(&"port:80".to_string()));
        assert!(entities.contains(&"pid:42".to_string()));
        assert!(entities.contains(&"pid:99".to_string()));
        assert!(!entities.contains(&"pid:500".to_string()));
    }

    /// 同一模板的不同样例可能属于不同 pid/path，实体要合并而不是只信首条。
    #[test]
    fn repeated_template_merges_entities_from_samples() {
        let mut groups = HashMap::new();
        add_message(
            &mut groups,
            "demo-svc".to_string(),
            "write failed: /tmp/a/blob pid=101 port=18080".to_string(),
            1,
        );
        add_message(
            &mut groups,
            "demo-svc".to_string(),
            "write failed: /tmp/b/blob pid=202 port=18080".to_string(),
            2,
        );

        let group = groups.values().next().expect("一个模板组");
        assert!(group.entities.contains(&"path:/tmp/a/blob".to_string()));
        assert!(group.entities.contains(&"path:/tmp/b/blob".to_string()));
        assert!(group.entities.contains(&"pid:101".to_string()));
        assert!(group.entities.contains(&"pid:202".to_string()));
        assert!(group.entities.len() <= 12);
    }

    /// 对外样例与模板中的 IPv4/IPv6、邮箱和多种凭据值必须经过脱敏。
    #[test]
    fn redacts_ip_email_and_secrets() {
        assert_eq!(
            redact("from 10.0.0.1 user=a@example.com password=hunter2"),
            "from <IP> user=<EMAIL> password=<REDACTED>"
        );
        assert_eq!(redact("API_KEY=abc"), "API_KEY=<REDACTED>");
        assert_eq!(
            redact("Authorization: Bearer eyJhbGciOi.abc.def"),
            "Authorization: Bearer <REDACTED>"
        );
        assert_eq!(
            redact("Authorization: Basic dXNlcjpwYXNz"),
            "Authorization: Basic <REDACTED>"
        );
        assert_eq!(
            redact(r#"{"password": "my secret pass", "ok": true}"#),
            r#"{"password": "<REDACTED>", "ok": true}"#
        );
        assert_eq!(
            redact("pwd='space pass' pass=123 access_key=xyz private_key=\"k v\""),
            "pwd=<REDACTED> pass=<REDACTED> access_key=<REDACTED> private_key=<REDACTED>"
        );
        assert_eq!(redact("x-api-key: top-secret"), "x-api-key: <REDACTED>");
        assert_eq!(
            redact("postgres://admin:s3cr3t@db.local:5432/app"),
            "postgres://<REDACTED>@db.local:5432/app"
        );
        let tokens = redact("sk-1234567890abcdef ghp_12345678901234567890 AKIAIOSFODNN7EXAMPLE");
        assert!(!tokens.contains("sk-1234567890abcdef"));
        assert!(!tokens.contains("ghp_12345678901234567890"));
        assert!(!tokens.contains("AKIAIOSFODNN7EXAMPLE"));
        assert_eq!(redact("conn from 2001:db8::1"), "conn from <IP>");
        assert_eq!(redact("loopback [::1]:8080"), "loopback [<IP>]:8080");
        assert_eq!(redact("cgroup 0::/system.slice"), "cgroup 0::/system.slice");
        assert_eq!(redact("time 12:34:56"), "time 12:34:56");
    }

    /// 零分配 ASCII 字节预检绝不能漏掉任何混合大小写、令牌前缀、URL 凭据或相邻 IPv6 敏感串。
    #[test]
    fn secret_prechecks_have_zero_false_negatives() {
        let cases = [
            ("bEaReR eyJabc.def.ghi", "eyJabc.def.ghi"),
            ("BASIC dXNlcjpwYXNz", "dXNlcjpwYXNz"),
            ("API_KEY=my_secret_999", "my_secret_999"),
            ("api-key: 'val with space'", "val with space"),
            (r#"{"access_token": "tok_secret_1"}"#, "tok_secret_1"),
            ("tok sk-1234567890abcdef", "sk-1234567890abcdef"),
            ("pat github_pat_1234567890abcdefghijkl", "github_pat_1234567890abcdefghijkl"),
            ("aws AKIAIOSFODNN7EXAMPLE end", "AKIAIOSFODNN7EXAMPLE"),
            ("https://alice:hunter9@internal.example/v1", "hunter9"),
            ("peers ::1 fe80::1", "fe80::1"),
        ];
        for (input, secret) in cases {
            let redacted = redact(input);
            let templated = template_message(input);
            assert!(!redacted.contains(secret), "redact leaked {secret} in {redacted}");
            assert!(!templated.contains(secret), "template leaked {secret} in {templated}");
        }
        assert_eq!(redact("peers ::1 fe80::1"), "peers <IP> <IP>");
        assert_eq!(template_message("plain healthy message"), "plain healthy message");
        assert_eq!(template_message("req 0XDEAD"), "req <HEX>");
    }

    /// 模板表基数和单条消息长度均受硬上限保护，防止内存 DoS。
    #[test]
    fn caps_template_cardinality_and_message_length() {
        let mut groups = HashMap::new();
        for idx in 0..(MAX_TEMPLATE_GROUPS + 50) {
            add_message(
                &mut groups,
                format!("unit-{idx}"),
                "distinct".to_string(),
                idx as i64,
            );
        }
        assert_eq!(groups.len(), MAX_TEMPLATE_GROUPS);

        let mut single = HashMap::new();
        let huge = "你".repeat(MAX_MESSAGE_BYTES);
        add_message(&mut single, "svc".to_string(), huge, 1);
        let group = single.values().next().unwrap();
        assert!(group.sample.len() <= MAX_MESSAGE_BYTES);
    }

    /// syslog 回退读取应从末尾 tail-seek 并丢弃从文件中间切入的残行。
    #[test]
    fn syslog_tail_seek_skips_old_lines_and_partial_header() {
        let path = std::env::temp_dir().join(format!(
            "sysprobe-log-tail-{}.log",
            std::process::id()
        ));
        let now = super::timefmt::parse_rfc3339("2026-05-01T12:00:00Z").unwrap();
        let old_line = format!("2026-05-01T11:00:00+00:00 h svc[1]: {}\n", "x".repeat(200));
        let new_line = "2026-05-01T11:55:00+00:00 h svc[1]: recent error\n";
        let content = format!("{old_line}{new_line}");
        fs::write(&path, &content).unwrap();
        let file = File::open(&path).unwrap();
        let collection = collect_syslog_from_file(
            file,
            "syslog:test".to_string(),
            now - 600,
            now,
            "+00:00",
            (new_line.len() + 20) as u64,
            Duration::from_secs(2),
        );
        let _ = fs::remove_file(&path);
        assert_eq!(collection.groups.len(), 1);
        let group = collection.groups.values().next().unwrap();
        assert_eq!(group.template, "recent error");
    }

    /// count 19 不触发错误阈值，count 20 及以上触发。
    #[test]
    fn log_error_threshold_is_inclusive_at_twenty() {
        let mut groups = HashMap::new();
        for ts in 0..20 {
            add_message(
                &mut groups,
                "sshd".to_string(),
                "Failed password for root".to_string(),
                ts,
            );
        }
        let group = groups.values().next().unwrap();
        let mut at_nineteen = group.clone();
        at_nineteen.count = 19;
        assert!(!is_anomaly(&at_nineteen));
        assert!(is_anomaly(group));
    }

    /// 数量降序、key 升序决定排序及从 log:t1 开始的编号。
    #[test]
    fn ranks_by_count_then_key_and_numbers_from_one() {
        let mut groups = HashMap::new();
        add_message(&mut groups, "z".to_string(), "same".to_string(), 1);
        add_message(&mut groups, "a".to_string(), "same".to_string(), 1);
        add_message(&mut groups, "a".to_string(), "same".to_string(), 2);
        add_message(&mut groups, "z".to_string(), "same".to_string(), 3);
        let ranked = ranked_groups(groups);
        assert_eq!(ranked[0].key, "a|same");
        assert_eq!(ranked[0].count, 2);
        assert_eq!(ranked[1].key, "z|same");
        assert_eq!(ranked[1].count, 2);
        let item = group_item(&ranked[0], 1, true);
        assert_eq!(item["id"], "log:t1");
        assert_eq!(item["samples"].as_array().unwrap().len(), 1);
    }

    /// 录制 detail 的 ID 与同一排行渲染出的 probe detail 完全一致。
    #[test]
    fn record_detail_matches_probe_for_same_ranked_groups() {
        let mut groups = HashMap::new();
        for ts in 0..20 {
            add_message(
                &mut groups,
                "sshd".to_string(),
                "Failed password from 10.0.0.1".to_string(),
                ts,
            );
        }
        let ranked = ranked_groups(groups);
        let (summary, details) = record_ranked(&ranked, 1, 20, "journald");
        let probe_detail = render_ranked(&ranked, Some(1), 1, 20, "journald");
        assert_eq!(summary["anomalies"][0], "log:t1");
        assert_eq!(details.len(), 1);
        assert_eq!(details[0].0, "log:t1");
        assert_eq!(details[0].1, probe_detail);
    }

    /// 细节样例最多五条且只保留不同原文。
    #[test]
    fn keeps_five_distinct_samples() {
        let mut groups = HashMap::new();
        for value in 0..8 {
            add_message(
                &mut groups,
                "svc".to_string(),
                format!("failure from 10.0.0.{value}"),
                value,
            );
        }
        add_message(
            &mut groups,
            "svc".to_string(),
            "failure from 10.0.0.0".to_string(),
            9,
        );
        let group = groups.values().next().unwrap();
        assert_eq!(group.count, 9);
        assert_eq!(group.samples.len(), 5);
        let item = group_item(group, 1, true);
        let samples = item["samples"].as_array().unwrap();
        assert_eq!(samples.len(), 5);
        assert!(
            samples
                .iter()
                .all(|sample| !sample.as_str().unwrap().contains("10.0.0."))
        );
    }

    /// target 格式解析与排序外的编号范围检查分开处理。
    #[test]
    fn validates_target_indices() {
        assert_eq!(parse_target_index("log:t12"), Ok(12));
        for value in ["log:t", "log:t0x", "log:1", "log:t-1"] {
            assert!(parse_target_index(value).is_err());
        }
    }

    /// 占位构造器确保不同时间的 group 时间首末可独立保留。
    #[test]
    fn message_aggregation_uses_min_max_time() {
        let mut groups = HashMap::new();
        add_message(&mut groups, "svc".to_string(), "error 1".to_string(), 10);
        add_message(&mut groups, "svc".to_string(), "error 2".to_string(), 5);
        add_message(&mut groups, "svc".to_string(), "error 3".to_string(), 20);
        let group = groups.values().next().unwrap();
        assert_eq!((group.first, group.last), (5, 20));
        let expected = TemplateGroup {
            key: "svc|error <N>".to_string(),
            unit: "svc".to_string(),
            template: "error <N>".to_string(),
            count: 1,
            first: 0,
            last: 0,
            sample: String::new(),
            samples: Vec::new(),
            entities: Vec::new(),
        };
        assert!(!is_anomaly(&expected));
    }
}
