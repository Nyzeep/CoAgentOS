# trace 可视化

## 时序图（谁和谁说了什么）

```mermaid
sequenceDiagram
    autonumber
    participant diagnoser
    participant log_analyst
    participant network_analyst
    participant planner
    participant reporter
    participant resource_analyst
    participant reviewer
    participant storage_analyst
    participant user
    user->>planner: job
    planner->>resource_analyst: task
    planner->>storage_analyst: task
    planner->>network_analyst: task
    planner->>log_analyst: task
    network_analyst-->>planner: task_reply
    storage_analyst-->>planner: task_reply
    resource_analyst-->>planner: task_reply
    log_analyst-->>planner: task_reply
    planner->>diagnoser: task
    diagnoser-->>planner: task_reply
    planner->>reviewer: task
    reviewer->>diagnoser: approve
    diagnoser-->>reviewer: approve_reply
    reviewer-->>planner: task_reply
    planner->>reporter: task
    reporter-->>planner: task_reply
    planner-->>user: job_reply
    user->>planner: job
    planner->>resource_analyst: task
    planner->>storage_analyst: task
    planner->>network_analyst: task
    planner->>log_analyst: task
    network_analyst-->>planner: task_reply
    storage_analyst-->>planner: task_reply
    log_analyst-->>planner: task_reply
    resource_analyst-->>planner: task_reply
    planner->>diagnoser: task
    diagnoser-->>planner: task_reply
    planner->>reviewer: task
    reviewer->>diagnoser: approve
    diagnoser-->>reviewer: approve_reply
    reviewer-->>planner: task_reply
    planner->>reporter: task
    reporter-->>planner: task_reply
    planner-->>user: job_reply
    user->>planner: job
    planner->>resource_analyst: task
    planner->>storage_analyst: task
    planner->>network_analyst: task
    planner->>log_analyst: task
    log_analyst-->>planner: task_reply
    storage_analyst-->>planner: task_reply
    network_analyst-->>planner: task_reply
    resource_analyst-->>planner: task_reply
    planner->>diagnoser: task
    diagnoser-->>planner: task_reply
    planner->>reviewer: task
    reviewer->>diagnoser: approve
    diagnoser-->>reviewer: approve_reply
    reviewer-->>planner: task_reply
    planner->>reporter: task
    reporter-->>planner: task_reply
    planner-->>user: job_reply
    user->>planner: job
    planner->>resource_analyst: task
    planner->>storage_analyst: task
    planner->>network_analyst: task
    planner->>log_analyst: task
    storage_analyst-->>planner: task_reply
    log_analyst-->>planner: task_reply
    network_analyst-->>planner: task_reply
    resource_analyst-->>planner: task_reply
    planner->>diagnoser: task
    diagnoser-->>planner: task_reply
    planner->>reviewer: task
    reviewer->>diagnoser: approve
    diagnoser-->>reviewer: approve_reply
    reviewer-->>planner: task_reply
    planner->>reporter: task
    reporter-->>planner: task_reply
    planner-->>user: job_reply
    user->>planner: job
    planner->>resource_analyst: task
    planner->>storage_analyst: task
    planner->>network_analyst: task
    planner->>log_analyst: task
    log_analyst-->>planner: task_reply
    storage_analyst-->>planner: task_reply
    network_analyst-->>planner: task_reply
    resource_analyst-->>planner: task_reply
    planner->>diagnoser: task
    diagnoser-->>planner: task_reply
    planner->>reviewer: task
    reviewer->>diagnoser: approve
    diagnoser-->>reviewer: approve_reply
    reviewer-->>planner: task_reply
    planner->>reporter: task
    reporter-->>planner: task_reply
    planner-->>user: job_reply
    user->>planner: job
    planner->>resource_analyst: task
    planner->>storage_analyst: task
    planner->>network_analyst: task
    planner->>log_analyst: task
    network_analyst-->>planner: task_reply
    log_analyst-->>planner: task_reply
    storage_analyst-->>planner: task_reply
    resource_analyst-->>planner: task_reply
    planner->>diagnoser: task
    diagnoser-->>planner: task_reply
    planner->>reviewer: task
    reviewer->>diagnoser: approve
    diagnoser-->>reviewer: approve_reply
    reviewer-->>planner: task_reply
    planner->>reporter: task
    reporter-->>planner: task_reply
    planner-->>user: job_reply
```

## 甘特图（谁在哪段时间忙着）

```mermaid
gantt
    title Parallel run 3 task timeline
    dateFormat x
    axisFormat %s
    section diagnoser
    任务 #10 :t10, 3809, 1870635ms
    section log_analyst
    任务 #5 :t5, 5, 1874367ms
    section network_analyst
    任务 #4 :t4, 5, 1874366ms
    section reporter
    任务 #16 :t16, 3825, 1870640ms
    section resource_analyst
    任务 #2 :t2, 4, 1874439ms
    section reviewer
    任务 #12 :t12, 3810, 1870655ms
    section storage_analyst
    任务 #3 :t3, 5, 1874367ms
    section unknown
    任务 #1 :t1, 3, 1874462ms
    任务 #13 :t13, 3825, 1870640ms
```
