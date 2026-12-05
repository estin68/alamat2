# Alamat 接口参考

地址服务默认监听 `http://127.0.0.1:8101`。试点通过 HTTPS 网关接入。导入 [OpenAPI 3.1 契约](address-resolver.openapi.json) 可在 API 客户端查看请求和响应类型。商家复制代码和 Agent 配置见[接入指南](integration.md)。

## 接入方式

地址引擎仅接受马来西亚地址。`countryCode` 可选，格式为两位字母，例如 `MY`。明确的国外国家字段或自由文本提示会优先拒绝。无法确认属于马来西亚时，Checker 请求补充国内邮编、地区或国家信息。

| 调用方 | 入口 | 权限 |
| --- | --- | --- |
| 可信服务端、MCP | `POST /v1/addresses/check`、`POST /v1/addresses/resolve` | `Authorization: Bearer <token>` |
| 商家网页 | `GET /v1/checkout.v1.js`，以及下列 `/v1/checkout/{siteId}/...` | 脚本可公开加载。POST 和预检要求精确匹配已登记的 `Origin` |
| Alamat 地址页 | `GET /alamat/address`、`GET /alamat/address.js` 与下列 `/v1/claim/...` | POST 要求 Alamat 第一方 `Origin`。读取核验详情或批准订单还需要合法的住户会话 |

v1 POST 使用 `Content-Type: application/json`，请求体上限 4096 字节。业务状态如 `pending`、`not_found` 均用 HTTP 200 返回。JSON 响应设置 `Cache-Control: no-store`。部署时让网关将上游 Host 设为 `127.0.0.1:8101`。浏览器由自身发送 `Origin`，服务端 Bearer 请求通常无需该头。

## 地址引擎与 MCP

MCP stdio 提供 `check_address` 和 `resolve_address`。两者透传对应 HTTP 参数，返回同一 JSON 结构作为工具的结构化结果。HTTP 错误由 MCP 转为工具错误。

### 检查地址

`POST /v1/addresses/check`

```json
{
  "address": "28A Jalan Murni 3",
  "postcode": "43000",
  "city": "Ipoh",
  "mode": "quick"
}
```

| 字段 | 含义 |
| --- | --- |
| `address` | 必填，包含文字或数字，最长 500 字符 |
| `postcode` | 可选，最长 20 字符。马来西亚邮编以五位字符串检查，保留前导零 |
| `city`、`state` | 可选字符串，各最长 100 字符 |
| `countryCode` | 可选，两个字母，Alamat 支持 `MY` |
| `mode` | `quick` 默认使用本地规则。启用 Google 后，`submit` 可作一次补充检查 |

```json
{
  "status": "confirm",
  "source": "local",
  "issues": [
    {
      "field": "city",
      "code": "postcode_locality_mismatch",
      "message": "Check that the postcode, city and state match."
    }
  ]
}
```

| `status` | 建议处理 |
| --- | --- |
| `ok` | 本次检查通过。可继续处理用户输入 |
| `fix` | 向用户指出缺项或明确冲突 |
| `confirm` | 展示疑似错误或可选的 `suggestedAddress`，把选择交给用户 |
| `unverified` | 证据不足，或补充校验暂不可用。若有 `country_unverified`，须补充马来西亚地址信息 |

`source` 为 `local` 或 `google`。每条问题包含 `field`、`code` 和 `message`。国家问题使用 `field: "countryCode"`，代码为 `unsupported_country` 或 `country_unverified`。这两种结果都要求结账暂停，直到补齐可核对的马来西亚地址信息。`countryCode: "MY"` 和地址末尾的 `Malaysia` 仅代表申报国家。Google 返回的国家成分缺失、可疑或由系统推断时，也返回 `country_unverified`。商家浏览器可调用 `POST /v1/checkout/{siteId}/check`，请求和成功响应结构相同。Google 调用失败或预算用完时保留本地检查，并可能追加 `google_unavailable`。

结账还会拦截 `invalid_postcode`、`conflicting_postcode`、`postcode_locality_mismatch`、`pilot_city_mismatch` 和 `pilot_state_mismatch`。出现这些问题时，请用户更正城市、州或邮编后重新检查。

### 解析已核验门口

`POST /v1/addresses/resolve`

```json
{"address":"Jln Murni 3, No. 28, Seri Murni","countryCode":"MY"}
```

```json
{
  "status": "resolved",
  "addressId": "demo_28",
  "address": {
    "houseNumber": "28",
    "street": "Jalan Murni 3",
    "locality": "Taman Seri Murni",
    "postcode": "43000",
    "countryCode": "MY"
  },
  "entrance": {"lat": 0.01005, "lng": 0.01},
  "approachStreet": "Jalan Belakang",
  "evidence": {"source": "field_check", "checkedAt": "2026-11-26T10:00:00+08:00"}
}
```

