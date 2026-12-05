# Alamat 试点运维与交付验收

使用本指南导入已核验门口、启用商家、部署地址服务并验收。仓库附有合成样本和本地演示。真实试点需要独立核验过的 Taman 数据、商家登记来源和 Alamat HTTPS 网关。Google 补充检查默认在没有密钥或预算时停用。

## 服务与配置

| 服务 | 启动命令 | 默认端口 | 用途 |
| --- | --- | --- | --- |
| 地址服务 | `npm run addresses:server` | 8101 | Checker、Resolver、Code、认领和授权 |
| 地图工作台 | `npm run dev` | 5173，若占用以终端显示为准 | 本机查看地图、户位和采集结果 |
| Pitch 演示 | `npm run pitch:demo` | 4817 | 合成门牌读号与司机二维码演示 |
| MCP | `.addresses/bin/python server/address_mcp.py` | stdio | 启动在 MCP 客户端，调用地址服务 |

地址服务通过 Node 启动器读取现有的 `.env.local`。直接运行导入、认领 CLI 或 MCP 时，在各自进程环境里设置相应变量。密钥示例和运行方式见[接入教程](integration.md)。

| 环境变量 | 进程和用途 | 默认值或启用条件 |
| --- | --- | --- |
| `ALAMAT_ADDRESS_DB` | 地址服务与运营 CLI 使用的 SQLite 文件 | `.addresses/registry.sqlite3` |
| `ALAMAT_PUBLIC_ORIGIN` | 地址页比较浏览器来源，CLI 用于生成邀请 | 地址服务本机根据上游 Host 形成 HTTP 来源，CLI 默认 `http://127.0.0.1:8101`。外部部署明确设置 HTTPS 来源 |
| `ALAMAT_BETA_CLAIMS` | 值为 `1` 时，第一方申请使用本地检查，接受试点地址及已纳入补充入口资料流程的采集街道 | 其他值沿用原有认领准入。Beta demo 设为 `1` |
| `ALAMAT_RESOLVER_TOKENS` | 地址服务允许的 Bearer 密钥，逗号分隔 | 未配置时，两个可信接口返回 503 |
| `ALAMAT_CHECKOUT_SITES` | 地址服务的商家 JSON 配置 | 空对象，站点须先登记 |
| `GOOGLE_ADDRESS_VALIDATION_API_KEY` | Google 邮寄地址补充检查 | 空，密钥仅供服务端 |
| `ALAMAT_GOOGLE_DAILY_LIMIT` | 商家 Address Validation 的每日请求预算 | `0`，正整数配合密钥启用 |
| `ALAMAT_SURVEY_DB` | Google 沿街调查的共享任务与请求账本 | `.addresses/google-survey.sqlite3`。框选单独计量，正式试跑及整区调查分别对 Google 和 OpenAI 执行 300 次累计限额 |
| `ALAMAT_ADDRESS_DB` | 正式门口库；空库验收可指定独立文件 | `.addresses/registry.sqlite3` |
| `ALAMAT_GOOGLE_QUOTA_DB` | 保存 Google 日用量的 SQLite 文件 | 地址库同目录的 `google-validation-usage.sqlite3` |
| `ALAMAT_RESOLVER_TOKEN` | MCP 调用可信 HTTP 接口的一个 Bearer 密钥 | 必填 |
| `ALAMAT_RESOLVER_URL` | MCP 使用的完整解析 URL | `http://127.0.0.1:8101/v1/addresses/resolve` |
| `ALAMAT_CHECKER_URL` | MCP 使用的完整检查 URL | 同源的 `/v1/addresses/check`，标准解析路径的网关前缀会沿用 |
| `OPENAI_API_KEY` | 工作台照片读号的视觉服务 | 空时尝试本地 OCR |
| `VITE_GOOGLE_MAPS_API_KEY` | Google 卫星＋街名、街道图及在线街景的浏览器密钥 | 可在地图界面配置 |
| `ALEPH_DASHBOARD_ORIGIN` | Vite 转发采集 API 的目标 | `http://127.0.0.1:8100` |
| `ALAMAT_DEMO_HOST`、`ALAMAT_DEMO_PORT`、`ALAMAT_DEMO_ORIGIN` | Pitch 监听和二维码 URL | `127.0.0.1`、`4817`、按监听地址推导 |
| `ALAMAT_DEMO_PYTHON` | Pitch 读牌的 Python 解释器 | 项目的 `.addresses/bin/python` |

