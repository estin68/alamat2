# 第 12、13 路门牌盲测

这套测评在 Jalan Desa Temiang 12 和 13 的道路两侧清点住宅入口。每个入口跑 A、B 两组，比较此前积累的拍摄经验能否帮助相机读对同一户的完整门牌。所有影像来自 Google Maps 和 Google Street View，拍摄决策和读图使用项目配置的 OpenAI 模型。

## 一次调查的材料

工作目录保存道路中心线、街景全景编号和影像日期、原始照片、卫星候选框、逐个入口的估算坐标、独立参照、两组取景记录、逐户评分和 HTML 报告。每次新调查使用独立工作目录。项目用 SQLite 只读打开既有调查，取出其他街道上已经核实的拍摄经验。实验结果写进该次调查自己的数据库。

本次道路折线保存在 `server/data/temiang-blind-streets.json`。已有调查的 `trial/contract.json` 记录使用的模型、预算和输入摘要。A 使用原有镜头策略，B 在相同策略中取得按拍摄部位排序的历史经验。每次给模型至多三条，只传如何取景、看哪里和辨认归属。两组可以复用相同的原始街景影像，分别生成构图、操作、文字复读和归属判断。

## 获取影像与封存参照

从项目根目录运行。下列命令中的 `$work` 是本次测评的工作目录。项目的 Python 环境、Google Maps、Street View 和 OpenAI 配置与正常调查相同。Google 原生街景特写使用本机 Chrome 和项目已有的 Playwright。

```sh
mkdir -p "$work"
cp server/data/temiang-blind-streets.json "$work/streets.json"
.addresses/bin/python server/house_survey_blind_capture.py cameras "$work"
.addresses/bin/python server/house_survey_blind_capture.py outlines "$work"
for road in 12 13; do
  .addresses/bin/python server/house_survey_blind_reference.py census "$work" "$road"
  .addresses/bin/python server/house_survey_blind_reference.py reference "$work" "$road"
done
```

核对卫星图和街景全景中的入口。侧墙、路口、非住宅以及同一院门的重复画面写进 `gate-audit.json` 的 `decisions`，保留关联原始机位和理由。不能确定是否独立的住宅入口单独记录。两组使用完全相同的入口坐标。卫星候选框与入口按街侧、沿街位置和距离关联，可能一框多户，也可能没有对应框。

真值来自真实门面、固定门牌的位置和局部独立复读。评审人员可在 `reference-audit.json` 记录字符歧义或明确印在牌上的街道附记。新的机位或入口清单须独立核对。两个审阅文件的键只在对应的入口清单内有效。

```sh
for road in 12 13; do
  .addresses/bin/python server/house_survey_blind_seal.py "$work" "$road"
done
.addresses/bin/python server/house_survey_blind_manifest.py "$work"
```

## 跑两组并复核

```sh
.addresses/bin/python server/house_survey_blind_trial.py "$work" --workers 12
.addresses/bin/python server/house_survey_blind_grade.py "$work"
.addresses/bin/python server/house_survey_blind_map.py "$work"
.addresses/bin/python server/house_survey_blind_report.py "$work"
node server/house_survey_blind_screens.mjs "$work"
```

相机每户先看至多两张街景预览，再从正面取景。OpenAI 可以选择变焦、原生街景截图、换机位或转向门内。默认最多拍四张正式照片，一张照片读清且通过裁切复读和同户归属核实即可收工。相机接收已定位的入口、同侧街景和拍摄经验。按户隔离的检查点支持重跑命令后继续。

评分独立比对已封存的门口，包括邻居出现在同一画面的情况。主要指标是有独立答案的全部入口中，完整号码和所属入口均正确的比例。另统计邻户、错字、未读、无机位、未经封存验证的额外读数和仅有推测。此测评衡量已经定位入口后的拍摄和读牌，卫星自动分户的覆盖另列。通过同一套影像独立核实的门牌可能比其余门牌更容易读。

打开工作目录的 `report.html` 查看地图和逐户原图。`report/differences.html` 收录每个结果有差异的入口，包括两组都未读出但原因不同的情况。`report/scores.csv` 和 `report/blind-trial.sqlite3` 可供查询。数据库的 `gates`、`readings`、`photos`、`building_candidates` 和 `gate_candidates` 分别记录门口、两组答案、各机位、候选框以及它们的关联。
