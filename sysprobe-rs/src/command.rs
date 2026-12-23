//! 有超时保护与内存上限的逐行子进程读取器。
//!
//! `journalctl` 的输出可能很大，因此 stdout 必须边读边交给调用方，
//! 单行封顶 64 KiB、总输出封顶 16 MiB；子进程独立进程组运行，
//! 超时或超限时向整个进程组发送 SIGKILL，避免孙进程长期占着 stdout。

use nix::sys::signal::{Signal, kill};
use nix::unistd::Pid;
use std::io::{BufRead, BufReader};
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::time::Duration;

/// 单行最大保留字节数（64 KiB）。
pub(crate) const MAX_LINE_BYTES: usize = 64 * 1024;
/// 单次命令读取的总 stdout 字节上限（16 MiB）。
const MAX_TOTAL_BYTES: usize = 16 * 1024 * 1024;

/// 优先解析为系统绝对路径，缺失时回退到 `PATH` 查找。
fn resolve_program(program: &str) -> &str {
    let preferred = match program {
        "journalctl" => Some(["/usr/bin/journalctl", "/bin/journalctl"]),
        "date" => Some(["/bin/date", "/usr/bin/date"]),
        _ => None,
    };
    if let Some(candidates) = preferred {
        for path in candidates {
            if Path::new(path).is_file() {
                return path;
            }
        }
    }
    program
}

/// 安全地向子进程所在的整个进程组发送 SIGKILL。
///
/// 通过 `i32::try_from` 与 `pid > 0` 双重检查，绝不允许传入 `0` 或 `-1`
/// （误传会杀掉自身进程组或当前用户的全部进程）。
fn kill_process_group(pid: u32) {
    if let Ok(raw_pid) = i32::try_from(pid)
        && raw_pid > 0
        && let Some(neg_pgid) = raw_pid.checked_neg()
    {
        let _ = kill(Pid::from_raw(neg_pgid), Signal::SIGKILL);
    }
}

/// 从 `BufRead` 有界读取一行：单行最多保留 `max_line` 字节，超长内容丢弃至换行符。
///
/// 返回 `Ok(Some((consumed, truncated)))` 表示读到一段/一行数据，
/// `Ok(None)` 表示已到 EOF；`consumed` 为从底层流实际消耗的字节数，
/// 供调用方同时实施总字节上限。
pub(crate) fn read_line_capped(
    reader: &mut impl BufRead,
    out: &mut Vec<u8>,
    max_line: usize,
    remaining_total: usize,
) -> std::io::Result<Option<(usize, bool)>> {
    out.clear();
    let mut consumed = 0usize;
    let mut truncated = false;
    loop {
        let buf = reader.fill_buf()?;
        if buf.is_empty() {
            return if consumed == 0 {
                Ok(None)
            } else {
                Ok(Some((consumed, truncated)))
            };
        }
        let avail = remaining_total.saturating_sub(consumed);
        if avail == 0 {
            return Ok(Some((consumed, true)));
        }
        let (step_take, found_newline) = match buf.iter().position(|&b| b == b'\n') {
            Some(pos) if pos < avail => (pos + 1, true),
            _ => (buf.len().min(avail), false),
        };
        let room = max_line.saturating_sub(out.len());
        let copy_len = step_take.min(room);
        if copy_len > 0 {
            out.extend_from_slice(&buf[..copy_len]);
        }
        if step_take > room {
            truncated = true;
        }
        reader.consume(step_take);
        consumed = consumed.saturating_add(step_take);
        if found_newline {
            return Ok(Some((consumed, truncated)));
        }
        if consumed >= remaining_total {
            return Ok(Some((consumed, true)));
        }
    }
}

