# Alamat 架构与流程

Alamat 把邮寄地址解析到已核验的门口和司机进路。当前试点的门口库覆盖一个马来西亚 Taman。地址检查使用马来西亚邮编表，即使门口库尚未导入也能运行。查询与发码是自动的，采集后的门口归属和住户资格由运营核对。

## 系统总览

```mermaid
flowchart LR
    Shop["商家网页 · checkout.v1.js"]
    Home["住户 · Alamat 地址页"]
    Agent["Agent 或可信服务端"]
    MCP["MCP stdio 适配器"]
    Ops["运营 · 核验与导入"]
    Map["本机地图工作台"]
    Survey["Google Maps 和 Street View 逐户调查"]
    Checker["Address Checker"]
    Resolver["已核验门口解析"]
    Claims["随机码认领与订单授权"]
    SQLite[("试点 SQLite")]
    Postcodes[("MCMC 邮编表")]
    Google["Google Address Validation · 可选"]

    Agent --> MCP
    Agent -->|"Bearer HTTP"| Resolver
    MCP -->|"Bearer HTTP"| Checker
    MCP -->|"Bearer HTTP"| Resolver
    Shop -->|"登记 Origin"| Checker
    Shop -->|"开会话与领取"| Claims
    Shop -->|"打开第一方页面"| Home
    Home -->|"住户会话与确认"| Claims
    Claims --> Checker
    Claims --> Resolver
    Claims --> SQLite
    Resolver --> SQLite
    Checker --> Postcodes
    Checker -->|"启用且有预算时的提交检查"| Google
    Map --> Survey
    Map -->|"候选户位与门牌线索"| Ops
    Ops -->|"独立核验后导入"| SQLite
    Ops -->|"签发认领邀请"| Claims
```

| 服务面 | 主要输出 | 自动化边界 |
| --- | --- | --- |
| Address Checker | 缺项、冲突、待确认字段或建议地址 | 邮编规则和可选 Google 检查自动运行 |
| 可信 Resolver | 唯一地址、门口坐标、进路、核验摘要 | 读取现有核验记录。覆盖外、冲突和缺证据有独立状态 |
| 住户认领 | 每个门口一个永久随机码 | 运营确认住户资格后，系统自动建立会话和发码 |
| 商家授权 | 当前结账可领取一次的门口数据 | 住户点击分享，系统检查授权范围并原子领取 |
| 地图工作台 | 建筑候选、临街道路、读牌线索 | 候选采集和读牌辅助人工核对 |

[接口参考](api.md) · [接入指南](integration.md) · [试点运维](operations.md)

## 从采集线索到核验库

```mermaid
flowchart TD
    Area["圈选区域"] --> Outline["逐户划框与沿街编号"]
    Outline --> First["逐户首拍并计算 gate 与屋门位置"]
    First --> Barrier{"全部户位有首照或缺图记录"}
    Barrier -->|是| Read["逐户读原图并核对门牌归属"]
    Read -->|需补拍| Gate["整面 gate 或有依据的特写与新机位"]
    Gate --> Read
    Read --> Local[("调查 SQLite 与逐户 HTML 证据")]
    Local --> Check["人工确认号码及实际入口"]
    Check --> Registry[("正式门口库")]
```

每次拍摄绑定调查、户位与户框版本。后续补拍保留触发原因，人工更正和 AI 原结论可以同时查询。正式入口使用核实的门口经纬度、进路及照片依据。

## 地址检查和门口解析

```mermaid
flowchart TD
    Edit["输入地址"] --> Quick["quick 检查 · 本地规则和邮编"]
    Quick --> Advise["提示缺项或冲突"]
    Advise --> Submit["用户提交或更正"]
    Submit --> GoogleEnabled{"启用 Google 且符合调用条件"}
    GoogleEnabled -->|是| Online["校验国家及邮寄成分"]
    GoogleEnabled -->|否| Local["使用本地检查结果"]
    Online --> Country{"确认属于马来西亚"}
    Local --> Country
    Country -->|否| Block["拦截结账和地址认领，要求补齐国家证据"]
    Country -->|是| Resolve["可信服务用地址查试点库"]
    Resolve --> Area{"有可核对的 Taman 或邮编"}
    Area -->|缺少地区| Clarify["needs_clarification · 一条追问"]
    Area -->|可定位地区| Match{"唯一户位且门口与进路均核验"}
    Match -->|是| Resolved["resolved · 地址、门口和进路"]
    Match -->|待补地址| Clarify
    Match -->|记录冲突或待核验| Verify["needs_verification · 请求复核"]
    Match -->|库中无匹配| Missing["not_found · 匹配或覆盖状态"]
```

