# 笔记本吧广告号提醒机器人

很多人机账号（如「修机师傅」「修机林哥」「关注的」等）会在真人发的求助帖下刷广告引流。
本脚本用你自己的贴吧账号，在**真人楼主发的帖子**下自动回复一条提醒，告诉大家这是广告。

## 工作原理

```
定时扫描笔记本吧最近有回复的帖子（按最新回复排序）
        │
        ▼
  过滤掉：置顶帖 / 自己发的帖子 / 已提醒过且提醒仍存在的帖子 / 人机自己开的引流帖 / 上轮扫过且无新回复的帖子
        │
        ▼
  逐帖扫描回复（跳过楼主自己楼层），AI 模式下把整帖回复一次性交给 DeepSeek
  判定哪些是广告（每帖只调 1 次 AI，上下文更全）；关键词模式下则关键词初筛 + 可疑逐条 AI 复核
        │
        ▼
  DeepSeek AI 判定是否命中广告（配了 API 时；不配则按关键词打分判定）
        │
        ▼
  命中 → 用 AI（或模板）生成提醒文案，在该帖下回复一条（默认 DRY_RUN，先只检测）
```

> 技术备注：读取用客户端接口 `c.tieba.baidu.com`（现在对**所有请求**都要求签名，签名方式为
> 「业务参数 + `_client_id/_client_type/_client_version/_phone_imei` 一起排序拼 k=v，追加
> 密钥 `tiebaclient!!!` 后取 MD5」）。**发帖**改用 [aiotieba](https://aiotieba.cc) 的现代
> 客户端协议（与浏览器同款加密）——旧的网页/表单接口对脚本请求一律返回「用户没有权限」。

## 第一步：填 Cookie（必做）

1. 用浏览器登录 [tieba.baidu.com](https://tieba.baidu.com)。
2. 按 `F12` → **应用 / Application** → **Cookie** → 选择 `https://tieba.baidu.com`。
3. 复制 `BDUSS` 和 `STOKEN` 两条 Cookie 的**值**。
4. 复制配置模板并填入：

```bash
cp config.example.py config.py
```

```python
# config.py
BDUSS = "你的BDUSS值"
STOKEN = "你的STOKEN值"
```

> ⚠️ BDUSS 等于账号的登录凭证，等于密码。**config.py 已被 .gitignore 排除**，
> 不会提交到 git，但也请勿发到网上或转发给别人。

## 配置 DeepSeek API（可选，推荐）

识别广告和生成文案可以交给 DeepSeek AI 来做（效果更好、误报更少）。**不配置也能运行**，
纯关键词打分 + 模板文案模式。

1. 到 [platform.deepseek.com](https://platform.deepseek.com/) 注册并申请一个 API Key。
2. 填入 config.py：

```python
# config.py
DEEPSEEK_API_KEY = "sk-你的key"
```

3. 各开关默认已开启，不想用 AI 就把 `USE_AI_DETECT` / `USE_AI_REPLY` 改成 `False`。

> ⚠️ DeepSeek 按调用量收费，开启后会产生少量费用（每个帖子最多复核 `AI_CONFIRM_MAX` 条）。
> 同样，API Key 属于凭证，**config.py 不会提交到 git**，请勿外泄。

## 第二步：安装依赖（用 venv）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

## 第三步：验证 Cookie

```bash
.venv/bin/python main.py --check-login
```

看到 `Cookie 有效，登录用户: xxx` 就说明可以用了。

## 第四步：试运行（只检测，不发帖）

```bash
.venv/bin/python main.py --once
```

config.py 里 `DRY_RUN = True` 默认开启，日志里出现 `[dry-run] 本应发提醒: ...`
说明检测命中，但**没有**真的发帖。确认检测准确后再把 `DRY_RUN` 改成 `False`。

## 正式运行

```bash
.venv/bin/python main.py           # 持续巡检，默认每 30 秒一轮
.venv/bin/python main.py --once    # 只跑一轮
.venv/bin/python main.py --stats   # 查看历史累计发了多少条提醒（含按天分布）
```

## 常用配置项（config.py）

| 配置 | 说明 | 默认 |
| --- | --- | --- |
| `POLL_INTERVAL` | 每轮巡检间隔（秒） | 30 |
| `MAX_PAGES` | 每次从吧内扫前几页主题帖（约 30 条/页 ≈ 960 候选） | 32 |
| `MAX_SCAN_PER_ROUND` | 每轮最多扫描的帖子数（取最新回复最活跃的前 N 个；0=不限制） | 50 |
| `THREAD_FRESH_HOURS` | 只处理最近 N 小时有回复的帖子（广告可能晚到，无广告帖每轮仍会重扫） | 3 |
| `SCAN_POST_PAGES` | 每个帖子最多扫多少页回复 | 3 |
| `MAX_WARN_PER_DAY` | 每天最多发提醒条数 | 512 |
| `MIN_REPLY_INTERVAL` | 两次提醒的最小间隔（秒） | 5 |
| `MAX_ATTEMPTS` | 同一帖子最多尝试几次 | 3 |
| `STATE_RETENTION_HOURS` | state.json 定期清理时长（超过即清除旧记录，`--stats` 也只统计这段时间） | 168 |
| `EXTRA_TIDS` | 手动指定的隐藏帖 tid 列表（手机端列表接口已能自动发现大部分隐藏帖，此选项作为兜底，仍扫不到时手动补充） | [] |
| `DEEPSEEK_API_KEY` | DeepSeek API Key（留空则纯关键词+模板） | "" |
| `DEEPSEEK_MODEL` | DeepSeek 模型名 | deepseek-chat |
| `USE_AI_DETECT` | 用 AI 判定广告：AI 模式下每帖整帖回复一次判定；关键词模式下复核可疑回复 | True |
| `USE_AI_REPLY` | 用 AI 生成整条提醒文案（不再拼固定后缀/CTA，每条都不同；失败回退模板） | True |
| `USE_KEYWORD_DETECT` | 关键词打分系统：`True`=关键词初筛+仅可疑送 AI；`False`=所有回复全部交给 AI 判定（AI 不可用则按非广告） | True |
| `AI_CONFIRM_MAX` | 每个帖子最多用 AI 复核的回复数 | 10 |
| `DRY_RUN` | 试运行开关 | True |
| `WARNING_BY_KEYWORD` | 不同关键词类别的专属文案（华强北/关注/修机…） | — |
| `WARNING_TEMPLATES` | 通用提醒文案（`{names}` 会被替换为广告号用户名） | — |
| `TEMPLATE_CTA` | 模板兜底时追加的引导语（AI 写文案时不会用）；可关：置空字符串 | — |

检测规则都在 [detector.py](detector.py) 的 `USERNAME_STRONG` / `CONTENT_HIGH` / `CONTENT_MED`
里，遇到新话术直接在列表里加词即可。

## 风险提示（重要）

- **回帖接口高风险**：发帖走 aiotieba 的 `add_post`，官方标注「高频率调用可能导致账号
  永久封禁屏蔽」。已内置每日上限(512)和发帖间隔(5 秒)，仍强烈建议：先用小号试跑、
  用 `DRY_RUN` 观察检测效果、不要随意调高 `MAX_WARN_PER_DAY`。
- **Cookie 会过期**：BDUSS/STOKEN 失效后 `--check-login` 会报错，重新抓取即可。
- **接口可能变动**：贴吧接口和签名算法可能随时调整，关注 [aiotieba](https://aiotieba.cc)
  项目的更新，必要时 `pip install -U aiotieba`。
- **只提醒、不辱骂**：本工具只发客观提醒，不攻击广告号，避免引战。
- 本项目仅供学习交流与防骗提醒使用。
