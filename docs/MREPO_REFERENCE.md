# MicrobiomeRepo健康参考与GTDB口径MR评分（SingleM / GTDB R232）

`WGS_HEALTHY_REFERENCE_PROVIDER=microbiomerepo` 时，健康人群对照改用 MicrobiomeRepo 整理的公开健康成人粪便宏基因组，待测样本另跑一条 SingleM 定量流程。未设置或设为 `cmd` 时行为与原来完全相同（见 [cMD指南](CMD_REFERENCE.md)）。

## 分工

| 能力 | MicrobiomeRepo（SingleM / GTDB R232） | cMD（MetaPhlAn 3 / v30） |
|---|---|---|
| 健康人群对照 | provider=microbiomerepo 时使用；按上传时填写的国家/地区分层（如中国大陆 998 人），未填或该层不足 30 人时改用总体包并注明原因 | provider=cmd 时使用（默认底座） |
| 疾病风险 MR 评分（`disease_risk`） | 配置 `WGS_MREPO_DISEASE_RISK_DIR` 且有 SingleM 待测谱时使用 GTDB 口径 | 未配置、包无效或 SingleM 谱未就绪时自动使用 |
| 膳食营养 MR 评分（`diet_nutrition`） | 配置 `WGS_MREPO_DIET_NUTRITION_DIR` 且有 SingleM 待测谱时使用 | 同上 |
| 患者人群分布 | 仅对 MicrobiomeRepo 中 ≥30 例且 ≥2 项研究的病种生成 | 其余病种在 `patients_cmd` 中单独给出 cMD 分数与 cMD 患者分布，不画在 GTDB 坐标上 |
| 肠龄、肠型、健康指数、10 病种患病人群参考（`cohort_models`） | — | 始终使用 |

选 `microbiomerepo` 时 MetaPhlAn3 独立谱照常生成（`WGS_CMD_AUTO_PROFILE` 控制）。此时 `cmd_workflow` 不读取 cMD 健康参考包、不做 cMD 健康比较，只生成并校验 MetaPhlAn 3/v30 谱和 `provenance.json`，供人群模型与 cMD MR 兜底使用；缺少 cMD 健康包不会让它失败。两套口径各自独立，不相加、不混算。

## 版本与谱格式

- 参考：manifest 的 `pipeline` 精确为 `{"profiler": "SingleM", "profiler_version": "sandpiper-2.0.1", "database_version": "GTDB_R232"}`；Sandpiper 未公布每份谱的 `singlem pipe` 小版本，保持"未公布"。
- 待测：`provenance.json` 的 `pipeline` 与谱头必须精确等于 `mrepo.TARGET_PIPELINE`（SingleM 0.21.4、GTDB_R232、`S6.5.0.GTDB_r232.metapackage_20260319`）。启动时核对 `singlem --version` 与元包 `CONTENTS.json`。
- `profile.tsv`：由 SingleM 未填充 condensed 谱换算，保留全部物种（不截断）；物种相对丰度 = 物种覆盖度 / 根覆盖度 × 100。谱头记录 `root_coverage`、`species_coverage`、`known_species_fraction`、`n_species`，读取时核对谱头与表内覆盖度一致，不一致即 `invalid_target`。
- `genus_profile.tsv`：属水平填充覆盖度（属自身 + 其下各种），与 MicrobiomeRepo 属表口径一致，供 GTDB MR 评分使用。
- 双端样本优先用各 run 去宿主后的 KneadData 成对文件（`work/<样本>/knead/<run>/<run>_paired_{1,2}.fastq[.gz]`）运行 `singlem pipe --forward R1 --reverse R2`；多个 run 逐 mate 合并。只有单端、混合布局或缺少 mate 时才用合并后的去宿主 FASTQ 单端输入。双端样本的 `number_reads` 记录 read pair 数（与参考的 ENA `read_count` 同单位），`number_bases` 为两端碱基合计。

## 截断口径（0.1% / 0.35）

MicrobiomeRepo 导出的物种长表去掉了 `relabund < 0.001` 或覆盖度 < 0.35 的物种行（属长表无相对丰度下限，只有 SingleM 默认的 0.35 覆盖度）。建包时自动检测源表最小非未分类 `relabund` 与 `coverage`，写入 `selection_criteria.qc.min_species_relabund` / `min_species_coverage`（未截断的原始 Sandpiper 谱记为 0）。

- 参考 `known_species_fraction = 1 − unassigned_at_species`（被截断的尾部仍属于物种层覆盖度）；manifest 的 `truncation.truncated_tail_fraction` 记录截断尾的均值与中位数（当前导出约 2.2% / 2.0%）。
- 待测：`known_species_fraction` 用截断前的物种覆盖度占比；比较前按参考阈值同样截断，再在剩余物种内归一化到 100%，丰富度、均匀度、越界基线与参考同口径。
- 待测分类到种比例或截断后物种数低于参考门槛时返回 `target_low_species_resolution`；该检查排在 `qc_status`、`provenance.json`、`profile_sha256` 和 `pipeline` 校验之后。
- GTDB MR 包分别记录物种与属的截断阈值，评分时对待测谱同样截断。

