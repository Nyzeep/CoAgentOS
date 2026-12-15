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
    storage_analyst-->>planner: task_reply
    planner->>log_analyst: task
    resource_analyst-->>planner: task_reply
    network_analyst-->>planner: task_reply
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
```

## 甘特图（谁在哪段时间忙着）

```mermaid
gantt
    title network-log 任务时间线
    dateFormat x
    axisFormat %s
    section diagnoser
    任务 #10 :t10, 401, 1ms
    section log_analyst
    任务 #5 :t5, 7, 394ms
    section network_analyst
    任务 #4 :t4, 3, 397ms
    section reporter
    任务 #16 :t16, 414, 1ms
    section resource_analyst
    任务 #2 :t2, 3, 4ms
    section reviewer
    任务 #12 :t12, 402, 11ms
    section storage_analyst
    任务 #3 :t3, 3, 2ms
    section unknown
    任务 #1 :t1, 2, 412ms
    任务 #13 :t13, 413, 1ms
```
