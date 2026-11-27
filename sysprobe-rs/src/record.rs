//! sysprobe 结果录制器。
//!
//! 按回放客户端使用的文件名保存 brief、resource、disk、net、log 摘要，
//! 并为异常证据写细节文件；每个 JSON 先写同目录临时文件再原子替换。

use serde_json::{Map, Value, json};
use std::fs::{self, File};
use std::io::Write;
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

/// 生成与 Python `_replay_file` 完全一致的录制文件名。
///
/// `sub` 是子命令名，`target` 是可选细节 ID；目标中每个非 Unicode 字母数字或
/// 下划线字符各替换为一个下划线，返回文件名而非完整路径。
fn replay_name(sub: &str, target: Option<&str>) -> String {
    let Some(target) = target else {
        return format!("{sub}.json");
    };
    let safe_target: String = target
        .chars()
        // 对 Unicode 字符逐个映射，确保中文等字母数字不会被误替换成下划线。
        .map(|character| {
            if character.is_alphanumeric() || character == '_' {
                character
            } else {
                '_'
            }
        })
        .collect();
    format!("{sub}@{safe_target}.json")
}

/// 从异常 ID 中筛选可调用细节模式的目标。
///
/// `sub` 是子命令，`summary` 是其摘要 JSON；resource 只保留 proc，net 跳过
/// `tcp:states`，并将可用目标限制为前 10 个，保持异常数组原顺序。
fn detail_targets(sub: &str, summary: &Value) -> Vec<String> {
    summary["anomalies"]
        .as_array()
        .into_iter()
        // `filter_map` 同时跳过缺失字段和非字符串异常，避免录制流程因坏数据中断。
        .flatten()
        .filter_map(Value::as_str)
        .filter(|target| match sub {
            "resource" => target.starts_with("proc:"),
            "disk" => target.starts_with("disk:"),
            "net" => target.starts_with("port:"),
            "log" => target.starts_with("log:t"),
            _ => false,
        })
        .take(10)
        .map(str::to_string)
        .collect()
}

/// 原子写入一个 JSON 文件。
///
/// `dir` 是已创建的录制目录，`name` 是单个文件名，`value` 是要序列化的数据；
/// 先在同目录写 `.tmp`，写入或重命名失败时清理临时文件并返回原因。
fn write_json_atomic(dir: &Path, name: &str, value: &Value) -> Result<(), String> {
    let destination = dir.join(name);
    let temporary = dir.join(format!("{name}.tmp"));
    let bytes = serde_json::to_vec(value).map_err(|error| format!("JSON 序列化失败：{error}"))?;
    let write_result = (|| -> std::io::Result<()> {
        // 闭包让文件操作中的 `?` 只提前结束这个写入步骤，外层仍能删除残留临时文件。
        let mut file = File::create(&temporary)?;
        file.write_all(&bytes)?;
        file.flush()?;
        fs::rename(&temporary, &destination)
    })();
    match write_result {
        Ok(()) => Ok(()),
        Err(error) => {
            let _ = fs::remove_file(&temporary);
            Err(format!("写入 {} 失败：{error}", destination.display()))
        }
    }
}

/// 记录已成功生成的文件名。
///
/// `dir` 是输出目录，`sub` 是命令名，`target` 可选表示细节目标；
/// 只有原子写入成功才把该名字追加到 manifest 的写入顺序列表。
fn write_value(
    dir: &Path,
    sub: &str,
    target: Option<&str>,
    value: &Value,
    files: &mut Vec<String>,
) -> Result<String, String> {
    let name = replay_name(sub, target);
    write_json_atomic(dir, &name, value)?;
    files.push(name.clone());
    Ok(name)
}

/// 将单个子命令或细节失败写入 manifest 错误表。
///
/// `errors` 是最终 JSON 对象，`name` 区分摘要命令或细节文件，`message` 是探针
/// 返回的原因；失败项不会追加到已写入文件列表。
fn insert_error(errors: &mut Map<String, Value>, name: String, message: String) {
    errors.insert(name, Value::String(message));
}

/// 将一条成功探针的异常细节逐个采集并原子写入。
///
/// `targets` 是已过滤且至多 10 个的异常 ID，`detail_probe` 是按 target 采集的
/// 闭包；`?` 将目录写入失败向上传递，而单个细节采集失败只记录到 errors 后继续。
fn write_details(
    dir: &Path,
    sub: &str,
    targets: &[String],
    mut detail_probe: impl FnMut(&str) -> Result<Value, String>,
    files: &mut Vec<String>,
    errors: &mut Map<String, Value>,
) -> Result<(), String> {
    for target in targets {
        match detail_probe(target) {
            Ok(value) => {
                write_value(dir, sub, Some(target), &value, files)?;
            }
            Err(message) => {
                let name = replay_name(sub, Some(target));
                insert_error(errors, name.trim_end_matches(".json").to_string(), message);
            }
        }
    }
    Ok(())
}

/// 以 UTC RFC3339 格式取得 manifest 录制时间。
///
/// 系统时钟早于 Unix epoch 时采用 epoch 0，避免环境时钟异常导致录制命令 panic。
fn recorded_at() -> String {
    let epoch = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|duration| duration.as_secs() as i64)
        .unwrap_or(0);
    crate::timefmt::rfc3339_utc(epoch)
}