## 参考人群筛选

`scripts/prepare_mrepo_reference.py`（及 MR 建包共用的 `select_subjects`）：

- `body_site_code=gut_stool`、`sample_type=specimen`、`has_dna=true`、未撤回、`health_condition=healthy_control`，健康标签置信度 ≥ `--min-health-confidence`（默认 0.7）；
- 排除：明确妊娠/哺乳；`intervention` 非空且非 `no_intervention`；`intervention_detail` 含 antibiotic/bowel/deworm；`medication` 含降糖药、泻药、PPI、抗抑郁/抗精神病药、他汀、降压药；婴儿队列中的母亲（`family_role=mother` 且 `in_infant_catalog`）；`sample_life_stage` 为 neonate/infant/child/adolescent 或 `age_category=child`；数字年龄 < 18 或 > 90 岁；
- 年龄：`--age-policy numeric`（默认，数字年龄且年龄字段置信度 ≥ 0.7）或 `numeric_or_life_stage`；
- 抗生素：`--antibiotics-policy no`（默认，明确未用且置信度 ≥ 0.7）或 `no_or_unrecorded`（明确在用者仍排除）；
- 质控：分类到种比例 ≥ 0.5、物种 ≥ 10、reads ≥ 1e6；物种谱来源必须全部是 GTDB / R232 / Sandpiper 2.0.1；
- 身份为 `study_accession + person_key`；每人取最早一份合格谱：先比 `days_since_first_sample`，再比 `collection_date` 的起始日期（`2016/2017`、`2013-01/2014-05`、`2018` 等混合格式解析为可比日期），最后比 `sample_key`；
- `source_samples` 列记录 BioSample/SRA 样本号；比较时与待测的 `sample_id`、`sample_accession`、`biosample_accession`、`NCBI_accession`、`source_samples`（metadata 与 provenance）比对，命中即按同一样本排除；
- 国家转为 ISO 3166-1 alpha-3（与 cMD 一致）。

2026-12-08 导出（package_added ≤ 1.34.0）默认参数：**4,989 名独立个体、89 项研究、5,837 个物种**，各排除原因的人数见 manifest 的 `exclusions`。

## GTDB 口径 MR 评分

`scripts/prepare_mrepo_disease_risk.py` / `scripts/prepare_mrepo_diet_nutrition.py`：

- 健康成人默认 `--antibiotics-policy no_or_unrecorded`（与 cMD MR 包一致），可用 `--country CHN` 只用中国健康成人（不传为全量）；
- MR 性状按 GTDB R232 匹配：去掉 GTDB 后缀，旧版名桥接到 R232（`Agathobacter → Roseburia`、`Bariatricus comes → Allocoprococcus comes`、`Dysosmobacter welbionis → Oscillibacter welbionis`），不再经 MetaPhlAn 改名表；每个病种/营养素记录实际用到的证据权重占比；
- 特征为截断后的物种、属相对丰度（% 根覆盖度）及 α 多样性，在健康成人上标准化；
- 疾病患者分布只对 MicrobiomeRepo 中 ≥30 例且 ≥2 项研究的病种生成（病种由 `health_condition` 与整理后的疾病描述匹配，见 `scripts/mrepo_mr_common.py`），其余留空不造假；
- 报告 `audit` 记录 `provider`、`taxonomy`、截断阈值与 `coverage_weight_share`；回退到 cMD 时记录 `mrepo_fallback_reason`。

2026-12-08 导出：全量 **10,787 名健康成人**，102 个疾病终点全部可评分，其中 13 个有达标 MicrobiomeRepo 患者队列（T2D、IBD、肥胖、高血压、肝病、类风湿关节炎、帕金森病等）；`--country CHN` 为 1,836 名健康成人、6 个终点有患者队列；膳食营养 22 个营养素全部可评分。

## 部署（gpu02 示例）

1. SingleM 环境与元包（Zenodo 记录 20150069，约 2.2 GB）：

```bash
conda create -y -p "$WGS_BIOINFORMATICS_ENV_ROOT/singlem" -c conda-forge -c bioconda singlem=0.21.4
mkdir -p "$WGS_BIOINFORMATICS_DATABASE_ROOT/singlem"
"$WGS_BIOINFORMATICS_ENV_ROOT/singlem/bin/singlem" data --output-directory "$WGS_BIOINFORMATICS_DATABASE_ROOT/singlem"
```

2. 建包（只需 pyarrow，建包时临时提供即可；输出目录已存在时只校验，参数或源文件不同则报错，绝不覆盖）：