配置一个站点时，键是公开的 `siteId`。`origins` 必填，精确匹配协议、主机名和端口。Code 功能要求 `alamatCode: true` 和非空 `name`。可为站点设正整数 `checksPerMinute`，默认 120。Checker 和 Code 开始各有一组一分钟限额。Code 领取轮询独立使用 `checkoutPollsPerMinute`，默认每分钟 600 次。第一方认领接口另有每分钟 240 次的服务进程限额。Google 预算在 UTC 日切换。第一方认领与可信 Checker 使用全局预算。商家的 Checker 提交和地址申请共用 `googleDailyLimit`，每次补查同时扣除全局和站点预算。

```json
{
  "store-a": {
    "origins": ["https://store-a.example"],
    "name": "Store A",
    "alamatCode": true,
    "checksPerMinute": 120
  }
}
```

## 导入核验门口

1. 从 [JSON 样例](../test/fixtures/address-pilot.json) 建立内部审核清单。用街景、读牌或现场记录核对门牌归属，记录门口和可达进路。
2. 在 `coverage` 填马来西亚 Taman 名称、五位邮编和可选的 `aliases`。如需声明国家，可加 `countryCode: "MY"`。`streets` 列出街道规范名和别名。街道条目至少一个。
3. 在 `addresses` 记录稳定且唯一的 `addressId`、`street`、字符串 `houseNumber`。门牌为 1–8 位数字，可带一个字母后缀。核验完成才填写 `verification`。

   ```json
   {
     "entrance": {"lat": 0.01005, "lng": 0.01},
     "approachStreet": "Jalan Belakang",
     "evidence": {
       "source": "field_check",
       "checkedAt": "2026-11-26T10:00:00+08:00"
     }
   }
   ```

   `source` 可用 `field_check`、`resident_confirmation` 或 `reviewed_imagery`。核验时间须含时区。不同候选的同街同号记录使用各自的 ID 保存，解析会要求复核。
   门口已核验且实拍获准使用时，在 `verification` 新增 `"entranceMedia": {"assetKey":"opaque-photo-key","kind":"photo","visibility":"resident"}`。把已去除个人信息的 WebP 存为 `ALAMAT_ENTRANCE_MEDIA_DIR/opaque-photo-key.webp`，单张最多 4 MiB。每个素材键只绑定一户。明确批准首页展示时才使用 `public`。其余门口省略图片记录。
4. 将地址服务和运营 CLI 指向同一数据库，从仓库根目录导入。

   ```sh
   .addresses/bin/python server/import_addresses.py /absolute/path/to/reviewed-pilot.json
   ```

导入在一个事务里替换地址快照，保留已发码记录及其绑定。门口坐标或司机进路校正后，用原 `addressId` 重导入。不同 Taman 或邮编使用各自的试点库。当前代码空间和唯一约束以部署使用的数据库为准。获准对外共享的数据进入商家试点。

## 处理申请与撤销

```sh
.addresses/bin/python server/alamat_pilot.py pending
.addresses/bin/python server/alamat_pilot.py invite REQUEST_ID RESIDENT_ID ADDRESS_ID
.addresses/bin/python server/alamat_pilot.py revoke RESIDENT_ID
```

`pending` 按行输出待审核地址申请，可用 `request_id` 对照用户页面和 `address_id` 匹配结果。核对住户身份、门口归属和唯一性后再执行 `invite`，将输出的确认链接交给该住户。运营为同一个人沿用同一不透明 `RESIDENT_ID`。再次签发同一申请的确认链接会替换旧链接。住户换设备后可在商家凭原码产生恢复申请。运营重新核对本人和原门口的绑定后，用同一个住户 ID 签发确认链接。`revoke` 清理该住户的会话和邀请，并作废其未领取授权。

地址输入在确认或审批后清理。未处理的地址申请在 7 天后停止可用，地址服务在后续新申请时清理过期申请。授权领取后移除其待领取地址快照。备份包含持久码和住户关系，应保存在受限位置。

## HTTPS 网关

```mermaid
flowchart LR
    Store["已登记的商家浏览器"] --> TLS["Alamat HTTPS 网关"]
    Resident["住户浏览器"] --> TLS
    Partner["可信服务端或 MCP"] --> TLS
    TLS -->|"公开路由白名单及上游 Host"| Local["127.0.0.1:8101"]
    Local --> Registry[("持久化试点 SQLite")]
    Local -->|"启用时"| Google["Google Address Validation"]
    Workbench["本机地图"] -->|"仅本机工作台与采集"| Local
    Local --> Survey[("逐户调查 SQLite 与证据文件夹")]
```

网关转发下列路由，保留浏览器的 `Origin`，让 Host 匹配 `127.0.0.1:8101`。住户页使用 `ALAMAT_PUBLIC_ORIGIN` 对应的同一个 HTTPS 域名加载页面和 API。保留 `Set-Cookie`，让地址服务管理 CORS 和缓存头。

