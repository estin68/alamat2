# Alamat TODO

## Checkout 住户授权通知

- [ ] 用 WhatsApp 试点结账授权通知，支持住户直接同意或拒绝。请求发出 15 分钟仍未回复时，引导买家换码或手动填写马来西亚地址。

### 通知渠道

- **首发用 WhatsApp Business Platform。** 已验证住户主动绑定并验证号码，选择接收结账授权通知，之后可退订。用 Meta 审核通过的模板发送商家名称、请求参考号和有效期，附「同意本单」「拒绝」两个快捷回复按钮。通知中省略住户地址、门口坐标和完整 Alamat Code。 [WhatsApp 消息政策](https://whatsappbusiness.com/policy/) · [Meta 模板按钮](https://developers.facebook.com/docs/graph-api/reference/whats-app-business-account/message_templates/)
- **短信留作后续的纯提醒渠道。** 马来西亚 MCMC 禁止短信包含超链接。将来若加短信，使用独立订阅，提醒住户自行打开 Alamat。住户未开通通知或消息未送达时，买家仍可随时换码或手填。 [MCMC 公告](https://www.mcmc.gov.my/skmmgovmy/media/General/PressRelease/NP_WASPADA_SMS_MENGANDUNGI_KANDUNGAN_TERLARANG.pdf)

### 实施顺序

1. **绑定住户渠道。** 只允许已验证住户登记、换绑或关闭通知。结账只有在买家明确发起授权后才可能发送消息，输入和校验过程只负责检查格式。新旧码共用授权入口。住户联系方式和渠道状态仅供服务端使用。
2. **建立本单请求和发送记录。** 在服务端创建请求时设置 `approvalExpiresAt` 为创建时间加 15 分钟。只向该码绑定且已订阅的住户排队发送。按结账请求去重，并对住户和商家设置发送上限，防止重复请求骚扰住户。发送失败时在有效期内有限重试，超时、取消或退订后停止发送。等待期间对商家统一返回 `pending`，以免区分码是否存在或住户是否已开通通知。
3. **处理住户选择。** 校验 Meta Webhook 签名，核对回复账号、按钮和对应请求，拒绝过期、已取消或已处理的请求。授权网页和 WhatsApp 回调共用同一个服务端状态变更。第一次有效选择生效，同意后复用现有的本单一次性地址领取，拒绝后立即结束等待。重复回调、转发消息和超时后的点击均不能释放地址。 [Meta Webhook 签名文档](https://developers.facebook.com/docs/graph-api/webhooks/getting-started/)
4. **更新 Checkout 和插件。** 扩展现有领取接口，让网页和插件识别 `pending`、`released`、`declined` 和 `expired`。用服务端期限显示倒计时，截止时以最后一次服务端查询为准。住户拒绝时立即提示换码或手填。15 分钟没有有效回复时显示「住户未在 15 分钟内回复，请更换 Alamat Code 或手动填写地址」。买家也可提前换码或手填，这会取消本次请求。手填地址仍需通过现有马来西亚地址检查。
5. **补验收。** 用测试号码和合成地址验证 WhatsApp 同意、拒绝、无回复、重复和迟到回复、通知失败、买家切换地址，以及旧码和新码。再从 8101 的 Checkout Demo 分别走通同意、拒绝和超时，核对只有同意的那一笔能领取地址。

现有 checkout 只在浏览器停止轮询，后端的普通认领申请可保留 7 天。实现时把结账授权的 15 分钟截止时间落实到服务端，不影响普通认领。 [现有结账轮询](server/checkout.v1.js#L174) · [现有申请生命周期](docs/operations.md#处理申请与撤销)

## 逐户调查

- [ ] Smart router。默认用 Sol。物理遮挡先调整机位，归属不明先补门面证据。牌面清楚且独立读数冲突时，用固定盲测评估是否值得调用更强模型。
- [ ] 用临街入口补查自动分户遗漏的整排，单独验收一户一 gate 的覆盖。
- [ ] 用未接触过的街区验证哪类拍摄经验能提高正确率或减少取景。
