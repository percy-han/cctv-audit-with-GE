# 小版本补丁升级手册（2026-12-21：GE 链接自动纠错补丁）

> **谁看这份手册**：已经按 v2.0 部署、正在线上运行的客户环境（GCP 项目管理员执行）。
> **这次更新只换后台程序**：不改在线 SOP 总控表，不改任何配置文件，不影响历史报告、复核记录和已发出的复核台链接。
> **总耗时约 15–20 分钟，全程零停机。**

---

## 0. 本次更新解决了什么问题？

**现象**：在 Gemini Enterprise（GE）里发门店文件夹链接时，如果文件夹 ID 里带下划线 `_`，GE 在点击「发送」时会自动把 `_` 改成 `\_`（多一个反斜杠），后台就报：

```
❌ Preflight failed ... Folder `1Example...AbC-\_xyz` not found, or `<机器人账号>` does not have access
```

其实文件夹和权限都没问题。大约 4 成的文件夹 ID 带下划线，所以这个报错会经常遇到。临时办法是用英文反引号把链接包起来再发。

**升级后**，后台会自动把链接还原成正确的样子，下面这些情况都能直接通过，**业务同事不用再加反引号**：

| 情况 | 升级前 | 升级后 |
| :--- | :---: | :---: |
| GE 自动把 `_` 改成 `\_` | ❌ 报找不到文件夹 | ✅ 自动还原 |
| 链接后面紧跟中文标点（如「…链接，谢谢」「…链接。」） | ❌ 报找不到文件夹 | ✅ 自动去掉 |
| 从飞书 / 微信 / 文档复制时带进了看不见的隐形字符 | ❌ 报找不到文件夹 | ✅ 自动去掉 |
| 用反引号、引号、尖括号把链接包起来 | 部分情况报错 | ✅ 自动去掉 |
| 正常链接 | ✅ | ✅ 完全不变 |

另外，真的找不到文件夹时，提示语会多一句「请检查链接是否完整、有没有多出的字符」，方便排查。

---

## 1. 阅读与执行路径速查指南

| 顺序 | 步骤 | 预计耗时 | 做完看到什么才算成功 |
| :-: | :--- | :-: | :--- |
| **Step 1** | 打开 Cloud Shell，读取配置、拉取新代码、准备部署命令 | 3–5 分钟 | 依次看到 **`✅ 配置读取完成`**、**`✅ 新代码已就位`**、**`✅ 部署命令已就绪`** |
| **Step 2** | 云端变更预览（只看不改） | 5–8 分钟 | 自检打印 **`✅ 安全预览通过`** |
| **Step 3** | 正式更新 | 5–10 分钟 | 构建 `SUCCESS`，且打印 **`CONVERGED: post-apply plan is empty.`** |
| **Step 4** | 在 GE 里验收 | 2 分钟 | 发一个带 `_` 的文件夹链接（不加反引号）也能 **`Video Preflight Passed`** |

- **什么时候做**：选一个**没有定时巡检在跑**的时段（看一眼总控表 `Tab2_Scheduled_Jobs` 的触发时间，避开触发后 2 小时内）。
- 必须从上往下顺序执行，不需要往回翻。

---

## Step 1：打开 Cloud Shell，读取配置、拉取新代码、准备部署命令（约 3–5 分钟）

**1-1. 进入代码目录，查看环境名**

在 GCP 控制台右上角点 **激活 Cloud Shell**（图标 `>_`），执行：

```bash
cd ~/cctv-audit-with-GE   # 如果当初放在别的目录名，请改成实际目录（里面有 main.tf）
ls -1 *.tfvars
```

除了模板 `example.tfvars`、以及名字带 `.auto.tfvars` 的附加配置（如 `chat_webhook.auto.tfvars`，不用管）外，剩下那个就是你们自己的配置文件（例如 `prod.tfvars`，那环境名就是 `prod`）。

**1-2. 读取配置并准备工具**

把第一行 `ENV="prod"` 改成上一步看到的文件名前缀，然后**整段复制粘贴执行**：

