# MicrobiomeRepo健康参考（SingleM / GTDB R232）

`WGS_HEALTHY_REFERENCE_PROVIDER=microbiomerepo` 时，健康人群对照改用 MicrobiomeRepo 整理的公开健康成人粪便宏基因组，待测样本另跑一条 SingleM 定量流程。未设置或设为 `cmd` 时行为与原来完全相同（见 [cMD指南](CMD_REFERENCE.md)）。

## 和 cMD 的分工

| | cMD（`cmd`） | MicrobiomeRepo（`microbiomerepo`） |
|---|---|---|
| 参考谱 | cMD3 已发表 MetaPhlAn 3 / v30 谱 | Sandpiper 2.0.1 的 SingleM / GTDB R232 谱（随 MicrobiomeRepo 分发） |
| 待测谱 | MetaPhlAn 3.0.14 + `mpa_v30_CHOCOPhlAn_201901` | SingleM **0.21.4** + `S6.5.0.GTDB_r232.metapackage_20260319` |
| 物种命名 | NCBI（MetaPhlAn） | GTDB R232 |
| 归一化 | `species_classified_sum_100_v1` | `gtdb_species_classified_sum_100_v1`（分类到种的覆盖度内归一化） |
| 健康对照比较 | provider=cmd 时 | provider=microbiomerepo 时 |
| 人群模型、疾病/膳食MR评分 | 始终使用 cMD 独立谱 | 不变，仍用 cMD 独立谱 |

选 `microbiomerepo` 时 MetaPhlAn3 独立谱照常生成（`WGS_CMD_AUTO_PROFILE` 控制），因为肠龄、肠型、健康指数、患病人群参考和 MR 评分仍基于 cMD。两条独立谱互不替代、不相加。

## 版本契约

- 参考：manifest 的 `pipeline` 精确为 `{"profiler": "SingleM", "profiler_version": "sandpiper-2.0.1", "database_version": "GTDB_R232"}`。Sandpiper 未公布每份谱的 `singlem pipe` 小版本，保持"未公布"，不拿待测版本冒充。
- 待测：`provenance.json` 的 `pipeline` 与谱头必须精确等于 `mrepo.TARGET_PIPELINE`（SingleM 0.21.4、GTDB_R232、上述元包）。工作流启动时核对 `singlem --version` 与元包 `CONTENTS.json`（`taxonomy_database_version` 含 232；Zenodo backpack 的 `data_version` 为 6.5.0），不符即失败，不回退到 MetaPhlAn 谱。
- 待测谱格式（`profile.tsv`）：由 SingleM 未填充 condensed 谱换算。condensed 谱每行只含该层级自身的覆盖度，根覆盖度为全部行之和；物种相对丰度 = 物种覆盖度 / 根覆盖度 × 100，与 MicrobiomeRepo 的 `relabund` 口径一致。谱头另记 `root_coverage`、`species_coverage`、`known_species_fraction`。

## 参考人群筛选

`scripts/prepare_mrepo_reference.py` 读取 `catalog_sample_metadata_wide.parquet` 与 `all_samples_species_long.parquet`：

- `body_site_code=gut_stool`、`sample_type=specimen`、`has_dna=true`、未撤回（`release_retired` 为空）、`health_condition=healthy_control`；
- 健康标签置信度 ≥ `--min-health-confidence`（默认 0.7，会去掉仅凭摘要推断、置信度 0.5 的标签）；
- 排除明确妊娠/哺乳（"non-pregnant"、"pregnancy history" 不排除）；
- 年龄：`--age-policy numeric`（默认，数字年龄 ≥18）或 `numeric_or_life_stage`（另纳入无数字年龄但标为 adult/elderly 者；这些人不参与年龄段分层）；
- 抗生素：`--antibiotics-policy no`（默认，仅明确未用）或 `no_or_unrecorded`（明确在用者仍排除）；
- 质控（同样用于待测）：分类到种的覆盖度比例 ≥ `--min-known-species-fraction`（默认 0.5）、检出物种 ≥ `--min-species`（默认 10）；参考另要求测序 reads ≥ `--min-reads`（默认 1e6）；
- 物种谱来源必须全部是 GTDB / R232 / Sandpiper 2.0.1，否则拒绝建包；
- 身份为 `study_accession + person_key`（MicrobiomeRepo 的 person_key 只在研究内唯一），每人取最早一份合格谱；
- 国家统一转为 ISO 3166-1 alpha-3（与 cMD 一致，也避免纳米比亚 "NA" 被当作缺失）。

