# SysDoctor 诊断报告

## 用户问题
服务从昨晚开始很慢，偶尔 502，帮我查一下

## 结论摘要
demo-svc复合异常导致服务变慢/502；/tmp/sysdoctor-composed-fault/mnt磁盘压力导致服务变慢/502

## 根因与证据
- **rc1**：demo-svc复合异常导致服务变慢/502（置信度 0.85；证据：t_resource#0、t_network#0、t_network#1、t_log#0）
- **rc2**：/tmp/sysdoctor-composed-fault/mnt磁盘压力导致服务变慢/502（置信度 0.85；证据：t_disk#0）

## 建议操作（尚未执行）
- `journalctl -u demo-svc -n 100 --no-pager` — 核对高频错误日志（风险：safe）
- `systemctl status demo-svc --no-pager` — 确认异常进程所属服务状态（风险：safe）
- `ss -tan | grep -E 'CLOSE-WAIT|TIME-WAIT'` — 核对 TCP 连接积压状态（风险：confirm）
- `df -h /tmp/sysdoctor-composed-fault/mnt` — 确认挂载点空间压力（风险：safe）

## 审查结果
- 审查结论：approve
- actions[2]: 命令需要人工确认后才能执行；建议：报告中必须保留风险提示

## 领域发现
### t_resource
- `t_resource#0` [high] demo-svc 进程资源异常；证据：proc:9005；proc:9005: comm=demo-svc; cpu_pct=99.5; pid=9005; rss_gb=0.08; state=R; unit=devin-remote
### t_disk
- `t_disk#0` [high] /tmp/sysdoctor-composed-fault/mnt 空间使用率异常；证据：disk:/tmp/sysdoctor-composed-fault/mnt；disk:/tmp/sysdoctor-composed-fault/mnt: avail_gb=0.0; fs=ext4; inode_pct=0.0; mount=/tmp/sysdoctor-composed-fault/mnt; use_pct=100.0
### t_network
- `t_network#0` [medium] demo-svc 进程资源异常；证据：port:18080；port:18080: addr=127.0.0.1; close_wait=121; comm=demo-svc; conns=121; listening=True; pid=9005; proto=tcp
- `t_network#1` [medium] TCP 连接状态异常；证据：tcp:states；tcp:states: close_wait=124; established=4
### t_log
- `t_log#0` [high] demo-svc 错误日志高频；证据：log:t1；log:t1: count=89; first=2026-12-15T13:12:37+00:00; last=2026-12-15T13:14:07+00:00; unit=demo-svc

## 声明
本报告中的证据 id 均来自 sysprobe 实际输出；建议命令未在本流程中执行。
