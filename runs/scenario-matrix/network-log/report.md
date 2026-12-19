# SysDoctor 诊断报告

## 用户问题
服务从昨晚开始很慢，偶尔 502，帮我查一下

## 结论摘要
demo-svc 连接积压、错误爆发导致服务变慢/502

## 根因与证据
- **rc1**：demo-svc 连接积压、错误爆发导致服务变慢/502（置信度 0.85；证据：t_network#0、t_network#1、t_log#0）

## 建议操作（尚未执行）
- `journalctl -u demo-svc -n 100 --no-pager` — 核对高频错误日志（风险：safe）
- `ss -tan | grep -E 'CLOSE-WAIT|TIME-WAIT'` — 核对 TCP 连接积压状态（风险：confirm）

## 审查结果
- 审查结论：approve
- actions[1]: 命令需要人工确认后才能执行；建议：报告中必须保留风险提示

## 领域发现
### t_resource
- 未发现异常。
### t_disk
- 未发现异常。
### t_network
- `t_network#0` [medium] demo-svc 进程资源异常；证据：port:18080；port:18080: addr=127.0.0.1; close_wait=121; comm=demo-svc; conns=121; listening=True; pid=20284; proto=tcp
- `t_network#1` [high] TCP 连接状态异常；证据：tcp:states；tcp:states: close_wait=125; established=5; fin_wait2=121; time_wait=2
### t_log
- `t_log#0` [medium] demo-svc 错误日志高频；证据：log:t1；log:t1: count=25; first=2026-12-15T14:18:58+00:00; last=2026-12-15T14:19:22+00:00; unit=demo-svc

## 声明
本报告中的证据 id 均来自 sysprobe 实际输出；建议命令未在本流程中执行。
