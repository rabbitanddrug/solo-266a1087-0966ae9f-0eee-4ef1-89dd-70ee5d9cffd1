# 双麦 BWF 同步合成网页服务

主麦与环境麦同场录制的两份 **16 位单声道 BWF（RIFF PCM）**，在网页上指定
左、右轨后，按 BWF `bext.TimeReference` 对齐，下载一个普通 WAV 播放器也能
直接播放的 **16 位立体声 BWF**。

- 成片 `TimeReference` 取两路中**较早的开录位置**（两份文件同一天、同一时钟、
  同采样率，TimeReference 单位均为采样，可直接比较）。
- 成片时间轴从较早开录点开始，**覆盖到较晚一轨结束**。
- 两路原始采样在各自位置**按字节原样保留**；某一路未录制的区间在对应声道
  **补零**。不重采样、不做电平处理。
- 严格校验：**坏 RIFF/WAVE 签名、块声明越界、块头/填充截断、data 末帧奇数
  残缺**都会拒绝制作，返回/展示**文件名与字节偏移**，且不产出成片。
- 成片 RIFF 大小字段超过 32 位上限（`0xFFFFFFFF`，约 4 GiB）时报错。
- 解析与合成分块流式进行（固定 16 KiB 交错块、上传直接落临时文件），
  **服务端内存不随录音时长增长**。
- 每次请求使用独立临时目录，失败或完成后即清理；换一组文件可立即再次制作。
- 后端仅使用 **Python 标准库**，无第三方依赖；前端为原生 HTML/CSS/JS。

## 持久母带工作卷（按时间轴补录单轨）

单次合成为一次性下载；工作卷把母带**持久保存在服务端**，支持现场重录后的
单轨补录与版本管理。页面第 2 个卡片“持久母带工作卷”提供全部操作。

- **建卷（第 1 版）：** 指定左、右两份同采样率 16 位单声道 BWF（RIFF PCM），
  服务端把两路 PCM 抽取为不可变、按内容寻址的 blob，并写入第 1 版清单。
- **单轨补录：** 之后只选左轨或右轨，上传同规格补录件。先“校验并暂存”
  （坏签名、块越界、截断、末帧残缺、采样率不一致都会在此拒绝，**现行版不变**），
  再“确认补录”：按补录件 `TimeReference` 覆写该轨、保留另一轨；时间轴超出
  现行范围时自动扩轴补零，成片 `TimeReference` 取最早起点，确认后返回**递增版号**。
- **严格校验与上限：** 补录件沿用与单次合成完全相同的校验，错误返回文件名与
  字节偏移；成片超过 RIFF 32 位上限时报错且不产生新版。
- **页面信息：** 显示当前版号、总帧数、成片 TimeReference、**卷磁盘字节数**、
  成片大小与磁盘版本数；可下载普通 WAV 播放器可读的双声道 BWF（当前版或指定
  历史版），并可**在线整理空间**。
- **并发安全：** 慢下载期间可并发补录或整理。下载在响应开始前把“受理版本”
  渲染为私有临时文件并对该版加引用计数 pin，因此下载始终返回**发起时受理的版本**；
  整理只回收无 pin、无现行清单引用的 blob/历史清单，**整理期间确认的补录不会丢失**。
- **空间上限：** 无旧下载占用时，整理后卷占用不超过当前成片大小 **+ 1 MiB**
  （元数据余量）。
- **内存有界：** 上传流式落盘、PCM 抽取与成片渲染均按固定块处理，内存不随
  录音时长增长。
- **崩溃安全：** blob、版本清单、当前指针全部采用“临时文件 + 原子改名 +
  目录 fsync”。补录或整理中途被强停（SIGKILL/断电）后，挂原卷重启（可重复重启）：
  已确认版本完整可读，未确认的暂存写入与残缺临时文件一律不生效并被清理。
- **持久化：** Docker Compose 把命名卷 `gsb-bwf-data` 挂载到容器内 `/data`
  （`BWF_DATA_DIR`），容器重启/重建后工作卷与所有已确认版本保留。

### 工作卷 HTTP API

