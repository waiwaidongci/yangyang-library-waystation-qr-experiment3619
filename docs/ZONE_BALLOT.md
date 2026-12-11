# 分馆联名的扫码牌开区

巡回阅览站要给同一块扫码牌挑选摆放区域。六家分馆各交一张推荐单，勾出自己
愿意带读者去的区。名额（`quota`）事先定好，服务从被推荐的区里选满名额，
并回读哪些馆有去处、每馆勾中了几个区。实现位于
[`service/domain/zone_ballot.py`](../service/domain/zone_ballot.py)，可执行
演示见 [`fixtures/zone-ballot.json`](../fixtures/zone-ballot.json)，回归测试
见 [`tests/test_zone_ballot.py`](../tests/test_zone_ballot.py)。

## 开区规则

1. **名额先定、选满为止。** 参加的馆数必须能被名额整除；所有分馆勾出的区
   合起来（候选区）至少和名额一样多，否则拒绝决定（422 `unsuitable_ballots`）。
2. **一份 = 馆数 / 名额。** 例如十二馆开四区，三馆算一份；六馆开两区，三馆
   算一份。任意几家馆凑足 `t` 份、又共同勾过至少 `t` 个区，其中至少一家应有
   `t` 个自己勾的区入选（扩展公正代表，EJR）。`t` 从 1、2、3 一直到全部名额都
   照这个约定。
3. **顺序与规模无关。** 调换送单顺序，或把各类推荐单的馆数都翻倍而名额照旧，
   开区名单相同；剩余平局按区名排序打破。
4. **照顾口径可切换。** `mode='total'`（默认）先让各馆勾中的去处总数尽量多，
   再让有去处的馆尽量多；`mode='coverage'` 反过来。满足份额的名单里，能多照
   顾一家而不减少勾中总数就会照顾到，能多兑现一个去处而不减少有去处馆数也
   不会浪费。
5. **算术上无法满足时仍要决定。** 若某张推荐单使 EJR 在数学上不可满足，服务
   返回违约最少、再按口径最优、再按区名排序的名单，并在 `breaches` 中标出
   违约的 `t`，而不是拒绝决定。

## 编版与发牌

- `open-zone-edition` 开启一版（`edition`），并把当前版切到它；`file-zone-ballot`
  为本版登记每馆一张推荐单，`decide-open-zones` 把本版推荐单一锤定音成不可变
  的开区名单，之后再送单返回 409 `edition_closed`。
- 入选的区要等**本版**设备装好（`install-zone-device`）才发扫码牌，其余时候
  `issue-zone-card` 发文字牌。
- `read-back` 动作（`read-open-zones`、`zone-readiness`、`read-zone-cards`）默认
  读当前仍在服务的最近一版完整名单，换版期间读到的是上一整版，不会读到半成品。
- 旧版晚到的装机记录只算在原版，哪怕同一区又入选：`install-zone-device` 以
  请求里的 `edition` 为准，`zone-readiness` 只对指定版生效。
- 换版前已经领出的牌仍可凭原回执 `record-zone-visit` 登记到访，重试不重复计数，
  到访归在领牌那一版（`edition` 取自牌凭证）。

## 动作一览

| 动作 | 作用 | 关键入参 | 关键返回 |
| --- | --- | --- | --- |
| `open-zone-edition` | 开启新一版并切换当前版 | `scope`, `name`, `quota`, `mode?`, `at` | `edition`, `quota`, `changed` |
| `file-zone-ballot` | 登记一馆的推荐单 | `scope`, `edition`, `branch`, `zones`, `at` | `zones`, `reused` |
| `decide-open-zones` | 冻结本版名单 | `scope`, `edition?`, `at` | `open_zones`, `satisfied`, `checks`, `rows` |
| `read-open-zones` | 回读开区名单 | `scope`, `edition?` | `open_zones`, `covered`, `total_matches`, `rows` |
| `install-zone-device` | 登记某版某区设备装机 | `scope`, `edition`, `zone`, `at` | `installed`, `reused` |
| `zone-readiness` | 回读某版哪些区已能发扫码牌 | `scope`, `edition?` | `ready`, `pending` |
| `issue-zone-card` | 发牌（扫码或文字） | `scope`, `receipt`, `branch`, `zone`, `at` | `kind`, `edition`, `card` |
| `record-zone-visit` | 凭原回执登记到访 | `scope`, `receipt`, `event`, `at`, `received` | `recorded`, `edition`, `zone` |
| `read-zone-cards` | 回读某版牌与到访 | `scope`, `edition?` | `cards`, `scan`, `text`, `visited` |

## 并发与时延

`read-open-zones`、`zone-readiness`、`read-zone-cards` 在不取写锁的延迟快照
（`BEGIN` 而非常规写事务）上读取，换版写事务提交前读者继续看到上一整版。
六馆、四候选区、两名额、四人并发查版时，换版期间整套名单的读取成功率保持
100%，p95 约 2ms，远低于 150ms 上限（见 `test_concurrent_readers_see_a_whole_edition_within_budget`）。