2026-12-08 导出数据（package_added ≤ 1.34.0）在默认参数下：**5,457 名独立个体、95 项研究、6,022 个物种**。各排除原因的人数写在 manifest 的 `exclusions`。

待测样本分类到种的比例或物种数低于参考门槛时，返回 `target_low_species_resolution`，不做比较。

## 部署（gpu02 示例）

1. SingleM 环境（固定版本）：

```bash
conda create -y -p "$WGS_BIOINFORMATICS_ENV_ROOT/singlem" -c conda-forge -c bioconda singlem=0.21.4
```

2. 元包（Zenodo 记录 20150069，约 2.2 GB）：

```bash
mkdir -p "$WGS_BIOINFORMATICS_DATABASE_ROOT/singlem"
"$WGS_BIOINFORMATICS_ENV_ROOT/singlem/bin/singlem" data --output-directory "$WGS_BIOINFORMATICS_DATABASE_ROOT/singlem"
```

得到 `$WGS_BIOINFORMATICS_DATABASE_ROOT/singlem/S6.5.0.GTDB_r232.metapackage_20260319.smpkg.zb`（默认查找位置；也可用 `WGS_SINGLEM_METAPACKAGE` 指定）。

3. 建参考包（只需 pyarrow，建包时临时提供即可）：

```bash
.venv/bin/python -m pip install pyarrow   # 或 pip install --target <dir> pyarrow 后加入 PYTHONPATH
PYTHONPATH=src .venv/bin/python scripts/prepare_mrepo_reference.py \
  --source-dir /storageB/zhanghaiyang/fmtha-data/fmt-databases/microbiomerepo/source/2026-12-08 \
  --source-version 1.34.0-export-2026-12-08 \
  --output /storageB/zhanghaiyang/fmtha-data/var/reference/microbiomerepo/healthy-v1
```

输出目录已存在时只校验：参数和源文件一致返回 `already_built`，否则报错，绝不覆盖。需要分层时加 `--stratify-by country sex age_band`（规则同 cMD）。

4. `.env`：

```bash
WGS_HEALTHY_REFERENCE_PROVIDER=microbiomerepo
WGS_MREPO_REFERENCE_DIR=/storageB/zhanghaiyang/fmtha-data/var/reference/microbiomerepo/healthy-v1
WGS_MREPO_PROFILES_DIR=/storageB/zhanghaiyang/fmtha-data/var/reference-targets/microbiomerepo
# 可选：WGS_SINGLEM_BIN、WGS_SINGLEM_METAPACKAGE、WGS_SINGLEM_THREADS、WGS_MREPO_AUTO_PROFILE=true
```

然后 `bash deploy/restart.sh`。之后的 postfmt 流程会先跑 cMD 工作流，再跑 SingleM 工作流；已有样本可单独补跑：

```bash
PYTHONPATH=src .venv/bin/python -m wgs_agent.pipeline.singlem_workflow \
  --sample-id SAMPLE --output-root /path/to/bioinformatics --group-json /path/to/SAMPLE.json --threads 8
```

切回 cMD 只需把 provider 改回 `cmd`；两套独立谱各自保留。

## 性能

默认参考包（5,457 × 6,022）在 gpu02 上单样本比较约 8 秒（缓存后），峰值内存约 1.5 GB；建包约 20 秒、峰值约 3 GB。物种数比 cMD 多得多，绝大多数是低流行度物种，它们在参考中 P5=P95=0，按统一规则标为边界不确定，不计入确认越界数。

## 局限

- 健康标签、年龄、抗生素等字段部分由 MicrobiomeRepo 从原文全文或摘要自动提取，附置信度；不是临床筛查结果。
- 参考谱基于未去宿主的公开原始数据，待测为本地去宿主 reads；比较只用分类到种的部分。
- MicrobiomeRepo 目录不含 run 编号，参考与待测的同一个体排除依赖 BioSample/个体编号。
- 报告和消费者版里的物种名为 GTDB R232 命名；消费者版查找重点菌时会把 GTDB 后缀（如 `Blautia_A`）和常见改名（如 `Phocaeicola vulgatus` → `Bacteroides vulgatus`）映射回 MetaPhlAn 写法，GTDB 拆分的种取丰度最高的一支。
