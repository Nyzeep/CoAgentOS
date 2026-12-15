# SysDoctor 诊断报告

## 用户问题
服务从昨晚开始很慢，偶尔 502，帮我查一下

## 结论摘要
demo-svc 磁盘压力、错误爆发导致服务变慢/502

## 根因与证据
- **rc1**：demo-svc 磁盘压力、错误爆发导致服务变慢/502（置信度 0.85；证据：t_disk#0、t_log#0）

## 建议操作（尚未执行）
- `journalctl -u demo-svc -n 100 --no-pager` — 核对高频错误日志（风险：safe）
- `df -h /tmp/sysdoctor-composed-fault/mnt` — 确认挂载点空间压力（风险：safe）

## 审查结果
- 审查结论：approve

## 领域发现
### t_resource
- 未发现异常。
### t_disk
- `t_disk#0` [high] /tmp/sysdoctor-composed-fault/mnt 空间使用率异常；证据：disk:/tmp/sysdoctor-composed-fault/mnt；disk:/tmp/sysdoctor-composed-fault/mnt: avail_gb=0.0; fs=ext4; inode_pct=0.0; mount=/tmp/sysdoctor-composed-fault/mnt; use_pct=100.0
### t_network
- 未发现异常。
### t_log
- `t_log#0` [high] demo-svc 错误日志高频；证据：log:t1；log:t1: count=25; first=2026-12-15T14:18:29+00:00; last=2026-12-15T14:18:53+00:00; unit=demo-svc

## 声明
本报告中的证据 id 均来自 sysprobe 实际输出；建议命令未在本流程中执行。