上面是[合成试点记录](../test/fixtures/address-pilot.json)。地址可以包含与试点邮编一致的城市和州。完成发码后，成功结果还会包含 `alamatCode`。门口坐标是 WGS84。`street` 是邮寄地址中的街道，`approachStreet` 是司机实际进路。

| `status` | 与调用方相关的字段 |
| --- | --- |
| `resolved` | `addressId`、`address`、`entrance`、`approachStreet`、`evidence`，已发码时还有 `alamatCode` |
| `needs_clarification` | `reason` 和英文 `question`。`missing_pilot_area` 表示需要补充 Taman 或邮编。`postcode_locality_mismatch` 表示城市或州与试点邮编冲突。补充或更正地址后重查 |
| `needs_verification` | `address` 和 `reason`。`conflicting_records` 为同址冲突，`entrance_or_approach_unverified` 为门口或进路待核验 |
| `not_found` | `reason` 为 `no_match`、`out_of_coverage` 或 `unsupported_country` |

## 商家结账接口

站点 ID 长 1–64 字符，可用字母、数字、下划线和连字符。Code 路由要求站点启用 `alamatCode` 并配置商家名称。三条 POST 路由均支持对应路径的 `OPTIONS`。匹配的预检返回 204，允许从登记来源用 `Content-Type` 发送 POST，预检缓存 600 秒。

| 路径 | 请求 | 成功响应 |
| --- | --- | --- |
| `POST /v1/checkout/{siteId}/check` | Checker 参数 | Checker 结果 |
| `POST /v1/checkout/{siteId}/alamat/start` | 地址对象，或 `{"code":"ALM-1234-5678-M"}`，或 `{}` | `requestId`、`viewToken`、`checkoutToken`。带地址时还返回 `issues` |
| `POST /v1/checkout/{siteId}/alamat/redeem` | `{"checkoutToken":"<opaque-token>"}` | `{"status":"pending"}` 或一次性的 `released` 结果 |

`start` 只接受一种输入。地址对象可同时传邮编、城市、州和 `countryCode`。结账及官网的地址申请都会执行国家检查。Google 已启用且预算可用时，可补查邮寄地址。国外地址或国家无法确认时返回 422，申请不入库。`{}` 表示使用 Alamat 第一方会话中已保存的门口。码匹配忽略大小写，可省略组间分隔符。直接调用的客户端在 Alamat 域名打开 `/alamat/address#request=<viewToken>`，并把 `checkoutToken` 留在商家的当前结账会话。两者都是私密的短期凭证。

新码采用 `ALM-XXXX-XXXX-C`，已发的 `ALM-XXXX-XXXX` 码继续可用。字符表为 `0123456789ABCDEFGHJKMNPQRSTVWXYZ`。取 8 个码字符在表中的索引，从 0 开始，依次乘以 `1, 3, 5, 7, 9, 11, 13, 15`。将总和对 32 取余，以余数作为校验字符的索引。格式错误返回 400 `invalid_alamat_code`，校验字符错误返回 400 `invalid_code_checksum`。通过校验后仍需对应住户单独授权本单。

授权前，商家只会得到 `pending`。授权后首次领取返回以下形状。示例中的码、编号和坐标均为合成值。

```json
{
  "status": "released",
  "checkoutRef": "9a897f46cad30001",
  "alamatCode": "ALM-1234-5678-M",
  "address": {
    "houseNumber": "28",
    "street": "Jalan Murni 3",
    "locality": "Taman Seri Murni",
    "postcode": "43000",
    "city": "Kajang",
    "state": "Selangor",
    "countryCode": "MY"
  },
  "entrance": {"lat": 0.01005, "lng": 0.01},
  "approachStreet": "Jalan Belakang"
}
```

`checkoutRef` 等于 `start` 返回的 `requestId`。授权绑定站点、来源和该次请求，最长 15 分钟，且受原请求到期时间限制。重复领取、令牌无效、过期和解绑后未领取均返回 410。CORS 只约束浏览器来源，实际领取还需要匹配的随机 `checkoutToken` 和住户授权。

邮编资料有唯一城市和州时，授权快照同时包含 `address.city` 和 `address.state`。这两个字段可省略。`address.locality` 仍表示 Taman 等地区，`approachStreet` 表示司机进路。

