# 存量环境平滑无损升级手册：v1.x -> v2.0（含统一门户首页与全量业务增强）

> **谁看这份手册**：已经部署过 10 月底 v1.x 版本、正在线上运行的客户环境。
> **如果是全新项目从零安装**：不用看本手册，请直接打开 [`DEPLOYMENT_GUIDE.md`](DEPLOYMENT_GUIDE.md)。

本手册设计为**傻瓜式顺序执行**：
- **不用到处手改 `<PROJECT_ID>` 占位符**：Step 1 会自动从你们现有的配置文件里读出项目 ID、区域和总控表 ID 并保存好，后面每一步**整段复制粘贴即可运行**。
- **100% 从上到下走到底**：绝不让你往前翻页抄命令。

---

## 0. 阅读与执行路径速查指南

| 顺序 | 步骤 | 是否必做 | 谁来操作 | 预计耗时 | 做完看到什么才算成功 |
| :-: | :--- | :-: | :--- | :-: | :--- |
| **Step 1** | 打开 Cloud Shell、自动读取配置、备份并拉取新代码 | 必做 | GCP 项目管理员 | 5 分钟 | 打印出你们的 `PROJECT_ID`、`MASTER_SHEET_ID` 和 `DEPLOY_CMD`，且 4 个配置文件已备份 |
| **Step 2** | 配置「统一门户首页」顶部的快捷入口按钮（及可选全局并发上限） | **建议配（也可后补）** | GCP 项目管理员 + 业务方提供链接 | 3 分钟 | 本地语法检查打印 **`✅ 门户快捷按钮配置检查通过`**（暂不配可直接跳到 Step 3） |
| **Step 3** | 云端变更预览（只看不改，安全检查） | 必做 | GCP 项目管理员 | 5–8 分钟 | 自检命令打印 **`✅ 安全预览通过`** |
| **Step 4** | 正式升级云端服务 | 必做 | GCP 项目管理员 | 8–15 分钟 | 构建状态 `SUCCESS`，且自检打印 **`CONVERGED: post-apply plan is empty.`** |
| **Step 5** | 一键无损升级在线 SOP 总控表 | 必做 | GCP 项目管理员 | 3 分钟 | 打印 `done: https://docs.google.com/spreadsheets/d/...`，原有定时任务都在 |
| **Step 6** | 5 分钟线上验收与新功能启用 | 必做 | 管理员 / 督导 | 5 分钟 | 门户首页能打开看到历史任务、新视频切片恢复 12–20 秒短片 |

- **总耗时约 25–30 分钟，全程零停机**：升级期间历史报告表、人工复核记录、已发出的复核台链接一直能正常打开。
- **什么时候做最稳妥**：选一个**没有定时巡检在跑**的白天时段（看一眼总控表 `Tab2_Scheduled_Jobs` 的触发时间，避开触发后 2 小时内即可）。
- **为什么必须「先做 Step 4 升级代码，再做 Step 5 升级表格」**：旧版后台每 15 分钟会扫描一次总控表；如果代码没升级就先改了表格，旧版后台不认识新表头 `Trigger_Hour_SGT`，会把它改回旧表头却不换算小时数。先升好新版代码后，新版同时兼容新旧两种表头，再升表格就 100% 无缝衔接。

---

## 1. 一分钟看懂：升级会改什么、保留什么？

### 1.1 升级后多了哪些新功能？

