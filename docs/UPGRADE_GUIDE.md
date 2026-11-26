# 存量环境平滑无损升级手册：v1.x -> v2.0（含统一门户首页与全量业务增强）

适用对象：已经按 [`DEPLOYMENT_GUIDE.md`](DEPLOYMENT_GUIDE.md) 部署过 v1.x（10 月底版本）并在生产使用的环境。全新环境请直接按部署手册从头部署，不用看本手册。

本手册**从上到下顺序执行即可**：每一步需要的命令都直接写在这一步里，不用翻回前面，也不用跳到别的文档。

---

## 0. 阅读与执行路径速查指南

| 顺序 | 步骤 | 是否必做 | 预计耗时 | 做完看到什么才算成功 |
| :-: | :--- | :-: | :-: | :--- |
| 1 | Step 1：打开 Cloud Shell、备份配置与总控表、拉取新代码 | 必做 | 5 分钟 | 备份文件已生成；`terraform -version` ≥ 1.9；`DEPLOY_CMD` 打印出一条 `gcloud builds submit ...` 命令 |
| 2 | Step 2：配置首页快捷按钮 / 全局并发上限 | **可选** | 3 分钟 | 不需要就直接跳到 Step 3 |
| 3 | Step 3：变更预览（`_APPLY=false`） | 必做 | 5–10 分钟 | 日志末尾 `APPLY=false: plan only, nothing was changed.`，且**没有** `terraform_data.stack_teardown` 被删除 / 替换 |
| 4 | Step 4：正式升级部署（`_APPLY=true`） | 必做 | 8–15 分钟 | 日志出现 `CONVERGED: post-apply plan is empty.`，构建状态 `SUCCESS` |
| 5 | Step 5：一键无损升级在线 SOP 总控表 | 必做 | 3 分钟 | 打印 `refreshed tab(s) from the snapshot`、`done: https://docs.google.com/spreadsheets/d/...` |
| 6 | Step 6：升级后线上验收与新功能启用 | 必做 | 5 分钟 | 门户首页、历史任务、新页签、测试视频都正常 |

- **总耗时约 25–35 分钟**。升级过程中历史报告、复核记录、Dashboard 旧链接**一直可以访问**，没有停机窗口。
- 建议在**白天、没有定时巡检批次在跑的时候**升级：看 `Tab2_Scheduled_Jobs` 里各行的触发时间，避开每个触发时间**之后的 2 小时**（系统在这 2 小时内仍会补触发），也确认门户里没有正在运行的稽核任务。
- **为什么先升级代码（Step 3–4）、后升级总控表（Step 5）**：旧版程序每 15 分钟会检查一次总控表，看到它不认识的新表头（`Trigger_Hour_SGT`）会把表头改回旧格式、但不换算小时数，定时巡检就会错开 8 小时。新版程序则同时认识新旧两种表头：总控表还没升级时，它按原来的 UTC 时间照常触发，并会自动把 `Tab2` 换算成新加坡时间。所以**一定按本手册的顺序做**。

---

## 1. 升级总览与无损承诺

### 1.1 这次升级带来什么（10 月底 v1 之后的新能力）

1. **统一门户首页**：`<portal_url>/portal` 一个页面看全部稽核任务（GE 发起 / 定时巡检 / 黄金集测评），每页 20 条，「人工复核状态」（未复核 / 复核中 / 复核完成）几秒内自动加载；首页上方可以放自定义快捷按钮（`portal_quick_links`，可选）。复核台的视频播放弹窗右上角有两个按钮：**证据切片**和**该时间点前后 5 分钟原片**。
2. **业务规则 v2**（24 条规则，在 `Prompt_v1.0_Standard` 页签里）：全球门店豁免帽子 / 发网；后厨看手机豁免，但**前台接待时看手机是红线**；9 类高危污染动作之后必须洗手；垃圾抽屉外把手豁免；判断手部接触前后 `±5 秒` 画面无遮挡，避免把黑手套误判为徒手。
3. **智能证据切片**：普通违规切 12–20 秒短片；有因果链的违规（例如先碰地面再碰食材）最长 60 秒；跨切片接力，并在每片最后 10 秒复核，消除跨片「幽灵」误报；同一视频同一大类的违规自动合并成一张卡片；`UNVERIFIED`（待人工确认）单独分组计数。
4. **跨国差异化豁免**：新页签 `Tab5_Country_Overrides`，按门店目录名识别国家（例如新加坡 `SG`、马来西亚 `MY`），可以免口罩 / 手套，徒手抓即食食材降为普通项。默认是 `PAUSED`（不生效），需要时再开。
5. **60–100 家门店规模化并发控制**：`Tab2_Scheduled_Jobs` 新增 J 列 `Max_Concurrent_Stores`（每条规则同时跑几家店，留空 = 10）；同一批次只发一条汇总通知；单段视频超时会快速降级，不会卡死；读不到 SOP 表时直接报错，不会悄悄改用内置规则。