```bash
SRC=/storageB/zhanghaiyang/fmtha-data/fmt-databases/microbiomerepo/source/2026-12-08
REF=/storageB/zhanghaiyang/fmtha-data/var/reference/microbiomerepo
PYTHONPATH=src .venv/bin/python scripts/prepare_mrepo_reference.py --source-dir $SRC \
  --source-version 1.34.0-export-2026-12-08 --output $REF/v1
PYTHONPATH=src .venv/bin/python scripts/prepare_mrepo_reference.py --source-dir $SRC \
  --source-version 1.34.0-export-2026-12-08 --stratify-by country --output $REF/v1-by-country
PYTHONPATH=src .venv/bin/python scripts/prepare_mrepo_disease_risk.py --source-dir $SRC \
  --source-version 1.34.0-export-2026-12-08 --output $REF/disease-risk-gtdb-v1
PYTHONPATH=src .venv/bin/python scripts/prepare_mrepo_diet_nutrition.py --source-dir $SRC \
  --source-version 1.34.0-export-2026-12-08 --output $REF/diet-nutrition-gtdb-v1
```

（中国分层的 MR 包另加 `--country CHN` 并换输出目录。）

### 国家/地区分层

上传页的“国家/地区”下拉框（默认中国大陆 CHN，可选“其他或未知”）随表单提交为 ISO 3166-1 三位代码，API 校验后写入 group JSON 的 `country`，SingleM 流程把它记入 `provenance.json` 的 `comparison_metadata`，报告重算比较时据此匹配。

`WGS_MREPO_REFERENCE_DIR` 指向按国家分层的包（`v1-by-country`），`WGS_MREPO_POOLED_REFERENCE_DIR` 指向不分层的总体包（`v1`）。比较先用分层包；仅当待测缺少 `country`（`missing_matching_metadata`）或该国家排除同一个体后不足 30 人（`insufficient_subjects`）时改用总体包，audit 记录 `stratum_fallback`（原因、请求的分层、分层包人数），局限性中写明原因；分层成功时 audit 记录 `matched_stratum`（如 `{"country": "CHN"}`）。其他失败（缺谱、质控、版本不符）照常报告，不改用总体包。总体包必须 `stratify_by=[]`，否则不兜底。未设置 `WGS_MREPO_POOLED_REFERENCE_DIR` 时分层包按原规则精确匹配，不兜底。cMD 路径不受影响。

上传前已有的样本没有 `country`，自动用总体包。

3. `.env`：

```bash
WGS_HEALTHY_REFERENCE_PROVIDER=microbiomerepo
WGS_MREPO_REFERENCE_DIR=/storageB/zhanghaiyang/fmtha-data/var/reference/microbiomerepo/v1-by-country
WGS_MREPO_POOLED_REFERENCE_DIR=/storageB/zhanghaiyang/fmtha-data/var/reference/microbiomerepo/v1
WGS_MREPO_PROFILES_DIR=/storageB/zhanghaiyang/fmtha-data/var/reference-targets/microbiomerepo
WGS_MREPO_DISEASE_RISK_DIR=/storageB/zhanghaiyang/fmtha-data/var/reference/microbiomerepo/disease-risk-gtdb-v1
WGS_MREPO_DIET_NUTRITION_DIR=/storageB/zhanghaiyang/fmtha-data/var/reference/microbiomerepo/diet-nutrition-gtdb-v1
```

默认目录（未设置 `WGS_MREPO_REFERENCE_DIR` 时）为 `<WGS_WORKSPACE>/reference/microbiomerepo/v1`。然后 `bash deploy/restart.sh`。已有样本补跑 SingleM 谱：

```bash
PYTHONPATH=src .venv/bin/python -m wgs_agent.pipeline.singlem_workflow \
  --sample-id SAMPLE --output-root /path/to/bioinformatics --group-json /path/to/SAMPLE.json --threads 8
```

切回 cMD 只需把 provider 改回 `cmd` 并去掉两个 MR 目录变量；两套独立谱各自保留。消费者版缓存键包含 provider 与各参考包摘要，切换后自动重建。

## 显示与命名

- 物种按 GTDB R232 命名。`wgs_agent.reporting.gtdb_names` 为报告与消费者版共享的映射（如 `Roseburia rectalis → Eubacterium rectale`、`Faecalibacterium duncaniae/longum/taiwanense → F. prausnitzii`、`Methanocatella smithii → Methanobrevibacter smithii`、乳杆菌各新属）。
- 消费者版重点菌查找、组成比较和专业版第三章都经该映射与主分析谱对应；GTDB 拆分的种只取丰度最高的一支，第三章标注"GTDB分支"，不等同于合并种；精确同名但未检出（0%）的分支不会挡住同种已检出的分支。
- 报告证据中省略待测未检出且参考 P5=P95=0 的零宽稀疏物种（`healthy_comparison` 原始统计不变），避免 6,000 多个物种使报告 JSON 膨胀。

## 局限

- 健康标签、年龄、抗生素、干预、用药等字段部分由 MicrobiomeRepo 从原文全文或摘要自动提取并附置信度，不是临床筛查结果。
- 参考谱基于未去宿主的公开原始数据，待测为本地去宿主 reads。
- 患者队列按整理后的疾病描述匹配 FinnGen 终点，定义与 FinnGen 不完全一致；AUC 仅描述区分程度。
- MicrobiomeRepo 目录不含 run 编号，同一个体排除依赖 BioSample/个体编号。