1. **统一门户首页（`<portal_url>/portal`）**：一个网页看齐所有渠道（GE 对话发起、每日定时巡检、黄金集测评）的稽核任务，每页 20 条，自动加载每单的「未复核 / 复核中 / 复核完成」进度；顶部可放自定义快捷入口按钮。单店复核台点开视频弹窗时，右上角同时提供 **「Drive 观看证据切片」** 和 **「观看 5 分钟原始视频」** 两个按钮。
2. **24 条 v2 生产 SOP 规则**：全球门店统一不查帽子/发网；后厨看手机豁免，**前台迎客区看手机判红线**；9 类高危污染动作后必须洗手；垃圾抽屉外把手豁免；优化黑色手套识别（核对前后 5 秒无遮挡画面，消除把黑手套误判为徒手的问题）。
3. **证据视频恢复精简短片**：普通违规只切 **12–20 秒**（不再每条都切 1 分钟），只有跨阶段因果链违规（如碰地面后未洗手抓食材）才保留最长 60 秒完整证据；同一视频里同一条款的多次触发自动合并成一张卡片；遮挡看不清的 `UNVERIFIED`（待人工确认）单独归类，不混入实锤红线计数。
4. **跨国门店差异化豁免（新页签 `Tab5_Country_Overrides`）**：按门店文件夹名字自动识别国家（如新加坡 `SG`、马来西亚 `MY`），可按国家豁免口罩/手套。默认处于 `PAUSED`（关闭状态），需要时改成 `ENABLED` 即生效。
5. **60–100 家门店并发提速与防超时**：`Tab2_Scheduled_Jobs` 新增 J 列控制每条规则同时跑几家店（默认 10 家）；单段视频若遇大模型响应慢会自动降级重试，告别 504 卡死。

### 1.2 现有环境哪些东西 100% 不受影响？

- ✅ **复核台登录与代理商跨组织 Custom OAuth 配置**：完全保留，不用重新点控制台。
- ✅ **Workspace 机器人账号与超级管理员 DWD 授权**：完全保留，不用找超管重新授权。
- ✅ **Google Chat 通知群 Webhook、Gemini Enterprise 应用网址与 Agent ID**：全部不变，督导手里的书签照常能用。
- ✅ **所有历史门店报告表、20 秒证据视频、人工复核状态与备注、GCS 审计日志**：100% 原样不动。
- ✅ **在线 SOP 总控表里的业务数据**：`Tab2` 定时巡检门店列表（小时数会自动从 UTC 换算成等价的新加坡时间 SGT，实际触发时刻分秒不变）、`Tab3` 测评配置、`Tab4` 专项抽检规则、`Prompt_v1.1_Standard` 草稿规则，以及你在 `Tab0` 选好的模型全部保留。

> [!IMPORTANT]
> 唯一会换新内容的是总控表里的 **`Prompt_v1.0_Standard` 页签**（升级为最新 24 条 v2 标准规则）。如果你们之前直接在这个页签上手改过文字，Step 1 会先备份整张表，随时可对比找回。

---

## Step 1：打开 Cloud Shell、自动读取配置、备份并拉取新代码（约 5 分钟）

**1-1. 打开终端进入代码目录，查看环境名**

在 GCP 控制台右上角点 **激活 Cloud Shell**（图标 `>_`），进入你们当初部署用的代码目录并列出配置文件：

```bash
cd ~/cctv-audit-with-GE   # 如果当初放在别的目录名，请改成实际目录（里面有 main.tf）
ls -1 *.tfvars
```

屏幕上除了模板 `example.tfvars`、以及名字带 `.auto.tfvars` 的附加配置（如 `chat_webhook.auto.tfvars`，不用管）外，会看到你们自己的配置文件（例如 `prod.tfvars`，那么环境名就是 `prod`）。

**1-2. 一键读取现有配置、备份文件并准备好工具**

把下面第一行的 `ENV="prod"` 改成你上一步看到的配置文件名前缀（去掉 `.tfvars`），然后**整段复制粘贴执行**：