Checker、Resolver 和认领入口都限马来西亚地址。国家未确认时，结账和认领要求先补充可核对的马来西亚邮编或地区。受 Bearer 鉴权保护的 Resolver 也可独立调用，缺 Taman 或邮编时返回 `missing_pilot_area`。输入 `28` 与 `28A` 会保留各自的门牌身份。邮寄街道与司机进路有各自的响应字段。

## 住户首次认领

```mermaid
flowchart LR
    Home["8101 首页输入地址"] --> Preview["本地地址检查与试点预览"]
    Preview -->|"缺项或地区冲突"| Fix["补齐或更正地址"]
    Preview -->|"区外"| Coverage["显示暂未覆盖"]
    Preview -->|"试点内"| Claim["确认地址并提交申请"]
    Claim --> Review["运营核对门口及住户"]
    Review --> Invite["住户打开邀请并领取码"]
    Invite --> Checkout["商家表单输入码"]
    Checkout --> Consent["Alamat 页确认本单分享"]
    Consent --> Fill["领取授权，插件回填配送地址"]
    Fill --> Submit["买家审阅并提交商家表单"]
```

```mermaid
sequenceDiagram
    actor R as 住户
    participant A as Alamat 地址页
    participant API as 地址服务
    participant DB as SQLite
    actor O as 运营

    R->>A: 官网输入地址或由商家表单带入
    A->>API: 开始地址申请
    API->>DB: 保存输入和可匹配的地址 ID
    API-->>A: 返回申请编号和私密 viewToken
    R->>O: 提供申请编号
    O->>DB: 核对住户和门口后签发一次性邀请
    O-->>R: 通过已确认渠道交付确认链接
    R->>A: 打开链接并点击确认
    A->>API: POST /v1/claim/confirm
    API->>DB: 校验资格并在事务中发码或复用原码
    API-->>A: 返回永久码和新 viewToken，设置住户 Cookie
    A-->>R: 展示该门口的 Alamat Code
```

认领以稳定的 `addressId` 为门口身份，以运营使用的 `residentId` 为住户身份。每个住户只能绑定一个门口，一个门口可由多位住户认领。公网核验页在住户确认之前只展示申请状态。

## 商家凭码授权当前订单

```mermaid
sequenceDiagram
    actor R as 住户
    participant S as 商家结账页
    participant API as 地址服务
    participant A as Alamat 第一方页面
    actor O as Alamat 运营
    participant DB as SQLite

    R->>S: 填地址或输入 Alamat Code，点击使用 Alamat
    S->>API: POST checkout alamat start
    API->>DB: 写入站点、来源与结账会话
    API-->>S: requestId、viewToken、checkoutToken
    S->>A: 打开地址页并带入 viewToken
    S->>API: 用 checkoutToken 轮询 redeem
    API-->>S: pending
    A->>API: 用第一方 Cookie 读取授权预览
    alt 已有匹配的住户会话
        API-->>A: 商家名称和拟分享的已核验门口
    else 已有原码但需要恢复住户会话
        API-->>A: 待审核状态和申请编号
        R->>O: 提供本次申请编号
        O->>DB: 核对同一住户和已绑定的门口后签发邀请
        O-->>R: 交付恢复链接
        R->>A: 打开恢复链接并确认
        A->>API: POST /v1/claim/confirm
        API-->>A: 原码和新会话，显示本单授权预览
    end
    R->>A: 确认分享给当前结账
    A->>API: POST /v1/claim/approve
    API->>DB: 保存本单获准的地址快照与有效期
    S->>API: 再次 redeem
    API->>DB: 在事务中核对站点、来源和住户资格并消耗授权
    API-->>S: released 与本单门口信息
    S-->>R: 插件回填配置的配送字段
    R->>S: 核对地址后提交商家表单
    S->>API: 重复 redeem
    API-->>S: 410 unavailable
```