| 方法与路径 | 作用 |
| --- | --- |
| `POST /api/volumes` | multipart `left`、`right` 建卷，返回 `volume_id` 与第 1 版状态 |
| `GET /api/volumes` | 列出全部工作卷状态 |
| `GET /api/volumes/{id}` | 查询工作卷状态（版号、帧数、磁盘字节数、pin、暂存补录等） |
| `POST /api/volumes/{id}/punches` | multipart 字段 `side=left|right` + 一个补录文件；校验并暂存，返回 `punch_token`（不改变现行版） |
| `POST /api/volumes/{id}/punches/{token}` | 确认暂存补录，生成下一递增版本 |
| `DELETE /api/volumes/{id}/punches/{token}` | 放弃暂存补录 |
| `GET /api/volumes/{id}/download` | 下载当前版双声道 BWF |
| `GET /api/volumes/{id}/download/{version}` | 下载指定历史版（已被整理回收则 404） |
| `POST /api/volumes/{id}/compact` | 在线整理空间，返回释放/保留字节与保留版本 |

```bash
# 建卷
curl -s -F "left=@主麦.wav" -F "right=@环境麦.wav" \
  http://localhost:8000/api/volumes
# 暂存左轨补录（返回 punch_token，现行版不变）
curl -s -F "side=left" -F "file=@补录左.wav" \
  http://localhost:8000/api/volumes/<卷ID>/punches
# 确认 -> 递增版号
curl -s -X POST http://localhost:8000/api/volumes/<卷ID>/punches/<token>
# 下载当前版 / 历史版
curl -o master.wav       http://localhost:8000/api/volumes/<卷ID>/download
curl -o master-v1.wav    http://localhost:8000/api/volumes/<卷ID>/download/1
# 在线整理空间
curl -s -X POST http://localhost:8000/api/volumes/<卷ID>/compact
```

## 用 Docker Compose 启动（推荐）

```bash
docker compose up --build -d
```

启动后打开：

- http://localhost:8000 （主入口）
- http://localhost:8080 （同一服务的备用端口映射）

健康检查：

```bash
curl http://localhost:8000/healthz
# {"ok": true, "service": "gsb-bwf-merge", ...}
```

停止：

```bash
docker compose down
```

端口可用环境变量调整（宿主映射端口）：

```bash
WEB_PORT=9000 WEB_ALT_PORT=9090 docker compose up --build -d
```

> 容器内应用同时监听 `8000`（`PORT`）与 `8080`（`ALT_PORT`），compose 分别
> 发布到宿主的 `WEB_PORT`/`WEB_ALT_PORT`（默认 8000/8080）。

## 本地直接运行（无需 Docker）

需要 Python 3.11+（代码只用标准库）：

```bash
python3 server/server.py            # 默认 0.0.0.0:8000 与 8080
# 或
python3 server/server.py --port 8000 --alt-port 0
```

然后浏览器打开 http://localhost:8000 。

## 网页使用

1. 在“左声道轨（L）”选择/拖入左轨 BWF（例如主麦）。
2. 在“右声道轨（R）”选择/拖入右轨 BWF（例如环境麦）；可用“交换左右”互换。
   选择后会显示采样率、声道、位深与 TimeReference（客户端仅做预览，权威校验在服务端）。
3. 点击“开始合成并下载双声道 BWF”，浏览器会下载 `merged-stereo-bwf.wav`。
4. 若文件有问题，页面红色错误框会显示错误码、**文件名、出错偏移（十进制与
   十六进制）**和具体原因；修正后重新选择文件即可再次制作。

## HTTP API

`POST /api/merge`（也兼容 `/merge`、`/api/merge-stereo`），
`multipart/form-data`，两个文件字段：

| 字段名 | 含义 |
| --- | --- |
| `left` | 左声道文件 |
| `right` | 右声道文件 |

兼容策略：字段名含 `left/左/主麦/main` 等映射到左，含 `right/右/环境麦/ambient`
等映射到右；若字段名无法识别，则按 multipart 中文件出现顺序“先左后右”分配
（网页始终按 left、right 顺序提交）。

