# SysDoctor 诊断报告

## 用户问题
服务响应变慢，怀疑 demo-svc 写失败日志并伴随磁盘压力，请诊断根因。

## 结论摘要
demo-svc 高频写失败日志导致磁盘压力

## 根因与证据
- **rc1**：demo-svc 高频写失败日志导致磁盘压力（置信度 0.95；证据：t_log#0、t_disk#0、t_resource#1）
- **rc2**：/boot inode耗尽影响系统稳定性（置信度 0.75；证据：t_disk#1）

## 建议操作（尚未执行）
- `journalctl -u demo-svc -n 100 --no-pager` — 核对高频错误日志（风险：safe）
- `df -h /var` — 确认挂载点空间压力（风险：safe）
- `systemctl status demo-svc --no-pager` — 确认异常进程所属服务状态（风险：safe）

## 审查结果
- 审查结论：approve

## 领域发现
### t_resource
- `t_resource#0` [high] 内存使用率异常；证据：mem；mem: total_gb=16.0; avail_gb=1.1; use_pct=93.1
- `t_resource#1` [high] demo-svc 进程资源异常；证据：proc:4242；proc:4242: pid=4242; comm=demo-svc; state=R; cpu_pct=93.2; rss_gb=1.8; restarts_1h=37
### t_disk
- `t_disk#0` [high] /var 空间使用率异常；证据：disk:/var；disk:/var: mount=/var; fs=xfs; use_pct=93.7; inode_pct=18.4; avail_gb=3.11
- `t_disk#1` [high] /boot inode使用率异常；证据：disk:/boot；disk:/boot: mount=/boot; fs=ext4; use_pct=61.2; inode_pct=91.2; avail_gb=0.38
### t_network
- `t_network#0` [medium] TCP 连接状态异常；证据：tcp:states；tcp:states: established=120; close_wait=340; time_wait=800
- `t_network#1` [low] demo-svc 进程资源异常；证据：port:8080；port:8080: proto=tcp; addr=0.0.0.0; listening=True; pid=4242; comm=demo-svc; conns=12
### t_log
- `t_log#0` [high] demo-svc 错误日志高频；证据：log:t1；log:t1: count=5321; first=2026-11-17T02:11:04+00:00; last=2026-11-17T02:19:31+00:00; unit=demo-svc

## 声明
本报告中的证据 id 均来自 sysprobe 实际输出；建议命令未在本流程中执行。