授权快照还可包含 `deliveryDetails.recognitionHint`（认门提示）及 `deliveryDetails.handoffNotes`（住户交付说明）。导航应使用 `entrance.lat` 和 `entrance.lng`。门口或进路在授权后变更时，原授权失效，需要重新授权。

## Alamat 地址页接口

这些路由由托管页调用。POST 的 `Origin` 必须等于 `ALAMAT_PUBLIC_ORIGIN`。本机可省略配置，默认使用地址服务的 loopback 来源。

| POST 路径 | 请求 | 成功响应 |
| --- | --- | --- |
| `/v1/claim/preview` | 与 `start` 相同 | `status`、`issues`，可申请或待核验时返回标准邮寄地址 |
| `/v1/claim/start` | `address`，可选 `postcode`、`city`、`state`、`countryCode` | `requestId`、`viewToken`、`issues` |
| `/v1/claim/status` | `{"viewToken":"<opaque-token>"}` 或 `{}` | 指定申请的状态，或当前住户的已保存地址 |
| `/v1/claim/entrance-evidence` | `viewToken` 加 `pin: {lat, lng}` 或加 Base64 `photo` | `pending_review` 和证据类型 `pin` 或 `photo` |
| `/v1/claim/confirm` | `{"invite":"<opaque-token>"}` | `alamatCode`、新的 `viewToken`，并设置 `alamat_resident` Cookie |
| `/v1/claim/delivery-details` | `recognitionHint` 与 `handoffNotes`，分别最多 200 与 240 字符，空字符串清除住户填写的内容 | 已确认住户可修改自己门口的提示。返回 `deliveryDetails` |
| `/v1/claim/approve` | `{"viewToken":"<opaque-token>"}` | `{"status":"approved"}`，要求住户 Cookie 与本次结账匹配 |

`preview` 只用本地资料，申请记录在显式调用 `start` 时创建。Beta 接受 `eligible`、`needs_review` 和 `entrance_details_needed`，分别表示已入试点、待核验及已找到采集街道但入口待确认。`needs_correction`、`out_of_coverage` 和 `unsupported_country` 同时带 `reason`。使用 `ALAMAT_BETA_CLAIMS=1` 时，`start` 在写入前重查准入，其他结果返回 422。

带 `viewToken` 的状态请求返回申请状态、`requestId` 与 `merchantName`，官网申请的商家名为 `null`。街道已找到时，`entrance_details_needed` 带申请地址与 `streetMap`。地图坐标顺序为经度、纬度。提交后返回 `pending_review` 和证据类型，等待核验。只有资格匹配的住户会话可看到 `alamatCode`、已核验的 `entrance` 和 `approachStreet`，状态为 `ready` 或 `approved`。发送 `{}` 时返回 `none` 或已保存的 `ready` 详情。

`streetMap.bounds` 是全街视图。引擎有可用地图参照时，同时返回 `focusBounds` 和 `location`。`location.kind = street_reference` 指街景中读到的门牌参照，`location.houseNumber` 可能与申请门牌不同。这个近似坐标用于预先定位地图。对有地图覆盖的已核验住户主页，若没有可用的入口实拍，则返回 `verified_entrance`，以核验后的入口坐标放置标记。

地图标记须在高亮街道附近。照片支持 JPEG、PNG 或 WebP，原图最大 8 MiB，提交时去除图片元数据。两种方式选一，首次成功提交保留，重复提交返回已有状态。运营可用 CLI 读取证据，HTTP 状态只返回类型。无效证据返回 422，请求不可用返回 410。

官网预览和第一方申请状态可返回 `entrancePreview`，其中包含标准地址及可选的 `image: {url, kind: "photo"}`。未授权时只包含经批准可公开的图片。住户专用照片由同源 `GET /v1/claim/entrance-media/{assetKey}` 逐次验证会话归属。缺文件、撤回或权限不匹配均返回 404。商家授权与 Resolver 响应不携带图片记录。

确认链接有效 24 小时并限用一次，原申请也必须有效。确认操作轮换旧 `viewToken`。住户 Cookie 有效 30 天，属性为 `HttpOnly`、`SameSite=Lax`、`Path=/v1/claim`，HTTPS 配置下还会设置 `Secure`。申请最长有效 7 天。发码、重新导入和撤销的操作见[试点运维](operations.md)。

## HTTP 错误