```bash
ENV="prod"   # <-- 如果你的文件叫 prod.tfvars 就留 prod；叫别的就改成对应前缀

# 自动从现有配置文件读取项目 ID、区域、总控表 ID（免去后面手动抄写）
PROJECT_ID="$(python3 -c 'import re,sys; print(re.search(r"^\s*project_id\s*=\s*\"([^\"]+)\"", open(sys.argv[1]).read(), re.M).group(1))' "${ENV}.tfvars")"
REGION="$(python3 -c 'import re,sys; print(re.search(r"^\s*region\s*=\s*\"([^\"]+)\"", open(sys.argv[1]).read(), re.M).group(1))' "${ENV}.tfvars")"
MASTER_SHEET_ID="$(python3 -c 'import re,sys; m=re.search(r"^\s*master_prompt_sheet_id\s*=\s*\"([^\"]*)\"", open(sys.argv[1]).read(), re.M); print(m.group(1) if m else "")' "${ENV}.tfvars")"

gcloud config set project "$PROJECT_ID"

# 若在 Cloud Shell 容器内，关闭不通的 IPv6 防止 terraform 卡顿（普通电脑/无免密 sudo 环境自动跳过，绝不弹窗卡住）
[ "${CLOUD_SHELL:-}" = "true" ] && sudo -n sysctl -w net.ipv6.conf.all.disable_ipv6=1 net.ipv6.conf.default.disable_ipv6=1 >/dev/null 2>&1 || true

# 自动确保 Terraform >= 1.9.5
if ! terraform version -json 2>/dev/null | python3 -c "import sys,json; v=json.load(sys.stdin).get('terraform_version','0.0'); sys.exit(0 if tuple(map(int,v.split('.')[:2]))>=(1,9) else 1)" 2>/dev/null; then
  mkdir -p ~/.local/bin
  curl -fsSL https://releases.hashicorp.com/terraform/1.9.5/terraform_1.9.5_linux_amd64.zip -o /tmp/tf.zip
  unzip -o /tmp/tf.zip -d ~/.local/bin && rm -f /tmp/tf.zip
fi
export PATH="$HOME/.local/bin:$PATH"

# 自动备份 4 个环境配置文件，并先把基础环境变量存盘（防止中途终端断线丢失）
BACKUP=~/cctv-upgrade-backup-$(date +%Y%m%d-%H%M)
mkdir -p "$BACKUP/bootstrap"
cp "${ENV}.tfvars" "${ENV}.gcs.tfbackend" "$BACKUP/"
cp "bootstrap/${ENV}.tfvars" "bootstrap/${ENV}.gcs.tfbackend" "$BACKUP/bootstrap/"

cat > ~/.cctv_upgrade_env <<EOF
export PATH="\$HOME/.local/bin:\$PATH"
export GOOGLE_OAUTH_ACCESS_TOKEN="\$(gcloud auth print-access-token 2>/dev/null || true)"
export ENV="$ENV"
export PROJECT_ID="$PROJECT_ID"
export REGION="$REGION"
export MASTER_SHEET_ID="$MASTER_SHEET_ID"
export BACKUP="$BACKUP"
EOF
source ~/.cctv_upgrade_env

echo "=== 配置读取与备份完成 ==="
echo "环境名 (ENV)        : $ENV"
echo "项目 ID (PROJECT_ID): $PROJECT_ID"
echo "部署区域 (REGION)   : $REGION"
echo "总控表 (SHEET_ID)   : $MASTER_SHEET_ID"
echo "备份目录 (BACKUP)   : $BACKUP"
ls -R "$BACKUP"
```

**1-3. 在浏览器里给在线 SOP 总控表留一份备份（30 秒）**

在浏览器打开你们当前的在线 SOP 总控表：
1. 点击左上角 **文件 → 创建副本**，起名 `SOP总控表-v1升级前备份`；
2. 再点 **文件 → 版本记录 → 为当前版本命名**，输入 `v1-升级前` 并保存（万一想一键还原，2 秒就能退回这一版）。

**1-4. 拉取最新 v2 代码**（按你们当初拿代码的方式二选一）

- **方式 A（当初是用 `git clone` 拉代码的，最常见）**：
  ```bash
  source ~/.cctv_upgrade_env
  git rev-parse --short HEAD > "$BACKUP/prev_git_commit.txt"
  git pull origin main
  ```
  *（注：你们自己的 `${ENV}.tfvars` 和 `${ENV}.gcs.tfbackend` 不在 Git 仓库里，不会被覆盖。）*

- **方式 B（当初是上传离线 `.zip` 代码包的）**：
  先把当前旧代码备份一份（方便万一回滚），然后在 Cloud Shell 右上角点 **`⋮` → 上传（Upload）** 传入新版 `.zip` 包并覆盖代码文件：
  ```bash
  source ~/.cctv_upgrade_env
  mkdir -p "$BACKUP/prev_code" && cp -a . "$BACKUP/prev_code/"
  rm -rf /tmp/cctv-new && mkdir -p /tmp/cctv-new && unzip -q -o ~/<换成新版代码包文件名>.zip -d /tmp/cctv-new
  NEW_DIR="$(dirname "$(find /tmp/cctv-new -maxdepth 3 -name main.tf -not -path '*/bootstrap/*' | head -1)")"
  cp -a --remove-destination "$NEW_DIR"/. ./
  cp "$BACKUP/${ENV}.tfvars" "$BACKUP/${ENV}.gcs.tfbackend" ./
  cp "$BACKUP/bootstrap/${ENV}.tfvars" "$BACKUP/bootstrap/${ENV}.gcs.tfbackend" ./bootstrap/
  ```