结账脚本使用私密令牌轮询。轮询间隔约三秒，达到独立的轮询限额时会按服务端提示退避。从开始轮询起最多等待 15 分钟。修改地址、邮编、城市、州、国家或原码会结束当前等待。一次性授权的有效期从用户批准时计算，最长 15 分钟，且受原申请到期时间限制。店内地址交接通过 `alamat:address-authorized` 自定义事件完成。

## 认领与授权状态

```mermaid
stateDiagram-v2
    state "待认领或待核验" as Pending
    state "住户已确认" as Ready
    state "已授权本单" as Approved
    state "已领取" as Released
    state "过期或不可领取" as Unavailable
    [*] --> Pending: 地址文本或结账请求
    Pending --> Ready: 住户确认或匹配已有住户会话
    Pending --> Unavailable: 申请到期
    Ready --> Approved: 住户同意本单分享
    Ready --> Unavailable: 门口失去核验或住户解绑
    Approved --> Released: 匹配站点及令牌首次领取
    Approved --> Unavailable: 过期或资格失效
    Released --> [*]
    Unavailable --> [*]
```

上图表示业务生命周期。住户页和商家端使用各自的[接口状态](api.md)，其中商家在正式授权前统一看到 `pending`，对无效或已消耗的凭证收到 410。

## SQLite 数据关系

```mermaid
erDiagram
    PILOT ||--o{ ADDRESSES : describes
    ADDRESSES ||--o| ALAMAT_CODES : issues
    ALAMAT_CODES ||--o{ ALAMAT_RESIDENTS : shared_by
    ALAMAT_RESIDENTS ||--o{ ALAMAT_SESSIONS : authenticates
    ADDRESSES o|--o{ ALAMAT_REQUESTS : matches
    ALAMAT_REQUESTS ||--o| ALAMAT_INVITES : confirms

    ADDRESSES {
        text id PK
        text street
        text number
        json verification
    }
    ALAMAT_CODES {
        text address_id PK
        text code UK
        text street
        text number
    }
    ALAMAT_RESIDENTS {
        text resident_id PK
        text address_id
    }
    ALAMAT_SESSIONS {
        text digest PK
        text resident_id
        integer expires_at
    }
    ALAMAT_REQUESTS {
        text request_id PK
        text view_digest UK
        text checkout_digest UK
        text site
        text origin
        integer share_until
        integer redeemed_at
    }
    ALAMAT_INVITES {
        text digest PK
        text request_id UK
        text resident_id
        text address_id
        integer expires_at
    }
```

关系图描述逻辑关联。导入会替换 `addresses` 快照，`alamat_codes` 保留永久码与地址身份，因此恢复或修正同一门口后仍可使用原码。已发码的 `addressId` 继续为原街道和门牌保留，即使该户位暂时退出快照。

随机码空间为 `32^8`（约 1.1 万亿）。唯一约束与事务处理撞码和并发认领。码是可分享的地址标识，领取依靠核验过的住户会话和订单专用随机凭证。当前运行架构是单试点 SQLite，码空间的容量与已覆盖的门口数量各自独立。

## Pitch 演示的司机二维码

```mermaid
sequenceDiagram
    participant D as Pitch 演示页
    participant S as 演示服务
    actor R as 住户
    actor C as 司机

    D->>S: 从合成门面读取订单门牌
    S-->>D: 返回唯一候选或待复核状态
    R->>S: 确认候选门口并获得演示地址引用
    R->>S: 授权本单字段和交收方式
    S-->>D: 签发 15 分钟一次性二维码
    C->>S: 打开司机页并主动领取
    S-->>C: 返回本单获准的数据
    C->>S: 再次领取相同二维码
    S-->>C: 410 unavailable
```

该流程使用独立的演示服务和内存状态。演示的临时地址引用、临时码和司机二维码随服务重启失效。正式 Alamat Code 以及商家订单授权由地址服务的持久库提供。
