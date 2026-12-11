# FIT 时间戳校时服务

## 背景

部分 Garmin 设备在 GPS 锁星前按本机（RTC）时钟记录 FIT 时间戳，锁星成功后写入
一条 `timestamp_correlation`（全局消息号 162）消息，此后改用 UTC 计时。平台直接
解码时，锁星前的记录会落到几年前。

本服务对上传的 FIT 文件做**等长、就地**校时，返回可被 Garmin 官方 FIT SDK
无错解码的新文件。

## 校时规则

设校时消息中的

* `timestamp`（字段 253，`date_time`）为真实 UTC 秒 `T_utc`
* `system_timestamp`（字段 1，`date_time`）为同一瞬间的本机时钟秒 `T_sys`

则校时量 `delta = T_utc − T_sys`（按 uint32 回绕，支持本机时钟超前于 UTC 的
负差值场景）。

1. **校时消息之前的绝对时刻**：文件中所有 profile 类型为 `date_time` /
   `local_date_time` 的字段，只要其值属于本机时钟域（与 `T_sys` 的有符号距离
   不大于与 `T_utc` 的距离），一律加 `delta`。这包括文件头之后的
   `file_id.time_created`、记录消息 `timestamp`、`event.start_timestamp`、
   以及写在校时点**之后**但取值指向锁星前的 `lap.start_time` /
   `session.start_time` 等日期字段。
2. **压缩时间戳头**：FIT 压缩时间戳头（`111xxkkkkk`）在原位置展开为普通数据头
   （两者均为 1 字节，且压缩头定义必含字段 253，因此文件长度不变），展开后
   写入完整时刻；锁星前的实例写入平移后的完整时刻，锁星后每个本地消息链的
   首条记录自然携带完整时刻。这样输出也能被不支持压缩头的 SDK 解码。
3. **校时消息及之后的解码结果**：`timestamp_correlation` 消息本身的三个时间
   字段保持原值；锁星后的普通记录字节与原文件解码结果一致（压缩头的就地展开
   除外）。
4. **跨校时点的圈 / session**：按更正后的 `start_time` 与未变的结束时刻
   重算 `total_elapsed_time`（uint32，毫秒）；完全位于锁星前的圈保持原值。
5. **CRC**：重算文件 CRC（14 字节头同时校验头 CRC），除时间相关字节、被展开
   的压缩头字节和 CRC 外，其余字节与原文件完全一致，文件长度不变。
6. **无校时消息**：原样返回，字节完全相同。
7. **幂等**：对已更正结果再次提交，检测到锁星前时间戳已与 UTC 对齐，直接返回
   相同字节。

开发者字段（developer fields）原样保留；其类型无法从 profile 判定，因此不做
时间平移。

## 错误处理（HTTP 422）

以下情况返回 `422 Unprocessable Entity`，JSON 体为
`{"error": "...", "offset": <首个出错字节偏移>}`，服务进程不退出：

| 情况 | 首个出错偏移 |
| --- | --- |
| 魔数不是 `.FIT` | 8 |
| 头长不是 12/14 | 0 |
| 头 CRC 错误（14 字节头） | 12 |
| 声明数据长度与文件长度不符 | 4 |
| 文件 CRC 错误 | 数据区结束位置 |
| 定义/数据记录截断 | 对应记录头或字段起始位置 |
| 数据头引用未定义的本地消息号 | 该数据头偏移 |
| 压缩头引用未定义本地消息 / 定义无字段 253 | 该压缩头偏移 |

## HTTP API

`POST /correct`

* 请求：原始 FIT 二进制（`Content-Type: application/octet-stream`）或
  `multipart/form-data`（表单字段名 `file`）
* 成功：`200`，`Content-Type: application/vnd.ant.fit`，响应头
  `X-FIT-Corrected: 1|0`、`X-FIT-Time-Delta: <delta 秒>`
* 坏文件：`422` + 上述 JSON
* 空载荷：`400`；超过 `FIT_MAX_BODY_BYTES`（默认 64 MiB）：`413`

`GET /health` → `200 ok`

## 运行

### Docker Compose

```bash
docker compose up --build
curl -H 'Content-Type: application/octet-stream' \
     --data-binary @samples/activity_with_correlation.fit \
     http://127.0.0.1:8080/correct -o corrected.fit
```

### 直接运行（仅需 Python 3.11+ 标准库，无第三方依赖）

```bash
python -m app.server                 # 监听 0.0.0.0:8080
FIT_PORT=9000 python -m app.server
```

### 命令行

```bash
python -m scripts.correct_file input.fit output.fit
python -m scripts.correct_file --inspect input.fit
```

## 自制样例（`samples/`）

由 `scripts/generate_samples.py` 生成（纯标准库的最小 FIT 编码器位于
`tests/fit_builder.py`）：

| 文件 | 内容 |
| --- | --- |
| `activity_with_correlation.fit` | 校时点前后的压缩时间戳、途中本地消息重定义、跨校时点的圈与 session、14 字节头 |
| `activity_no_correlation.fit` | 不含校时消息，12 字节头 |
| `bad_magic.fit` | 魔数错误（偏移 8） |
| `bad_header_size.fit` | 头长非法（偏移 0） |
| `bad_crc.fit` | 文件 CRC 错误 |
| `bad_truncated_record.fit` | 末条记录截断 |
| `bad_undefined_local_msg.fit` | 数据头引用未定义本地消息号 |

## 测试与验证

测试运行需要 Garmin 官方 SDK 与 fitparse（**仅测试期**依赖，运行镜像不安装）：

```bash
pip install -r requirements-dev.txt
PYTHONPATH=. pytest -q
python scripts/verify_with_garmin_sdk.py   # 用官方 SDK 解码更正结果
```

验证覆盖：

* 文件长度不变、仅时间相关字节/压缩头/CRC 变化（逐字节集合断言）
* 锁星前所有绝对时刻（含 `time_created`、`start_time` 等日期字段）平移正确
* 压缩头就地展开、锁星后首条记录携带完整时刻
* 跨校时点圈与 session 的 `total_elapsed_time` 重算
* 无校时消息原样返回、重复提交字节不变（幂等）
* 负 delta 的 uint32 回绕、`0xFFFFFFFF` 无效哨兵不被改写、delta 为 0 等边界
* 全部坏文件返回首个出错字节偏移，且服务在连续坏请求后仍可用
* 更正后的文件经 Garmin 官方 `garmin-fit-sdk` 21.141 解码零错误

> 备注：Garmin 官方 Python SDK 21.141 的解码器本身不支持压缩时间戳消息
> （命中即报 `Compressed timestamp messages are not currently supported`），
> 这正是本服务将压缩头就地展开为普通头的原因之一；fitparse 用于交叉验证
> 压缩头解码语义。

## 目录结构

```
app/
  fit_time.py   # FIT 解析、校验、校时引擎（纯标准库）
  server.py     # http.server 实现的校时 API（纯标准库）
scripts/
  generate_samples.py          # 生成 samples/ 下全部样例
  verify_with_garmin_sdk.py    # 官方 SDK 验证脚本
  correct_file.py              # 命令行入口
tests/
  fit_builder.py               # 最小 FIT 编码器（测试/样例专用）
  test_correction.py           # 引擎级测试
  test_server.py               # HTTP 端到端测试
samples/                       # 自制样例与坏文件
Dockerfile
docker-compose.yml
```
