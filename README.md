# RLE 三分图服务（Streaming COCO RLE Trimap Service）

分割模型持续回传候选蒙版，修图师想先拿一块三分图（trimap）试抠发丝。
本服务接收**分块传入**的 UTF-8 JSON 数组，每个元素是一张 COCO 未压缩
RLE 蒙版；修图师可随时用前景点/背景点申请三分图，并按图号分次读取任意
矩形区域。纯 Python 标准库实现，无第三方依赖。

## 核心特性与对应约束

| 需求 | 实现方式 |
| --- | --- |
| 指定原图宽高后分块传入 JSON 数组 | `POST /sessions` 建会话；`POST /sessions/{id}/blocks` 逐块喂字节 |
| 每项是 COCO 未压缩 RLE，字段顺序不限 | 手写流式 SAX 解析器，按字段名识别 `size` / `counts`，与键序无关 |
| 同一字节前缀+标记下任意切分（含逐字节）结果一致 | 增量 UTF-8 解码器 + 流式 JSON 解析器，所有跨块状态仅 O(1) 缓冲 |
| 用当时已收完整且符合全部标记的蒙版制图 | 提交时快照当前蒙版集合；前景/背景点逐点过滤，全部满足才入选 |
| 一致保留前景/背景，有分歧标待定 | 像素值 `255` 前景 / `0` 背景 / `128` 待定 |
| 无匹配报错，否则返回图号 | 无匹配返回 `404`；成功返回 `image_no` |
| 按图号分次读取任意矩形，后续不改变旧图 | 每张图把标记与入选蒙版（偏移+游程数）冻结到独立文件，永不改写 |
| 编码/JSON/尺寸/游程错误或收尾截断即报错停收 | 解析失败置会话为 `failed`，后续块返回 `409` |
| 请求体不足 `Content-Length` 报 400 且不影响后续 | 每个块请求做事务快照；短包时回滚解析器、文件偏移与已提交蒙版，重发等价 |
| 任意切分 / 失败后重发结果一致 | 回滚恢复 UTF-8 续接字节、数字、转义与容器栈，重发任一块或合法后缀等价 |
| 上传暂停时仍可用已收齐蒙版制图 | 块内已提交蒙版立即可用；制图仅短暂持锁 |
| 已返回图号的未读区域保持原像素 | 每张图复制自己的游程文件，与 `masks.bin` 后续变化完全解耦 |
| 此前读完的有效蒙版仍可制图 | 失败只停止接收；已提交的蒙版仍可用于制图 |
| 内存不随原图像素数或蒙版数增长 | 蒙版落盘（`masks.bin`），流式游程扫描；内存只与块长、标记数、取图区域有关 |
| Docker Compose 启动 | 见下文 |

## 数据模型

- 蒙版：`{"size": [height, width], "counts": [r0, r1, ...]}`
  - `size` 必须等于建会话时声明的 `[height, width]`。
  - `counts` 为 COCO 列主序（Fortran order）未压缩 RLE，首段恒为背景
    （像素为 1 开头时首段补 `0`）。所有游程之和必须等于 `height*width`。
  - 仅允许 `size` / `counts` 两个字段，元素必须是扁平对象，标量必须是
    整数（布尔值显式拒绝）。
- 三分图像素：
  - 所有入选蒙版在该像素均为 1 → `255`（前景）
  - 所有入选蒙版在该像素均为 0 → `0`（背景）
  - 存在分歧 → `128`（待定）

## HTTP API

### 1. 建会话
```
POST /sessions
{"width": 1920, "height": 1080}
→ 201 {"session_id": "...", "width": 1920, "height": 1080}
```

### 2. 分块上传（可多次，块大小任意，可逐字节）
```
POST /sessions/{id}/blocks
Content-Type: application/octet-stream
Content-Length: <本块字节数>
<body: JSON 文档的任意连续字节片段>
→ 202 {"accepted_bytes": N, "mask_count": k}
```
所有块拼接后必须是一个完整的 JSON 数组文档。请求需带 `Content-Length`
（不支持 chunked transfer encoding）。**每个请求是一个事务**：若请求体在
`Content-Length` 之前结束（连接提前关闭），返回 `400`，该请求已喂入的
字节（包括其中已收完的整张蒙版）全部回滚，解析器精确回到请求开始前的
状态——即使停在数字、字符串或 JSON 转义中间。之后重发原块或改发任意
合法后续片段，行为都与该失败请求从未发生一致。游程/JSON/尺寸错误仍按
原规则使会话进入失败态并停止接收（该请求之前已提交的蒙版保留）。