### 1.2 哪些东西会更新

| 会更新的 | 怎么更新 |
| :--- | :--- |
| Cloud Run `<p>-worker`、`<p>-worker-job`、Dashboard `<p>-portal`、Agent Engine `<p>-agent` | Step 4 的流水线**就地更新**为新镜像 |
| 在线 SOP 总控表的 `Tab0_Version_Control` | Step 5 刷新表头和说明；**你选好的生效规则页签、模型和自己加的候选模型都保留** |
| 在线 SOP 总控表的 `Prompt_v1.0_Standard` | Step 5 换成 24 条 v2 规则（10 列，多了 J 列 `merge_window_sec`） |
| 在线 SOP 总控表的 `Tab2_Scheduled_Jobs` | Step 5 只改表头和 D 列：`Trigger_Hour_UTC` 换算成 `Trigger_Hour_SGT`（同一时刻，例如 UTC `18` -> 新加坡 `02`），补 J 列表头 `Max_Concurrent_Stores` |
| 在线 SOP 总控表的 `Tab4_Spot_Check` | Step 5 只补 J 列表头 `merge_window_sec` |
| 在线 SOP 总控表新增 `Tab5_Country_Overrides` | Step 5 新建，带 `SG`、`MY` 两行示例（`PAUSED`，不生效） |

### 1.3 哪些东西 100% 原样保留

- **Dashboard 的 IAP 登录配置**（包括你们已配好的 Custom OAuth）：部署脚本 `deploy/deploy_portal_service.py` 只更新服务的 `iapEnabled / invokerIamDisabled / ingress / template` 四项，**不碰 IAP 的 OAuth 设置**。
- **Workspace 机器人账号与全网域委派（DWD）授权**：不用找超级管理员重新授权。
- **Google Chat Webhook**：存放在 Workspace 桶里的 Webhook 文件不动。
- **全部历史门店报告表、证据切片、复核记录、审计日志**：都不动；旧的 Dashboard 链接继续有效。
- **`<env>.tfvars` 与 `<env>.gcs.tfbackend`**：不用改任何必填项就能直接升级。新版只多了两个可选变量（`portal_quick_links`、`scheduled_max_concurrent_stores_total`），不填就是默认行为。升级**不会**触发 `terraform_data.stack_teardown` 重建，**GE 应用网址、GE 应用 ID、Agent ID 都不变**。
- **`bootstrap/`**：新版没有改动，**不用重跑**。
- **在线 SOP 总控表里的业务配置**：`Tab2` 每一行的门店目录、督导邮箱、`Enabled`、`Last_Run_Status`；`Tab3` 全部测评行；`Tab4` 全部专项规则；`Prompt_v1.1_Standard` 里你们自己写的草稿规则；已存在的 `Tab5_Country_Overrides`。

> [!IMPORTANT]
> 唯一会被覆盖的业务内容是 `Prompt_v1.0_Standard` 页签（换成 v2 规则）。如果你们在 v1 期间直接改过这个页签里的规则，Step 1 做的「创建副本」里会留有原样，升级后可以把需要的行复制回来（建议放到 `Prompt_v1.1_Standard` 再测）。

---

## Step 1：打开 Cloud Shell、备份配置与总控表、拉取最新代码

**1-1. 打开终端并准备环境。** 在 GCP 控制台右上角点 **激活 Cloud Shell**（本地 Mac / Linux 终端也可以），粘贴执行：

