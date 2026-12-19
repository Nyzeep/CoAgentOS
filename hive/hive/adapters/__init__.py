"""AIOS /query 适配层。

AIOS 的 `/query` 不是 OpenAI 兼容接口：请求是 `QueryRequest`，
响应是 `{"response": LLMResponse, ...}` 的信封。本包提供一个
**不改 AIOS/Cerebrum** 的适配进程：

    sysdoctor --/query--> Hive AIOS adapter --/v1/chat/completions--> Hive gateway --> vLLM

非 LLM 查询（tool/storage/memory）可以透传回真正的 AIOS 内核，
这样智能体仍能使用 AIOS 的工具/记忆，而模型调用走 Hive 的准入与队列。
"""