```bash
ENV="prod"   # <-- 改成你们的 .tfvars 文件名前缀

PROJECT_ID=""; REGION=""
if [ -f "${ENV}.tfvars" ] && [ -f "${ENV}.gcs.tfbackend" ] && [ -f "bootstrap/${ENV}.gcs.tfbackend" ]; then
  PROJECT_ID="$(python3 -c 'import re,sys; m=re.search(r"^\s*project_id\s*=\s*\"([^\"]+)\"", open(sys.argv[1]).read(), re.M); print(m.group(1) if m else "")' "${ENV}.tfvars")"
  REGION="$(python3 -c 'import re,sys; m=re.search(r"^\s*region\s*=\s*\"([^\"]+)\"", open(sys.argv[1]).read(), re.M); print(m.group(1) if m else "")' "${ENV}.tfvars")"
fi

if [ -z "${PROJECT_ID:-}" ] || [ -z "${REGION:-}" ]; then
  echo "❌ 找不到 ${ENV}.tfvars / ${ENV}.gcs.tfbackend，或里面没有 project_id / region。请确认已在代码目录里，并且第一行 ENV 填对了，再重跑本段。"
else
  gcloud config set project "$PROJECT_ID"

  # 若在 Cloud Shell 内，关闭不通的 IPv6，避免 terraform 卡顿（其他环境自动跳过，不会弹密码框）
  [ "${CLOUD_SHELL:-}" = "true" ] && sudo -n sysctl -w net.ipv6.conf.all.disable_ipv6=1 net.ipv6.conf.default.disable_ipv6=1 >/dev/null 2>&1 || true

  # 确保 Terraform >= 1.9
  if ! terraform version -json 2>/dev/null | python3 -c "import sys,json; v=json.load(sys.stdin).get('terraform_version','0.0'); sys.exit(0 if tuple(map(int,v.split('.')[:2]))>=(1,9) else 1)" 2>/dev/null; then
    mkdir -p ~/.local/bin
    curl -fsSL https://releases.hashicorp.com/terraform/1.9.5/terraform_1.9.5_linux_amd64.zip -o /tmp/tf.zip
    unzip -o /tmp/tf.zip -d ~/.local/bin && rm -f /tmp/tf.zip
  fi

  BACKUP=~/cctv-patch-backup-$(date +%Y%m%d-%H%M)
  mkdir -p "$BACKUP"

  # 存盘：Cloud Shell 断线重连后，跑一句 source ~/.cctv_patch_env 就能找回
  {
    echo 'export PATH="$HOME/.local/bin:$PATH"'
    echo 'export GOOGLE_OAUTH_ACCESS_TOKEN="$(gcloud auth print-access-token 2>/dev/null || true)"'
    printf 'export REPO_DIR=%q\n' "$(pwd)"
    printf 'export ENV=%q\n' "$ENV"
    printf 'export PROJECT_ID=%q\n' "$PROJECT_ID"
    printf 'export REGION=%q\n' "$REGION"
    printf 'export BACKUP=%q\n' "$BACKUP"
  } > ~/.cctv_patch_env
  source ~/.cctv_patch_env

  echo "✅ 配置读取完成：项目 $PROJECT_ID，区域 $REGION，回滚备份目录 $BACKUP"
fi
```

**【阶段门禁】** 看到 **`✅ 配置读取完成`** → 继续 1-3。看到 ❌ 就按提示改好再重跑 1-2。

**1-3. 拉取新代码**（按你们当初拿代码的方式**二选一**，只执行其中一段）

- **方式 A（当初是用 `git clone` 拉代码的，最常见）**：

  ```bash
  source ~/.cctv_patch_env && cd "$REPO_DIR"
  git rev-parse HEAD > "$BACKUP/prev_git_commit.txt"
  if git checkout main && git pull origin main; then
    echo "✅ 新代码已就位：$(git log --oneline -1)"
  else
    rm -f "$BACKUP/prev_git_commit.txt"
    echo "❌ 代码拉取失败，请停止，不要进入 1-4，把上面的报错截图发给我方。"
  fi
  ```

  *（你们自己的 `${ENV}.tfvars` 和 `${ENV}.gcs.tfbackend` 不在 Git 仓库里，不会被覆盖。）*

- **方式 B（当初是上传离线 `.zip` 代码包的）**：先在 Cloud Shell 右上角点 **`⋮` → 上传（Upload）**，把我方提供的新版 `.zip` 代码包传到 Cloud Shell 的主目录，然后执行（第一行改成实际的包名）：

  ```bash
  ZIP=~/cctv-audit-with-GE-new.zip   # <-- 改成你上传的代码包文件名
  source ~/.cctv_patch_env && cd "$REPO_DIR"
  if [ ! -f "$ZIP" ]; then
    echo "❌ 找不到 $ZIP，请确认上传完成、文件名填对后重跑本段。"
  else
    mkdir -p "$BACKUP/prev_code" && cp -a . "$BACKUP/prev_code/"
    rm -rf /tmp/cctv-new && mkdir -p /tmp/cctv-new && unzip -q -o "$ZIP" -d /tmp/cctv-new
    NEW_MAIN="$(find /tmp/cctv-new -maxdepth 3 -name main.tf -not -path '*/bootstrap/*' | head -1)"
    if [ -n "$NEW_MAIN" ]; then
      NEW_DIR="$(dirname "$NEW_MAIN")"
      if cp -a --remove-destination "$NEW_DIR"/. ./ \
         && cp "$BACKUP/prev_code/${ENV}.tfvars" "$BACKUP/prev_code/${ENV}.gcs.tfbackend" ./ \
         && cp "$BACKUP/prev_code/bootstrap/${ENV}.tfvars" "$BACKUP/prev_code/bootstrap/${ENV}.gcs.tfbackend" ./bootstrap/; then
        echo "✅ 新代码已就位（离线包），旧代码已备份到 $BACKUP/prev_code"
      else
        echo "❌ 复制新代码失败，请停止，不要进入 1-4，把上面的报错截图发给我方。"
      fi
    else
      echo "❌ 代码包里没找到 main.tf，请停止，联系我方确认代码包。"
    fi
  fi
  ```