```bash
cd ~/cctv-audit-with-GE   # 改成你们当初部署用的代码根目录（main.tf 所在目录）
gcloud config set project <PROJECT_ID>

# 关闭 Cloud Shell 容器内不通的 IPv6（避免 terraform 报 cannot assign requested address）
sudo sysctl -w net.ipv6.conf.all.disable_ipv6=1 net.ipv6.conf.default.disable_ipv6=1 2>/dev/null || true

# 确保 Terraform >= 1.9（版本过旧时自动安装 1.9.5 到 ~/.local/bin）
if ! terraform version -json 2>/dev/null | python3 -c "import sys,json; v=json.load(sys.stdin).get('terraform_version','0.0'); sys.exit(0 if tuple(map(int,v.split('.')[:2]))>=(1,9) else 1)"; then
  mkdir -p ~/.local/bin
  curl -fsSL https://releases.hashicorp.com/terraform/1.9.5/terraform_1.9.5_linux_amd64.zip -o /tmp/tf.zip
  unzip -o /tmp/tf.zip -d ~/.local/bin && rm -f /tmp/tf.zip
  export PATH="$HOME/.local/bin:$PATH"
fi
terraform -version
```

**1-2. 备份四个配置文件**（把 `<env>` 换成你们的配置文件名，例如 `prod`）：

```bash
ENV=<env>
BACKUP=~/cctv-upgrade-backup-$(date +%Y%m%d-%H%M)
mkdir -p "$BACKUP/bootstrap"
cp ${ENV}.tfvars ${ENV}.gcs.tfbackend "$BACKUP/"
cp bootstrap/${ENV}.tfvars bootstrap/${ENV}.gcs.tfbackend "$BACKUP/bootstrap/"
ls -R "$BACKUP"
```

**1-3. 给在线 SOP 总控表留一份 1 秒可恢复的安全网**（浏览器里操作，二选一，推荐都做）：

- 打开总控表 → **文件 → 创建副本**，副本名填 `SOP总控表-v1升级前备份`。
- 打开总控表 → **文件 → 版本记录 → 为当前版本命名**，填 `v1-升级前`。以后可以在「版本记录」里一键恢复到这个版本。

**1-4. 拉取最新代码**（二选一）：

- 用 Git 交付的：
  ```bash
  git pull
  ```
  你们自己的 `<env>.tfvars` / `<env>.gcs.tfbackend` 不会被覆盖。
- 用离线代码包交付的：在 Cloud Shell 右上角 **`⋮` → 上传** 新代码包，然后解压到临时目录、再覆盖复制进代码根目录（把文件名换成实际的包名；复制只会覆盖同名文件，你们的 `<env>.tfvars` 等不会被删）：
  ```bash
  rm -rf /tmp/cctv-new && mkdir -p /tmp/cctv-new && unzip -q -o ~/<新版代码包>.zip -d /tmp/cctv-new
  NEW="$(dirname "$(find /tmp/cctv-new -maxdepth 3 -name main.tf -not -path '*/bootstrap/*' | head -1)")"
  cp -a "$NEW"/. ~/cctv-audit-with-GE/
  cd ~/cctv-audit-with-GE && ls ${ENV}.tfvars bootstrap/${ENV}.tfvars
  ```
  最后一行应列出两个配置文件（万一缺失，从 `$BACKUP` 复制回来）。

**1-5. 取出这套环境专用的部署命令**（只读 bootstrap 的输出，不改任何东西）：

```bash
cd bootstrap
terraform init -reconfigure -backend-config=${ENV}.gcs.tfbackend > /dev/null
DEPLOY_CMD="$(terraform output -raw manual_deploy_command)"
cd ..
echo "$DEPLOY_CMD"
```

应打印一条以 `gcloud builds submit --project=<PROJECT_ID> --region=<region> --config=cloudbuild.yaml` 开头、以 `--substitutions=_ENV=<env>,_REGION=...,_REPO=...,_IMAGE=...,_DEPLOYER_SA_ID=...` 结尾的命令。

> 如果 `terraform output` 报错（例如找不到状态），用下面这条手写命令代替，`<p>` 是 `name_prefix`（`_REPO` / `_DEPLOYER_SA_ID` 要和当初部署时一致，可在 Cloud Build 历史记录里查看上一次构建的替换变量）：
> ```bash
> DEPLOY_CMD="gcloud builds submit --project=<PROJECT_ID> --region=<region> --config=cloudbuild.yaml --gcs-source-staging-dir=gs://<PROJECT_ID>-tfstate/source --service-account=projects/<PROJECT_ID>/serviceAccounts/<p>-deployer@<PROJECT_ID>.iam.gserviceaccount.com --substitutions=_ENV=<env>,_REGION=<region>,_REPO=<p>-images,_IMAGE=cctv-audit-worker,_DEPLOYER_SA_ID=<p>-deployer"
> ```