| 请求 | 接入方 |
| --- | --- |
| `GET /v1/checkout.v1.js` | 商家加载脚本 |
| `GET /alamat/entrance-preview.js`、`GET /v1/claim/entrance-media/{assetKey}` | 门口预览与受控图片。网关保留 Cookie，图片响应不缓存 |
| `GET /`、`GET /merchants`、`GET /alamat/beta.css`、`GET /alamat/beta.js`、`GET /alamat/gates-night.webp`、`GET /alamat/scan-mark.webp` | Beta 首页与商户安装页 |
| `GET /alamat/address`、`GET /alamat/address.js`、`GET /alamat/entrance-review.js` | 住户交互 |
| `POST /v1/claim/{preview,start,status,confirm,approve,entrance-evidence,delivery-details}` | Alamat 第一方页面。入口证据允许 12,000,000 字节，其他请求体保持 4096 字节 |
| `OPTIONS`、`POST /v1/checkout/{siteId}/check` | 已登记商家浏览器 |
| `OPTIONS`、`POST /v1/checkout/{siteId}/alamat/{start,redeem}` | 启用 Code 的已登记商家 |
| `POST /v1/addresses/{check,resolve}` | 可信服务端和 MCP，保留 `Authorization` |

逐户工作台的 `/api/surveys`、`/survey-evidence/` 和 Pitch 演示端口留在本机使用。网关访问日志记录状态和耗时即可。请让原始地址、确认链接、Cookie、令牌和门口快照留在业务数据路径中。上线 Google 前，用获准的马来西亚样本检查误报，并配置项目配额。邮编数据来自 MCMC，Google 提交建议仅用于当次输入。 [MCMC 数据](https://data.gov.my/data-catalogue/poskod) · [Google 数据政策](https://developers.google.com/maps/documentation/address-validation/policies)

## 备份与恢复

持久卷保存完整的 SQLite 地址库，合成样本和审核快照用于导入与验收。生产备份用 SQLite 的在线备份功能，这样地址记录、永久码和住户关联可以一起恢复。

```sh
sqlite3 "$ALAMAT_ADDRESS_DB" ".backup /absolute/path/to/alamat-pilot-backup.sqlite3"
sqlite3 /absolute/path/to/alamat-pilot-backup.sqlite3 'PRAGMA integrity_check;'
```

在隔离环境恢复到新文件，跑已发码的解析用例，再用已验证的备份切换生产服务。恢复较早快照会把尚未过期的会话或授权一起还原。上线前核对这个时间范围内已撤销的住户和已消耗的授权。若要沿用 Google 当日预算，备份它的独立用量数据库。

## 交付验收

| 检查 | 通过标准 |
| --- | --- |
| 地址检查 | 合成样本的漏门牌和邮编城市冲突给出正确字段级提示。Google 停用时本地可用 |
| 核验解析 | `28` 和 `28A` 各自解析，邻户及进路校验一致。未核验记录返回待复核 |
| 官网认领 | 在 8101 输入地址并查看覆盖结果。用户申请后由运营核验和签发邀请，回访可看到已保存的码。区外地址只显示覆盖提示 |
| 插件回填 | 商家采用安装页脚本，授权前配送栏为空。批准后回填街道、Taman、邮编、城市和州，Continue 提交这些表单值 |
| 商家 A 与 B | A 得到本单授权，B 用同一码取得独立授权。各店的 `checkoutRef` 不同 |
| 权限和过期 | 无住户确认时只有状态。跨店、越来源、重复和过期领取均得不到门口数据 |
| 持久化 | 重新启动和导入同一门口后码保持一致。已发码 ID 无法重新分配到另一户 |
| Agent 契约 | HTTP 和 MCP 返回相同结构，成功解析已发码记录包含 `alamatCode` |
| 国家限制 | 国外和国家无法确认的输入不能创建申请，商家脚本不提供绕过选项 |
| 异常处理 | 提交时若 Checker 暂不可用，表单提示稍后重试。用户取消授权或授权过期后，可提交手填地址，提交时重新检查 |

```sh
npm test
.addresses/bin/python -B -m unittest discover -s server -p 'test_address*.py'
.addresses/bin/python -B -m unittest discover -s server -p 'test_alamat_codes.py'
.aleph/venv/bin/python -B -m unittest discover -s server -p 'test_capture_server.py'
```

地址回归测试启动临时 loopback HTTP 服务并使用 MCP 客户端。浏览器人工验收按[两商家教程](integration.md)执行。试点上线后，根据网关状态和 `alamat:address-authorized` 事件观察请求和授权成功率，按需检查 401、403、410、429 与 503 的原因。工程侧故障对照[接口参考](api.md#http-错误)和[接入故障](integration.md#接入故障)。
