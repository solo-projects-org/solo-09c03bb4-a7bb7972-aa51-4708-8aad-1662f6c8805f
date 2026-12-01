# 叠加图重建取图方案服务

巡天组场景:一张叠加图混入坏曝光,部分原片已离线。本服务在同一网格上登记
原片 / 叠加图及其所含原始曝光的整数权重,针对"旧图剔除坏曝光"的目标,从
当前**可读**的图中做有理数域上的**精确试算**,给出取图方案(图号 + 精确分数
系数,允许负系数即"减图"),并在方案签发前复核用图可读性。

技术栈:FastAPI + SQLite(标准库 `sqlite3`)+ `fractions.Fraction` 精确求解。

> 1.1 版新增**噪声方差标定与差图协方差查询**(见下文“噪声方差与差图协方差”),
> 支持对已登记曝光批量补录 / 更正方差、按版本续查、缺方差时只标受影响项为未知。

## 核心思路

把每张图看作曝光空间中的一个整数列向量 `v`(第 i 个分量 = 该图含第 i 个曝光
的权重)。指定旧图与要剔除的坏曝光后:

- **目标向量 t**:旧图权重中坏曝光置 0;网格内其余曝光(额外曝光)目标为 0;
- **候选图**:本网格全部可读图(含旧图自身,若仍可读——`旧图 − 坏曝光原片`
  往往是最省的方案);
- **求解**:`V·c = t` 在 **Q** 上精确求解(Gauss-Jordan 消元,`Fraction`
  运算,无浮点误差),自由变量取 0。组合后坏曝光与额外曝光权重必为 0,
  其余曝光精确保留旧图权重;
- **无解** → `422 no_solution`(无法重建);
- **签发**:复核方案全部用图仍可读,任一已下线 → `409 stale_plan`
  (退回重算);无关图下线不影响签发。已签发的方案是历史事实,重复签发幂等
  返回,不再复核。

## 快速启动(Docker Compose)

```bash
docker compose up --build
# 服务监听 http://localhost:8000 ,SQLite 数据持久化在命名卷 app-data(/data/app.db)
```

本地开发(不需要 Docker):

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
uvicorn app.main:app --reload        # 默认库文件 ./app.db,可用 DATABASE_PATH 覆盖
pytest                               # 运行测试
```

## 试跑

服务启动后执行端到端脚本(依赖 `curl`、`jq`,可用 `BASE` 覆盖地址):

```bash
./examples/requests.sh
```

脚本覆盖:登记网格/曝光/图 → 试算剔除坏曝光 → 用图下线后签发被退回(409)→
重新试算(自动改用减图)→ 无关图下线照常签发(200)→ 退回方案恢复 →
无解示例(422)→ 批量登记/更正方差(版本递增、仅变化项留档、无变化沿用上版)→
差图协方差批量查询(前减后、同图号即方差、缺方差项标未知、按版本续查)。

手工 curl 示例:

```bash
# 建网格、登记曝光
curl -X POST localhost:8000/grids -H 'Content-Type: application/json' -d '{"name":"field-1"}'
curl -X POST localhost:8000/grids/1/exposures -H 'Content-Type: application/json' \
  -d '{"labels":["E1","E2","E3"]}'

# 登记原片与旧叠加图(weights 为 {曝光标签: 非零整数权重})
curl -X POST localhost:8000/grids/1/images -H 'Content-Type: application/json' \
  -d '{"name":"orig-e2","kind":"original","weights":{"E2":1}}'
curl -X POST localhost:8000/grids/1/images -H 'Content-Type: application/json' \
  -d '{"name":"stack-old","kind":"stack","weights":{"E1":1,"E2":1,"E3":1}}'

# 下线上线
curl -X PATCH localhost:8000/images/1 -H 'Content-Type: application/json' -d '{"readable":false}'

# 试算:旧图剔除坏曝光 E2
curl -X POST localhost:8000/grids/1/reconstructions -H 'Content-Type: application/json' \
  -d '{"old_image_id":2,"bad_exposures":["E2"]}'

# 签发方案
curl -X POST localhost:8000/plans/1/issue
```

响应中每个方案项给出 `image_id`、`numerator`/`denominator` 及字符串形式的
`coefficient`(如 `"3/2"`、`"-1"`),均为精确分数。

## API 一览

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/grids` | 建网格(重名 409) |
| GET | `/grids/{id}` | 查网格 |
| POST | `/grids/{id}/exposures` | 批量登记曝光(幂等) |
| GET | `/grids/{id}/exposures` | 列曝光 |
| POST | `/grids/{id}/images` | 登记原片/叠加图及整数权重(未知曝光 422,重名 409) |
| GET | `/grids/{id}/images` | 列图 |
| GET | `/images/{id}` | 查图 |
| PATCH | `/images/{id}` | 更新可读状态 `{readable: bool}` |
| POST | `/grids/{id}/reconstructions` | 试算取图方案(无解 422 `no_solution`) |
| GET | `/plans/{id}` | 查方案 |
| POST | `/plans/{id}/issue` | 签发方案(用图下线 409 `stale_plan`) |
| POST | `/grids/{id}/calibrations` | 批量补录 / 更正曝光噪声方差(整批原子;仅变化项留档) |
| GET | `/grids/{id}/calibrations` | 列全部标定版本 |
| GET | `/grids/{id}/calibrations/{version}` | 查某版本的完整有效方差表 |
| POST | `/grids/{id}/covariances` | 批量查询差图协方差(精确十进制;可指定版本) |