/// 启动程序并把 stdout 每一行交给回调。
///
/// `program` 是可执行文件名（关键系统命令优先使用绝对路径），`args` 是不经 shell
/// 的参数列表，`timeout` 是最长读取时间，`on_line` 接收解码后的每行文本。
/// 成功返回 `Ok(())`；启动失败、看门线程创建失败、输出超限、读取失败、超时或退出码非零时返回中文错误。
pub fn run_lines(
    program: &str,
    args: &[&str],
    timeout: Duration,
    mut on_line: impl FnMut(&str),
) -> Result<(), String> {
    let resolved = resolve_program(program);
    let mut child = Command::new(resolved)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        // 让子进程成为新进程组组长，便于超时时连同孙进程一起终止。
        .process_group(0)
        .spawn()
        .map_err(|err| format!("无法启动 {program}: {err}"))?;
    let pid = child.id();
    let (done_tx, done_rx) = mpsc::channel();
    let watchdog = std::thread::Builder::new()
        .name("sysprobe-watchdog".to_string())
        .spawn(move || {
            // recv_timeout 在收到完成信号时立刻退出，只有等待到期才执行 kill。
            if done_rx.recv_timeout(timeout).is_err() {
                kill_process_group(pid);
                true
            } else {
                false
            }
        })
        .map_err(|err| {
            kill_process_group(pid);
            let _ = child.wait();
            format!("无法启动 {program} 看门线程: {err}")
        })?;

    let mut read_error = None;
    let mut output_exceeded = false;
    let mut total_bytes = 0usize;
    if let Some(stdout) = child.stdout.take() {
        let mut reader = BufReader::new(stdout);
        let mut bytes = Vec::new();
        loop {
            if total_bytes >= MAX_TOTAL_BYTES {
                if reader.fill_buf().is_ok_and(|buf| !buf.is_empty()) {
                    output_exceeded = true;
                    kill_process_group(pid);
                }
                break;
            }
            let remaining = MAX_TOTAL_BYTES - total_bytes;
            match read_line_capped(&mut reader, &mut bytes, MAX_LINE_BYTES, remaining) {
                Ok(None) => break,
                Ok(Some((consumed, _truncated))) => {
                    total_bytes = total_bytes.saturating_add(consumed);
                    let line = String::from_utf8_lossy(&bytes);
                    on_line(line.trim_end_matches(['\n', '\r']));
                }
                Err(err) => {
                    read_error = Some(err.to_string());
                    break;
                }
            }
        }
    } else {
        read_error = Some("子进程 stdout 管道不可用".to_string());
    }

    // 先确认读流完成，再等待看门线程结束，避免 wait 前发生 PID 重用误杀。
    let _ = done_tx.send(());
    let timed_out = watchdog.join().unwrap_or(false);
    let status = child
        .wait()
        .map_err(|err| format!("无法等待 {program}: {err}"))?;
    if timed_out {
        return Err(format!(
            "{program} 超时（{}s）",
            format_timeout(timeout.as_secs_f64())
        ));
    }
    if output_exceeded {
        return Err(format!(
            "{program} 输出超过上限（{} MiB）",
            MAX_TOTAL_BYTES / (1024 * 1024)
        ));
    }
    if let Some(err) = read_error {
        return Err(format!("读取 {program} 输出失败: {err}"));
    }
    if !status.success() {
        return Err(format!("{program} 退出码 {}", status.code().unwrap_or(-1)));
    }
    Ok(())
}

/// 将超时秒数写成不带无意义尾零的数字，短超时测试也能表达清楚。
fn format_timeout(seconds: f64) -> String {
    let text = format!("{seconds:.3}");
    text.trim_end_matches('0').trim_end_matches('.').to_string()
}

#[cfg(test)]
mod tests {
    use super::{read_line_capped, resolve_program, run_lines};
    use std::io::Cursor;
    use std::time::{Duration, Instant};

    /// 确认读取器逐行交付普通输出，并接受退出码为零的程序。
    #[test]
    fn streams_echo_lines() {
        let mut lines = Vec::new();
        run_lines(
            "printf",
            &["alpha\\nbeta\\n"],
            Duration::from_secs(2),
            |line| lines.push(line.to_string()),
        )
        .expect("printf 应正常结束");
        assert_eq!(lines, ["alpha", "beta"]);
    }

    /// 超时要杀掉仍在运行的进程，不能让调用方继续等待完整的 sleep。
    #[test]
    fn kills_process_on_timeout() {
        let start = Instant::now();
        let result = run_lines("sleep", &["5"], Duration::from_millis(300), |_| {});
        assert!(result.unwrap_err().contains("超时"));
        assert!(start.elapsed() < Duration::from_secs(2));
    }

    /// 孙进程持有 stdout 时，超时必须杀掉整个进程组而不是被孙进程挂死。
    #[test]
    fn kills_grandchild_process_group_on_timeout() {
        let start = Instant::now();
        let result = run_lines("sh", &["-c", "sleep 5 &"], Duration::from_millis(300), |_| {});
        assert!(result.unwrap_err().contains("超时"));
        assert!(start.elapsed() < Duration::from_secs(2));
    }

    /// 单行超限时截断保留前 max_line 字节并正确推进到下一行。
    #[test]
    fn caps_overlong_line_and_remaining_bytes() {
        let mut cursor = Cursor::new(b"abcdefghij\nklmn\n".to_vec());
        let mut buf = Vec::new();
        let (consumed, truncated) = read_line_capped(&mut cursor, &mut buf, 4, 100)
            .unwrap()
            .unwrap();
        assert_eq!(consumed, 11);
        assert!(truncated);
        assert_eq!(buf, b"abcd");

        let (consumed2, truncated2) = read_line_capped(&mut cursor, &mut buf, 4, 100)
            .unwrap()
            .unwrap();
        assert_eq!(consumed2, 5);
        assert!(truncated2);
        assert_eq!(buf, b"klmn");
        assert!(read_line_capped(&mut cursor, &mut buf, 4, 100).unwrap().is_none());

        let mut short_cursor = Cursor::new(b"1234567890".to_vec());
        let (c, t) = read_line_capped(&mut short_cursor, &mut buf, 100, 4)
            .unwrap()
            .unwrap();
        assert_eq!((c, t), (4, true));
        assert_eq!(buf, b"1234");
    }

    /// 未知程序名直接原样回退，不存在的可执行文件成为 Err 而不是 panic。
    #[test]
    fn missing_program_is_an_error() {
        assert_eq!(
            resolve_program("sysprobe-command-test-missing"),
            "sysprobe-command-test-missing"
        );
        let err = run_lines(
            "sysprobe-command-test-missing",
            &[],
            Duration::from_secs(1),
            |_| {},
        )
        .unwrap_err();
        assert!(err.starts_with("无法启动 sysprobe-command-test-missing:"));
    }
}
