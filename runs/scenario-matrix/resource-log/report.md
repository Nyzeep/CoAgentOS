# SysDoctor 诊断报告

## 用户问题
服务从昨晚开始很慢，偶尔 502，帮我查一下

## 结论摘要
demo-svc 资源耗尽、错误爆发导致服务变慢/502

## 根因与证据
- **rc1**：demo-svc 资源耗尽、错误爆发导致服务变慢/502（置信度 0.85；证据：t_resource#0、t_log#0）

## 建议操作（尚未执行）
- `journalctl -u demo-svc -n 100 --no-pager` — 核对高频错误日志（风险：safe）
- `systemctl status demo-svc --no-pager` — 确认异常进程所属服务状态（风险：safe）

## 审查结果
- 审查结论：approve

## 领域发现
### t_resource
- `t_resource#0` [high] demo-svc 进程资源异常；证据：proc:20200；proc:20200: comm=demo-svc; cpu_pct=99.5; pid=20200; rss_gb=0.08; state=R; unit=devin-remote
### t_disk
- 未发现异常。
### t_network
- 未发现异常。
### t_log
- `t_log#0` [medium] demo-svc 错误日志高频；证据：log:t1；log:t1: count=25; first=2026-12-15T14:18:00+00:00; last=2026-12-15T14:18:24+00:00; unit=demo-svc

## 声明
本报告中的证据 id 均来自 sysprobe 实际输出；建议命令未在本流程中执行。
