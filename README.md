# 合同审查台

本地NLP模型根据合同条款段落判断风险级别与缺失条款，展示判断依据并将模糊条款交给人工复核。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   └── app/store.py          内存数据仓库与示例数据
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 合同登记 | `contract` | 合同 | 合同编号、合同名称、签约主体 |
| 条款抽取 | `clause` | 条款 | 条款编号、条款内容、条款分类 |
| 风险模型 | `risk_model` | 风险模型 | 模型版本、训练样本、准确率值 |
| 风险评估 | `risk_result` | 风险评估 | 评估编号、条款编号、风险等级 |
| 人工复核 | `review` | 人工复核 | 复核编号、原评估结果、复核意见 |
| 条款模板 | `template` | 条款模板 | 模板名称、条款分类、标准表述 |
| 缺失条款 | `gap` | 缺失条款 | 合同编号、缺失类型、影响程度 |
| 签约主体 | `party` | 签约主体 | 主体名称、信用等级、历史纠纷 |
| 期限管理 | `deadline` | 期限 | 期限编号、起算日期、截止日期 |
| 修订记录 | `amendment` | 修订记录 | 修订编号、修订内容、修订原因 |
| 关键词库 | `keyword` | 关键词 | 关键词、风险权重、匹配模式 |
| 训练样本 | `train_data` | 训练样本 | 样本编号、条款原文、标注结果 |
| 版本比对 | `compare` | 版本比对 | 比对编号、源版本号、目标版本 |
| 法规库 | `statute` | 法规 | 法规编号、法规名称、发布单位 |
| 纠错反馈 | `feedback` | 纠错 | 纠错编号、原预测项、正确结果 |
| 义务矩阵 | `obligation` | 义务矩阵 | 义务编号、责任主体、义务内容 |
| 违约金条款 | `penalty` | 违约金 | 条款编号、触发条件、计算方式 |
| 历史合同 | `history` | 历史合同 | 合同编号、合同摘要、履行状态 |
| 批量审核 | `batch` | 批量审核 | 批次编号、合同数量、审核进度 |
| 审核报告 | `report` | 审核报告 | 报告编号、合同编号、风险汇总 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 风险事务边界与办理回执（S11 重构）

风险评估登记、确认与条款分类交付共用同一套事务与状态规则：

- **单一事务边界**（`app/store.py`）：一次写事务持有一个 SQLite 连接
  （`BEGIN IMMEDIATE`），事务内触碰的所有模块 JSON 快照在提交时原子写回。
  条款登记与其自动风险载荷（`app/workflow.py: deliver_clause`）要么一起提交，
  要么一起回滚；失败写入不会留下半截数据。
- **业务写入与回应边界分离**：路由（`app/routers/resource.py`）只取参、解析
  `Idempotency-Key` 头并把 `WriteOutcome` 回应出去；事务、状态流转、幂等与
  台账全部在 `app/services/base.py` 与 `app/workflow.py`。成功响应只报告已提交
  的记录与回执；回滚的写入返回 `ok:false` 和失败回执。
- **办理事务台账**（`app/ledger.py`，表 `handling_records`）：每次登记/交付/
  确认/换件/重试都留一条回执，记录 `record_kind`（`model_auto` 条款交付的模型
  结论 / `manual` 独立人工登记 / `attachment` 换件）、目标记录 id 与编号、
  动作前后状态、`request_key`（幂等）、`delivery_id` 与 `parent_receipt_id`
  （失败→重试→冲突→接续的链路）。
  - `GET /api/handlings`（同义 `/api/transactions`、`/api/receipts`、
    `/api/risk-transactions`）支持按模块、目标、类别、键、交付链过滤；
  - `GET /api/handlings/{receipt_id}` 查单条；
  - `POST /api/handlings/{receipt_id}/retry` 从原办理动作原样恢复；
  - `POST /api/handlings/{receipt_id}/continue` 原文换件后基于最新原文接续办理；
  - `GET /api/risk_result/{entry_id}/trace` 看某条风险评估的完整办理链。
- **幂等与丢回执**：确认请求按 `模块+记录+动作` 派生确定性键（也可用
  `idempotency_key` 字段或 `Idempotency-Key` 头）。首次提交成功但回应中断后，
  重放返回原已提交回执（`replayed:true`）并追加一条重放审计，不重复改状态；
  同一次条款交付的重试不会登记第二份自动结论。确认只按具体记录 `id` 办理，
  同条款编号的模型结论与人工判断（同号别项）各自独立、互不消费。
- **原文换件冲突**（`app/sources.py`，表 `source_versions`）：换件只追加新版本
  （条款级 `合同编号+条款编号`，缺省回退合同级），不改写历史请求依据。
  旧请求重试时若其原文指纹对应已被替换的旧版本/旧失败办理，返回
  `conflict=source_replaced` 并给出接续端点；旧操作仍可经台账回查，
  但不会用旧分数给新附件生成评估。文本未改的其他失败登记可正常重试。
- **字段与格式不变**：六个业务字段、必填校验、动作表、状态顺序、风险等级
  （高/中/低/未知）与 `置信度值` 字符串格式（如手工 `0.500` 原样保存）均保持
  原行为；溯源信息使用 `_record_kind`、`_text_hash` 等下划线元数据键附加。
- **故障注入接缝**（`app/faults.py`）：验收可进程内 `faults.arm("risk_payload_write", 1)`、
  设置 `WORKBENCH_FAULT=risk_payload_write:1`，或调用
  `POST /api/testing/faults/arm|reset`、`GET /api/testing/faults`
  在自动分类落库临界或回应边界（`response_send`）制造一次失败/中断。
- **验收测试**：`backend/tests/test_s11_risk_transactions.py` 把上述端到端场景
  （含并发原子性、失败恢复不撤销已成功确认）固化为 9 个用例；
  `cd backend && .venv/bin/pytest tests/ -q` 可运行全部 17 个测试。