**【阶段门禁】** 同时满足以下三点才继续：① `ls -R "$BACKUP"` 能看到 4 个备份文件；② `terraform -version` 显示 `v1.9` 或更高；③ `echo "$DEPLOY_CMD"` 打印出完整的 `gcloud builds submit ...` 命令。
- 现在**不需要**配置首页快捷按钮或调整全局并发上限 → **跳过 Step 2，直接做 Step 3**。
- 需要 → 做 Step 2。

---

## Step 2（可选）：配置门户首页快捷按钮与全局并发上限

**不做这一步完全不影响升级**：首页照常能用（快捷区只显示自动生成的「⚙️ SOP 总控表」按钮），定时巡检全局并发上限保持默认 20。以后想加，改完 `<env>.tfvars` 再按 Step 3、Step 4 重跑一次即可。

**2-1. 首页快捷按钮**：在 `<env>.tfvars` 末尾追加（链接必须 `https://` 开头；按钮数量、名称可自定；`id` 不重复即可）：

```hcl
portal_quick_links = [
  { id = "ge",     title_zh = "💬 打开 GE 发起稽核",  title_en = "💬 Launch Audit in GE",     url = "https://vertexaisearch.cloud.google.com/home/cid/<...>" },
  { id = "chat",   title_zh = "🔔 稽核通知群",        title_en = "🔔 Audit Alert Space",      url = "https://chat.google.com/room/<space-id>" },
  { id = "drive",  title_zh = "📁 门店监控视频总目录", title_en = "📁 Store CCTV Drive Root",  url = "https://drive.google.com/drive/folders/<root-folder-id>" },
]
```

- GE 网页地址：在 GE 网页端打开你们的稽核应用后复制浏览器地址栏。
- Chat 群链接：在通知群任意一条消息上「复制链接」，或复制浏览器地址栏。

**2-2. 定时巡检全局并发上限**（所有 `Tab2` 规则加起来同时跑多少家门店，默认 `20`，可填 `1`–`100`；请先确认所在区域的 Cloud Run CPU / 内存配额够用，每家门店作业 4 vCPU / 16 GiB）：

```hcl
scheduled_max_concurrent_stores_total = 20
```

**【阶段门禁】** 保存 `<env>.tfvars` 后执行 `grep -nE 'portal_quick_links|scheduled_max_concurrent_stores_total' ${ENV}.tfvars`，能看到刚加的内容即可继续 Step 3。

---

## Step 3：运行 Cloud Build 变更预览（`_APPLY=false`，安全门禁，必做）

在 Step 1 的同一个终端、同一个代码根目录执行：

```bash
eval "${DEPLOY_CMD},_APPLY=false"
```

> 如果 Cloud Shell 中途断开过（变量丢失），先重新执行下面四行再执行上面那条：
> ```bash
> cd ~/cctv-audit-with-GE && ENV=<env>
> cd bootstrap && terraform init -reconfigure -backend-config=${ENV}.gcs.tfbackend > /dev/null
> DEPLOY_CMD="$(terraform output -raw manual_deploy_command)" && cd ..
> echo "$DEPLOY_CMD"
> ```

流水线会先构建新镜像（第一次约 5–8 分钟），然后只做 `terraform plan`，**不改任何线上资源**。日志会实时打印在终端里，也可以在 GCP 控制台 → Cloud Build → 历史记录里查看。

**怎么读结果**：在 `terraform` 步骤里找 `Plan: X to add, Y to change, Z to destroy` 这一行和它上面列出的资源。

| 正常（可以继续） | 红线（立即停止，不要做 Step 4，把日志发给我方） |
| :--- | :--- |
| `terraform_data.vertex_reasoning_engine` **must be replaced**（Agent Engine 就地换新镜像，GE 里的 Agent 不变） | `terraform_data.stack_teardown` 出现在 replace / destroy 里（会触发整套拆除，包括 GE 应用） |
| `terraform_data.portal_service[0]` **must be replaced**（重新部署 Dashboard，IAP OAuth 配置不变） | 任何 `google_storage_bucket.*` 被 destroy / replace |
| `google_cloud_run_v2_service.cctv_audit_worker[0]`、`google_cloud_run_v2_job.cctv_audit_job_worker[0]` **updated in-place** | 任何 `google_cloud_scheduler_job.*` 或 IAM 成员被 destroy |
| `Z to destroy` 里只计入上面两个 `terraform_data` 的替换（它们没有销毁动作，只是重新执行部署脚本） | 其他任何看不懂的 destroy |