## 噪声方差与差图协方差

巡天组联合拟合同一网格的多张差图,分开几次取协方差也可能要对同一批差图
查询,因此所有协方差查询都绑定同一版标定。相关接口如下。

### 登记 / 更正方差

`POST /grids/{id}/calibrations`,请求体 `{"entries":[{"exposure":"E1","variance":"0.25"}, ...]}`:

- **方差以非负十进制字符串提交**(如 `"0"`、`"1.5"`、`"0.125"`)。拒绝负号、正号、
  指数记法(`"1e-3"`)、空串及非字符串(JSON 数值 `1.5` 也会被拒),以免浮点误差。
  内部用 `Fraction` 精确表示,输出同样还原为精确十进制字符串(如 `1.50` → `1.5`)。
- **整批生效、整批原子**:任一项非法或曝光未登记,整批 422、不落任何改动。
- **仅新增或数值变化的方差进入新版本**:若无任何变化则不新建版本,返回 200 并沿用
  上版(`entries` 为空、`version` 与 `previous_version` 相同);有变化返回 201。
  版本档案只存增量,不重复存未变化项;每个版本下的“有效方差表”由该版本及更早
  版本的最新记录汇总而成。
- 响应含 `version`(生效后版本)、`previous_version` 与本次 `entries`(含
  `previous_variance`,新增项为 `null`)。

### 查询协方差

`POST /grids/{id}/covariances`。每项指定**两张差图**,每张差图由两个图号给出,
取**前图减后图**:对曝光 e,差图净权重 `d_e = w_前(e) − w_后(e)`(同一图号相减即
零图)。两张差图按净权重完全相同时(含同一图号两次),该查询即该差图的**方差**。

- 各曝光噪声独立,`Cov(D1,D2) = Σ_e d1_e·d2_e·σ²_e`。
- **只有同一曝光在两张差图里的净权重都非零时才参与计算**;任一侧净权重为 0 即
  跳过该曝光,也就不需要它的方差。
- **缺方差只把受影响项标为未知**:该项 `known=false`、`value=null`,并进入顶层
  `unknown_items`;缺失曝光列在 `missing_variances`(`needed_for` 为其受影响的项号)。
  其余项照常返回**精确十进制值**。
- 默认使用**当前标定**并在响应 `version` 返回版本号;请求可选 `version` 按该版本
  续查(历史版本永远可按原值复算,服务重启后亦然)。版本 0 表示“尚未标定”的基线。

请求项两种写法(同一项不可混用):

```jsonc
// 两张差图(A-B 与 C-D)
{"first": {"front_image_id": 1, "back_image_id": 2},
 "second": {"front_image_id": 3, "back_image_id": 4}}
// 扁平写法:两张差图都取 A-B,即查 Var(A-B)
{"front_image_id": 1, "back_image_id": 2}
```

## 测试

```bash
pytest        # 78 个用例:求解器单测 + API 端到端 + 标定/协方差(含精确十进制、版本档案、缺方差隔离)
```

## 设计取舍与已知限制

- 候选图包含旧图自身(若可读):允许"旧图 − 坏曝光原片"这类最省方案;
  旧图已离线时自动退化为用其他可读图重建。
- 多解时取自由变量为 0 的特解(确定性,按图号顺序选主元),不做"用图最少"
  等优化——可作为后续改进项。
- 图登记后权重不可变(只有可读状态可更新),保证已算方案不被悄悄改坏。
- SQLite 单写者,适合单实例部署;多实例/高并发需换外部数据库。
- 未做认证鉴权;曝光标签、图名按网格隔离,跨网格互不可见。
- 方差标定的精度上限:十进制字符串 ≤ 200 字符、小数位 ≤ 100 位;超限直接 422,
  避免超长输入拖慢精确运算。方差不可撤销(登记后只能更正);如需“撤销”请以更正形式
  填回原值以外的历史值,或后续增加显式删除语义。
- 协方差查询仅依赖已登记的图权重与标定,不要求图处于可读状态(与取图试算不同);
  这是有意为之——协方差是登记数据的函数,便于在离线图上复算。
