# 多 worker / 多 GPU 预留接口（VOS-08）

当前版本定位本地单用户：**任务队列固定单 worker、单 GPU 串行**，不提供真正的多 worker 调度。VOS-08 只冻结配置与观测接口，避免以后扩展时改协议。

## 配置

```yaml
task:
  queue_maxsize: 100
  worker_count: 1        # 预留；当前只登记请求值，不改变实际并发
  gpu_devices: ["0"]     # 预留；当前只使用主 GPU
```

- `worker_count` 会被限制在 1–8；非法值按 1 处理。
- `gpu_devices` 必须是非空数组，元素转为字符串；当前不参与设备选择。
- 多 worker 当前固定为关闭：`multi_worker_supported: false`。

## 观测接口

`GET /api/system/health` 的 `data.parallelism`：

```json
{
  "worker_count": 1,
  "requested_worker_count": 1,
  "gpu_devices": ["0"],
  "multi_worker_supported": false
}
```

`worker_count` 是实际并发数，`requested_worker_count` 是配置请求值；两者不一致时表示配置已登记但尚未实现，不应向用户宣称已并行。

## 扩展约束

真正落地多 worker 前必须补齐：

1. 每 worker 独立任务租约与取消令牌，避免同一 job 被两个 worker 执行。
2. 每 GPU 的显存门禁与模型副本生命周期；不得简单把 `TaskQueue` 复制多份。
3. SQLite 写入串行化或迁移到支持并发写的存储。
4. 进度、SSE、审计事件带 `worker_id` / `gpu_id`。

在此之前，单 worker 路径是唯一受支持路径，回归以现有任务队列测试为准。