快速自查红线（在终端输出里搜索）：

```bash
gcloud builds list --project=<PROJECT_ID> --region=<region> --limit=1 --format='value(id)' \
  | xargs -I{} gcloud builds log {} --project=<PROJECT_ID> --region=<region> \
  | grep -nE 'stack_teardown|google_storage_bucket\..* (destroy|replace)|Plan:'
```

期望：**没有任何一行包含 `stack_teardown`**；`Plan:` 那一行存在。

**【阶段门禁】** 终端最后出现 `APPLY=false: plan only, nothing was changed.` 且构建状态为 `SUCCESS`（终端最后一行表格的 `STATUS` 列），并且上面的自查命令里**没有 `stack_teardown`** → 继续 Step 4。出现任何红线 → 停止，不要继续。

---

## Step 4：执行正式平滑升级部署（`_APPLY=true`）

在同一个终端执行（不带 `_APPLY=false` 就是正式部署）：

```bash
eval "$DEPLOY_CMD"
```

- 镜像已在 Step 3 构建好，这次直接复用。Agent Engine 更新最慢，整次约 **8–15 分钟**。浏览器标签页断开也不影响云端构建，可以在 Cloud Build 历史记录里继续看。
- apply 之后流水线会再跑一次 plan，必须为空：日志出现 **`CONVERGED: post-apply plan is empty.`**，随后打印全部 `terraform output`（其中 `portal_url` 是 Dashboard 地址，后面 Step 6 要用），最后终端表格的 `STATUS` 列为 `SUCCESS`。
- 如果出现 `NOT CONVERGED`，构建会标记失败，请把日志发给我方，不要反复重跑。

**【阶段门禁】** 看到 `CONVERGED: post-apply plan is empty.` 且构建 `SUCCESS` → 继续 Step 5。此时新版程序已经在线，旧的定时巡检按原来的时刻照常触发。

---

## Step 5：一键无损升级在线 SOP 总控表（保留现有定时任务与测评配置）

**5-1. 准备运行脚本用的 Python 环境**（脚本需要 `requirements.txt` 里的 `google-api-python-client`、`pydantic`、`pyyaml` 等依赖；`deploy/requirements-deploy.txt` 不够用，会报 `ModuleNotFoundError`）：

```bash
python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
.venv/bin/python -c "import googleapiclient, pydantic, yaml; print('deps OK')"
```

应打印 `deps OK`（首次安装约 1–2 分钟；当初部署时建过 `.venv` 的，这里会就地更新依赖）。

**5-2. 执行升级**（`<MASTER_SHEET_ID>` 填总控表 ID，就是 `<env>.tfvars` 里 `master_prompt_sheet_id` 的值，也可以直接粘贴总控表浏览器链接）：

```bash
grep -n master_prompt_sheet_id ${ENV}.tfvars      # 看一眼总控表 ID
.venv/bin/python scripts/init_sop_sheet.py \
  --tfvars ${ENV}.tfvars \
  --sheet-id "<MASTER_SHEET_ID>" \
  --overwrite \
  --preserve-config-tabs
```

脚本以机器人账号身份（DWD）读写总控表，和当初建表时的权限一样。如果提示拿不到凭据，先执行 `gcloud auth application-default login` 再重试。

**5-3. 对照输出确认结果**（行的顺序可能略有不同）：