**【阶段门禁】** 看到 **`✅ 新代码已就位`** → 继续 1-4。

**1-4. 准备本环境的部署命令**

```bash
source ~/.cctv_patch_env && cd "$REPO_DIR"
DEPLOY_CMD=""
if ( cd bootstrap && terraform init -reconfigure -backend-config="${ENV}.gcs.tfbackend" >/dev/null ); then
  DEPLOY_CMD="$(cd bootstrap && terraform output -raw manual_deploy_command 2>/dev/null)"
fi
case "$DEPLOY_CMD" in
  "gcloud builds submit"*)
    printf 'export DEPLOY_CMD=%q\n' "$DEPLOY_CMD" >> ~/.cctv_patch_env
    source ~/.cctv_patch_env
    echo "✅ 部署命令已就绪：$DEPLOY_CMD" ;;
  *)
    echo "❌ 读取部署命令失败。请先运行 gcloud auth login 刷新登录，再重跑本段 1-4。" ;;
esac
```

**【阶段门禁】** 看到 **`✅ 部署命令已就绪`**，后面跟着一条以 `gcloud builds submit` 开头的完整命令 → 进入 Step 2。

---

## Step 2：云端变更预览（只看不改，约 5–8 分钟）

这一步只会在云端打包新版程序并列出将要更新的资源，**不会修改任何线上服务**。终端显示 `Waiting for build to complete.` 一段时间不刷屏属于正常。中途断线的话，重新打开 Cloud Shell 后整段重跑即可。

```bash
source ~/.cctv_patch_env && cd "$REPO_DIR"
if [ -z "${DEPLOY_CMD:-}" ]; then
  echo "❌ 没有部署命令，请先完成 Step 1 的 1-4。"
elif eval "${DEPLOY_CMD},_APPLY=false"; then
  BUILD_ID="$(gcloud builds list --project="$PROJECT_ID" --region="$REGION" --limit=1 --format='value(id)')"
  # 云端日志在构建结束后可能晚几十秒才完整可读，这里最多等 3 分钟
  for i in $(seq 1 18); do
    LOG_TXT="$(gcloud builds log "$BUILD_ID" --project="$PROJECT_ID" --region="$REGION" 2>/dev/null)"
    echo "$LOG_TXT" | grep -q "APPLY=false: plan only" && break
    sleep 10
  done
  echo "$LOG_TXT" | grep -E '# .* (will be|must be)|Plan:|APPLY=false' || true
  DANGER_LINES="$(echo "$LOG_TXT" | grep -E '# .*(stack_teardown|google_storage_bucket\.).*(destroyed|replaced)' || true)"
  if ! echo "$LOG_TXT" | grep -q "APPLY=false: plan only, nothing was changed."; then
    echo "❌ 预览构建未正常完成！请点开终端打印的 Cloud Build 日志链接查看报错。"
  elif [ -n "$DANGER_LINES" ]; then
    echo "$DANGER_LINES"
    echo "❌ 警告：发现存储桶或环境重建变更！请立即停止，不要执行 Step 3，把上方输出发给我方核查。"
  else
    echo "✅ 安全预览通过：未发现删库或重建动作，可以放心执行 Step 3！"
  fi
else
  echo "❌ 预览构建提交失败，请查看上方报错（登录过期就先 gcloud auth login，再重跑 Step 1 的 1-4 和本段）。"
fi
```

> **为什么 `Plan:` 里会看到 `2 to destroy`？** 那是 `vertex_reasoning_engine` 和 `portal_service[0]` 两个「更新脚本触发器」要重新跑一遍，Terraform 记作先删后建。**不会删除任何存储桶、历史数据、GE 应用或登录配置。** 只要自检打印 `✅ 安全预览通过` 就完全正常。

**【阶段门禁】** 看到 **`✅ 安全预览通过`** → 进入 Step 3。

---

## Step 3：正式更新（约 5–10 分钟）