**1-5. 自动生成本次升级专用的部署命令、授予当前管理员令牌签名权限并持久化保存**

直接复制粘贴执行（这里同时给当前登录的管理员账号补上调用运行时服务账号更新总控表的签名权限，提前在 Step 3–4 期间完成云端生效；就算后面 Cloud Shell 断线重连，只要跑一句 `source ~/.cctv_upgrade_env` 就能找回所有变量）：

```bash
source ~/.cctv_upgrade_env

DEPLOY_CMD=""
WORKER_SA=""
if ( cd bootstrap && terraform init -reconfigure -backend-config="${ENV}.gcs.tfbackend" >/dev/null ); then
  DEPLOY_CMD="$(cd bootstrap && terraform output -raw manual_deploy_command)"
  WORKER_SA="$(cd bootstrap && terraform output -raw worker_service_account)"
fi

if [ -z "$DEPLOY_CMD" ] || [ -z "$WORKER_SA" ]; then
  echo "❌ 读取部署配置失败！请先运行 gcloud auth login 重新刷新登录态后再试。"
else
  # 允许当前管理员账号在 Step 5 通过运行时服务账号无损更新在线 SOP 总控表
  gcloud iam service-accounts add-iam-policy-binding "$WORKER_SA" \
    --project="$PROJECT_ID" \
    --member="user:$(gcloud config get-value account)" \
    --role="roles/iam.serviceAccountTokenCreator" >/dev/null

  cat > ~/.cctv_upgrade_env <<EOF
export PATH="\$HOME/.local/bin:\$PATH"
export GOOGLE_OAUTH_ACCESS_TOKEN="\$(gcloud auth print-access-token 2>/dev/null || true)"
export ENV="$ENV"
export PROJECT_ID="$PROJECT_ID"
export REGION="$REGION"
export MASTER_SHEET_ID="$MASTER_SHEET_ID"
export BACKUP="$BACKUP"
export DEPLOY_CMD='$DEPLOY_CMD'
EOF
  source ~/.cctv_upgrade_env
  echo "✅ 部署命令与权限已就绪：$DEPLOY_CMD"
fi
```

**【阶段门禁】** 确认最后一行打印出了以 `gcloud builds submit` 开头的完整命令：
- **不需要**现在配门户首页快捷按钮 → **直接跳过 Step 2，进入 Step 3**。
- **想顺手把门户首页快捷按钮一起配上** → 继续看 Step 2。

---

## Step 2：配置「门店 AI 视频稽核 · 统一门户首页」快捷按钮（推荐配置，约 3 分钟）

### 2-1. 先搞懂这一步是在配什么？

升级到 v2 后，系统会自动开启 **「门店 AI 视频稽核 · 统一门户首页」**（网址是 `<复核台地址>/portal`，升级完在 Step 6-1 会打印出来）：
- **下半部分（零配置自动生效）**：自动汇总展示所有稽核任务列表（GE 发起 / 定时巡检 / 黄金集测评）和人工复核进度。
- **上半部分（快捷入口卡片区）**：让督导以后**只收藏这一个门户首页网址**，就能从页面顶部一键点进常用的工作页面：
  - 系统已经**自动生成**了 **「⚙️ SOP 与定时任务总控表」** 按钮排在最后，**不需要手动配置**；
  - 如果你们还想在顶部放上 **「💬 打开 GE 发起稽核」「🔔 稽核通知群」「📁 门店监控视频总目录」** 等按钮，就在这一步把链接填进配置文件 `${ENV}.tfvars`。
  - *（如果眼下手头还没集齐这些链接，也可以**先跳过 Step 2 直接做 Step 3**，丝毫不影响升级和门户首页使用；等哪天收集好链接了，随时按本节填好再跑一遍 Step 3 和 Step 4，无需重跑 Step 5，2–3 分钟即可生效。）*

