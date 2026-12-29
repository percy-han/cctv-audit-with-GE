# 门店 CCTV AI 稽核系统：快速部署与运维手册（客户版）

> 🔄 **如果你已经部署过 10 月底 v1.x 版本、想升级到 v2.0**：请直接打开 **[`UPGRADE_GUIDE.md`](UPGRADE_GUIDE.md)**（约 25 分钟无损升级，不用看本手册第 2–3 节）。
>
> 🚀 **如果你是全新环境从零安装**：请直接从下方 **第 0 节** 开始，从上到下顺序执行即可。本手册把所有环境参数集中在开头填一次，后续命令**整段复制粘贴即可运行**，不用反复手改占位符，也绝不让你往前翻页抄命令。

---

## 0. 阅读与执行路径速查指南

| 阶段 | 要做什么 | 谁来配合 | 预计耗时 | 做完看到什么才算过关 |
| :--- | :--- | :--- | :-: | :--- |
| **[第 1 节](#1-部署前-5-条必知铁律人话版)** | 看一眼 5 条必知铁律 | 客户 IT + 业务方 | 2 分钟 | 确认数据处理地区和账号规则可接受 |
| **[第 2 节](#2-开工前准备与一键预检约-10-分钟)** | 准备账号与 Drive 目录、填一次全局参数、跑一键预检 | GCP 项目 Owner + 业务方 | 10 分钟 | 终端打印 **`🎉 预检全部通过！`** |
| **[阶段 A](#阶段-a部署-gcp-云端底座约-20-分钟)** | 一键建桶、初始化权限、云端自动打包并部署全套服务 | GCP 项目 Owner | 20 分钟 | 构建状态 `SUCCESS`，且自检打印 **`CONVERGED: post-apply plan is empty.`** |
| **[阶段 B](#阶段-b打通-google-workspace总控表通知群与门户登录约-15-分钟)** | 超管配一次授权、一键生成 7 页签 SOP 总控表、配通知群与门户登录、跑通首单 | Workspace 超管（到场 3 分钟）+ GCP Owner | 15 分钟 | GE 能跑出报告表和短片，督导能打开复核台点确认 |
| **[阶段 C（可选）](#阶段-c可选给统一门户首页添加快捷跳转按钮约-3-分钟)** | 给统一门户首页顶部加上 GE / 通知群 / 视频目录快捷按钮 | GCP 项目 Owner | 3 分钟 | 跳过也不影响使用；配完首页顶部出现快捷按钮 |
| **[第 4–6 节](#4-业务团队使用手册)** | 督导日常使用手册、日常运维排障与参数速查字典 | 业务团队 / 运维团队 | 日常查阅 | 上线后发给督导与运维留存 |

---

## 1. 部署前 5 条必知铁律（人话版）

> 系统完整架构图、13 个云组件清单与安全设计见仓库首页 [`README.md`](../README.md)。动手部署前只需确认以下 5 件事：

1. **确认数据处理地区符合公司规定**：
   - 视频切片、存储桶、定时任务、复核门户：运行在你选定的区域 `region`（推荐新加坡 `asia-southeast1`）。
   - Gemini 视频大模型与 Gemini Enterprise（GE）对话入口：运行在 Google Cloud `global`（全球端点）。
   - 对话编排引擎（Agent Engine）：运行在 `reasoning_engine_location`（推荐 `us-central1`）。
   - *如果贵司在 GCP 上开启了「限制资源所在地区」的组织策略，需提前放行上述区域与 `global`。*
2. **上线后固定不变的 3 个名字**：项目 ID（`project_id`）、环境前缀（`name_prefix`，如 `cctv`）、Agent Engine 区域（`reasoning_engine_location`）一旦部署上线就**不要再改**——改了会触发旧环境自动重装，GE 应用网址也会变。
3. **专用机器人账号别删、别停用**：因为 GCP 服务账号本身没有 Google Drive 网盘空间，系统在后台会通过企业授权「化身」为你建好的专用机器人邮箱（如 `cctv-bot@贵司域名`）去生成报告表和证据小视频。删掉或停用它会导致读写报错。
4. **临时缓存桶（`-staging`）30 天自动清空，长期文件只放 Google Drive 或永久桶（`-workspace`）**：切勿把门店视频、SOP 表或黄金集放进名字带 `-staging` 的桶里。
5. **正式把复核链接发给督导前，先把阶段 B 做完**：复核工作台链接的防伪签名与在线 SOP 总控表 ID 绑定；阶段 B 生成并绑定好总控表后，发出去的链接就会长期稳定有效（默认 30 天有效期）。

---

## 2. 开工前准备与一键预检（约 10 分钟）

### 2.1 开工前核对清单（确认这 6 样东西齐了再敲命令）

| # | 准备项 | 谁负责 | 具体要求（说人话） |
| :-: | :--- | :--- | :--- |
| **1** | **GCP 项目 + Owner 权限** | 客户 IT | 已绑定结算账号、挂在公司或代理商的 GCP 组织下（门户登录 IAP 要求项目必须属于某个组织）；执行部署的人拥有该项目的 `Owner`（`roles/owner`）权限。 |
| **2** | **Workspace 专用机器人邮箱** | Workspace 管理员 | 在 `admin.google.com` 新建一个普通企业邮箱（例如 `cctv-bot@贵司域名`），**必须分配带 Google Drive 存储空间的正式许可**（占 1 个席位）。 |
| **3** | **Workspace 超级管理员到场 3 分钟** | Workspace 管理员 | 在后面阶段 B1 时，在 `admin.google.com` 粘贴一行数字 ID 完成一次「全网域委派（DWD）」授权即可，全程无需下载任何密钥文件。 |
| **4** | **Gemini Enterprise（GE）席位** | 客户 IT | 公司账单已购买 GE 许可，给执行部署的管理员本人和要使用的门店督导分配 GE 席位（下一步有脚本一键帮你查）。 |
| **5** | **建好 Google Drive 业务总目录并共享给机器人** | 业务方 | 按下方 **2.2 节** 建好 `📁 cctv-audit` 顶层文件夹，右键 **共享给上面的机器人邮箱，权限选「编辑者（Editor）」**（只需共享顶层一次，子目录自动继承！）。 |
| **6** | **建好 Google Chat 通知群并复制 Webhook 链接** | 业务方 | 建一个收稽核通知的 Google Chat 群（Space）→ 点顶部群名旁下拉箭头 → **应用和集成（Apps & integrations）** → **Webhooks** → **添加 Webhook** → 复制生成的 `https://chat.googleapis.com/...` 链接备用。 |

### 2.2 在 Google Drive 建好标准目录树（业务方 2 分钟建好）

为了避免以后文件散落找不到，请在 Google Drive 里建一个顶层总目录 **`📁 cctv-audit`**，并在里面建 3 个子文件夹：

```text
📁 cctv-audit/                     <-- 右键把这个顶层文件夹共享给机器人邮箱「编辑者 (Editor)」即可！
├── 📁 SOP/                        <-- 留空即可（阶段 B2 脚本会自动把 7 页签 SOP 总控表生成到这里）
├── 📁 evaluation/                 <-- （可选）黄金集测评用：里面可放 golden_videos/、eval_reports/ 和人工标注表
└── 📁 Video/                      <-- 门店监控视频总目录（只管往里传原始 .mp4 视频，分辨率短边 >= 720P）：
    ├── 📁 Store_001/              <-- 每家门店一个子文件夹（也支持按「国家/门店」或「日期/门店」多层嵌套）
    │   └── 🎬 2026-11-01_bar.mp4
    └── 📁 Store_002/
        └── 🎬 2026-11-01_bar.mp4
```

- **不需要手工建报告表或证据目录**：每次稽核跑完，系统会自动在对应门店文件夹里生成《`📊 AI_Audit_Report_and_Token_Ledger`》表格和 `📁 Evidence_Clips/` 违规短片目录。
- **督导权限天然隔离**：哪位督导管哪几家店，就在 Drive 里把那几家店的文件夹共享给他（查看者或编辑者），他在网页复核台里就自动只能看到这几家店。

### 2.3 打开 Cloud Shell、下载代码并一次性填好全局参数

强烈推荐直接在 GCP 控制台右上角点击 **`>_`（激活 Cloud Shell）** 执行部署：自带管理员登录态、免装软件、不受公司电脑本地代理影响，云端打包时关掉浏览器也不会断。

**第 1 步：下载代码进入目录**（在 Cloud Shell 终端里执行，二选一）：

- **从 GitHub 拉取**：
  ```bash
  git clone https://github.com/percy-han/cctv-audit-with-GE.git ~/cctv-audit-with-GE
  cd ~/cctv-audit-with-GE
  ```
- **或上传离线代码包**：点击 Cloud Shell 右上角 **`⋮` → 上传（Upload）** 传入 `.zip` 或 `.tar.gz` 包，然后解压：
  ```bash
  rm -rf /tmp/cctv-src && mkdir -p /tmp/cctv-src ~/cctv-audit-with-GE
  # 如果是 .zip 包执行下面这一行（若是 .tar.gz 包则改为：tar -xzf ~/<代码包文件名>.tar.gz -C /tmp/cctv-src）：
  unzip -q -o ~/<代码包文件名>.zip -d /tmp/cctv-src
  SRC_ROOT="$(dirname "$(find /tmp/cctv-src -maxdepth 3 -name main.tf -not -path '*/bootstrap/*' | head -1)")"
  cp -a "$SRC_ROOT"/. ~/cctv-audit-with-GE/ && cd ~/cctv-audit-with-GE
  ```

**第 2 步：在这里一次性填好你们自己的 8 个参数**

把下面引号里的示例值改成你们自己的真实信息，然后**整段复制粘贴到终端执行**（会自动保存到 `~/.cctv_deploy_env`，后面全程自动引用，就算 Cloud Shell 断线重连，只要跑一句 `source ~/.cctv_deploy_env` 就全部恢复）：

```bash
cat > ~/.cctv_deploy_env <<'EOF'
# ====== 只改下面这 8 行引号里的值 ======
export PROJECT_ID="your-gcp-project-id"          # 1. 你们的 GCP 项目 ID
export ENV="prod"                                # 2. 配置文件名（如 prod，不能填 example）
export PREFIX="cctv"                             # 3. 资源名前缀（2-20位小写字母/数字/横杠，小写字母开头，全新未用过）
export REGION="asia-southeast1"                  # 4. 主区域（推荐新加坡 asia-southeast1）
export AGENT_REGION="us-central1"                # 5. Agent Engine 区域（推荐 us-central1）
export CUSTOMER_DOMAIN="example.com"             # 6. 员工与督导登录用的企业邮箱域名（不含 @）
export BOT_EMAIL="cctv-bot@example.com"          # 7. 第 2.1 节建好的 Workspace 机器人邮箱（纯 GCS 不接 Workspace 时填 ""）
export ADMIN_EMAIL="your-admin@example.com"      # 8. 当前正在执行部署的管理员本人邮箱
export BRAND_NAME="CHAGEE"                       # （可选）显示在 GE 里的品牌名
# 自动复用当前 gcloud 登录态供本地 Terraform 使用（免跑 application-default login）
export GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token 2>/dev/null || true)"
EOF

source ~/.cctv_deploy_env
echo "项目: $PROJECT_ID | 前缀: $PREFIX | 区域: $REGION | 企业域: $CUSTOMER_DOMAIN | 机器人: $BOT_EMAIL"
```

**第 3 步：一键安装部署工具并开启 5 个基础 API（直接复制运行，无需修改）**

```bash
source ~/.cctv_deploy_env
gcloud config set project "$PROJECT_ID"

# 1) 若在 Cloud Shell 容器内，关闭无路由的 IPv6 防止 terraform 卡住（本地电脑自动跳过，不弹密码框）
[ "${CLOUD_SHELL:-}" = "true" ] && sudo -n sysctl -w net.ipv6.conf.all.disable_ipv6=1 net.ipv6.conf.default.disable_ipv6=1 >/dev/null 2>&1 || true

# 2) 确保 Terraform 版本 >= 1.9.5
if ! terraform version -json 2>/dev/null | python3 -c "import sys,json; v=json.load(sys.stdin).get('terraform_version','0.0'); sys.exit(0 if tuple(map(int,v.split('.')[:2]))>=(1,9) else 1)" 2>/dev/null; then
  mkdir -p ~/.local/bin
  curl -fsSL https://releases.hashicorp.com/terraform/1.9.5/terraform_1.9.5_linux_amd64.zip -o /tmp/tf.zip
  unzip -o /tmp/tf.zip -d ~/.local/bin && rm -f /tmp/tf.zip
fi
export PATH="$HOME/.local/bin:$PATH"
grep -q '\.local/bin' ~/.cctv_deploy_env || echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.cctv_deploy_env
terraform -version

# 3) 开启底层基础 API（后续其余 API 会由部署脚本自动开启）
gcloud services enable \
  serviceusage.googleapis.com \
  cloudresourcemanager.googleapis.com \
  orgpolicy.googleapis.com \
  storage.googleapis.com \
  discoveryengine.googleapis.com \
  --project="$PROJECT_ID"
```

### 2.4 一键检查组织策略与 Gemini Enterprise 席位（必做）

**第 1 步：只读检查项目有没有被公司组织策略拦截（直接复制运行）**

```bash
source ~/.cctv_deploy_env
for p in run.managed.requireInvokerIam run.allowedIngress gcp.resourceLocations iam.allowedPolicyMemberDomains; do
  echo "=== $p ==="
  gcloud org-policies describe "constraints/$p" --project="$PROJECT_ID" --effective 2>&1 || true
done
```

- **怎么看结果**：如果四项都提示 `NOT_FOUND`（未设置限制），直接过关！如果某一项显示开启了强制拦截：
  - `run.managed.requireInvokerIam` 强制开启，或 `run.allowedIngress` 不允许 `all` → 请 GCP 组织管理员对本项目（`$PROJECT_ID`）添加例外放行（因为 GE 与 Scheduler 需要回调 Cloud Run 服务，服务内部已做严格的 OIDC 令牌验签）。
  - `gcp.resourceLocations` 有限制 → 确认允许列表包含 `$REGION`、`$AGENT_REGION` 和 `global`。
  - `iam.allowedPolicyMemberDomains` 有限制 → 确认允许列表包含 `$CUSTOMER_DOMAIN` 的客户目录 ID（若部署时提示 Google 托管服务代理被拦截，也请组织管理员在策略里放行本项目）。

**第 2 步：一键预检 Gemini Enterprise（GE）登录方式与许可席位（直接复制运行）**

新创建的 GCP 项目默认是 **0 个 GE 席位**（需要从公司账单划拨过来），且当前管理员名下也需要绑 1 个席位，部署流水线才能自动把稽核 Agent 挂进 GE。运行下面两行一键检查（并自动设好 Google Identity 登录源）：

```bash
source ~/.cctv_deploy_env
if ! .venvs/deploy/bin/python -c "import google.auth" 2>/dev/null; then
  rm -rf .venvs/deploy
  if python3 -m venv .venvs/deploy >/dev/null 2>&1; then
    .venvs/deploy/bin/pip install -q --require-hashes -r deploy/requirements-deploy.txt
  else
    rm -rf .venvs/deploy && python3 -m venv --without-pip .venvs/deploy
    curl -fsSL https://bootstrap.pypa.io/get-pip.py | .venvs/deploy/bin/python
    .venvs/deploy/bin/pip install -q --require-hashes -r deploy/requirements-deploy.txt
  fi
fi
.venvs/deploy/bin/python deploy/deploy_reasoning_engine.py --project-id "$PROJECT_ID" check-ge-prereqs --admin-email "$ADMIN_EMAIL" --fix-idp
```

- 如果直接打印 **`🎉 预检全部通过！`** → 恭喜，直接进入第 3 节！
- 如果第 `[2/3]` 项报 ❌（提示项目尚未分配 GE 席位或管理员未持证），管理员打开下面两个网页 **1 分钟点完**：
  1. **划拨席位到本项目**：打开 `https://console.cloud.google.com/gemini-enterprise/licenses?project=`（末尾加上你的项目 ID）→ 点 **Distribute licenses（分配许可）** → 从公司 Billing Account 划拨席位到本项目（区域选 `global`），建议顺手勾选 **Auto-assign licenses on sign-in（首次登录自动分配）**。
  2. **给当前管理员自己绑 1 个席位**：打开 `https://console.cloud.google.com/gemini-enterprise/user-license?project=`（末尾加上你的项目 ID）→ 点 **Add users（添加用户）** → 填入 `$ADMIN_EMAIL` 保存。
  3. 点完回来再跑一遍上面最后一行 `check-ge-prereqs` 命令，确认看到 **`🎉 预检全部通过！`**。
- *（附：如果脚本 `[3/3]` 提示当前老项目里已经有现成在用的 GE 应用，想直接把稽核 Agent 挂进那个现有应用里，记下打印出的应用 ID，在下一步生成的 `${ENV}.tfvars` 里填进 `extra_ge_engine_ids = ["已有应用ID"]` 即可。）*

**【阶段门禁】** 确认 `check-ge-prereqs` 输出 **`🎉 预检全部通过！`** 后，进入第 3 节正式部署。

---

## 3. 正式部署步骤（全程复制粘贴）

### 阶段 A：部署 GCP 云端底座（约 20 分钟）

#### A1. 创建 Terraform 状态存储桶（执行一次）

用来安全保存基础设施状态（开启了多版本保护，可重复执行）：

```bash
cd ~/cctv-audit-with-GE
source ~/.cctv_deploy_env
bootstrap/create_state_bucket.sh "$PROJECT_ID" "$REGION"
```

看到 `state bucket ready: gs://...-tfstate` 即成功。

#### A2. 一键生成四份标准配置文件（自动代入第 2.3 节填好的参数，零手敲错误）

直接整段复制粘贴运行：

```bash
cd ~/cctv-audit-with-GE
source ~/.cctv_deploy_env

cat > "${ENV}.gcs.tfbackend" <<EOF
bucket = "${PROJECT_ID}-tfstate"
prefix = "${PREFIX}/main"
EOF

cat > "bootstrap/${ENV}.gcs.tfbackend" <<EOF
bucket = "${PROJECT_ID}-tfstate"
prefix = "${PREFIX}/bootstrap"
EOF

cat > "bootstrap/${ENV}.tfvars" <<EOF
project_id         = "${PROJECT_ID}"
name_prefix        = "${PREFIX}"
region             = "${REGION}"
trigger_env        = "${ENV}"
trigger_repository = ""
EOF

cat > "${ENV}.tfvars" <<EOF
project_id                = "${PROJECT_ID}"
name_prefix               = "${PREFIX}"
region                    = "${REGION}"
reasoning_engine_location = "${AGENT_REGION}"

# 阶段 A 先留空，阶段 B2 脚本会自动创建在线总控表并把表格 ID 写回这里
master_prompt_sheet_id     = ""
workspace_impersonate_user = "${BOT_EMAIL}"

# 自动创建全新的 Gemini Enterprise 应用 (<PREFIX>-ge)
ge_engine_id        = ""
extra_ge_engine_ids = []
ge_company_name     = "${BRAND_NAME}"
ge_tenant_label     = ""

# 开启统一门户与复核台 Google 企业登录门禁
enable_portal_iap      = true
portal_allowed_members = ["domain:${CUSTOMER_DOMAIN}"]

# 阶段 A 先关闭通知，阶段 B4 存入群 Webhook 后自动开启
enable_google_chat_notification = false
EOF

echo "✅ 四份配置文件已生成：${ENV}.tfvars、${ENV}.gcs.tfbackend、bootstrap/${ENV}.tfvars、bootstrap/${ENV}.gcs.tfbackend"
```

*（更多高级可选参数见 [附录 6.1](#61-变量参考tfvars)；注意千万不要在 `.tfvars` 里手写 `container_image`，云端流水线会自动传入每次打包的镜像地址。）*

#### A3. 初始化底层服务账号与镜像仓库（`bootstrap`，执行一次，约 2 分钟）

这一步会自动创建部署专用账号、运行时服务账号、容器镜像仓库，并配好 Google 托管服务代理权限。直接复制粘贴执行：

```bash
cd ~/cctv-audit-with-GE/bootstrap
source ~/.cctv_deploy_env
DEPLOY_CMD=""
if terraform init -reconfigure -backend-config="${ENV}.gcs.tfbackend" && \
   terraform apply -auto-approve -var-file="${ENV}.tfvars"; then
  DEPLOY_CMD="$(terraform output -raw manual_deploy_command)"
  DWD_CLIENT_ID="$(terraform output -raw workspace_dwd_client_id)"
  DWD_SCOPES="$(terraform output -raw workspace_dwd_scopes)"
  WORKER_SA="$(terraform output -raw worker_service_account)"
fi
cd ~/cctv-audit-with-GE

if [ -z "$DEPLOY_CMD" ]; then
  echo "❌ Bootstrap 未完成，请先检查上方报错（若登录过期先执行 gcloud auth login）后再试！"
else
  # 允许当前执行部署的管理员账号在阶段 B 通过运行时服务账号验证 DWD 与自动生成 SOP 总控表
  gcloud iam service-accounts add-iam-policy-binding "$WORKER_SA" \
    --project="$PROJECT_ID" \
    --member="user:$(gcloud config get-value account)" \
    --role="roles/iam.serviceAccountTokenCreator" >/dev/null

  # 把自动生成的部署命令追加保存到环境变量文件，方便后续直接调用
  sed -i '/^export DEPLOY_CMD=/d' ~/.cctv_deploy_env
  printf "export DEPLOY_CMD='%s'\n" "$DEPLOY_CMD" >> ~/.cctv_deploy_env
  source ~/.cctv_deploy_env

  echo ""
  echo "=========================================================="
  echo "✅ Bootstrap 初始化完成！下面两行可以现在就发给 Workspace 超级管理员提前配 B1："
  echo "👉 Client ID (客户端 ID) : $DWD_CLIENT_ID"
  echo "👉 OAuth Scopes (权限范围): $DWD_SCOPES"
  echo "=========================================================="
  echo "⏳ 等待 60 秒让 Google Cloud 新建账号权限在全球节点生效..."
  sleep 60
  echo "✅ 等待结束，可以执行 A4！"
fi
```

#### A4. 云端变更预览（先看不改，首次会自动打包镜像，约 5–8 分钟）

直接整段复制粘贴执行（终端在打包期间显示 `Waiting for build to complete.` 不刷屏属于正常后台构建，也可点击终端打印的 `Logs are available at [...]` 链接查看实时进度；构建结束后下一行命令会自动把预览摘要打印出来）：

```bash
cd ~/cctv-audit-with-GE
source ~/.cctv_deploy_env
eval "${DEPLOY_CMD},_APPLY=false"

BUILD_ID="$(gcloud builds list --project="$PROJECT_ID" --region="$REGION" --limit=1 --format='value(id)')"
# 云端日志在构建结束后可能晚几十秒才完整可读，这里最多等 3 分钟
for i in $(seq 1 18); do
  LOG_TXT="$(gcloud builds log "$BUILD_ID" --project="$PROJECT_ID" --region="$REGION" 2>/dev/null)"
  echo "$LOG_TXT" | grep -qE "APPLY=false: plan only|(^|: )ERROR:" && break
  sleep 10
done
echo "$LOG_TXT" | grep -E "Plan:|APPLY=false" || echo "❌ 没找到预览摘要，请点开 Cloud Build 日志链接查看。"
```

- 首次全新部署时，上面自动打印出的 `Plan:` 行应全部是 `to add`，且 **`0 to destroy`**，末尾显示 `APPLY=false: plan only, nothing was changed.`。

#### A5. 正式部署 GCP 云端底座（约 12–18 分钟）

镜像刚才在 A4 已经打包好了，这一步直接复用镜像把全套云服务（存储桶、Cloud Run 服务与作业、定时巡检调度器、IAP 复核门户、Agent Engine、Gemini Enterprise 应用与稽核 Agent）一键建好：

```bash
cd ~/cctv-audit-with-GE
source ~/.cctv_deploy_env
eval "$DEPLOY_CMD"

BUILD_ID="$(gcloud builds list --project="$PROJECT_ID" --region="$REGION" --limit=1 --format='value(id)')"
# 云端日志在构建结束后可能晚几十秒才完整可读，这里最多等 3 分钟
for i in $(seq 1 18); do
  LOG_TXT="$(gcloud builds log "$BUILD_ID" --project="$PROJECT_ID" --region="$REGION" 2>/dev/null)"
  echo "$LOG_TXT" | grep -qE "CONVERGED:|(^|: )ERROR:" && break
  sleep 10
done
echo "$LOG_TXT" | grep -E "CONVERGED:|NOT CONVERGED" || echo "❌ 没找到核验结论，请点开 Cloud Build 日志链接查看。"
```

- Agent Engine 首次创建约需 8–15 分钟，请耐心等待。
- 命令结束后自动打印 **`CONVERGED: post-apply plan is empty.`**，且构建表格 `STATUS` 为 **`SUCCESS`** 即表示阶段 A 部署成功！

#### A6. 阶段 A 快速自检（30 秒验证底座健康）

复制运行下面几行，确认所有云服务都已就绪：

```bash
cd ~/cctv-audit-with-GE
source ~/.cctv_deploy_env
terraform init -reconfigure -backend-config="${ENV}.gcs.tfbackend" > /dev/null

gcloud run services list --project="$PROJECT_ID" --region="$REGION"
gcloud run jobs list --project="$PROJECT_ID" --region="$REGION"
gcloud scheduler jobs list --project="$PROJECT_ID" --location="$REGION"
curl -s -I "$(terraform output -raw portal_url)/portal" | head -n 5
```

看到 `<前缀>-worker`、`<前缀>-portal` 两个服务，`<前缀>-worker-job` 作业，两个定时任务，以及 `curl` 返回 `HTTP/2 302`（自动跳转到 `accounts.google.com` 登录页）即全部正常！

**【阶段门禁】**
- **正常企业环境（使用 Google Drive 存视频和报告）** → 继续往下做 **阶段 B**。
- **如果贵司完全不用 Google Workspace（纯用 `gs://` 云存储桶跑稽核）** → 阶段 B 和阶段 C 都不用做，直接跳到 **[3.4 纯 GCS 模式说明](#34-附纯-gcs-模式不接-google-workspace-时的用法)** 即可收工！

---

### 阶段 B：打通 Google Workspace、总控表、通知群与门户登录（约 15 分钟）

#### B1. Workspace 超级管理员配置全网域委派（DWD，只需做一次，约 3 分钟）

先在终端运行下面三行，把要填的 **21 位数字 ID** 和 **权限范围** 打印出来发给 Workspace 超级管理员：

```bash
cd ~/cctv-audit-with-GE && source ~/.cctv_deploy_env
[ -d .terraform ] || terraform init -reconfigure -backend-config="${ENV}.gcs.tfbackend" >/dev/null
echo "客户端 ID (Client ID) : $(terraform output -raw workspace_dwd_client_id)"
echo "OAuth 范围 (Scopes)   : $(terraform output -raw workspace_dwd_scopes)"
```

请 **Workspace 超级管理员** 打开浏览器登录 `https://admin.google.com`：
1. 左侧菜单依次点击：**安全性（Security）→ 访问权限和数据控制（Access and data control）→ API 控制（API controls）→ 管理全网域委派（Manage Domain Wide Delegation）**；
2. 点击 **新增（Add new）**：
   - **客户端 ID（Client ID）**：粘贴上面打印出的 21 位纯数字；
   - **OAuth 范围（OAuth Scopes）**：整行原样粘贴上面打印出的 3 个地址（逗号分隔）：
     `https://www.googleapis.com/auth/drive,https://www.googleapis.com/auth/spreadsheets,https://www.googleapis.com/auth/userinfo.profile`
3. 点击 **授权（Authorize）** 保存。

保存后回到 Cloud Shell，**运行下面两行一键验证授权是否打通**：

```bash
cd ~/cctv-audit-with-GE && source ~/.cctv_deploy_env
if ! .venv/bin/python -c "import googleapiclient, pydantic, yaml" 2>/dev/null; then
  rm -rf .venv
  python3 -m venv .venv >/dev/null 2>&1 || (rm -rf .venv && python3 -m venv --without-pip .venv && curl -fsSL https://bootstrap.pypa.io/get-pip.py | .venv/bin/python)
  .venv/bin/pip install -q -r requirements.txt
fi
.venv/bin/python scripts/init_sop_sheet.py --tfvars "${ENV}.tfvars" --check-dwd
```

- 看到 **`✅ DWD PASSED: ... -> cctv-bot@... (Drive quota: ... GB limit)`** 即表示跨云通道 100% 打通！
- 如果报错（比如超管刚点完还没生效），脚本会直接用人话指出原因（等 30 秒再跑一次最后一行即可）。

#### B2. 一键在 `cctv-audit/SOP` 目录生成 7 页签 SOP 总控表并自动写回配置

打开 Google Drive 里你在 **2.2 节** 建好的 `📁 cctv-audit/SOP` 文件夹（确认顶层 `cctv-audit` 已经共享给机器人邮箱「编辑者」），复制浏览器地址栏里的文件夹链接，按下面两种方式**任选其一**执行：

- **方式一（最省事，推荐）：一行命令直接在 `SOP` 文件夹里自动建好总控表、共享给管理员、并自动把表格 ID 写进配置文件**
  ```bash
  cd ~/cctv-audit-with-GE && source ~/.cctv_deploy_env
  SOP_FOLDER_URL="<粘贴你的 cctv-audit/SOP 文件夹链接>"

  .venv/bin/python scripts/init_sop_sheet.py \
    --tfvars "${ENV}.tfvars" \
    --check-dwd \
    --create-sheet \
    --parent-folder "$SOP_FOLDER_URL" \
    --share-with "$ADMIN_EMAIL" \
    --update-tfvars
  ```
  *（注：这里只把总控表的「编辑者」权限授予管理员本人 `$ADMIN_EMAIL`，防止全员误改生产 SOP 规则；后续如需授权其他业务负责人修改规则，直接在 Google Sheet 右上角点「共享」添加其邮箱或业务管理组即可。）*

- **方式二（如果你希望总控表的「所有者 Owner」是你自己的管理员账号，而不是机器人账号）**：
  先自己在 `📁 cctv-audit/SOP` 文件夹里右键 **新建 → Google 表格**，复制这张空白表格的浏览器网址，然后执行：
  ```bash
  cd ~/cctv-audit-with-GE && source ~/.cctv_deploy_env
  BLANK_SHEET_URL="<粘贴你新建的空白 Google 表格网址>"

  .venv/bin/python scripts/init_sop_sheet.py \
    --tfvars "${ENV}.tfvars" \
    --check-dwd \
    --sheet-id "$BLANK_SHEET_URL" \
    --overwrite \
    --update-tfvars
  ```

看到最后打印 `done: https://docs.google.com/spreadsheets/d/...` 且提示已自动更新 `${ENV}.tfvars` 的 `master_prompt_sheet_id` 即成功！生成的总控表自带 7 个标准页签与下拉菜单校验（详见 [`README.md §3`](../README.md#3-sop-与模型版本总控表7-大页签设计)）。

#### B3. 核对一眼 Google Drive 共享权限（普通云端硬盘与共享云端硬盘 Shared Drive 均支持）

| 目录 / 文件 | 需要共享给谁 | 权限级别 | 作用 |
| :--- | :--- | :--- | :--- |
| 顶层 **`📁 cctv-audit`**（或各门店视频目录） | 机器人邮箱（`$BOT_EMAIL`） | **编辑者（Editor）** | 机器人读取视频，并把报告表与违规短片写回门店目录 |
| 各门店文件夹（`📁 Store_xxx`） | 负责该门店的督导邮箱/群组 | 查看者或编辑者 | 决定每位督导登录复核台后能看到哪几家店 |
| 在线 **SOP 总控表** | 需要改规则/配定时的业务管理员 | 编辑者（方式一已自动授权给 `$ADMIN_EMAIL`） | 日常热切换规则、配定时巡检、跑测评 |

#### B4. 存入 Google Chat 通知群 Webhook 并开启群卡片通知

把你在 **2.1 节第 6 项** 复制好的 Google Chat 群 Webhook 链接填入第一行引号内，整段复制粘贴运行（Webhook 密钥会安全保存在云端永久存储桶里，不会明文写进代码配置）：

```bash
cd ~/cctv-audit-with-GE && source ~/.cctv_deploy_env
CHAT_WEBHOOK_URL="<粘贴你的 https://chat.googleapis.com/v1/spaces/... 完整链接>"

# 1) 安全存入阶段 A 已建好的 Workspace 永久存储桶
printf '%s' "$CHAT_WEBHOOK_URL" | gcloud storage cp - "gs://${PROJECT_ID}-${PREFIX}-workspace/config/google_chat_webhook.txt"

# 2) 自动在 <env>.tfvars 中开启通知并指向该存储桶路径
python3 - "${ENV}.tfvars" "gs://${PROJECT_ID}-${PREFIX}-workspace/config/google_chat_webhook.txt" <<'PY'
import re, sys
path, uri = sys.argv[1], sys.argv[2]
txt = open(path, encoding="utf-8").read()
txt = re.sub(r'(?m)^\s*enable_google_chat_notification\s*=.*$', 'enable_google_chat_notification = true', txt)
if re.search(r'(?m)^\s*google_chat_webhook_url\s*=', txt):
    txt = re.sub(r'(?m)^\s*google_chat_webhook_url\s*=.*$', f'google_chat_webhook_url         = "{uri}"', txt)
else:
    txt = txt.rstrip() + f'\ngoogle_chat_webhook_url         = "{uri}"\n'
open(path, "w", encoding="utf-8").write(txt)
PY

grep -nE 'master_prompt_sheet_id|workspace_impersonate_user|enable_google_chat_notification|google_chat_webhook_url' "${ENV}.tfvars"
```

确认最后打印出的四行里：`master_prompt_sheet_id` 有值、`enable_google_chat_notification = true`、`google_chat_webhook_url` 指向 `gs://...-workspace/config/google_chat_webhook.txt`。

#### B5. 运行云端更新，让总控表与通知群正式生效（约 8–12 分钟）

直接在这里执行预览与正式更新（镜像不用重编，只把新配置注入云端服务）：

```bash
cd ~/cctv-audit-with-GE && source ~/.cctv_deploy_env

# 1) 先预览并打印摘要（正常会看到更新 Cloud Run，以及替换 vertex_reasoning_engine 和 portal_service[0] 两个部署触发器）
eval "${DEPLOY_CMD},_APPLY=false"
BUILD_ID="$(gcloud builds list --project="$PROJECT_ID" --region="$REGION" --limit=1 --format='value(id)')"
# 云端日志在构建结束后可能晚几十秒才完整可读，这里最多等 3 分钟
for i in $(seq 1 18); do
  LOG_TXT="$(gcloud builds log "$BUILD_ID" --project="$PROJECT_ID" --region="$REGION" 2>/dev/null)"
  echo "$LOG_TXT" | grep -qE "APPLY=false: plan only|(^|: )ERROR:" && break
  sleep 10
done
echo "$LOG_TXT" | grep -E "Plan:|APPLY=false" || echo "❌ 没找到预览摘要，请点开 Cloud Build 日志链接查看。"

# 2) 预览无误后正式更新，并确认打印出 CONVERGED: post-apply plan is empty.
eval "$DEPLOY_CMD"
BUILD_ID="$(gcloud builds list --project="$PROJECT_ID" --region="$REGION" --limit=1 --format='value(id)')"
# 云端日志在构建结束后可能晚几十秒才完整可读，这里最多等 3 分钟
for i in $(seq 1 18); do
  LOG_TXT="$(gcloud builds log "$BUILD_ID" --project="$PROJECT_ID" --region="$REGION" 2>/dev/null)"
  echo "$LOG_TXT" | grep -qE "CONVERGED:|(^|: )ERROR:" && break
  sleep 10
done
echo "$LOG_TXT" | grep -E "CONVERGED:|NOT CONVERGED" || echo "❌ 没找到核验结论，请点开 Cloud Build 日志链接查看。"
```

#### B6. 【关键必看】代理商开户 / 跨组织项目的复核台登录放行（约 3 分钟）

请根据你们 GCP 项目的开户方式判断要不要做这一步：
- **情况 A：GCP 项目直接挂在你们自己公司的域名组织下**（即 GCP 组织域名 = 督导邮箱域名 `$CUSTOMER_DOMAIN`）→ **不用做 B6，直接跳到 B7 验收！**
- **情况 B：GCP 项目是由云代理商（Partner）开户、挂在代理商组织下**（或者 GCP 组织域名 ≠ 督导邮箱域名 `$CUSTOMER_DOMAIN`）→ **必做下面 3 步网页点击！**
  *（原因说人话：Google 默认的登录门禁只放行 GCP 项目所属组织自己的员工，跨组织员工打开复核台会被拦在门外显示 `You don't have access`。按下面点完 3 步切到自定义 OAuth 后，就会按你配好的 `domain:贵司域名` 白名单精准放行，且以后升级永远不会丢！）*

1. **填好品牌页解锁正式发布按钮**：打开 `https://console.cloud.google.com/auth/branding?project=`（末尾加上你的 `$PROJECT_ID`）：
   - **App name（应用名称）**：填 `Store CCTV Audit Portal`；
   - **User support email（支持邮箱）**：下拉选管理员邮箱；
   - **App home page（应用首页）** 与 **Privacy policy link（隐私政策链接）**：填贵司官网 HTTPS 网址（如 `https://www.<贵司域名>` 和 `https://www.<贵司域名>/privacy-policy`）；
   - **Authorized domains（已获授权的网域）**：点击 Add domain 添加 `<贵司域名>`；底部填开发者联系邮箱后点 **Save（保存）**。
2. **切为外部正式版（In production）**：打开 `https://console.cloud.google.com/auth/audience?project=`（末尾加上你的 `$PROJECT_ID`）：
   - 将 User Type 设为 **External（外部）**，并将 Publishing status 切换为 **In production（正式版）**（切勿留在 Testing，否则只能登 100 个测试白名单账号；无需提交 Google 品牌审核，因为实际谁能进仍由 IAP 白名单 `domain:<贵司域名>` 严格把关）。
3. **在 IAP 一键生成并绑定凭据**：打开 `https://console.cloud.google.com/security/iap?project=`（末尾加上你的 `$PROJECT_ID`）：
   - 找到 Cloud Run 服务 `<前缀>-portal` 那一行，点最右侧 **`⋮` → Settings（设置）**；
   - 勾选 **`Custom OAuth (for specific control, branding, or external users)`**；
   - 点击 **`Auto Generate Credentials`（自动生成凭据）** → 点击 **`Save`（保存）**，等待约 20 秒即刻生效！

#### B7. 5 分钟端到端真实验收（GE 跑一单 + 打开复核台）

1. **打印 GE 管理台网址与统一门户首页网址**：
   ```bash
   cd ~/cctv-audit-with-GE && source ~/.cctv_deploy_env
   [ -d .terraform ] || terraform init -reconfigure -backend-config="${ENV}.gcs.tfbackend" >/dev/null
   echo "🤖 GE 控制台地址  ：$(terraform output -raw gemini_enterprise_console_url)"
   echo "🏠 统一门户首页地址：$(terraform output -raw portal_url)/portal"
   ```
2. **在 GE 跑通第一单**：
   - 打开 GE 网页端，在左侧 Agents 列表进入稽核 Agent（默认名 `<品牌> Store CCTV AI Auditor [<前缀>]`）；
   - 点击气泡 **`[Full Daily Audit] Please audit store videos: `**，在后面粘贴一个放了测试视频（≥720P）的门店 Google Drive 文件夹链接并发送；
   - 秒级返回 `✅ Audit Mode: [Full Daily Audit]` 预检卡片后，回复 **`Confirm and start`**；
   - Google Chat 通知群会立即收到「🚀 任务已启动」卡片；跑完后群里收到「✅ 任务已完成」卡片，门店 Drive 文件夹内自动生成报告表和 `📁 Evidence_Clips/` 短片。
3. **打开复核台与门户首页验收**：
   - 点击通知卡片上的复核按钮（或直接打开上面打印出的 `🏠 统一门户首页地址`），用 `@<贵司域名>` 账号登录；
   - 点一条违规的「确认违规」，回门店报告表看一眼对应行的 J 列已实时变成 `✅ CONFIRMED`。

*（注：万一部署前漏做第 2.4 节导致 GE 里没看到稽核 Agent，按 [5.7 故障排查速查表](#57-故障排查速查表) 的补绑命令跑一次即可自动挂上。）*

**【阶段门禁】** 做完 B7，**整套生产系统已经 100% 交付可用！**
- 想给统一门户首页顶部加上「打开 GE / 通知群 / 视频总目录」快捷跳转按钮 → 继续花 3 分钟做 **阶段 C**。
- 不需要自定义按钮（默认已有「⚙️ SOP 总控表」按钮）→ **部署到此全部结束**！把 `🏠 统一门户首页地址` 和下方 **第 4 节《业务团队使用手册》** 发给督导团队即可。

---

### 阶段 C（可选）：给统一门户首页添加快捷跳转按钮（约 3 分钟）

统一门户首页（`<portal_url>/portal`）下半部分会自动列出所有稽核任务与人工复核进度；上半部分是一排快捷入口卡片（系统已默认自动生成 **「⚙️ SOP 与定时任务总控表」** 按钮排在最后）。现在阶段 A、B 都已完成，可以把 GE 聊天页、Chat 通知群和 Drive 视频目录也配到首页顶部，让督导只收藏一个网址就能跳去所有常用入口：

**C1. 去哪里复制每个按钮的完整网址？（直接复制浏览器地址栏整条 `https://...`，不用自己截取 ID）**

| 推荐按钮 | 去哪里复制完整链接 |
| :--- | :--- |
| **💬 打开 GE 发起稽核** | 在浏览器打开督导使用的 **Gemini Enterprise 聊天网页**，直接复制地址栏整条链接（形如 `https://vertexaisearch.cloud.google.com/home/cid/...`） |
| **🔔 稽核通知群** | 在浏览器打开接收稽核通知卡片的 **Google Chat 群（Space）**，直接复制地址栏整条链接（形如 `https://chat.google.com/...` 或 `https://mail.google.com/chat/...`） |
| **📁 门店监控视频总目录** | 在浏览器打开 Google Drive 里的 **`📁 cctv-audit/Video`（或顶层 `cctv-audit`）文件夹**，直接复制地址栏整条链接 |
| **📊 黄金集评测目录（可选）** | 打开 Google Drive 里的 `📁 cctv-audit/evaluation` 文件夹复制地址栏整条链接；没有可不写这一项 |

**C2. 写进 `${ENV}.tfvars` 并做 1 秒本地语法检查**

1. 在 Cloud Shell 执行 `source ~/.cctv_deploy_env && cloudshell edit "${ENV}.tfvars"` 打开图形编辑器（本地终端可用 `nano "${ENV}.tfvars"`），在文件末尾追加（按钮数量、顺序、中英文标题与 `description` 灰色小字说明均可自由定制；「SOP 总控表」按钮会自动排在最后，不用重复写）：

```hcl
portal_quick_links = [
  {
    id          = "ge"
    title_zh    = "💬 打开 GE 发起稽核"
    title_en    = "💬 Launch Audit in GE"
    url         = "<粘贴完整的 GE 网页地址 https://...>"
    description = "进入 Gemini Enterprise 发起单店稽核或专项抽检"
  },
  {
    id          = "chat"
    title_zh    = "🔔 稽核通知群"
    title_en    = "🔔 Audit Alert Space"
    url         = "<粘贴完整的 Google Chat 通知群地址 https://...>"
    description = "查看任务启动、完成与定时巡检汇总卡片"
  },
  {
    id          = "drive"
    title_zh    = "📁 门店监控视频总目录"
    title_en    = "📁 Store CCTV Drive Root"
    url         = "<粘贴完整的 Google Drive 视频总目录地址 https://...>"
    description = "按门店上传监控视频与查看历史报告表"
  },
]
```

2. 按 `Ctrl+S`（Mac `Cmd+S`）保存后，在终端复制运行下面这段 1 秒本地语法检查：

```bash
cd ~/cctv-audit-with-GE && source ~/.cctv_deploy_env
if ! terraform fmt -write=false "${ENV}.tfvars" >/dev/null; then
  echo "❌ 配置文件括号或引号格式有误，请看上方提示的行号修正！"
elif python3 -c 'import re,sys; t=open(sys.argv[1]).read(); n=len(re.findall(r"(?m)^\s*portal_quick_links\s*=",t)); sys.exit(1 if n!=1 or "<粘贴" in t else 0)' "${ENV}.tfvars"; then
  echo "✅ 门户快捷按钮配置检查通过！可以执行 C3 更新。"
else
  echo "❌ 请检查：1) 是否把 <粘贴...> 换成了真实 https:// 网址；2) 文件里是否只保留了一段 portal_quick_links。"
fi
```

**C3. 一键更新门户并验收（只改配置不重编镜像，约 2–3 分钟）**

直接在终端复制粘贴执行：

```bash
cd ~/cctv-audit-with-GE && source ~/.cctv_deploy_env
[ -d .terraform ] || terraform init -reconfigure -backend-config="${ENV}.gcs.tfbackend" >/dev/null
eval "${DEPLOY_CMD},_APPLY=false"   # 预览：只会更新 portal_service[0]，0 删除
eval "$DEPLOY_CMD"                  # 正式生效
echo "🏠 统一门户首页地址：$(terraform output -raw portal_url)/portal"
```

刷新门户首页确认按钮都能正常跳转，发给督导团队收藏到浏览器书签即可（以后想增删或改按钮文字，修改 `portal_quick_links` 后重跑 C2、C3 即可）！

---

### 3.4 附：纯 GCS 模式（不接 Google Workspace 时的用法）

如果某个环境完全不使用 Google Drive / Google Sheets，只用 Google Cloud Storage 存储桶：
- 在第 2.3 节填参数时将 `BOT_EMAIL=""` 留空，此时 A2 生成的 `${ENV}.tfvars` 中 `workspace_impersonate_user = ""`、`master_prompt_sheet_id = ""`（自动使用阶段 A 已放进 `gs://${PROJECT_ID}-${PREFIX}-workspace/sop/master_sheet.xlsx` 的种子规则表）。
- 把门店 `.mp4` 视频传到 `gs://${PROJECT_ID}-${PREFIX}-workspace/stores/<门店名>/`，在 GE 里直接发送该 `gs://` 地址即可稽核，完成后在同一目录输出 `.xlsx` 报告和 `Evidence_Clips/`。
- 如需后续刷新 GCS 上的规则表：
  ```bash
  cd ~/cctv-audit-with-GE && source ~/.cctv_deploy_env
  if ! .venv/bin/python -c "import googleapiclient, pydantic, yaml" 2>/dev/null; then
    rm -rf .venv
    python3 -m venv .venv >/dev/null 2>&1 || (rm -rf .venv && python3 -m venv --without-pip .venv && curl -fsSL https://bootstrap.pypa.io/get-pip.py | .venv/bin/python)
    .venv/bin/pip install -q -r requirements.txt
  fi
  .venv/bin/python scripts/init_sop_sheet.py --gcs-uri "gs://${PROJECT_ID}-${PREFIX}-workspace/sop/master_sheet.xlsx" --tfvars "${ENV}.tfvars"
  ```
- 注意：纯 GCS 模式下没有单店 Google Drive 权限可查，复核台访问完全由 `portal_allowed_members` 登录名单控制。

---

## 4. 业务团队使用手册

### 4.1 在 GE 里对单店做日常全量稽核

1. 打开 Gemini Enterprise，**先在左侧 Agents 列表点进稽核 Agent 专属页面**（或在主输入框打 `@` 选中稽核 Agent；不选 Agent 时只是普通聊天，不会触发稽核）。
2. 点击输入框下方的气泡 **`[Full Daily Audit] Please audit store videos: `**，在冒号后面粘贴门店 Google Drive 文件夹链接（或 `gs://` 目录）并发送。
3. 查看秒级预检卡片（0 Token 消耗）：确认顶部显示 `✅ Audit Mode: [Full Daily Audit]`、视频数量、时长、生效规则页签和模型无误（若有权限缺失或分辨率低于 720P 会直接提示原因）。
4. 回复 **`Confirm and start`**（回复 `确认开始`、`开始`、`yes` 也可以）。后台开始处理后可随时关掉网页，也可以开多个对话窗口同时跑不同门店。
5. 想查进度随时发 **`What is the current progress?`**；跑完后在 GE 回复或 Google Chat 通知群卡片里一键打开复核台。

### 4.2 每日无人值守定时巡检（`Tab2_Scheduled_Jobs`）

门店员工每天只管往各自门店的 Google Drive 文件夹上传视频，系统每天到点自动扫描新视频、并发稽核并推送汇总卡片。在总控表 `Tab2_Scheduled_Jobs` 从第 2 行起每行填一条规则：

| 列 | 表头 | 怎么填（说人话） |
| :-: | :--- | :--- |
| **A** | `Rule_ID` | 唯一编号，如 `SCHED-SG-01` |
| **B** | `Rule_Name` | 批次名称（显示在通知卡片标题上） |
| **C** | `Root_Folder_URL` | 门店视频总目录链接（系统会自动往下找所有末级门店子文件夹，一家店派一个并发任务） |
| **D** | `Trigger_Hour_SGT` | 每天几点跑（`00`–`23`），**直接填新加坡/北京时间（UTC+8）**，不用换算时差！想晚上 10 点跑就填 `22` |
| **E** | `Trigger_Minute_SGT` | 几分跑，只能选 `00` / `15` / `30` / `45` |
| **F** | `Lookback_Days` | 只查最近几天内新上传的视频（填 `0.5` 代表 12 小时，或填 `1`–`7`）；已成功跑过的视频有防重账本，绝不重复扣费 |
| **G** | `Supervisor_Email` | 负责督导邮箱，群通知卡片会自动 `@` 他 |
| **H** | `Enabled` | 选 `ENABLED` 启用，`PAUSED` 暂停 |
| **I** | `Last_Run_Status` | **系统自动回写，请勿手填**（显示最近一次运行结果或配置错误提示） |
| **J** | `Max_Concurrent_Stores` | 可选，这条规则最多同时跑几家门店（`1`–`50`，留空默认同时跑 `10` 家） |

### 4.3 特定 SOP 专项抽检 / 新 SOP 试跑（`Tab4_Spot_Check`）

只想单独查某几条规则，或者新写了一条规则想拿真实门店视频试效果（不影响线上正式全量规则）：
1. 把要测的 1–N 条规则放进总控表 **`Tab4_Spot_Check`** 页签（10 列表头与正式规则页签完全一致）；
2. 打开 GE 稽核 Agent，点第二个气泡 **`[Spot-Check Tab4 Only (Non-Full)] Please audit store videos: `** 并粘贴门店文件夹链接；
3. 预检顶部会醒目提示 `⚠️ [Targeted Spot-Check / New SOP Test Mode]` 并列出本次只查哪几条规则，回复 `Confirm and start`；
4. 跑完后结果只更新该门店报告表里对应规则的行，该店其他规则的历史记录原封不动保留。

### 4.4 统一门户首页与督导复核工作台（`<p>-portal`）

- **统一门户首页（`<portal_url>/portal`）**：汇总展示所有渠道（GE 发起 / 定时巡检 / 黄金测评集）的任务列表，每页 20 条，支持按任务类型、门店、人工复核进度（未复核 / 复核中 / 复核完成）、发起人、日期筛选，且自动只展示当前登录督导在 Drive 里有权限看的门店。
- **单店与批次复核台**：
  - 点卡片播放证据短片（常规违规 12–20 秒，跨阶段因果链最长 60 秒）；弹窗右上角提供 **「Drive 观看证据切片」** 与 **「观看 5 分钟原始视频」** 双按钮；
  - `UNVERIFIED`（因画面遮挡待人工确认）的记录单独归组展示，不计入实锤红线数；
  - 点击 **确认违规（`✅ CONFIRMED`）/ 排除误报（`❌ FALSE_POSITIVE`）/ 待调录像（`⚠️ FOLLOWUP`）** 或填写备注，系统会**先写入不可篡改的云端审计日志，再实时同步回门店 Google Sheet 的 J/K 列**；
  - 右上角支持中英文一键切换、一键确认全部高确信项（`Confirm All AI Hits`，不会误确认待核实项）、一键生成 **48 小时门店整改通知单**（可复制文本或打印 PDF）及导出 Excel / CSV。
- **浏览器播放小贴士**：
  - 若嵌入视频显示无法加载，通常是使用了浏览器**无痕模式**（默认拦截了 Google Drive 第三方 Cookie）：换回普通浏览器窗口，或点地址栏右侧「眼睛」图标允许第三方 Cookie 即可。
  - 若同一浏览器同时登录了个人 Gmail 和公司邮箱导致缩略图无权限，在复核台顶部的账号选择器切换对应的登录账号序号（`账号 0 / 1 / 2`）即可实时刷新。

### 4.5 黄金集回归测评（`Tab3_Golden_Eval`）

换新模型或迭代新版本 SOP 规则前，用固定的一套人工标注「标准答案」自动跑分对比：
1. 在 Drive 准备好 **黄金集视频目录**（查看者权限）、**人工标注表 Google Sheet**（查看者权限）和 **测评报告输出目录**（给机器人编辑者权限）。
2. 在总控表 `Tab3_Golden_Eval` 填一行：选好要测的规则页签（`Prompt_Tab_Name`，无需改动线上 `Tab0`）和模型（`Model_Version`），把 I 列 `Trigger_Action` 设为 **`START_EVAL`**。
3. 最多 15 分钟内后台自动启动评测，跑完后自动生成包含 5 个页签与对比图表的测评报告 Sheet：
   - **`Overall Recall`（严格加权召回率）**：完全命中计 `1.0` 分、抓到核心动作但子条款归类略有差异计 `0.5` 分；
   - **`Lenient Recall`（业务宽松召回率）**：只要在违规时间窗内抓到了该违规动作即计检出，最贴近督导实际看片体验；
   - **`Mean Findings / Clip`（单视频平均告警数）**：监控告警密度（健康护栏 ≤ 8 条/片），防止靠乱报凑召回率。

### 4.6 零停机切换模型或 SOP 规则版本（`Tab0_Version_Control`）

在总控表 `Tab0_Version_Control` 修改 B 列的值，**最多 5 分钟后所有新任务自动按新配置运行，无需重新部署代码**：
- `Active_Prompt_Version`：当前生效的 SOP 规则页签名（默认 `Prompt_v1.0_Standard`）。迭代新规则时建议写在 `Prompt_v1.1_Standard`，先用 4.5 测评或 4.3 抽检验证满意后再切过来；想回滚只需切回原页签名。
- `Active_Model_Version` / `Fallback_Model_Version`：主用与备用模型（生产推荐保持 `gemini-3.8-flash`）。
- `Second_Check_Model`（默认 `OFF`）：填 `gemini-4-argon` 即打开 AI 复查。每条违规上报前再单独看一遍，看不清或不符的转「待人工确认」并写明原因。复查失败时保留原判断并注明。费用随违规条数增加：在 8 段 5 分钟测试视频上，连同 `Face_Contact_List` 一起打开，平均每段从约 \$0.70 涨到约 \$1.07，违规多的一段到 \$1.66（按列表价估算，仅供参考）。
- `Face_Contact_List`（默认 `OFF`）：填 `ON` 后，AI 会多列一张手碰脸清单，交给复查判断。必须和 `Second_Check_Model` 一起打开。
- `Never_Report_Items`（默认空）：不上报的规则或子项，多个用逗号隔开。例如 `C4:LEANING` 不报靠吧台，`C8` 不报整条 C8。一条违规同时涉及其他问题时仍会上报。
- `System_Prompt_Version`（默认 `bundled`）：使用哪个版本的提示词，见 4.8。

填错时，报告的账单页签会出现 `⚠️` 提示，该项按关闭处理，不影响其他检查。

### 4.7 跨国门店差异化豁免（`Tab5_Country_Overrides`）

针对不同国家法规或营运差异（如新加坡/马来西亚门店不强制戴口罩或手套），在 `Tab5_Country_Overrides` 按行配置：
- `Folder_Keywords`：填门店文件夹路径里出现的国家词（如 `singapore, sg, 新加坡`，不区分大小写）；
- `Exempt_Items`：填 `MASK`（豁免口罩）、`GLOVES`（豁免手套，且徒手接触即食食材从红线自动降为一般项）；
- `Disabled_Rule_IDs`：该国完全不检查的规则号（逗号分隔，可留空）；
- `Enabled`：默认 `PAUSED`（不生效），改为 **`ENABLED`** 后 5 分钟内生效。交叉污染等食品安全零容忍红线不会被豁免。
- `Zone_Keywords`（可选）：只对名字里带这些词的文件夹生效，用于前台豁免，例如 `FrontBar, 前台`。大小写、空格和下划线都不影响识别。

**前台豁免怎么用：**
1. 前台摄像头的视频单独放一个文件夹，名字里带上约定的词，例如 `KL01_FrontBar`。不要和后厨视频放在一起，因为**这个文件夹（以及它下面的子文件夹）里所有视频的该项动作都会被豁免**。
2. 在 `Tab5` 加一行：`Country_Code` 填 `ALL`（所有国家）或某个国家代码，`Exempt_Items` 填要豁免的项目，`Zone_Keywords` 填 `FrontBar`，`Enabled` 改为 `ENABLED`。

| 门店文件夹 | 国家行：MY 豁免手套 | 前台行：ALL 豁免口罩 | 实际豁免 |
| :--- | :---: | :---: | :--- |
| `Malaysia/KL01` | 生效 | 不生效 | 手套 |
| `Malaysia/KL01_FrontBar` | 生效 | 生效 | 手套和口罩（叠加） |
| `Thailand/BKK_FrontBar` | 不生效 | 生效 | 口罩 |

多行同时命中时只会叠加，不会互相取消。豁免五步洗手（`Disabled_Rule_IDs` 填 `A3`）后，「碰过脏东西后没洗手」（`A2`）仍然照常检查。

### 4.8 修改提示词（`System_Prompt_Version`）

**SOP 规则在总控表里改；其他提示词在存储桶里改，都不用重新部署。**

1. 打开存储桶 `gs://<工作区存储桶>/prompts/_factory/`，里面是当前内置的提示词，每次升级会自动更新，仅供参考。
2. 新建一个文件夹，例如 `prompts/v2/`，把要改的文件复制进去修改。没有放进去的文件会自动使用内置版本。
3. 在 `Tab0` 把 `System_Prompt_Version` 改成 `v2`，最多 5 分钟后对新任务生效。
4. 想回滚，把这一格改回 `bundled` 或上一个版本名。

文件为空、格式错误或缺少 `{...}` 占位符时，这个版本不会被采用，系统继续使用上一个可用版本，并在报告里注明原因。改完建议先用 4.5 的测评对比一次，再切到线上。

---

## 5. 日常维护

### 5.1 后续版本升级

- **从 10 月底 v1.x 升级到 v2.0**：请严格按 [`UPGRADE_GUIDE.md`](UPGRADE_GUIDE.md) 执行（包含在线总控表无损升级）。
- **已是 v2.0，升级到 v2.1**：请按 [`PATCH_GUIDE.md`](PATCH_GUIDE.md) 执行（自动读取配置、预览自检、GE 验收和回滚都在里面）。
- **日常小版本代码更新**（不涉及总控表结构变更时）：
  ```bash
  cd ~/cctv-audit-with-GE && source ~/.cctv_deploy_env
  git pull origin main
  eval "${DEPLOY_CMD},_APPLY=false"   # 先预览确认无删库动作
  eval "$DEPLOY_CMD"                  # 正式平滑更新（等待 CONVERGED 且 SUCCESS）
  ```

### 5.2 人员与门店权限变更速查

| 想调整什么 | 在哪里改 | 多久生效 |
| :--- | :--- | :--- |
| 某位督导能看哪几家门店 | 直接在 Google Drive 里共享或取消共享对应门店文件夹 | 最多 5 分钟 |
| 谁能登录复核台（`portal_allowed_members`） | 改 `${ENV}.tfvars` 后重跑一次 `eval "$DEPLOY_CMD"` | 约 3 分钟 |
| 谁能使用 Gemini Enterprise 发起稽核 | 在 GCP 控制台 Gemini Enterprise 页面分配或回收席位 | 即时生效 |

### 5.3 查询不可篡改的复核审计日志

督导在复核台每一次点选结论或改备注，都会在云端存储桶留下一条只增不改的实名 JSON 记录：

```bash
source ~/.cctv_deploy_env
# 查看某一天某单的全部复核留痕
gcloud storage ls -r "gs://${PROJECT_ID}-${PREFIX}-workspace/audit_logs/reviews/"
# 下载备份整个审计日志目录
gcloud storage cp -r "gs://${PROJECT_ID}-${PREFIX}-workspace/audit_logs/" ./audit_logs_backup/
```

*(注：直接在 Google Sheet 表格里手改 J/K 列单元格不会经过复核台，因此不会产生云端审计日志；正式复核请统一在网页复核台操作。)*

### 5.4 查看服务运行日志与监控

```bash
source ~/.cctv_deploy_env
# 查看核心稽核服务最近 50 条日志
gcloud logging read "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${PREFIX}-worker\"" --project="$PROJECT_ID" --limit=50
# 查看复核门户最近 50 条日志
gcloud logging read "resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${PREFIX}-portal\"" --project="$PROJECT_ID" --limit=50
# 查看定时巡检 / 测评作业最近 50 条日志
gcloud logging read "resource.type=\"cloud_run_job\" AND resource.labels.job_name=\"${PREFIX}-worker-job\"" --project="$PROJECT_ID" --limit=50
```

### 5.5 费用与配额管理

- **单店账单透明可查**：每张门店报告表的第 2 个页签 `Tab2_Token_Ledger` 记录了每次分析的真实输入/输出 Token 数与参考估算金额（默认按输入 \$1.50 / 输出 \$7.50 每百万 Token 估算，仅作报表参考，实际费用以 GCP 账单为准）。
- **并发与配额**：单个稽核实例规格为 4 vCPU / 16 GiB，定时巡检全局默认最多同时跑 20 家门店（可通过 `scheduled_max_concurrent_stores_total` 调整）。若门店规模扩大到 60–100 家，请提前确认 `$REGION` 区域的 Cloud Run CPU 配额充裕；遇到大模型瞬时限流（429）系统会自动退避重试。

### 5.6 彻底下线与清理整套环境（谨慎操作）

> [!CAUTION]
> 销毁环境会清空并删除 `workspace` 存储桶里的所有文件（含云端复核审计日志）！执行前请务必先按 **5.3 节** 备份 `audit_logs/`。门店 Google Drive 文件夹里的报告表和视频在机器人网盘下，不会被此命令删除。

```bash
cd ~/cctv-audit-with-GE && source ~/.cctv_deploy_env
if ! .venvs/deploy/bin/python -c "import google.auth" 2>/dev/null; then
  rm -rf .venvs/deploy
  python3 -m venv .venvs/deploy >/dev/null 2>&1 || (rm -rf .venvs/deploy && python3 -m venv --without-pip .venvs/deploy && curl -fsSL https://bootstrap.pypa.io/get-pip.py | .venvs/deploy/bin/python)
  .venvs/deploy/bin/pip install -q --require-hashes -r deploy/requirements-deploy.txt
fi
export PATH="$PWD/.venvs/deploy/bin:$PATH"
[ "${CLOUD_SHELL:-}" = "true" ] && sudo -n sysctl -w net.ipv6.conf.all.disable_ipv6=1 net.ipv6.conf.default.disable_ipv6=1 >/dev/null 2>&1 || true

# 1. 销毁主体服务与 GE 应用
terraform init -reconfigure -backend-config="${ENV}.gcs.tfbackend"
terraform destroy -var-file="${ENV}.tfvars"

# 2. 销毁底层账号与镜像仓库
cd bootstrap
terraform init -reconfigure -backend-config="${ENV}.gcs.tfbackend"
terraform destroy -var-file="${ENV}.tfvars"
cd ..

# 3. 删除独立部署的门户服务
gcloud run services delete "${PREFIX}-portal" --region="$REGION" --project="$PROJECT_ID"
```

### 5.7 故障排查速查表

| 遇到的现象 | 原因 | 解决办法 |
| :--- | :--- | :--- |
| 打开复核台登录公司邮箱后显示 **`You don't have access`** | ① GCP 项目是代理商开户（跨组织）但没配 B6；或 ② 登录邮箱不在 `portal_allowed_members` 名单里 | ① 跨组织项目按 **[阶段 B6](#b6-关键必看代理商开户--跨组织项目的复核台登录放行约-3-分钟)** 点完 3 步即刻解决；② 检查 `${ENV}.tfvars` 里的域名拼写 |
| 打开复核台提示 `You don't have Google Drive access to this store's report` | 当前登录的督导在 Google Drive 里没有这家店文件夹/报告表的查看权限 | 让目录管理员在 Drive 里把该店文件夹共享给这位督导，最多 5 分钟生效 |
| 复核台里证据视频黑屏或提示无法加载 | 用了无痕窗口（拦截第三方 Cookie），或浏览器同时登了个人 Gmail 抢占默认账号 | 换普通窗口并允许第三方 Cookie；多账号登录时在页面顶部账号下拉框切换 `账号 1 / 2` |
| 刚跑完 A3 `bootstrap` 立刻跑 A4 报 `403 storage.objects.get` | 新账号权限还在云端同步中 | 等 1 分钟重跑 `eval "${DEPLOY_CMD},_APPLY=false"` 即可 |
| 构建成功，但 GE 里找不到稽核 Agent（日志提示 `active Gemini Enterprise license is not available`） | 部署前漏做 2.4 节划拨 GE 席位，导致首次挂载跳过 | 先按 **[2.4 节](#24-一键检查组织策略与-gemini-enterprise-席位必做)** 划拨席位并给管理员绑证，然后在代码根目录运行 `cd ~/cctv-audit-with-GE && source ~/.cctv_deploy_env && terraform init -reconfigure -backend-config="${ENV}.gcs.tfbackend" >/dev/null && terraform state rm terraform_data.vertex_reasoning_engine && eval "$DEPLOY_CMD"` 即可强制重新注册挂载 |
| GE 预检提示 `Domain-Wide Delegation (DWD) is not yet active` | 超管还没配 B1，或 Client ID / Scopes 填错 | 运行 `.venv/bin/python scripts/init_sop_sheet.py --tfvars "${ENV}.tfvars" --check-dwd` 查看具体哪一项不对 |
| GE 预检提示 Drive 403/404 无权限 | 门店文件夹或总控表没共享给机器人邮箱 `$BOT_EMAIL` | 把顶层 `cctv-audit` 文件夹共享给机器人「编辑者」 |
| 报错 `storageQuotaExceeded` | `workspace_impersonate_user` 留空了，或机器人邮箱没分配付费网盘许可 | 给机器人邮箱分配正式 Workspace 许可，确认 `${ENV}.tfvars` 已填 `workspace_impersonate_user` 并重跑部署 |
| 改完 `master_prompt_sheet_id` 后旧的通知卡片链接打不开 | 链接签名与总控表 ID 绑定 | 直接访问统一门户首页 `<portal_url>/portal` 进入，新任务的卡片链接会自动使用新签名 |

---

## 6. 附录

### 6.1 变量参考（tfvars）

**主体配置文件 `<env>.tfvars`**

| 变量名 | 必填 | 默认值 | 说明 |
| :--- | :-: | :--- | :--- |
| `project_id` | ✅ | — | GCP 项目 ID（上线后勿改） |
| `name_prefix` | ✅ | — | 环境前缀，2–20 字符，小写字母开头，仅含小写字母/数字/`-`；与 `bootstrap` 一致，上线后勿改 |
| `region` | ✅ | — | Cloud Run、存储桶、镜像仓库、Scheduler 所在区域（如 `asia-southeast1`） |
| `reasoning_engine_location` | ✅ | — | Vertex AI Agent Engine 所在区域（如 `us-central1`，上线后勿改） |
| `master_prompt_sheet_id` | ✅ | — | 在线 SOP 总控表 Google Sheet ID / 网址；或 `""`（使用内置种子表）；或非 Staging 桶的 `gs://...xlsx` |
| `vertex_model_location` | | `"global"` | Gemini 视频模型调用位置 |
| `workspace_impersonate_user` | | `""` | Workspace 专用机器人邮箱（如 `cctv-bot@example.com`） |
| `ge_engine_id` | | `""` | 留空自动新建 `<name_prefix>-ge`（上线后勿改） |
| `extra_ge_engine_ids` | | `[]` | 额外将稽核 Agent 挂载到项目内已有的其他 GE 应用 ID 列表 |
| `ge_company_name` / `ge_tenant_label` | | `""` | GE 应用与 Agent 默认显示名中的公司/品牌名称 |
| `ge_app_display_name` / `ge_agent_display_name` | | `""` | 自定义 GE 应用显示名与 Agent 显示名（留空按品牌和前缀自动生成） |
| `enable_portal_iap` | | `true` | 是否部署独立 IAP 登录保护的统一门户与复核工作台 `<name_prefix>-portal` |
| `portal_allowed_members` | 开启 IAP 时必填 | `[]` | 允许登录门户与复核台的白名单，如 `["domain:example.com"]`、`["group:..."]`、`["user:..."]` |
| `portal_quick_links` | | `[]` | 统一门户首页顶部快捷按钮列表 `{ id, title_zh, title_en, url, description(可选) }` |
| `enable_google_chat_notification` | | `false` | 是否开启 Google Chat 群卡片通知 |
| `google_chat_webhook_url` | | `""` | 存放 Webhook URL 的 `gs://...-workspace/config/google_chat_webhook.txt` 路径（推荐）或 HTTPS URL |
| `scheduled_max_concurrent_stores_total` | | `20` | 定时巡检全局最大并发门店数（`1`–`100`） |
| `scheduler_time_zone` | | `"Etc/UTC"` | Cloud Scheduler 控制台展示时区（注：`Tab2` 触发时间固定按新加坡时间 SGT UTC+8 解析） |
| `eval_results_folder_id` / `eval_golden_uri` / `eval_golden_sheet_id` | | `""` | 开发者命令行运行测评时的默认目录/数据集（日常在 `Tab3` 表内填写即可，此处留空） |
| `workspace_bucket_name` / `staging_bucket_name` | | `""` | 留空自动命名为 `<project_id>-<name_prefix>-workspace` 与 `-staging` |

**初始化配置文件 `bootstrap/<env>.tfvars`**

| 变量名 | 必填 | 默认值 | 说明 |
| :--- | :-: | :--- | :--- |
| `project_id` / `name_prefix` / `region` | ✅ | — | 必须与根目录 `<env>.tfvars` 完全一致 |
| `trigger_env` | | `""` | 填 `<env>`（如 `"prod"`） |
| `trigger_repository` | | `""` | 手动运行 Cloud Build 部署时留空 `""`；配置 Git 推送自动触发时填二代连接仓库资源名 |
| `iac_dir` | | `"."` | `main.tf` 相对仓库根目录路径（本交付仓库固定在根目录 `"."`） |

### 6.2 常用名词人话速查

| 名词 | 一句话解释 |
| :--- | :--- |
| **GE（Gemini Enterprise）** | 督导平时发起视频稽核的对话网页入口，用公司企业邮箱直接登录 |
| **统一门户首页（`/portal`）** | 汇总所有稽核任务、查看复核进度、一键跳转复核台的统一网页首页 |
| **IAP（Identity-Aware Proxy）** | 架在门户与复核台最前面的 Google 企业登录门禁，没登录或不在白名单直接拦截 |
| **DWD（全网域委派）** | Workspace 超级管理员给云端运行账号开的一次性跨云通行证，全程免密钥文件 |
| **机器人账号（Bot Account）** | 专门用来存放生成的稽核报告表和证据小视频的企业网盘账号 |
| **预检（Preflight）** | 发链接后 2 秒内做完的视频数量、清晰度和权限体检，不花一分钱 Token |
| **断点续跑（Checkpoint）** | 长视频每分析完一段自动存档，就算后台重启也接着往下跑，绝不重头扣费 |
| **黄金集（Golden Set）** | 人工提前标好违规时间点的测试视频集，用来给新规则或新模型自动考试打分 |
