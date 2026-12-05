# 从本地试用到商家与 Agent 接入

用合成记录跑一次完整流程。你会在 A 店填一次地址，认领永久码并授权当前结账，再到 B 店用同一码发起一次独立授权。

## 1. 启动地址服务

在仓库根目录运行。使用 Node.js 22.13 或更新版本、Python 和 `uv`。已有 `.addresses` 环境时，可复用环境并更新依赖。

```sh
if [ ! -x .addresses/bin/python ]; then uv venv .addresses; fi
uv pip install --python .addresses/bin/python -r server/requirements.txt

export ALAMAT_ADDRESS_DB="$PWD/.addresses/handoff-demo.sqlite3"
export ALAMAT_PUBLIC_ORIGIN=http://127.0.0.1:8101
export ALAMAT_BETA_CLAIMS=1
export ALAMAT_RESOLVER_TOKENS=local-demo
export GOOGLE_ADDRESS_VALIDATION_API_KEY=
export ALAMAT_CHECKOUT_SITES='{"demo-shop-a":{"origins":["http://127.0.0.1:8121"],"name":"Demo Shop A","alamatCode":true},"demo-shop-b":{"origins":["http://127.0.0.1:8122"],"name":"Demo Shop B","alamatCode":true}}'

.addresses/bin/python server/import_addresses.py test/fixtures/address-pilot.json
npm run addresses:server
```

导入成功会报告四条合成记录。在另一个终端用 Checker 验证服务。返回应为 HTTP 200，提示邮编与城市需要核对。

```sh
curl -sS http://127.0.0.1:8101/v1/addresses/check \
  -H 'Authorization: Bearer local-demo' \
  --json '{"address":"28A Jalan Murni 3","postcode":"43000","city":"Ipoh"}'
```

`local-demo` 是演示凭证。示例数据库与正式试点库使用不同文件。

## 2. 从首页领码并在 A 店结账

另开终端，运行两份示例站点。保留两个服务窗口。

```sh
python3 -m http.server 8121 --bind 127.0.0.1 --directory docs/examples
```

```sh
python3 -m http.server 8122 --bind 127.0.0.1 --directory docs/examples
```