上传暂停（请求体尚未传完、连接保持）时，本请求已收完的蒙版可以立即用于
`/trimaps` 制图。每张图都把自己的游程数据复制到独立文件，因此已经返回的
图号不会被之后的失败上传、回滚或新蒙版改变。

### 3. 收尾（检测截断 / 非法 UTF-8）
```
POST /sessions/{id}/finish
→ 200 {"status": "closed", "mask_count": k}
```
截断或编码错误返回 `400`，会话进入失败态并停止接收。

### 4. 申请三分图（可随时调用，无需先收尾）
```
POST /sessions/{id}/trimaps
{"foreground": [[x, y], ...], "background": [[x, y], ...]}
→ 201 {"image_no": 1}
```
- 标记点为整数 `[x, y]`，越界报错；前景/背景数组均可为空。
- 蒙版必须在所有前景点为 1、所有背景点为 0 才入选。
- 无任何蒙版入选 → `404 {"error": "no mask matches all marker points"}`。
- 图号在会话内单调递增；每张图永久冻结当时的标记与入选蒙版。

### 5. 按图号读取矩形区域（可多次、任意矩形）
```
GET /sessions/{id}/images/{n}?x=10&y=20&width=128&height=96
→ 200 {"image_no": n, "x":10, "y":20, "width":128, "height":96,
       "trimap": [0, 128, 255, ...]}
```
- `trimap` 为行主序（row-major）的 `width*height` 整数数组。
- 省略查询参数时默认读取整图。
- 区域越界或尺寸非法返回 `400`；图号不存在返回 `404`。

### 健康检查
```
GET /healthz → 200 {"status": "ok"}
```

## 内存有界性说明

- 解析阶段：UTF-8 解码器最多保留 3 个续接字节；JSON 解析器只保留当前
  token（带长度上限）和深度受限的栈，与文档总大小无关。游程边解析边以
  固定 4 KiB 缓冲写入 `masks.bin`，从不还原整图位图。
- 制图阶段：只在标记点（数量有上限 `RLE_MAX_MARKERS`）上做 O(1) 游程
  扫描；入选蒙版以 16 字节定长记录（游程偏移、游程数）冻结，并把对应
  游程数据流式复制进图片目录，内存只取决于标记数与单次复制缓冲。
- 取图阶段：为目标矩形（边长上限 `RLE_MAX_REGION`）分配像素缓冲，逐张
  蒙版流式扫描，内存只取决于矩形大小，与原图尺寸、蒙版总数无关。
- 上传阶段：请求体按 64 KiB 一块读取并直接解析；短包回滚只保留请求开始
  时的解析器状态（当前 token + 深度受限的栈），不随请求体长度增长。

## 本地运行（无需 Docker）
```bash
PYTHONPATH=app RLE_DATA_DIR=./data python3 -m rleservice
# 或
python3 main.py
```

## Docker Compose
```bash
docker compose up --build
```
数据持久化在命名卷 `rle-data`（容器内 `/data`）。

### 环境变量
| 变量 | 默认值 | 含义 |
| --- | --- | --- |
| `RLE_HOST` | `0.0.0.0` | 监听地址 |
| `RLE_PORT` | `8080` | 监听端口 |
| `RLE_DATA_DIR` | `/data` | 会话与蒙版落盘目录 |
| `RLE_MAX_MARKERS` | `10000` | 单次申请标记点上限 |
| `RLE_MAX_REGION` | `4096` | 取图矩形单边上限 |

## 端到端示例
```bash
SID=$(curl -s -XPOST localhost:8080/sessions \
  -d '{"width":3,"height":4}' | python3 -c 'import sys,json;print(json.load(sys.stdin)["session_id"])')

# 整块或任意切分上传等价；这里直接整块上传（counts 之和需等于 12）
curl -s -XPOST localhost:8080/sessions/$SID/blocks \
  -H 'Content-Type: application/octet-stream' \
  --data-binary '[{"size":[4,3],"counts":[0,2,2,2,2,2,2]}]'
curl -s -XPOST localhost:8080/sessions/$SID/finish

curl -s -XPOST localhost:8080/sessions/$SID/trimaps \
  -d '{"foreground":[[0,0]],"background":[]}'
curl -s "localhost:8080/sessions/$SID/images/1?x=0&y=0&width=3&height=4"
```

## 测试
```bash
PYTHONPATH=app python3 -m unittest discover -s tests -v
```
覆盖：UTF-8/JSON 任意切分等价、逐字节上传、字段顺序无关、各类编码/尺寸/
游程/截断错误、失败态保留已提交蒙版、标记过滤与无匹配、旧图不可变、矩形
读取、并发读安全，以及内存峰值不随像素数/蒙版数增长。