| 输出行 | 含义 |
| :--- | :--- |
| `snapshot OK: [... ('Prompt_v1.0_Standard', 24) ... ('Tab5_Country_Overrides', 2)] (rows excl. header)` | 新版规则包校验通过：24 条 v2 规则 |
| `--preserve-config-tabs: keeping live data of ['Tab2_Scheduled_Jobs', 'Tab3_Golden_Eval', 'Tab4_Spot_Check']` | 这些页签的数据行原样保留，不清空、不重写 |
| `--preserve-config-tabs: keeping N customer draft rule row(s) in Prompt_v1.1_Standard` | `Prompt_v1.1_Standard` 里有你们的草稿规则，原样保留（没有草稿时不打印这行） |
| `--preserve-config-tabs: keeping live Tab0 choices {...}` | 你们在 `Tab0` 里选的生效规则页签 / 模型和默认值不同，已保留（与默认值相同时不打印这行） |
| `created new tab(s): ['Tab5_Country_Overrides']` | 新建了跨国豁免页签（带 `SG`、`MY` 两行示例，`PAUSED`） |
| `refreshed tab(s) from the snapshot: ['Tab0_Version_Control', 'Prompt_v1.0_Standard']` | `Prompt_v1.0_Standard` 已换成 v2 规则（10 列）；`Tab0` 已刷新 |
| `upgraded in place: Tab2_Scheduled_Jobs: Trigger_Hour_UTC -> Trigger_Hour_SGT (N row(s) converted UTC+8, same run instant)` | `Tab2` 的 D 列已从 UTC 换算成新加坡时间，触发时刻不变（例如 `18` -> `02`） |
| `upgraded in place: Tab2_Scheduled_Jobs: added Col J header Max_Concurrent_Stores (blank = default 10)` | `Tab2` 补上 J 列表头 |
| `upgraded in place: Tab4_Spot_Check: added Col J header merge_window_sec (blank = 0, no merging)` | `Tab4` 补上 J 列表头 |
| `done: https://docs.google.com/spreadsheets/d/<ID>/edit` | 全部写完并逐格读回校验通过 |

> [!NOTE]
> Step 4 部署完成后，新版程序在下一个 15 分钟刻度会自动把 `Tab2` 换算成新加坡时间并补 J 列表头，也会自动建好 `Tab5_Country_Overrides`。如果它已经先做了，这里就不会再打印 `Tab2 ... Trigger_Hour_UTC -> Trigger_Hour_SGT` / `created new tab(s): ['Tab5_Country_Overrides']`，`keeping live data of` 列表里会多出 `Tab5_Country_Overrides`，这是正常的。**脚本可以重复执行**，第二次执行不会再改动任何配置页签。

**5-4. 打开总控表目视确认**：

- `Tab2_Scheduled_Jobs`：D1 = `Trigger_Hour_SGT`、E1 = `Trigger_Minute_SGT`、J1 = `Max_Concurrent_Stores`；每一行门店目录、督导邮箱、`Enabled` 都还在；D 列小时数 = 原来的 UTC 小时 + 8（超过 24 减 24）。
- `Prompt_v1.0_Standard`：24 行规则，最后一列 J = `merge_window_sec`。
- 底部多了 `Tab5_Country_Overrides` 页签。

**【阶段门禁】** 输出最后一行是 `done: https://docs.google.com/spreadsheets/d/...`，且 5-4 三项都对 → 继续 Step 6。如果 `Tab2` 小时数不对，到 **文件 → 版本记录** 恢复 `v1-升级前` 版本后，把输出发给我方。

---

## Step 6：升级后 5 分钟线上验收与新功能启用

**6-1. 统一门户首页与历史任务。** 首页地址 = Step 4 输出里的 `portal_url` 后面加 `/portal`。忘了的话在代码根目录执行：

```bash
terraform init -reconfigure -backend-config=${ENV}.gcs.tfbackend > /dev/null
echo "$(terraform output -raw portal_url)/portal"
```

用公司账号登录（登录方式和升级前完全一样），确认：任务列表里能看到升级前的历史任务；「人工复核状态」一列几秒内从「加载中…」变成具体状态；做了 Step 2 的，上方出现你配的快捷按钮。把这个地址发给督导团队收藏。

**6-2. 在总控表里按需启用新功能**（不改就保持原行为）：

- **跨国豁免 `Tab5_Country_Overrides`**：
  - `Country_Code`：国家代码，如 `SG`。
  - `Folder_Keywords`：用逗号分隔的关键词，和门店视频所在的 Drive 目录名（含上级目录）匹配，例如目录叫 `Singapore/ION Orchard` 就能被 `singapore` 匹配上。
  - `Exempt_Items`：豁免项，`MASK`（口罩）、`GLOVES`（手套）；豁免手套后，徒手抓即食食材从红线降为普通项。
  - `Disabled_Rule_IDs`：这个国家不检查的规则编号（可空）；`Extra_Prompt_Note`：给模型的补充说明（可空）。
  - `Enabled`：从 `PAUSED` 改成 **`ENABLED`** 才生效。改完最多 5 分钟后的新任务按新配置跑。