1. 在 [8101 首页](http://127.0.0.1:8101/) 点击 **Try an example**、**Check my address** 和 **Request my code**，记下申请参考号。住户也可以输入自己的试点地址。已采集街道可填补入口证据，其他区外地址显示覆盖提示。
2. 以运营角色检查申请。确认合成样本的参考号对应已核验门口 `demo_28`，签发邀请。

   ```sh
   export ALAMAT_ADDRESS_DB="$PWD/.addresses/handoff-demo.sqlite3"
   export ALAMAT_PUBLIC_ORIGIN=http://127.0.0.1:8101
   .addresses/bin/python server/alamat_pilot.py pending
   .addresses/bin/python server/alamat_pilot.py invite REQUEST_ID demo-resident demo_28
   ```

3. 住户在同一浏览器打开确认链接，点击 **Confirm and reveal my code** 后复制码。
4. 在 [A 店](http://127.0.0.1:8121/checkout.html) 粘贴码，点击 **Use Alamat**。授权前，原本空白的配送栏仍为空。在 Alamat 窗口点击 **Share for this checkout**。
5. 检查配送字段自动填入 `28 Jalan Murni 3`、`Taman Seri Murni`、`43000`、`Kajang` 和 `Selangor`，再点 **Continue** 检查实际表单值。邮寄街道和司机进路仍分开，后者可从授权事件取得。合成地址演示站点使用本地检查。

## 3. 在 B 店复用

1. 在同一浏览器配置中打开 [B 店](http://127.0.0.1:8122/checkout.html)。
2. 将 A 店拿到的码填入 **Alamat Code**，保留地址栏为空，点击 **Use Alamat**。
3. 在 Alamat 窗口确认页面显示 **Demo Shop B**，再点击分享。B 店按相同的码回填该住址。事件中的 `checkoutRef` 属于 B 店这笔结账。

两个商家拿到各自授权的结果。浏览器中关闭授权页后，商家已有的地址表单仍可使用。

## 用真实地址验收入口待确认

在首页输入 `14 Jalan Desa Temiang 1, Taman Desa Temiang, 70200 Seremban`，点击 **Check my address** 后打开 **Add entrance details**。地图会自动对焦到 2025 年 3 月的街景门牌参照 10 号，可切回全街视图。选择 **Confirm on the map**，在高亮街道旁标记实际入口。也可选择 **Upload a real photo**，上传一张看得清门牌和大门的实拍。提交后会显示待核验状态和申请参考号。

运营可运行 `.addresses/bin/python server/alamat_pilot.py pending` 查找申请，再运行 `.addresses/bin/python server/alamat_pilot.py evidence REQUEST_ID` 获取标记坐标或确认是否有照片。有照片时加 `--photo-out /path/to/new-photo.webp`，导出到仅当前用户可读的新文件。签发邀请前需在试点登记同一处已核验入口。

Seremban 街道来自本地街景采集的道路清单，地图道路来自 OpenStreetMap，建筑轮廓来自 Overture 2026-11-18.0 的 Microsoft ML Buildings 和 Google Open Buildings。 [OpenStreetMap](https://www.openstreetmap.org/copyright) · [Overture 建筑数据来源](https://docs.overturemaps.org/attribution/#buildings)

## 商家将示例移植到结账页

Beta 商家先请 Alamat 登记站点和 HTTPS 来源，再打开 [商户安装页](http://127.0.0.1:8101/merchants) 填入 Site ID 和表单选择器。复制生成的脚本到商店 checkout 页面。开启 `data-alamat-autofill="true"` 后，脚本可自动创建可选的码栏和按钮。自动回填写入已配置的配送字段，并触发浏览器的 `input` 和 `change` 事件。商家沿用自己的下单操作。

- 必须映射一个地址行和一个邮编字段。可用 `data-alamat-address2` 映射 Taman。省略第二行配置时，Taman 合并到第一行。
- City 和 State 使用邮编目录的字段。选单必须能通过值或可见标签唯一匹配，国家值使用 `MY`。无法完整填入时保留现有地址并提示手填。
- 支持页面加载时已存在的原生 HTML 表单。在有 CSP 的 checkout 中，允许从 Alamat 的 HTTPS 来源加载脚本及发请求。移除脚本即可恢复商家自有表单。

如需手动放置码栏与按钮，可继续使用下方的事件接入模式。商家来源按完整协议、主机和端口登记，并配置展示名称和 `alamatCode`。

```html
<form id="checkout">
  <label>Street address <input name="address" autocomplete="street-address"></label>
  <label>Postcode <input name="postcode" inputmode="numeric" autocomplete="postal-code"></label>
  <p>Delivery country: Malaysia</p>
  <input type="hidden" name="countryCode" value="MY">
  <label>Alamat Code <input name="alamatCode"></label>
  <button type="button" id="use-alamat">Use Alamat</button>
  <p id="address-feedback"></p>
  <button type="submit">Continue</button>
</form>

<script defer src="https://alamat.example/v1/checkout.v1.js?rev=3"
        data-alamat-site="store-a"
        data-alamat-form="#checkout"
        data-alamat-address="[name='address']"
        data-alamat-postcode="[name='postcode']"
        data-alamat-country="[name='countryCode']"
        data-alamat-feedback="#address-feedback"
        data-alamat-use="#use-alamat"
        data-alamat-code="[name='alamatCode']"></script>
```

- 必填脚本属性为 `data-alamat-site`、`data-alamat-form` 和 `data-alamat-address`。多地址行可以用逗号分隔多个地址行选择器。城市和州可用 `data-alamat-city`、`data-alamat-state` 指定。
- `data-alamat-country` 指向值为两字母代码的配送国家字段。马来西亚专用表单可直接用隐藏字段 `MY`。
- `data-alamat-use` 启用认领与授权入口，`data-alamat-code` 指向可选的码输入框。码有值时优先使用码。新码的校验字符不匹配时，脚本会在输入框旁提示更正。原有 8 位码继续可用。码与地址均为空时，Alamat 尝试显示已保存的门口。
- 脚本在粘贴、停顿约 400 毫秒或离开字段时发起 `quick` 检查。标准 HTML 表单提交时发起 `submit` 检查。普通地址建议可交给用户确认。国外地址、国家未确认、邮编格式错误、地区冲突或提交检查服务不可达时，表单会暂停提交。地区问题修正并重新检查后可继续。
- 监听 `alamat:address-check` 获取检查结果。监听 `alamat:address-authorized` 获取本单授权结果，用 `event.detail.checkoutRef` 关联商家订单。商家决定写入哪些字段和何时下单。
- 有 CSP 的站点在 `script-src` 和 `connect-src` 中允许 Alamat HTTPS 来源。结账页需要允许用户点击按钮打开弹窗。只调用自定义提交逻辑而不触发原生 `submit` 事件的前端，可直接使用[浏览器 API](api.md#商家结账接口)。

可复制的完整示例见 [checkout.html](examples/checkout.html)。脚本使用公开站点 ID 和浏览器来源，Bearer 密钥由可信服务端保存。

## 可信 HTTP 与 MCP 接入

把 [OpenAPI 契约](address-resolver.openapi.json) 导入 API 客户端，将服务地址换成试点地址。先查文本质量，再在需要司机进路时调用 Resolver。首次响应为 `needs_clarification` 时，只追问结果里的必要信息，然后使用更正后的地址重查。见[接口参考](api.md)。

在采用 `mcpServers` 配置的 MCP 客户端中，填入本地的绝对路径和服务凭证。

```json
{
  "mcpServers": {
    "alamat": {
      "command": "/absolute/path/to/alamat/.addresses/bin/python",
      "args": ["/absolute/path/to/alamat/server/address_mcp.py"],
      "env": {
        "ALAMAT_RESOLVER_URL": "http://127.0.0.1:8101/v1/addresses/resolve",
        "ALAMAT_RESOLVER_TOKEN": "local-demo"
      }
    }
  }
}
```

客户端启动 stdio 进程，发现 `check_address` 和 `resolve_address` 两个工具。远程地址服务使用 HTTPS。Checker 网关路径需要单独指定时可配置 `ALAMAT_CHECKER_URL`。MCP 的 Bearer 示例凭证仅适用于本地演示。

## 接入故障

| 表现 | 检查方式 |
| --- | --- |
| 本地示例 403 | 用已登记的主机名和端口打开页面。直接打开 HTML 文件会使用 `null` 来源 |
| 点击 **Use Alamat** 无法弹窗 | 允许该站点打开弹窗，并确认站点配置启用了 Code |
| 页面一直等待住户确认 | 用该申请编号签发邀请，通过已确认渠道交给住户，并在相同浏览器配置中完成确认 |
| B 店提示重新确认住户 | 保留当前凭码申请编号，请运营重新核对住户，并为同一个住户 ID 签发恢复链接。原码和地址继续使用 |
| 住户已批准后仍等待结果 | 检查原结账尝试是否还在等待、网关是否转发 redeem，以及 Site ID 与 Origin 是否相同。授权丢失或过期时，从当前订单重新打开 Alamat 确认 |
| 地址未通过国家检查 | 核对配送国家，并补充可识别的马来西亚邮编或地区 |

上线步骤、数据导入和验收见[试点运维](operations.md)。
