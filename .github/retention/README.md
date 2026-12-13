# ChessDB R2 保留、清理与恢复

每周二北京时间 13:32 运行 `Audit R2 retention` 只读审计，也支持手动触发。公开日志只写各组计数、字节数、快照和清单摘要。每小时容量监测中的 history 指当前未引用量，包含需要保留的版本。

## 保留范围

只审计 chess-data 中的棋手 PGN、赛事 PGN 和站点数据三种内容寻址前缀。保留以下所有对象。

- 正式域名当前映射和 PGN 回执引用的版本。
- main 完整历史里两份 PGN 回执、赛事对象清单、赛事包清单及旧赛事来源回执出现过的摘要。即便对应部署已下线，旧公开链接仍受保护。
- 所有成功的生产与预览部署中站点对象映射引用的版本。2026-08-24 之前的部署早于内容寻址 PGN 发布。之后的部署必须能对应到完整历史，新增映射格式前同步更新扫描器。
- 不足 30 天的对象，包括未完成发布和上传重试。未纳入的前缀不触碰。

任一清单缺失、版本混用、部署集变化或已知引用缺对象时，审计失败。报告中每组 live、protected、grace 和 eligible 的两个数分别为对象数和字节数。定时任务不执行删除。不能把告警阈值当作清理目标。

## 维护者操作

在维护机的上游仓根目录执行。使用 Python 3.11+、httpx、boto3、gh 和已授权的 Cloudflare 账户环境，避免将令牌写入命令历史或日志。审计克隆单独存放，不操作采集区。使用与远端 main 一致的最新工具。计划和备份目录放在受保护的仓库外位置。

```bash
umask 077
work=$(mktemp -d)
git clone --bare --single-branch --branch main --filter=blob:none https://github.com/keluoke/china-chess-player-pgn.git "$work/history.git"
python3 .github/retention/audit.py "$work/history.git" --output "$work/plan.json"
```

逐项审核候选键、时间、大小、回滚和外部依赖。若有仍在使用的独立链接，停止并先补齐保护规则。取得清理授权后，用本地审计输出设置 `DIGEST`，以全新持久备份目录设置 `BACKUP`。下列步骤分别执行，任何一步失败都停止。备份需妥善保存，至少覆盖后续两次完整发布及回滚验收。

```bash
python3 .github/retention/cleanup.py "$work/history.git" "$BACKUP" --digest "$DIGEST" --mode backup
python3 .github/retention/cleanup.py "$work/history.git" "$BACKUP" --digest "$DIGEST" --mode verify
python3 .github/retention/cleanup.py "$work/history.git" "$BACKUP" --digest "$DIGEST" --mode apply
python3 .github/retention/audit.py "$work/history.git" --output "$work/after.json"
```

每次重新核对快照、完整引用集、部署与 R2 清单。执行前还检查远端 main 和发布工作流。每个键在删除前核对 ETag、大小、日期、线上部署和备份正文，删除后重新列举确认，按键保存 results.jsonl。遇网络中断先重新审计，按实际存量复核，禁止凭重试猜测删除结果。

## 恢复

保留原始计划 SHA-256。使用已授权的 chess-data S3 环境变量 R2_BUCKET、R2_ENDPOINT、R2_ACCESS_KEY_ID、R2_SECRET_ACCESS_KEY。恢复时只补缺失对象，拒绝覆盖，校验正文。先核查恢复范围并取得授权。

```bash
python3 .github/retention/cleanup.py "$work/history.git" "$BACKUP" --digest "$DIGEST" --mode restore
```

清理或恢复后逐项核对生产引用和回滚引用、站点映射、历史公开 PGN 及旧下载接口。保留审计回执，复跑 capacity.yml。无需切换生产版本来测试历史部署。
