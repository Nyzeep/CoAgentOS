//! 有超时保护的逐行子进程读取器。
//!
//! `journalctl` 的输出可能很大，因此 stdout 必须边读边交给调用方，
//! 不能先收进一个字符串；超时由独立看门线程给子进程发送 SIGKILL。

use nix::sys::signal::{Signal, kill};
use nix::unistd::Pid;
use std::io::{BufRead, BufReader};
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::time::Duration;

/// 启动程序并把 stdout 每一行交给回调。
///
/// `program` 是可执行文件名，`args` 是不经 shell 的参数列表，`timeout`
/// 是最长读取时间，`on_line` 接收解码后的每行文本。成功返回 `Ok(())`；
/// 启动失败、读取失败、超时或退出码非零时返回中文错误，stderr 不会泄漏到 stdout。
pub fn run_lines(
    program: &str,
    args: &[&str],
    timeout: Duration,
    mut on_line: impl FnMut(&str),
) -> Result<(), String> {
    let mut child = Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|err| format!("无法启动 {program}: {err}"))?;
    let pid = child.id();
    let (done_tx, done_rx) = mpsc::channel();
    let watchdog = std::thread::spawn(move || {
        // recv_timeout 在收到完成信号时立刻退出，只有等待到期才执行 kill。
        if done_rx.recv_timeout(timeout).is_err() {
            let _ = kill(Pid::from_raw(pid as i32), Signal::SIGKILL);
            true
        } else {
            false
        }
    });

    let mut read_error = None;
    if let Some(stdout) = child.stdout.take() {
        let mut reader = BufReader::new(stdout);
        let mut bytes = Vec::new();
        loop {
            bytes.clear();
            match reader.read_until(b'\n', &mut bytes) {
                Ok(0) => break,
                Ok(_) => {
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
    if let Some(err) = read_error {
        return Err(format!("读取 {program} 输出失败: {err}"));
    }
    if !status.success() {
        return Err(format!("{program} 退出码 {}", status.code().unwrap_or(-1)));
    }
    Ok(())
}

/// 将超时秒数写成不带无意义尾零的数字，短超时测试也能表达清楚。
///
/// `seconds` 是 Duration 转换来的秒数，返回适合错误消息的十进制文本。
fn format_timeout(seconds: f64) -> String {
    let text = format!("{seconds:.3}");
    text.trim_end_matches('0').trim_end_matches('.').to_string()
}

#[cfg(test)]
mod tests {
    use super::run_lines;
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

    /// 不存在的可执行文件必须成为 Err，而不是 panic。
    #[test]
    fn missing_program_is_an_error() {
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
