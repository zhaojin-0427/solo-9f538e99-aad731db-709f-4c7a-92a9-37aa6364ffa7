# 样例清单

所有文件由 `scripts/generate_samples.py` 重新生成（`python -I scripts/generate_samples.py`），
时间基准：

* 锁星瞬间 UTC：2026-12-11 11:00:00（FIT 秒 `1165911600`）
* 同一瞬间本机时钟：2023-09-05（FIT 秒 `1062840000`）
* 校时量 delta：`103071600` 秒（约 1193 天）

## 正常文件

### `activity_with_correlation.fit`（338 字节，14 字节头）

覆盖：

* 锁星前：`file_id.time_created`、`event`（含 `start_timestamp`）、
  `device_info`、多条 record（普通头 + 压缩时间戳头）
* 一个完全位于锁星前的圈（lap 1）
* 一个跨校时点的圈（lap 2，`start_time` 是本机时钟值，圈在校时后闭合）
* 锁星前 record 本地消息的**途中重定义**（新增 uint16 字段）
* `timestamp_correlation` 消息（含 `timestamp` / `system_timestamp` /
  `local_timestamp`）
* 锁星后：首条 record 为完整时间戳，后续 record 使用压缩时间戳头
* 跨校时点的 session 与结尾 activity 消息

### `activity_no_correlation.fit`（112 字节，12 字节头）

不含 `timestamp_correlation` 消息，服务必须原样返回。

## 坏文件（均应返回 422 与首个出错字节偏移）

| 文件 | 首个出错偏移 | 原因 |
| --- | --- | --- |
| `bad_magic.fit` | 8 | 魔数被改写 |
| `bad_header_size.fit` | 0 | 头长字节被改为 13 |
| `bad_crc.fit` | 336（数据区末尾） | 文件 CRC 被翻转 |
| `bad_truncated_record.fit` | 327 | 末条记录载荷被截短 |
| `bad_undefined_local_msg.fit` | 35 | 数据头本地消息号 14 从未定义 |