| HTTP | 一般原因 |
| --- | --- |
| 400 | JSON 无效、字段不合规或请求体为空 |
| 401 | Bearer 凭证缺失或错误 |
| 403 | Host 或来源不符合要求，或商家未启用该能力 |
| 404 | 路由或静态资源不存在 |
| 409 | 住户的门口绑定存在冲突 |
| 410 | 邀请、申请或领取凭证不可用，或已过期、已使用 |
| 413 | 请求体超过 4096 字节 |
| 415 | 内容类型不是 JSON |
| 422 | 创建申请时地址不属于马来西亚，或国家无法确认 |
| 429 | 商家站点或 Alamat 地址页达到限速 |
| 503 | SQLite 或服务配置暂不可用 |

429 响应带秒数形式的 `Retry-After`。商家跨域响应也会向浏览器公开该响应头。Code 轮询使用独立限额，脚本会在当前授权等待时限内退避重试。

v1 JSON 错误通常形如 `{"error":{"code":"unauthorized","message":"A valid bearer token is required."}}`。Host 或本机路由层的拒绝可能返回字符串 `error`。客户端可按 HTTP 状态处理两种格式。

## 本地工作台和演示接口

这些接口用于本机地图采集和合成演示。商家试点网关可按[公开路由表](operations.md#https-网关)配置。

| 服务 | 方法与路径 | 主要参数和响应 |
| --- | --- | --- |
| 逐户调查 | `GET /api/surveys/config`、`GET /api/surveys` | 查看 Google 调查可用状态、后续批次的拍摄上限或最近调查 |
| 户框预览 | `POST /api/surveys/outline-preview` | 传 `selection` 与 `start` 读取旧调查户框。完整选区附 `requestId` 后，授权就绪时提交分户分析。轮询返回的 `analysis.id`，状态为 `outlined` 时可开始取景 |
| 手动画分界 | `POST /api/surveys/outline-preview/divide` | 传 `selection`、`start` 和 `dividers`。每条分界使用两端的经纬度，由几何校验返回选区内的区段 |
| 逐户调查 | `POST /api/surveys` | 传 `requestId`、单外环 GeoJSON Polygon `selection` 和起笔点 `start: {lng,lat}`，返回带稳定 ID 的调查。重复提交同一编号和内容会返回同一批次 |
| 逐户调查 | `GET /api/surveys/{run}`、`POST /api/surveys/{run}/control` | 读取阶段、户位、拍摄进度和证据，使用 `action` 的 `pause` 或 `resume` 控制任务 |
| 户框修正 | `POST /api/surveys/{run}/revisions` | 传 `requestId`、当前 `outlineEpoch`、`mode` 和 `houseIds`。拆分用 `line`，重画用 `geometry`，合并选两户。缺少道路时附 `road` 折线。返回修正所在的调查 |
| 户框历史 | `GET /api/surveys/{run}/outlines/{house}?version=1` | 省略版本可读取该批次该户全部户框版本 |
| 逐户查询 | `GET /api/surveys/{run}/houses` | 可组合 `order`、`plate`、`reason`、`plateStatus`（pending / confirmed / unresolved）和 `reviewStatus`（pending / reviewed 或具体复核动作）。`effective` 为当前结论，`result` 为 AI 原结论 |
| 人工复核 | `POST /api/surveys/{run}/houses/{house}/reviews` | 提交最后一条 `reviewId` 和 `action`。确认、更正、错户、无法读号、仅校正入口分别为 `correct`、`corrected`、`rejected`、`unreadable`、`located`。照片使用本户 `attempt` 编号，入口用 `point` 与 `surface` |
| 证据 | `GET /survey-evidence/{run}/index.html` | 单户的 `evidenceUrl` 链接到静态 HTML，`shots[].photoUrl` 指向原图。正式地址迁移时的凭据可由 `GET /api/surveys/archive/{addressId}` 查回 |
| Pitch 演示 | `POST /api/address-evidence`、`POST /api/address-evidence/confirm` | 先传 `number` 与 `coverage: "full" 或 "missing"`，再用 `evidenceId` 与 `candidateId` 住户确认。成功后返回临时 `ref` 和演示 `code` |
| Pitch 演示 | `POST /api/delivery-shares`、`POST /api/delivery-shares/claim` | 用 `addressRef`、`handoffMode: "door" 或 "meeting"`、`fields` 签发一次性二维码。用 `token` 领取本单内容，回放或过期返回 410 |

使用同一个 `requestId` 和选区开始调查时，会沿用预览的分户结果。`POST /api/surveys/outline-preview/cancel` 接收 `requestId`，用于清除尚未启动的预览。逐户调查和证据页通过 Vite 同源转发到本机地址服务。

Pitch 演示默认端口 4817，证据和地址引用有效 30 分钟。其二维码有效 15 分钟，可用的附加字段为 `address`、`name`、`phone`。演示状态存在内存中，随服务重启失效。