### 2-2. 去哪里找每个按钮要填的网址？（整条复制，不要自己截取 ID！）

请找业务同事或管理员在浏览器打开对应页面，**直接复制浏览器地址栏里整条 `https://...` 开头的完整链接**（不要自己拆解或截取中间的 ID）：

| 推荐按钮 | 去哪里复制完整链接 | 链接长什么样（示例） |
| :--- | :--- | :--- |
| **💬 打开 GE 发起稽核** | 在浏览器打开督导平时用的 **Gemini Enterprise 聊天网页**，复制地址栏整条链接。<br>*(若管理员手头没存该网址，可去 GCP 控制台 → Gemini Enterprise → 点进你们的应用查 Web App 地址)* | `https://vertexaisearch.cloud.google.com/home/cid/...` |
| **🔔 稽核通知群** | 在浏览器打开接收稽核通知卡片的 **Google Chat 群（Space）**，复制地址栏整条链接 | `https://chat.google.com/...` 或 `https://mail.google.com/chat/...` |
| **📁 门店监控视频总目录** | 在浏览器打开 Google Drive 里的 **门店监控视频根文件夹**，复制地址栏整条链接 | `https://drive.google.com/drive/folders/...` |
| **📊 黄金集评测目录（可选）** | 若有黄金集或测评报告 Google Drive 文件夹，打开后复制地址栏整条链接；没有就不放这一个按钮 | `https://drive.google.com/drive/folders/...` |

### 2-3. 把按钮配置写进 `${ENV}.tfvars`

1. **打开配置文件**：在 Cloud Shell 终端执行下面这行命令，会在网页上方直接弹出图形化文本编辑器打开你们的配置文件（如果是在普通 Linux/Mac 终端，把 `cloudshell edit` 换成 `nano` 或 `vim`）：
   ```bash
   source ~/.cctv_upgrade_env
   cloudshell edit "${ENV}.tfvars"
   ```
2. **滚动到文件最末尾，粘贴并填入你们自己的真实网址**（按钮数量、顺序、中英文名字都能自由增删；注意整个文件里只保留一段 `portal_quick_links = [...]`，不要重复粘贴两段）：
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

   **每个字段含义速查**：
   - `id`：按钮英文代号（自己随便起，如 `"ge"`、`"chat"`，互相不重复即可）；
   - `title_zh` / `title_en`：门户切换中文 / 英文界面时显示的按钮标题；
   - `url`：点击后新窗口打开的完整网址，**必须以 `https://` 或 `http://` 开头**；
   - `description`（可选）：按钮标题下方显示的一行灰色小字说明，不需要可填 `""` 或直接删掉该行；
   - *切记不用写「SOP 总控表」按钮，系统会自动把它排在最后一个。*

   > *顺手可选配置：如果你们门店数较多，想调整所有定时任务加起来同时运行的最大门店数（默认 `20` 家，可填 `1`–`100`），也可以在文件末尾加一行：`scheduled_max_concurrent_stores_total = 20`。*

3. **按 `Ctrl+S`（Mac 按 `Cmd+S`）保存文件**，然后在终端复制运行下面这段**1 秒本地语法检查**（防止漏引号、漏括号或忘了替换 `<粘贴...>` 占位符）：
   ```bash
   source ~/.cctv_upgrade_env
   if ! terraform fmt -write=false "${ENV}.tfvars" >/dev/null; then
     echo "❌ 配置文件括号或引号格式有误，请看上方提示的行号修正！"
   elif python3 -c 'import re,sys; t=open(sys.argv[1]).read(); n=len(re.findall(r"(?m)^\s*portal_quick_links\s*=",t)); sys.exit(1 if n!=1 or "<粘贴" in t else 0)' "${ENV}.tfvars"; then
     echo "✅ 门户快捷按钮配置检查通过！可以进入 Step 3。"
   else
     echo "❌ 请检查：1) 是否把 <粘贴...> 换成了真实 https:// 网址；2) 文件里是否只保留了一段 portal_quick_links。"
   fi
   ```