```bash
source ~/.cctv_patch_env && cd "$REPO_DIR"
if [ -z "${DEPLOY_CMD:-}" ]; then
  echo "❌ 没有部署命令，请先完成 Step 1 的 1-4。"
elif eval "$DEPLOY_CMD"; then
  BUILD_ID="$(gcloud builds list --project="$PROJECT_ID" --region="$REGION" --limit=1 --format='value(id)')"
  # 云端日志在构建结束后可能晚几十秒才完整可读，这里最多等 3 分钟
  for i in $(seq 1 18); do
    LOG_TXT="$(gcloud builds log "$BUILD_ID" --project="$PROJECT_ID" --region="$REGION" 2>/dev/null)"
    echo "$LOG_TXT" | grep -q "CONVERGED:" && break
    sleep 10
  done
  echo "$LOG_TXT" | grep -E "CONVERGED:|NOT CONVERGED" || echo "❌ 没找到核验结论，请点开 Cloud Build 日志链接查看。"
else
  echo "❌ 部署失败，请查看上方报错，并把截图发给我方。"
fi
```

- 终端提示 `gcloud builds submit only displays logs from Cloud Storage...` 属于正常提示，不用管；随后会自动拉取云端日志做核验。
- 期间终端可能长时间显示 `Waiting for build to complete.`。就算浏览器断开，任务也会在云端继续跑，可以在控制台 **Cloud Build → 历史记录** 查看结果，不要重复提交。

**【阶段门禁】** 构建 `STATUS` 为 **`SUCCESS`**，且打印 **`CONVERGED: post-apply plan is empty.`** → 进入 Step 4。

---

## Step 4：在 GE 里验收（约 2 分钟）

1. 在 Google Drive 找一个**文件夹 ID 里带下划线 `_`** 的门店文件夹（地址栏 `/folders/` 后面那串字符里有 `_` 的），复制链接。
2. 打开 GE，在左侧智能体列表里选中名字含 **`Store CCTV AI Auditor`** 的稽核智能体，点 **`[Full Daily Audit] Please audit store videos:`** 快捷卡片，粘贴链接，**不要加反引号**，直接发送。
3. 发送后，你在对话里看到的链接可能仍然显示成 `\_`（这是 GE 的显示效果），**只要回复是 `✅ Video Preflight Passed` 就说明升级成功**。这一步只是预检，不会开始稽核，也不消耗 Token；不需要真的稽核的话，不用回复「确认开始」。

到这里补丁升级就全部完成了，总控表和定时巡检都不用动。

---

## 附：万一需要回滚

旧版程序镜像还在云端仓库里，回滚不需要重新编译。按 Step 1-3 当时用的方式**二选一**：

- **方式 A（git）**：

  ```bash
  source ~/.cctv_patch_env && cd "$REPO_DIR"
  if [ -s "$BACKUP/prev_git_commit.txt" ] && [ -n "${DEPLOY_CMD:-}" ]; then
    if git checkout "$(cat "$BACKUP/prev_git_commit.txt")"; then
      eval "${DEPLOY_CMD},_APPLY=false" && eval "$DEPLOY_CMD"
    else
      echo "❌ 切回旧版本失败，请不要继续，把上面的报错截图发给我方。"
    fi
  else
    echo "❌ 找不到回滚点或部署命令，请联系我方。"
  fi
  ```

  回滚后代码会停在旧版本（git 显示 detached HEAD 属正常）。以后要重新升级时，先执行 `git checkout main` 再按本手册操作。

- **方式 B（离线包）**：

  ```bash
  source ~/.cctv_patch_env && cd "$REPO_DIR"
  if [ -d "$BACKUP/prev_code/cctv_audit" ] && [ -n "${DEPLOY_CMD:-}" ]; then
    if rm -rf cctv_audit && cp -a --remove-destination "$BACKUP/prev_code"/. ./; then
      eval "${DEPLOY_CMD},_APPLY=false" && eval "$DEPLOY_CMD"
    else
      echo "❌ 还原旧代码失败，请不要继续，把上面的报错截图发给我方。"
    fi
  else
    echo "❌ 找不到旧代码备份或部署命令，请联系我方。"
  fi
  ```

回滚后，GE 里带 `_` 的链接重新需要用反引号包起来发送，其他一切照旧。

| 遇到什么提示 | 怎么解决 |
| :--- | :--- |
| 1-2 报找不到 `.tfvars` | 没在代码根目录，或 `ENV` 填错，先 `cd ~/cctv-audit-with-GE` 再重跑 1-2 |
| 读取部署命令失败 / `invalid_grant` / `Reauthentication` | 登录过期，先 `gcloud auth login`，再重跑 1-4 |
| `git pull` 报本地有修改冲突 | 把报错截图发给我方，不要强行覆盖 |
| Cloud Shell 断线了 | 重新打开后跑 `source ~/.cctv_patch_env && cd "$REPO_DIR"`，再从断开的那一步整段重跑 |
