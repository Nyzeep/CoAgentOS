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
    resource_analyst-->>planner: task_reply
    planner->>storage_analyst: task
    storage_analyst-->>planner: task_reply
    planner->>network_analyst: task
    network_analyst-->>planner: task_reply
    planner->>log_analyst: task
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
    title Serial run 2 task timeline
    dateFormat x
    axisFormat %s
    section diagnoser
    任务 #10 :t10, 2324, 1ms
    section log_analyst
    任务 #8 :t8, 1719, 604ms
    section network_analyst
    任务 #6 :t6, 1221, 498ms
    section reporter
    任务 #16 :t16, 2346, 1ms
    section resource_analyst
    任务 #2 :t2, 3, 979ms
    section reviewer
    任务 #12 :t12, 2325, 20ms
    section storage_analyst
    任务 #4 :t4, 982, 239ms
    section unknown
    任务 #1 :t1, 2, 2344ms
    任务 #13 :t13, 2345, 1ms
```