/// 生成各探针的摘要、异常细节文件以及 manifest。
///
/// `dir` 是输出目录，`since` 只传给 log；单个探针失败记录在 `errors` 并继续，
/// 无法创建目录或写入任何目标文件时返回 Err，成功时返回并打印同一个 manifest。
pub fn probe(dir: &str, since: &str) -> Result<Value, String> {
    let directory = Path::new(dir);
    fs::create_dir_all(directory)
        .map_err(|error| format!("无法创建录制目录 {}：{error}", directory.display()))?;
    let mut files = Vec::new();
    let mut errors = Map::new();

    let brief = crate::brief::probe();
    write_value(directory, "brief", None, &brief, &mut files)?;

    match crate::resource::probe(None) {
        Ok(summary) => {
            write_value(directory, "resource", None, &summary, &mut files)?;
            let targets = detail_targets("resource", &summary);
            write_details(
                directory,
                "resource",
                &targets,
                |target| crate::resource::probe(Some(target)),
                &mut files,
                &mut errors,
            )?;
        }
        Err(message) => insert_error(&mut errors, "resource".to_string(), message),
    }

    match crate::disk::probe(None) {
        Ok(summary) => {
            write_value(directory, "disk", None, &summary, &mut files)?;
            let targets = detail_targets("disk", &summary);
            write_details(
                directory,
                "disk",
                &targets,
                |target| crate::disk::probe(Some(target)),
                &mut files,
                &mut errors,
            )?;
        }
        Err(message) => insert_error(&mut errors, "disk".to_string(), message),
    }

    match crate::net::probe(None) {
        Ok(summary) => {
            write_value(directory, "net", None, &summary, &mut files)?;
            let targets = detail_targets("net", &summary);
            write_details(
                directory,
                "net",
                &targets,
                |target| crate::net::probe(Some(target)),
                &mut files,
                &mut errors,
            )?;
        }
        Err(message) => insert_error(&mut errors, "net".to_string(), message),
    }

    match crate::log::record(since) {
        Ok((summary, details)) => {
            write_value(directory, "log", None, &summary, &mut files)?;
            for (target, value) in details.into_iter().take(10) {
                write_value(directory, "log", Some(&target), &value, &mut files)?;
            }
        }
        Err(message) => insert_error(&mut errors, "log".to_string(), message),
    }

    let manifest = json!({
        "dir": dir,
        "recorded_at": recorded_at(),
        "since": since,
        "files": files,
        "errors": errors,
    });
    write_json_atomic(directory, "manifest.json", &manifest)?;
    Ok(manifest)
}

#[cfg(test)]
mod tests {
    use super::{detail_targets, replay_name, write_json_atomic};
    use serde_json::{Value, json};
    use std::fs;
    use std::path::PathBuf;

    /// 临时录制目录使用进程号和测试名区分，并在析构时清理。
    struct TestTree(PathBuf);

    impl TestTree {
        /// 创建当前测试专属目录。
        ///
        /// `name` 是测试函数标识；同名残留只限于当前进程专属路径并在创建前清理。
        fn new(name: &str) -> Self {
            let path =
                std::env::temp_dir().join(format!("sysprobe-record-{}-{name}", std::process::id()));
            let _ = fs::remove_dir_all(&path);
            fs::create_dir_all(&path).expect("创建录制测试目录");
            Self(path)
        }
    }

    impl Drop for TestTree {
        /// 删除测试临时目录。
        ///
        /// `self` 持有唯一目录路径；清理失败不影响其他测试结果。
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    /// 生成回放客户端可直接定位的摘要及细节文件名。
    #[test]
    fn matches_python_replay_names() {
        assert_eq!(replay_name("brief", None), "brief.json");
        assert_eq!(
            replay_name("disk", Some("disk:/var")),
            "disk@disk__var.json"
        );
        assert_eq!(
            replay_name("resource", Some("proc:4242")),
            "resource@proc_4242.json"
        );
        assert_eq!(replay_name("log", Some("log:t1")), "log@log_t1.json");
        assert_eq!(replay_name("net", Some("port:8080")), "net@port_8080.json");
        assert_eq!(
            replay_name("disk", Some("dir:/数据/a")),
            "disk@dir__数据_a.json"
        );
    }

    /// 原子写入覆盖原文件且成功后不遗留临时文件。
    #[test]
    fn atomic_write_creates_overwrites_and_cleans_temp() {
        let tree = TestTree::new("atomic_write_creates_overwrites_and_cleans_temp");
        write_json_atomic(&tree.0, "brief.json", &json!({"value": 1})).unwrap();
        write_json_atomic(&tree.0, "brief.json", &json!({"value": 2})).unwrap();
        let value: Value =
            serde_json::from_slice(&fs::read(tree.0.join("brief.json")).unwrap()).unwrap();
        assert_eq!(value["value"], 2);
        assert!(!tree.0.join("brief.json.tmp").exists());
    }

    /// 细节筛选跳过无效域、特殊状态汇总并且最多保留十项。
    #[test]
    fn filters_detail_targets_and_caps_each_probe() {
        let resource = json!({
            "anomalies": [
                "mem", "load", "unit:svc",
                "proc:1", "proc:2", "proc:3", "proc:4", "proc:5",
                "proc:6", "proc:7", "proc:8", "proc:9", "proc:10", "proc:11"
            ]
        });
        let targets = detail_targets("resource", &resource);
        assert_eq!(targets.len(), 10);
        assert_eq!(targets[0], "proc:1");
        assert_eq!(targets[9], "proc:10");
        let net = json!({"anomalies": ["tcp:states", "port:80"]});
        assert_eq!(detail_targets("net", &net), vec!["port:80"]);
    }
}