**【阶段门禁】** 跳过 Step 2 的直接进 Step 3；配置了按钮的，看到 **`✅ 门户快捷按钮配置检查通过！`** 后进入 Step 3。

---

## Step 3：运行云端变更预览（只看不改，安全必做，约 5–8 分钟）

这一步会在云端提前打包好新版容器镜像，并列出即将更新的云资源清单，**绝不会修改任何线上服务**。直接复制粘贴执行（终端在打包期间显示 `Waiting for build to complete.` 不刷屏属于正常后台构建，也可随时点击终端打印的 `Logs are available at [...]` 链接看实时进度）：

```bash
source ~/.cctv_upgrade_env
eval "${DEPLOY_CMD},_APPLY=false"
```

等命令跑完（最后一行表格 `STATUS` 显示 `SUCCESS`），再复制下面这段**一键安全自检命令**拉取云端预览日志核查：

```bash
source ~/.cctv_upgrade_env
BUILD_ID="$(gcloud builds list --project="$PROJECT_ID" --region="$REGION" --limit=1 --format='value(id)')"
# 云端日志在构建结束后可能晚几十秒才完整可读，这里最多等 3 分钟
for i in $(seq 1 18); do
  LOG_TXT="$(gcloud builds log "$BUILD_ID" --project="$PROJECT_ID" --region="$REGION" 2>/dev/null)"
  echo "$LOG_TXT" | grep -qE "APPLY=false: plan only|(^|: )ERROR:" && break
  sleep 10
done
echo "$LOG_TXT" | grep -E '# .* (will be|must be)|Plan:|APPLY=false' || true

DANGER_LINES="$(echo "$LOG_TXT" | grep -E '# .*(stack_teardown|google_storage_bucket\.).*(destroyed|replaced)' || true)"
if ! echo "$LOG_TXT" | grep -q "APPLY=false: plan only, nothing was changed."; then
  echo "❌ 预览构建未正常完成！请点开终端打印的 Cloud Build 日志链接查看报错。"
elif [ -n "$DANGER_LINES" ]; then
  echo "$DANGER_LINES"
  echo "❌ 警告：发现存储桶或环境重建变更（见上方命中行）！请立即停止，不要执行 Step 4，把上方输出发给我方核查。"
else
  echo "✅ 安全预览通过：未发现删库或重建动作，可以放心执行 Step 4！"
fi
```

> **人话解读（为什么日志里的 `Plan:` 会看到 `2 to destroy`？）**
> 正常升级时，`Plan:` 会显示更新 Cloud Run 服务/作业，并替换 `vertex_reasoning_engine` 和 `portal_service[0]` 两个脚本触发器（Terraform 会把这两个触发器的重新执行记作 `2 to add, X to change, 2 to destroy`）。**这只是重新跑一遍更新脚本，不会删除任何存储桶、历史数据、GE 应用或登录配置**。只要上面的自检脚本打印 **`✅ 安全预览通过`**，就完全正常！

**【阶段门禁】** 看到 `APPLY=false: plan only, nothing was changed.` 且自检打印 **`✅ 安全预览通过`** → 进入 Step 4。

---

## Step 4：执行正式平滑升级部署（约 8–15 分钟）

镜像已经在 Step 3 打包好了，这一步直接复用镜像把新版服务平滑更新上线。直接整段复制粘贴执行：

```bash
source ~/.cctv_upgrade_env
eval "$DEPLOY_CMD"

# 自动拉取本次构建末尾核验结论（必须看到 CONVERGED: post-apply plan is empty.）
BUILD_ID="$(gcloud builds list --project="$PROJECT_ID" --region="$REGION" --limit=1 --format='value(id)')"
# 云端日志在构建结束后可能晚几十秒才完整可读，这里最多等 3 分钟
for i in $(seq 1 18); do
  LOG_TXT="$(gcloud builds log "$BUILD_ID" --project="$PROJECT_ID" --region="$REGION" 2>/dev/null)"
  echo "$LOG_TXT" | grep -qE "CONVERGED:|(^|: )ERROR:" && break
  sleep 10
done
echo "$LOG_TXT" | grep -E "CONVERGED:|NOT CONVERGED" || echo "❌ 没找到核验结论，请点开 Cloud Build 日志链接查看。"
```