成功：`200`，`Content-Type: audio/wav`，`Content-Disposition: attachment;
filename="merged-stereo-bwf.wav"`，并带调试响应头
`X-Output-Frames`、`X-Time-Reference`、`X-Output-Bytes`、`X-Sample-Rate`、
`X-Left-Offset-Samples`、`X-Right-Offset-Samples`。

失败：`400`（或 `500`），JSON：

```json
{
  "ok": false,
  "error": {
    "code": "CHUNK_OUT_OF_BOUNDS",
    "message": "文件 bad.wav 偏移 36 (0x24) 处的块 'data' 声明……",
    "file": "bad.wav",
    "offset": 36,
    "offset_hex": "0x24"
  }
}
```

curl 示例：

```bash
curl -L -o merged-stereo-bwf.wav \
  -F "left=@主麦.wav" -F "right=@环境麦.wav" \
  http://localhost:8000/api/merge
```

## 命令行

```bash
python3 server/bwfmerge.py \
  --left 主麦.wav --right 环境麦.wav --out merged-stereo-bwf.wav
```

成功打印结果 JSON；校验失败时向 stderr 打印含 `file`/`offset` 的错误 JSON
并以退出码 1 结束，且不会写出成片。

## 对齐算法

设两路 `bext.TimeReference` 分别为 `TR_L`、`TR_R`（采样，同一时钟原点），
帧数为 `N_L`、`N_R`（data 字节数 / 2）：

```
t0        = min(TR_L, TR_R)                 # 成片 TimeReference / 时间轴起点
off_L     = TR_L - t0                        # 左轨首采样在成片中的帧位置
off_R     = TR_R - t0
out_frames = max(TR_L + N_L, TR_R + N_R) - t0
```

输出为 16-bit 立体声（每帧 4 字节），`bext.TimeReference = t0`，并写入标准
602 字节 `bext` 固定字段、16 字节 PCM `fmt ` 与 `data` 块；RIFF 大小
`= 4 + (8+602) + (8+16) + (8 + 4*out_frames)`，超过 `0xFFFFFFFF` 即拒绝。

## 目录结构

```
Dockerfile            仅基于 python:3.12-slim，无 pip 依赖，声明 /data 卷
docker-compose.yml    启动服务，发布 8000/8080，命名卷 gsb-bwf-data 挂到 /data
server/
  bwfmerge.py         BWF 解析、校验、对齐规划、流式交错合成、CLI（单次合成）
  volume.py           持久工作卷：内容寻址 blob、原子版本清单、补录、整理、
                      下载会话 pin、崩溃恢复、流式立体声渲染
  multipart.py        流式 multipart 解析（文件部件直接落盘）
  server.py           HTTP 服务、单次合成与工作卷路由、下载反压、临时目录生命周期
  web/                index.html / styles.css / app.js（单次合成）
                      + volume.js（工作卷前端），均为原生实现
tests/                夹具生成器 + 核心/HTTP/工作卷（含并发与 SIGKILL 恢复）测试
```

## 运行测试

```bash
python3 tests/test_core.py      # 62 项：对齐/原样保留/四类错误/RIFF 上限/内存/CLI
python3 tests/test_http.py      # 30 项：真实 HTTP 服务 + multipart 解析
python3 tests/test_volume.py    # 126 项：建卷/补录/校验/整理空间上限/引用计数 pin/
                                # 崩溃与 SIGKILL 恢复/慢下载并发/HTTP 端到端
```

## 实现说明（内存与健壮性）

- 解析阶段只读取 12 字节 RIFF 头与每个块头/所需字段，逐块校验边界；不把
  整个文件读入内存。
- 上传 multipart 以 64 KiB 块扫描 boundary，文件部件流式写入每请求私有临时
  目录，文本字段才保留在内存（限 1 MiB）。
- 合成按 4096 帧（16 KiB）分块：零初始化交错数组后，用 `array` 扩展切片以
  步长 2 把两路 mono 原样本散布到 L/R 槽位（C 级拷贝，值不经过任何转换），
  再写盘；Python 跟踪峰值实测约 1 MiB（200 万帧/轨用例）。
- 输出先写入临时文件并在全部校验/规划通过后才开始生成；任何校验错误都发生在
  响应头之前，因此错误始终是 JSON 而不会留下半成品下载。
