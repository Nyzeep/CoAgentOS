# 多场景正确性矩阵

每个场景都使用真实注入后录制的 sysprobe 回放；`composed` 使用仓库已归档的真实组合故障回放。

- 场景数：5
- 正确场景：5/5

| scenario | status | correct | duration_s | peak_parallel | root_causes | expected evidence | visualization |
|---|---|---:|---:|---:|---:|---|---|
| composed | ok | True | 0.64 | 4 | 1 | `proc:9005,disk:/tmp/sysdoctor-composed-fault/mnt,port:18080,log:t1` | `runs/scenario-matrix/composed/trace.md` |
| resource-log | ok | True | 0.30 | 4 | 1 | `proc:20200,log:t1` | `runs/scenario-matrix/resource-log/trace.md` |
| disk-log | ok | True | 0.33 | 4 | 1 | `disk:/tmp/sysdoctor-composed-fault/mnt,log:t1` | `runs/scenario-matrix/disk-log/trace.md` |
| network-log | ok | True | 0.40 | 4 | 1 | `port:18080,log:t1` | `runs/scenario-matrix/network-log/trace.md` |
| normal | ok | True | 0.01 | 4 | 0 | `health` | `runs/scenario-matrix/normal/trace.md` |

## 场景说明
- `composed`：CPU、磁盘、CLOSE_WAIT、错误日志同时存在；报告：`runs/scenario-matrix/composed/report.md`
- `resource-log`：CPU 忙循环 + 错误日志；报告：`runs/scenario-matrix/resource-log/report.md`
- `disk-log`：挂载点写满 + 错误日志；报告：`runs/scenario-matrix/disk-log/report.md`
- `network-log`：CLOSE_WAIT 积压 + 错误日志；报告：`runs/scenario-matrix/network-log/report.md`
- `normal`：无主动故障的负对照；报告：`runs/scenario-matrix/normal/report.md`

## 未通过检查
- 无