- **每条定时规则的并发上限 `Tab2_Scheduled_Jobs` J 列 `Max_Concurrent_Stores`**：留空 = `10`；门店多、想跑快一点填 `10`，想省配额填 `5`；可填 `1`–`50` 的整数。所有规则加起来还受 Step 2 的全局上限（默认 20）约束。

**6-3. 在 GE 里跑一个测试视频。** 打开 GE，进入稽核 Agent，点 Prompt chip `[Full Daily Audit] Please audit store videos: `，粘贴一个测试门店的 Drive 文件夹链接，回复 `Confirm and start`。完成后从 Chat 卡片或 GE 回复打开复核台，确认：

- 普通违规的证据切片约 12–20 秒；
- 同一视频同一大类的违规合并成一张卡片显示；
- `UNVERIFIED`（待人工确认）的告警单独分组计数；
- 点开视频播放弹窗，右上角有「证据切片」和「前后 5 分钟原片」两个按钮。

**【阶段门禁】** 6-1、6-3 都正常 → 升级完成。备份目录 `$BACKUP` 和总控表副本建议保留一周再删。

---

## 附：常见问题与一键回滚方案

| 现象 | 处理 |
| :--- | :--- |
| Step 3 / Step 4 报 `missing <env>.tfvars` | 没在代码根目录执行，或 `ENV` 写错：`cd ~/cctv-audit-with-GE && ls ${ENV}.tfvars` |
| 刚执行就报 403 `storage.objects.get` | 等 1–2 分钟重试 |
| Step 5 报 `ModuleNotFoundError` | 没装依赖：重新执行 5-1 |
| Step 5 报 `not a Google Sheet ID or Sheet URL` | `--sheet-id` 填了 Drive 文件夹链接；改填总控表链接或 `master_prompt_sheet_id` 的值 |
| Step 5 打印 `falling back to direct service account ...` 后报 403 | 机器人 DWD 拿不到令牌：确认 `<env>.tfvars` 的 `workspace_impersonate_user` 没改过、超管的 DWD 授权还在 |
| 定时巡检 `Last_Run_Status` 出现 `❌ Config Error` | 按提示改对应列；D 列只能是 `00`–`23`，E 列只能是 `00`/`15`/`30`/`45`，J 列只能是 `1`–`50` 的整数或留空 |

**回滚方案 A：只回滚 SOP 规则（5 分钟内生效，不用重新部署）**

- 把 `Tab0_Version_Control` 的 `Active_Prompt_Version` 改成另一个规则页签即可切换；例如把升级前副本里的 v1 规则复制到新页签 `Prompt_v1.2_Standard`，再把 `Active_Prompt_Version` 指过去。改回 `Prompt_v1.0_Standard` 就是恢复 v2 规则。
- 只想撤销某个页签的改动：**文件 → 版本记录**，找到对应时间点恢复。

**回滚方案 B：代码整体回滚到升级前版本（约 10–15 分钟）**

1. 查出升级前那次成功构建用的代码版本。用 Git 交付的，在代码根目录执行 `git log --oneline -5`，记下升级前的提交号（`git pull` 之前的那一个）；用离线包的，重新解压旧版代码包。
2. 切回旧代码并重新部署（镜像标签是源码内容的哈希，旧镜像还在仓库里，不会重新构建）：
   ```bash
   cd ~/cctv-audit-with-GE && ENV=<env>
   git checkout <升级前的提交号>
   cd bootstrap && terraform init -reconfigure -backend-config=${ENV}.gcs.tfbackend > /dev/null
   DEPLOY_CMD="$(terraform output -raw manual_deploy_command)" && cd ..
   eval "${DEPLOY_CMD},_APPLY=false"   # 先预览，同样检查没有 stack_teardown
   eval "$DEPLOY_CMD"                  # 再正式部署
   ```
3. 旧版程序不认识新版总控表格式，所以部署完成后**立即**把总控表恢复到升级前：打开总控表 → **文件 → 版本记录** → 选 `v1-升级前` → **恢复此版本**（或从 `SOP总控表-v1升级前备份` 副本把 `Tab2_Scheduled_Jobs` 整页复制回来）。恢复后 `Tab2` 表头重新是 `Trigger_Hour_UTC`，旧版按原来的时刻触发。
4. 回滚不会影响历史报告、复核记录和 GE 应用。
