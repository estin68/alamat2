# Alamat

## 交付文档

Alamat 仅支持马来西亚地址。商家可用 `data-alamat-country` 传递 ISO 两字母国家代码，马来西亚为 `MY`。自由文本应包含马来西亚邮编、地区或国家信息。

- [架构和 Mermaid 流程图](docs/architecture.md)
- [HTTP、MCP 和浏览器接口参考](docs/api.md) · [OpenAPI 3.1](docs/address-resolver.openapi.json)
- [商家与 Agent 接入教程](docs/integration.md) · [可运行的商家结账示例](docs/examples/checkout.html)
- [试点数据、部署、运维与验收](docs/operations.md)

## Alamat Beta

- [住户首页](http://127.0.0.1:8101/) 检查试点覆盖、提交申请并在运营验证后领取 Alamat Code。
- [商户安装页](http://127.0.0.1:8101/merchants) 生成一段 JS。住户授权后，插件回填标准 HTML Checkout 的配送字段。
- [本地端到端验收](docs/integration.md) 包含认领邀请、同意分享和商户表单提交。启动时用 `ALAMAT_BETA_CLAIMS=1` 启用试点准入。

## 黑客松演示

演示和 `npm test` 需要 Node.js 22.13 或更新版本。运行 `npm run pitch:demo`，打开终端显示的网址。门牌演示复用下文的 `.addresses` Python 环境，生成 QR 需要在 PATH 中安装 `qrencode`。配置 `OPENAI_API_KEY` 后，配送员领取通行证即可在交收卡点「语音问路」。语音只读取这单的交收指引，连接最长两分钟并受通行证有效期限制。

“开始完整演示”会用两张合成候选门面的裁切，现场运行 OCR。引擎比对订单门牌，只有唯一匹配候选才能交给住户确认。确认后生成 Alamat Code 和独立地址引用。示例 B 店用该引用签发一次性 QR，领取接口只返回住户授权的字段和交收指引。同一 QR 在成功领取一次或超过 15 分钟后失效。

开场的“路线示意”使用预设导航点。通过“录入实测坐标”，可以用同一地址记录 Google Maps 驾车终点、Alamat 建议交收点和独立核定的交收点。页面叠加三者，并计算两个输出各自距参照点的直线距离。录入数据只保存在当前浏览器标签页。

默认服务在 `127.0.0.1:4817`，可用演示页中的按钮或新标签页模拟扫码。要在同一局域网用手机扫码，需用 `ALAMAT_DEMO_HOST=0.0.0.0` 监听，并把 `ALAMAT_DEMO_ORIGIN` 设为手机能访问的本机局域网地址。演示库保存在内存中，服务重启后此前的 QR 失效。

## 逐户调查工作台

准备下文的 Python 环境和前端依赖后，在两个终端分别运行 `npm run addresses:server` 和 `npm run dev`，打开 Vite 显示的网址。生产调查使用 Google Maps 卫星图和 Google 官方 Street View。

点击地图上的「画框」，沿边界依次点选至少三个角，再点回起点闭合。第一个角决定第一排的拍摄起点。绘制时会显示范围内已经保存的户框，合框后会在影像授权就绪时自动分户。在结果栏点击「开始调查」后才开始取景。地图右上的 × 可以清除尚未启动的选区。

在本地设置 `ALAMAT_HOUSE_SURVEY_DEMO=1` 后重启地址服务，可以在 Taman Desa Temiang 圈选并查看已存户框。连排和较大的建筑显示为待核范围。「显示屋顶参考」可以对照经选区裁切的 Google Research Open Buildings V3 轮廓。合框后点「查看街景和门牌」，可以打开旧调查记录的 Google 街景机位并核对历史门牌读数。[Google Research Open Buildings V3，CC BY 4.0](https://developers.google.com/earth-engine/datasets/catalog/GOOGLE_Research_open-buildings_v3_polygons)

清楚的单户自动编号并沿同侧拍摄。待拆区可以拆分、合并或重画，缺少临街线时先沿路点两下。未取景的户直接采用新户框。已开始取景的户创建关联批次，待原批次结束再拍。

第一轮沿街拍整户外观，尽量保留完整的 gate 和两侧门柱。遇到两个户框拍向同一个 gate，系统对照相邻门面和整张照片，核对各自的大门。第二轮只补查未确认的户，OpenAI 检查门柱、外墙和入户门周围，也可以转向、换机位或放大特写。固定门牌经归属核对和独立复读后在地图上标绿。第三轮按同一排的实拍号码和户序推算缺号，地图用黄色「≈」标出推测，点标签可查看依据。相机位置和入口坐标分别保存，默认到达点优先取 gate。工作台支持暂停、续跑、校正入口和单户 AI 复查。

三轮完成后可点「核实推测门牌」。OpenAI 独立核对固定门牌属于哪家，并从原图和裁切特写复读完整号码。归属明确、两次读数一致即可确认，字母前缀也随门牌入库。读不清时会参考已拍角度，继续用 Google 街景换位或放大。每户可查看结果及原始证据，调查可暂停后继续。成功的取景经验记录在户位详情，供以后的相似门面选角时参考。

### 配置与证据

浏览器使用 `VITE_GOOGLE_MAPS_API_KEY` 或工作台内填写的浏览器密钥。后台使用 `GOOGLE_MAPS_STATIC_API_KEY`、`GOOGLE_STREET_VIEW_API_KEY` 和 `OPENAI_API_KEY`。项目取得覆盖卫星与街景分析、视觉服务处理、派生数据和原图保存的 Google 授权后设置 `ALAMAT_GOOGLE_SURVEY_AUTHORIZED=1`。授权待确认时仍可浏览 Google 地图和既有调查。`VITE_ALAMAT_GOOGLE_PAUSED=1` 可暂停 Google 调用。[Google Street View 使用政策](https://developers.google.com/maps/documentation/streetview/policies)

- 新库位于 `.addresses/house-surveys-v2.sqlite3`。首次启动从旧逐户库的 SQLite 快照升级，使用原证据路径，并保存正式地址已有的调查凭据。旧库保留在原路径，旧 Google 调查账本另存于 `.addresses/house-surveys/archive/`。自定义 `ALAMAT_HOUSE_SURVEY_DB` 指向旧库时，升级前会生成同名的 `.v1.sqlite3` 备份。
- 每批证据在 `.addresses/house-surveys/evidence/<run>/index.html`。整个文件夹可离线打开，单户页包括原图、标注、补拍原因和入口依据。可通过 `ALAMAT_HOUSE_SURVEY_EVIDENCE_DIR` 指定目录。
- 原生街景取景使用本机 Chrome 或 Playwright 安装的 Chromium，以及 `VITE_GOOGLE_MAPS_API_KEY`。浏览器密钥需要允许页面所在的源，默认是 `http://127.0.0.1:5174`，其他源用 `ALAMAT_SURVEY_BROWSER_ORIGIN` 指定。静态街景用作原生影像暂不可用时的备用来源。
- `GET /api/surveys` 列出近期调查。`GET /api/surveys/<run>/houses?plateStatus=unresolved&reviewStatus=pending` 返回仍无法确认且待复核的户及其证据链接。还可使用 `order`、`plate`、`reason` 组合查询。`GET /api/surveys/archive/<addressId>` 可读取迁移时归档的正式地址凭据。
- 逐户自动化回归使用本地合成影像。运行 `PYTHONPATH=server .addresses/bin/python -m unittest discover -s server -p 'test_house_survey*.py'`。人工标注格式和独立照片判读见[逐户试点验收](docs/house-survey-pilot.md)。

## 门口地址引擎

门口地址引擎用于马来西亚 Taman 排屋试点。输入包含门牌号的原始地址，`resolved` 返回完整地址、门口坐标、司机的进路街道和核验摘要。查询直接读取 SQLite。普通插件通过 HTTP 调用，支持 MCP 的 Agent 可以使用 `resolve_address`。

### 本地试用

使用上面的 `.addresses` 环境。如果环境已经存在，重新安装 `server/requirements.txt` 以加入 MCP SDK。

```sh
alamat_demo_dir="$(mktemp -d)"
export ALAMAT_ADDRESS_DB="$alamat_demo_dir/registry.sqlite3"
.addresses/bin/python server/import_addresses.py test/fixtures/address-pilot.json
ALAMAT_RESOLVER_TOKENS=local-demo npm run addresses:server
```

这份测试数据的地址、坐标和核验记录都是合成样本。在另一个终端调用查询接口。

```sh
curl --json '{"address":"Jln Murni 3, No. 28, Seri Murni"}' \
  -H 'Authorization: Bearer local-demo' \
  http://127.0.0.1:8101/v1/addresses/resolve
```

在 MCP 客户端中配置 stdio 服务，将命令设为本项目的 `.addresses/bin/python`，参数设为 `server/address_mcp.py`，两者都使用绝对路径。设置 `ALAMAT_RESOLVER_TOKEN=local-demo`。默认连接上述本地接口，连接 HTTPS 试点时用 `ALAMAT_RESOLVER_URL` 指定完整接口地址。

### 保存地图核对的门口

在调查完成的户位选择「确认当前号码」或「人工读号」，在地图标记到达点，填写现有试点的街名和邮编后保存。后台核对照片和入口归属后写入正式地址库，同一街道和门牌沿用既有地址 ID。住户可继续通过原有流程领取 Alamat Code。

点地图右上角「alamat 门牌」直接查看地址库中已核对的记录。已保存建筑轮廓的记录可悬停高亮、点选查看，只有门口坐标的记录可通过地图上的门牌号码打开。

### 导入试点数据

复制 [导入样例](test/fixtures/address-pilot.json) 到项目外的内部审核清单。用现有门牌照片和地图校对功能核对号码与户位，再记录实际门口坐标，以及司机可从哪条街到达。只导入获准保存并向试点集成方共享的数据。

- `coverage` 填一个 Taman 的名称、五位邮编和已知别名。`streets` 列出该覆盖区的街道及别名，即使该街道还没有可用门牌记录。街道更名时，把旧名列入新街名的 `aliases`，让已领码的住户继续使用原码。旧名对应多条街时，先核对归属再导入。
- `addresses` 使用登记街名和字符串门牌号。同一户沿用同一个 `addressId`。确认门牌归属、门口和进路后填写 `verification`，其中包含 WGS84 坐标、进路街道、核验方式和带时区的核验时间。
- 已知户位仍待核验时，省略 `verification`。同一街道和门牌的冲突记录使用各自的 ID 留在清单中，以便查询时提示复核。
- 运行 `.addresses/bin/python server/import_addresses.py /path/to/reviewed.json`。导入会原子更新该试点的快照，并保留地图核对的记录。使用已有地址 ID 和较新的核验时间更新这些记录。默认数据库为 `.addresses/registry.sqlite3`，可用 `ALAMAT_ADDRESS_DB` 改为与地址服务一致的路径。

### 插件接入

导入 [OpenAPI 描述](docs/address-resolver.openapi.json)，将 `servers` 地址改成试点的 HTTPS 网关地址。按[公开路由表](docs/operations.md#https-网关)配置网关，保留 Bearer 请求头，并将上游 Host 设为 `127.0.0.1:8101`。地址服务通过 `ALAMAT_RESOLVER_TOKENS` 接受用逗号分隔的各集成方凭证。

| 查询状态 | 插件处理 |
| --- | --- |
| `resolved` | 使用 `address`、`entrance` 和 `approachStreet`。邮寄街道和司机进路可能不同。 |
| `needs_clarification` | 向用户提出 `question`，用回答补全或更正地址后重查。 |
| `needs_verification` | 按 `reason` 请求核对门口、进路或冲突记录。 |
| `not_found` | 按 `reason` 区分覆盖区外和覆盖区内无匹配记录。 |

HTTP 接口用 4xx 报告请求或授权问题，用 503 报告服务不可用。MCP 返回相应的工具错误。

用 `.addresses/bin/python -B -m unittest discover -s server -p 'test_address*.py'` 运行地址回归和接口测试。接口测试会启动临时本地 HTTP 服务，并通过 MCP 客户端比较两套入口的结果。

## 商家 Address Checker

Address Checker 用马来西亚邮编表和现有试点规则提示地址缺项或冲突。它可以在试点门口库尚未导入时检查邮编。邮编数据来自 [MCMC / data.gov.my](https://data.gov.my/data-catalogue/poskod)（数据截至 2026 年 6 月，CC BY 4.0）。`server/data/my-postcodes.csv` 是未经修改的 [官方 CSV](https://storage.data.gov.my/dictionaries/postcodes.csv)。

服务端集成使用带 Bearer 鉴权的 `POST /v1/addresses/check`。MCP 使用 `check_address`，默认在与 resolver 相同的服务上寻找 checker。如果网关分别映射两条路径，设置 `ALAMAT_CHECKER_URL` 为完整接口地址。请求可传 `address`、`postcode`、`city`、`state` 和 `mode`。`quick` 是默认值，使用本地数据。`submit` 在服务端启用 Google 时可以补充邮寄地址检查。参见 [OpenAPI](docs/address-resolver.openapi.json)。

`fix` 表示有明确缺项或冲突，`confirm` 表示用户应看一下建议或可疑字段，`ok` 表示本次检查未发现问题，`unverified` 表示证据不足。检查结果包含问题字段、消息及可选的 `suggestedAddress`。

### 商家复制代码

给每家店登记公开站点 ID 和精确来源。示例使用测试域名，商家安装时填写自己的域名及表单选择器。

```sh
export ALAMAT_CHECKOUT_SITES='{"store-a":{"origins":["https://shop.example"]}}'
npm run addresses:server
```

在 HTTPS 网关转发 `GET /v1/checkout.v1.js` 和 `OPTIONS / POST /v1/checkout/{siteId}/check`，将上游 Host 设为 `127.0.0.1:8101` 并保留商家的 `Origin`。商家将这段脚本加到结账页。

```html
<script defer src="https://alamat.example/v1/checkout.v1.js?rev=3"
        data-alamat-site="store-a"
        data-alamat-form="#checkout"
        data-alamat-address="[name='address']"
        data-alamat-postcode="[name='postcode']"
        data-alamat-city="[name='city']"
        data-alamat-state="[name='state']"
        data-alamat-feedback="#address-feedback"></script>
```

只有站点 ID、表单和地址字段选择器必填。单栏地址选一个输入框，分栏地址可将地址行用逗号分隔列为选择器，并指定邮编、城市和州。提示默认附在表单末尾。商家可以监听表单上的 `alamat:address-check` 事件读取结果。支持标准 HTML `submit` 事件，已有 CSP 的站点要在 `script-src` 和 `connect-src` 中允许 Alamat 的 HTTPS 来源。

输入时脚本会即时提示。用户提交后，若有具体缺项或建议，可返回更正或点击「Continue with entered address」。国外或国家无法确认的地址需要更正才能继续。提交时若检查服务暂不可用，表单会提示稍后重试。站点 ID 是公开标识，站点校验服务只返回纠错结果。门口坐标和进路由带 Bearer 鉴权的 resolver 提供。

### 可选的 Google 提交检查

使用专用服务端密钥 `GOOGLE_ADDRESS_VALIDATION_API_KEY`，设置总预算 `ALAMAT_GOOGLE_DAILY_LIMIT`，并在需要启用的站点配置里设置 `googleDailyLimit`。站点还可用 `checksPerMinute` 配置请求限速，默认每分钟 120 次。调用计数写入 `google-validation-usage.sqlite3`，可以通过 `ALAMAT_GOOGLE_QUOTA_DB` 指定可持久保存的位置。Google 建议只在当前请求展示。启用前在试点用获准使用的地址实测，并为 Google 项目设置配额。商家展示建议时应遵循 [Google Address Validation 政策](https://developers.google.com/maps/documentation/address-validation/policies)。

## Alamat Code 试点

Alamat 地址页位于 `/alamat/address`。用户填写一次地址，拿到申请编号。运营核对住户身份和门口归属后，用同一份已核验的门口库发一次性确认链接。住户打开链接、点击确认后可看到长期使用的 Alamat Code。新码采用 `ALM-XXXX-XXXX-C`，末位用于检查笔误。已发的 `ALM-XXXX-XXXX` 码继续可用。再次打开地址页可以在有效的住户会话中看到已保存的码。

先在地图上保存或按上文导入核验记录。用示例库试用时，`demo_28` 和 `demo_28a` 是相邻的合成门口。正式试点用 `ALAMAT_PUBLIC_ORIGIN` 设置面向用户的 HTTPS 来源。CLI 与地址服务应读取同一个 `ALAMAT_ADDRESS_DB`。

```sh
.addresses/bin/python server/alamat_pilot.py pending
.addresses/bin/python server/alamat_pilot.py invite REQUEST_ID RESIDENT_ID ADDRESS_ID
.addresses/bin/python server/alamat_pilot.py revoke RESIDENT_ID
```

`RESIDENT_ID` 使用运营已核对的稳定、无个人信息的标识。邀请链接有效 24 小时，由运营通过已确认的渠道交给对应住户。每位住户限一个门口，同一户的多个住户可以认领同一码。撤销住户绑定会结束该住户的会话与待领取授权。已发码记录写在 SQLite，需要随试点库一起持久保存和备份。门口修正通过同一地址 ID 重新导入，原码可继续使用。

### 商家按单使用码

给注册商家增加 `"alamatCode":true` 和面向消费者的 `"name"`，例如 `{"store-a":{"origins":["https://shop.example"],"name":"Shop A","alamatCode":true}}`。按运维手册配置 HTTPS 网关并保留原 `Origin` 和现有上游 Host 设置。[完整网关路由清单](docs/operations.md#https-网关)

在已有商家脚本标签上增加 `data-alamat-use="#use-alamat"`，指向表单内的 `type="button"` 按钮。可用 `data-alamat-code="#alamat-code"` 指定码输入框。按钮在地址已填写时带入地址，在码已填写时使用码，两者都为空时使用浏览器在 Alamat 保存的门口。在 Alamat 托管页确认后，当前表单会收到 `alamat:address-authorized` 事件。用事件的 `detail.checkoutRef` 关联本单，`detail` 还包含 `alamatCode`、`address`、`entrance` 和 `approachStreet`。每张授权限对应站点、来源和结账会话领取一次，15 分钟有效。取消或尚在审核时，商家原来的表单可继续使用。

带 Bearer 鉴权的 `resolve_address` 在成功找到已发码地址时返回 `alamatCode`，HTTP 和 MCP 使用同一契约。