- 更新 Agent Engine 约需 8–12 分钟，期间终端同样显示 `Waiting for build to complete.` 静默等待（就算浏览器断开了，任务也在 Google Cloud 后台继续运行，可在控制台 **Cloud Build → 历史记录** 查看）。
- 命令结束后自动打印 **`CONVERGED: post-apply plan is empty.`** 且构建表格 `STATUS` 为 **`SUCCESS`** 即表示云端升级成功！

**【阶段门禁】** 构建状态为 `SUCCESS` 且打印出 `CONVERGED: post-apply plan is empty.` → 立即进入 Step 5 升级总控表。

---

## Step 5：一键无损升级在线 SOP 总控表（约 3 分钟）

这一步会把 `Prompt_v1.0_Standard` 更新为最新 24 条 v2 规则、自动新建 `Tab5_Country_Overrides` 跨国豁免页签、把 `Tab2` 触发时间表头无损换算为更直观的新加坡时间 `Trigger_Hour_SGT`（触发时刻不变），同时 **100% 保留你们现有的定时任务、测评配置和草稿规则**。

直接整段复制粘贴执行（无需手改任何参数，自动使用 Step 1 读取的 `MASTER_SHEET_ID`）：

```bash
source ~/.cctv_upgrade_env

# 自动准备 Python 运行环境（兼容 Cloud Shell、Mac，以及未安装 python3-venv 的 Debian/Ubuntu 机器）
if ! .venv/bin/python -c "import googleapiclient, pydantic, yaml" 2>/dev/null; then
  rm -rf .venv
  python3 -m venv .venv >/dev/null 2>&1 || (rm -rf .venv && python3 -m venv --without-pip .venv && curl -fsSL https://bootstrap.pypa.io/get-pip.py | .venv/bin/python)
  .venv/bin/pip install -q -r requirements.txt
fi

.venv/bin/python scripts/init_sop_sheet.py \
  --tfvars "${ENV}.tfvars" \
  --check-dwd \
  --sheet-id "${MASTER_SHEET_ID}" \
  --overwrite \
  --preserve-config-tabs
```

> *提示：脚本会自动复用你当前的 `gcloud` 登录态；万一登录超时报错，跑一句 `gcloud auth login` 后重跑上面最后一条命令即可。*

**看到什么算成功？**
- 末尾输出包含：`done: https://docs.google.com/spreadsheets/d/.../edit`（下方自带的一行 `next: share it...` 提示是给全新建表用的，存量升级无需理会）
- 打开在线总控表扫一眼确认 3 件事：
  1. `Tab2_Scheduled_Jobs` 里你们原有的门店巡检行都在，D1 变成了 `Trigger_Hour_SGT`（小时数已自动 `+8` 换算成新加坡时间，例如原 UTC `18` 变成了新加坡凌晨 `02`），J1 多了 `Max_Concurrent_Stores`；
  2. `Prompt_v1.0_Standard` 变成了 24 条规则（A–J 共 10 列）；
  3. 表格最底部多出了 `Tab5_Country_Overrides` 页签（默认带 `SG`、`MY` 两行示例，状态为 `PAUSED` 不生效）。

*（注：如果 Step 4 到 Step 5 之间刚好跨过了整刻钟，新版后台可能已经自动帮你们把 `Tab2` 时间换算并建好了 `Tab5`，此时脚本同样会安全保留它们，且本脚本支持重复运行。）*

**【阶段门禁】** 脚本打印 `done: ...` 且表格目视正常 → 进入最后一步 Step 6。

---

## Step 6：升级后 5 分钟线上验收与新功能启用

**6-1. 打开全新的「统一门户首页」并收藏发给督导**

复制执行下面三行，打印出你们环境的统一门户首页网址：

```bash
source ~/.cctv_upgrade_env
terraform init -reconfigure -backend-config="${ENV}.gcs.tfbackend" > /dev/null
echo "🏠 统一门户首页网址：$(terraform output -raw portal_url)/portal"
```

在浏览器打开这个网址，用企业邮箱登录（登录体验与升级前完全一致），确认：
- 下方任务列表能看到升级前跑过的历史稽核单；
- 「人工复核状态」列在几秒钟内自动显示出每单的复核进度；
- 把这个 `/portal` 首页网址发给督导团队收藏即可！

**6-2. 跑一单测试视频确认 v2 效果（推荐）**

打开 Gemini Enterprise 里的稽核 Agent，点气泡 **`[Full Daily Audit] Please audit store videos: `**，发一个测试门店文件夹链接，回复 `Confirm and start`。跑完点开复核台确认：
1. 普通违规证据视频恢复为 **12–20 秒精简短片**；
2. 点开任意一条违规播放弹窗，右上角同时有 **「Drive 观看证据切片」** 和 **「观看 5 分钟原始视频」** 两个按钮。

**6-3. 按需开启跨国豁免或调整并发（日常随时在表格里改，5 分钟生效，不用重部署）**

- **想开启新加坡/马来西亚门店免口罩或免手套**：去总控表 `Tab5_Country_Overrides`，确认 `Folder_Keywords` 包含门店文件夹里的国家词（如 `singapore, sg, 新加坡`），把 F 列从 `PAUSED` 改为 **`ENABLED`** 即可。
- **想调每条定时巡检规则同时跑几家店**：在 `Tab2_Scheduled_Jobs` 的 J 列 `Max_Concurrent_Stores` 填 `1`–`50` 的整数（留空默认同时跑 `10` 家）。

**【阶段门禁】** 以上确认无误，**恭喜！v2.0 平滑升级全部完成**（`$BACKUP` 备份目录和总控表副本建议保留一周后再清理）。

---

## 附：常见问题与一键回滚方案

| 遇到什么提示 | 怎么解决（一句话） |
| :--- | :--- |
| 报 `missing <env>.tfvars` | 没在代码根目录，先 `cd ~/cctv-audit-with-GE` 并 `source ~/.cctv_upgrade_env` |
| Step 5 报 `ModuleNotFoundError` | 重新跑一次 Step 5 前两行装好 `.venv` 依赖 |
| Step 5 报 `--sheet-id` 格式不对 | 检查 `${ENV}.tfvars` 里的 `master_prompt_sheet_id`，或直接把总控表浏览器完整网址传给 `--sheet-id "https://..."` |
| `Tab2` 的 `Last_Run_Status` 提示 `❌ Config Error` | D 列小时填 `00`–`23`，E 列分钟只能填 `00`/`15`/`30`/`45`，J 列填 `1`–`50` 整数或留空 |

### 万一需要回滚怎么办？

- **情况 1：只想切回旧版 SOP 规则文字（30 秒搞定，不用重部署代码）**
  在总控表新建一个页签（比如 `Prompt_v1_Old`），从 Step 1 备份的《SOP总控表-v1升级前备份》里把旧规则整页复制过来，然后去 `Tab0_Version_Control` 把 `Active_Prompt_Version` 改成 `Prompt_v1_Old`，最多 5 分钟后新任务就会按旧规则跑。

- **情况 2：想把云端代码和表格整体退回 v1（约 10–15 分钟）**
  1. 在 Cloud Shell 执行以下代码退回旧版代码与旧版 `.tfvars`（避免 Step 2 新增的可选字段被旧版 Terraform 拒收）并重新部署（旧镜像还在云端仓库里，不用重新编译）：
     ```bash
     cd ~/cctv-audit-with-GE
     source ~/.cctv_upgrade_env
     # 用 Git 拉代码的执行 git checkout；用离线包的改为 rm -rf cctv_audit && cp -a --remove-destination "$BACKUP/prev_code"/. ./
     git checkout "$(cat "$BACKUP/prev_git_commit.txt")"
     cp "$BACKUP/${ENV}.tfvars" "${ENV}.tfvars"
     eval "${DEPLOY_CMD},_APPLY=false"   # 先预览确认无误
     eval "$DEPLOY_CMD"                  # 正式回退代码
     ```
  2. 等上面跑完 `SUCCESS` 后，**立即**打开在线 SOP 总控表 → **文件 → 版本记录 → 查看版本记录** → 选中 Step 1 命名的 **`v1-升级前`** → 点击 **恢复此版本**（因为旧版代码只认旧表头 `Trigger_Hour_UTC`）。历史报告、复核记录与 GE 应用均不受任何影响。
